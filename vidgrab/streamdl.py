"""Downloads of streams that come in pieces (HLS, DASH): no silent gaps, and
as many connections as help.

yt-dlp fetches the pieces in order with a fixed number of connections. When
one can't be had it waits minutes over it, then leaves it out without telling
anybody. Here a failed piece is set aside while the rest carries on, and the
missing ones are tried again in a few rounds. Links that expired are looked up
again (once, by the engine: pieces already here are kept). What's still
missing after that is reported, or fails the download if it's too much.

How many pieces download at once adapts to the server (fastdl.Throttle).
"""

from __future__ import annotations

import glob
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import urlsplit

from yt_dlp.downloader import get_suitable_downloader
from yt_dlp.downloader.dash import DashSegmentsFD
from yt_dlp.downloader.hls import HlsFD
from yt_dlp.networking.exceptions import HTTPError, IncompleteRead
from yt_dlp.utils import DownloadError

from .errors import JobCancelled, VidgrabError
from .fastdl import CANCEL_PARAM, Throttle

log = logging.getLogger("vidgrab.streamdl")

# yt-dlp params: the most connections, and a StreamState shared with the engine.
CONNECTIONS_PARAM = "_vidgrab_stream_connections"
STATE_PARAM = "_vidgrab_stream_state"

ROUND_WAITS = (3.0, 10.0, 30.0)  # seconds before each round of retrying what's missing
DEAD_RUN = 20  # this many failures in a row: the server is down, stop asking for more
MAX_MISSING = 0.10  # more than this share missing isn't a usable video
LINK_STATUSES = {401, 403, 410}  # waiting won't help; a fresh link might
LEARNED_TTL = 24 * 3600.0


class StreamIncomplete(VidgrabError):
    """Pieces are missing. `refresh`: a fresh link may get them."""

    def __init__(self, message: str, *, refresh: bool) -> None:
        super().__init__(message)
        self.refresh = refresh


class StreamState:
    """What one download's attempts share."""

    def __init__(self) -> None:
        self.refreshed = False  # the link was already looked up again
        self.missing = 0
        self.total = 0
        self.counts: dict[str, int] = {}  # file being assembled -> its number of pieces

    @property
    def warning(self) -> str | None:
        if not self.missing:
            return None
        return (f"{self.missing} of the video's {self.total} pieces couldn't be downloaded, so it has "
                f"{'a short gap' if self.missing == 1 else 'short gaps'}. Download again may get all of it.")


# Per server: (connections that worked, the most it accepts or None, when).
_learned: dict[str, tuple[int, int | None, float]] = {}


def _throttle_for(host: str, start: int, ceiling: int) -> Throttle:
    limit, accepts, at = _learned.get(host, (start, None, 0.0))
    if time.monotonic() - at > LEARNED_TTL:
        limit, accepts = start, None
    return Throttle(min(ceiling, accepts or ceiling), start=limit)


def _status(err: BaseException) -> int | None:
    if isinstance(err, HTTPError):
        return err.status
    m = re.search(r"HTTP Error (\d{3})", str(err))  # DownloadError only has it in its text
    return int(m[1]) if m else None


