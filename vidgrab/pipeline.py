"""The resolver pipeline: cheapest method first, escalating only when needed.

1. yt-dlp on the page URL      (1,800+ site extractors + generic HTML scan)
2. headless-browser sniffing   (JS-built players, signed URLs, logins)
3. MediaSource capture         (blob: players with opaque segment requests)

DRM detected at any stage ends the job.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from . import capture as capture_mod
from . import engine
from .browser import BrowserManager
from .capture import Capture
from .config import Settings
from .errors import DRMProtectedError, JobCancelled, LoginRequiredError, NoMediaFoundError, VidgrabError
from .media import needs_login, safe_filename, to_netscape_cookies
from .models import Job, JobStatus
from .remux import mux_capture

log = logging.getLogger("vidgrab.pipeline")

MAX_CANDIDATES = 5


@dataclass
class JobContext:
    job: Job
    settings: Settings
    browser: BrowserManager
    cancel: threading.Event
    # Thread-safe; accepts Job field updates as keyword arguments.
    report: Callable[..., None]
    # What the browser extension saw in the user's own tab, if it sent this job.
    capture: Capture | None = None


@dataclass
class PipelineResult:
    files: list[Path]
    method: str
    title: str | None
    # A playlist/channel: {"url", "title"} per video, queued as separate jobs.
    entries: list[dict] = field(default_factory=list)

    @classmethod
    def from_download(cls, res: engine.DownloadResult, method: str, title: str | None = None) -> PipelineResult:
        if res.entries:
            return cls([], "playlist", res.title or title, res.entries)
        return cls(res.files, method, res.title or title)


async def _from_capture(ctx: JobContext, ytdlp, errors: list[str]) -> PipelineResult | None:
    cap, job = ctx.capture, ctx.job
    work_dir = ctx.settings.tmp_dir / job.id
    work_dir.mkdir(parents=True, exist_ok=True)
    cookiefile = work_dir / "browser-cookies.txt"
    cookiefile.write_text(to_netscape_cookies(cap.cookies), encoding="utf-8")
    ua = {"User-Agent": cap.user_agent} if cap.user_agent else {}
    if cap.title:
        ctx.report(title=cap.title)
    try:
        # a) yt-dlp on the page, as you: proper extractor, quality choice, metadata.
        ctx.report(status=JobStatus.RESOLVING, message="Trying yt-dlp with your browser session", progress=None)
        try:
            return PipelineResult.from_download(
                await ytdlp(job.url, cookiefile=cookiefile, headers=ua or None), "extension (yt-dlp)")
        except (engine.YtdlpUnsupported, engine.YtdlpFailed) as e:
            log.info("yt-dlp with browser session failed on %s: %s", job.url, e)
            errors.append(f"yt-dlp with your session: {e}")
        _check(ctx.cancel)

        # b) the streams the tab actually played.
        ctx.report(message="Checking the streams your browser played")
        cands = await asyncio.to_thread(capture_mod.inspect, cap, cookiefile)
        if drm := next((c for c in cands if c.drm), None):
            raise DRMProtectedError(f"protected manifest {drm.url[:120]}")
        for cand in cands[:MAX_CANDIDATES]:
            _check(ctx.cancel)
            headers = {**ua, **cand.headers}
            headers.setdefault("Referer", job.url)
            ctx.report(message=f"Downloading the {cand.kind.value.upper()} stream your browser played")
            try:
                res = await ytdlp(cand.url, headers=headers, cookiefile=cookiefile, title=cap.title, allow_live=False)
                return PipelineResult(res.files, f"extension-{cand.kind.value}", cap.title)
            except engine.LiveStreamSkipped:
                log.info("Skipped live stream %s", cand.url[:200])
            except (engine.YtdlpUnsupported, engine.YtdlpFailed) as e:
                log.info("Captured candidate failed %s: %s", cand.url[:200], e)
                errors.append(f"captured {cand.kind.value}: {e}")
        return None
    finally:
        cookiefile.unlink(missing_ok=True)


def _check(cancel: threading.Event) -> None:
    if cancel.is_set():
        raise JobCancelled()


async def run_pipeline(ctx: JobContext) -> PipelineResult:
    job, s = ctx.job, ctx.settings
    errors: list[str] = []
    work_dir = s.tmp_dir / job.id

    def ytdlp(url: str, **kw):
        return asyncio.to_thread(
            engine.download,
            url,
            s,
            job_id=job.id,
            quality=job.options.quality,
            report=ctx.report,
            cancel=ctx.cancel,
            **kw,
        )

    site = urlsplit(job.url).hostname or job.url
    login_hint: str | None = None

    # 0. Sent from the user's own browser: use that session first. It has
    # already passed the site's login / bot checks, so this usually just works.
    if ctx.capture:
        result = await _from_capture(ctx, ytdlp, errors)
        if result:
            return result
        _check(ctx.cancel)

    # 1. yt-dlp directly on the page
    ctx.report(status=JobStatus.RESOLVING, message="Trying yt-dlp extractors", progress=None)
    try:
        return PipelineResult.from_download(await ytdlp(job.url), "yt-dlp")
    except engine.YtdlpUnsupported as e:
        log.info("yt-dlp has no extractor for %s: %s", job.url, e)
        errors.append(f"yt-dlp: {e}")
    except engine.YtdlpFailed as e:
        log.info("yt-dlp failed on %s: %s", job.url, e)
        errors.append(f"yt-dlp: {e}")
        if needs_login(str(e)):
            login_hint = "yt-dlp: " + str(e)[:160]
        # 1b. the extractor exists but failed: retry with the session from
        # vidgrab's browser profile (what "Sign in" saves).
        _check(ctx.cancel)
        cookies = await ctx.browser.site_cookies(job.url)
        if cookies:
            ctx.report(message="Retrying yt-dlp with your signed-in browser session")
            work_dir.mkdir(parents=True, exist_ok=True)
            cookiefile = work_dir / "cookies.txt"
            cookiefile.write_text(to_netscape_cookies(cookies), encoding="utf-8")
            try:
                res = await ytdlp(job.url, cookiefile=cookiefile)
                return PipelineResult.from_download(res, "yt-dlp (signed in)")
            except engine.YtdlpFailed as e2:
                log.info("yt-dlp with profile cookies also failed: %s", e2)
                errors.append(f"yt-dlp with session: {e2}")
            finally:
                cookiefile.unlink(missing_ok=True)
    _check(ctx.cancel)

    # 2. headless browser: watch the network while the player starts
    ctx.report(status=JobStatus.RESOLVING, message="Loading page in browser to find the stream", progress=None)
    sniff = await ctx.browser.sniff(job.url, cancel=ctx.cancel)
    if sniff.drm:
        raise DRMProtectedError(sniff.drm)
    if sniff.blocked and not sniff.candidates and not sniff.mse:
        # A bot check or login wall, not the real page: say so rather than "no video".
        raise LoginRequiredError(site, f'page shows "{sniff.blocked}"')
    title = sniff.title
    if title:
        ctx.report(title=title)

    live_skipped = 0
    if sniff.candidates:
        work_dir.mkdir(parents=True, exist_ok=True)
        cookiefile = work_dir / "cookies.txt"
        cookiefile.write_text(to_netscape_cookies(sniff.cookies), encoding="utf-8")
        try:
            for cand in sniff.candidates[:MAX_CANDIDATES]:
                _check(ctx.cancel)
                headers = dict(cand.headers)
                if sniff.user_agent:
                    headers.setdefault("User-Agent", sniff.user_agent)
                headers.setdefault("Referer", job.url)
                ctx.report(message=f"Found {cand.kind.value.upper()} stream on page, downloading")
                try:
                    res = await ytdlp(cand.url, headers=headers, cookiefile=cookiefile, title=title, allow_live=False)
                    return PipelineResult(res.files, f"browser-{cand.kind.value}", title)
                except engine.LiveStreamSkipped:
                    log.info("Skipped live stream %s", cand.url[:200])
                    live_skipped += 1
                except (engine.YtdlpUnsupported, engine.YtdlpFailed) as e:
                    log.info("Candidate failed %s: %s", cand.url[:200], e)
                    errors.append(f"{cand.kind.value} {cand.url[:80]}: {e}")
        finally:
            cookiefile.unlink(missing_ok=True)  # session cookies; don't leave them lying around

    # 3. MediaSource capture
    if sniff.mse:
        ffmpeg = s.ffmpeg
        if not ffmpeg:
            raise VidgrabError("ffmpeg is required for stream capture but wasn't found on PATH")
        ctx.report(message="Capturing stream from the player (runs at playback speed)", progress=0.0)
        capture = await ctx.browser.capture(job.url, work_dir / "capture", cancel=ctx.cancel, report=ctx.report)
        title = capture.title or title
        ctx.report(status=JobStatus.PROCESSING, message="Muxing captured stream", speed=None, eta=None)
        stem = s.download_dir / f"{safe_filename(title, escape=False)} [{job.id[:8]}]"
        out = await mux_capture(ffmpeg, capture.tracks, work_dir / "capture", stem, ctx.cancel)
        method = "mse-capture" if capture.complete else "mse-capture (incomplete: player stopped early)"
        return PipelineResult([out], method, title)

    if login_hint:
        raise LoginRequiredError(site, login_hint)
    if live_skipped:
        errors.append(f"skipped {live_skipped} live stream(s) on the page, which are usually ads; the player may need a click on a server/source button first")
    detail = "; ".join(errors) or "the page never requested a video stream"
    raise NoMediaFoundError(f"No downloadable video found ({detail})")
