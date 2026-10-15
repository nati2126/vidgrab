"""Ad blocking with EasyList, through Brave's adblock-rust engine.

Ads hurt vidgrab twice: they slow pages down, and an ad's video can be taken
for the real one (a pre-roll MP4, an ad network's HLS stream). So every
request vidgrab's browser makes is checked against EasyList (the list uBlock
Origin and Adblock Plus use) and ad requests are refused, and ad media seen
any other way (e.g. sent by the browser extension) is never a candidate.

The list is downloaded on first use and refreshed weekly (one request to
easylist.to). Until it's there, or if the `adblock` package is missing, the
built-in list of ad hosts in media.py still applies.
"""

from __future__ import annotations

import logging
import os
import threading
import time
import urllib.request
from pathlib import Path

from .media import AD_HOST_RE

log = logging.getLogger("vidgrab.adfilter")

LIST_URL = "https://easylist.to/easylist/easylist.txt"
REFRESH_SECONDS = 7 * 24 * 3600

# Playwright resource types -> adblock-rust request types
_TYPES = {
    "document": "document",
    "stylesheet": "stylesheet",
    "image": "image",
    "media": "media",
    "font": "font",
    "script": "script",
    "xhr": "xmlhttprequest",
    "fetch": "xmlhttprequest",
    "websocket": "websocket",
    "ping": "ping",
}


class AdFilter:
    def __init__(self, list_path: Path, *, enabled: bool = True, list_url: str = LIST_URL) -> None:
        self.list_path = list_path
        self.enabled = enabled
        self.list_url = list_url
        self._engine = None
        self._lock = threading.Lock()
        self._loaded_mtime = 0.0

    @property
    def active(self) -> bool:
        """EasyList is loaded (otherwise only the built-in ad hosts apply)."""
        return self._engine is not None

    def blocks(self, url: str, source_url: str | None = None, resource_type: str = "other",
               *, main_document: bool = False) -> bool:
        """Is this request an ad? The page itself (main document) never is."""
        if main_document or not url.startswith(("http://", "https://")):
            return False
        if AD_HOST_RE.match(url):
            return True
        engine = self._engine
        if engine is None:
            return False
        kind = _TYPES.get(resource_type, "other")
        if kind == "document":
            kind = "sub_frame"  # (main documents were let through above)
        try:
            return bool(engine.check_network_urls(url, source_url or url, kind).matched)
        except Exception:
            return False

    # ---- loading and refreshing -------------------------------------------

    def ensure(self) -> None:
        """Load the list, downloading or refreshing it when it's missing or a
        week old. Blocking (a second or so the first time); safe to call often."""
        if not self.enabled:
            return
        with self._lock:
            try:
                mtime = self.list_path.stat().st_mtime
            except OSError:
                mtime = 0.0
            if time.time() - mtime > REFRESH_SECONDS:
                try:
                    self._download()
                    mtime = self.list_path.stat().st_mtime
                except Exception as e:
                    log.info("Couldn't fetch EasyList (%s); %s", e,
                             "keeping the copy we have" if mtime else "using the built-in ad hosts")
            if mtime and mtime != self._loaded_mtime:
                self._load()
                self._loaded_mtime = mtime

    def _download(self) -> None:
        req = urllib.request.Request(self.list_url, headers={"User-Agent": "vidgrab-adfilter"})
        with urllib.request.urlopen(req, timeout=20) as r:
            text = r.read().decode("utf-8", "replace")
        if "[Adblock" not in text[:200] and "! Title:" not in text[:2000]:
            raise ValueError("that isn't a filter list")
        self.list_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.list_path.with_suffix(".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, self.list_path)
        log.info("EasyList updated (%d KB)", len(text) >> 10)

    def _load(self) -> None:
        try:
            import adblock
        except ImportError:
            log.warning("The adblock package isn't installed; only the built-in ad hosts are blocked")
            self.enabled = False
            return
        started = time.monotonic()
        filters = adblock.FilterSet()
        filters.add_filter_list(self.list_path.read_text(encoding="utf-8"))
        self._engine = adblock.Engine(filter_set=filters, optimize=True)
        log.info("Ad filter ready (%.2fs)", time.monotonic() - started)


_current: AdFilter | None = None


def install(f: AdFilter) -> AdFilter:
    """Make `f` the filter the rest of vidgrab (e.g. extension captures) uses."""
    global _current
    _current = f
    return f


def current() -> AdFilter:
    """The installed filter, or one with only the built-in ad hosts."""
    return _current or AdFilter(Path(os.devnull), enabled=False)
