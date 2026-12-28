"""Multi-connection downloads for plain HTTP(S) files.

yt-dlp fetches a single-file format (a progressive MP4, YouTube's separate
video and audio files, a CDN file the browser sniffed) over one connection,
and many servers cap the speed of each connection. Here such a file is split
into byte ranges and handed to yt-dlp's own fragment machinery, which already
does the concurrent downloads, retries, resume (.ytdl state) and progress
reporting that HLS/DASH downloads use.

How many ranges run at once adapts to the server (see Throttle): it starts at
two and opens more only while that makes the download faster, and backs off
when the server pushes back.

Anything that doesn't fit (no range support, small files, live streams,
impersonated connections) goes to yt-dlp's normal single-connection downloader.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable
from typing import Any

from yt_dlp.downloader.fragment import FragmentFD
from yt_dlp.downloader.http import HttpFD
from yt_dlp.networking import Request
from yt_dlp.utils import DownloadError, determine_protocol

from .errors import JobCancelled

log = logging.getLogger("vidgrab.fastdl")

# Below this, one connection is about as fast and avoids the extra requests:
# on fast Wi-Fi a 30 MB file from an unthrottled server came in at 27 MB/s on one
# connection and 17 MB/s split eight ways.
MIN_SIZE = 32 * 1024 * 1024
# Fewer, bigger ranges: each one is a separate request.
MIN_CHUNK = 8 * 1024 * 1024
# YouTube throttles requests much bigger than ~10 MB.
MAX_CHUNK = 10 * 1024 * 1024
# yt-dlp param carrying the job's cancel event, so queued ranges stop early.
CANCEL_PARAM = "_vidgrab_cancel"


def plan_ranges(size: int, connections: int) -> list[tuple[int, int]]:
    """[start, end) byte ranges: about four per connection so a slow one
    doesn't hold up the tail, within the chunk size limits."""
    chunk = max(MIN_CHUNK, min(MAX_CHUNK, size // (connections * 4)))
    return [(start, min(start + chunk, size)) for start in range(0, size, chunk)]


class Throttle:
    """How many ranges download at once, adjusted to what the server gives.

    Servers differ: some cap each connection (more connections, more speed),
    some cap each client (more connections, nothing gained), some refuse too
    many. So: start with START connections and measure the speed over short
    windows. If a window is GAIN faster than the best so far, double the
    connections (up to `ceiling`); otherwise go back to the last count that
    helped and stay there. The window right after a change is skipped, since
    new connections are still starting up. A 429/503/403 from the server
    halves the count and stops any further growth."""

    START = 2
    GAIN = 1.15
    WINDOW = 1.5  # seconds
    PUSHBACK_STATUSES = (403, 429, 503)

    def __init__(self, ceiling: int, start: int = START, clock: Callable[[], float] = time.monotonic) -> None:
        self.ceiling = max(1, ceiling)
        self.limit = max(1, min(start, self.ceiling))
        self.peak = self.limit
        self.active = 0
        self.accepts: int | None = None  # what the server cut us down to, if it did
        self._clock = clock
        self._cond = threading.Condition()
        self._growing = self.limit < self.ceiling
        self._best_rate = 0.0
        self._helped = self.limit  # last count that made things faster
        self._win_start: float | None = None
        self._win_bytes = 0
        self._skip = True  # the first window includes connection setup

    def acquire(self) -> None:
        with self._cond:
            while self.active >= self.limit:
                self._cond.wait(0.5)
            self.active += 1

    def release(self) -> None:
        with self._cond:
            self.active -= 1
            self._cond.notify_all()

    def observe(self, downloaded: int) -> None:
        """Bytes downloaded so far (from progress reports): adjust at window ends."""
        with self._cond:
            now = self._clock()
            if self._win_start is None:
                self._win_start, self._win_bytes = now, downloaded
                return
            if now - self._win_start < self.WINDOW:
                return
            rate = (downloaded - self._win_bytes) / (now - self._win_start)
            self._win_start, self._win_bytes = now, downloaded
            if self._skip:
                self._skip = False
                return
            if self._growing:
                if rate > self._best_rate * self.GAIN:
                    self._best_rate = rate
                    self._helped = self.limit
                    self.limit = min(self.ceiling, self.limit * 2)
                    self.peak = max(self.peak, self.limit)
                    self._growing = self.limit < self.ceiling
                    self._skip = True
                    self._cond.notify_all()
                else:
                    if self.limit != self._helped:
                        log.debug("%d connections were no faster than %d; going back", self.limit, self._helped)
                    self.limit = self._helped  # more didn't help: back to what did
                    self._growing = False
            self._best_rate = max(self._best_rate, rate)

    def push_back(self) -> None:
        """The server answered "too many" (or refused): use fewer connections."""
        with self._cond:
            if self.limit > 1:
                self.limit = max(1, self.limit // 2)
                log.info("Server pushed back; down to %d connection(s)", self.limit)
            self.accepts = self.limit
            self._growing = False
            self._cond.notify_all()


def parse_content_range(value: str | None) -> int | None:
    """Total size from a `Content-Range: bytes 0-0/12345` header."""
    if not value or "/" not in value:
        return None
    total = value.rsplit("/", 1)[1].strip()
    return int(total) if total.isdigit() else None


def suitable(info: dict[str, Any], params: dict[str, Any]) -> bool:
    return bool(
        info.get("url")
        and params.get("concurrent_fragment_downloads", 1) > 1
        and not params.get("external_downloader")
        and not params.get("impersonate")
        and info.get("impersonate") is None
        and not info.get("requested_formats")
        and not info.get("is_live")
        and not info.get("request_data")
        and not (info.get("section_start") or info.get("section_end"))
        and determine_protocol(info) in ("http", "https")
    )


class ParallelHttpFD(FragmentFD):
    FD_NAME = "parallel-http"

    _size: int | None = None
    _throttle: Throttle | None = None

    def real_download(self, filename: str, info_dict: dict[str, Any]) -> bool:
        url = info_dict["url"]
        connections = self.params.get("concurrent_fragment_downloads", 1)
        size = self._range_size(url, info_dict.get("http_headers") or {})
        if not size or size < MIN_SIZE:
            return self._single(filename, info_dict)

        self._size = size
        ranges = plan_ranges(size, connections)
        fragments = [
            {"frag_index": i, "url": url, "byte_range": {"start": start, "end": end}}
            for i, (start, end) in enumerate(ranges, 1)
        ]
        expected = {f["frag_index"]: f["byte_range"]["end"] - f["byte_range"]["start"] for f in fragments}

        tmp = self.temp_name(filename)
        if os.path.exists(tmp) and not os.path.exists(self.ytdl_filename(filename)):
            # A .part from the single-connection downloader: its length isn't on a
            # range boundary, so appending ranges to it would corrupt the file.
            self.try_remove(tmp)

        ctx: dict[str, Any] = {"filename": filename, "total_frags": len(fragments)}
        self._prepare_and_start_frag_download(ctx, info_dict)
        self._throttle = Throttle(connections)
        log.info("Up to %d connections, %d ranges for %s (%d MB)", connections, len(fragments), url[:120], size >> 20)

        def check(content: bytes, index: int) -> bytes:
            if len(content) != expected[index]:
                raise DownloadError(
                    f"range {index} came back with {len(content)} bytes instead of {expected[index]}")
            return content

        todo = [f for f in fragments if f["frag_index"] > ctx["fragment_index"]]
        if not self.download_and_append_fragments(
                ctx, todo, info_dict, is_fatal=lambda _: True, pack_func=check):
            return False
        if (got := os.path.getsize(filename)) != size:
            self.try_remove(filename)
            raise DownloadError(f"downloaded {got} bytes, expected {size}")
        log.info("Done with %d connection(s) (peak %d)", self._throttle.limit, self._throttle.peak)
        return True

    def _single(self, filename: str, info_dict: dict[str, Any]) -> bool:
        self.try_remove(self.ytdl_filename(filename))  # stale state from a parallel attempt
        fd = HttpFD(self.ydl, self.params)
        for hook in self._progress_hooks:
            fd.add_progress_hook(hook)
        return fd.real_download(filename, info_dict)

    def _range_size(self, url: str, headers: dict[str, str]) -> int | None:
        """The file's size if the server answers byte-range requests, else None."""
        try:
            with self.ydl.urlopen(Request(url, headers={**headers, "Range": "bytes=0-0"})) as resp:
                if resp.status != 206:
                    return None
                return parse_content_range(resp.headers.get("Content-Range"))
        except Exception as e:
            log.debug("Range check failed for %s: %s", url[:120], e)
            return None

    def _download_fragment(self, ctx, frag_url, info_dict, headers=None, request_data=None):
        # All ranges are queued up front; once cancelled, don't start any more.
        if (cancel := self.params.get(CANCEL_PARAM)) is not None and cancel.is_set():
            raise JobCancelled()
        throttle = self._throttle
        if throttle is None:
            return super()._download_fragment(ctx, frag_url, info_dict, headers, request_data)
        throttle.acquire()
        try:
            if cancel is not None and cancel.is_set():
                raise JobCancelled()
            return super()._download_fragment(ctx, frag_url, info_dict, headers, request_data)
        finally:
            throttle.release()

    def report_retry(self, err, *args, **kwargs):
        status = getattr(err, "status", None)
        if self._throttle is not None and status in Throttle.PUSHBACK_STATUSES:
            self._throttle.push_back()
        return super().report_retry(err, *args, **kwargs)

    def _hook_progress(self, status: dict[str, Any], info_dict: dict[str, Any]) -> None:
        # The fragment code only estimates the total; we know it exactly.
        if self._size and status.get("status") == "downloading":
            status = {**status, "total_bytes": self._size}
            if self._throttle is not None and status.get("downloaded_bytes") is not None:
                self._throttle.observe(status["downloaded_bytes"])
        super()._hook_progress(status, info_dict)
