from __future__ import annotations

import functools
import http.server
import shutil
import subprocess
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from vidgrab.config import Settings

PAGES = Path(__file__).parent / "pages"


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    s = replace(
        Settings.from_env(),
        data_dir=tmp_path / "data",
        download_dir=tmp_path / "downloads",
        browser_timeout=20.0,
        capture_timeout=60.0,
        max_concurrent_jobs=2,
        check_updates=False,  # tests never call GitHub
    )
    s.ensure_dirs()
    return s


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


class _Handler(http.server.SimpleHTTPRequestHandler):
    extensions_map = {
        **http.server.SimpleHTTPRequestHandler.extensions_map,
        ".m3u8": "application/vnd.apple.mpegurl",
        ".ts": "video/mp2t",
        ".bin": "application/octet-stream",
        ".webm": "video/webm",
        ".mp4": "video/mp4",
    }

    def log_message(self, *args) -> None:
        pass

    def do_GET(self) -> None:
        # /private.html stands in for a members-only page: it needs the session cookie.
        if self.path.startswith("/private") and "session=ok" not in (self.headers.get("Cookie") or ""):
            self.send_error(403, "Log in required")
            return
        if self.path.startswith("/private"):
            self.path = "/plain.html"
        if self.path.startswith("/members/"):
            signed_in = "session=ok" in (self.headers.get("Cookie") or "")
            if self.path.endswith(".html"):
                self.path = "/members_page.html" if signed_in else "/challenge.html"
            elif not signed_in:
                self.send_error(403, "Forbidden")
                return
            else:
                self.path = self.path.removeprefix("/members")
        super().do_GET()


@pytest.fixture(scope="session")
def media_server(tmp_path_factory) -> str:
    """Serves tests/pages plus generated media on a random localhost port."""
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")
    root = tmp_path_factory.mktemp("site")
    shutil.copytree(PAGES, root, dirs_exist_ok=True)
    _ffmpeg(
        "-f", "lavfi", "-i", "testsrc=size=320x240:rate=25",
        "-f", "lavfi", "-i", "sine=frequency=440",
        "-t", "3", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
        str(root / "clip.mp4"),
    )
    (root / "hls").mkdir()
    _ffmpeg("-i", str(root / "clip.mp4"), "-c", "copy", "-f", "hls", "-hls_time", "1",
            "-hls_playlist_type", "vod", str(root / "hls" / "index.m3u8"))
    _ffmpeg(
        "-f", "lavfi", "-i", "testsrc=size=320x240:rate=25", "-t", "3",
        "-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8", "-b:v", "300k",
        str(root / "media.webm"),
    )
    _ffmpeg(
        "-f", "lavfi", "-i", "testsrc=size=640x480:rate=25", "-t", "3",
        "-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8", "-b:v", "600k",
        str(root / "media-hi.webm"),
    )
    # AES-128 HLS: segments encrypted, key served to any client as a file.
    # (What streaming sites often call "protected"; not DRM.)
    aes = root / "aes"
    aes.mkdir()
    (aes / "enc.key").write_bytes(bytes(range(16)))
    keyinfo = tmp_path_factory.mktemp("keyinfo") / "keyinfo.txt"
    keyinfo.write_text(f"enc.key\n{aes / 'enc.key'}\n", encoding="utf-8")
    _ffmpeg("-i", str(root / "clip.mp4"), "-c", "copy", "-f", "hls", "-hls_time", "1",
            "-hls_playlist_type", "vod", "-hls_key_info_file", str(keyinfo), str(aes / "index.m3u8"))

    # A live-cam "ad": live playlist (no ENDLIST) whose segments are named *.mp4.
    live = root / "live"
    live.mkdir()
    _ffmpeg("-f", "lavfi", "-i", "testsrc=size=160x120:rate=25", "-t", "1", "-c:v", "libx264",
            "-pix_fmt", "yuv420p", str(live / "cam_240p_h264_230_zAb46.mp4"))
    shutil.copy(live / "cam_240p_h264_230_zAb46.mp4", live / "cam_240p_h264_231_mtmio.mp4")
    (live / "cam_240p.m3u8").write_text(
        "#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-TARGETDURATION:1\n#EXT-X-MEDIA-SEQUENCE:230\n"
        "#EXTINF:1.0,\ncam_240p_h264_230_zAb46.mp4\n#EXTINF:1.0,\ncam_240p_h264_231_mtmio.mp4\n"
    )
    # Same bytes under an opaque name/type, so only MSE capture can get them.
    shutil.copy(root / "media.webm", root / "media.bin")
    shutil.copy(root / "media-hi.webm", root / "media-hi.bin")

    handler = functools.partial(_Handler, directory=str(root))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
