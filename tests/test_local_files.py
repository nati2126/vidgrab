"""Pages must not be able to make vidgrab open local files or network shares."""

import base64
import hashlib
import http.server
import threading

import pytest

from vidgrab import capture, engine, follow
from vidgrab.media import localize_manifest, save_memory_manifests
from vidgrab.models import MediaKind


@pytest.mark.parametrize("tag", [
    "#EXT-X-MAP:URI=file:///C:/secret.txt",
    "#EXT-X-KEY:METHOD=AES-128,URI=file:////host/share/key",
    '#EXT-X-MAP:NAME="URI=",URI="file:///C:/secret.txt"',
    '#EXT-X-MAP:A=",URI=file:///C:/secret.txt,"b',
])
def test_odd_uri_quoting_is_refused(tag):
    text = f"#EXTM3U\n{tag}\n#EXTINF:2,\nseg.ts\n#EXT-X-ENDLIST\n"
    assert localize_manifest(MediaKind.HLS, text, "https://site/", {}) is None


def test_unquoted_http_uri_still_works():
    text = "#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI=key.bin,IV=0x1\n#EXTINF:2,\nseg.ts\n#EXT-X-ENDLIST\n"
    out = localize_manifest(MediaKind.HLS, text, "https://site/v/", {})
    assert 'URI="https://site/v/key.bin",IV=0x1' in out


@pytest.fixture
def variant_server():
    """Serves one variant playlist (`srv.body`) and counts requests for it."""
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            self.server.hits += 1
            self.send_response(200)
            self.send_header("Content-Length", str(len(self.server.body)))
            self.end_headers()
            self.wfile.write(self.server.body)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    srv.hits, srv.body = 0, b""
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


@pytest.mark.parametrize("target", ["local", "share"])
def test_web_playlist_cannot_reach_local_files(settings, tmp_path, variant_server, target):
    secret = tmp_path / "secret.ts"
    secret.write_bytes(b"secret")
    ref = secret.as_uri() if target == "local" else "file:////127.0.0.1/no-such-share/x.ts"
    variant_server.body = (f"#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:2,\n{ref}\n#EXT-X-ENDLIST\n").encode()
    base = f"http://127.0.0.1:{variant_server.server_port}"
    master = f"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000,RESOLUTION=160x90\n{base}/v.m3u8\n"
    [cand] = save_memory_manifests({"blob:x": master}, base + "/", tmp_path / "manifests", {})
    with pytest.raises(engine.YtdlpFailed, match="points at a local file"):
        engine.download(cand.url, settings, job_id="job", quality="best", report=lambda **k: None,
                        cancel=threading.Event(), title="t")
    assert variant_server.hits  # it did get as far as the web playlist


async def test_extension_evidence_cannot_name_local_files(tmp_path):
    data = b"x" * 100
    digest = hashlib.sha1(data).hexdigest()
    init = b"\0\0\0\x18ftypisom" + b"\0" * 12

    def evidence(base):
        return [{"track": "1", "mime": "video/mp4", "init": True, "size": len(init),
                 "data": base64.b64encode(init).decode()}] + [
            {"track": "1", "mime": "video/mp4", "size": 100, "digest": digest, "url": f"{base}{i}",
             "bodyLength": 100, "offset": 0, "tailSha1": digest,
             "tailHead": base64.b64encode(data[:16]).decode()} for i in range(1, 9)]

    assert follow.plans_from_evidence(evidence("https://cdn.x/seg-"))
    assert follow.plans_from_evidence(evidence("file:////host/share/seg-")) is None

    secret = tmp_path / "secret.txt"
    secret.write_text("secret")
    with pytest.raises(ValueError):
        await capture.http_getter(tmp_path / "none.txt", {})(secret.as_uri(), {})