class _PiecesMixin:
    _throttle: Throttle | None = None

    def _hook_progress(self, status: dict[str, Any], info_dict: dict[str, Any]) -> None:
        if self._throttle is not None and status.get("status") == "downloading" and status.get("downloaded_bytes"):
            self._throttle.observe(status["downloaded_bytes"])
        super()._hook_progress(status, info_dict)

    def _prepare_and_start_frag_download(self, ctx, info_dict):
        state, name, total = self.params[STATE_PARAM], ctx["filename"], ctx.get("total_frags")
        if state.counts.get(name, total) != total:
            self._discard(name)  # the fresh link is to a differently cut stream: don't mix them
        state.counts[name] = total
        super()._prepare_and_start_frag_download(ctx, info_dict)

    def _discard(self, filename: str) -> None:
        tmp = self.temp_name(filename)
        for f in (tmp, self.ytdl_filename(filename), *glob.glob(glob.escape(tmp) + "-Frag*")):
            if os.path.exists(f):
                self.try_remove(f)

    def download_and_append_fragments(self, ctx, fragments, info_dict, **kw):
        if kw.keys() - {"is_fatal"} or ctx.get("live") or ctx.get("max_progress", 1) > 1 or self.params.get("test"):
            return super().download_and_append_fragments(ctx, fragments, info_dict, **kw)
        try:
            self._get_pieces(ctx, list(fragments), info_dict, kw.get("is_fatal") or (lambda idx: False))
        except BaseException as e:
            ctx["dest_stream"].close()
            if isinstance(e, StreamIncomplete) and not e.refresh:
                self._discard(ctx["filename"])  # the next stream tried may use the same file name
            raise
        return self._finish_frag_download(ctx, info_dict)

    def _get_pieces(self, ctx, pieces: list[dict], info_dict, is_fatal) -> None:
        if not pieces:
            return  # resumed with everything already in place
        cancel: threading.Event = self.params.get(CANCEL_PARAM) or threading.Event()
        state: StreamState = self.params[STATE_PARAM]
        start = max(1, self.params.get("concurrent_fragment_downloads") or 1)
        ceiling = max(1, self.params.get(CONNECTIONS_PARAM) or start)
        host = urlsplit(pieces[0]["url"]).netloc
        throttle = self._throttle = _throttle_for(host, min(start, ceiling), ceiling)
        ctx["dl"].params["retries"] = 0  # retrying is done here, where other pieces needn't wait for it
        decrypt = self.decrypter(info_dict)
        resumed = pieces[0]["frag_index"] > 1
        last_status: dict[int, int | None] = {}
        last_error = ""
        stop = threading.Event()

        def fetch(piece: dict, attempts: int) -> str | None:
            """The piece's file, or None if it couldn't be had."""
            nonlocal last_error
            i = piece["frag_index"]
            headers = dict(info_dict.get("http_headers") or {})
            if r := piece.get("byte_range"):
                headers["Range"] = f"bytes={r['start']}-{r['end'] - 1}"
            for attempt in range(attempts):
                if attempt and cancel.wait(0.5 * 2 ** attempt):
                    raise JobCancelled()
                throttle.acquire()
                try:
                    if cancel.is_set():
                        raise JobCancelled()
                    if stop.is_set():
                        return None
                    c = {**ctx, "fragment_index": i, "fragment_count": piece.get("fragment_count")}
                    if self._download_fragment(c, piece["url"], info_dict, headers, info_dict.get("request_data")):
                        return c["fragment_filename_sanitized"]
                    last_status[i] = None
                except (HTTPError, IncompleteRead, DownloadError) as e:
                    if cancel.is_set():
                        raise JobCancelled() from e
                    last_status[i] = _status(e)
                    last_error = re.sub(r"\s+", " ", str(e))[:200]
                    if last_status[i] in Throttle.PUSHBACK_STATUSES:
                        throttle.push_back()
                finally:
                    throttle.release()
                if last_status[i] in LINK_STATUSES | {404} and last_status[i] != 403:
                    break  # a definite answer; 403 can also mean "too many at once"
            return None

        have: dict[int, str] = {}  # fetched, waiting their turn: pieces go into the file in order
        got = written = 0  # pieces fetched; how many of `pieces` are in the file

        def append(piece: dict) -> None:
            i = piece["frag_index"]
            c = {**ctx, "fragment_index": i, "fragment_filename_sanitized": have.pop(i)}
            self._append_fragment(c, decrypt(piece, self._read_fragment(c)))

        def run(todo: list[dict], attempts: int) -> list[dict]:
            """Fetch `todo` and return the ones that failed."""
            nonlocal got, written
            stop.clear()
            failed: list[dict] = []
            in_a_row = 0
            for piece, fut in [(p, pool.submit(fetch, p, attempts)) for p in todo]:
                if name := fut.result():
                    have[piece["frag_index"]] = name
                    got += 1
                    in_a_row = 0
                    while written < len(pieces) and pieces[written]["frag_index"] in have:
                        append(pieces[written])
                        written += 1
                else:
                    failed.append(piece)
                    in_a_row += 1
                    if in_a_row >= DEAD_RUN:
                        stop.set()
            return failed

        pool = ThreadPoolExecutor(throttle.ceiling, thread_name_prefix="vidgrab-piece")
        try:
            missing = run(pieces, attempts=2)
            waits = iter(ROUND_WAITS)
            while missing and not all(last_status.get(p["frag_index"]) in LINK_STATUSES for p in missing):
                if (wait := next(waits, None)) is None:
                    break
                log.info("%d of %d pieces missing (%s); trying them again in %.0f s",
                         len(missing), len(pieces), last_error, wait)
                if cancel.wait(wait):
                    raise JobCancelled()
                still = run(missing, attempts=1)
                if len(still) < len(missing):
                    waits = iter(ROUND_WAITS)  # it's getting somewhere: keep going
                missing = still
        except BaseException:
            stop.set()
            raise
        finally:
            pool.shutdown(wait=True, cancel_futures=True)

        total = ctx.get("total_frags") or len(pieces)
        if missing:
            message = f"{len(missing)} of the stream's {total} pieces couldn't be downloaded ({last_error})"
            if not state.refreshed and (got or resumed):
                raise StreamIncomplete(message, refresh=True)
            if len(missing) > MAX_MISSING * total or any(is_fatal(p.get("index") or p["frag_index"] - 1) for p in missing):
                raise StreamIncomplete(message, refresh=False)
            log.warning("%s; leaving them out", message)
            for piece in pieces[written:]:
                if piece["frag_index"] in have:
                    append(piece)
            state.missing += len(missing)
        else:
            _learned[host] = (throttle.limit, throttle.accepts, time.monotonic())
        state.total += total
        log.info("Done with %d connection(s) (peak %d), %d pieces", throttle.limit, throttle.peak, total)


class HlsPiecesFD(_PiecesMixin, HlsFD):
    pass


class DashPiecesFD(_PiecesMixin, DashSegmentsFD):
    pass


def downloader_for(info: dict[str, Any], params: dict[str, Any]) -> type | None:
    """The class to download `info` with, or None if yt-dlp's own should."""
    if STATE_PARAM not in params or info.get("is_live") or info.get("requested_formats"):
        return None
    if "generator" in (info.get("protocol") or ""):
        return None  # a stream still being written; its pieces aren't known up front
    fd = get_suitable_downloader({**info}, params)
    return {HlsFD: HlsPiecesFD, DashSegmentsFD: DashPiecesFD}.get(fd)
