"""Pure helpers for recognising media requests seen by the browser sniffer.

Kept free of Playwright so they're cheap to unit-test.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from yt_dlp.utils import parse_m3u8_attributes

from .models import MediaCandidate, MediaKind

HLS_TYPES = {
    "application/vnd.apple.mpegurl",
    "application/x-mpegurl",
    "audio/mpegurl",
    "audio/x-mpegurl",
}
DASH_TYPES = {"application/dash+xml"}
FILE_EXTS = (".mp4", ".webm", ".mov", ".mkv", ".m4v", ".flv", ".ogv")
# Individual stream segments. Downloading one gives a few seconds of video.
SEGMENT_EXTS = (".ts", ".m4s", ".m4a", ".m4f", ".cmfv", ".cmfa", ".aac", ".vtt", ".key")
SEGMENT_HINT = re.compile(r"(?:^|[/_\-.])(?:seg|segment|frag|fragment|chunk|init)[_\-]?\d*", re.I)

# Requests to these hosts are blocked outright: they're pre-roll ads whose
# mp4s would otherwise outrank the real video, and blocking speeds pages up.
AD_HOSTS = (
    "doubleclick.net",
    "googlesyndication.com",
    "googleadservices.com",
    "imasdk.googleapis.com",
    "adnxs.com",
    "amazon-adsystem.com",
    "advertising.com",
    "adsrvr.org",
    "taboola.com",
    "outbrain.com",
    "pubmatic.com",
    "rubiconproject.com",
    "criteo.com",
    "moatads.com",
    "spotxchange.com",
    "springserve.com",
    "teads.tv",
    "serving-sys.com",
)
AD_HOST_RE = re.compile(r"^https?://([^/]*\.)?(" + "|".join(re.escape(h) for h in AD_HOSTS) + r")(:\d+)?/", re.I)

# Headers worth replaying when yt-dlp fetches a sniffed URL. Cookies travel
# separately via a cookie file so they get scoped per-domain.
REPLAY_HEADERS = {"referer", "origin", "user-agent", "authorization", "accept-language"}
REPLAY_PREFIXES = ("x-",)


def _content_type(value: str | None) -> str:
    return (value or "").split(";", 1)[0].strip().lower()


def classify(url: str, content_type: str | None) -> MediaKind | None:
    """Decide whether a request is a manifest, a whole media file, or neither."""
    if not url.startswith(("http://", "https://")) or AD_HOST_RE.match(url):
        return None
    path = urlsplit(url).path.lower()
    ct = _content_type(content_type)
    if path.endswith(".m3u8") or ct in HLS_TYPES:
        return MediaKind.HLS
    if path.endswith(".mpd") or ct in DASH_TYPES:
        return MediaKind.DASH
    if path.endswith(SEGMENT_EXTS) or ct in {"video/mp2t", "video/iso.segment"}:
        return None
    if path.endswith(FILE_EXTS) or ct.startswith("video/"):
        if SEGMENT_HINT.search(Path(path).name):
            return None
        return MediaKind.FILE
    return None


@dataclass
class ManifestInfo:
    is_master: bool = False
    drm: bool = False
    # Seconds: the sum of a finished HLS playlist's pieces, or a DASH
    # manifest's mediaPresentationDuration.
    duration: float | None = None
    # A media playlist with no end marker: a live stream. On a page that's meant
    # to hold a normal video, that's almost always a live-cam ad widget.
    live: bool = False
    # Segment URLs (query stripped) the playlist lists; some players name these
    # *.mp4, and they must not be mistaken for whole files.
    segments: set[str] = field(default_factory=set)


_HLS_URI_ATTR = re.compile(r'URI="([^"]+)"')
_EXTINF = re.compile(r"^#EXTINF:\s*([0-9]+(?:\.[0-9]+)?)", re.M)
_ISO_DURATION = re.compile(
    r"^P(?:(?P<d>[\d.]+)D)?(?:T(?:(?P<h>[\d.]+)H)?(?:(?P<m>[\d.]+)M)?(?:(?P<s>[\d.]+)S)?)?$")


def iso_duration(value: str | None) -> float | None:
    """Seconds in an ISO 8601 duration like PT1H40M3.2S (as DASH writes them)."""
    m = _ISO_DURATION.match((value or "").strip())
    if not m or not any(m.groupdict().values()):
        return None
    parts = {k: float(v) for k, v in m.groupdict().items() if v}
    return parts.get("d", 0) * 86400 + parts.get("h", 0) * 3600 + parts.get("m", 0) * 60 + parts.get("s", 0)


def inspect_manifest(kind: MediaKind, body: str, url: str = "") -> ManifestInfo:
    """Inspect an HLS playlist or DASH manifest.

    Plain AES-128 HLS isn't DRM: the key is served to any client and yt-dlp
    and ffmpeg handle it natively. SAMPLE-AES / FairPlay / Widevine / PlayReady
    key systems are DRM and are refused.
    """
    if kind is MediaKind.HLS:
        info = ManifestInfo(
            is_master="#EXT-X-STREAM-INF" in body,
            drm=bool(
                re.search(r"#EXT-X-(?:SESSION-)?KEY:[^\n]*METHOD=SAMPLE-AES", body)
                or re.search(r'KEYFORMAT="(?:com\.apple\.streamingkeydelivery|urn:uuid:)', body, re.I)
            ),
        )
        if not info.is_master and "#EXTINF" in body:
            info.live = "#EXT-X-ENDLIST" not in body
            if not info.live:
                info.duration = sum(float(x) for x in _EXTINF.findall(body)) or None
            for line in body.splitlines():
                line = line.strip()
                refs = _HLS_URI_ATTR.findall(line) if line.startswith("#EXT-X-PART") or line.startswith("#EXT-X-MAP") else ([line] if line and not line.startswith("#") else [])
                for ref in refs:
                    info.segments.add(strip_query(urljoin(url, ref)))
        return info
    if kind is MediaKind.DASH:
        live = bool(re.search(r'<MPD\b[^>]*\btype="dynamic"', body))
        found = re.search(r'<MPD\b[^>]*\bmediaPresentationDuration="([^"]+)"', body)
        return ManifestInfo(
            is_master=True,
            drm=bool(re.search(r"<(?:\w+:)?ContentProtection\b", body)),
            live=live,
            duration=None if live or not found else iso_duration(found[1]),
        )
    return ManifestInfo()


_MANIFEST_START = re.compile(r"^\ufeff?\s*(?:(#EXTM3U)|(?:<\?xml[^>]*>\s*)?<(?:\w+:)?MPD\b)")


def manifest_kind(text: str) -> MediaKind | None:
    """HLS or DASH, judging by the text itself (for playlists with no telling
    URL or content type, like ones a page builds in memory)."""
    m = _MANIFEST_START.match(text[:2048])
    if not m:
        return None
    return MediaKind.HLS if m[1] else MediaKind.DASH


# For rewriting: also the unquoted form, which isn't valid HLS but yt-dlp accepts.
_HLS_ANY_URI = re.compile(r'\bURI=(?:"([^"]*)"|([^",]*))')


def _http(url: str) -> bool:
    return urlsplit(url).scheme in ("http", "https")


def localize_manifest(kind: MediaKind, text: str, base: str, local: dict[str, str]) -> str | None:
    """A playlist the page built in memory (blob:/data:), rewritten so yt-dlp
    can read it from disk: references to other in-memory playlists point at
    their local copies (`local`: in-memory URL -> file URI), relative ones are
    resolved against the page (`base`). Returns None if anything would resolve
    to something other than http(s) or one of those copies; a page must not be
    able to point the download at local files."""
    def fix(ref: str) -> str | None:
        if ref in local:
            return local[ref]
        absolute = urljoin(base, ref)
        return absolute if _http(absolute) else None

    if kind is MediaKind.HLS:
        out = []
        for line in text.splitlines():
            stripped = line.strip()
            if stripped and not stripped.startswith("#"):
                if (new := fix(stripped)) is None:
                    return None
                out.append(new)
                continue
            bad = False

            def sub(m: re.Match) -> str:
                nonlocal bad
                new = fix((m[1] if m[1] is not None else m[2]).strip())
                bad = bad or new is None
                return f'URI="{new}"'
            line = _HLS_ANY_URI.sub(sub, line)
            # Then read the result as yt-dlp will, in case odd quoting hid a URI.
            uri = parse_m3u8_attributes(line.partition(":")[2]).get("URI")
            if bad or (uri is not None and uri not in local.values() and not _http(uri)):
                return None
            out.append(line)
        return "\n".join(out) + "\n"

    if kind is MediaKind.DASH:
        try:
            root = ET.fromstring(re.sub(r"^\ufeff?\s*<\?xml[^>]*>", "", text))
        except ET.ParseError:
            return None
        ns = root.tag[1:root.tag.index("}")] if root.tag.startswith("{") else ""
        q = (lambda t: f"{{{ns}}}{t}") if ns else (lambda t: t)
        if ns:
            ET.register_namespace("", ns)
        # Every relative chain must end at an http(s) base, never at the file.
        top = root.findall(q("BaseURL"))
        if top:
            for b in top:
                b.text = urljoin(base, (b.text or "").strip())
        else:
            el = ET.Element(q("BaseURL"))
            el.text = base
            root.insert(0, el)
        for el in root.iter():
            values = [el.text or ""] if el.tag == q("BaseURL") else []
            values += [v for k, v in el.attrib.items() if k in ("media", "initialization", "sourceURL", "href")]
            for v in values:
                if urlsplit(v.strip()).scheme and not _http(v.strip()):
                    return None
        return ET.tostring(root, encoding="unicode")
    return None


def replay_headers(headers: dict[str, str]) -> dict[str, str]:
    out = {}
    for k, v in headers.items():
        lk = k.lower()
        if lk in REPLAY_HEADERS or (lk.startswith(REPLAY_PREFIXES) and not lk.startswith("x-client-data")):
            out[k.title()] = v
    return out


_SECOND_LEVEL = {"co", "com", "net", "org", "gov", "ac", "edu", "ne", "or", "go"}


def site_key(url: str) -> str:
    """example.com for https://www.example.com/watch/1 and https://m.example.co.uk/..."""
    host = (urlsplit(url).hostname or "").lower().rstrip(".")
    labels = host.split(".")
    if len(labels) <= 2 or host.replace(".", "").isdigit():
        return host
    keep = 3 if len(labels[-1]) == 2 and labels[-2] in _SECOND_LEVEL else 2
    return ".".join(labels[-keep:])


