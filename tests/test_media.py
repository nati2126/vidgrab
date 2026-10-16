import pytest

from vidgrab.engine import format_selector, is_drm_message, quality_options, wants_impersonation
from vidgrab.media import (
    classify,
    detect_block,
    inspect_manifest,
    needs_login,
    rank,
    replay_headers,
    safe_filename,
    to_netscape_cookies,
)
from vidgrab.models import MediaCandidate, MediaKind


def test_classify_manifests_and_files():
    assert classify("https://cdn.x/a/master.m3u8?tok=1", None) is MediaKind.HLS
    assert classify("https://cdn.x/api/play", "application/vnd.apple.mpegURL") is MediaKind.HLS
    assert classify("https://cdn.x/manifest.mpd", None) is MediaKind.DASH
    assert classify("https://cdn.x/movie.mp4", "video/mp4") is MediaKind.FILE
    assert classify("https://cdn.x/stream", "video/webm; codecs=vp9") is MediaKind.FILE


def test_classify_rejects_segments_ads_and_non_http():
    assert classify("https://cdn.x/seg-00012.ts", "video/mp2t") is None
    assert classify("https://cdn.x/v/chunk-3.m4s", None) is None
    assert classify("https://cdn.x/v/segment_12.mp4", "video/mp4") is None
    assert classify("https://cdn.x/v/init.mp4", "video/mp4") is None
    assert classify("https://pubads.g.doubleclick.net/ad.mp4", "video/mp4") is None
    assert classify("blob:https://x/123", "video/mp4") is None
    assert classify("https://x/page.html", "text/html") is None


def test_inspect_hls():
    master = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=800000\nlow.m3u8\n"
    info = inspect_manifest(MediaKind.HLS, master)
    assert info.is_master and not info.drm and not info.live
    aes = '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="k.key"\n#EXTINF:2,\nseg0.ts\n#EXT-X-ENDLIST\n'
    info = inspect_manifest(MediaKind.HLS, aes)
    assert not info.drm and not info.live  # plain AES is not DRM; ENDLIST means VOD
    fairplay = '#EXTM3U\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://x",KEYFORMAT="com.apple.streamingkeydelivery"\n'
    assert inspect_manifest(MediaKind.HLS, fairplay).drm
    widevine = '#EXT-X-KEY:METHOD=SAMPLE-CTR,KEYFORMAT="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"'
    assert inspect_manifest(MediaKind.HLS, widevine).drm


def test_inspect_live_hls_lists_segments():
    live = (
        "#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:230\n"
        '#EXT-X-MAP:URI="init_240p.mp4"\n'
        "#EXTINF:2.0,\n256735622_240p_h264_230_zAb46.mp4?t=1\n"
        '#EXT-X-PART:DURATION=0.5,URI="part_231.0.mp4"\n'
    )
    info = inspect_manifest(MediaKind.HLS, live, "https://cdn.x/b-hls-26/256735622/256735622_240p.m3u8?p=1")
    assert info.live and not info.is_master
    assert info.segments == {
        "https://cdn.x/b-hls-26/256735622/init_240p.mp4",
        "https://cdn.x/b-hls-26/256735622/256735622_240p_h264_230_zAb46.mp4",
        "https://cdn.x/b-hls-26/256735622/part_231.0.mp4",
    }


def test_inspect_dash():
    clear = inspect_manifest(MediaKind.DASH, "<MPD><Period><AdaptationSet/></Period></MPD>")
    assert clear.is_master and not clear.drm and not clear.live
    cenc = '<MPD><AdaptationSet><ContentProtection schemeIdUri="urn:mpeg:dash:mp4protection:2011"/></AdaptationSet></MPD>'
    assert inspect_manifest(MediaKind.DASH, cenc).drm
    assert inspect_manifest(MediaKind.DASH, '<MPD type="dynamic" profiles="x">').live


