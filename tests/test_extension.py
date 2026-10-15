"""The browser extension, end to end: real extension in Chromium, real server."""

from __future__ import annotations

import json
import socket
import subprocess
import time
import urllib.request
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from vidgrab.api import create_app
from vidgrab.errors import LoginRequiredError
from vidgrab.jobs import JobManager
from vidgrab.store import JobStore

EXTENSION = Path(__file__).parent.parent / "extension"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _get(url: str):
    with urllib.request.urlopen(url, timeout=5) as r:
        return json.load(r)


# ---- API contract (no browser) ---------------------------------------------------

def test_capture_endpoint_filters_media_and_keeps_cookies_out_of_the_db(settings):
    from tests.test_jobs import FakeBrowser, make_runner

    store = JobStore(settings.db_path)
    m = JobManager(settings, store, FakeBrowser(), runner=make_runner(settings, {}))
    app = create_app(settings, manager=m)
    payload = {
        "page_url": "https://site.example/watch/1",
        "title": "My Video",
        "user_agent": "Mozilla/5.0 Test",
        "quality": "720",
        "media": [
            {"url": "https://cdn.example/v/master.m3u8", "content_type": "application/vnd.apple.mpegurl",
             "headers": {"Referer": "https://site.example/", "Cookie": "leak=1", "X-Token": "t"}},
            {"url": "https://cdn.example/v/seg-00001.ts", "content_type": "video/mp2t"},
            {"url": "https://pubads.g.doubleclick.net/ad.mp4", "content_type": "video/mp4"},
            {"url": "blob:https://site.example/x"},
        ],
        "cookies": [{"name": "sid", "value": "SECRET-SESSION", "domain": ".site.example", "secure": True,
                     "expirationDate": 1999999999.0}],
    }
    with TestClient(app, base_url="http://127.0.0.1") as client:
        r = client.post("/api/capture", json=payload)
        assert r.status_code == 201, r.text
        job = r.json()
        assert job["title"] == "My Video" and job["options"]["quality"] == "720"
        cap = m._captures[job["id"]]
        assert [c.url for c in cap.candidates] == ["https://cdn.example/v/master.m3u8"]
        assert cap.candidates[0].headers == {"Referer": "https://site.example/", "X-Token": "t"}  # no Cookie header
        assert cap.cookies[0]["value"] == "SECRET-SESSION"
        assert client.post("/api/capture", json={**payload, "page_url": "file:///c:/x"}).status_code == 422
    raw = Path(settings.db_path).read_bytes() + b"".join(
        p.read_bytes() for p in Path(settings.db_path).parent.glob("*.sqlite3-wal"))
    assert b"SECRET-SESSION" not in raw  # session cookies never hit the disk
    store.close()


# ---- end to end -----------------------------------------------------------------------

async def test_without_extension_members_page_hits_bot_check(settings, media_server):
    from tests.test_pipeline import run

    with pytest.raises(LoginRequiredError):
        await run(settings, f"{media_server}/members/watch.html")


@pytest.mark.browser
def test_extension_sends_signed_in_tab_and_vidgrab_downloads_it(settings, media_server, tmp_path):
    from playwright.sync_api import sync_playwright

    from vidgrab.tray import ServerThread

    settings = replace(settings, port=_free_port())
    server = ServerThread(settings)
    server.start()
    try:
        for _ in range(200):
            if server.started:
                break
            time.sleep(0.05)
        assert server.started, server.error
        base = f"http://127.0.0.1:{settings.port}"

        with sync_playwright() as pw:
            try:
                ctx = pw.chromium.launch_persistent_context(
                    str(tmp_path / "profile"),
                    channel="chromium",  # branded Chrome refuses --load-extension
                    headless=True,
                    args=[f"--disable-extensions-except={EXTENSION}", f"--load-extension={EXTENSION}"],
                )
            except Exception as e:
                pytest.skip(f"Playwright Chromium not available: {e}")
            try:
                sw = ctx.service_workers[0] if ctx.service_workers else ctx.wait_for_event("serviceworker")
                sw.evaluate(f"chrome.storage.local.set({{server: '{base}'}})")
                # The user is signed in to the site in their own browser.
                ctx.add_cookies([{"name": "session", "value": "ok", "url": media_server}])
                page = ctx.new_page()
                with page.expect_response(lambda r: r.url.endswith("index.m3u8")):
                    page.goto(f"{media_server}/members/watch.html")
                assert page.title() == "Members Video"
                page.wait_for_timeout(500)  # let the extension record the request
                tab_id = sw.evaluate(
                    f"chrome.tabs.query({{url: '{media_server}/members/*'}}).then(t => t[0].id)")
                job = sw.evaluate(f"vidgrabSend({tab_id})")
                assert job and job["title"] == "Members Video", job
            finally:
                ctx.close()

        for _ in range(240):
            j = _get(f"{base}/api/jobs/{job['id']}")
            if j["status"] in ("done", "failed", "drm", "cancelled"):
                break
            time.sleep(0.25)
        assert j["status"] == "done", j
        assert j["method"] == "extension-hls"
        out = j["files"][0]
        errors = subprocess.run(["ffmpeg", "-v", "error", "-i", out, "-f", "null", "-"],
                                capture_output=True, text=True).stderr
        assert errors.strip() == ""
    finally:
        server.stop()