@dataclass
class RankHints:
    """What the page says about its video, and what worked on the site before."""

    # The page's main player: the longest <video> on it, in seconds.
    player_duration: float | None = None
    # <video> elements' lengths by source address (query stripped).
    durations: dict[str, float] = field(default_factory=dict)
    # Where this site's videos came from last times (registrable domains).
    known_hosts: list[str] = field(default_factory=list)


# Below this, lengths say little: a page of 15 s clips is all "ad-length".
LENGTH_MIN_ANCHOR = 20.0
KNOWN_HOST_BONUS = 25.0


def length_score(duration: float | None, anchor: float | None, player: float | None) -> float:
    """How a candidate's length compares with the video the page is about.

    `anchor` is the longest length anything on the page has (the player, or a
    candidate). The main feature is about that long; ads, previews and
    trailers are much shorter. A candidate exactly as long as the player is
    almost certainly what it's playing."""
    if not duration or not anchor or anchor < LENGTH_MIN_ANCHOR:
        return 0.0
    if player and abs(duration - player) <= max(3.0, 0.05 * player) and duration >= 0.5 * anchor:
        return 45.0  # what the player is playing
    ratio = duration / anchor
    if ratio < 0.5:
        return -70.0  # an ad, a preview, a trailer
    if ratio < 0.9:
        return -15.0
    return 0.0


