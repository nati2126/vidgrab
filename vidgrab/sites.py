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

It also keeps the last few servers the video itself came from (the CDN's
domain, not the page's): next time, a stream from one of those ranks above
the page's other media (ads, previews), which come from elsewhere.

Memory only reorders. If the remembered route fails, the job still runs the
remaining steps, and the site is forgotten so the next job starts fresh.
yt-dlp is re-tried on a remembered site once a week, as updates add sites.
"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field

from .media import site_key
from .store import JobStore

__all__ = ["SiteMemory", "SiteRecord", "Trace", "route_of", "site_key"]

# Methods (PipelineResult.method) grouped into the routes worth remembering.
YTDLP_ROUTES = {"ytdlp", "ytdlp-signed-in"}
BROWSER_ROUTES = {"browser", "bytes", "capture"}
YTDLP_RECHECK_SECONDS = 7 * 24 * 3600
FAILURES_BEFORE_SKIPPING = 2
MEDIA_HOSTS_KEPT = 5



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
    media_url: str | None = None  # where the downloaded video itself came from
    allow_ads: bool = False  # the page's player only played with ads allowed


@dataclass
class SiteRecord:
    site: str
    route: str | None = None
    wins: int = 0  # jobs in a row that succeeded by `route`
    impersonate: bool = False
    ytdlp_failures: int = 0  # in a row
    ytdlp_tried_at: float = 0.0
    # Domains the site's videos came from, most recent first.
    media_hosts: list[str] = field(default_factory=list)
    # Its player refuses to play with ads blocked ("ad blocker detected").
    allow_ads: bool = False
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
        if trace.allow_ads:
            rec.allow_ads = True
        if trace.media_url and (host := site_key(trace.media_url)) and host != rec.site:
            rec.media_hosts = [host, *(h for h in rec.media_hosts if h != host)][:MEDIA_HOSTS_KEPT]
        rec.updated_at = now
        self.store.save_site(rec.site, rec.to_dict())
        return rec

    def unlearn(self, url: str) -> None:
        """The remembered route didn't work this time: start from scratch next
        time. (Where the videos come from is still worth knowing.)"""
        rec = self.recall(url)
        if rec.media_hosts:
            self.store.save_site(rec.site, SiteRecord(rec.site, media_hosts=rec.media_hosts).to_dict())
        else:
            self.store.delete_site(rec.site)

    def forget(self, site: str) -> bool:
        return self.store.delete_site(site)

    def list(self) -> list[SiteRecord]:
        known = SiteRecord.__dataclass_fields__.keys()
        return [SiteRecord(**{k: v for k, v in d.items() if k in known}) for d in self.store.list_sites()]
