"""End-to-end: real yt-dlp, real Chrome/Chromium, local test site."""

from __future__ import annotations

import json
import subprocess
import threading
import time
from pathlib import Path

import pytest

from vidgrab import browser as browser_mod
from vidgrab.browser import BrowserManager
from vidgrab.errors import DRMProtectedError, LoginRequiredError, NoMediaFoundError
from vidgrab.models import Job
from vidgrab.pipeline import JobContext, run_pipeline

pytestmark = pytest.mark.browser


def probe(path: Path) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type,height", "-of", "json", str(path)],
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


async def test_disguised_numbered_pieces_followed_and_fetched(settings, media_server):
    from conftest import _Handler

    _Handler.browser_hits.pop("/segments.html", None)
    result = await run(settings, f"{media_server}/segments.html")
    assert result.method == "follow-the-bytes"
    info = probe(result.files[0])
    assert {s["codec_type"] for s in info["streams"]} == {"video", "audio"}
    assert float(info["format"]["duration"]) == pytest.approx(60, abs=1.5)
    # The player played 240p; the 360p rendition was found and downloaded instead.
    assert max(s.get("height", 0) for s in info["streams"]) == 360
    # Sniffing handed its page to capture: the page was loaded once.
    assert _Handler.browser_hits["/segments.html"] == 1


async def test_quality_cap_is_respected(settings, media_server):
    from vidgrab.models import JobOptions

    browser = BrowserManager(settings)
    try:
        job = Job(url=f"{media_server}/segments.html", options=JobOptions(quality="240"))
        ctx = JobContext(job, settings, browser, threading.Event(), lambda **f: None)
        result = await run_pipeline(ctx)
    finally:
        await browser.close()
    assert result.method == "follow-the-bytes"
    assert max(s.get("height", 0) for s in probe(result.files[0])["streams"]) == 240


async def test_byte_ranges_of_one_resource_followed_and_fetched(settings, media_server):
    result = await run(settings, f"{media_server}/ranged.html")
    assert result.method == "follow-the-bytes"
    assert float(probe(result.files[0])["format"]["duration"]) == pytest.approx(60, abs=1.5)


async def test_service_workers_are_blocked(settings, media_server):
    # A worker answering the page's requests would hide them from the sniffer.
    # Blocked, a worker can still register, but never becomes ready or controls the page.
    browser = BrowserManager(settings)
    try:
        page = await (await browser.context()).new_page()
        await page.goto(f"{media_server}/plain.html")
        await page.evaluate("navigator.serviceWorker && navigator.serviceWorker.register('/sw.js').catch(() => {})")
        await page.wait_for_timeout(1500)
        await page.reload()
        assert not await page.evaluate("!!(navigator.serviceWorker && navigator.serviceWorker.controller)")
    finally:
        await browser.close()


@pytest.mark.parametrize("query", ["", "?data=1"])
async def test_playlist_built_in_memory_is_found(settings, media_server, query):
    result = await run(settings, f"{media_server}/blob_manifest.html{query}")
    assert result.method == "browser-hls"
    assert float(probe(result.files[0])["format"]["duration"]) == pytest.approx(3, abs=0.5)


async def test_player_reports_a_source_the_network_hides(settings, media_server):
    result = await run(settings, f"{media_server}/player_source.html")
    assert result.method == "browser-hls"
    assert float(probe(result.files[0])["format"]["duration"]) == pytest.approx(3, abs=0.5)


async def test_players_are_asked_for_their_best_rendition(settings, media_server):
    browser = BrowserManager(settings)
    try:
        page = await browser._new_page(browser_mod._PageEvents(), capture=False)
        await page.goto(f"{media_server}/player_source.html")
        await page.wait_for_function("window.hls && window.hls.url")
        assert await page.evaluate("window.__vgTopQuality()") == 1
        assert await page.evaluate("[hls.currentLevel, hls.autoLevelCapping]") == [1, -1]  # the 720p level, uncapped
    finally:
        await browser.close()


async def test_embedded_player_goes_to_ytdlp_with_the_page_as_referer(settings, media_server, monkeypatch):
    import urllib.error
    import urllib.request

    from vidgrab import engine

    # Stand in for an embed host yt-dlp has an extractor for.
    real = engine.has_site_extractor
    monkeypatch.setattr(engine, "has_site_extractor", lambda u: "/embedonly/" in u or real(u))
    with pytest.raises(urllib.error.HTTPError):  # the embed refuses to play anywhere else
        urllib.request.urlopen(f"{media_server}/embedonly/player.html")

    result = await run(settings, f"{media_server}/embed.html")
    assert result.method == "embed (127.0.0.1)"
    assert float(probe(result.files[0])["format"]["duration"]) == pytest.approx(3, abs=0.5)


