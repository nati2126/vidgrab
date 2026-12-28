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
from . import engine, follow
from .browser import BrowserManager, CapturedTrack
from .capture import Capture
from .config import Settings
from .errors import DRMProtectedError, JobCancelled, LoginRequiredError, NoMediaFoundError, VidgrabError
from .media import (
    KEEP_LOOKING_UNDER,
    RankHints,
    classify,
    needs_login,
    safe_filename,
    save_memory_manifests,
    to_netscape_cookies,
)
from .models import Job, JobStatus
from .remux import FFmpegError, media_duration, mux_capture
from .sites import SiteMemory, SiteRecord, Trace, site_key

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
    # Per-site memory of what worked; None disables it (e.g. one-off CLI runs).
    sites: SiteMemory | None = None


@dataclass
class PipelineResult:
    files: list[Path]
    method: str
    title: str | None
    # A playlist/channel: {"url", "title"} per video, queued as separate jobs.
    entries: list[dict] = field(default_factory=list)
    impersonated: bool = False
    # The stream address the video was downloaded from, when the page's media
    # was used (site memory learns which server serves the site's videos).
    media_url: str | None = None
    warning: str | None = None  # the file isn't whole

    @classmethod
    def from_download(cls, res: engine.DownloadResult, method: str, title: str | None = None) -> PipelineResult:
        if res.entries:
            return cls([], "playlist", res.title or title, res.entries, res.impersonated)
        return cls(res.files, method, res.title or title, impersonated=res.impersonated, warning=res.warning)


async def _fetch_candidate(ytdlp, cand, **kw) -> engine.DownloadResult:
    """Download a stream the page played. Some CDNs refuse anything that
    doesn't connect like a browser (403); those get one more try connecting
    like one, as the yt-dlp stage does for pages behind bot protection."""
    try:
        return await ytdlp(cand.url, **kw)
    except engine.YtdlpFailed as e:
        if "403" not in str(e) or not engine.impersonation_available():
            raise
        log.info("Stream refused (403); retrying as a browser: %s", cand.url[:160])
        return await ytdlp(cand.url, impersonate=True, **kw)


async def _from_capture(ctx: JobContext, ytdlp, errors: list[str]) -> PipelineResult | None:
    cap, job = ctx.capture, ctx.job
    work_dir = ctx.settings.tmp_dir / job.id
    work_dir.mkdir(parents=True, exist_ok=True)
    cookiefile = work_dir / "browser-cookies.txt"
    cookiefile.write_text(to_netscape_cookies(cap.cookies), encoding="utf-8")
    ua = {"User-Agent": cap.user_agent} if cap.user_agent else {}
    if cap.title:
        ctx.report(title=cap.title)
    if cap.drm:
        raise DRMProtectedError("the player in your tab uses DRM (Encrypted Media Extensions)")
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

        # b) the streams the tab actually played, and what its player said it
        # plays (including playlists it built in memory).
        ctx.report(message="Checking the streams your browser played")
        cap.candidates = save_memory_manifests(cap.manifests, job.url, work_dir / "manifests",
                                               {"Referer": job.url, **ua}) + cap.candidates
        hints = RankHints(player_duration=cap.duration,
                          known_hosts=ctx.sites.recall(job.url).media_hosts if ctx.sites else [])
        cands = await asyncio.to_thread(capture_mod.inspect, cap, cookiefile, hints=hints)
        if drm := next((c for c in cands if c.drm), None):
            raise DRMProtectedError(f"protected manifest {drm.url[:120]}")
        for cand in cands[:MAX_CANDIDATES]:
            _check(ctx.cancel)
            headers = {**ua, **cand.headers}
            headers.setdefault("Referer", job.url)
            ctx.report(message=f"Downloading the {cand.kind.value.upper()} stream your browser played")
            try:
                res = await _fetch_candidate(ytdlp, cand, headers=headers, cookiefile=cookiefile, title=cap.title,
                                             allow_live=False)
                return PipelineResult(res.files, f"extension-{cand.kind.value}", cap.title, media_url=cand.url,
                                      warning=res.warning)
            except engine.LiveStreamSkipped:
                log.info("Skipped live stream %s", cand.url[:200])
            except (engine.YtdlpUnsupported, engine.YtdlpFailed) as e:
                log.info("Captured candidate failed %s: %s", cand.url[:200], e)
                errors.append(f"captured {cand.kind.value}: {e}")

        # c) follow the bytes your tab's player played: fetch its pieces directly, as you.
        if cap.played and cap.duration:
            plans = follow.plans_from_evidence(cap.played, duration=cap.duration, buffered=cap.buffered)
            if plans:
                try:
                    return await _extension_follow(ctx, plans, cookiefile, ua)
                except (follow.PlanFailed, FFmpegError) as e:
                    _check(ctx.cancel)
                    log.info("Following your player's bytes failed on %s: %s", job.url, e)
                    errors.append(f"following your player's bytes: {e}")
        return None
    finally:
        cookiefile.unlink(missing_ok=True)