def score(c: MediaCandidate) -> float:
    s = {MediaKind.HLS: 60.0, MediaKind.DASH: 70.0, MediaKind.FILE: 40.0}[c.kind]
    if c.is_master:
        s += 40
    if c.size:
        # Bigger progressive files are more likely the main feature than a
        # preview/thumbnail loop. Caps at +30 around 100 MB.
        s += min(30.0, c.size / 3_500_000)
    lowered = c.url.lower()
    if any(w in lowered for w in ("preview", "thumb", "trailer", "teaser", "/ads/", "advert", "preroll")):
        s -= 35
    if c.live:
        s -= 80  # try every finished video first
    if c.from_player:
        s += 30  # the player itself said it's playing this
    if c.hidden:
        s -= 60  # played where nobody can see it
    return s


# A video this short is a decoy "player" clip or an ad, not what the page is about.
DECOY_SECONDS = 20.0
# Until something at least this long (or of unknown length) turns up, vidgrab
# keeps nudging the page's player and trying its server buttons.
KEEP_LOOKING_UNDER = 60.0


def is_junk(c: MediaCandidate, durations: dict[str, float] | None = None) -> bool:
    """Hidden, live, or a decoy-short clip: worth keeping only if nothing else turns up."""
    d = c.duration or (durations or {}).get(strip_query(c.url))
    return c.hidden or c.live or (d is not None and d < DECOY_SECONDS)


