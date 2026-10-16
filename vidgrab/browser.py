"""Headless-browser resolver for pages yt-dlp can't handle.

Two modes, both on a shared persistent Chrome profile (so `vidgrab login`
sessions carry over):

* sniff   - load the page, coax the player into starting, and record every
            manifest / media-file response together with the headers used.
* capture - last resort for players that feed a MediaSource from opaque
            requests: hook SourceBuffer.appendBuffer and stream every
            appended byte to disk while the video plays.

Both refuse DRM: if the page attaches MediaKeys to a media element or an
`encrypted` event fires, the job stops.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import re
import threading
import time
import weakref
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from playwright.async_api import BrowserContext, Page, Playwright, Response, async_playwright

from . import engine, follow
from .adfilter import AdFilter, install
from .config import Settings
from .errors import DRMProtectedError, JobCancelled, NoMediaFoundError, VidgrabError
from .media import (
    KEEP_LOOKING_UNDER,
    RankHints,
    adblock_wall,
    classify,
    detect_block,
    drop_junk,
    inspect_manifest,
    manifest_kind,
    rank,
    replay_headers,
    save_memory_manifests,
    strip_query,
)
from .models import JobStatus, MediaCandidate, MediaKind

log = logging.getLogger("vidgrab.browser")

Report = Callable[..., None]

# Injected into every frame before any page script runs.
_INIT_JS = r"""
(() => {
  if (window.__vgInstalled) return;
  window.__vgInstalled = true;
  const CAPTURE = __VG_CAPTURE__;
  const FRAME = Math.random().toString(36).slice(2, 10);
  const send = (ev) => { try { window.__vgEvent(ev); } catch (e) {} };

  // --- DRM detection (we only detect; we never touch keys or licences) ---
  const origSetMediaKeys = HTMLMediaElement.prototype.setMediaKeys;
  if (origSetMediaKeys) {
    HTMLMediaElement.prototype.setMediaKeys = function (mk) {
      if (mk) send({ type: 'drm', detail: 'setMediaKeys' });
      return origSetMediaKeys.apply(this, arguments);
    };
  }
  document.addEventListener('encrypted', () => send({ type: 'drm', detail: 'encrypted event' }), true);

  // --- playlists the page builds in memory (blob: / data: URLs) ---
  // They never cross the network, so only the page itself can show them.
  const isManifest = (t) => /^\ufeff?\s*(#EXTM3U|(<\?xml[^>]*>\s*)?<(\w+:)?MPD\b)/.test(t);
  const origCreateURL = URL.createObjectURL;
  URL.createObjectURL = function (obj) {
    const url = origCreateURL.apply(this, arguments);
    try {
      if (obj instanceof Blob && obj.size > 0 && obj.size < 8e6 && !/^(image|video|audio|font)\//.test(obj.type)) {
        obj.slice(0, 512).text().then((head) => {
          if (isManifest(head)) return obj.text().then((text) => send({ type: 'manifest', url, text }));
        }).catch(() => {});
      }
    } catch (e) {}
    return url;
  };
  const dataManifest = (u) => {
    try {
      if (typeof u !== 'string' || !u.startsWith('data:')) return;
      const comma = u.indexOf(',');
      const body = u.slice(5, comma).endsWith(';base64') ? atob(u.slice(comma + 1)) : decodeURIComponent(u.slice(comma + 1));
      if (isManifest(body.slice(0, 512))) send({ type: 'manifest', url: u.slice(0, 80), text: body });
    } catch (e) {}
  };
  const origOpen = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function (method, u) { dataManifest(String(u)); return origOpen.apply(this, arguments); };
  const origFetch = window.fetch;
  if (origFetch) {
    window.fetch = function (input) {
      dataManifest(typeof input === 'string' ? input : (input && input.url) || '');
      return origFetch.apply(this, arguments);
    };
  }

  // --- ask the player: what are you playing? ---
  // hls.js, Shaka and dash.js are caught as they load a source (when the page
  // exposes them as globals); video.js and JW Player are asked at the end.
  const players = [];
  Object.defineProperty(window, '__vgPlayers', { value: players });
  const reportSource = (player, u) => {
    try { if (typeof u === 'string' && u) send({ type: 'source', player, url: new URL(u, location.href).href }); } catch (e) {}
  };
  const whenDefined = (name, hook, obj = window) => {
    let value = obj[name];
    if (value) { try { hook(value); } catch (e) {} }
    try {
      Object.defineProperty(obj, name, {
        configurable: true, enumerable: true,
        get() { return value; },
        set(v) { value = v; try { hook(v); } catch (e) {} },
      });
    } catch (e) {}
  };
  whenDefined('Hls', (Hls) => {
    const proto = Hls && Hls.prototype;
    if (!proto || !proto.loadSource || proto.__vg) return;
    proto.__vg = true;
    const load = proto.loadSource;
    proto.loadSource = function (u) { players.push({ kind: 'hls.js', p: this }); reportSource('hls.js', u); return load.apply(this, arguments); };
  });
  // Shaka's compiled build creates the `shaka` namespace first and adds
  // `shaka.Player` to it later, so wait for that too.
  whenDefined('shaka', (shaka) => whenDefined('Player', (Player) => {
    const proto = Player && Player.prototype;
    if (!proto || !proto.load || proto.__vg) return;
    proto.__vg = true;
    const load = proto.load;
    proto.load = function (u) { players.push({ kind: 'shaka', p: this }); reportSource('shaka', u); return load.apply(this, arguments); };
  }, shaka));
  whenDefined('dashjs', (dashjs) => {
    if (!dashjs || !dashjs.MediaPlayer || dashjs.__vg) return;
    dashjs.__vg = true;
    const factory = dashjs.MediaPlayer;
    const wrapped = function () {
      const f = factory.apply(this, arguments);
      const create = f.create;
      f.create = function () {
        const p = create.apply(this, arguments);
        players.push({ kind: 'dash.js', p });
        const init = p.initialize, attach = p.attachSource;
        p.initialize = function (view, u) { reportSource('dash.js', u); return init.apply(this, arguments); };
        p.attachSource = function (u) { reportSource('dash.js', u); return attach.apply(this, arguments); };
        return p;
      };
      return f;
    };
    Object.assign(wrapped, factory);
    dashjs.MediaPlayer = wrapped;
  });
  // Ask every known player for its best rendition (a headless player starts low).
  Object.defineProperty(window, '__vgTopQuality', { value: () => {
    let n = 0;
    for (const { kind, p } of players) {
      try {
        if (kind === 'hls.js' && p.levels && p.levels.length) {
          let best = 0;
          p.levels.forEach((l, i) => { if ((l.height || l.bitrate || 0) > (p.levels[best].height || p.levels[best].bitrate || 0)) best = i; });
          p.autoLevelCapping = -1;
          p.currentLevel = best;
          n++;
        } else if (kind === 'shaka' && p.getVariantTracks) {
          const top = p.getVariantTracks().sort((a, b) => (b.height || 0) - (a.height || 0) || (b.bandwidth || 0) - (a.bandwidth || 0))[0];
          if (top) { p.configure({ abr: { enabled: false } }); p.selectVariantTrack(top, true); n++; }
        } else if (kind === 'dash.js' && p.getBitrateInfoListFor) {
          const list = p.getBitrateInfoListFor('video');
          if (list && list.length) {
            p.updateSettings({ streaming: { abr: { autoSwitchBitrate: { video: false } } } });
            p.setQualityFor('video', list.length - 1);
            n++;
          }
        }
      } catch (e) {}
    }
    return n;
  } });


  // --- MediaSource observation / capture ---
  const MS = window.MediaSource || window.ManagedMediaSource;
  if (!MS) return;
  let next = 0;
  const origAdd = MS.prototype.addSourceBuffer;
  MS.prototype.addSourceBuffer = function (mime) {
    const sb = origAdd.apply(this, arguments);
    try {
      sb.__vgId = FRAME + ':' + (next++);
      sb.__vgMime = String(mime);
      send({ type: 'mse', id: sb.__vgId, mime: sb.__vgMime });
    } catch (e) {}
    return sb;
  };
  if (!CAPTURE) return;
  const toB64 = (u8) => {
    let s = '';
    for (let i = 0; i < u8.length; i += 0x8000) s += String.fromCharCode.apply(null, u8.subarray(i, i + 0x8000));
    return btoa(s);
  };
  const origAppend = SourceBuffer.prototype.appendBuffer;
  SourceBuffer.prototype.appendBuffer = function (data) {
    try {
      if (this.__vgId) {
        const u8 = data instanceof ArrayBuffer
          ? new Uint8Array(data)
          : new Uint8Array(data.buffer, data.byteOffset, data.byteLength);
        window.__vgChunk(this.__vgId, this.__vgMime, toB64(u8));
      }
    } catch (e) {}
    return origAppend.apply(this, arguments);
  };
})();
"""

# Start every <video> in a frame, muted. Returns how many there were.
_PLAY_JS = """
() => {
  const vids = Array.from(document.querySelectorAll('video'));
  for (const v of vids) {
    try { v.muted = true; const p = v.play(); if (p && p.catch) p.catch(() => {}); } catch (e) {}
  }
  return vids.length;
}
"""

# Keep the main <video> playing (muted, at `rate`) and report its position.
_STATE_JS = """
(rate) => {
  let best = null;
  const dur = (v) => (isFinite(v.duration) ? v.duration : 0);
  for (const v of document.querySelectorAll('video')) if (!best || dur(v) > dur(best)) best = v;
  if (!best) return null;
  try {
    best.muted = true;
    if (best.paused && !best.ended) { const p = best.play(); if (p && p.catch) p.catch(() => {}); }
    if (rate && best.playbackRate !== rate) best.playbackRate = rate;
  } catch (e) {}
  return {
    t: best.currentTime,
    d: isFinite(best.duration) ? best.duration : null,
    b: best.buffered.length ? best.buffered.end(best.buffered.length - 1) : 0,
    ended: best.ended,
    paused: best.paused,
    rs: best.readyState,
  };
}
"""

# A frame's text without its scripts and styles, hidden parts included.
_TEXT_JS = """
() => {
  if (!document.body) return '';
  const copy = document.body.cloneNode(true);
  copy.querySelectorAll('script, style, noscript, template, svg').forEach((e) => e.remove());
  return copy.textContent.replace(/\s+/g, ' ').slice(0, 8000);
}
"""

# How long each <video> on the page is, once it knows: the longest is the
# page's main player, and a sniffed file's length tells a feature from an ad.
_VIDEOS_JS = """
() => [...document.querySelectorAll('video')]
  .filter((v) => isFinite(v.duration) && v.duration > 0)
  .map((v) => { const r = v.getBoundingClientRect();
    return { u: v.currentSrc || v.src || '', d: v.duration, a: r.width * r.height }; })
"""

# What the page's players say they're playing (hooked ones, plus video.js and
# JW Player, which keep a registry of their instances).
_PLAYERS_JS = """
() => {
  const out = [];
  const add = (player, u) => {
    try { if (typeof u === 'string' && u && !/^(blob|data):/.test(u)) out.push({ player, url: new URL(u, location.href).href }); } catch (e) {}
  };
  for (const { kind, p } of (window.__vgPlayers || [])) {
    try {
      if (kind === 'hls.js') add(kind, p.url);
      if (kind === 'shaka') add(kind, p.getAssetUri ? p.getAssetUri() : p.getManifestUri && p.getManifestUri());
      if (kind === 'dash.js') add(kind, p.getSource && p.getSource());
    } catch (e) {}
  }
  try {
    if (window.videojs && videojs.getPlayers) {
      for (const p of Object.values(videojs.getPlayers())) {
        if (p && p.currentSources) for (const src of p.currentSources()) add('video.js', src.src);
      }
    }
  } catch (e) {}
  try {
    const jw = window.jwplayer && window.jwplayer();
    const item = jw && jw.getPlaylistItem && jw.getPlaylistItem();
    if (item) { add('jwplayer', item.file); for (const src of item.sources || []) add('jwplayer', src.file); }
  } catch (e) {}
  // Media written into the page's own markup, even if never requested (e.g. a
  // player that waits for a click, or preload="none").
  for (const el of document.querySelectorAll('video[src], video source[src], audio source[src]')) {
    add('page', el.getAttribute('src'));
  }
  return out;
}
"""

# Server pickers: "Server 1 / Server 2", "STREAM VO / STREAM DD", "Mirror"...
# Many sites only create the player iframe once one is clicked. Marks the
# clickable ones (innermost, visible, and never a link that would leave the
# page) with data-vg-server=<n> and returns how many there are.
_SERVERS_JS = r"""
() => {
  // "Server 2", "Stream SB", "Mirror", and run-together labels like "StreamST" / "StreamVOE".
  const label = /^(server|stream|mirror|source|player|host|link|option|watch)\b|\b(server|mirror)\s*\d*$/i;
  const joined = /^(Server|Stream|Mirror|Source|Player|Host)[A-Z0-9]/;
  const named = /server|mirror|btn-iframe|player-option|source[-_]?(btn|button)|embed-btn|host-btn/i;
  const looks = (el) => {
    const t = (el.innerText || '').trim();
    if (!t || t.length > 24) return false;
    const cls = typeof el.className === 'string' ? el.className : '';
    const tagged = named.test(el.id + ' ' + cls)
      || ['data-localize', 'data-embed', 'data-server', 'data-video', 'data-iframe'].some((a) => el.hasAttribute(a));
    if (!label.test(t) && !joined.test(t) && !tagged) return false;
    const href = el.getAttribute('href');
    if (el.tagName === 'A' && href && !/^(#|javascript:)/i.test(href.trim())) return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const all = [...document.querySelectorAll('a, button, li, span, div')].filter(looks);
  const inner = all.filter((el) => !all.some((o) => o !== el && el.contains(o)));
  inner.slice(0, 8).forEach((el, i) => el.setAttribute('data-vg-server', String(i)));
  return Math.min(inner.length, 8);
}
"""

# Embedded players in a frame, with their on-screen size: iframes (including
# lazy ones that keep their address in data-src), <embed> and <object>, and
# click-to-load placeholders ("facades") that only create the iframe on a click:
# <lite-youtube videoid>, <lite-vimeo videoid>, data-youtube-id, and YouTube
# thumbnails (i.ytimg.com/vi/<id>/...) standing in for a player.
_EMBEDS_JS = r"""
() => {
  const out = [];
  const area = (el) => { const r = el.getBoundingClientRect(); return r.width * r.height; };
  const add = (src, el) => { try { if (src) out.push({ src: new URL(src, location.href).href, area: area(el) }); } catch (e) {} };
  for (const el of document.querySelectorAll('iframe, embed, object')) {
    add(el.src || el.data || el.getAttribute('data-src') || el.getAttribute('data-lazy-src') || '', el);
  }
  const yt = (id) => id && /^[\w-]{11}$/.test(id) ? 'https://www.youtube.com/embed/' + id : '';
  for (const el of document.querySelectorAll('lite-youtube[videoid], [data-youtube-id], [data-yt-id]')) {
    add(yt(el.getAttribute('videoid') || el.getAttribute('data-youtube-id') || el.getAttribute('data-yt-id')), el);
  }
  for (const el of document.querySelectorAll('lite-vimeo[videoid]')) {
    const id = el.getAttribute('videoid');
    if (/^\d+$/.test(id)) add('https://player.vimeo.com/video/' + id, el);
  }
  for (const el of document.querySelectorAll('img[src*="ytimg.com/vi/"], [style*="ytimg.com/vi/"]')) {
    const m = (el.getAttribute('src') || el.getAttribute('style') || '').match(/ytimg\.com\/vi(?:_webp)?\/([\w-]{11})\//);
    if (m) add(yt(m[1]), el);
  }
  return out;
}
"""

# Injected into every dedicated worker a page starts. Since Chrome 108 a player
# can run its MediaSource in a worker (the page only gets a handle for the
# <video>), where the page's hooks can't see it. Workers can't call back into
# vidgrab, so findings queue up in the worker and vidgrab drains them. With
# capture on, the appended bytes and (to follow the bytes) the worker's own
# fetch/XHR responses are queued too: the page's network events don't show a
# worker's requests.
_WORKER_JS = r"""
() => {
  if (self.__vgInstalled) return;
  self.__vgInstalled = true;
  const CAPTURE = __VG_CAPTURE__;
  const queue = [];
  self.__vgDrain = () => queue.splice(0);
  const toB64 = (u8) => {
    let s = '';
    for (let i = 0; i < u8.length; i += 0x8000) s += String.fromCharCode.apply(null, u8.subarray(i, i + 0x8000));
    return btoa(s);
  };
  const bytes = (d) => d instanceof ArrayBuffer ? new Uint8Array(d) : new Uint8Array(d.buffer, d.byteOffset, d.byteLength);

  const MS = self.MediaSource;
  if (MS) {
    const ID = 'w' + Math.random().toString(36).slice(2, 8);
    let next = 0;
    const register = (sb, mime) => {
      sb.__vgId = ID + ':' + (next++);
      sb.__vgMime = mime;
      queue.push({ type: 'mse', id: sb.__vgId, mime });
    };
    const origAdd = MS.prototype.addSourceBuffer;
    MS.prototype.addSourceBuffer = function (mime) {
      const sb = origAdd.apply(this, arguments);
      try { register(sb, String(mime)); } catch (e) {}
      return sb;
    };
    const origAppend = SourceBuffer.prototype.appendBuffer;
    SourceBuffer.prototype.appendBuffer = function (data) {
      try {
        if (!this.__vgId) register(this, '');  // created before the hook went in
        if (CAPTURE) queue.push({ type: 'chunk', id: this.__vgId, mime: this.__vgMime, b64: toB64(bytes(data)) });
      } catch (e) {}
      return origAppend.apply(this, arguments);
    };
  }

  if (!CAPTURE) return;
  const keep = (url, status, range, contentRange, buf) => {
    try {
      if (!buf || buf.byteLength > 64 * 1024 * 1024 || (status !== 200 && status !== 206)) return;
      queue.push({ type: 'body', url, status, range: range || '', contentRange: contentRange || '', b64: toB64(new Uint8Array(buf)) });
    } catch (e) {}
  };
  const origFetch = self.fetch;
  if (origFetch) {
    self.fetch = function (input, init) {
      let range = '';
      try { range = new Request(input, init).headers.get('range') || ''; } catch (e) {}
      return origFetch.apply(this, arguments).then((r) => {
        try { r.clone().arrayBuffer().then((buf) => keep(r.url, r.status, range, r.headers.get('content-range'), buf)).catch(() => {}); } catch (e) {}
        return r;
      });
    };
  }
  const XHR = self.XMLHttpRequest;
  if (XHR) {
    const open = XHR.prototype.open, setHeader = XHR.prototype.setRequestHeader, send = XHR.prototype.send;
    XHR.prototype.open = function (m, u) { this.__vgUrl = String(u); this.__vgRange = ''; return open.apply(this, arguments); };
    XHR.prototype.setRequestHeader = function (k, v) { if (String(k).toLowerCase() === 'range') this.__vgRange = String(v); return setHeader.apply(this, arguments); };
    XHR.prototype.send = function () {
      this.addEventListener('load', () => {
        if (this.response instanceof ArrayBuffer) {
          keep(this.responseURL || this.__vgUrl, this.status, this.__vgRange, this.getResponseHeader('content-range'), this.response);
        }
      });
      return send.apply(this, arguments);
    };
  }
}
"""

_TITLE_JS = """
() => {
  const m = document.querySelector('meta[property="og:title"], meta[name="twitter:title"]');
  return (m && m.content) || document.title || null;
}
"""

PLAY_SELECTORS = (
    ".vjs-big-play-button",
    ".jw-icon-display",
    ".plyr__control--overlaid",
    ".ytp-large-play-button",
    ".fp-play",
    ".mejs__overlay-play",
    ".play-wrapper",
    "button[aria-label*='play' i]",
    # Any element whose class names one, matched by whole class name (in
    # _PLAY_PICK_JS): "btn-play" but not "btn-player", a source tab.
    "[class*='play' i]",
)
# Class names of generic play buttons: play-button, playbutton, btn-play,
# play-btn, big-play(-button), with any prefix (vjs-, my-...).
PLAY_CLASS = r"^(?:[\w]+[-_])*(?:play[-_]?button|play[-_]?btn|btn[-_]?play|big[-_]?play(?:[-_]?button)?)$"

# The first visible play button (PLAY_SELECTORS, in order) that sits on the
# frame's main player, marked data-vg-play. Not one in a link to another page:
# "play" icons on the related-videos thumbnails would load a different video.
_PLAY_PICK_JS = r"""
([sels, pattern]) => {
  document.querySelectorAll('[data-vg-play]').forEach((e) => e.removeAttribute('data-vg-play'));
  let box = null, best = 20000;
  for (const el of document.querySelectorAll('video, iframe, [id*=player i], [class*=player i], .jwplayer, .plyr, .video-js')) {
    const r = el.getBoundingClientRect();
    if (r.width * r.height > best) { best = r.width * r.height; box = r; }
  }
  const onPlayer = (r) => !box || (r.x + r.width / 2 >= box.left && r.x + r.width / 2 <= box.right
                                   && r.y + r.height / 2 >= box.top && r.y + r.height / 2 <= box.bottom);
  const leaves = (el) => {
    const a = el.closest('a[href]');
    if (!a || /^(#|javascript:)/i.test(a.getAttribute('href').trim())) return false;
    return a.href.split('#')[0] !== location.href.split('#')[0];
  };
  // Source / server / episode tabs aren't play buttons: clicking the active
  // one reloads the player.
  const isSource = (el) => el.hasAttribute('data-source') || el.hasAttribute('data-server')
    || /(episode|server|source|mirror)/i.test(typeof el.className === 'string' ? el.className : '');
  const playClass = new RegExp(pattern, 'i');
  for (const sel of sels) {
    let els = [];
    try { els = document.querySelectorAll(sel); } catch (e) { continue; }
    for (const el of els) {
      if (sel === "[class*='play' i]" && ![...el.classList].some((c) => playClass.test(c))) continue;
      const r = el.getBoundingClientRect();
      if (r.width > 0 && r.height > 0 && onPlayer(r) && !leaves(el) && !isSource(el)) {
        el.setAttribute('data-vg-play', '');
        return true;
      }
    }
  }
  return false;
}
"""

SERVER_CLICK_AFTER = 5.0  # nothing playing and no supported embed: try the page's server buttons
SERVER_WAIT = 6.0  # time each server gets to produce a player before the next is tried
MAX_SERVERS = 4
SETTLE_SECONDS = 4.0  # longest to keep listening after the first hit; the main video may come next
QUIET_SECONDS = 2.0  # ...but stop once no new stream URL has shown up for this long
MASTER_SETTLE_SECONDS = 1.5  # already have a master playlist: little better can still show up
IDLE_CLOSE_SECONDS = 600.0  # free Chrome's memory when no job has used it for this long
EMBED_CHECK_AFTER = 4.0  # nothing playing yet, but a supported embedded player: stop and use it
MAX_EMBEDS = 3
MSE_GIVE_UP_SECONDS = 6.0  # MSE seen but no manifest: go to capture (same page, keeps what it recorded)
BLOCK_CHECK_AFTER = 6.0  # give challenge pages a moment to auto-resolve before calling it blocked
CAPTURE_STALL_SECONDS = 60.0
# Following the bytes is worth it only when this much video is still to play.
FOLLOW_MIN_REMAINING = 30.0
FOLLOW_MAX_BODY_BYTES = 64 * 1024 * 1024
FOLLOW_MAX_HELD_BYTES = 256 * 1024 * 1024


@dataclass
class _PageEvents:
    drm: str | None = None
    mse: dict[str, str] = field(default_factory=dict)
    mse_at: float | None = None
    # in-memory playlist URL (blob:, or the start of a data: URL) -> its text
    manifests: dict[str, str] = field(default_factory=dict)
    # (player, url) the page's player said it loaded
    sources: list[tuple[str, str]] = field(default_factory=list)

    def handle(self, ev: dict[str, Any]) -> None:
        kind = ev.get("type")
        if kind == "drm" and not self.drm:
            self.drm = ev.get("detail") or "EME"
            log.info("DRM signal: %s", self.drm)
        elif kind == "mse":
            self.mse[ev["id"]] = ev.get("mime", "")
            self.mse_at = self.mse_at or time.monotonic()
        elif kind == "manifest" and isinstance(ev.get("text"), str) and len(self.manifests) < 50:
            self.manifests[str(ev.get("url"))] = ev["text"]
            log.info("Playlist built in memory: %s (%d chars)", str(ev.get("url"))[:60], len(ev["text"]))
        elif kind == "source" and isinstance(ev.get("url"), str):
            entry = (str(ev.get("player")), ev["url"])
            if entry not in self.sources:
                self.sources.append(entry)
                log.info("Player %s loaded %s", entry[0], entry[1][:200])


@dataclass
class SniffResult:
    candidates: list[MediaCandidate]
    cookies: list[dict]
    title: str | None
    user_agent: str | None
    drm: str | None
    mse: bool
    # Bot check / login wall shown instead of the page, if recognised.
    blocked: str | None = None
    # The page, still open and recording, when all it has is a MediaSource
    # player: capture continues on it. The receiver must close it.
    session: PageSession | None = None
    # Players embedded from other sites that yt-dlp has an extractor for,
    # biggest on screen first.
    embeds: list[str] = field(default_factory=list)
    # A player said "ad blocker detected": try again with sniff(allow_ads=True).
    adblock_wall: bool = False


@dataclass
class CapturedTrack:
    mime: str
    index: int
    parts: list[Path] = field(default_factory=list)
    bytes: int = 0
    _init: bytes | None = None
    _fh: Any = None

    @property
    def is_audio(self) -> bool:
        return self.mime.lower().startswith("audio/")

    @property
    def is_webm(self) -> bool:
        return "webm" in self.mime.lower()


@dataclass
class CaptureResult:
    tracks: list[CapturedTrack]
    title: str | None
    complete: bool
    duration: float | None
    # Set when capture stopped early because the source of every track was
    # worked out (follow the bytes): download these instead.
    plans: list[follow.TrackPlan] | None = None


def _is_init_segment(data: bytes) -> bool:
    return data[4:8] == b"ftyp" or data[:4] == b"\x1a\x45\xdf\xa3"


class _Recorder:
    """What a page's player appended, per SourceBuffer (written to disk as it
    arrives), plus, to follow the bytes, the responses the page received."""

    def __init__(self, work_dir: Path, events: _PageEvents, *, follow_bytes: bool) -> None:
        self.work_dir = work_dir
        self.events = events
        self.follow_bytes = follow_bytes
        self.tracks: dict[str, CapturedTrack] = {}
        self.bodies: list[follow.Body] = []
        self.appends: dict[str, list[follow.Append]] = {}
        self.hits: dict[int, follow.Hit] = {}
        self.pending: set[asyncio.Task] = set()

    @property
    def total_bytes(self) -> int:
        return sum(t.bytes for t in self.tracks.values())

    def on_chunk(self, _src: Any, sb_id: str, mime: str, b64: str) -> None:
        data = base64.b64decode(b64)
        tr = self.tracks.get(sb_id)
        if tr is None:
            tr = self.tracks[sb_id] = CapturedTrack(mime=mime, index=len(self.tracks))
        init = _is_init_segment(data)
        if not tr.mime and init:  # SourceBuffer made before our hook: tell the type by its bytes
            tr.mime = mime = "video/webm" if data[:4] == b"\x1a\x45\xdf\xa3" else "video/mp4"
        if init:
            if tr._init == data:
                return  # same init re-appended (seek / discontinuity): skip
            # New init = new rendition (ABR quality switch). Start a new part
            # so each part is a self-consistent stream; parts are joined later.
            if tr._fh:
                tr._fh.close()
            self.work_dir.mkdir(parents=True, exist_ok=True)
            ext = "webm" if tr.is_webm else "mp4"
            path = self.work_dir / f"track{tr.index}-part{len(tr.parts):03d}.{ext}"
            tr.parts.append(path)
            tr._fh = open(path, "wb")
            tr._init = data
        if tr._fh is None:
            return  # media data before any init segment is unusable
        tr._fh.write(data)
        tr.bytes += len(data)
        if self.follow_bytes:
            self.appends.setdefault(sb_id, []).append(follow.Append.of(sb_id, mime, data, init))

    def on_response(self, resp: Response) -> None:
        task = asyncio.ensure_future(self._keep_body(resp))
        self.pending.add(task)
        task.add_done_callback(self.pending.discard)

    async def _keep_body(self, resp: Response) -> None:
        try:
            if resp.request.resource_type not in ("xhr", "fetch") or resp.status not in (200, 206):
                return
            if (cl := resp.headers.get("content-length")) and cl.isdigit() and int(cl) > FOLLOW_MAX_BODY_BYTES:
                return
            data = await resp.body()
            req_headers = await resp.request.all_headers()
            rng = req_headers.get("range", "")
            self.add_body(resp.url, replay_headers(req_headers), data, resp.status, rng,
                          resp.headers.get("content-range"))
        except Exception as e:
            log.debug("follow: couldn't keep response body: %s", e)

    def add_body(self, url: str, headers: dict[str, str], data: bytes, status: int, range_header: str | None,
                 content_range: str | None) -> None:
        """A response the page (or one of its workers) received, as evidence."""
        rng = range_header or ""
        start = int(rng[6:].split("-", 1)[0]) if rng.startswith("bytes=") and rng[6:7].isdigit() else None
        total = None
        if status == 206 and content_range and "/" in content_range:
            t = content_range.rsplit("/", 1)[1]
            total = int(t) if t.isdigit() else None
        if status == 200:
            start, total = (0, len(data)) if start is None else (start, total)
        self.bodies.append(follow.Body(url, headers, data, start, total))
        held = sum(len(b.data) for b in self.bodies)
        while held > FOLLOW_MAX_HELD_BYTES and len(self.bodies) > 1:
            held -= len(self.bodies.pop(0).data)

    def try_plan(self, state: dict | None) -> list[follow.TrackPlan] | None:
        for a in (a for lst in self.appends.values() for a in lst):
            if id(a) not in self.hits and (h := follow.locate(a, self.bodies)):
                self.hits[id(a)] = h
        if not self.appends or len(self.appends) < len(self.events.mse):
            return None  # a SourceBuffer hasn't received data yet
        plans = []
        for lst in self.appends.values():
            plan = follow.plan_track(lst, self.hits)
            if plan is None:
                return None
            if isinstance(plan.source, follow.NumberedPlan) and state and state.get("b") and state.get("d"):
                # pieces so far cover `b` seconds: scale up for a progress estimate
                plan.expected_pieces = round(plan.pieces_seen * state["d"] / state["b"])
            plans.append(plan)
        return plans

    def close(self) -> None:
        for task in self.pending:
            task.cancel()
        for tr in self.tracks.values():
            if tr._fh:
                tr._fh.close()
                tr._fh = None


@dataclass
class PageSession:
    """An open page that's recording its player (see BrowserManager.sniff)."""

    page: Page
    events: _PageEvents
    recorder: _Recorder

    async def close(self) -> None:
        await _safe_close(self.page)
        self.recorder.close()


class BrowserManager:
    """Owns one persistent browser context shared by all jobs (one page per job)."""

    def __init__(self, settings: Settings, *, allow_temp_profile: bool = False) -> None:
        self.settings = settings
        # CLI use: if the server already holds the profile, fall back to a
        # throwaway one instead of failing.
        self.allow_temp_profile = allow_temp_profile
        self._pw: Playwright | None = None
        self._ctx: BrowserContext | None = None
        self._lock = asyncio.Lock()
        self._job_pages = 0
        self._temp_profile: Path | None = None
        self._closed = False
        self._worker_tasks: set[asyncio.Task] = set()
        self.ads = install(AdFilter(settings.adblock_list, enabled=settings.adblock))
        self._last_used = time.monotonic()
        self._reaper: asyncio.Task | None = None
        self.login_open = False
        # Pages whose players refuse to play with ads blocked: nothing is
        # blocked for them (see sniff(allow_ads=True)).
        self._ads_allowed: weakref.WeakSet = weakref.WeakSet()

    async def _launch(self, user_agent: str | None, *, headless: bool | None = None) -> BrowserContext:
        assert self._pw is not None
        s = self.settings
        profile = self._temp_profile or s.profile_dir
        profile.mkdir(parents=True, exist_ok=True)
        try:
            return await self._launch_at(profile, user_agent, s.headless if headless is None else headless)
        except Exception as e:
            if not self.allow_temp_profile or self._temp_profile:
                raise
            import tempfile

            log.warning("Browser profile is in use (is `vidgrab serve` running?); using a temporary profile: %s",
                        str(e).splitlines()[0][:200])
            self._temp_profile = Path(tempfile.mkdtemp(prefix="vidgrab-profile-"))
            return await self._launch_at(self._temp_profile, user_agent, s.headless if headless is None else headless)

    async def _launch_at(self, profile: Path, user_agent: str | None, headless: bool) -> BrowserContext:
        assert self._pw is not None
        s = self.settings
        return await self._pw.chromium.launch_persistent_context(
            str(profile),
            channel=s.browser_channel,
            headless=headless,
            user_agent=user_agent,
            viewport={"width": 1366, "height": 800},
            accept_downloads=False,
            # A service worker can answer the page's requests itself, and then
            # they never show up in network events: the stream would go unseen.
            service_workers="block",
            args=[
                "--autoplay-policy=no-user-gesture-required",
                "--mute-audio",
                "--disable-blink-features=AutomationControlled",
            ],
            ignore_default_args=["--enable-automation"],
        )

    async def context(self) -> BrowserContext:
        async with self._lock:
            self._last_used = time.monotonic()
            if self._ctx is not None:
                return self._ctx
            if self._closed:
                raise VidgrabError("The browser has been shut down.")
            started = time.monotonic()
            # EasyList loads (first time: downloads) while the browser starts.
            ads_ready = asyncio.ensure_future(asyncio.to_thread(self.ads.ensure))
            self._pw = self._pw or await async_playwright().start()
            # Headless Chrome advertises itself as "HeadlessChrome" in its UA,
            # which many sites block, so it runs with the plain Chrome UA. That
            # UA is saved: launching with it straight away saves a second launch.
            ua_file = self.settings.data_dir / "browser-ua.txt"
            try:
                saved = ua_file.read_text(encoding="utf-8").strip() or None
            except OSError:
                saved = None
            ctx = await self._launch(saved)
            real = await self._real_ua(ctx)
            want = real.replace("HeadlessChrome", "Chrome") if real else saved
            if want and want != (saved or real):  # first run, or Chrome updated since
                await ctx.close()
                ctx = await self._launch(want)
            if want and want != saved:
                try:
                    ua_file.write_text(want, encoding="utf-8")
                except OSError:
                    pass
            await ctx.route("**/*", self._route)
            await asyncio.wait({ads_ready}, timeout=3)  # don't hold a job up for it, though
            ctx.on("close", lambda _: self._forget(ctx))
            self._ctx = ctx
            if self._reaper is None or self._reaper.done():
                self._reaper = asyncio.ensure_future(self._close_when_idle())
            log.info("Browser started in %.1fs (channel=%s, headless=%s)", time.monotonic() - started,
                     self.settings.browser_channel or "chromium", self.settings.headless)
            return ctx

    @staticmethod
    async def _real_ua(ctx: BrowserContext) -> str | None:
        """The browser's own UA, whatever UA override the context runs with."""
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        try:
            cdp = await ctx.new_cdp_session(page)
            return (await cdp.send("Browser.getVersion")).get("userAgent")
        except Exception as e:
            log.debug("Browser.getVersion failed: %s", e)
            return await _eval_quiet(page, "navigator.userAgent")
        finally:
            await page.close()

    async def _route(self, route: Any, request: Any) -> None:
        """Every request the browser makes: refuse ads, let the rest through."""
        try:
            frame = request.frame
            main_document = request.is_navigation_request() and frame.parent_frame is None
            source = frame.url if frame.url.startswith(("http://", "https://")) else frame.page.url
        except Exception:  # e.g. a request with no frame
            main_document, source = False, None
        try:
            allowed = False
            try:
                allowed = request.frame.page in self._ads_allowed
            except Exception:
                pass
            if not allowed and self.ads.blocks(request.url, source, request.resource_type, main_document=main_document):
                log.debug("Blocked ad request %s", request.url[:160])
                await route.abort("blockedbyclient")
            else:
                await route.fallback()
        except Exception:
            pass  # the page went away meanwhile

    async def warm_up(self) -> None:
        """Start the browser now, so a job that ends up needing it doesn't wait for the launch."""
        try:
            await self.context()
        except Exception as e:
            log.debug("Browser warm-up failed: %s", e)

    async def _close_when_idle(self) -> None:
        while not self._closed:
            await asyncio.sleep(30)
            if self._ctx is None or self._job_pages or self.login_open:
                continue
            if time.monotonic() - self._last_used < IDLE_CLOSE_SECONDS:
                continue
            async with self._lock:
                if self._ctx is not None and not self._job_pages and not self.login_open:
                    ctx, self._ctx = self._ctx, None
                    log.info("Closing the idle browser")
                    await _safe_close_ctx(ctx)

    def _forget(self, ctx: BrowserContext) -> None:
        if self._ctx is ctx:
            self._ctx = None
            log.warning("Browser context closed; it will be relaunched on next use")

    async def close(self) -> None:
        self._closed = True
        if self._reaper:
            self._reaper.cancel()
        async with self._lock:
            if self._ctx is not None:
                ctx, self._ctx = self._ctx, None
                try:
                    await ctx.close()
                except Exception:
                    pass
            if self._pw is not None:
                await self._pw.stop()
                self._pw = None
            if self._temp_profile:
                import shutil

                shutil.rmtree(self._temp_profile, ignore_errors=True)
                self._temp_profile = None

    async def site_cookies(self, url: str) -> list[dict] | None:
        """All profile cookies, if the profile has any for `url`'s site, else None.
        (All, not just the site's: a video's CDN often lives on another domain.)"""
        ctx = await self.context()
        if not await ctx.cookies([url]):
            return None
        return await ctx.cookies()

    @property
    def busy(self) -> bool:
        return self._job_pages > 0

    async def login_window(self, url: str | None) -> None:
        """Show a real browser window on the shared profile and wait for the
        user to close it. Jobs that need the browser wait meanwhile."""
        if self.busy:
            raise VidgrabError("A download is using the browser right now; try again when it finishes.")
        async with self._lock:
            self.login_open = True
            try:
                if self._ctx is not None:
                    ctx, self._ctx = self._ctx, None
                    await ctx.close()
                self._pw = self._pw or await async_playwright().start()
                ctx = await self._launch(None, headless=False)
                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                if url:
                    try:
                        await page.goto(url)
                    except Exception as e:
                        log.info("Login window navigation: %s", e)
                closed = asyncio.Event()
                ctx.on("close", lambda _: closed.set())
                # Closing the last tab (rather than the window) also counts as done.
                ctx.on("page", lambda p: p.on("close", lambda _: ctx.pages or asyncio.ensure_future(_safe_close_ctx(ctx))))
                page.on("close", lambda _: ctx.pages or asyncio.ensure_future(_safe_close_ctx(ctx)))
                await closed.wait()
                log.info("Login window closed; session saved to the profile")
            finally:
                self.login_open = False

    async def _new_page(self, events: _PageEvents, *, capture: bool, recorder: _Recorder | None = None) -> Page:
        ctx = await self.context()
        page = await ctx.new_page()
        self._job_pages += 1
        page.on("close", lambda _: self._page_closed())
        page.on("worker", lambda w: self._watch_worker(w, events, recorder if capture else None))
        await page.expose_binding("__vgEvent", lambda _src, ev: events.handle(ev))
        await page.add_init_script(_INIT_JS.replace("__VG_CAPTURE__", "true" if capture else "false"))
        # Ad / click-through popups: close them immediately.
        page.on("popup", lambda p: asyncio.ensure_future(_safe_close(p)))
        return page

    def _watch_worker(self, worker: Any, events: _PageEvents, recorder: _Recorder | None) -> None:
        task = asyncio.ensure_future(self._drain_worker(worker, events, recorder))
        self._worker_tasks.add(task)
        task.add_done_callback(self._worker_tasks.discard)

    async def _drain_worker(self, worker: Any, events: _PageEvents, recorder: _Recorder | None) -> None:
        """Hook a dedicated worker (see _WORKER_JS) and pass on what it finds."""
        try:
            await worker.evaluate(_WORKER_JS.replace("__VG_CAPTURE__", "true" if recorder else "false"))
        except Exception:
            return
        closed = asyncio.Event()
        worker.on("close", lambda _: closed.set())
        while True:
            try:
                items = await worker.evaluate("self.__vgDrain ? self.__vgDrain() : []")
            except Exception:
                return  # the worker (or its page) is gone
            for ev in items or []:
                kind = ev.get("type")
                if kind == "mse":
                    events.handle(ev)
                elif kind == "chunk" and recorder is not None:
                    recorder.on_chunk(None, ev["id"], ev.get("mime") or "", ev["b64"])
                elif kind == "body" and recorder is not None and recorder.follow_bytes:
                    recorder.add_body(ev["url"], {}, base64.b64decode(ev["b64"]), ev.get("status") or 0,
                                      ev.get("range"), ev.get("contentRange"))
            if closed.is_set():
                return
            try:
                await asyncio.wait_for(closed.wait(), timeout=0.25)
            except asyncio.TimeoutError:
                pass

    def _page_closed(self) -> None:
        self._job_pages = max(0, self._job_pages - 1)
        self._last_used = time.monotonic()

    async def _goto(self, page: Page, url: str) -> None:
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=self.settings.browser_timeout * 1000)
        except Exception as e:
            # The site couldn't be reached at all (reset, refused, no such host...):
            # say so now rather than waiting for a player on an error page.
            if (m := re.search(r"net::(ERR_[A-Z_]+)", str(e))) and m[1] != "ERR_ABORTED":
                raise VidgrabError(f"Couldn't open the page ({m[1]}). The site may be down, "
                                   "or blocked on this network.") from None
            # A slow page may still have a working player; keep going.
            log.info("Navigation incomplete for %s: %s", url, e)

    async def _nudge(self, page: Page, attempt: int) -> None:
        """Try progressively more forceful ways to start playback."""
        for frame in page.frames:
            try:
                await frame.evaluate(_PLAY_JS)
            except Exception:
                pass
        if attempt in (1, 3):
            for frame in page.frames:
                try:
                    if not await frame.evaluate(_PLAY_PICK_JS, [list(PLAY_SELECTORS), PLAY_CLASS]):
                        continue
                    await frame.locator("[data-vg-play]").first.click(timeout=1500)
                    return
                except Exception:
                    continue
        if attempt in (2, 4):
            # Click the centre of the biggest video or iframe on the page.
            try:
                box = await page.evaluate(
                    """() => {
                        let best = null, area = 0;
                        // Videos, iframes, and player boxes that only build their
                        // player when clicked (lazy-loading players).
                        const boxes = 'video, iframe, [id*=player i], [class*=player i], .jwplayer, .plyr, .video-js';
                        for (const el of document.querySelectorAll(boxes)) {
                          const r = el.getBoundingClientRect();
                          if (r.width * r.height > area) { area = r.width * r.height; best = r; }
                        }
                        return best && area > 20000 ? {x: best.x + best.width / 2, y: best.y + best.height / 2} : null;
                    }"""
                )
                if box:
                    await page.mouse.click(box["x"], box["y"])
            except Exception:
                pass

    async def _open_session(self, work_dir: Path, *, follow_bytes: bool) -> PageSession:
        """A page that records what its player appends from the very first byte
        (and, to follow the bytes, what it downloads)."""
        events = _PageEvents()
        rec = _Recorder(work_dir, events, follow_bytes=follow_bytes)
        page = await self._new_page(events, capture=True, recorder=rec)
        await page.expose_binding("__vgChunk", rec.on_chunk)
        if follow_bytes:
            page.on("response", rec.on_response)
        return PageSession(page, events, rec)

    async def sniff(self, url: str, *, cancel: threading.Event, record_to: Path | None = None,
                    known_hosts: list[str] | None = None, allow_ads: bool = False) -> SniffResult:
        """Load the page and record every manifest / media-file response.

        With `record_to`, the page also records its player from the start. If
        all it has is a MediaSource player (nothing to hand to yt-dlp), the page
        stays open and is returned as `session`, so capture continues on it
        instead of loading the page a second time.

        Candidates are ranked using how long the page's videos are and
        `known_hosts`, the servers the site's videos came from before.

        `allow_ads`: block nothing on this page, for players that refuse to
        play with ads blocked (the result's `adblock_wall` says so)."""
        found: list[MediaCandidate] = []
        hints = RankHints(known_hosts=list(known_hosts or []))
        segments: set[str] = set()
        pending: set[asyncio.Task] = set()

        async def on_response(resp: Response) -> None:
            try:
                kind = classify(resp.url, resp.headers.get("content-type"))
                if kind is None or resp.status >= 400:
                    return
                size = None
                if (cr := resp.headers.get("content-range")) and "/" in cr:
                    total = cr.rsplit("/", 1)[1]
                    size = int(total) if total.isdigit() else None
                elif (cl := resp.headers.get("content-length")) and cl.isdigit():
                    size = int(cl)
                cand = MediaCandidate(
                    url=resp.url,
                    kind=kind,
                    headers=replay_headers(await resp.request.all_headers()),
                    content_type=resp.headers.get("content-type"),
                    size=size,
                    hidden=await self._frame_hidden(resp.frame),
                )
                if kind in (MediaKind.HLS, MediaKind.DASH):
                    try:
                        body = await resp.text()
                    except Exception:
                        body = ""
                    info = inspect_manifest(kind, body, resp.url)
                    cand.is_master, cand.drm, cand.live = info.is_master, info.drm, info.live
                    cand.duration = info.duration
                    segments.update(info.segments)
                found.append(cand)
                log.info("Sniffed %s %s", kind.value, resp.url[:200])
            except Exception as e:
                log.debug("response handler failed: %s", e)

        def track(resp: Response) -> None:
            task = asyncio.ensure_future(on_response(resp))
            pending.add(task)
            task.add_done_callback(pending.discard)

        session: PageSession | None = None
        if record_to is not None:
            session = await self._open_session(record_to, follow_bytes=True)
            page, events = session.page, session.events
        else:
            events = _PageEvents()
            page = await self._new_page(events, capture=False)
        if allow_ads:
            self._ads_allowed.add(page)
            log.info("Not blocking ads on %s (its player refuses to play otherwise)", url[:120])
        page.on("response", track)
        keep = False
        try:
            await self._goto(page, url)
            loop = asyncio.get_running_loop()
            start = loop.time()
            deadline = start + self.settings.browser_timeout
            first_hit: float | None = None
            last_new = 0.0
            seen_urls: set[str] = set()
            last_block_check = 0.0
            last_embed_check = 0.0
            servers_tried, last_server_click = 0, 0.0
            attempt = 0
            last_lengths = 0.0
            mse_visible = False  # a MediaSource player you can see (not a hidden trailer's)
            wall = False
            while loop.time() < deadline:
                if cancel.is_set():
                    raise JobCancelled()
                if loop.time() - last_lengths >= 1:
                    last_lengths = loop.time()
                    await self._video_lengths(page, hints)
                    if events.mse and not mse_visible:
                        mse_visible = await self._visible_mse(page)
                    if not allow_ads and not wall and loop.time() - start >= 2:
                        wall = await self._adblock_wall(page)
                if events.drm or any(c.drm for c in found):
                    break
                now = loop.time()
                # What counts as found: not a decoy clip, an ad, a live widget or a
                # trailer playing in an invisible frame. Until something real turns
                # up, keep nudging the player and trying the page's server buttons.
                short = {k for k, d in hints.durations.items() if d < KEEP_LOOKING_UNDER}
                urls = ({c.url for c in found if not (c.hidden or c.live or (c.duration and c.duration < KEEP_LOOKING_UNDER))}
                        | set(events.manifests) | {u for _, u in events.sources})
                urls = {u for u in urls if strip_query(u) not in short}
                if not urls:
                    first_hit = None
                if wall and not urls:
                    break  # "ad blocker detected": waiting won't change it
                if urls:
                    first_hit = first_hit or now
                    if len(urls) != len(seen_urls):
                        seen_urls, last_new = urls, now  # (range requests repeat a URL; not "new")
                    has_master = any(c.is_master and not c.live for c in found)
                    if (now - first_hit >= (MASTER_SETTLE_SECONDS if has_master else SETTLE_SECONDS)
                            or now - last_new >= QUIET_SECONDS):
                        break
                elif mse_visible and events.mse_at and time.monotonic() - events.mse_at > MSE_GIVE_UP_SECONDS:
                    break
                elif now - start >= EMBED_CHECK_AFTER and now - last_embed_check >= 2 and (
                        last_embed_check := now) and (
                        await self._supported_embeds(page) or await self._page_sources(page, ignore=short)):
                    log.info("Nothing playing yet, but there's a supported embedded player or a video "
                             "address in the page; using it")
                    break
                elif not mse_visible and now - start >= BLOCK_CHECK_AFTER and now - last_block_check >= 2:
                    # A bot check / login wall won't turn into a video by waiting.
                    last_block_check = now
                    if detect_block(await _eval_quiet(page, "document.title"),
                                    await _eval_quiet(page, "document.body ? document.body.innerText : ''")):
                        break
                if (not urls and not mse_visible and now - start >= SERVER_CLICK_AFTER and attempt >= 5
                        and servers_tried < MAX_SERVERS and now - last_server_click >= SERVER_WAIT):
                    # A server picker: the player only appears once one is chosen.
                    if await self._click_server(page, servers_tried):
                        servers_tried += 1
                        attempt = 0  # nudge the new player too
                        deadline = max(deadline, now + SERVER_WAIT + 2)
                    # (none yet: a slow page may still be adding them, so look again later)
                    last_server_click = now
                if not urls and attempt < 5 and now - start >= 1.5 * attempt:
                    await self._nudge(page, attempt)
                    attempt += 1
                await asyncio.sleep(0.5)

            if pending:
                await asyncio.wait(pending, timeout=5)
            await self._video_lengths(page, hints)
            title = await _eval_quiet(page, _TITLE_JS)
            ua = await _eval_quiet(page, "navigator.userAgent")
            found += await self._page_candidates(
                page, events, found, ua, (record_to.parent if record_to else self.settings.tmp_dir) / "manifests")
            cookies = await page.context.cookies()
            blocked = None
            if not found:
                blocked = detect_block(await _eval_quiet(page, "document.title"),
                                       await _eval_quiet(page, "document.body ? document.body.innerText : ''"))
            embeds = await self._supported_embeds(page)
            if not found and embeds:
                blocked = None  # the embedded player is what matters, not the outer page's text
            wall = wall or (not allow_ads and await self._adblock_wall(page))
            if wall:
                log.info("A player on %s refuses to play with ads blocked", url[:120])
            drm = events.drm or next((f"protected manifest {c.url[:120]}" for c in found if c.drm), None)
            mse_visible = mse_visible or (bool(events.mse) and await self._visible_mse(page))
            keep = session is not None and mse_visible and not found and not drm and not blocked
        finally:
            if not keep:
                if session:
                    await session.close()
                else:
                    await _safe_close(page)

        if hints.player_duration or hints.durations:
            log.info("Video lengths on the page: player %s, %d source(s)",
                     _fmt_time(hints.player_duration), len(hints.durations))
        return SniffResult(
            # (after ranking, which drops the pieces playlists list: those aren't
            # "something better" than a short clip)
            candidates=drop_junk(rank(found, segments, hints), hints.durations, others=bool(embeds)),
            cookies=cookies,
            title=(title or "").strip() or None,
            user_agent=ua,
            drm=drm,
            mse=mse_visible,
            blocked=blocked,
            adblock_wall=wall,
            session=session if keep else None,
            embeds=embeds,
        )

    async def capture(
        self, url: str, work_dir: Path, *, cancel: threading.Event, report: Report, follow_bytes: bool = True,
        session: PageSession | None = None,
    ) -> CaptureResult:
        """Play the video and write every byte the player appends to MSE buffers.

        With `follow_bytes`, also match those bytes against the page's network
        responses; once every track's source is clear, stop and return plans.
        `session` continues on a page sniff() left open (already recording)."""
        work_dir.mkdir(parents=True, exist_ok=True)
        if session is None:
            session = await self._open_session(work_dir, follow_bytes=follow_bytes)
            fresh = True
        else:
            fresh = False
            log.info("Capture continues on the sniffing page (no reload)")
        page, events, rec = session.page, session.events, session.recorder
        follow_bytes = follow_bytes and rec.follow_bytes
        complete = False
        duration = None
        title = None
        plans: list[follow.TrackPlan] | None = None
        try:
            if fresh:
                await self._goto(page, url)
            loop = asyncio.get_running_loop()
            start = loop.time()
            last_bytes, last_change = 0, start
            attempt = 0
            asked_top = False
            servers_tried, last_server_click = 0, 0.0
            give_up = start + self.settings.browser_timeout
            while True:
                if cancel.is_set():
                    raise JobCancelled()
                if events.drm:
                    raise DRMProtectedError(events.drm)
                now = loop.time()
                state = await self._playback_state(page)
                if state and not asked_top:
                    asked_top = True
                    if switched := await self._top_quality(page):
                        log.info("Asked %d player(s) for their best rendition", switched)
                total = rec.total_bytes
                if total != last_bytes:
                    last_bytes, last_change = total, now

                if state:
                    duration = state["d"] or duration
                    progress = min(1.0, state["t"] / state["d"]) if state["d"] else None
                    report(
                        status=JobStatus.DOWNLOADING,
                        progress=progress,
                        downloaded_bytes=total,
                        message=f"Capturing player stream ({_fmt_time(state['t'])} / {_fmt_time(state['d'])})",
                    )
                    if state["ended"] or (state["d"] and state["t"] >= state["d"] - 0.5):
                        complete = True
                        break
                    if (follow_bytes and state["d"] and state["d"] - state["t"] > FOLLOW_MIN_REMAINING
                            and (not fresh or now - start > 3) and (plans := rec.try_plan(state))):
                        log.info("follow: sources found for %d track(s) at %.0fs of %.0fs; stopping capture",
                                 len(plans), state["t"], state["d"])
                        break
                if not rec.tracks:
                    if now > give_up:
                        raise NoMediaFoundError("The player never started streaming media.")
                    if attempt < 5 and now - start >= 2 * attempt:
                        await self._nudge(page, attempt)
                        attempt += 1
                    elif (attempt >= 5 and servers_tried < MAX_SERVERS and now - last_server_click >= SERVER_WAIT
                          and now - start >= SERVER_CLICK_AFTER):
                        # A server picker: the player only appears once one is chosen.
                        last_server_click = now
                        if await self._click_server(page, servers_tried):
                            servers_tried += 1
                            give_up = max(give_up, now + SERVER_WAIT + 2)
                elif now - last_change > CAPTURE_STALL_SECONDS:
                    log.warning("Capture stalled for %ss; stopping", CAPTURE_STALL_SECONDS)
                    break
                if now - start > self.settings.capture_timeout:
                    log.warning("Capture hit the %ss limit", self.settings.capture_timeout)
                    break
                await asyncio.sleep(1.0)
            title = await _eval_quiet(page, _TITLE_JS)
        finally:
            await session.close()

        usable = [t for t in rec.tracks.values() if t.parts and t.bytes > 0]
        if not usable and not plans:
            raise NoMediaFoundError("Captured no media data from the player.")
        return CaptureResult(tracks=usable, title=(title or "").strip() or None, complete=complete,
                             duration=duration, plans=plans)

    async def fetch_plans(
        self, plans: list[follow.TrackPlan], work_dir: Path, *, cancel: threading.Event, report: Report,
        connections: int = 8, max_height: int | None = None,
    ) -> list[CapturedTrack]:
        """Download what follow-the-bytes worked out, with the browser's cookies,
        in the best rendition on offer (up to `max_height`): a headless player
        usually starts low. Raises follow.PlanFailed if the plan doesn't hold up."""
        work_dir.mkdir(parents=True, exist_ok=True)
        ctx = await self.context()
        self._last_used = time.monotonic()

        async def get(url: str, headers: dict[str, str]) -> tuple[int, bytes]:
            resp = await ctx.request.get(url, headers=headers, timeout=60_000, max_redirects=5)
            try:
                return resp.status, await resp.body()
            finally:
                await resp.dispose()

        tracks = await follow.fetch_tracks(plans, work_dir, get, report=report, cancel=cancel,
                                           connections=connections, max_height=max_height)
        return [CapturedTrack(mime=plan.mime, index=i, parts=[out], bytes=out.stat().st_size)
                for i, (plan, out) in enumerate(tracks)]

    async def _peek_manifest(self, page: Page, url: str, headers: dict[str, str]) -> str:
        """The text at `url` if it's an HLS/DASH playlist, else "". Reads the
        first 64 KB only, so a big video file isn't downloaded just to look."""
        try:
            resp = await page.context.request.get(url, headers={**headers, "Range": "bytes=0-65535"}, timeout=15_000)
            body = await resp.body() if resp.ok else b""
            await resp.dispose()
            if not manifest_kind(body[:65536].decode("utf-8", "replace")):
                return ""
            # A server that ignored the range sent the whole playlist (keep all
            # of it: a long one's end marker is what says it isn't live).
            head = body[:2_000_000]
            if resp.status == 206:  # playlists are small: fetch it whole
                resp = await page.context.request.get(url, headers=headers, timeout=15_000)
                head = (await resp.body())[:2_000_000] if resp.ok else b""
                await resp.dispose()
            return head.decode("utf-8", "replace")
        except Exception:
            return ""

    async def _video_lengths(self, page: Page, hints: RankHints) -> None:
        """Note every frame's <video> lengths in `hints`: the longest seen so
        far as the player's, and each http(s) source's own. Longest wins, so a
        pre-roll ad playing in the main player first doesn't hide the film."""
        for frame in page.frames:
            try:
                videos = await frame.evaluate(_VIDEOS_JS) or []
            except Exception:
                continue
            hidden = await self._frame_hidden(frame)
            for v in videos:
                d = float(v.get("d") or 0)
                if d <= 0:
                    continue
                if not hidden and (v.get("a") or 0) > 0:
                    # Only a player you can see is the page's player (sites
                    # pre-load trailers and ads in invisible ones).
                    hints.player_duration = max(hints.player_duration or 0.0, d)
                src = v.get("u") or ""
                if src.startswith(("http://", "https://")):
                    key = strip_query(src)
                    hints.durations[key] = max(hints.durations.get(key, 0.0), d)

    @staticmethod
    async def _frame_hidden(frame: Any) -> bool:
        """Is this a frame nobody can see (a 0x0 or display:none iframe)?"""
        if frame is None or frame.parent_frame is None:
            return False
        try:
            el = await frame.frame_element()
            box = await el.bounding_box()
            return not box or box["width"] < 2 or box["height"] < 2
        except Exception:
            return False

    async def _visible_mse(self, page: Page) -> bool:
        """Is a player you can see playing through MediaSource (a blob: video)?
        Sites pre-load trailers with MediaSource in invisible frames."""
        for frame in page.frames:
            if await self._frame_hidden(frame):
                continue
            try:
                if await frame.evaluate(
                        "() => [...document.querySelectorAll('video')].some((v) =>"
                        " ((v.currentSrc || '').startsWith('blob:') || v.srcObject)"  # (worker players: a handle)
                        " && v.getBoundingClientRect().width * v.getBoundingClientRect().height > 0)"):
                    return True
            except Exception:
                continue
        return False

    async def _adblock_wall(self, page: Page) -> bool:
        """Does a player on the page refuse to play because ads are blocked?
        (Its text, hidden parts included: a play() nudge can make the player
        hide its message without it starting to play.)"""
        for frame in page.frames:
            try:
                if adblock_wall(await frame.evaluate(_TEXT_JS)):
                    return True
            except Exception:
                continue
        return False

    async def _page_sources(self, page: Page, ignore: set[str] | None = None) -> bool:
        """Does any frame name a video in its markup or through its player?
        (`ignore`: addresses, query stripped, known to be decoy-short clips.)"""
        ignore = ignore or set()
        for frame in page.frames:
            if await self._frame_hidden(frame):
                continue  # a trailer or an ad pre-loading where nobody can see it
            try:
                if any(not self.ads.blocks(i["url"], page.url, "media") and strip_query(i["url"]) not in ignore
                       for i in await frame.evaluate(_PLAYERS_JS) or []):
                    return True
            except Exception:
                continue
        return False

    async def _click_server(self, page: Page, index: int) -> bool:
        """Click the index-th server button of the main page or any frame."""
        n = 0
        for frame in page.frames:
            try:
                count = await frame.evaluate(_SERVERS_JS)
            except Exception:
                continue
            if index < n + count:
                try:
                    await frame.locator(f'[data-vg-server="{index - n}"]').first.click(timeout=2000, no_wait_after=True)
                    log.info("Picked server %d of %s", index + 1, frame.url[:120])
                    return True
                except Exception as e:
                    log.debug("Server button click failed: %s", e)
                    return False
            n += count
        return False

    async def _supported_embeds(self, page: Page) -> list[str]:
        """Players embedded from other pages that yt-dlp has an extractor for
        (the outer page may have none), biggest on screen first."""
        found: dict[str, float] = {}
        hidden: set[str] = set()  # players nobody can see: pre-loaded trailers and ads
        for frame in page.frames:
            if frame is not page.main_frame and frame.url:
                if await self._frame_hidden(frame):
                    hidden.add(frame.url)
                    continue
                found.setdefault(frame.url, 0.0)
            try:
                for item in await frame.evaluate(_EMBEDS_JS) or []:
                    if item.get("src"):
                        found[item["src"]] = max(found.get(item["src"], 0.0), item.get("area") or 0.0)
            except Exception:
                continue
        urls = [u for u, area in sorted(found.items(), key=lambda kv: -kv[1])
                if u.startswith(("http://", "https://")) and u != page.url and not (u in hidden and not area)
                and not self.ads.blocks(u, page.url, "document")]
        if not urls:
            return []
        supported = await asyncio.to_thread(lambda: [u for u in urls if engine.has_site_extractor(u)])
        return supported[:MAX_EMBEDS]

    async def _top_quality(self, page: Page) -> int:
        n = 0
        for frame in page.frames:
            try:
                n += await frame.evaluate("window.__vgTopQuality ? window.__vgTopQuality() : 0")
            except Exception:
                pass
        return n

    async def _page_candidates(
        self, page: Page, events: _PageEvents, found: list[MediaCandidate], ua: str | None, out_dir: Path,
    ) -> list[MediaCandidate]:
        """Candidates the network didn't show: sources the page's players
        reported, and playlists the page built in memory (saved to disk)."""
        for frame in page.frames:
            try:
                for item in await frame.evaluate(_PLAYERS_JS) or []:
                    entry = (item["player"], item["url"])
                    if entry not in events.sources:
                        events.sources.append(entry)
            except Exception:
                continue
        page_url = page.url
        headers = {"Referer": page_url, **({"User-Agent": ua} if ua else {})}
        out: list[MediaCandidate] = []

        # Sources from players, unless the network already showed them.
        known = {c.url for c in found}
        for player, url in events.sources:
            if url in known or not url.startswith(("http://", "https://")):
                continue
            known.add(url)
            kind = classify(url, None) or {"hls.js": MediaKind.HLS, "dash.js": MediaKind.DASH}.get(player)
            if self.ads.blocks(url, page_url, "media"):
                continue
            # Only the page's markup said so (no player vouched for it): no ranking bonus.
            cand = MediaCandidate(url=url, kind=kind or MediaKind.FILE, headers=headers, from_player=player != "page")
            if kind is not MediaKind.FILE:
                text = await self._peek_manifest(page, url, headers)
                if mk := manifest_kind(text):
                    cand.kind = mk
                    info = inspect_manifest(mk, text, url)
                    cand.is_master, cand.drm, cand.live = info.is_master, info.drm, info.live
                    cand.duration = info.duration
            out.append(cand)

        # Playlists built in memory: saved locally, references made absolute.
        out += save_memory_manifests(events.manifests, page_url, out_dir, headers)
        return out

    async def _playback_state(self, page: Page) -> dict | None:
        best = None
        for frame in page.frames:
            try:
                st = await frame.evaluate(_STATE_JS, self.settings.capture_playback_rate)
            except Exception:
                continue
            if st and (best is None or (st["d"] or 0) > (best["d"] or 0)):
                best = st
        return best


async def login(settings: Settings, url: str | None) -> None:
    """Open a visible browser on the shared profile so the user can sign in.
    Returns when the user closes the window."""
    settings.profile_dir.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as pw:
        ctx = await pw.chromium.launch_persistent_context(
            str(settings.profile_dir),
            channel=settings.browser_channel,
            headless=False,
            viewport=None,
            args=["--disable-blink-features=AutomationControlled"],
            ignore_default_args=["--enable-automation"],
        )
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        if url:
            await page.goto(url)
        closed = asyncio.Event()
        ctx.on("close", lambda _: closed.set())
        await closed.wait()


async def _safe_close_ctx(ctx: BrowserContext) -> None:
    try:
        await ctx.close()
    except Exception:
        pass


async def _safe_close(page: Page) -> None:
    try:
        await page.close()
    except Exception:
        pass


async def _eval_quiet(page: Page, js: str) -> Any:
    try:
        return await page.evaluate(js)
    except Exception:
        return None


def _fmt_time(seconds: float | None) -> str:
    if seconds is None:
        return "live"
    s = int(seconds)
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"