async def test_click_to_load_placeholders_count_as_embeds(settings, media_server):
    browser = BrowserManager(settings)
    try:
        page = await browser._new_page(browser_mod._PageEvents(), capture=False)
        await page.route("**/*ytimg.com/**", lambda r: r.fulfill(status=204))  # no network in tests
        await page.goto(f"{media_server}/facades.html")
        embeds = await browser._supported_embeds(page)
    finally:
        await browser.close()
    assert embeds == [  # biggest first; the ad iframe isn't a player
        "https://www.youtube.com/embed/aqz-KE-bpKQ",
        "https://www.youtube.com/embed/goiWrNiaT0I",
        "https://player.vimeo.com/video/76979871",
    ]


async def test_ads_are_blocked_and_never_downloaded(settings, media_server):
    from conftest import _Handler

    result = await run(settings, f"{media_server}/ads.html")
    assert not any(path.startswith("/adserver/") for path in _Handler.hits)  # never even requested
    assert result.method == "browser-file"
    assert {s["codec_type"] for s in probe(result.files[0])["streams"]} == {"video", "audio"}  # the real clip


async def test_player_in_a_worker_is_captured(settings, media_server):
    # The MediaSource lives in a dedicated worker: appends never happen on the page.
    result = await run(settings, f"{media_server}/worker_mse.html")
    assert result.method == "mse-capture"
    assert float(probe(result.files[0])["format"]["duration"]) == pytest.approx(3, abs=0.5)


async def test_player_in_a_worker_is_followed(settings, media_server):
    # Its pieces are fetched by the worker too, which the page's network events don't show.
    result = await run(settings, f"{media_server}/worker_mse.html?long=1")
    assert result.method == "follow-the-bytes"
    info = probe(result.files[0])
    assert {s["codec_type"] for s in info["streams"]} == {"video", "audio"}
    assert float(info["format"]["duration"]) == pytest.approx(60, abs=1.5)
    assert max(s.get("height", 0) for s in info["streams"]) == 360  # upgraded from the 240p it played


async def test_video_address_written_in_the_page_is_used(settings, media_server):
    # The player never starts (it waits behind a check), so nothing is ever
    # requested; the address is in the iframe's markup.
    result = await run(settings, f"{media_server}/dom_source.html")
    assert result.method == "browser-file"
    assert float(probe(result.files[0])["format"]["duration"]) == pytest.approx(3, abs=0.5)


async def test_server_picker_is_clicked_until_a_player_appears(settings, media_server):
    # No player until a server is chosen; the first one is broken.
    result = await run(settings, f"{media_server}/servers.html")
    assert result.method == "browser-file"
    assert float(probe(result.files[0])["format"]["duration"]) == pytest.approx(3, abs=0.5)


async def test_unreachable_site_fails_fast_and_says_so(settings):
    from vidgrab.errors import VidgrabError

    t = time.monotonic()
    with pytest.raises(VidgrabError, match="Couldn't open the page"):
        await run(settings, "http://127.0.0.1:9/watch/1")  # nothing listens on port 9
    assert time.monotonic() - t < 30  # not 45 s of loading plus 45 s of waiting


async def test_the_film_not_the_bigger_promo_beside_it(settings, media_server):
    # Both files are sniffed; the promo is several times bigger. The page's
    # main player is 30 s long, the promo 3 s: the film is what's downloaded.
    result = await run(settings, f"{media_server}/feature_and_promo.html")
    assert result.method == "browser-file"
    assert float(probe(result.files[0])["format"]["duration"]) == pytest.approx(30, abs=1)


async def test_a_stand_in_clip_isnt_the_video_the_server_button_is(settings, media_server):
    # The visible "player" is a 3 s clip; the film appears once "StreamXY" is picked.
    result = await run(settings, f"{media_server}/decoy.html")
    assert float(probe(result.files[0])["format"]["duration"]) == pytest.approx(70, abs=1)


async def test_a_trailer_preloading_in_a_hidden_frame_isnt_the_film(settings, media_server):
    # A 60 s HLS trailer loads at once where nobody can see it; the film needs
    # a click on the player box first.
    result = await run(settings, f"{media_server}/hidden_trailer.html")
    assert float(probe(result.files[0])["format"]["duration"]) == pytest.approx(70, abs=1)


async def test_a_player_that_wont_play_with_ads_blocked_gets_its_ads(settings, media_server):
    result = await run(settings, f"{media_server}/adwall.html")
    assert float(probe(result.files[0])["format"]["duration"]) == pytest.approx(70, abs=1)