def drop_junk(candidates: list[MediaCandidate], durations: dict[str, float] | None = None,
              *, others: bool = False) -> list[MediaCandidate]:
    """Drop junk candidates when there's something better (a non-junk candidate,
    or `others`: e.g. an embedded player yt-dlp knows)."""
    keep = [c for c in candidates if not is_junk(c, durations)]
    return keep if keep or others else candidates


def strip_query(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}{parts.path}"


def rank(candidates: list[MediaCandidate], segments: set[str] | None = None,
         hints: RankHints | None = None) -> list[MediaCandidate]:
    """Score, dedupe on URL-without-query, and sort best first. `segments` are
    URLs some sniffed playlist listed as its pieces; those aren't whole files.
    `hints` add the page's video length and the site's usual video servers."""
    segments = segments or set()
    hints = hints or RankHints()
    kept = []
    for c in candidates:
        key = strip_query(c.url)
        if c.kind is MediaKind.FILE and key in segments:
            continue
        if c.duration is None and key in hints.durations:
            c.duration = hints.durations[key]
        kept.append((key, c))
    lengths = [c.duration for _, c in kept if c.duration and not c.live]
    anchor = max([*lengths, hints.player_duration or 0.0]) or None
    known = set(hints.known_hosts)
    best: dict[str, MediaCandidate] = {}
    for key, c in kept:
        c.score = score(c) + length_score(c.duration, anchor, hints.player_duration)
        if known and site_key(c.url) in known:
            c.score += KNOWN_HOST_BONUS
        if key not in best or c.score > best[key].score:
            best[key] = c
    return sorted(best.values(), key=lambda c: c.score, reverse=True)


def to_netscape_cookies(cookies: list[dict]) -> str:
    """Serialise Playwright cookies in the Netscape format yt-dlp reads."""
    lines = ["# Netscape HTTP Cookie File", ""]
    for c in cookies:
        domain = c["domain"]
        include_sub = "TRUE" if domain.startswith(".") else "FALSE"
        expires = int(c["expires"]) if c.get("expires", -1) and c.get("expires", -1) > 0 else 0
        value = str(c["value"]).replace("\n", "").replace("\t", "")
        lines.append(
            "\t".join(
                [
                    domain,
                    include_sub,
                    c.get("path") or "/",
                    "TRUE" if c.get("secure") else "FALSE",
                    str(expires),
                    c["name"],
                    value,
                ]
            )
        )
    return "\n".join(lines) + "\n"


