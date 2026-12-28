"""FastAPI app: REST for jobs, a WebSocket for live progress, and the web UI."""

from __future__ import annotations

import asyncio
import functools
import ipaddress
import logging
import os
import secrets
import sys
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import __version__, engine
from . import capture as capture_mod
from .browser import BrowserManager
from .config import MAX_JOBS_LIMIT, PREFS, Settings, env_locked, load_prefs, save_prefs
from .errors import VidgrabError
from .jobs import JobManager
from .models import QUALITIES, Job, JobOptions, valid_quality
from .remux import snapshot
from .reveal import reveal
from .store import JobStore
from .telegram import TelegramBridge
from .updates import UpdateChecker

log = logging.getLogger("vidgrab.api")
STATIC = Path(__file__).parent / "static"
LOOPBACK_HOSTS = ["127.0.0.1", "localhost", "[::1]", "::1"]
ICON_SIZES = (32, 192, 512)
MEDIA_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi", ".flv", ".ts", ".mp3", ".m4a", ".aac",
              ".opus", ".ogg", ".oga", ".flac", ".wav", ".weba"}


# Changes whenever the UI or vidgrab's version does.
PAGE_BUILD = __import__("hashlib").sha256(
    (STATIC / "index.html").read_bytes() + __version__.encode()).hexdigest()[:12]


@functools.lru_cache(maxsize=None)
def _icon_png(size: int) -> bytes:
    from .icon import png

    return png(size)


def _is_loopback(host: str) -> bool:
    if host in {"localhost", ""}:
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


EXTENSION_ORIGINS = ("chrome-extension://", "moz-extension://", "safari-web-extension://")


def is_cross_site(method: str, headers) -> bool:
    """A change requested by some other website through the user's browser.

    Any page can make the browser send a "simple" POST (no CORS preflight) to
    127.0.0.1; it can't read the answer, but the request still acts: cancel a
    job, restart vidgrab. Browsers say where a request comes from (Origin,
    Sec-Fetch-Site), so refuse changes that come from anywhere but vidgrab's
    own page or the extension. Tools that aren't browsers (the CLI, curl)
    send neither header and are unaffected."""
    if method in {"GET", "HEAD", "OPTIONS"}:
        return False
    origin = headers.get("origin")
    if origin and origin.startswith(EXTENSION_ORIGINS):
        return False
    if headers.get("sec-fetch-site") in {"cross-site", "same-site"}:
        return True
    if origin:
        return origin == "null" or urlsplit(origin).netloc.lower() != headers.get("host", "").lower()
    return False