def test_rank_prefers_master_dedupes_and_penalises_previews():
    cands = [
        MediaCandidate("https://c/preview.mp4", MediaKind.FILE, size=50_000_000),
        MediaCandidate("https://c/v/720.m3u8?a=1", MediaKind.HLS),
        MediaCandidate("https://c/v/master.m3u8?a=1", MediaKind.HLS, is_master=True),
        MediaCandidate("https://c/v/master.m3u8?a=2", MediaKind.HLS, is_master=True),
    ]
    ranked = rank(cands)
    assert ranked[0].url.startswith("https://c/v/master.m3u8")
    assert len(ranked) == 3
    assert ranked[-1].url == "https://c/preview.mp4"


def test_rank_drops_playlist_segments_and_sinks_live_streams():
    seg = "https://cdn/live/256735622_240p_h264_230_zAb46.mp4"
    cands = [
        MediaCandidate("https://cdn/live/256735622_240p.m3u8", MediaKind.HLS, live=True),
        MediaCandidate(seg + "?t=1", MediaKind.FILE, size=300_000),
        MediaCandidate("https://site/video.mp4", MediaKind.FILE, size=5_000_000),
    ]
    ranked = rank(cands, segments={seg})
    assert [c.url for c in ranked] == ["https://site/video.mp4", "https://cdn/live/256735622_240p.m3u8"]


def test_replay_headers_filters():
    out = replay_headers({
        "referer": "https://site/", "user-agent": "UA", "cookie": "secret=1",
        "x-playback-token": "t", "x-client-data": "chrome-telemetry", "accept-encoding": "gzip",
    })
    assert out == {"Referer": "https://site/", "User-Agent": "UA", "X-Playback-Token": "t"}


def test_netscape_cookies():
    text = to_netscape_cookies([
        {"name": "sid", "value": "abc", "domain": ".site.com", "path": "/", "secure": True, "expires": 1999999999.5},
        {"name": "s", "value": "x", "domain": "cdn.site.com", "path": "/", "secure": False, "expires": -1},
    ])
    lines = text.splitlines()
    assert lines[0] == "# Netscape HTTP Cookie File"
    assert lines[2].split("\t") == [".site.com", "TRUE", "/", "TRUE", "1999999999", "sid", "abc"]
    assert lines[3].split("\t")[1] == "FALSE" and lines[3].split("\t")[4] == "0"


def test_safe_filename():
    assert safe_filename('a/b:c*?"<>|d') == "a b c d"
    assert safe_filename("100% real") == "100%% real"
    assert safe_filename("100% real", escape=False) == "100% real"
    assert safe_filename("CON") == "video"
    assert safe_filename("  ...  ") == "video"
    assert len(safe_filename("x" * 500)) == 150


def test_drm_message_detection_ignores_urls():
    assert is_drm_message("ERROR: [Foo] 123: This video is DRM protected")
    assert is_drm_message("Requested format is DRM-protected")
    assert not is_drm_message("ERROR: Unsupported URL: https://example.com/drm.html")
    assert not is_drm_message("HTTP Error 403 on https://cdn.example/drm/master.m3u8")


def test_format_selector():
    assert format_selector("best") == "bv*+ba/b"
    assert format_selector("audio") == "ba/b"
    assert "height<=720" in format_selector("720")


def test_needs_login():
    assert needs_login("[Reddit] 1x5pij7: Account authentication is required. Use --cookies-from-browser")
    assert needs_login("[Instagram] abc: Requested content is not available, rate-limit reached or login required")
    assert needs_login("Sign in to confirm your age. This video may be inappropriate for some users.")
    assert not needs_login("HTTP Error 404: Not Found")
    assert not needs_login("Unable to download webpage: timed out")


def test_detect_block():
    reddit = "Prove your humanity\nWe're committed to safety and security. But not for bots."
    assert detect_block("Reddit - Prove your humanity", reddit) == "Prove your humanity"
    assert detect_block("Just a moment...", "Checking if the site connection is secure")
    assert detect_block("Instagram", "Log in to continue") is not None
    assert detect_block("Funny cat video", "Posted by u/someone. 1.2k comments") is None