_UNSAFE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')


def safe_filename(title: str | None, fallback: str = "video", max_len: int = 150, *, escape: bool = True) -> str:
    """A filename stem valid on Windows. With escape=True it's also safe to
    embed in a yt-dlp output template (`%` doubled)."""
    name = _UNSAFE.sub(" ", title or "").strip(" .")
    name = re.sub(r"\s+", " ", name)[:max_len].rstrip(" .")
    if not name or name.upper() in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(10)), *(f"LPT{i}" for i in range(10))}:
        name = fallback
    return name.replace("%", "%%") if escape else name


# yt-dlp errors that mean "this would work with a signed-in session".
_LOGIN_ERR = re.compile(
    r"log ?in|sign ?in|authenticat|--cookies|account|members[- ]only|private video|"
    r"age[- ]restricted|confirm your age|inappropriate for some users|nsfw|subscri|registered users",
    re.I,
)

# Interstitials a site shows instead of the page: bot checks and login walls.
_BLOCK_PAGE = re.compile(
    r"prove your humanity|verify (?:that )?you are (?:a )?human|are you a robot|"
    r"checking (?:if the site connection is secure|your browser)|just a moment\.\.\.|attention required|"
    r"unusual traffic|complete the (?:security )?(?:check|challenge)|captcha|"
    r"(?:log|sign) ?in to (?:continue|view|watch|see)|you must be (?:logged|signed) in|"
    r"(?:this content|this community) is (?:nsfw|marked as mature|age[- ]restricted)|confirm you(?:'|’)re (?:over )?18",
    re.I,
)


def needs_login(error: str) -> bool:
    return bool(_LOGIN_ERR.search(error))


_ADBLOCK_WALL = re.compile(
    r"ad[\s-]?block(?:er)?s?\s+(?:is\s+|was\s+)?(?:detected|enabled|active|on)\b"
    r"|disable\s+(?:your\s+|the\s+)?ad[\s-]?block", re.I)


def adblock_wall(text: str | None) -> bool:
    """A player that refuses to play because ads are blocked ("Ad blocker
    detected. Please disable your ad blocker...")."""
    return bool(_ADBLOCK_WALL.search((text or "")[:4000]))


def detect_block(title: str | None, text: str | None) -> str | None:
    """Return the matching phrase if the page is a bot check or login wall."""
    m = _BLOCK_PAGE.search(f"{title or ''}\n{(text or '')[:4000]}")
    return m.group(0) if m else None


def save_memory_manifests(manifests: dict[str, str], base_url: str, out_dir: Path,
                          headers: dict[str, str]) -> list[MediaCandidate]:
    """Playlists a page built in memory (in-memory URL -> text), saved under
    `out_dir` with their references made absolute (see localize_manifest), as
    candidates. Ones that point anywhere but http(s) are skipped."""
    items = [(u, t, k) for u, t in manifests.items() if (k := manifest_kind(t))]
    if not items:
        return []
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = {u: out_dir / f"playlist{i}.{'m3u8' if k is MediaKind.HLS else 'mpd'}" for i, (u, _, k) in enumerate(items)}
    local = {u: path.as_uri() for u, path in paths.items()}
    out = []
    for mem_url, text, kind in items:
        fixed = localize_manifest(kind, text, base_url, local)
        if fixed is None:
            continue
        paths[mem_url].write_text(fixed, encoding="utf-8")
        info = inspect_manifest(kind, fixed, base_url)
        out.append(MediaCandidate(url=local[mem_url], kind=kind, headers=dict(headers), is_master=info.is_master,
                                  drm=info.drm, live=info.live, from_player=True))
    return out
