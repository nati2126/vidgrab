"""Follow the bytes: matching appended chunks to responses, inferring plans,
and downloading them (with a fake fetcher; no browser)."""

from __future__ import annotations

import os

import pytest

from vidgrab import follow

HEADER = b"\xff\xd8\xff\xe0" + bytes(124)  # a fake JPEG header, 128 bytes
INIT = b"\x00\x00\x00\x18ftypisom" + os.urandom(200)


def piece(n: int) -> bytes:
    """An fMP4 media piece: a moof box with some payload."""
    body = os.urandom(1000 + n)
    return (8 + len(body)).to_bytes(4, "big") + b"moof" + body


PIECES = {n: piece(n) for n in range(10)}


def seg_url(n: int) -> str:
    return f"https://cdn.example/v/720/seg-{n}.jpg?tok=abc"


def played(pieces: range, *, header: bytes = HEADER):
    """What the evidence looks like after the player played `pieces`."""
    bodies = [follow.Body("https://cdn.example/v/720/init.jpg", {"Referer": "https://site"}, header + INIT)]
    appends = [follow.Append.of("v", "video/mp4", INIT, init=True)]
    for n in pieces:
        bodies.append(follow.Body(seg_url(n), {"Referer": "https://site"}, header + PIECES[n]))
        appends.append(follow.Append.of("v", "video/mp4", PIECES[n], init=False))
    bodies.append(follow.Body("https://ads.example/preroll.mp4", {}, os.urandom(5000)))  # never played
    hits = {id(a): h for a in appends if (h := follow.locate(a, bodies))}
    return bodies, appends, hits


# ---- inference -----------------------------------------------------------------

def test_number_pattern_picks_the_counter():
    urls = [f"https://cdn.example/v2/720p/seg-{n}.m4s?t=9" for n in (4, 5, 6)]
    prefix, suffix, width, nums = follow.number_pattern(urls)
    assert (prefix, suffix, width, nums) == ("https://cdn.example/v2/720p/seg-", ".m4s?t=9", 0, [4, 5, 6])


def test_number_pattern_keeps_zero_padding_and_steps():
    urls = [f"https://x/chunk_{n:05d}.ts" for n in (0, 2000, 4000)]
    _, _, width, nums = follow.number_pattern(urls)
    assert width == 5 and nums == [0, 2000, 4000]


@pytest.mark.parametrize("urls", [
    ["https://x/a-1.m4s", "https://x/b-2.m4s", "https://x/a-3.m4s"],  # more than the counter changes
    ["https://x/seg-1.m4s", "https://x/seg-3.m4s", "https://x/seg-4.m4s"],  # uneven steps
    ["https://x/seg-1.m4s", "https://x/seg-1.m4s"],  # the same piece twice
])
def test_number_pattern_rejects(urls):
    assert follow.number_pattern(urls) is None


def test_locate_sees_through_a_disguise():
    bodies, appends, hits = played(range(3))
    hit = hits[id(appends[1])]
    assert hit.body.url == seg_url(0) and hit.offset == len(HEADER)
    assert all(h.body.url != "https://ads.example/preroll.mp4" for h in hits.values())


def test_numbered_plan():
    _, appends, hits = played(range(2, 6))
    plan = follow.plan_track(appends, hits)
    src = plan.source
    assert isinstance(src, follow.NumberedPlan)
    assert (src.first, src.step, src.strip) == (2, 1, len(HEADER))
    assert src.url(7) == seg_url(7)
    assert plan.init == INIT and src.signatures == {b"moof"}
    assert set(src.known) == {2, 3, 4, 5}


def test_no_plan_until_enough_pieces():
    _, appends, hits = played(range(2))
    assert follow.plan_track(appends, hits) is None


def test_no_plan_when_something_played_is_unexplained():
    bodies, appends, hits = played(range(4))
    stray = follow.Append.of("v", "video/mp4", piece(99), init=False)  # came from nowhere we saw
    assert follow.plan_track([*appends, stray], hits) is None


def test_ranged_plan():
    data = INIT + b"".join(PIECES.values())
    url = "https://cdn.example/blob/7"
    bodies, appends = [], [follow.Append.of("v", "video/mp4", data[:600], init=True)]
    for start in range(600, 3600, 1000):
        chunk = data[start:start + 1000]
        bodies.append(follow.Body(url, {}, chunk, range_start=start, total=len(data)))
        appends.append(follow.Append.of("v", "video/mp4", chunk, init=False))
    hits = {id(a): h for a in appends if (h := follow.locate(a, bodies))}
    plan = follow.plan_track(appends, hits)
    assert isinstance(plan.source, follow.RangedPlan)
    assert plan.source.size == len(data) and plan.source.known[0] == (600, 1000, follow.sha1(data[600:1600]))


# ---- downloading ---------------------------------------------------------------

def fake_server(pieces: dict[int, bytes], *, header: bytes = HEADER, error_page_after: int | None = None):
    seen = []

    async def get(url: str, headers: dict[str, str]) -> tuple[int, bytes]:
        seen.append(url)
        n = int(url.split("seg-")[1].split(".")[0])
        if n in pieces:
            return 200, header + pieces[n]
        if error_page_after is not None and n > error_page_after:
            return 200, b"<html>not found</html>"
        return 404, b""
    return get, seen