async def _extension_follow(ctx: JobContext, plans: list[follow.TrackPlan], cookiefile: Path,
                            ua: dict[str, str]) -> PipelineResult:
    job, s, cap = ctx.job, ctx.settings, ctx.capture
    ffmpeg = s.ffmpeg
    if not ffmpeg:
        raise VidgrabError("ffmpeg is required to put the stream together but wasn't found on PATH")
    work_dir = s.tmp_dir / job.id / "follow"
    ctx.report(status=JobStatus.DOWNLOADING, progress=0.0,
               message="Downloading the pieces your browser's player played, directly")
    get = capture_mod.http_getter(cookiefile, {"Referer": job.url, **ua})
    q = job.options.quality
    done = await follow.fetch_tracks(plans, work_dir, get, report=ctx.report, cancel=ctx.cancel,
                                     connections=s.connections, max_height=int(q) if q.isdigit() else None)
    _check(ctx.cancel)
    tracks = [CapturedTrack(mime=p.mime, index=i, parts=[out], bytes=out.stat().st_size)
              for i, (p, out) in enumerate(done)]
    ctx.report(status=JobStatus.PROCESSING, message="Muxing downloaded stream", speed=None, eta=None)
    title = cap.title
    stem = s.download_dir / f"{safe_filename(title, escape=False)} [{job.id[:8]}]"
    out = await mux_capture(ffmpeg, tracks, work_dir, stem, ctx.cancel)
    got = await media_duration(ffmpeg, out)
    if got is None or got < 0.9 * cap.duration:
        out.unlink(missing_ok=True)
        raise follow.PlanFailed(f"got {got or 0:.0f}s of a {cap.duration:.0f}s video")
    return PipelineResult([out], "extension (follow-the-bytes)", title)


def _likely_needs_browser(url: str) -> bool:
    """Not a direct media link, and no yt-dlp extractor made for the site:
    yt-dlp's generic scan often finds nothing on such pages."""
    return classify(url, None) is None and not engine.has_site_extractor(url)


_background: set[asyncio.Task] = set()  # strong refs, so pending tasks aren't garbage-collected


async def _warm_browser_if_needed(ctx: JobContext) -> None:
    try:
        if await asyncio.to_thread(_likely_needs_browser, ctx.job.url):
            await ctx.browser.warm_up()
    except Exception as e:
        log.debug("Browser warm-up skipped: %s", e)