# ---- the page hooks (page_hooks.js) --------------------------------------------------

def _with_extension(settings, media_server, tmp_path, drive):
    """Run vidgrab and a Chromium with the extension; `drive(ctx, sw, base)`
    uses the browser and returns job ids. Returns those jobs once finished."""
    from playwright.sync_api import sync_playwright

    from vidgrab.tray import ServerThread

    settings = replace(settings, port=_free_port())
    server = ServerThread(settings)
    server.start()
    try:
        for _ in range(200):
            if server.started:
                break
            time.sleep(0.05)
        assert server.started, server.error
        base = f"http://127.0.0.1:{settings.port}"
        with sync_playwright() as pw:
            try:
                ctx = pw.chromium.launch_persistent_context(
                    str(tmp_path / "profile"), channel="chromium", headless=True,
                    args=[f"--disable-extensions-except={EXTENSION}", f"--load-extension={EXTENSION}"],
                )
            except Exception as e:
                pytest.skip(f"Playwright Chromium not available: {e}")
            try:
                sw = ctx.service_workers[0] if ctx.service_workers else ctx.wait_for_event("serviceworker")
                sw.evaluate(f"chrome.storage.local.set({{server: '{base}'}})")
                job_ids = drive(ctx, sw, base)
            finally:
                ctx.close()
        jobs = []
        for job_id in job_ids:
            for _ in range(480):
                j = _get(f"{base}/api/jobs/{job_id}")
                if j["status"] in ("done", "failed", "drm", "cancelled"):
                    break
                time.sleep(0.25)
            jobs.append(j)
        return jobs
    finally:
        server.stop()


def _send(sw, page_url_prefix: str) -> str:
    tab_id = sw.evaluate(f"chrome.tabs.query({{url: '{page_url_prefix}*'}}).then(t => t[0].id)")
    job = sw.evaluate(f"vidgrabSend({tab_id})")
    assert job, "the extension couldn't send the page"
    return job["id"]


def _duration(path: str) -> float:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", path],
                         capture_output=True, text=True, check=True).stdout
    return float(json.loads(out)["format"]["duration"])


@pytest.mark.browser
def test_extension_follows_the_bytes_of_the_users_player(settings, media_server, tmp_path):
    # The tab plays a player whose pieces are disguised as images: nothing a
    # network view can recognise. The extension reports which responses the
    # player's bytes came from, and vidgrab fetches the rest directly.
    def drive(ctx, sw, base):
        page = ctx.new_page()
        page.goto(f"{media_server}/segments_vp9.html")
        page.evaluate("document.querySelector('video').play()")
        page.wait_for_function("document.querySelector('video').currentTime > 3", timeout=20_000)
        page.wait_for_timeout(2500)  # the extension's video-length report (every 2 s)
        return [_send(sw, f"{media_server}/segments_vp9")]

    (job,) = _with_extension(settings, media_server, tmp_path, drive)
    assert job["status"] == "done", job
    assert job["method"] == "extension (follow-the-bytes)"
    assert _duration(job["files"][0]) == pytest.approx(60, abs=1.5)


@pytest.mark.browser
def test_extension_reports_memory_playlists_and_player_sources(settings, media_server, tmp_path):
    def drive(ctx, sw, base):
        ids = []
        for name in ("blob_manifest.html", "player_source.html"):
            page = ctx.new_page()
            page.goto(f"{media_server}/{name}")
            page.wait_for_timeout(1500)
            ids.append(_send(sw, f"{media_server}/{name}"))
        return ids

    for job in _with_extension(settings, media_server, tmp_path, drive):
        assert job["status"] == "done", job
        assert job["method"] == "extension-hls"  # neither playlist ever crossed the network as one
        assert _duration(job["files"][0]) == pytest.approx(3, abs=0.5)
