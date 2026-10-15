// Runs in the page itself (MAIN world), in every frame, before the page's own
// scripts. It looks for what the network view (background.js) can't see, and
// posts findings to relay.js, which hands them to the extension:
//
// * playlists the page builds in memory (blob: / data: URLs);
// * what the page's player says it's playing (hls.js, Shaka, dash.js, video.js,
//   JW Player);
// * "follow the bytes": for every chunk the player appends to a MediaSource,
//   which recent response it came from and where. Only sizes, positions and
//   SHA-1 fingerprints leave the page (plus init segments, which are small),
//   so vidgrab can fetch the rest of the pieces itself instead of recording.
// * a DRM signal (vidgrab refuses DRM).
//
// Keep the playlist and player hooks in step with _INIT_JS in vidgrab/browser.py.
(() => {
  if (window.__vidgrabHooks) return;
  Object.defineProperty(window, '__vidgrabHooks', { value: true });
  const post = (ev) => { try { window.postMessage({ __vidgrab: true, ev }, '*'); } catch (e) {} };

  // --- DRM: only detected, never touched ---
  const origSetMediaKeys = HTMLMediaElement.prototype.setMediaKeys;
  if (origSetMediaKeys) {
    HTMLMediaElement.prototype.setMediaKeys = function (mk) {
      if (mk) post({ type: 'drm' });
      return origSetMediaKeys.apply(this, arguments);
    };
  }

  // --- playlists built in memory ---
  const isManifest = (t) => /^﻿?\s*(#EXTM3U|(<\?xml[^>]*>\s*)?<(\w+:)?MPD\b)/.test(t);
  const origCreateURL = URL.createObjectURL;
  URL.createObjectURL = function (obj) {
    const url = origCreateURL.apply(this, arguments);
    try {
      if (obj instanceof Blob && obj.size > 0 && obj.size < 8e6 && !/^(image|video|audio|font)\//.test(obj.type)) {
        obj.slice(0, 512).text().then((head) => {
          if (isManifest(head)) return obj.text().then((text) => post({ type: 'manifest', url, text }));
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
      if (isManifest(body.slice(0, 512))) post({ type: 'manifest', url: u.slice(0, 80), text: body });
    } catch (e) {}
  };

  // --- follow the bytes: recent responses, kept once a MediaSource exists ---
  const MAX_BODY = 32e6, MAX_HELD = 96e6;
  const bodies = [];
  let held = 0, mseSeen = false;
  const remember = (b) => {
    if (!mseSeen || !b.bytes.length || b.bytes.length > MAX_BODY) return;
    bodies.push(b);
    held += b.bytes.length;
    while (held > MAX_HELD && bodies.length > 1) held -= bodies.shift().bytes.length;
  };
  const totalOf = (cr) => { const t = (cr || '').split('/')[1]; return t && /^\d+$/.test(t) ? Number(t) : null; };
  const rangeStart = (r) => { const m = /^bytes=(\d+)-/.exec(r || ''); return m ? Number(m[1]) : null; };
  const replayable = (k) => /^(authorization|x-[\w-]+)$/i.test(k);

  const origFetch = window.fetch;
  if (origFetch) {
    window.fetch = function (input, init) {
      dataManifest(typeof input === 'string' ? input : (input && input.url) || '');
      const p = origFetch.apply(this, arguments);
      if (!mseSeen) return p;
      let range = '', headers = {};
      try {
        new Request(input, init).headers.forEach((v, k) => {
          if (k === 'range') range = v;
          else if (replayable(k)) headers[k] = v;
        });
      } catch (e) {}
      return p.then((r) => {
        try {
          if (r.status === 200 || r.status === 206) {
            r.clone().arrayBuffer().then((buf) => remember({
              url: r.url, range, headers, total: r.status === 206 ? totalOf(r.headers.get('content-range')) : null,
              status: r.status, bytes: new Uint8Array(buf),
            })).catch(() => {});
          }
        } catch (e) {}
        return r;
      });
    };
  }
  const XHR = window.XMLHttpRequest;
  const xOpen = XHR.prototype.open, xSet = XHR.prototype.setRequestHeader, xSend = XHR.prototype.send;
  XHR.prototype.open = function (m, u) {
    dataManifest(String(u));
    this.__vgUrl = String(u); this.__vgRange = ''; this.__vgHeaders = {};
    return xOpen.apply(this, arguments);
  };
  XHR.prototype.setRequestHeader = function (k, v) {
    if (String(k).toLowerCase() === 'range') this.__vgRange = String(v);
    else if (replayable(String(k)) && this.__vgHeaders) this.__vgHeaders[String(k)] = String(v);
    return xSet.apply(this, arguments);
  };
  XHR.prototype.send = function () {
    if (mseSeen) {
      this.addEventListener('load', () => {
        try {
          if ((this.status === 200 || this.status === 206) && this.response instanceof ArrayBuffer) {
            remember({
              url: new URL(this.responseURL || this.__vgUrl, location.href).href, range: this.__vgRange,
              headers: this.__vgHeaders || {}, status: this.status,
              total: this.status === 206 ? totalOf(this.getResponseHeader('content-range')) : null,
              bytes: new Uint8Array(this.response.slice(0)),
            });
          }
        } catch (e) {}
      });
    }
    return xSend.apply(this, arguments);
  };

  const find = (hay, needle) => {
    const n = needle.length;
    if (!n || n > hay.length) return -1;
    const probe = Math.min(n, 64);
    let i = hay.indexOf(needle[0]);
    while (i !== -1 && i + n <= hay.length) {
      let ok = true;
      for (let k = 1; k < probe && ok; k++) ok = hay[i + k] === needle[k];
      for (let k = probe; k < n && ok; k++) ok = hay[i + k] === needle[k];
      if (ok) return i;
      i = hay.indexOf(needle[0], i + 1);
    }
    return -1;
  };
  const b64 = (u8) => {
    let s = '';
    for (let i = 0; i < u8.length; i += 0x8000) s += String.fromCharCode.apply(null, u8.subarray(i, i + 0x8000));
    return btoa(s);
  };
  const sha1 = async (u8) => {
    const d = new Uint8Array(await crypto.subtle.digest('SHA-1', u8));
    return Array.from(d, (x) => x.toString(16).padStart(2, '0')).join('');
  };
  const isInit = (u8) => (u8[4] === 0x66 && u8[5] === 0x74 && u8[6] === 0x79 && u8[7] === 0x70)  // ftyp
    || (u8[0] === 0x1a && u8[1] === 0x45 && u8[2] === 0xdf && u8[3] === 0xa3);  // EBML

  let seq = 0;
  const played = async (sb, data) => {
    const u8 = data instanceof ArrayBuffer ? new Uint8Array(data.slice(0))
      : new Uint8Array(data.buffer.slice(data.byteOffset, data.byteOffset + data.byteLength));
    const item = { seq: seq++, track: sb.__vgId, mime: sb.__vgMime, init: isInit(u8), size: u8.length };
    if (item.init && u8.length <= 4e6) item.data = b64(u8);
    // Our copy of a response is read alongside the player's own, so the chunk
    // can arrive first: look again a few times before calling it unexplained.
    let b = null, off = -1;
    for (let attempt = 0; attempt < 6 && off < 0; attempt++) {
      if (attempt) await new Promise((r) => setTimeout(r, 60));
      for (let i = bodies.length - 1; i >= 0 && off < 0; i--) {
        off = find(bodies[i].bytes, u8);
        if (off >= 0) b = bodies[i];
      }
    }
    if (b) {
      Object.assign(item, {
        url: b.url, offset: off, bodyLength: b.bytes.length, rangeStart: b.range ? rangeStart(b.range) : (b.status === 200 ? 0 : null),
        total: b.total ?? (b.status === 200 ? b.bytes.length : null), headers: b.headers,
      });
      if (crypto.subtle) {
        const tail = b.bytes.subarray(off);
        item.tailSha1 = await sha1(tail);
        item.tailHead = b64(tail.subarray(0, 16));
      }
    }
    if (crypto.subtle) item.digest = await sha1(u8);
    post({ type: 'played', item });
  };

  const MS = window.MediaSource || window.ManagedMediaSource;
  if (MS) {
    let next = 0;
    const FRAME = Math.random().toString(36).slice(2, 8);
    const origAdd = MS.prototype.addSourceBuffer;
    MS.prototype.addSourceBuffer = function (mime) {
      mseSeen = true;
      const sb = origAdd.apply(this, arguments);
      try { sb.__vgId = FRAME + ':' + (next++); sb.__vgMime = String(mime); } catch (e) {}
      return sb;
    };
    const origAppend = SourceBuffer.prototype.appendBuffer;
    SourceBuffer.prototype.appendBuffer = function (data) {
      try { if (this.__vgId) played(this, data).catch(() => {}); } catch (e) {}
      return origAppend.apply(this, arguments);
    };
  }

  // --- what the page's players say they're playing ---
  const players = [];
  const reportSource = (player, u) => {
    try { if (typeof u === 'string' && u && !/^(blob|data):/.test(u)) post({ type: 'source', player, url: new URL(u, location.href).href }); } catch (e) {}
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

  // Every couple of seconds: players with a registry, and the main video's length.
  setInterval(() => {
    try {
      if (window.videojs && videojs.getPlayers) {
        for (const p of Object.values(videojs.getPlayers())) {
          if (p && p.currentSources) for (const src of p.currentSources()) reportSource('video.js', src.src);
        }
      }
      const jw = window.jwplayer && window.jwplayer();
      const item = jw && jw.getPlaylistItem && jw.getPlaylistItem();
      if (item) { reportSource('jwplayer', item.file); for (const src of item.sources || []) reportSource('jwplayer', src.file); }
      // Media written into the page's markup, even if never requested.
      for (const el of document.querySelectorAll('video[src], video source[src], audio source[src]')) {
        reportSource('page', el.getAttribute('src'));
      }
    } catch (e) {}
    let best = null;
    for (const v of document.querySelectorAll('video')) {
      if (isFinite(v.duration) && (!best || v.duration > best.duration)) best = v;
    }
    if (best) {
      post({ type: 'video', duration: best.duration,
             buffered: best.buffered.length ? best.buffered.end(best.buffered.length - 1) : 0 });
    }
  }, 2000);
})();
