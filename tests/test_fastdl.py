"""Multi-connection HTTP downloads against a local server that caps each
connection's speed (like many CDNs), each client's (like some origin
servers), or how many connections it accepts."""

from __future__ import annotations

import hashlib
import http.server
import itertools
import os
import re
import threading
import time
from dataclasses import replace

import pytest

from vidgrab import engine, fastdl
from vidgrab.errors import JobCancelled

SIZE = 40 * 1024 * 1024 + 12345  # over fastdl.MIN_SIZE, and not a multiple of the chunk size
DATA = os.urandom(SIZE)
PER_CONNECTION = 8 * 1024 * 1024  # bytes/s


class _RangeServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    ranges = True
    requests: list[str]
    active = 0
    peak = 0
    per_connection = PER_CONNECTION  # bytes/s for each connection
    total_rate: float | None = None  # bytes/s shared by all connections (a per-client cap)
    max_concurrent: int | None = None  # more than this at once get HTTP 429
    refused = 0

    def handle_error(self, request, client_address) -> None:
        pass  # clients hanging up mid-body is expected here


class _Handler(http.server.BaseHTTPRequestHandler):
    server: _RangeServer
    protocol_version = "HTTP/1.1"

    def log_message(self, *args) -> None:
        pass

    def do_HEAD(self) -> None:
        self._serve(body=False)

    def do_GET(self) -> None:
        self._serve(body=True)

    def _serve(self, body: bool) -> None:
        srv = self.server
        rng = self.headers.get("Range")
        srv.requests.append(rng or "")
        if body and srv.max_concurrent and srv.active >= srv.max_concurrent and rng != "bytes=0-0":
            srv.refused += 1
            self.send_response(429)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        start, end = 0, SIZE - 1
        if srv.ranges and rng and (m := re.fullmatch(r"bytes=(\d+)-(\d*)", rng)):
            start = int(m[1])
            end = min(int(m[2]), SIZE - 1) if m[2] else SIZE - 1
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{SIZE}")
        else:
            self.send_response(200)
            if srv.ranges:
                self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        if not body:
            return
        srv.active += 1
        srv.peak = max(srv.peak, srv.active)
        try:
            pos, block = start, 64 * 1024
            began = time.monotonic()
            while pos <= end:
                n = min(block, end - pos + 1)
                self.wfile.write(DATA[pos:pos + n])
                pos += n
                ahead = (pos - start) / srv.per_connection - (time.monotonic() - began)
                if srv.total_rate:
                    with srv.lock:
                        srv.sent += n
                        ahead = max(ahead, srv.sent / srv.total_rate - (time.monotonic() - srv.t0))
                if ahead > 0:
                    time.sleep(ahead)
        except (ConnectionError, OSError):
            pass
        finally:
            srv.active -= 1


@pytest.fixture
def range_server():
    srv = _RangeServer(("127.0.0.1", 0), _Handler)
    srv.requests = []
    srv.lock, srv.sent, srv.t0 = threading.Lock(), 0, time.monotonic()
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()


def _download(settings, srv, *, connections: int = 8, cancel: threading.Event | None = None):
    s = replace(settings, embed_extras=False, connections=connections)
    url = f"http://127.0.0.1:{srv.server_address[1]}/video.mp4"
    return engine.download(url, s, job_id="job0000001", quality="best",
                           report=lambda **_: None, cancel=cancel or threading.Event())