def test_quality_options_from_formats():
    info = {
        "duration": 100,
        "formats": [
            {"format_id": "a", "vcodec": "none", "acodec": "opus", "abr": 128, "filesize": 1_600_000},
            {"format_id": "v360", "vcodec": "avc1", "acodec": "none", "height": 360, "tbr": 500, "filesize": 6_000_000},
            {"format_id": "v720", "vcodec": "avc1", "acodec": "none", "height": 720, "tbr": 1500},
            {"format_id": "v1080", "vcodec": "vp9", "acodec": "none", "height": 1080, "fps": 60, "filesize": 40_000_000},
            {"format_id": "muxed", "vcodec": "avc1", "acodec": "mp4a", "height": 360, "tbr": 600, "filesize": 7_000_000},
        ],
    }
    opts = quality_options(info)
    assert [o["quality"] for o in opts] == ["best", "720", "360", "audio"]
    assert opts[0]["label"] == "1080p60" and opts[0]["size"] == 41_600_000
    assert opts[1]["size"] == 1500 * 1000 // 8 * 100 + 1_600_000  # estimated from bitrate
    assert opts[-1]["size"] == 1_600_000


def test_quality_options_single_file_site():
    opts = quality_options({"formats": [{"format_id": "0", "url": "x", "filesize": 5}]})
    assert [o["quality"] for o in opts] == ["best", "audio"]


def test_wants_impersonation():
    assert wants_impersonation(
        '[generic] Got HTTP Error 403 caused by Cloudflare anti-bot challenge; '
        'try again with  --extractor-args "generic:impersonate"')
    assert wants_impersonation("The extractor is attempting impersonation, but no impersonate target is available")
    assert not wants_impersonation("HTTP Error 404: Not Found")


def _fake_run(attempts, outcomes, tmp_path):
    """Stand-in for engine._run: records each attempt's options, then plays `outcomes`."""
    def run(url, opts, cancel, *, download, info=None):
        attempts.append(opts)
        outcome = outcomes[len(attempts) - 1]
        if isinstance(outcome, Exception):
            raise outcome
        f = tmp_path / "v.mp4"
        f.write_bytes(b"x")
        return {"title": "t", "requested_downloads": [{"filepath": str(f)}]}
    return run


CF = 'Got HTTP Error 403 caused by Cloudflare anti-bot challenge; try again with --extractor-args "generic:impersonate"'


def test_cloudflare_block_retries_once_as_browser(settings, tmp_path, monkeypatch):
    import threading

    from vidgrab import engine

    attempts, messages = [], []
    monkeypatch.setattr(engine, "_run", _fake_run(attempts, [engine.YtdlpFailed(CF), "ok"], tmp_path))
    res = engine.download("https://site/v", settings, job_id="j", quality="best",
                          report=lambda **f: messages.append(f.get("message")), cancel=threading.Event())
    assert res.files and len(attempts) == 2
    assert "impersonate" not in attempts[0]
    assert attempts[1]["extractor_args"] == {"generic": {"impersonate": [""]}}
    assert repr(attempts[1]["impersonate"]).startswith("ImpersonateTarget(")
    assert any("bot protection" in (m or "") for m in messages)


def test_impersonation_is_tried_only_once(settings, tmp_path, monkeypatch):
    import threading

    import pytest

    from vidgrab import engine

    attempts = []
    monkeypatch.setattr(engine, "_run", _fake_run(attempts, [engine.YtdlpFailed(CF)] * 5, tmp_path))
    with pytest.raises(engine.YtdlpFailed, match="Cloudflare"):
        engine.download("https://site/v", settings, job_id="j", quality="best",
                        report=lambda **f: None, cancel=threading.Event())
    assert len(attempts) == 2  # plain, then as a browser; no loop


# ---- playlists a page builds in memory -------------------------------------------

def test_manifest_kind_reads_the_text():
    from vidgrab.media import manifest_kind
    from vidgrab.models import MediaKind

    assert manifest_kind("\ufeff#EXTM3U\n#EXTINF:1,\na.ts") is MediaKind.HLS
    assert manifest_kind('<?xml version="1.0"?>\n<MPD xmlns="urn:mpeg:dash:schema:mpd:2011"/>') is MediaKind.DASH
    assert manifest_kind("<html><body>#EXTM3U</body></html>") is None


