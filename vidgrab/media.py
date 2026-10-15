"""Pure helpers for recognising media requests seen by the browser sniffer.

Kept free of Playwright so they're cheap to unit-test.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urljoin, urlsplit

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
    # A media playlist with no end marker: a live stream. On a page that's meant
    # to hold a normal video, that's almost always a live-cam ad widget.
    live: bool = False
    # Segment URLs (query stripped) the playlist lists; some players name these
    # *.mp4, and they must not be mistaken for whole files.
    segments: set[str] = field(default_factory=set)


_HLS_URI_ATTR = re.compile(r'URI="([^"]+)"')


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
            for line in body.splitlines():
                line = line.strip()
                refs = _HLS_URI_ATTR.findall(line) if line.startswith("#EXT-X-PART") or line.startswith("#EXT-X-MAP") else ([line] if line and not line.startswith("#") else [])
                for ref in refs:
                    info.segments.add(strip_query(urljoin(url, ref)))
        return info
    if kind is MediaKind.DASH:
        return ManifestInfo(
            is_master=True,
            drm=bool(re.search(r"<(?:\w+:)?ContentProtection\b", body)),
            live=bool(re.search(r'<MPD\b[^>]*\btype="dynamic"', body)),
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
                new = fix(m[1])
                bad = bad or new is None
                return f'URI="{new}"'
            out.append(_HLS_URI_ATTR.sub(sub, line))
            if bad:
                return None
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
    return s


def strip_query(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}{parts.path}"


def rank(candidates: list[MediaCandidate], segments: set[str] | None = None) -> list[MediaCandidate]:
    """Score, dedupe on URL-without-query, and sort best first. `segments` are
    URLs some sniffed playlist listed as its pieces; those aren't whole files."""
    segments = segments or set()
    best: dict[str, MediaCandidate] = {}
    for c in candidates:
        key = strip_query(c.url)
        if c.kind is MediaKind.FILE and key in segments:
            continue
        c.score = score(c)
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
