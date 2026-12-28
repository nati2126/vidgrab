"""Streams in pieces (HLS, DASH) from a server that loses some of them."""

from __future__ import annotations

import http.server
import threading
import time
from dataclasses import replace

import pytest

from vidgrab import engine, streamdl
from vidgrab.errors import JobCancelled

COUNT = 60
FRESH_LINK = "Some pieces are missing; getting a fresh link for them"


def piece(i: int) -> bytes:
    return f"<{i:03}>".encode() * 2000


class _Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64

    def reset(self) -> None:
        self.lock = threading.Lock()
        self.playlists = 0
        self.messages: list[str] = []
        self.asked: dict[int, int] = {}
        self.fail = lambda i, nth, token: None  # -> an HTTP status to fail with
        self.active = self.peak = 0
        self.delay = 0.0
        self.max_concurrent = None

    def handle_error(self, request, client_address) -> None:
        pass


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args) -> None:
        pass

    def _send(self, status: int, body: bytes, ctype: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        srv = self.server
        if self.path.startswith("/v."):
            with srv.lock:
                srv.playlists += 1
                token = srv.playlists
            if self.path.startswith("/v.mpd"):
                return self._send(200, _mpd().encode(), "application/dash+xml")
            lines = "".join(f"#EXTINF:2,\n/p/{i}?t={token}\n" for i in range(COUNT))
            body = f"#EXTM3U\n#EXT-X-TARGETDURATION:2\n{lines}#EXT-X-ENDLIST\n"
            return self._send(200, body.encode(), "application/vnd.apple.mpegurl")
        path, _, token = self.path.partition("?t=")
        i = int(path.rsplit("/", 1)[1])
        with srv.lock:
            nth = srv.asked[i] = srv.asked.get(i, 0) + 1
            srv.active += 1
            over = srv.max_concurrent and srv.active > srv.max_concurrent
            srv.peak = max(srv.peak, srv.active)
        try:
            time.sleep(srv.delay)
            status = 429 if over else srv.fail(i, nth, int(token or 0))
            self._send(status or 200, b"no" if status else piece(i), "video/mp2t")
        finally:
            with srv.lock:
                srv.active -= 1


def _mpd() -> str:
    return (f'<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT{COUNT * 2}S">'
            '<Period><AdaptationSet mimeType="video/mp4" contentType="video">'
            f'<SegmentTemplate media="/p/$Number$" initialization="/p/0" startNumber="1" duration="2" timescale="1"/>'
            '<Representation id="v" bandwidth="1000" width="64" height="36" codecs="avc1.4d401e"/>'
            '</AdaptationSet></Period></MPD>')


@pytest.fixture
def server(monkeypatch):
    # The pieces aren't real video, so there's nothing for ffmpeg to tidy up.
    build = engine.build_options
    monkeypatch.setattr(engine, "build_options", lambda *a, **kw: {**build(*a, **kw), "fixup": "never"})
    monkeypatch.setattr(streamdl, "ROUND_WAITS", (0.05, 0.1, 0.2))
    streamdl._learned.clear()
    srv = _Server(("127.0.0.1", 0), _Handler)
    srv.reset()
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


def _get(settings, srv, name="v.m3u8", cancel=None, **kw):
    s = replace(settings, embed_extras=False, **kw)
    return engine.download(f"http://127.0.0.1:{srv.server_port}/{name}", s, job_id="job0000001", quality="best",
                           report=lambda **f: srv.messages.append(f.get("message")), cancel=cancel or threading.Event())


def _whole(skip=()) -> bytes:
    return b"".join(piece(i) for i in range(COUNT) if i not in skip)


def test_flaky_pieces_are_repaired_in_order(settings, server):
    server.fail = lambda i, nth, token: 522 if i in (0, 7, 30, 59) and nth <= 3 else None
    res = _get(settings, server)
    assert res.files[0].read_bytes() == _whole() and res.warning is None
    assert FRESH_LINK not in server.messages
    assert server.asked[8] == 1  # the rest wasn't fetched again


def test_expired_links_get_a_fresh_one_and_keep_what_is_there(settings, server):
    used: list[int] = []  # the first link pieces were asked with: it dies after 20 of them

    def fail(i, nth, token):
        used.append(token)
        return 403 if i >= 20 and token == used[0] else None

    server.fail = fail
    res = _get(settings, server)
    assert res.files[0].read_bytes() == _whole() and res.warning is None
    assert FRESH_LINK in server.messages and len(set(used)) == 2
    assert all(server.asked[i] == 1 for i in range(20))


def test_lost_pieces_are_reported(settings, server):
    server.fail = lambda i, nth, token: 404 if i in (10, 11) else None
    res = _get(settings, server)
    assert res.files[0].read_bytes() == _whole(skip=(10, 11))
    assert res.warning.startswith("2 of the video's 60 pieces")


def test_too_much_missing_fails_and_leaves_nothing_behind(settings, server):
    server.fail = lambda i, nth, token: 404 if i % 3 == 0 else None
    with pytest.raises(engine.YtdlpFailed, match="20 of the stream's 60 pieces"):
        _get(settings, server)
    assert not [p for p in settings.download_tmp_dir.rglob("*") if p.is_file()]
    assert not [p for p in settings.download_dir.rglob("*") if p.is_file()]


def test_a_refused_stream_fails_quickly_and_says_403(settings, server):
    server.fail = lambda i, nth, token: 403
    t = time.monotonic()
    with pytest.raises(engine.YtdlpFailed, match="403"):  # what makes the pipeline retry as a browser
        _get(settings, server)
    assert time.monotonic() - t < 20


def test_an_outage_is_waited_out(settings, server):
    back = time.monotonic() + 1.5
    server.fail = lambda i, nth, token: 503 if i >= 5 and time.monotonic() < back else None
    res = _get(settings, server)
    assert res.files[0].read_bytes() == _whole() and res.warning is None


def test_dash_pieces_are_repaired(settings, server):
    server.fail = lambda i, nth, token: 500 if i in (5, 9) and nth <= 3 else None
    res = _get(settings, server, "v.mpd")
    assert res.files[0].read_bytes() == _whole() + piece(COUNT) and res.warning is None


def test_connections_grow_past_the_start_when_it_helps(settings, server, monkeypatch):
    monkeypatch.setattr(streamdl.Throttle, "WINDOW", 0.1)
    server.delay = 0.1  # each connection manages 10 pieces a second
    _get(settings, server, connections=2, stream_connections=16)
    assert server.peak > 2


def test_a_server_that_refuses_many_connections(settings, server):
    server.delay, server.max_concurrent = 0.02, 3
    res = _get(settings, server)
    assert res.files[0].read_bytes() == _whole() and res.warning is None
    [(limit, accepts, _)] = streamdl._learned.values()
    assert limit <= 4 and accepts == limit  # and the next download starts there


def test_cancel_while_waiting_for_missing_pieces(settings, server, monkeypatch):
    monkeypatch.setattr(streamdl, "ROUND_WAITS", (60.0,))
    server.fail = lambda i, nth, token: 500 if i == 5 else None
    cancel = threading.Event()
    threading.Timer(2, cancel.set).start()
    t = time.monotonic()
    with pytest.raises(JobCancelled):
        _get(settings, server, cancel=cancel)
    assert time.monotonic() - t < 6


def test_connections_setting_still_caps_streams(monkeypatch):
    from vidgrab.config import Settings

    monkeypatch.delenv("VIDGRAB_STREAM_CONNECTIONS", raising=False)
    monkeypatch.setenv("VIDGRAB_CONNECTIONS", "3")
    assert Settings.from_env(prefs=False).stream_connections == 3
    monkeypatch.delenv("VIDGRAB_CONNECTIONS")
    assert Settings.from_env(prefs=False).stream_connections == 32
