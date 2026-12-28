"""Media captured by the browser extension from the user's own tab.

The extension reports what the tab requested, the headers it sent, and the
browser's cookies for those URLs. Cookies live only in memory (never in the
job database) and only for as long as the job does.
"""

from __future__ import annotations

import asyncio
import http.cookiejar
import logging
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from . import adfilter
from .media import RankHints, classify, inspect_manifest, rank, replay_headers
from .models import MediaCandidate, MediaKind

log = logging.getLogger("vidgrab.capture")


@dataclass
class Capture:
    page_url: str
    title: str | None
    user_agent: str | None
    candidates: list[MediaCandidate] = field(default_factory=list)
    # Playwright-style dicts, so media.to_netscape_cookies can write them.
    cookies: list[dict] = field(default_factory=list)
    # From the extension's page hooks (extension/page_hooks.js):
    manifests: dict[str, str] = field(default_factory=dict)  # playlists built in memory
    played: list[dict] = field(default_factory=list)  # follow-the-bytes evidence, per appended chunk
    duration: float | None = None
    buffered: float | None = None
    drm: bool = False


def build(page_url: str, title: str | None, user_agent: str | None, media: list[dict], cookies: list[dict],
          *, sources: list[dict] | None = None, manifests: dict[str, str] | None = None,
          played: list[dict] | None = None, duration: float | None = None, buffered: float | None = None,
          drm: bool = False) -> Capture:
    """From the extension's payload. Anything that isn't a manifest or a whole
    media file (segments, ad networks, page assets) is dropped here. Sources the
    page's players reported come first."""
    candidates = []
    ads = adfilter.current()
    for s in sources or []:
        url, player = s.get("url") or "", s.get("player") or ""
        if not url.startswith(("http://", "https://")) or ads.blocks(url, page_url, "media"):
            continue
        kind = classify(url, None) or {"hls.js": MediaKind.HLS, "dash.js": MediaKind.DASH}.get(player, MediaKind.FILE)
        candidates.append(MediaCandidate(url=url, kind=kind, headers={"Referer": page_url}, from_player=player != "page"))
    for m in media:
        kind = classify(m["url"], m.get("content_type"))
        if kind is None or ads.blocks(m["url"], page_url, "media"):
            continue
        candidates.append(MediaCandidate(
            url=m["url"],
            kind=kind,
            headers=replay_headers(m.get("headers") or {}),
            content_type=m.get("content_type"),
            size=m.get("size"),
        ))
    pw_cookies = [
        {
            "name": c["name"],
            "value": c["value"],
            "domain": c["domain"],
            "path": c.get("path") or "/",
            "secure": bool(c.get("secure")),
            "expires": c.get("expirationDate") or -1,
        }
        for c in cookies
    ]
    return Capture(page_url, title, user_agent, candidates, pw_cookies, dict(manifests or {}), list(played or []),
                   duration, buffered, drm)


def inspect(capture: Capture, cookiefile: Path, timeout: float = 15,
            hints: RankHints | None = None) -> list[MediaCandidate]:
    """Fetch each manifest with the tab's headers and cookies, mark master /
    DRM / live / length, drop segments that playlists list, and rank (with
    `hints`: the tab's player length, the site's usual servers). Blocking."""
    jar = http.cookiejar.MozillaCookieJar(str(cookiefile))
    try:
        jar.load(ignore_discard=True, ignore_expires=True)
    except (OSError, http.cookiejar.LoadError) as e:
        log.debug("cookie file unreadable: %s", e)
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    segments: set[str] = set()
    for cand in capture.candidates:
        if cand.kind not in (MediaKind.HLS, MediaKind.DASH):
            continue
        headers = dict(cand.headers)
        if capture.user_agent:
            headers.setdefault("User-Agent", capture.user_agent)
        try:
            with opener.open(urllib.request.Request(cand.url, headers=headers), timeout=timeout) as r:
                body = r.read(2_000_000).decode("utf-8", errors="replace")
        except Exception as e:
            log.info("Couldn't read manifest %s: %s", cand.url[:160], e)
            continue
        info = inspect_manifest(cand.kind, body, cand.url)
        cand.is_master, cand.drm, cand.live = info.is_master, info.drm, info.live
        cand.duration = cand.duration or info.duration
        segments.update(info.segments)
    return rank(capture.candidates, segments, hints)


def http_getter(cookiefile: Path, base_headers: dict[str, str], timeout: float = 60):
    """An async `get(url, headers) -> (status, body)` that fetches as the user's
    browser would: their cookies and headers (for follow.download_plan)."""
    jar = http.cookiejar.MozillaCookieJar(str(cookiefile))
    try:
        jar.load(ignore_discard=True, ignore_expires=True)
    except (OSError, http.cookiejar.LoadError):
        pass
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

    def fetch(url: str, headers: dict[str, str]) -> tuple[int, bytes]:
        # The addresses come from the page, and urllib would also open file: ones.
        if not url.lower().startswith(("http://", "https://")):
            raise ValueError("not an http(s) URL")
        req = urllib.request.Request(url, headers={**base_headers, **headers})
        try:
            with opener.open(req, timeout=timeout) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, b""

    async def get(url: str, headers: dict[str, str]) -> tuple[int, bytes]:
        return await asyncio.to_thread(fetch, url, headers)

    return get