class CrossSiteGuard:
    """Refuses `is_cross_site` requests with 403 before they reach an endpoint."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http":
            from starlette.datastructures import Headers

            if is_cross_site(scope["method"], Headers(scope=scope)):
                log.warning("Refused a cross-site %s %s", scope["method"], scope["path"])
                response = JSONResponse({"detail": "Refused: this request came from another website"}, status_code=403)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


class NewJobs(BaseModel):
    urls: list[str] = Field(min_length=1, max_length=200)
    quality: str = "best"

    @field_validator("urls")
    @classmethod
    def _check_urls(cls, urls: list[str]) -> list[str]:
        out = []
        for u in urls:
            u = u.strip()
            if not u:
                continue
            parts = urlsplit(u)
            if parts.scheme not in {"http", "https"} or not parts.netloc:
                raise ValueError(f"not an http(s) URL: {u[:100]}")
            out.append(u)
        if not out:
            raise ValueError("no URLs given")
        return out

    @field_validator("quality")
    @classmethod
    def _check_quality(cls, q: str) -> str:
        if not valid_quality(q):
            raise ValueError(f"quality must be one of {', '.join(QUALITIES)} or a height like 1080")
        return q


def _check_http_url(u: str) -> str:
    u = u.strip()
    parts = urlsplit(u)
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        raise ValueError(f"not an http(s) URL: {u[:100]}")
    return u


class ProbeRequest(BaseModel):
    url: str

    @field_validator("url")
    @classmethod
    def _check(cls, u: str) -> str:
        return _check_http_url(u)


class CapturedMedia(BaseModel):
    url: str
    content_type: str | None = None
    size: int | None = None
    headers: dict[str, str] = Field(default_factory=dict)


class CapturedCookie(BaseModel):
    name: str
    value: str
    domain: str
    path: str = "/"
    secure: bool = False
    hostOnly: bool = False
    expirationDate: float | None = None


class CaptureRequest(BaseModel):
    """What the browser extension sends: the page, what the tab requested, and
    the browser's cookies for those URLs."""

    page_url: str
    title: str | None = Field(default=None, max_length=500)
    user_agent: str | None = Field(default=None, max_length=1000)
    quality: str = "best"
    media: list[CapturedMedia] = Field(default_factory=list, max_length=200)
    cookies: list[CapturedCookie] = Field(default_factory=list, max_length=3000)
    # From the extension's page hooks: what the page's players said they play,
    # playlists the page built in memory, and follow-the-bytes evidence.
    sources: list[dict[str, str]] = Field(default_factory=list, max_length=50)
    manifests: dict[str, str] = Field(default_factory=dict, max_length=20)
    played: list[dict] = Field(default_factory=list, max_length=3000)
    duration: float | None = None
    buffered: float | None = None
    drm: bool = False

    @field_validator("manifests")
    @classmethod
    def _check_manifests(cls, m: dict[str, str]) -> dict[str, str]:
        if any(len(t) > 8_000_000 for t in m.values()):
            raise ValueError("playlist too large")
        return m

    @field_validator("page_url")
    @classmethod
    def _check_page(cls, u: str) -> str:
        return _check_http_url(u)

    @field_validator("quality")
    @classmethod
    def _check_quality(cls, q: str) -> str:
        if not valid_quality(q):
            raise ValueError(f"quality must be one of {', '.join(QUALITIES)} or a height like 1080")
        return q


class LoginRequest(BaseModel):
    url: str | None = None

    @field_validator("url")
    @classmethod
    def _check(cls, u: str | None) -> str | None:
        return _check_http_url(u) if u else None


