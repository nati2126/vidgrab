"""Follow the bytes: work out where a MediaSource player's data comes from.

While a page plays, two streams of evidence are recorded:

* every response the page fetched (url, request headers, body), and
* every chunk the player appended to a SourceBuffer.

Matching them byte for byte shows exactly which requests fed the video:
ads and preview clips never match, and a piece disguised as an image (a fake
header in front of the media data) is found anyway, along with how many bytes
to strip. From the matched requests a plan is inferred for each track:

* NumberedPlan - pieces at URLs that differ only by a counter
                 (seg-7.jpg, seg-8.jpg, ...): fetch them all in parallel;
* RangedPlan   - byte ranges of one URL: fetch the whole resource.

Capture then stops early and the rest is downloaded at network speed instead
of at playback speed. Everything here is pure (no Playwright), so it's cheap
to unit-test; browser.py collects the evidence and runs the downloads.
"""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import re
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from pathlib import Path

HEAD_BYTES = 4096
MAX_INIT_BYTES = 4 * 1024 * 1024
# Pieces seen played before a plan is trusted.
MIN_NUMBERED = 3
MIN_RANGED = 2


def sha1(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


_MP4_BOXES = {b"styp", b"moof", b"sidx", b"emsg", b"prft", b"ftyp", b"moov", b"mdat", b"free", b"skip"}
_WEBM_IDS = {bytes.fromhex("1a45dfa3"), bytes.fromhex("1f43b675")}  # EBML header, Cluster


def signature(data: bytes) -> bytes:
    """What kind of piece this is: the top-level MP4 box type (moof, styp, ...)
    or, for WebM, the first element ID (a Cluster). Used to recognise the end
    of a numbered sequence, where a server may answer 200 with an error page."""
    if data[:4] in _WEBM_IDS:
        return data[:4]
    if data[4:8] in _MP4_BOXES:
        return data[4:8]
    return data[:4]


@dataclass
class Body:
    """A response the page received."""

    url: str
    headers: dict[str, str]  # request headers worth replaying
    data: bytes
    range_start: int | None = None  # from the request's Range header
    total: int | None = None  # whole-resource size, from Content-Range


@dataclass
class Append:
    """A chunk the player appended to one SourceBuffer."""

    track: str
    mime: str
    init: bool
    size: int
    head: bytes
    digest: str
    data: bytes | None = None  # kept for init segments only

    @classmethod
    def of(cls, track: str, mime: str, data: bytes, init: bool) -> Append:
        keep = data if init and len(data) <= MAX_INIT_BYTES else None
        return cls(track, mime, init, len(data), data[:HEAD_BYTES], sha1(data), keep)


@dataclass
class Hit:
    append: Append
    body: Body
    offset: int  # where the appended bytes start inside the body


def locate(append: Append, bodies: list[Body]) -> Hit | None:
    """The response this chunk came from, newest first. The whole chunk must
    be inside the body, byte for byte."""
    for body in reversed(bodies):
        start = 0
        while (offset := body.data.find(append.head, start)) >= 0:
            end = offset + append.size
            if end <= len(body.data) and sha1(body.data[offset:end]) == append.digest:
                return Hit(append, body, offset)
            start = offset + 1
    return None


# ---- plans --------------------------------------------------------------------

@dataclass
class NumberedPlan:
    prefix: str
    suffix: str
    width: int  # zero padding of the counter; 0 = none
    first: int
    step: int
    strip: int  # disguise bytes in front of each piece's media data
    headers: dict[str, str]
    # counter -> sha1 of the stripped bytes the player actually played
    known: dict[int, str] = field(default_factory=dict)
    signatures: set[bytes] = field(default_factory=set)

    def url(self, n: int) -> str:
        return f"{self.prefix}{str(n).zfill(self.width) if self.width else n}{self.suffix}"


@dataclass
class RangedPlan:
    url: str
    size: int
    headers: dict[str, str]
    # (file offset, length, sha1) of pieces the player actually played
    known: list[tuple[int, int, str]] = field(default_factory=list)


@dataclass
class TrackPlan:
    track: str
    mime: str
    source: NumberedPlan | RangedPlan
    init: bytes | None = None  # prepended for numbered plans
    pieces_seen: int = 0
    expected_pieces: int | None = None  # estimate, for progress only
    # Where the init segment came from, and the start of the stream the player
    # played (its init + header boxes): to find and check other renditions.
    init_url: str | None = None
    init_strip: int = 0
    head: bytes | None = None

    @property
    def is_webm(self) -> bool:
        return "webm" in self.mime.lower()

    @property
    def height(self) -> int | None:
        return video_height(self.head or self.init or b"")


_NUM = re.compile(r"\d+")


def number_pattern(urls: list[str]) -> tuple[str, str, int, list[int]] | None:
    """URLs identical except for one counter that moves by a constant step:
    (prefix, suffix, zero-pad width, numbers). The rightmost such counter wins."""
    if len(urls) < 2 or len(set(urls)) != len(urls):
        return None
    for m in reversed(list(_NUM.finditer(urls[0]))):
        prefix, suffix = urls[0][:m.start()], urls[0][m.end():]
        rx = re.compile(re.escape(prefix) + r"(\d+)" + re.escape(suffix) + r"\Z")
        found = [rx.match(u) for u in urls]
        if not all(found):
            continue
        texts = [f[1] for f in found]
        nums = [int(t) for t in texts]
        steps = {b - a for a, b in itertools.pairwise(nums)}
        if len(steps) != 1 or steps.pop() <= 0:
            continue
        padded = any(t.startswith("0") and len(t) > 1 for t in texts)
        width = len(texts[0]) if padded and len({len(t) for t in texts}) == 1 else 0
        return prefix, suffix, width, nums
    return None


def plan_track(appends: list[Append], hits: dict[int, Hit]) -> TrackPlan | None:
    """A plan for one SourceBuffer, from the chunks appended since its last
    init segment (a new init means the player switched rendition; the plan
    follows the rendition it ended up on). `hits` maps id(append) -> Hit."""
    last_init = max((i for i, a in enumerate(appends) if a.init), default=None)
    if last_init is None:
        return None
    init = appends[last_init]
    init_hit = hits.get(id(init))
    origin = {
        "init_url": init_hit.body.url if init_hit else None,
        "init_strip": init_hit.offset if init_hit else 0,
        "head": init.data,
    }
    media = appends[last_init + 1:]
    if not media or any(id(a) not in hits for a in media):
        return None  # something played that we can't explain: don't skip ahead
    mhits = [hits[id(a)] for a in media]

    # Byte ranges of one URL: download the whole resource.
    if len({h.body.url for h in mhits}) == 1:
        body0 = mhits[0].body
        if len(mhits) < MIN_RANGED or not body0.total or any(h.body.range_start is None for h in mhits):
            return None
        known = [(h.body.range_start + h.offset, h.append.size, h.append.digest) for h in mhits]
        source = RangedPlan(url=body0.url, size=body0.total, headers=body0.headers, known=known)
        return TrackPlan(init.track, init.mime, source, None, len(mhits), **origin)

    # Numbered pieces: each response must be one piece, played from `strip` to its end.
    by_body: dict[int, list[Hit]] = {}
    for h in mhits:
        by_body.setdefault(id(h.body), []).append(h)
    pieces = []  # (body, strip, sha1 of stripped bytes)
    for group in by_body.values():
        body = group[0].body
        group.sort(key=lambda h: h.offset)
        strip, pos = group[0].offset, group[0].offset
        for h in group:
            if h.offset != pos:
                return None
            pos += h.append.size
        if pos != len(body.data):
            return None
        pieces.append((body, strip, sha1(body.data[strip:])))
    if len(pieces) < MIN_NUMBERED or len({s for _, s, _ in pieces}) != 1:
        return None
    pattern = number_pattern([b.url for b, _, _ in pieces])
    if not pattern:
        return None
    prefix, suffix, width, nums = pattern
    strip = pieces[0][1]
    source = NumberedPlan(
        prefix=prefix, suffix=suffix, width=width, first=nums[0], step=nums[1] - nums[0], strip=strip,
        headers=pieces[0][0].headers,
        known={n: digest for n, (_, _, digest) in zip(nums, pieces)},
        signatures={signature(b.data[strip:]) for b, _, _ in pieces},
    )
    if init.data is None:
        return None
    return TrackPlan(init.track, init.mime, source, init.data, len(pieces), **origin)


# ---- a better rendition ----------------------------------------------------------
#
# A headless player has no bandwidth history, so its adaptive logic starts on a
# low rendition and follow-the-bytes would faithfully download that. Many sites
# put the rendition in the URL (/720p/, _1280x720_), so the same piece at a
# higher one is a URL rewrite away. A rewrite is only trusted when the stream it
# returns says (in its own header) that it's the height the URL claims, and the
# current stream's header matches the current URL: a number that merely looks
# like a height, like a video ID, never matches both.

LADDER = (2160, 1440, 1080, 720, 540, 480, 360, 240)
_HEIGHT_TOKEN = re.compile(r"(?<![0-9])(2160|1440|1080|720|540|480|360|240)(p?)(?![0-9])")
_WXH_TOKEN = re.compile(r"(?<![0-9])([1-9][0-9]{2,3})x([1-9][0-9]{2,3})(?![0-9])")


def video_height(data: bytes) -> int | None:
    """Picture height from an MP4 init segment (largest tkhd) or WebM header (PixelHeight)."""
    best = 0
    i = 0
    while (i := data.find(b"tkhd", i)) >= 4:
        version = data[i + 4] if len(data) > i + 4 else None
        at = i + 4 + (92 if version == 1 else 80)
        if len(data) >= at + 4:
            best = max(best, int.from_bytes(data[at:at + 4], "big") >> 16)
        i += 4
    if best or data[:4] != bytes.fromhex("1a45dfa3"):
        return best or None
    i = 0
    while (i := data.find(b"\xba", i)) >= 0:  # PixelHeight element, 1- or 2-byte value
        size = data[i + 1] if len(data) > i + 1 else 0
        if size in (0x81, 0x82):
            n = size - 0x80
            h = int.from_bytes(data[i + 2:i + 2 + n], "big")
            if 16 <= h <= 4320:
                return h
        i += 1
    return None


def rendition_rewrites(url: str, current: int, max_height: int | None = None) -> list[tuple[int, Callable[[str], str]]]:
    """Ways to turn `url`'s rendition token into a higher one, best first:
    [(height, rewrite)], each rewrite applying to any URL of the same stream."""
    out: list[tuple[int, Callable[[str], str]]] = []
    targets = [h for h in LADDER if h > current and (max_height is None or h <= max_height)]
    for m in _WXH_TOKEN.finditer(url):
        w, h = int(m[1]), int(m[2])
        if abs(h - current) <= 8:
            old = m[0]
            for t in targets:
                new = f"{round(w * t / h / 2) * 2}x{t}"
                out.append((t, lambda u, old=old, new=new: u.replace(old, new)))
            return out
    for m in _HEIGHT_TOKEN.finditer(url):
        if int(m[1]) == current:
            rx = re.compile(r"(?<![0-9])" + m[1] + re.escape(m[2]) + r"(?![0-9])")
            for t in targets:
                out.append((t, lambda u, rx=rx, rep=f"{t}{m[2]}": rx.sub(rep, u)))
            return out
    return out


async def upgrade(plan: TrackPlan, get: Get, *, max_height: int | None = None) -> tuple[TrackPlan, int | None]:
    """The same track in the highest rendition the site serves (up to
    `max_height`), and its height; or the plan unchanged and None. Numbered
    pieces only: byte ranges of one URL keep the rendition the player chose."""
    current = plan.height
    if not current:
        return plan, None  # audio, or a header we can't read
    src = plan.source
    if isinstance(src, NumberedPlan) and plan.init_url:
        for height, rewrite in rendition_rewrites(plan.init_url, current, max_height):
            init_url = rewrite(plan.init_url)
            new = replace(src, prefix=rewrite(src.prefix), suffix=rewrite(src.suffix), known={})
            if init_url == plan.init_url or (new.prefix, new.suffix) == (src.prefix, src.suffix):
                continue
            try:
                (s1, init), (s2, piece) = await asyncio.gather(
                    get(init_url, src.headers), get(new.url(src.first), src.headers))
            except Exception:
                continue
            init, piece = init[plan.init_strip:], piece[src.strip:]
            if (s1, s2) == (200, 200) and video_height(init) == height and signature(piece) in src.signatures:
                return replace(plan, source=new, init=init, init_url=init_url, head=init), height
    return plan, None


# ---- downloading a plan -------------------------------------------------------

Get = Callable[[str, dict[str, str]], Awaitable[tuple[int, bytes]]]
Progress = Callable[[int, int], None]  # (pieces done, bytes written)

RANGE_CHUNK = 4 * 1024 * 1024
RETRIES = 3


class PlanFailed(Exception):
    """The plan didn't hold up (a piece differs from what was played, the
    sequence ended early, ...). The caller falls back to real-time capture."""


async def download_plan(
    plan: TrackPlan, out: Path, get: Get, *, connections: int = 8, cancel: threading.Event | None = None,
    on_progress: Progress | None = None, max_pieces: int = 50_000,
) -> int:
    """Write the track's media to `out`; returns the number of pieces."""
    if isinstance(plan.source, RangedPlan):
        return await _download_ranged(plan.source, out, get, connections, cancel, on_progress)
    return await _download_numbered(plan, out, get, connections, cancel, on_progress, max_pieces)


class _Cancelled(Exception):
    pass


async def _in_order(
    fetch: Callable[[int], Awaitable[bytes | None]], fh, *, limit: int | None, connections: int,
    cancel: threading.Event | None, on_progress: Progress | None, check: Callable[[int, bytes], None],
) -> int:
    """Fetch pieces 0, 1, 2, ... with `connections` in flight and write them in
    order. A piece that comes back None marks the end. Returns the count."""
    tasks: dict[int, asyncio.Task] = {}
    nxt = done = written = 0
    end = limit
    try:
        while True:
            if cancel is not None and cancel.is_set():
                raise _Cancelled()
            while len(tasks) < connections * 2 and (end is None or nxt < end):
                tasks[nxt] = asyncio.ensure_future(fetch(nxt))
                nxt += 1
            if done not in tasks:
                return done
            data = await tasks.pop(done)
            if data is None:
                return done
            check(done, data)
            await asyncio.to_thread(fh.write, data)  # big pieces; keep the event loop free
            written += len(data)
            done += 1
            if on_progress:
                on_progress(done, written)
    finally:
        for t in tasks.values():
            t.cancel()


async def _get_with_retries(get: Get, url: str, headers: dict[str, str]) -> tuple[int, bytes]:
    last: object = None
    for attempt in range(RETRIES + 1):
        try:
            status, data = await get(url, headers)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # network trouble: retry
            last = e
        else:
            if status < 500 and status != 429:
                return status, data
            last = f"HTTP {status}"
        await asyncio.sleep(0.5 * 2 ** attempt)
    raise PlanFailed(f"couldn't fetch {url[:120]}: {last}")


async def _download_numbered(plan, out, get, connections, cancel, on_progress, max_pieces) -> int:
    src: NumberedPlan = plan.source

    async def fetch(k: int) -> bytes | None:
        status, data = await _get_with_retries(get, src.url(src.first + k * src.step), src.headers)
        if status not in (200, 206) or len(data) <= src.strip:
            return None  # 404 and friends: past the last piece
        piece = data[src.strip:]
        return piece if signature(piece) in src.signatures else None  # e.g. a 200 error page

    def check(k: int, data: bytes) -> None:
        n = src.first + k * src.step
        if n in src.known and sha1(data) != src.known[n]:
            raise PlanFailed(f"piece {n} differs from what the player played")

    with open(out, "wb") as fh:
        fh.write(plan.init or b"")
        try:
            count = await _in_order(fetch, fh, limit=max_pieces, connections=connections, cancel=cancel,
                                    on_progress=on_progress, check=check)
        except _Cancelled:
            raise PlanFailed("cancelled") from None
    last_known = max(src.known, default=src.first)
    if count == 0 or src.first + (count - 1) * src.step < last_known:
        raise PlanFailed(f"the sequence ended after {count} pieces, before ones the player played")
    return count


async def _download_ranged(src: RangedPlan, out, get, connections, cancel, on_progress) -> int:
    ranges = [(s, min(s + RANGE_CHUNK, src.size)) for s in range(0, src.size, RANGE_CHUNK)]

    async def fetch(k: int) -> bytes | None:
        start, end = ranges[k]
        status, data = await _get_with_retries(get, src.url, {**src.headers, "Range": f"bytes={start}-{end - 1}"})
        if status == 200 and len(data) == src.size and len(ranges) == 1:
            return data
        if status != 206 or len(data) != end - start:
            raise PlanFailed(f"range {start}-{end - 1} came back as HTTP {status}, {len(data)} bytes")
        return data

    with open(out, "wb") as fh:
        try:
            count = await _in_order(fetch, fh, limit=len(ranges), connections=connections, cancel=cancel,
                                    on_progress=on_progress, check=lambda k, d: None)
        except _Cancelled:
            raise PlanFailed("cancelled") from None
    with open(out, "rb") as fh:
        for offset, length, digest in src.known:
            fh.seek(offset)
            if sha1(fh.read(length)) != digest:
                raise PlanFailed(f"bytes at {offset} differ from what the player played")
    return count