async def _capture(ctx: JobContext, title: str | None, session=None) -> PipelineResult:
    """Play the video and record what the player appends. If the player's
    sources can be worked out along the way (follow the bytes), stop and
    download them directly; if that doesn't hold up, record in real time."""
    job, s = ctx.job, ctx.settings
    work_dir = s.tmp_dir / job.id
    ffmpeg = s.ffmpeg
    if not ffmpeg:
        if session:
            await session.close()
        raise VidgrabError("ffmpeg is required for stream capture but wasn't found on PATH")
    ctx.report(message="Capturing stream from the player (runs at playback speed)", progress=0.0)
    cap = await ctx.browser.capture(job.url, work_dir / "capture", cancel=ctx.cancel, report=ctx.report,
                                    session=session)
    title = cap.title or title
    if cap.plans:
        try:
            return await _follow_the_bytes(ctx, cap, ffmpeg, title)
        except (follow.PlanFailed, FFmpegError) as e:
            _check(ctx.cancel)
            log.info("Following the bytes failed on %s: %s", job.url, e)
            ctx.report(status=JobStatus.RESOLVING, progress=0.0,
                       message="Couldn't fetch the stream's pieces directly; capturing at playback speed instead")
            cap = await ctx.browser.capture(job.url, work_dir / "capture-rt", cancel=ctx.cancel, report=ctx.report,
                                            follow_bytes=False)
            title = cap.title or title
    ctx.report(status=JobStatus.PROCESSING, message="Muxing captured stream", speed=None, eta=None)
    stem = s.download_dir / f"{safe_filename(title, escape=False)} [{job.id[:8]}]"
    out = await mux_capture(ffmpeg, cap.tracks, work_dir, stem, ctx.cancel)
    method = "mse-capture" if cap.complete else "mse-capture (incomplete: player stopped early)"
    return PipelineResult([out], method, title)


async def _follow_the_bytes(ctx: JobContext, cap, ffmpeg: str, title: str | None) -> PipelineResult:
    job, s = ctx.job, ctx.settings
    work_dir = s.tmp_dir / job.id / "follow"
    ctx.report(status=JobStatus.DOWNLOADING, progress=0.0,
               message="Found where the player's data comes from; downloading it directly")
    q = job.options.quality
    tracks = await ctx.browser.fetch_plans(cap.plans, work_dir, cancel=ctx.cancel, report=ctx.report,
                                           connections=s.connections, max_height=int(q) if q.isdigit() else None)
    _check(ctx.cancel)
    ctx.report(status=JobStatus.PROCESSING, message="Muxing downloaded stream", speed=None, eta=None)
    stem = s.download_dir / f"{safe_filename(title, escape=False)} [{job.id[:8]}]"
    out = await mux_capture(ffmpeg, tracks, work_dir, stem, ctx.cancel)
    if cap.duration:
        got = await media_duration(ffmpeg, out)
        if got is None or got < 0.9 * cap.duration:
            out.unlink(missing_ok=True)
            raise follow.PlanFailed(f"got {got or 0:.0f}s of a {cap.duration:.0f}s video")
    return PipelineResult([out], "follow-the-bytes", title)


def _check(cancel: threading.Event) -> None:
    if cancel.is_set():
        raise JobCancelled()


async def run_pipeline(ctx: JobContext) -> PipelineResult:
    """Resolve and download one job, using and updating per-site memory."""
    trace = Trace()
    mem = ctx.sites.recall(ctx.job.url) if ctx.sites else None
    try:
        result = await _resolve(ctx, mem, trace)
    except (JobCancelled, asyncio.CancelledError, DRMProtectedError, LoginRequiredError):
        raise
    except VidgrabError:
        if ctx.sites and trace.used_memory:
            ctx.sites.unlearn(ctx.job.url)  # what worked before didn't this time
        raise
    if ctx.sites:
        trace.impersonated = result.impersonated
        trace.media_url = result.media_url
        ctx.sites.learn(ctx.job.url, result.method, trace)
    return result