def test_localize_hls_resolves_against_the_page_and_maps_memory_urls():
    from vidgrab.media import localize_manifest
    from vidgrab.models import MediaKind

    text = '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="k.key"\n#EXT-X-STREAM-INF:BANDWIDTH=1\nblob:https://site/abc\nlow/v.m3u8\n'
    out = localize_manifest(MediaKind.HLS, text, "https://site/watch/1", {"blob:https://site/abc": "file:///tmp/p0.m3u8"})
    assert out.splitlines() == ["#EXTM3U", '#EXT-X-KEY:METHOD=AES-128,URI="https://site/watch/k.key"',
                                "#EXT-X-STREAM-INF:BANDWIDTH=1", "file:///tmp/p0.m3u8", "https://site/watch/low/v.m3u8"]


@pytest.mark.parametrize("text", [
    "#EXTM3U\n#EXTINF:1,\nfile:///C:/Users/me/secret.txt\n",
    '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="file:///etc/passwd"\n#EXTINF:1,\na.ts\n',
    "#EXTM3U\n#EXTINF:1,\nblob:https://site/not-captured\n",
])
def test_localize_refuses_anything_but_http(text):
    from vidgrab.media import localize_manifest
    from vidgrab.models import MediaKind

    assert localize_manifest(MediaKind.HLS, text, "https://site/", {}) is None


def test_localize_dash_anchors_relative_urls_to_the_page():
    from vidgrab.media import localize_manifest
    from vidgrab.models import MediaKind

    mpd = '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011"><Period><BaseURL>media/</BaseURL></Period></MPD>'
    out = localize_manifest(MediaKind.DASH, mpd, "https://site/v/", {})
    assert "<BaseURL>https://site/v/</BaseURL>" in out  # the chain ends at http, never at the local file
    bad = '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011"><BaseURL>file:///C:/</BaseURL></MPD>'
    assert localize_manifest(MediaKind.DASH, bad, "https://site/v/", {}) is None


def test_ad_filter(tmp_path):
    from vidgrab.adfilter import AdFilter

    lst = tmp_path / "easylist.txt"
    lst.write_text("[Adblock Plus 2.0]\n! Title: t\n||adnet.example^\n/preroll/*$media\n", encoding="utf-8")
    f = AdFilter(lst)
    f.ensure()  # fresh file: loaded, not downloaded
    assert f.active
    page = "https://site.example/watch/1"
    assert f.blocks("https://adnet.example/v.m3u8", page, "xhr")
    assert f.blocks("https://cdn.site.example/preroll/a.mp4", page, "media")
    assert not f.blocks("https://cdn.site.example/video/a.mp4", page, "media")
    assert not f.blocks("https://adnet.example/", page, "document", main_document=True)  # the page itself
    assert f.blocks("https://googleads.g.doubleclick.net/x", page, "script")  # built-in hosts still apply


def test_ad_filter_without_a_list_uses_builtin_hosts(tmp_path):
    from vidgrab.adfilter import AdFilter

    f = AdFilter(tmp_path / "missing.txt", list_url="http://127.0.0.1:9/nothing")
    f.ensure()  # download fails quietly
    assert not f.active
    assert f.blocks("https://googleads.g.doubleclick.net/x", "https://site.example/", "script")
    assert not f.blocks("https://cdn.site.example/v.mp4", "https://site.example/", "media")


# ---- lengths, and ranking by them ------------------------------------------------

def test_playlist_lengths():
    from vidgrab.media import inspect_manifest, iso_duration

    vod = "#EXTM3U\n#EXT-X-TARGETDURATION:6\n" + "#EXTINF:6.000,\nseg.ts\n" * 100 + "#EXTINF:4.5,\nlast.ts\n#EXT-X-ENDLIST\n"
    assert inspect_manifest(MediaKind.HLS, vod, "https://x/v.m3u8").duration == 604.5
    live = "#EXTM3U\n#EXTINF:6.0,\na.ts\n#EXTINF:6.0,\nb.ts\n"
    info = inspect_manifest(MediaKind.HLS, live, "https://x/l.m3u8")
    assert info.live and info.duration is None
    master = '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nlow.m3u8\n'
    assert inspect_manifest(MediaKind.HLS, master).duration is None

    mpd = '<?xml version="1.0"?><MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT1H40M3.2S"></MPD>'
    assert inspect_manifest(MediaKind.DASH, mpd).duration == 6003.2
    assert iso_duration("PT45S") == 45 and iso_duration("P1DT1M") == 86460 and iso_duration("PT") is None
    assert iso_duration("") is None and iso_duration("1:30") is None


