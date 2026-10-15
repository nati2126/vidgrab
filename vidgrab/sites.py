"""Per-site memory: what worked on each website, tried first next time.

After every finished job the method that produced the file is recorded for
the site (example.com, not the full URL), along with whether yt-dlp failed
there and whether it needed to connect like a browser. The next job on that
site uses this to skip steps that are known not to work:

* yt-dlp keeps failing and the browser works -> go straight to the browser
  (and straight to capture if that's what worked), saving the yt-dlp attempt
  and a page load;
* yt-dlp needed browser impersonation        -> impersonate from the start;
* yt-dlp only worked signed in                -> use the session first.

Memory only reorders. If the remembered route fails, the job still runs the
remaining steps, and the site is forgotten so the next job starts fresh.
yt-dlp is re-tried on a remembered site once a week, as updates add sites.
"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from urllib.parse import urlsplit

from .store import JobStore

# Methods (PipelineResult.method) grouped into the routes worth remembering.
YTDLP_ROUTES = {"ytdlp", "ytdlp-signed-in"}
BROWSER_ROUTES = {"browser", "bytes", "capture"}
YTDLP_RECHECK_SECONDS = 7 * 24 * 3600
FAILURES_BEFORE_SKIPPING = 2

_SECOND_LEVEL = {"co", "com", "net", "org", "gov", "ac", "edu", "ne", "or", "go"}


def site_key(url: str) -> str:
    """example.com for https://www.example.com/watch/1 and https://m.example.co.uk/..."""
    host = (urlsplit(url).hostname or "").lower().rstrip(".")
    labels = host.split(".")
    if len(labels) <= 2 or host.replace(".", "").isdigit():
        return host
    keep = 3 if len(labels[-1]) == 2 and labels[-2] in _SECOND_LEVEL else 2
    return ".".join(labels[-keep:])


def route_of(method: str) -> str | None:
    if method in ("yt-dlp", "playlist"):
        return "ytdlp"
    if method == "yt-dlp (signed in)":
        return "ytdlp-signed-in"
    if method.startswith(("browser-", "embed")):
        return "browser"
    if method == "follow-the-bytes":
        return "bytes"
    if method.startswith("mse-capture"):
        return "capture"
    return None  # extension jobs, "already downloaded": nothing learned about the site


@dataclass
class Trace:
    """What happened during one job, for learning."""

    ytdlp_failed: bool = False
    impersonated: bool = False
    used_memory: str | None = None  # the remembered route this job acted on


@dataclass
class SiteRecord:
    site: str
    route: str | None = None
    wins: int = 0  # jobs in a row that succeeded by `route`
    impersonate: bool = False
    ytdlp_failures: int = 0  # in a row
    ytdlp_tried_at: float = 0.0
    updated_at: float = field(default_factory=time.time)

    def skip_ytdlp(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        return (
            self.route in BROWSER_ROUTES
            and self.ytdlp_failures >= FAILURES_BEFORE_SKIPPING
            and now - self.ytdlp_tried_at < YTDLP_RECHECK_SECONDS
        )

    def to_dict(self) -> dict:
        return asdict(self)


class SiteMemory:
    def __init__(self, store: JobStore) -> None:
        self.store = store

    def recall(self, url: str) -> SiteRecord:
        site = site_key(url)
        data = self.store.get_site(site)
        if not data:
            return SiteRecord(site)
        known = SiteRecord.__dataclass_fields__.keys()
        return SiteRecord(**{k: v for k, v in data.items() if k in known})

    def learn(self, url: str, method: str, trace: Trace) -> SiteRecord:
        rec = self.recall(url)
        now = time.time()
        route = route_of(method)
        if trace.ytdlp_failed:
            rec.ytdlp_failures += 1
            rec.ytdlp_tried_at = now
        if route in YTDLP_ROUTES:
            rec.ytdlp_failures = 0
            rec.ytdlp_tried_at = now
            rec.impersonate = trace.impersonated
        if route is not None:
            rec.wins = rec.wins + 1 if route == rec.route else 1
            rec.route = route
        rec.updated_at = now
        self.store.save_site(rec.site, rec.to_dict())
        return rec

    def unlearn(self, url: str) -> None:
        """The remembered route didn't work this time: start from scratch next time."""
        self.store.delete_site(site_key(url))

    def forget(self, site: str) -> bool:
        return self.store.delete_site(site)

    def list(self) -> list[SiteRecord]:
        known = SiteRecord.__dataclass_fields__.keys()
        return [SiteRecord(**{k: v for k, v in d.items() if k in known}) for d in self.store.list_sites()]
