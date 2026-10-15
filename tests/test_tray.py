from __future__ import annotations

import json
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from dataclasses import replace

import pytest

from vidgrab import tray
from vidgrab.models import Job, JobStatus


def job(status: JobStatus, title: str, method: str | None = "yt-dlp", error: str | None = None) -> Job:
    return Job(url=f"https://x/{title}", status=status, title=title, method=method, error=error)


def test_icon_renders():
    img = tray.make_icon()
    assert img.size == (64, 64) and img.mode == "RGBA"
    r, g, b, a = img.getpixel((32, 3))
    assert b > 200 and r < 110 and a == 255  # blue tile
    assert img.getpixel((32, 24))[:3] == (255, 255, 255)  # white arrow shaft
    assert img.getpixel((0, 0))[3] < 40  # rounded corner: transparent


def test_icon_file_holds_every_size(tmp_path):
    from PIL import Image

    from vidgrab.icon import ICO_SIZES, save_ico

    with Image.open(save_ico(tmp_path / "v.ico")) as ico:
        assert {s[0] for s in ico.info["sizes"]} == set(ICO_SIZES)


def test_summarize():
    assert tray.summarize([job(JobStatus.DONE, "Cats")]) == ("Download finished", "Cats")
    title, msg = tray.summarize([job(JobStatus.FAILED, "Dogs", error="Site blocked us. More text")])
    assert title == "Download failed" and msg == "Dogs\nSite blocked us"
    assert tray.summarize([job(JobStatus.DONE, "a"), job(JobStatus.DONE, "b"), job(JobStatus.DRM, "c")]) == (
        "Downloads", "2 finished, 1 failed")
    # A playlist "finishing" just means its videos were queued; duplicates aren't news.
    assert tray.summarize([job(JobStatus.DONE, "list", method="playlist")]) is None
    assert tray.summarize([job(JobStatus.DONE, "dup", method="already downloaded")]) is None


def test_notifier_batches_a_burst_into_one(monkeypatch):
    monkeypatch.setattr(tray, "NOTIFY_BATCH_SECONDS", 0.1)
    shown = []
    n = tray.Notifier(lambda message, title: shown.append((title, message)))
    for t in "abc":
        n(job(JobStatus.DONE, t))
    time.sleep(0.4)
    assert shown == [("Downloads", "3 finished")]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows registry")
def test_autostart_roundtrip():
    name = f"vidgrab-test-{uuid.uuid4().hex[:8]}"  # never touches the real entry
    try:
        assert not tray.autostart_enabled(name)
        tray.set_autostart(True, name, command='"C:\\nowhere\\vidgrab-tray.exe"')
        assert tray.autostart_enabled(name)
    finally:
        tray.set_autostart(False, name)
    assert not tray.autostart_enabled(name)


def test_launch_command_points_at_this_install():
    cmd = tray.launch_command()
    assert "vidgrab-tray.exe" in cmd or "-m vidgrab tray" in cmd
    assert cmd.endswith("--background")  # starting with Windows doesn't pop the window up


def test_only_vidgrabs_own_app_window_is_reused():
    from vidgrab.desktop import is_app_window_title

    assert is_app_window_title("vidgrab")
    assert is_app_window_title("45% · 2 active · vidgrab")
    assert not is_app_window_title("vidgrab - Google Chrome")  # a tab in a normal window
    assert not is_app_window_title("nati/vidgrab: Self-hosted video downloader")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows shortcuts")
def test_shortcut_points_at_the_launcher_with_the_icon(tmp_path):
    from vidgrab import desktop

    link = tmp_path / "Desktop" / "vidgrab.lnk"
    assert desktop.install_shortcuts(tmp_path, links=[link]) == [link]
    assert link.exists() and (tmp_path / "vidgrab.ico").exists()
    out = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         f"$s = (New-Object -ComObject WScript.Shell).CreateShortcut('{link}'); $s.TargetPath; $s.IconLocation"],
        capture_output=True, text=True, check=True,
    ).stdout.splitlines()
    target, _ = desktop.launcher()
    assert out[0].lower() == target.lower()
    assert out[1].lower().startswith(str(tmp_path / "vidgrab.ico").lower())
    assert desktop.remove_shortcuts([link]) == [link] and not link.exists()


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.mark.browser
def test_server_thread_serves_downloads_and_notifies(settings, media_server):
    settings = replace(settings, port=_free_port())
    finished: list[Job] = []
    got = threading.Event()
    server = tray.ServerThread(settings, on_finished=lambda j: (finished.append(j), got.set()))
    server.start()
    try:
        for _ in range(200):
            if server.started:
                break
            time.sleep(0.05)
        assert server.started, server.error
        base = f"http://127.0.0.1:{settings.port}"
        with urllib.request.urlopen(f"{base}/api/health", timeout=5) as r:
            assert json.load(r)["ok"]
        req = urllib.request.Request(
            f"{base}/api/jobs", method="POST",
            data=json.dumps({"urls": [f"{media_server}/plain.html"]}).encode(),
            headers={"Content-Type": "application/json"},
        )
        urllib.request.urlopen(req, timeout=5).close()
        assert got.wait(60), "no job-finished callback"
        assert finished[0].status is JobStatus.DONE and finished[0].files
    finally:
        server.stop()
    assert not server.is_alive()


def test_menu_items():
    calls = []
    menu = tray.build_menu(*(lambda *a, n=n: calls.append(n) for n in ("open", "folder", "auto", "quit")))
    import pystray

    items = [i for i in menu.items if i is not pystray.Menu.SEPARATOR]
    assert [i.text for i in items] == ["Open vidgrab", "Open downloads folder", "Start with Windows", "Quit"]
    assert items[0].default
    assert isinstance(items[2].checked, bool)  # evaluates the registry lookup without error
