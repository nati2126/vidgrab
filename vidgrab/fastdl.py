"""Multi-connection downloads for plain HTTP(S) files.

yt-dlp fetches a single-file format (a progressive MP4, YouTube's separate
video and audio files, a CDN file the browser sniffed) over one connection,
and many servers cap the speed of each connection. Here such a file is split
into byte ranges and handed to yt-dlp's own fragment machinery, which already
does the concurrent downloads, retries, resume (.ytdl state) and progress
reporting that HLS/DASH downloads use.

Anything that doesn't fit (no range support, small files, live streams,
impersonated connections) goes to yt-dlp's normal single-connection downloader.
"""

from __future__ import annotations

import logging
import os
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
        log.info("%d connections, %d ranges for %s (%d MB)", connections, len(fragments), url[:120], size >> 20)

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
        return super()._download_fragment(ctx, frag_url, info_dict, headers, request_data)

    def _hook_progress(self, status: dict[str, Any], info_dict: dict[str, Any]) -> None:
        # The fragment code only estimates the total; we know it exactly.
        if self._size and status.get("status") == "downloading":
            status = {**status, "total_bytes": self._size}
        super()._hook_progress(status, info_dict)