def create_app(
    settings: Settings | None = None,
    manager: JobManager | None = None,
    on_finished: Callable[[Job], None] | None = None,
    on_restart: Callable[[], None] | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        nonlocal manager
        settings.ensure_dirs()
        own = manager is None
        if own:
            store = JobStore(settings.db_path)
            browser = BrowserManager(settings)
            manager = JobManager(settings, store, browser)
        app.state.manager = manager
        if on_finished:
            manager.add_listener(on_finished)
        await manager.start()
        checker = UpdateChecker(
            on_change=lambda st: manager._broadcast({"type": "updates", "updates": update_state(st)})
        )
        app.state.updates = checker
        if settings.check_updates:
            checker.start()
        telegram = TelegramBridge(settings, manager)
        app.state.telegram = telegram
        await telegram.start()
        try:
            yield
        finally:
            await telegram.stop()
            await checker.stop()
            await manager.stop()
            if own:
                await manager.browser.close()
                manager.store.close()

    app = FastAPI(title="vidgrab", version=__version__, lifespan=lifespan, docs_url="/api/docs", redoc_url=None)
    app.add_middleware(CrossSiteGuard)

    if _is_loopback(settings.host):
        # Blocks DNS-rebinding: a malicious site can't reach this API through a
        # hostname that resolves to 127.0.0.1.
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=LOOPBACK_HOSTS)
    elif not settings.api_token:
        log.warning("Listening on %s without VIDGRAB_API_TOKEN: anyone on the network can use it", settings.host)

    def require_token(request: Request) -> None:
        if not settings.api_token:
            return
        supplied = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        supplied = supplied or request.query_params.get("token", "")
        if not secrets.compare_digest(supplied, settings.api_token):
            raise HTTPException(401, "invalid or missing token")

    def mgr(request: Request) -> JobManager:
        return request.app.state.manager

    def job_or_404(job_id: str, m: JobManager):
        job = m.get(job_id)
        if job is None:
            raise HTTPException(404, "job not found")
        return job

    auth = [Depends(require_token)]

    # Endpoints that touch the JobManager are `async def` so they run on the
    # event loop: FastAPI runs plain `def` endpoints in a thread pool, and the
    # manager's asyncio queues aren't thread-safe.

    @app.get("/api/health")
    def health():
        return {"ok": True, "version": __version__}

    @app.get("/api/jobs", dependencies=auth)
    async def list_jobs(m: JobManager = Depends(mgr)):
        return [j.to_dict() for j in m.list()]

    @app.post("/api/jobs", status_code=201, dependencies=auth)
    async def create_jobs(body: NewJobs, m: JobManager = Depends(mgr)):
        opts = JobOptions(quality=body.quality)
        return [m.submit(u, opts).to_dict() for u in body.urls]

    @app.get("/api/jobs/{job_id}", dependencies=auth)
    async def get_job(job_id: str, m: JobManager = Depends(mgr)):
        return job_or_404(job_id, m).to_dict()

    @app.post("/api/jobs/{job_id}/cancel", dependencies=auth)
    async def cancel_job(job_id: str, m: JobManager = Depends(mgr)):
        job_or_404(job_id, m)
        return m.cancel(job_id).to_dict()

    @app.post("/api/jobs/{job_id}/retry", dependencies=auth)
    async def retry_job(job_id: str, m: JobManager = Depends(mgr)):
        job = job_or_404(job_id, m)
        if not job.status.terminal:
            raise HTTPException(409, "job is still running")
        return m.retry(job_id).to_dict()

    @app.delete("/api/jobs/{job_id}", status_code=204, dependencies=auth)
    async def delete_job(job_id: str, delete_files: bool = False, m: JobManager = Depends(mgr)):
        job_or_404(job_id, m)
        m.remove(job_id, delete_files=delete_files)
        (settings.data_dir / "thumbs" / f"{job_id}.jpg").unlink(missing_ok=True)

    def _job_file(job_id: str, index: int, m: JobManager) -> Path:
        job = job_or_404(job_id, m)
        if index >= len(job.files):
            raise HTTPException(404, "no such file")
        path = Path(job.files[index]).resolve()
        # Files vidgrab saved itself, as media (also from an earlier download folder).
        if path.suffix.lower() not in MEDIA_EXTS or not path.is_file():
            raise HTTPException(404, "The file was moved or deleted")
        return path

    @app.get("/api/jobs/{job_id}/files/{index}", dependencies=auth)
    def get_file(job_id: str, index: int, m: JobManager = Depends(mgr)):
        path = _job_file(job_id, index, m)
        return FileResponse(path, filename=path.name)

    @app.post("/api/jobs/{job_id}/files/{index}/reveal", status_code=204, dependencies=auth)
    def reveal_file(job_id: str, index: int, m: JobManager = Depends(mgr)):
        if not _is_loopback(settings.host):
            raise HTTPException(403, "reveal is only available when serving locally")
        reveal(_job_file(job_id, index, m))  # opens the folder and brings it to the front

    @app.post("/api/jobs/{job_id}/files/{index}/open", status_code=204, dependencies=auth)
    def open_file(job_id: str, index: int, m: JobManager = Depends(mgr)):
        """Play a downloaded file in the PC's default player."""
        local_only("Playing a file")
        from .desktop import open_file as play

        play(_job_file(job_id, index, m))

    thumb_locks: dict[str, asyncio.Lock] = {}

    @app.get("/api/jobs/{job_id}/thumb", dependencies=auth)
    async def job_thumb(job_id: str, m: JobManager = Depends(mgr)):
        """A frame of the downloaded video (or the audio's cover art), made
        the first time it's asked for and kept with vidgrab's data."""
        job = job_or_404(job_id, m)
        if job.status.value != "done" or not job.files:
            raise HTTPException(404, "no picture yet")
        dest = settings.data_dir / "thumbs" / f"{job_id}.jpg"
        headers = {"Cache-Control": "max-age=604800"}
        if dest.exists():
            return FileResponse(dest, media_type="image/jpeg", headers=headers)
        if not settings.ffmpeg:
            raise HTTPException(404, "no picture without ffmpeg")
        src = _job_file(job_id, 0, m)
        async with thumb_locks.setdefault(job_id, asyncio.Lock()):
            if not dest.exists() and not await snapshot(settings.ffmpeg, src, dest):
                raise HTTPException(404, "this file has no picture")
        thumb_locks.pop(job_id, None)
        return FileResponse(dest, media_type="image/jpeg", headers=headers)

    def start_login(m: JobManager, url: str | None, retry_job_id: str | None = None) -> dict:
        # The window opens on the machine running vidgrab, so only offer it locally.
        if not _is_loopback(settings.host):
            raise HTTPException(403, "sign-in windows are only available when serving locally")
        try:
            m.start_login(url, retry_job_id)
        except VidgrabError as e:
            raise HTTPException(409, str(e)) from e
        return {"open": True}

    @app.get("/api/login", dependencies=auth)
    async def login_state(m: JobManager = Depends(mgr)):
        return {"open": m.login_open}

    @app.post("/api/login", status_code=202, dependencies=auth)
    async def open_login(body: LoginRequest, m: JobManager = Depends(mgr)):
        return start_login(m, body.url)

    @app.post("/api/jobs/{job_id}/login", status_code=202, dependencies=auth)
    async def login_and_retry(job_id: str, m: JobManager = Depends(mgr)):
        job = job_or_404(job_id, m)
        if not job.status.terminal:
            raise HTTPException(409, "job is still running")
        return start_login(m, job.url, retry_job_id=job_id)

    @app.post("/api/capture", status_code=201, dependencies=auth)
    async def capture(body: CaptureRequest, m: JobManager = Depends(mgr)):
        """Queue a page sent by the browser extension, with what its tab played."""
        cap = capture_mod.build(
            body.page_url,
            body.title,
            body.user_agent,
            [x.model_dump() for x in body.media if x.url.startswith(("http://", "https://"))],
            [c.model_dump() for c in body.cookies],
            sources=body.sources,
            manifests=body.manifests,
            played=body.played,
            duration=body.duration,
            buffered=body.buffered,
            drm=body.drm,
        )
        log.info("Extension sent %s with %d candidate(s), %d in-memory playlist(s), %d played chunk(s), %d cookie(s)",
                 body.page_url, len(cap.candidates), len(cap.manifests), len(cap.played), len(cap.cookies))
        return m.submit(body.page_url, JobOptions(quality=body.quality), capture=cap).to_dict()

    @app.post("/api/probe", dependencies=auth)
    async def probe(body: ProbeRequest):
        """Formats/sizes (or playlist entries) for the quality picker. Nothing is downloaded."""
        try:
            return await asyncio.wait_for(asyncio.to_thread(engine.probe, body.url, settings), timeout=90)
        except asyncio.TimeoutError:
            return {"supported": False, "reason": "timed out while checking this link"}

    def update_state(st) -> dict:
        return {**st.to_dict(), "can_restart": on_restart is not None}

    @app.get("/api/updates", dependencies=auth)
    async def updates(request: Request):
        return update_state(request.app.state.updates.state)

    @app.post("/api/updates/check", dependencies=auth)
    async def check_updates(request: Request):
        return update_state(await request.app.state.updates.check())

    @app.post("/api/updates/apply", dependencies=auth)
    async def apply_update(request: Request):
        try:
            return update_state(await request.app.state.updates.apply())
        except RuntimeError as e:
            raise HTTPException(409, str(e)) from e

    @app.post("/api/restart", status_code=202, dependencies=auth)
    async def restart():
        """Tray mode only: quit, install the locked yt-dlp, start again.
        Interrupted downloads resume after the restart."""
        if on_restart is None or not _is_loopback(settings.host):
            raise HTTPException(409, "Restart vidgrab yourself (quit it, then start it again) to finish.")
        asyncio.get_running_loop().call_later(0.5, on_restart)
        return {"restarting": True}

    @app.get("/api/sites", dependencies=auth)
    def list_sites(m: JobManager = Depends(mgr)):
        """Per-site memory: what worked on each site, most recent first."""
        return [r.to_dict() for r in m.sites.list()]

    @app.delete("/api/sites/{site}", status_code=204, dependencies=auth)
    def forget_site(site: str, m: JobManager = Depends(mgr)):
        if not m.sites.forget(site):
            raise HTTPException(404, "vidgrab doesn't remember anything about that site")

    def running_prefs() -> dict:
        """The settings vidgrab is running with, in Settings' terms."""
        return {
            "download_dir": str(settings.download_dir),
            "max_concurrent_jobs": settings.max_concurrent_jobs,
            "subtitles": bool(settings.sub_langs),
            "embed_extras": settings.embed_extras,
            "adblock": settings.adblock,
            "check_updates": settings.check_updates,
        }

    def settings_view() -> dict:
        running = running_prefs()
        saved = {**running, **load_prefs(settings.prefs_path)}
        locked = [k for k in PREFS if env_locked(k)]
        from . import tray

        return {
            **running,  # what's in effect (older UIs read these)
            "saved": saved,
            "locked": locked,
            "restart_needed": any(saved[k] != running[k] for k in PREFS if k not in locked),
            "can_restart": on_restart is not None and _is_loopback(settings.host),
            "local": _is_loopback(settings.host),
            "autostart": {"available": sys.platform == "win32", "enabled": tray.autostart_enabled()},
            "max_jobs_limit": MAX_JOBS_LIMIT,
            "version": __version__,
            "browser_channel": settings.browser_channel or "chromium",
            "ffmpeg": settings.ffmpeg,
            "qualities": list(QUALITIES),
        }

    @app.get("/api/settings", dependencies=auth)
    def get_settings():
        return settings_view()

    @app.put("/api/settings", dependencies=auth)
    def put_settings(body: dict[str, Any]):
        """Save settings. They take effect when vidgrab restarts (the reply
        says whether one is needed)."""
        changes = {k: v for k, v in body.items() if k in PREFS and not env_locked(k)}
        try:
            save_prefs(settings.prefs_path, changes)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except OSError as e:
            raise HTTPException(400, f"Can't use that folder: {e.strerror or e}") from e
        return settings_view()

    def local_only(what: str) -> None:
        if not _is_loopback(settings.host):
            raise HTTPException(403, f"{what} is only available when serving locally")

    @app.post("/api/settings/autostart", dependencies=auth)
    def put_autostart(body: dict[str, Any]):
        local_only("Start with Windows")
        from . import tray

        try:
            tray.set_autostart(bool(body.get("enabled")))
        except OSError as e:
            raise HTTPException(409, str(e)) from e
        return settings_view()

    @app.post("/api/settings/shortcuts", dependencies=auth)
    def make_shortcuts():
        local_only("Making shortcuts")
        from .desktop import install_shortcuts

        try:
            return {"made": [str(p) for p in install_shortcuts(settings.data_dir)]}
        except OSError as e:
            raise HTTPException(409, str(e)) from e

    @app.post("/api/settings/pick-folder", dependencies=auth)
    async def pick_folder(body: dict[str, Any]):
        """Windows' folder picker, on this PC. {"path": None} if cancelled."""
        local_only("Choosing a folder")
        from .desktop import pick_folder as pick

        start = str(body.get("start") or settings.download_dir)
        return {"path": await asyncio.to_thread(pick, start)}

    @app.post("/api/open-folder", status_code=204, dependencies=auth)
    def open_folder():
        local_only("Opening the folder")
        settings.download_dir.mkdir(parents=True, exist_ok=True)
        reveal(settings.download_dir, select=False)

    @app.get("/api/telegram", dependencies=auth)
    def telegram_state(request: Request):
        return request.app.state.telegram.state()

    @app.put("/api/telegram", dependencies=auth)
    async def telegram_connect(body: dict[str, Any], request: Request):
        """Connect a Telegram bot (its token from @BotFather) for sending links from a phone."""
        local_only("Connecting Telegram")
        try:
            return await request.app.state.telegram.connect(str(body.get("token") or ""))
        except ValueError as e:
            raise HTTPException(400, str(e)) from e

    @app.delete("/api/telegram", dependencies=auth)
    async def telegram_disconnect(request: Request):
        local_only("Disconnecting Telegram")
        return await request.app.state.telegram.disconnect()

    @app.websocket("/api/events")
    async def events(ws: WebSocket):
        # Browsers don't apply the same-origin policy to WebSockets, so any page
        # could read the feed. Only vidgrab's own page may; "null" (a sandboxed
        # frame, on any site) isn't it. Tools that aren't browsers send no Origin.
        origin = ws.headers.get("origin")
        if origin is not None and urlsplit(origin).netloc.lower() != ws.headers.get("host", "").lower():
            log.warning("Refused the event feed to another website")
            await ws.close(code=1008)
            return
        if settings.api_token and not secrets.compare_digest(ws.query_params.get("token", ""), settings.api_token):
            await ws.close(code=1008)
            return
        m: JobManager = ws.app.state.manager
        await ws.accept()
        q = m.subscribe()

        async def drain() -> None:
            # Clients don't send anything; this just notices the disconnect.
            while True:
                await ws.receive_text()

        reader = asyncio.ensure_future(drain())
        try:
            await ws.send_json({
                "type": "snapshot",
                "jobs": [j.to_dict() for j in m.list()],
                "login_open": m.login_open,
                "updates": update_state(ws.app.state.updates.state),
                "build": PAGE_BUILD,  # the page reloads itself when vidgrab comes back newer
            })
            while not reader.done():
                get = asyncio.ensure_future(q.get())
                done, _ = await asyncio.wait({reader, get}, return_when=asyncio.FIRST_COMPLETED)
                if get in done:
                    await ws.send_json(get.result())
                else:
                    get.cancel()
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            reader.cancel()
            m.unsubscribe(q)

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})

    # The app's icon and web-app manifest: the window, taskbar and Chrome's
    # "Install vidgrab" use them.
    @app.get("/icon.svg", include_in_schema=False)
    def icon_svg():
        from .icon import SVG

        return Response(SVG, media_type="image/svg+xml", headers={"Cache-Control": "max-age=86400"})

    @app.get("/icon-{size}.png", include_in_schema=False)
    def icon_png(size: int):
        if size not in ICON_SIZES:
            raise HTTPException(404, "no such icon")
        return Response(_icon_png(size), media_type="image/png", headers={"Cache-Control": "max-age=86400"})

    @app.get("/manifest.webmanifest", include_in_schema=False)
    def manifest():
        return JSONResponse({
            "name": "vidgrab",
            "short_name": "vidgrab",
            "description": "Download videos from any page",
            "start_url": "/",
            "scope": "/",
            "display": "standalone",
            "background_color": "#f4f5f7",
            "theme_color": "#3a57e8",
            "icons": [{"src": f"/icon-{s}.png", "sizes": f"{s}x{s}", "type": "image/png", "purpose": "any"}
                      for s in ICON_SIZES],
        }, media_type="application/manifest+json")

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app


def open_in_browser(url: str) -> None:
    if sys.platform == "win32":
        os.startfile(url)  # noqa: S606
    else:
        import webbrowser

        webbrowser.open(url)
