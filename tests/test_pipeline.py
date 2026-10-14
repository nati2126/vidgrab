"""End-to-end: real yt-dlp, real Chrome/Chromium, local test site."""

from __future__ import annotations

import json
import subprocess
import threading
from pathlib import Path

import pytest

from vidgrab.browser import BrowserManager
from vidgrab.errors import DRMProtectedError, LoginRequiredError, NoMediaFoundError
from vidgrab.models import Job
from vidgrab.pipeline import JobContext, run_pipeline

pytestmark = pytest.mark.browser


def probe(path: Path) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type", "-of", "json", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout
    return json.loads(out)


async def run(settings, url: str, cookies: list[dict] | None = None):
    browser = BrowserManager(settings)
    events: list[dict] = []
    try:
        if cookies:  # as if the user had signed in through the sign-in window
            await (await browser.context()).add_cookies(cookies)
        ctx = JobContext(Job(url=url), settings, browser, threading.Event(), lambda **f: events.append(f))
        return await run_pipeline(ctx)
    finally:
        await browser.close()


async def test_plain_page_uses_ytdlp_fast_path(settings, media_server):
    result = await run(settings, f"{media_server}/plain.html")
    assert result.method == "yt-dlp"
    assert result.files[0].is_file()


async def test_js_injected_video_found_by_browser(settings, media_server):
    result = await run(settings, f"{media_server}/js_video.html")
    assert result.method == "browser-file"
    assert result.title == "Injected Player"
    info = probe(result.files[0])
    assert {s["codec_type"] for s in info["streams"]} == {"video", "audio"}


async def test_fetch_only_hls_found_by_browser(settings, media_server):
    result = await run(settings, f"{media_server}/hls_fetch.html")
    assert result.method == "browser-hls"
    assert float(probe(result.files[0])["format"]["duration"]) == pytest.approx(3, abs=0.5)


async def test_blob_player_captured_via_mse(settings, media_server):
    result = await run(settings, f"{media_server}/mse.html")
    assert result.method == "mse-capture"
    out = result.files[0]
    assert out.suffix == ".mkv" and out.parent == settings.download_dir
    assert float(probe(out)["format"]["duration"]) == pytest.approx(3, abs=0.5)


async def test_quality_switch_during_capture_is_joined(settings, media_server):
    result = await run(settings, f"{media_server}/mse_switch.html")
    assert result.method == "mse-capture"
    info = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=width,height", "-of", "json",
         str(result.files[0])], capture_output=True, text=True, check=True).stdout)
    # Both renditions, scaled to the larger one, back to back.
    assert (info["streams"][0]["width"], info["streams"][0]["height"]) == (640, 480)
    assert float(info["format"]["duration"]) == pytest.approx(6, abs=0.6)


async def test_drm_page_is_refused(settings, media_server):
    # Must be caught by the browser's EME hook, not by anything matching the URL.
    with pytest.raises(DRMProtectedError, match="setMediaKeys"):
        await run(settings, f"{media_server}/drm.html")


async def test_page_without_video_fails_cleanly(settings, media_server):
    with pytest.raises(NoMediaFoundError):
        await run(settings, f"{media_server}/empty.html")


async def test_signed_in_session_is_passed_to_ytdlp(settings, media_server):
    session = [{"name": "session", "value": "ok", "url": media_server}]
    result = await run(settings, f"{media_server}/private.html", cookies=session)
    assert result.method == "yt-dlp (signed in)"
    assert result.files[0].is_file()


async def test_bot_check_page_asks_for_sign_in(settings, media_server):
    with pytest.raises(LoginRequiredError, match="Prove your humanity"):
        await run(settings, f"{media_server}/challenge.html")


async def test_live_ad_stream_is_not_mistaken_for_the_video(settings, media_server):
    # Before the fix: the ad's live playlist was recorded forever, or one of its
    # 1-second *.mp4 segments was saved and reported as "done".
    with pytest.raises(NoMediaFoundError, match="live stream"):
        await run(settings, f"{media_server}/live_ad.html")


async def test_real_video_wins_over_live_ad(settings, media_server):
    result = await run(settings, f"{media_server}/live_ad_and_video.html")
    assert result.method == "browser-file"
    info = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=width", "-of", "json", str(result.files[0])],
        capture_output=True, text=True, check=True).stdout)
    assert info["streams"][0]["width"] == 320  # the real clip, not the 160px ad


async def test_extras_are_embedded(settings, media_server):
    result = await run(settings, f"{media_server}/plain.html")
    tags = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format_tags", "-of", "json", str(result.files[0])],
        capture_output=True, text=True, check=True).stdout)["format"]["tags"]
    assert any(v == "Plain Video (1)" or "Plain Video" in v for v in tags.values())


async def test_page_with_two_videos_downloads_both_once(settings, media_server):
    result = await run(settings, f"{media_server}/two_videos.html")
    # yt-dlp resolves both embeds itself; they must come back as files, not be re-queued.
    assert result.entries == [] and len(result.files) == 2


async def test_aes128_hls_is_decrypted_not_refused(settings, media_server):
    # Segments are AES-128 encrypted with the key served as a plain file. That's
    # transport obfuscation, not DRM: it must download and decode, not be refused.
    import urllib.request

    with urllib.request.urlopen(f"{media_server}/aes/index.m3u8") as r:
        assert "#EXT-X-KEY:METHOD=AES-128" in r.read().decode()  # the stream really is encrypted
    result = await run(settings, f"{media_server}/aes_hls.html")
    assert result.method == "browser-hls"
    info = probe(result.files[0])
    assert {s["codec_type"] for s in info["streams"]} == {"video", "audio"}
    assert float(info["format"]["duration"]) == pytest.approx(3, abs=0.5)
    # and it decodes cleanly end to end (wrong key = garbage = decode errors)
    errors = subprocess.run(["ffmpeg", "-v", "error", "-i", str(result.files[0]), "-f", "null", "-"],
                            capture_output=True, text=True).stderr
    assert errors.strip() == ""
