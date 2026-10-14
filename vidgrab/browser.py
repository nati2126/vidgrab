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
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from playwright.async_api import BrowserContext, Page, Playwright, Response, async_playwright

from .config import Settings
from .errors import DRMProtectedError, JobCancelled, NoMediaFoundError, VidgrabError
from .media import AD_HOST_RE, classify, detect_block, inspect_manifest, rank, replay_headers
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
    ended: best.ended,
    paused: best.paused,
    rs: best.readyState,
  };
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
    "[class*='play-button' i]",
    "[class*='playbutton' i]",
    "[class*='btn-play' i]",
    "[class*='big-play' i]",
)

SETTLE_SECONDS = 4.0  # keep listening after the first hit; the master playlist may come next
MSE_GIVE_UP_SECONDS = 12.0  # MSE seen but no manifest: stop sniffing, go to capture
BLOCK_CHECK_AFTER = 6.0  # give challenge pages a moment to auto-resolve before calling it blocked
CAPTURE_STALL_SECONDS = 60.0


@dataclass
class _PageEvents:
    drm: str | None = None
    mse: dict[str, str] = field(default_factory=dict)
    mse_at: float | None = None

    def handle(self, ev: dict[str, Any]) -> None:
        kind = ev.get("type")
        if kind == "drm" and not self.drm:
            self.drm = ev.get("detail") or "EME"
            log.info("DRM signal: %s", self.drm)
        elif kind == "mse":
            self.mse[ev["id"]] = ev.get("mime", "")
            self.mse_at = self.mse_at or time.monotonic()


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


