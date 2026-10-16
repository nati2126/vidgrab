from __future__ import annotations

import functools
import http.server
import re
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
        Settings.from_env(prefs=False),  # never the real settings.json
        data_dir=tmp_path / "data",
        download_dir=tmp_path / "downloads",
        browser_timeout=20.0,
        capture_timeout=60.0,
        max_concurrent_jobs=2,
        check_updates=False,  # tests never call GitHub
    )
    s.ensure_dirs()
    # A tiny local filter list: tests never download EasyList.
    s.adblock_list.write_text("[Adblock Plus 2.0]\n! Title: vidgrab tests\n/adserver/*\n/adscript/*\n", encoding="utf-8")
    return s


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


class _Handler(http.server.SimpleHTTPRequestHandler):
    # path -> times a browser navigated to it (yt-dlp sends a Chrome UA, but no Sec-Fetch-*)
    browser_hits: dict[str, int] = {}
    # path -> times anything requested it
    hits: dict[str, int] = {}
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
        _Handler.hits[self.path] = _Handler.hits.get(self.path, 0) + 1
        if self.path.startswith("/adserver/"):
            self.path = "/media.webm"  # the "ad": a silent clip
        if self.headers.get("Sec-Fetch-Dest") == "document":
            _Handler.browser_hits[self.path] = _Handler.browser_hits.get(self.path, 0) + 1
        if self.path.startswith("/disguised/"):
            return self._disguised()
        if self.path.startswith("/ranged/"):
            return self._ranged()
        if self.path.startswith("/opaque/manifest"):
            return self._opaque_manifest()
        if self.path.startswith("/embedonly/"):
            return self._embed_only()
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


    def _disguised(self) -> None:
        # /disguised/<track>[/<rendition>]/<n>.jpg: an fMP4 piece served as a
        # "JPEG", with a fake image header the player strips (what
        # follow-the-bytes must see through).
        *dirs, name = self.path.split("/")[2:]
        stem = name.removesuffix(".jpg")
        f = Path(self.directory, "fmp4", *dirs) / ("init.mp4" if stem == "init" else f"seg{stem}.m4s")
        if not f.is_file():
            self.send_error(404)
            return
        body = FAKE_JPEG_HEADER + f.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _embed_only(self) -> None:
        # An embed host that only plays on the page it's embedded in.
        if "/embed.html" not in (self.headers.get("Referer") or ""):
            self.send_error(403, "Embedding only")
            return
        body = b'<!doctype html><title>Embedded Clip</title><video controls src="/clip.mp4"></video>'
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _opaque_manifest(self) -> None:
        # The HLS test playlist under a name and type that give nothing away.
        text = (Path(self.directory) / "hls" / "index.m3u8").read_text(encoding="utf-8")
        body = re.sub(r"(?m)^index", "/hls/index", text).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _ranged(self) -> None:
        # A media file under an opaque name, served only in byte ranges.
        data = (Path(self.directory) / "ranged" / self.path.split("/")[2]).read_bytes()
        m = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or "")
        start = int(m[1]) if m else 0
        end = min(int(m[2]), len(data) - 1) if m and m[2] else len(data) - 1
        if start >= len(data):
            self.send_error(416)
            return
        self.send_response(206)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        self.wfile.write(data[start:end + 1])


FAKE_JPEG_HEADER = bytes.fromhex("ffd8ffe000104a464946") + bytes(118)  # 128 bytes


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
    # A 30 s feature, small, and a 3 s promo, much bigger: size alone would
    # pick the promo. (Length says which one the page is about.)
    _ffmpeg("-f", "lavfi", "-i", "testsrc=size=160x120:rate=5", "-f", "lavfi", "-i", "sine",
            "-t", "30", "-c:v", "libx264", "-crf", "40", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "16k",
            "-shortest", str(root / "feature.mp4"))
    # A 70 s film: long enough to count as "found it" (KEEP_LOOKING_UNDER).
    _ffmpeg("-f", "lavfi", "-i", "testsrc=size=160x120:rate=5", "-f", "lavfi", "-i", "sine",
            "-t", "70", "-c:v", "libx264", "-crf", "40", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "16k",
            "-shortest", str(root / "film.mp4"))
    _ffmpeg("-f", "lavfi", "-i", "testsrc2=size=640x480:rate=30", "-f", "lavfi", "-i", "sine",
            "-t", "3", "-c:v", "libx264", "-crf", "8", "-pix_fmt", "yuv420p", "-c:a", "aac",
            "-shortest", str(root / "promo.mp4"))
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

    # 60 s of separate video and audio fMP4 pieces (2 s each), for follow-the-bytes.
    # Video in two renditions (the test player picks the low one, as a headless
    # player usually does) and audio.
    h264 = ["-c:v", "libx264", "-profile:v", "baseline", "-level", "3.0", "-pix_fmt", "yuv420p", "-g", "50"]
    vp9 = ["-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8", "-b:v", "200k", "-g", "50"]
    for track, src, codec in (("v/240p", "testsrc=size=320x240:rate=25", h264),
                              ("v/360p", "testsrc=size=480x360:rate=25", h264),
                              ("vp9", "testsrc=size=320x240:rate=25", vp9),
                              ("a", "sine=frequency=440", ["-c:a", "aac", "-b:a", "64k"])):
        d = root / "fmp4" / track
        d.mkdir(parents=True)
        _ffmpeg("-f", "lavfi", "-i", src, "-t", "60", *codec, "-f", "hls", "-hls_time", "2",
                "-hls_segment_type", "fmp4", "-hls_fmp4_init_filename", str(d / "init.mp4"),
                "-hls_segment_filename", str(d / "seg%d.m4s"), "-hls_playlist_type", "vod", str(d / "index.m3u8"))
    # ...and the same video as one fragmented MP4, fetched by byte range.
    (root / "ranged").mkdir()
    _ffmpeg("-f", "lavfi", "-i", "testsrc=size=160x120:rate=25", "-t", "60", "-c:v", "libx264",
            "-profile:v", "baseline", "-level", "3.0", "-pix_fmt", "yuv420p", "-g", "50",
            "-movflags", "frag_keyframe+empty_moov+default_base_moof", "-f", "mp4", str(root / "ranged" / "movie.bin"))

    handler = functools.partial(_Handler, directory=str(root))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