def _sha(path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_plan_ranges_cover_the_file_exactly():
    for size in (fastdl.MIN_SIZE, SIZE, 3 * 1024**3 + 7):
        ranges = fastdl.plan_ranges(size, 8)
        assert ranges[0][0] == 0 and ranges[-1][1] == size
        assert all(a[1] == b[0] for a, b in itertools.pairwise(ranges))
        assert all(e - s <= fastdl.MAX_CHUNK for s, e in ranges)
        assert len(ranges) >= 4 and all(e - s >= fastdl.MIN_CHUNK for s, e in ranges[:-1])


def test_parse_content_range():
    assert fastdl.parse_content_range("bytes 0-0/12345") == 12345
    assert fastdl.parse_content_range("bytes 0-0/*") is None
    assert fastdl.parse_content_range(None) is None


def test_parallel_download_is_byte_identical(settings, range_server):
    res = _download(settings, range_server)
    assert _sha(res.files[0]) == hashlib.sha256(DATA).hexdigest()
    ranged = [r for r in range_server.requests if r and r != "bytes=0-0"]
    assert len(ranged) >= 4
    assert range_server.peak > 1


def test_server_without_ranges_gets_one_connection(settings, range_server):
    range_server.ranges = False
    res = _download(settings, range_server)
    assert _sha(res.files[0]) == hashlib.sha256(DATA).hexdigest()
    assert [r for r in range_server.requests if r and r != "bytes=0-0"] == []


@pytest.mark.timing
def test_parallel_is_faster_on_throttled_connections(settings, range_server, small_ranges):
    t = time.monotonic()
    _download(settings, range_server, connections=1)
    single = time.monotonic() - t
    (settings.download_dir / next(settings.download_dir.iterdir()).name).unlink()
    t = time.monotonic()
    _download(settings, range_server, connections=8)
    parallel = time.monotonic() - t
    assert parallel * 2 < single, f"single {single:.1f}s, parallel {parallel:.1f}s"


def test_cancel_stops_queued_ranges(settings, range_server):
    cancel = threading.Event()
    threading.Timer(0.5, cancel.set).start()
    t = time.monotonic()
    with pytest.raises(JobCancelled):
        _download(settings, range_server, connections=2, cancel=cancel)
    assert time.monotonic() - t < 3


def test_download_after_probe_skips_second_extraction(settings, range_server):
    url = f"http://127.0.0.1:{range_server.server_address[1]}/video.mp4"
    assert engine.probe(url, settings)["supported"]
    page_loads = range_server.requests.count("")
    res = _download(settings, range_server)
    assert _sha(res.files[0]) == hashlib.sha256(DATA).hexdigest()
    assert range_server.requests.count("") == page_loads  # no new un-ranged GET: nothing re-extracted



# ---- adapting the number of connections ----------------------------------------

class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def run_windows(t: fastdl.Throttle, clock: FakeClock, rate_per_conn: float, cap: float | None = None,
                windows: int = 12) -> None:
    """Feed progress at what `limit` connections would achieve, window by window."""
    downloaded = 0
    t.observe(downloaded)
    for _ in range(windows):
        rate = t.limit * rate_per_conn if cap is None else min(cap, t.limit * rate_per_conn)
        clock.t += t.WINDOW
        downloaded += int(rate * t.WINDOW)
        t.observe(downloaded)


def test_throttle_grows_while_it_helps():
    clock = FakeClock()
    t = fastdl.Throttle(ceiling=16, clock=clock)
    run_windows(t, clock, rate_per_conn=4e6)  # every connection adds speed
    assert t.limit == 16


def test_throttle_settles_when_the_server_caps_the_client():
    clock = FakeClock()
    t = fastdl.Throttle(ceiling=16, clock=clock)
    run_windows(t, clock, rate_per_conn=8e6, cap=16e6)  # 2 connections already max it out
    assert t.limit == 2 and t.peak == 4  # tried 4, saw no gain, went back


def test_throttle_backs_off_on_push_back():
    t = fastdl.Throttle(ceiling=8, start=8)
    t.push_back()
    assert t.limit == 4
    t.push_back()
    t.push_back()
    t.push_back()
    assert t.limit == 1


@pytest.fixture
def small_ranges(monkeypatch):
    # Many small ranges and short measuring windows, so a 40 MB test file
    # (a couple of seconds' download) has room to ramp up.
    monkeypatch.setattr(fastdl, "MIN_CHUNK", 1024 * 1024)
    monkeypatch.setattr(fastdl, "MAX_CHUNK", 1024 * 1024)
    monkeypatch.setattr(fastdl.Throttle, "WINDOW", 0.2)


@pytest.mark.timing
def test_ramps_up_on_per_connection_limits(settings, range_server, small_ranges):
    t = time.monotonic()
    res = _download(settings, range_server, connections=8)
    elapsed = time.monotonic() - t
    assert _sha(res.files[0]) == hashlib.sha256(DATA).hexdigest()
    assert range_server.peak >= 8  # grew from 2 to the ceiling
    assert elapsed < SIZE / PER_CONNECTION / 2  # well over twice one connection's speed


def test_stays_low_when_the_server_caps_the_client(settings, range_server, monkeypatch):
    # Realistic range sizes: with tiny ones, request overhead dominates and
    # extra connections look like a gain even against a capped client.
    monkeypatch.setattr(fastdl, "MIN_CHUNK", 4 * 1024 * 1024)
    monkeypatch.setattr(fastdl, "MAX_CHUNK", 4 * 1024 * 1024)
    monkeypatch.setattr(fastdl.Throttle, "WINDOW", 0.3)
    range_server.per_connection = 10**9  # connections aren't limited...
    range_server.total_rate = 16 * 1024 * 1024  # ...the client is
    res = _download(settings, range_server, connections=8)
    assert _sha(res.files[0]) == hashlib.sha256(DATA).hexdigest()
    assert range_server.peak <= 4  # tried more once, saw no gain


def test_backs_off_when_the_server_refuses(settings, range_server, small_ranges):
    range_server.max_concurrent = 3
    res = _download(settings, range_server, connections=8)
    assert _sha(res.files[0]) == hashlib.sha256(DATA).hexdigest()
    assert range_server.refused >= 1 and range_server.peak <= 3