def _is_init_segment(data: bytes) -> bool:
    return data[4:8] == b"ftyp" or data[:4] == b"\x1a\x45\xdf\xa3"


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
        self.login_open = False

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
            args=[
                "--autoplay-policy=no-user-gesture-required",
                "--mute-audio",
                "--disable-blink-features=AutomationControlled",
            ],
            ignore_default_args=["--enable-automation"],
        )

    async def context(self) -> BrowserContext:
        async with self._lock:
            if self._ctx is not None:
                return self._ctx
            self._pw = self._pw or await async_playwright().start()
            ctx = await self._launch(None)
            # Headless Chrome advertises itself as "HeadlessChrome" in its UA,
            # which many sites block. Relaunch with the plain Chrome UA.
            ua = await self._probe_ua(ctx)
            if ua and "HeadlessChrome" in ua:
                await ctx.close()
                ctx = await self._launch(ua.replace("HeadlessChrome", "Chrome"))
            await ctx.route(AD_HOST_RE, lambda route: route.abort())
            ctx.on("close", lambda _: self._forget(ctx))
            self._ctx = ctx
            log.info("Browser started (channel=%s, headless=%s)", self.settings.browser_channel or "chromium", self.settings.headless)
            return ctx

    @staticmethod
    async def _probe_ua(ctx: BrowserContext) -> str | None:
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        try:
            return await page.evaluate("navigator.userAgent")
        finally:
            await page.close()

    def _forget(self, ctx: BrowserContext) -> None:
        if self._ctx is ctx:
            self._ctx = None
            log.warning("Browser context closed; it will be relaunched on next use")

    async def close(self) -> None:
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

    async def _new_page(self, events: _PageEvents, *, capture: bool) -> Page:
        ctx = await self.context()
        page = await ctx.new_page()
        self._job_pages += 1
        page.on("close", lambda _: self._page_closed())
        await page.expose_binding("__vgEvent", lambda _src, ev: events.handle(ev))
        await page.add_init_script(_INIT_JS.replace("__VG_CAPTURE__", "true" if capture else "false"))
        # Ad / click-through popups: close them immediately.
        page.on("popup", lambda p: asyncio.ensure_future(_safe_close(p)))
        return page

    def _page_closed(self) -> None:
        self._job_pages = max(0, self._job_pages - 1)

    async def _goto(self, page: Page, url: str) -> None:
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=self.settings.browser_timeout * 1000)
        except Exception as e:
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
                for sel in PLAY_SELECTORS:
                    try:
                        loc = frame.locator(sel).first
                        if await loc.is_visible(timeout=200):
                            await loc.click(timeout=1500)
                            return
                    except Exception:
                        continue
        if attempt in (2, 4):
            # Click the centre of the biggest video or iframe on the page.
            try:
                box = await page.evaluate(
                    """() => {
                        let best = null, area = 0;
                        for (const el of document.querySelectorAll('video, iframe')) {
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

    async def sniff(self, url: str, *, cancel: threading.Event) -> SniffResult:
        events = _PageEvents()
        found: list[MediaCandidate] = []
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
                )
                if kind in (MediaKind.HLS, MediaKind.DASH):
                    try:
                        body = await resp.text()
                    except Exception:
                        body = ""
                    info = inspect_manifest(kind, body, resp.url)
                    cand.is_master, cand.drm, cand.live = info.is_master, info.drm, info.live
                    segments.update(info.segments)
                found.append(cand)
                log.info("Sniffed %s %s", kind.value, resp.url[:200])
            except Exception as e:
                log.debug("response handler failed: %s", e)

        def track(resp: Response) -> None:
            task = asyncio.ensure_future(on_response(resp))
            pending.add(task)
            task.add_done_callback(pending.discard)

        page = await self._new_page(events, capture=False)
        page.on("response", track)
        try:
            await self._goto(page, url)
            loop = asyncio.get_running_loop()
            start = loop.time()
            deadline = start + self.settings.browser_timeout
            first_hit: float | None = None
            last_block_check = 0.0
            attempt = 0
            while loop.time() < deadline:
                if cancel.is_set():
                    raise JobCancelled()
                if events.drm or any(c.drm for c in found):
                    break
                now = loop.time()
                if found:
                    first_hit = first_hit or now
                    if now - first_hit >= SETTLE_SECONDS:
                        break
                elif events.mse_at and time.monotonic() - events.mse_at > MSE_GIVE_UP_SECONDS:
                    break
                elif not events.mse and now - start >= BLOCK_CHECK_AFTER and now - last_block_check >= 2:
                    # A bot check / login wall won't turn into a video by waiting.
                    last_block_check = now
                    if detect_block(await _eval_quiet(page, "document.title"),
                                    await _eval_quiet(page, "document.body ? document.body.innerText : ''")):
                        break
                if not found and attempt < 5 and now - start >= 1.5 * attempt:
                    await self._nudge(page, attempt)
                    attempt += 1
                await asyncio.sleep(0.5)

            if pending:
                await asyncio.wait(pending, timeout=5)
            title = await _eval_quiet(page, _TITLE_JS)
            ua = await _eval_quiet(page, "navigator.userAgent")
            cookies = await page.context.cookies()
            blocked = None
            if not found:
                blocked = detect_block(await _eval_quiet(page, "document.title"),
                                       await _eval_quiet(page, "document.body ? document.body.innerText : ''"))
        finally:
            await _safe_close(page)

        drm = events.drm or next((f"protected manifest {c.url[:120]}" for c in found if c.drm), None)
        return SniffResult(
            candidates=rank(found, segments),
            cookies=cookies,
            title=(title or "").strip() or None,
            user_agent=ua,
            drm=drm,
            mse=bool(events.mse),
            blocked=blocked,
        )

    async def capture(self, url: str, work_dir: Path, *, cancel: threading.Event, report: Report) -> CaptureResult:
        """Play the video and write every byte the player appends to MSE buffers."""
        work_dir.mkdir(parents=True, exist_ok=True)
        events = _PageEvents()
        tracks: dict[str, CapturedTrack] = {}

        def on_chunk(_src: Any, sb_id: str, mime: str, b64: str) -> None:
            data = base64.b64decode(b64)
            tr = tracks.get(sb_id)
            if tr is None:
                tr = tracks[sb_id] = CapturedTrack(mime=mime, index=len(tracks))
            if _is_init_segment(data):
                if tr._init == data:
                    return  # same init re-appended (seek / discontinuity): skip
                # New init = new rendition (ABR quality switch). Start a new part
                # so each part is a self-consistent stream; parts are joined later.
                if tr._fh:
                    tr._fh.close()
                ext = "webm" if tr.is_webm else "mp4"
                path = work_dir / f"track{tr.index}-part{len(tr.parts):03d}.{ext}"
                tr.parts.append(path)
                tr._fh = open(path, "wb")
                tr._init = data
            if tr._fh is None:
                return  # media data before any init segment is unusable
            tr._fh.write(data)
            tr.bytes += len(data)

        page = await self._new_page(events, capture=True)
        await page.expose_binding("__vgChunk", on_chunk)
        complete = False
        duration = None
        title = None
        try:
            await self._goto(page, url)
            loop = asyncio.get_running_loop()
            start = loop.time()
            last_bytes, last_change = 0, start
            attempt = 0
            while True:
                if cancel.is_set():
                    raise JobCancelled()
                if events.drm:
                    raise DRMProtectedError(events.drm)
                now = loop.time()
                state = await self._playback_state(page)
                total = sum(t.bytes for t in tracks.values())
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
                if not tracks:
                    if now - start > self.settings.browser_timeout:
                        raise NoMediaFoundError("The player never started streaming media.")
                    if attempt < 5 and now - start >= 2 * attempt:
                        await self._nudge(page, attempt)
                        attempt += 1
                elif now - last_change > CAPTURE_STALL_SECONDS:
                    log.warning("Capture stalled for %ss; stopping", CAPTURE_STALL_SECONDS)
                    break
                if now - start > self.settings.capture_timeout:
                    log.warning("Capture hit the %ss limit", self.settings.capture_timeout)
                    break
                await asyncio.sleep(1.0)
            title = await _eval_quiet(page, _TITLE_JS)
        finally:
            await _safe_close(page)
            for tr in tracks.values():
                if tr._fh:
                    tr._fh.close()
                    tr._fh = None

        usable = [t for t in tracks.values() if t.parts and t.bytes > 0]
        if not usable:
            raise NoMediaFoundError("Captured no media data from the player.")
        return CaptureResult(tracks=usable, title=(title or "").strip() or None, complete=complete, duration=duration)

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