async def _ytdlp_stage(ctx: JobContext, ytdlp, errors: list[str], trace: Trace, *,
                       signed_in_first: bool, impersonate: bool) -> tuple[PipelineResult | None, str | None]:
    """yt-dlp on the page, plain and with the browser profile's session.
    Returns (result, None) on success, else (None, a sign-in hint or None)."""
    job = ctx.job
    work_dir = ctx.settings.tmp_dir / job.id

    async def signed_in() -> PipelineResult | None:
        cookies = await ctx.browser.site_cookies(job.url)
        if not cookies:
            return None
        ctx.report(status=JobStatus.RESOLVING, message="Trying yt-dlp with your signed-in browser session")
        work_dir.mkdir(parents=True, exist_ok=True)
        cookiefile = work_dir / "cookies.txt"
        cookiefile.write_text(to_netscape_cookies(cookies), encoding="utf-8")
        try:
            res = await ytdlp(job.url, cookiefile=cookiefile, impersonate=impersonate)
            return PipelineResult.from_download(res, "yt-dlp (signed in)")
        except engine.YtdlpFailed as e:
            log.info("yt-dlp with profile cookies failed: %s", e)
            errors.append(f"yt-dlp with session: {e}")
            return None
        finally:
            cookiefile.unlink(missing_ok=True)

    if signed_in_first:
        if result := await signed_in():
            return result, None
        _check(ctx.cancel)

    ctx.report(status=JobStatus.RESOLVING, message="Trying yt-dlp extractors", progress=None)
    try:
        return PipelineResult.from_download(await ytdlp(job.url, impersonate=impersonate), "yt-dlp"), None
    except engine.YtdlpUnsupported as e:
        log.info("yt-dlp has no extractor for %s: %s", job.url, e)
        errors.append(f"yt-dlp: {e}")
        trace.ytdlp_failed = True
        return None, None
    except engine.YtdlpFailed as e:
        log.info("yt-dlp failed on %s: %s", job.url, e)
        errors.append(f"yt-dlp: {e}")
        trace.ytdlp_failed = True
        login_hint = "yt-dlp: " + str(e)[:160] if needs_login(str(e)) else None
        # The extractor exists but failed: retry with the session from
        # vidgrab's browser profile (what "Sign in" saves).
        _check(ctx.cancel)
        if not signed_in_first and (result := await signed_in()):
            return result, None
        return None, login_hint


