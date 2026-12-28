"""yt-dlp wrapper. Used both for the page URL itself (fast path) and for media
URLs the browser sniffer finds (with the page's headers and cookies)."""

from __future__ import annotations

import functools
import logging
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit
from urllib.request import url2pathname

import yt_dlp
from yt_dlp.networking.exceptions import RequestError
from yt_dlp.networking.impersonate import ImpersonateTarget
from yt_dlp.utils import DownloadError, ReExtractInfo, UnsupportedError, match_filter_func, sanitize_url

from . import fastdl, streamdl
from .config import Settings
from .errors import DRMProtectedError, JobCancelled, VidgrabError
from .media import safe_filename
from .models import JobStatus

log = logging.getLogger("vidgrab.engine")
ytdlp_log = logging.getLogger("vidgrab.yt-dlp")

Report = Callable[..., None]


class YtdlpUnsupported(VidgrabError):
    """No yt-dlp extractor (including the generic one) could find media."""


class YtdlpFailed(VidgrabError):
    pass


class LiveStreamSkipped(YtdlpFailed):
    pass


@dataclass
class DownloadResult:
    files: list[Path]
    title: str | None
    # Set instead of `files` when the URL was a playlist/channel: one
    # {"url", "title"} per video, to be queued as separate jobs.
    entries: list[dict[str, Any]] = field(default_factory=list)
    # yt-dlp had to connect like a browser (bot protection).
    impersonated: bool = False
    # The file plays but isn't whole (e.g. pieces the server never gave).
    warning: str | None = None


@functools.cache
def js_runtimes() -> dict[str, dict[str, str]]:
    runtimes: dict[str, dict[str, str]] = {"deno": {}, "node": {}}
    try:
        from deno import find_deno_bin

        runtimes["deno"] = {"path": str(find_deno_bin())}
    except Exception:  # not installed, or no binary for this platform
        pass
    return runtimes


class _Logger:
    def debug(self, msg: str) -> None:
        # yt-dlp routes info-level output through debug() prefixed with "[debug] " only for real debug.
        (ytdlp_log.debug if msg.startswith("[debug] ") else ytdlp_log.info)(msg)

    def info(self, msg: str) -> None:
        ytdlp_log.info(msg)

    def warning(self, msg: str) -> None:
        ytdlp_log.warning(msg)

    def error(self, msg: str) -> None:
        ytdlp_log.error(msg)


_DRM_MSG = re.compile(r"\bDRM[ -]protected\b", re.I)
_SUBTITLE_MSG = re.compile(r"subtitle", re.I)
# yt-dlp's hint that a site's bot protection (e.g. Cloudflare) rejected its
# plain HTTP client and a browser-like TLS/HTTP2 fingerprint would be accepted.
_IMPERSONATE_MSG = re.compile(r"impersonat|anti-bot challenge", re.I)


def wants_impersonation(msg: str) -> bool:
    return bool(_IMPERSONATE_MSG.search(msg))


@functools.cache
def impersonation_available() -> bool:
    try:
        with yt_dlp.YoutubeDL({"quiet": True}) as y:
            return y._impersonate_target_available(ImpersonateTarget())
    except Exception:
        return False


@functools.cache
def _site_extractors() -> tuple[type, ...]:
    from yt_dlp.extractor import gen_extractor_classes

    return tuple(ie for ie in gen_extractor_classes() if ie.ie_key() != "Generic")


def has_site_extractor(url: str) -> bool:
    """Whether yt-dlp has an extractor written for this site, rather than only
    its generic page scan. Blocking (~1 s the first time, then milliseconds)."""
    return any(ie.suitable(url) for ie in _site_extractors())


def is_drm_message(msg: str) -> bool:
    # Match yt-dlp's wording, not just "drm": error messages embed the URL.
    return bool(_DRM_MSG.search(msg))


def format_selector(quality: str) -> str:
    if quality == "audio":
        return "ba/b"
    if quality == "best":
        return "bv*+ba/b"
    h = int(quality)
    # Prefer <= requested height; if nothing qualifies, take the smallest available.
    return f"bv*[height<={h}]+ba/b[height<={h}]/wv*+ba/w"


