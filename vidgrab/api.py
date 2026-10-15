"""FastAPI app: REST for jobs, a WebSocket for live progress, and the web UI."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import secrets
import sys
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import __version__, engine
from . import capture as capture_mod
from .browser import BrowserManager
from .errors import VidgrabError
from .config import Settings
from .jobs import JobManager
from .models import QUALITIES, Job, JobOptions, valid_quality
from .reveal import reveal
from .store import JobStore
from .updates import UpdateChecker

log = logging.getLogger("vidgrab.api")
STATIC = Path(__file__).parent / "static"
LOOPBACK_HOSTS = ["127.0.0.1", "localhost", "[::1]", "::1"]


def _is_loopback(host: str) -> bool:
    if host in {"localhost", ""}:
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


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
        try:
            yield
        finally:
            await checker.stop()
            await manager.stop()
            if own:
                await manager.browser.close()
                manager.store.close()

    app = FastAPI(title="vidgrab", version=__version__, lifespan=lifespan, docs_url="/api/docs", redoc_url=None)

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

    def _job_file(job_id: str, index: int, m: JobManager) -> Path:
        job = job_or_404(job_id, m)
        if index >= len(job.files):
            raise HTTPException(404, "no such file")
        path = Path(job.files[index]).resolve()
        if not path.is_relative_to(settings.download_dir.resolve()) or not path.is_file():
            raise HTTPException(404, "file is gone")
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
            raise HTTPException(409, "Restart vidgrab yourself (quit it, then run vidgrab.bat) to finish the update.")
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

    @app.get("/api/settings", dependencies=auth)
    def get_settings():
        return {
            "download_dir": str(settings.download_dir),
            "max_concurrent_jobs": settings.max_concurrent_jobs,
            "browser_channel": settings.browser_channel or "chromium",
            "ffmpeg": settings.ffmpeg,
            "qualities": list(QUALITIES),
        }

    @app.websocket("/api/events")
    async def events(ws: WebSocket):
        origin = ws.headers.get("origin")
        if origin and _is_loopback(settings.host) and not _is_loopback(urlsplit(origin).hostname or ""):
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

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app


def open_in_browser(url: str) -> None:
    if sys.platform == "win32":
        os.startfile(url)  # noqa: S606
    else:
        import webbrowser

        webbrowser.open(url)