async def test_download_numbered_fetches_everything_in_order(tmp_path):
    _, appends, hits = played(range(0, 4))
    plan = follow.plan_track(appends, hits)
    get, _ = fake_server(PIECES)
    out = tmp_path / "v.mp4"
    count = await follow.download_plan(plan, out, get, connections=3)
    assert count == len(PIECES)
    assert out.read_bytes() == INIT + b"".join(PIECES[n] for n in sorted(PIECES))


async def test_download_stops_at_a_200_error_page(tmp_path):
    _, appends, hits = played(range(0, 4))
    plan = follow.plan_track(appends, hits)
    get, _ = fake_server(PIECES, error_page_after=9)
    assert await follow.download_plan(plan, tmp_path / "v.mp4", get) == len(PIECES)


async def test_download_refuses_pieces_that_differ_from_what_played(tmp_path):
    _, appends, hits = played(range(0, 4))
    plan = follow.plan_track(appends, hits)
    get, _ = fake_server({**PIECES, 2: piece(2)})  # the server now sends something else
    with pytest.raises(follow.PlanFailed, match="piece 2 differs"):
        await follow.download_plan(plan, tmp_path / "v.mp4", get)


async def test_download_fails_if_sequence_ends_before_played_pieces(tmp_path):
    _, appends, hits = played(range(3, 7))
    plan = follow.plan_track(appends, hits)
    get, _ = fake_server({n: PIECES[n] for n in range(3, 5)})
    with pytest.raises(follow.PlanFailed, match="ended"):
        await follow.download_plan(plan, tmp_path / "v.mp4", get)


async def test_download_ranged(tmp_path):
    data = os.urandom(follow.RANGE_CHUNK * 2 + 777)
    plan = follow.TrackPlan("v", "video/mp4", follow.RangedPlan(
        "https://cdn/blob", len(data), {}, known=[(1000, 500, follow.sha1(data[1000:1500]))]))

    async def get(url, headers):
        a, b = headers["Range"].removeprefix("bytes=").split("-")
        return 206, data[int(a):int(b) + 1]

    out = tmp_path / "v.mp4"
    assert await follow.download_plan(plan, out, get) == 3
    assert out.read_bytes() == data


# ---- a better rendition --------------------------------------------------------

def mp4_init(height: int, width: int = 0) -> bytes:
    """An init segment whose video track header (tkhd, version 0) says `height`."""
    payload = bytes(4) + bytes(72) + ((width or height * 16 // 9) << 16).to_bytes(4, "big") + (height << 16).to_bytes(4, "big")
    tkhd = (8 + len(payload)).to_bytes(4, "big") + b"tkhd" + payload
    return b"\x00\x00\x00\x18ftypisom" + bytes(12) + tkhd


def test_video_height_reads_the_track_header():
    assert follow.video_height(mp4_init(720)) == 720
    assert follow.video_height(INIT) is None  # no video track header


@pytest.mark.parametrize("url, current, want", [
    ("https://cdn/v/720p/init.mp4", 720, "https://cdn/v/1080p/init.mp4"),
    ("https://cdn/v/1280x720/init.mp4", 720, "https://cdn/v/1920x1080/init.mp4"),
    ("https://cdn/v/q720/init.mp4", 720, "https://cdn/v/q1080/init.mp4"),
])
def test_rendition_rewrites(url, current, want):
    rewrites = follow.rendition_rewrites(url, current)
    assert rewrites[0][0] == 2160
    assert dict(rewrites)[1080](url) == want


def test_no_rewrite_when_no_token_matches_the_real_height():
    # "1080" here is a video ID, not the rendition: the stream says 720.
    assert follow.rendition_rewrites("https://cdn/videos/1080/init.mp4", 720) == []


def ladder_plan(height_in_url: int, header_height: int):
    init = mp4_init(header_height)
    src = follow.NumberedPlan(prefix=f"https://cdn/v/{height_in_url}p/seg-", suffix=".m4s", width=0, first=1, step=1,
                              strip=0, headers={}, known={1: "x"}, signatures={b"moof"})
    return follow.TrackPlan("v", "video/mp4", src, init, 3, init_url=f"https://cdn/v/{height_in_url}p/init.mp4",
                            head=init)


def ladder_server(heights: set[int], *, lie: int | None = None):
    async def get(url, headers):
        h = int(url.split("/v/")[1].split("p/")[0])
        if h not in heights:
            return 404, b""
        if url.endswith("init.mp4"):
            return 200, mp4_init(lie or h)
        return 200, piece(1)
    return get


async def test_upgrade_picks_the_best_rendition_on_offer():
    plan, height = await follow.upgrade(ladder_plan(360, 360), ladder_server({360, 720, 1080}))
    assert height == 1080
    assert plan.init_url == "https://cdn/v/1080p/init.mp4" and plan.source.url(5) == "https://cdn/v/1080p/seg-5.m4s"
    assert plan.source.known == {}  # nothing played in this rendition to compare against


async def test_upgrade_respects_the_quality_cap():
    _, height = await follow.upgrade(ladder_plan(360, 360), ladder_server({360, 720, 1080}), max_height=720)
    assert height == 720


async def test_upgrade_needs_the_stream_to_confirm_its_height():
    # The server answers the 1080 URL, but the stream inside is still 360p.
    plan, height = await follow.upgrade(ladder_plan(360, 360), ladder_server({360, 1080}, lie=360))
    assert height is None and plan.init_url == "https://cdn/v/360p/init.mp4"