def _base_options(settings: Settings, cookiefile: Path | None = None) -> dict[str, Any]:
    opts: dict[str, Any] = {
        "quiet": True,
        "noprogress": True,
        "no_color": True,
        "logger": _Logger(),
        "socket_timeout": 30,
        "extractor_retries": 3,
        # yt-dlp needs a JavaScript runtime for YouTube: the Deno that comes
        # with vidgrab (the `deno` package), else one on PATH.
        "js_runtimes": js_runtimes(),
        "noplaylist": True,  # a watch URL that's also in a playlist means just that video
        "extract_flat": "in_playlist",  # a playlist URL is listed, not downloaded in one job
        "playlistend": settings.max_playlist_items,
    }
    if settings.ffmpeg:
        opts["ffmpeg_location"] = settings.ffmpeg  # also the copy `vidgrab setup` fetched
    if cookiefile:
        opts["cookiefile"] = str(cookiefile)
    elif settings.cookies_from_browser:
        opts["cookiesfrombrowser"] = (settings.cookies_from_browser,)
    return opts


def build_options(
    settings: Settings,
    *,
    job_id: str,
    quality: str,
    report: Report,
    cancel: threading.Event,
    headers: dict[str, str] | None = None,
    cookiefile: Path | None = None,
    title: str | None = None,
    allow_live: bool = True,
    subtitles: bool = True,
    impersonate: bool = False,
    stream: streamdl.StreamState | None = None,
) -> dict[str, Any]:
    described = False

    def progress_hook(d: dict[str, Any]) -> None:
        nonlocal described
        if cancel.is_set():
            raise JobCancelled()
        if d["status"] == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            done = d.get("downloaded_bytes")
            progress = None
            if total and done is not None:
                progress = min(1.0, done / total)
            elif d.get("fragment_count") and d.get("fragment_index") is not None:
                progress = min(1.0, d["fragment_index"] / d["fragment_count"])
            info = d.get("info_dict") or {}
            if not described:
                # The title and picture show up while it downloads, not only at the end.
                described = True
                about = {"thumbnail": info.get("thumbnail"), "duration": info.get("duration")}
                if not title and info.get("title"):
                    about["title"] = info["title"]
                report(**{k: v for k, v in about.items() if v})
            what = "audio" if info.get("vcodec") == "none" else "video"
            report(
                status=JobStatus.DOWNLOADING,
                message=f"Downloading {what} ({info.get('format_id') or 'stream'})",
                progress=progress,
                speed=d.get("speed"),
                eta=d.get("eta"),
                downloaded_bytes=done,
                total_bytes=int(total) if total else None,
            )

    def postprocessor_hook(d: dict[str, Any]) -> None:
        if cancel.is_set():
            raise JobCancelled()
        if d["status"] == "started":
            report(status=JobStatus.PROCESSING, message=f"Post-processing: {d['postprocessor']}", eta=None, speed=None)

    if title:
        outtmpl = f"{safe_filename(title)} [{job_id[:8]}].%(ext)s"
    else:
        outtmpl = "%(title).150B [%(id)s].%(ext)s"

    opts = _base_options(settings, cookiefile)
    opts.update({
        "format": format_selector(quality),
        "merge_output_format": "mp4/mkv",
        "outtmpl": {"default": outtmpl, "pl_thumbnail": ""},
        "paths": {"home": str(settings.download_dir), "temp": str(settings.download_tmp_dir / job_id)},
        "windowsfilenames": True,
        "continuedl": True,
        "retries": 10,
        "fragment_retries": 10,
        "file_access_retries": 5,
        "retry_sleep_functions": {"http": lambda n: min(30, 2**n), "fragment": lambda n: min(30, 2**n)},
        "concurrent_fragment_downloads": settings.connections,
        fastdl.CANCEL_PARAM: cancel,
        streamdl.CONNECTIONS_PARAM: settings.stream_connections,
        streamdl.STATE_PARAM: stream or streamdl.StreamState(),
        "progress_hooks": [progress_hook],
        "postprocessor_hooks": [postprocessor_hook],
    })

    # Same order as yt-dlp's own CLI: extract audio, subtitles, metadata, thumbnail.
    pps: list[dict[str, Any]] = []
    if quality == "audio":
        pps.append({"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "0"})
    if settings.embed_extras:
        langs = [x.strip() for x in settings.sub_langs.split(",") if x.strip()]
        if subtitles and langs and quality != "audio":
            opts["writesubtitles"] = True
            opts["subtitleslangs"] = langs
            pps.append({"key": "FFmpegEmbedSubtitle", "already_have_subtitle": False})
        pps.append({"key": "FFmpegMetadata", "add_chapters": True, "add_metadata": True, "add_infojson": False})
        opts["writethumbnail"] = True
        pps.append({"key": "EmbedThumbnail", "already_have_thumbnail": False})
    if pps:
        opts["postprocessors"] = pps

    if impersonate:
        # Connect like a real browser (curl_cffi): any available target, for every
        # request, and let the generic extractor use it too (it doesn't by default).
        opts["impersonate"] = ImpersonateTarget()
        opts["extractor_args"] = {"generic": {"impersonate": [""]}}
    if not allow_live:
        # Streams of unknown status still pass (the `?`); only confirmed live ones are skipped.
        opts["match_filter"] = match_filter_func(["live_status!=?is_live"])
    if headers:
        opts["http_headers"] = headers
    return opts


def _collect_files(info: dict[str, Any] | None) -> list[Path]:
    if not info:
        return []
    files: list[Path] = []
    for entry in info.get("entries") or []:
        files.extend(_collect_files(entry))
    for rd in info.get("requested_downloads") or []:
        fp = rd.get("filepath") or rd.get("_filename")
        if fp and Path(fp).exists():
            files.append(Path(fp))
    if not files and info.get("filepath") and Path(info["filepath"]).exists():
        files.append(Path(info["filepath"]))
    return list(dict.fromkeys(files))


def _entry_url(entry: dict[str, Any]) -> str | None:
    for key in ("webpage_url", "url"):
        u = entry.get(key)
        if isinstance(u, str) and u.startswith(("http://", "https://")):
            return u
    return None


def _playlist_entries(info: dict[str, Any], source_url: str) -> list[dict[str, Any]] | None:
    """The videos of a flat-extracted playlist, or None if `info` is a single video.
    Entries that point back at `source_url` are dropped: queueing them would
    expand the same page again, forever."""
    if info.get("_type") not in ("playlist", "multi_video") and "entries" not in info:
        return None
    source = _same_page_key(source_url)
    out = []
    for e in info.get("entries") or []:
        if e and (u := _entry_url(e)) and _same_page_key(u) != source:
            out.append({"url": u, "title": e.get("title"), "duration": e.get("duration")})
    return out


def _same_page_key(url: str) -> str:
    return url.split("#", 1)[0].rstrip("/").lower()


# yt-dlp param: the file: URLs a job may open (playlists vidgrab saved itself).
OWN_FILES_PARAM = "_vidgrab_own_files"


def _own_playlists(url: str) -> frozenset[str]:
    """The saved playlist `url` and the ones saved with it (a master playlist
    refers to its variants), as unquoted file: URLs."""
    folder = Path(url2pathname(urlsplit(url).path)).parent
    return frozenset(unquote(p.as_uri()) for p in folder.glob("playlist*") if p.suffix in (".m3u8", ".mpd"))


class _YoutubeDL(yt_dlp.YoutubeDL):
    """Sends plain HTTP(S) files through the multi-connection downloader, and
    opens no local files but vidgrab's own saved playlists: a playlist fetched
    from the web may list file: addresses, including network shares."""

    def urlopen(self, req):
        url = sanitize_url(req if isinstance(req, str) else getattr(req, "url", None) or req.get_full_url())
        if urlsplit(url).scheme == "file" and unquote(url) not in self.params.get(OWN_FILES_PARAM, ()):
            raise RequestError("refused: the page's playlist points at a local file")
        return super().urlopen(req)

    def dl(self, name, info, subtitle=False, test=False):
        if subtitle or test or name == "-":
            return super().dl(name, info, subtitle, test)
        if fastdl.suitable(info, self.params):
            fd = fastdl.ParallelHttpFD(self, self.params)
        elif cls := streamdl.downloader_for(info, self.params):
            fd = cls(self, self.params)
        else:
            return super().dl(name, info, subtitle, test)
        for hook in self._progress_hooks:
            fd.add_progress_hook(hook)
        new_info = self._copy_infodict(info)
        if new_info.get("http_headers") is None:
            new_info["http_headers"] = self._calc_headers(new_info)
        return fd.download(name, new_info, subtitle)


# What the quality picker just looked up, so the download that follows it
# doesn't extract the same page again (seconds on YouTube). Single use, short-lived.
_PROBE_TTL = 600.0
_probed: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
_probed_lock = threading.Lock()


def _remember_probe(url: str, info: dict[str, Any]) -> None:
    clean = yt_dlp.YoutubeDL.sanitize_info(info, remove_private_keys=True)
    with _probed_lock:
        _probed[url] = (time.monotonic(), clean)
        _probed.move_to_end(url)
        while len(_probed) > 16:
            _probed.popitem(last=False)


def _recall_probe(url: str) -> dict[str, Any] | None:
    with _probed_lock:
        item = _probed.pop(url, None)
    if item and time.monotonic() - item[0] < _PROBE_TTL:
        return item[1]
    return None


def _run(
    url: str, opts: dict[str, Any], cancel: threading.Event, *, download: bool, info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    try:
        with _YoutubeDL(opts) as ydl:
            if info is not None:
                try:
                    return ydl.process_ie_result(info, download=download) or {}
                except (DownloadError, ReExtractInfo) as e:
                    if cancel.is_set():
                        raise
                    log.info("Looked-up info for %s didn't work (%s); extracting again", url, e)
            return ydl.extract_info(url, download=download) or {}
    except (JobCancelled, streamdl.StreamIncomplete):
        raise
    except DownloadError as e:
        if cancel.is_set():
            raise JobCancelled() from e
        cause = e.exc_info[1] if e.exc_info else None
        msg = str(e).removeprefix("ERROR: ").strip()
        if is_drm_message(msg):
            raise DRMProtectedError("reported by yt-dlp") from e
        if isinstance(cause, UnsupportedError):
            raise YtdlpUnsupported(msg) from e
        raise YtdlpFailed(msg) from e
    except Exception as e:
        if cancel.is_set():
            raise JobCancelled() from e
        log.exception("yt-dlp crashed on %s", url)
        raise YtdlpFailed(f"{type(e).__name__}: {e}") from e


def download(
    url: str,
    settings: Settings,
    *,
    job_id: str,
    quality: str,
    report: Report,
    cancel: threading.Event,
    headers: dict[str, str] | None = None,
    cookiefile: Path | None = None,
    title: str | None = None,
    allow_live: bool = True,
    impersonate: bool = False,
) -> DownloadResult:
    """Blocking. Run it in a worker thread. `impersonate` connects like a
    browser from the first attempt (the site is known to need it)."""
    kw = dict(
        job_id=job_id, quality=quality, report=report, cancel=cancel,
        headers=headers, cookiefile=cookiefile, title=title, allow_live=allow_live,
    )
    flags = {"subtitles": True, "impersonate": impersonate and impersonation_available()}
    probed = _recall_probe(url) if headers is None and cookiefile is None else None
    stream = streamdl.StreamState()
    while True:  # each fallback is used once
        try:
            opts = build_options(settings, stream=stream, **flags, **kw)
            if url.startswith("file:"):
                # A playlist the page built in memory, saved by vidgrab (references
                # checked to be http(s) only; see media.localize_manifest).
                # What those lead to is checked in _YoutubeDL.urlopen.
                opts["enable_file_urls"] = True
                opts[OWN_FILES_PARAM] = _own_playlists(url)
            info = _run(url, opts, cancel, download=True, info=probed)
            break
        except streamdl.StreamIncomplete as e:
            if not e.refresh:
                raise YtdlpFailed(str(e)) from e
            # The links may have expired: look the stream up again. What's
            # already downloaded is kept, so only the missing pieces are fetched.
            log.info("Looking up %s again: %s", url, e)
            report(message="Some pieces are missing; getting a fresh link for them")
            probed, stream.refreshed = None, True
            stream.missing = stream.total = 0
        except YtdlpFailed as e:
            probed = None
            if not flags["impersonate"] and wants_impersonation(str(e)) and impersonation_available():
                log.info("Bot protection on %s; retrying as a browser: %s", url, e)
                report(message="Site has bot protection; retrying as a regular browser")
                flags["impersonate"] = True
            elif flags["subtitles"] and settings.embed_extras and _SUBTITLE_MSG.search(str(e)):
                # Subtitles are a nice-to-have; never let them sink the video.
                log.info("Retrying %s without subtitles: %s", url, e)
                flags["subtitles"] = False
            else:
                raise

    files = _collect_files(info)
    impersonated = flags["impersonate"]
    if files:
        # e.g. a page with several embedded videos: yt-dlp resolved and
        # downloaded them all in this call. Nothing left to queue.
        return DownloadResult(files, info.get("title"), impersonated=impersonated, warning=stream.warning)

    entries = _playlist_entries(info, url)
    if entries is not None:
        if len(entries) == 1:
            return download(entries[0]["url"], settings, impersonate=impersonated, **kw)
        if not entries:
            raise YtdlpFailed("the playlist is empty or its videos aren't available")
        return DownloadResult([], info.get("title"), entries, impersonated=impersonated)

    if info.get("live_status") == "is_live" and not allow_live:
        raise LiveStreamSkipped("live stream skipped (on a video page this is usually an ad)")
    if not files:
        raise YtdlpFailed("yt-dlp finished but produced no file")
    return DownloadResult(files, info.get("title"), impersonated=impersonated)


# ---- probing (quality picker) -------------------------------------------------

def _size(f: dict[str, Any] | None) -> int | None:
    if not f:
        return None
    s = f.get("filesize") or f.get("filesize_approx")
    if s:
        return int(s)
    # Estimate from bitrate when the site doesn't say.
    if f.get("tbr") and f.get("duration"):
        return int(f["tbr"] * 1000 / 8 * f["duration"])
    return None


def quality_options(info: dict[str, Any]) -> list[dict[str, Any]]:
    """Distinct video heights on offer (with approximate sizes), best first, plus audio."""
    duration = info.get("duration")
    formats = [dict(f, duration=f.get("duration") or duration) for f in info.get("formats") or []]
    videos = [f for f in formats if f.get("vcodec") not in (None, "none") and f.get("height")]
    audios = [f for f in formats if f.get("vcodec") == "none" and f.get("acodec") not in (None, "none")]
    best_audio = max(audios, key=lambda f: f.get("abr") or f.get("tbr") or 0, default=None)

    options: list[dict[str, Any]] = []
    heights = sorted({f["height"] for f in videos}, reverse=True)
    for i, height in enumerate(heights):
        best = max((f for f in videos if f["height"] == height), key=lambda f: f.get("tbr") or 0)
        vsize = _size(best)
        needs_audio = best.get("acodec") in (None, "none")
        asize = _size(best_audio) if needs_audio and best_audio else 0
        options.append({
            # The top option is uncapped; the rest cap at their own height.
            "quality": "best" if i == 0 else str(height),
            "label": f"{best['height']}p" + (f"{int(best['fps'])}" if (best.get("fps") or 0) > 30 else ""),
            "size": (vsize + (asize or 0)) if vsize else None,
        })
    if not videos and formats:
        # Single-format sites (no height info): just offer "best".
        options.append({"quality": "best", "label": "Best available", "size": _size(formats[-1])})
    if formats:  # yt-dlp can pull the audio out of any of them
        options.append({"quality": "audio", "label": "Audio only (mp3)", "size": _size(best_audio)})
    return options


def probe(url: str, settings: Settings) -> dict[str, Any]:
    """What would downloading `url` give? Blocking; nothing is downloaded."""
    cancel = threading.Event()
    opts = _base_options(settings)
    opts["skip_download"] = True
    try:
        info = _run(url, opts, cancel, download=False)
    except DRMProtectedError as e:
        return {"supported": False, "drm": True, "reason": str(e)}
    except (YtdlpUnsupported, YtdlpFailed) as e:
        return {"supported": False, "reason": str(e)}

    base = {
        "supported": True,
        "title": info.get("title"),
        "uploader": info.get("uploader") or info.get("channel"),
        "thumbnail": info.get("thumbnail"),
        "duration": info.get("duration"),
    }
    entries = _playlist_entries(info, url)
    if entries is not None:
        return {**base, "playlist": True, "entries": entries, "count": len(entries)}
    if info.get("live_status") != "is_live":
        _remember_probe(url, info)
    return {
        **base,
        "playlist": False,
        "is_live": info.get("live_status") == "is_live",
        "options": quality_options(info),
    }
