"""Media captured by the browser extension from the user's own tab.

The extension reports what the tab requested, the headers it sent, and the
browser's cookies for those URLs. Cookies live only in memory (never in the
job database) and only for as long as the job does.
"""

from __future__ import annotations

import http.cookiejar
import logging
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from . import adfilter
from .media import classify, inspect_manifest, rank, replay_headers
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


def build(page_url: str, title: str | None, user_agent: str | None, media: list[dict], cookies: list[dict]) -> Capture:
    """From the extension's payload. Anything that isn't a manifest or a whole
    media file (segments, ad networks, page assets) is dropped here."""
    candidates = []
    ads = adfilter.current()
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
    return Capture(page_url, title, user_agent, candidates, pw_cookies)


def inspect(capture: Capture, cookiefile: Path, timeout: float = 15) -> list[MediaCandidate]:
    """Fetch each manifest with the tab's headers and cookies, mark master /
    DRM / live, drop segments that playlists list, and rank. Blocking."""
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
        segments.update(info.segments)
    return rank(capture.candidates, segments)