def _cand(url, kind=MediaKind.FILE, **kw):
    return MediaCandidate(url=url, kind=kind, **kw)


def test_the_stream_as_long_as_the_player_beats_a_bigger_ad():
    from vidgrab.media import RankHints

    ad = _cand("https://ads-cdn.example/promo.mp4?x=1", size=60_000_000)  # big, so size alone picks it
    film = _cand("https://media.example/film.mp4", size=8_000_000)
    assert rank([ad, film])[0] is ad  # length unknown: the old guess

    hints = RankHints(player_duration=5400.0, durations={"https://ads-cdn.example/promo.mp4": 25.0,
                                                         "https://media.example/film.mp4": 5400.0})
    ranked = rank([ad, film], hints=hints)
    assert ranked[0] is film and film.duration == 5400.0 and ad.duration == 25.0


def test_a_preroll_in_the_main_player_doesnt_fool_the_ranking():
    from vidgrab.media import RankHints

    # The player has only shown the 30 s pre-roll so far; the film's own
    # playlist says how long the film is.
    ad = _cand("https://ads.example/pre.m3u8", MediaKind.HLS, duration=30.0)
    film = _cand("https://cdn.example/film.m3u8", MediaKind.HLS, duration=3600.0)
    assert rank([ad, film], hints=RankHints(player_duration=30.0))[0] is film


def test_lengths_say_nothing_on_a_page_of_short_clips():
    from vidgrab.media import length_score

    assert length_score(8.0, 15.0, 15.0) == 0  # a 15 s page: everything is "ad-length"
    assert length_score(None, 600.0, 600.0) == 0
    assert length_score(598.0, 600.0, 600.0) > 0  # what the player plays
    assert length_score(500.0, 600.0, None) < 0 and length_score(30.0, 600.0, None) < length_score(500.0, 600.0, None)


def test_the_sites_usual_video_server_ranks_first():
    from vidgrab.media import RankHints

    other = _cand("https://cdn.other-ads.net/x.mp4", size=40_000_000)
    usual = _cand("https://s3.video-host.org/v/123.mp4", size=30_000_000)
    assert rank([other, usual])[0] is other
    assert rank([other, usual], hints=RankHints(known_hosts=["video-host.org"]))[0] is usual


def test_ad_blocker_walls_are_recognised():
    from vidgrab.media import adblock_wall

    for wall in ("Ad blocker detected Please disable your ad blocker for this site",
                 "AdBlock is enabled. Turn it off to watch.", "Please disable your adblocker to continue",
                 "ADBLOCKER DETECTED!"):
        assert adblock_wall(wall), wall
    for fine in ("Watch now", "This video was blocked in your country", "Our ad policy", ""):
        assert not adblock_wall(fine), fine


def test_junk_is_dropped_only_when_something_better_exists():
    from vidgrab.media import drop_junk, is_junk

    decoy = _cand("https://site.example/player.mp4")
    trailer = _cand("https://cdn.example/trailer.m3u8", MediaKind.HLS, duration=124.0, hidden=True)
    cam = _cand("https://cams.example/live.m3u8", MediaKind.HLS, live=True)
    film = _cand("https://cdn.example/film.m3u8", MediaKind.HLS, duration=5400.0)
    lengths = {"https://site.example/player.mp4": 5.0}
    assert is_junk(decoy, lengths) and is_junk(trailer) and is_junk(cam) and not is_junk(film)
    assert drop_junk([decoy, trailer, cam, film], lengths) == [film]
    assert drop_junk([decoy, trailer], lengths) == [decoy, trailer]  # nothing better: keep them
    assert drop_junk([decoy, trailer], lengths, others=True) == []  # an embedded player is better