async def _resolve(ctx: JobContext, mem: SiteRecord | None, trace: Trace) -> PipelineResult:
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

    skip_ytdlp = bool(mem and mem.skip_ytdlp())
    ytdlp_kw = {
        "signed_in_first": bool(mem and mem.route == "ytdlp-signed-in"),
        "impersonate": bool(mem and mem.impersonate),
    }
    if ytdlp_kw["signed_in_first"] or ytdlp_kw["impersonate"]:
        trace.used_memory = mem.route

    if skip_ytdlp:
        # 1'. Remembered: yt-dlp doesn't work here, the browser does. Skip ahead
        # (straight to capture if that's what worked), and try yt-dlp only if
        # the browser comes up empty this time.
        trace.used_memory = mem.route
        log.info("Site memory for %s: %s worked, yt-dlp failed %d times", mem.site, mem.route, mem.ytdlp_failures)
        ctx.report(status=JobStatus.RESOLVING, progress=None,
                   message=f"Going straight to the browser (remembered: yt-dlp doesn't work on {mem.site})")
        if mem.route in ("bytes", "capture"):
            try:
                return await _capture(ctx, None)
            except NoMediaFoundError as e:
                log.info("Remembered capture found nothing on %s: %s", job.url, e)
                errors.append(f"capture: {e}")
            _check(ctx.cancel)
    else:
        # 1. yt-dlp directly on the page. Meanwhile, start the browser if step 2
        # looks likely, so it's ready if yt-dlp comes up empty.
        warm = asyncio.ensure_future(_warm_browser_if_needed(ctx))
        _background.add(warm)
        warm.add_done_callback(_background.discard)
        result, login_hint = await _ytdlp_stage(ctx, ytdlp, errors, trace, **ytdlp_kw)
        if result:
            return result
        _check(ctx.cancel)

    # 2. headless browser: watch the network while the player starts
    ctx.report(status=JobStatus.RESOLVING, message="Loading page in browser to find the stream", progress=None)
    # The page records its player from the start: if it only has a MediaSource
    # player, capture carries on with the same page (sniff.session).
    allow_ads = bool(mem and mem.allow_ads)
    sniff = await ctx.browser.sniff(job.url, cancel=ctx.cancel, record_to=work_dir / "capture",
                                    known_hosts=mem.media_hosts if mem else None, allow_ads=allow_ads)
    if sniff.adblock_wall and not allow_ads:
        # "Ad blocker detected": the player won't play while ads are blocked.
        # Let this page load its ads; ranking still tells the film from them.
        if sniff.session:
            await sniff.session.close()
        ctx.report(message="The player won't play with ads blocked; loading the page again with ads allowed")
        sniff = await ctx.browser.sniff(job.url, cancel=ctx.cancel, record_to=work_dir / "capture",
                                        known_hosts=mem.media_hosts if mem else None, allow_ads=True)
        trace.allow_ads = True
    if allow_ads or trace.allow_ads:
        # With its ads let in, the page plays plenty of them: a short clip or
        # one in a hidden frame is never the video, so never the download.
        sniff.candidates = [c for c in sniff.candidates
                            if not (c.hidden or (c.duration and c.duration < KEEP_LOOKING_UNDER))]
        if not sniff.candidates and not sniff.embeds:
            errors.append("the player only plays after its ads, and vidgrab found only the ads "
                          "(try the browser extension: play the video in Chrome, then send it to vidgrab)")
    if sniff.drm:
        raise DRMProtectedError(sniff.drm)
    if sniff.blocked and not sniff.candidates and not sniff.mse and not sniff.embeds:
        # A bot check or login wall, not the real page: say so rather than "no video".
        raise LoginRequiredError(site, f'page shows "{sniff.blocked}"')
    title = sniff.title
    if title:
        ctx.report(title=title)

    live_skipped = 0
    session = sniff.session  # closed below unless capture takes it over
    try:
        if sniff.embeds or sniff.candidates:
            work_dir.mkdir(parents=True, exist_ok=True)
            cookiefile = work_dir / "cookies.txt"
            cookiefile.write_text(to_netscape_cookies(sniff.cookies), encoding="utf-8")
        # 2a. A player embedded from another site that yt-dlp knows: its
        # extractor gives the proper streams, qualities and metadata. Many embed
        # hosts only play on the page they're embedded in, so send it as Referer.
        for embed in sniff.embeds:
            _check(ctx.cancel)
            host = urlsplit(embed).hostname or embed
            ctx.report(message=f"Found a player embedded from {host}; downloading it with yt-dlp")
            try:
                res = await ytdlp(embed, headers={"Referer": job.url}, cookiefile=cookiefile)
                return PipelineResult.from_download(res, f"embed ({site_key(embed)})", title)
            except (engine.YtdlpUnsupported, engine.YtdlpFailed) as e:
                log.info("Embedded player %s failed: %s", embed[:200], e)
                errors.append(f"embedded {host}: {e}")
        if sniff.candidates:
            for cand in sniff.candidates[:MAX_CANDIDATES]:
                _check(ctx.cancel)
                headers = dict(cand.headers)
                if sniff.user_agent:
                    headers.setdefault("User-Agent", sniff.user_agent)
                headers.setdefault("Referer", job.url)
                ctx.report(message=f"Found {cand.kind.value.upper()} stream on page, downloading")
                try:
                    res = await _fetch_candidate(ytdlp, cand, headers=headers, cookiefile=cookiefile, title=title,
                                                 allow_live=False)
                    return PipelineResult(res.files, f"browser-{cand.kind.value}", title, media_url=cand.url,
                                          warning=res.warning)
                except engine.LiveStreamSkipped:
                    log.info("Skipped live stream %s", cand.url[:200])
                    live_skipped += 1
                except (engine.YtdlpUnsupported, engine.YtdlpFailed) as e:
                    log.info("Candidate failed %s: %s", cand.url[:200], e)
                    errors.append(f"{cand.kind.value} {cand.url[:80]}: {e}")

        # 3. MediaSource capture (following the bytes where it can)
        if sniff.mse:
            session, handed = None, session
            return await _capture(ctx, title, session=handed)
    finally:
        (work_dir / "cookies.txt").unlink(missing_ok=True)  # session cookies; don't leave them lying around
        if session:
            await session.close()

    if skip_ytdlp:
        # Memory was wrong this time: yt-dlp is all that's left to try.
        result, login_hint = await _ytdlp_stage(ctx, ytdlp, errors, trace, **ytdlp_kw)
        if result:
            return result

    if login_hint:
        raise LoginRequiredError(site, login_hint)
    if live_skipped:
        errors.append(f"skipped {live_skipped} live stream(s) on the page, which are usually ads; the player may need a click on a server/source button first")
    detail = "; ".join(errors) or "the page never requested a video stream"
    raise NoMediaFoundError(f"No downloadable video found ({detail})")
