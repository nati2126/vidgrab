"""What the installer relies on: an installed copy runs uv from its own folder,
`vidgrab setup` fetches ffmpeg (checked against its checksum), and YouTube's
JavaScript runtime comes with the packages."""

from __future__ import annotations

import hashlib
import http.server
import io
import json
import subprocess
import sys
import threading
import zipfile
from dataclasses import replace
from pathlib import Path

import pytest

from vidgrab import components, desktop, updates


def test_an_installed_copy_runs_its_own_uv_in_its_own_folder(tmp_path):
    assert not updates.is_installed_copy(tmp_path)
    assert updates.uv_env(tmp_path) == {} and "--no-dev" not in updates.sync_args(tmp_path)

    (tmp_path / "uv.exe").write_bytes(b"")
    assert updates.is_installed_copy(tmp_path)
    assert updates.uv_exe(tmp_path) == str(tmp_path / "uv.exe")
    env = updates.uv_env(tmp_path)
    assert env["UV_PYTHON_INSTALL_DIR"] == str(tmp_path / ".python")
    assert env["UV_CACHE_DIR"] == str(tmp_path / ".uv-cache") and env["UV_PYTHON_PREFERENCE"] == "only-managed"
    code = updates.restart_command(1, tmp_path)[-1]
    compile(code, "<restart helper>", "exec")
    assert str(tmp_path / "uv.exe") in code.replace("\\\\", "\\") and "'--no-dev'" in code and "UV_PYTHON_INSTALL_DIR" in code


def test_an_installed_copy_leaves_shortcuts_to_its_setup_program(tmp_path, monkeypatch):
    monkeypatch.setattr(updates, "is_installed_copy", lambda project_dir=None: True)
    monkeypatch.setattr(desktop, "install_shortcuts", lambda *a, **k: pytest.fail("made shortcuts"))
    desktop.ensure_shortcuts_once(tmp_path)


def test_ffmpeg_fetched_by_setup_is_used_when_none_is_on_path(settings, monkeypatch):
    monkeypatch.setattr("vidgrab.config.shutil.which", lambda name: None)
    s = replace(settings, ffmpeg_path=None)
    assert s.ffmpeg is None
    own = s.data_dir / "ffmpeg" / "ffmpeg.exe"
    own.parent.mkdir(parents=True)
    own.write_bytes(b"MZ")
    assert s.ffmpeg == str(own)


@pytest.fixture
def fake_gyan(monkeypatch):
    """Local stand-ins for Gyan's GitHub release (API + zip) and gyan.dev."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name in ("ffmpeg.exe", "ffprobe.exe", "ffplay.exe"):
            z.writestr(f"ffmpeg-9.0-essentials_build/bin/{name}", f"fake {name}" * 5000)
        z.writestr("ffmpeg-9.0-essentials_build/README.txt", "hi")
    body = buf.getvalue()
    state = {"api": True, "drop_once": False, "zip_gets": 0, "sha": hashlib.sha256(body).hexdigest()}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            base = f"http://127.0.0.1:{self.server.server_port}"
            if self.path == "/release":
                if not state["api"]:
                    return self.send_error(503)
                data = json.dumps({"assets": [
                    {"name": "ffmpeg-9.0-essentials_build.7z", "digest": "sha256:" + "1" * 64,
                     "browser_download_url": base + "/x.7z"},
                    {"name": "ffmpeg-9.0-essentials_build.zip", "digest": "sha256:" + state["sha"],
                     "browser_download_url": base + "/ffmpeg.zip"},
                ]}).encode()
            elif self.path == "/gyan.zip.sha256":
                data = state["sha"].encode()
            elif self.path in ("/ffmpeg.zip", "/gyan.zip"):
                state["zip_gets"] += 1
                start = int(self.headers.get("Range", "bytes=0-")[6:].rstrip("-") or 0)
                part = body[start:]
                self.send_response(206 if start else 200)
                self.send_header("Content-Length", str(len(part)))
                self.end_headers()
                if state["drop_once"]:
                    state["drop_once"] = False
                    self.wfile.write(part[: len(part) // 3])
                    self.wfile.flush()
                    self.connection.close()  # the connection drops a third of the way in
                    return
                self.wfile.write(part)
                return
            else:
                return self.send_error(404)
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    monkeypatch.setattr(components, "FFMPEG_RELEASE_API", base + "/release")
    monkeypatch.setattr(components, "FFMPEG_ZIP", base + "/gyan.zip")
    monkeypatch.setattr(components, "FFMPEG_SHA256", base + "/gyan.zip.sha256")
    monkeypatch.setattr(components.time, "sleep", lambda s: None)
    yield state
    srv.shutdown()


def test_setup_fetches_ffmpeg_and_checks_it(settings, fake_gyan):
    said = []
    path = components.install_ffmpeg(settings, said.append)
    folder = settings.data_dir / "ffmpeg"
    assert path == folder / "ffmpeg.exe" and path.read_text().startswith("fake ffmpeg.exe")
    assert sorted(p.name for p in folder.iterdir()) == ["ffmpeg.exe", "ffprobe.exe"]  # only what's needed
    assert any("100%" in m for m in said)


def test_ffmpeg_comes_from_gyan_dev_when_github_is_down(settings, fake_gyan):
    fake_gyan["api"] = False
    assert components.ffmpeg_source()[0].endswith("/gyan.zip")
    assert components.install_ffmpeg(settings, lambda m: None).exists()


def test_a_dropped_ffmpeg_download_resumes(settings, fake_gyan):
    fake_gyan["drop_once"] = True
    said = []
    assert components.install_ffmpeg(settings, said.append).exists()  # and the checksum matched
    assert fake_gyan["zip_gets"] == 2 and any("resuming" in m for m in said)


def test_a_tampered_ffmpeg_download_is_refused(settings, fake_gyan):
    fake_gyan["sha"] = "0" * 64
    with pytest.raises(RuntimeError, match="checksum"):
        components.install_ffmpeg(settings, lambda m: None)
    assert not list((settings.data_dir / "ffmpeg").iterdir())


def test_youtubes_javascript_runtime_comes_with_the_packages():
    from vidgrab.engine import js_runtimes

    deno = js_runtimes()["deno"].get("path")
    assert deno and Path(deno).is_file()


def test_python_dash_m_vidgrab_works():
    out = subprocess.run([sys.executable, "-m", "vidgrab", "--version"], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0 and out.stdout.strip()


def test_setup_reports_what_it_found(settings, monkeypatch):
    s = replace(settings, ffmpeg_path=sys.executable)  # "found"
    said = []
    assert components.setup(s, said.append) == 0
    assert said[0].startswith("ffmpeg: ") and any("JavaScript runtime" in m for m in said)
