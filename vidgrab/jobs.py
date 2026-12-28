"""Job queue: bounded concurrency, cancellation, persistence, live updates."""

from __future__ import annotations

import asyncio
import logging
import shutil
import threading
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .browser import BrowserManager
from .capture import Capture
from .config import Settings
from .errors import DRMProtectedError, JobCancelled, LoginRequiredError, VidgrabError
from .models import Job, JobOptions, JobStatus
from .pipeline import JobContext, PipelineResult, run_pipeline
from .remux import check_file
from .sites import SiteMemory
from .store import JobStore

log = logging.getLogger("vidgrab.jobs")


def normalize_url(url: str) -> str:
    """Same video, same key: ignore scheme/host case, fragments and a trailing slash."""
    parts = urlsplit(url.strip())
    path = parts.path.rstrip("/") or "/"
    return f"{parts.netloc.lower()}{path}?{parts.query}" if parts.query else f"{parts.netloc.lower()}{path}"

Runner = Callable[[JobContext], Awaitable[PipelineResult]]

# Updates touching only these fields are rate-limited per job.
_PROGRESS_FIELDS = {"progress", "speed", "eta", "downloaded_bytes", "total_bytes", "message", "status"}
_EMIT_INTERVAL = 0.25
_PERSIST_INTERVAL = 2.0


class JobManager:
    def __init__(
        self,
        settings: Settings,
        store: JobStore,
        browser: BrowserManager,
        runner: Runner = run_pipeline,
    ) -> None:
        self.settings = settings
        self.store = store
        self.sites = SiteMemory(store)
        self.browser = browser
        self._runner = runner
        self._jobs: dict[str, Job] = {}
        self._queue: asyncio.Queue[str] = asyncio.Queue()
        self._cancel: dict[str, threading.Event] = {}
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._workers: list[asyncio.Task] = []
        self._last_emit: dict[str, float] = {}
        self._last_persist: dict[str, float] = {}
        self._shutting_down = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._login_task: asyncio.Task | None = None
        self._listeners: list[Callable[[Job], None]] = []
        # Extension captures carry browser cookies: memory only, never persisted.
        self._captures: dict[str, Capture] = {}

    # ---- lifecycle -------------------------------------------------------

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        for job in self.store.list(limit=2000):
            self._jobs[job.id] = job
        for job in self.store.requeue_interrupted():
            self._jobs[job.id] = job
            self._queue.put_nowait(job.id)
        self._workers = [
            asyncio.create_task(self._worker(), name=f"vidgrab-worker-{i}")
            for i in range(self.settings.max_concurrent_jobs)
        ]
        log.info("Job manager started with %d workers", len(self._workers))

    async def stop(self) -> None:
        """Interrupt running jobs without marking them cancelled; they resume on next start."""
        self._shutting_down = True
        for ev in self._cancel.values():
            ev.set()
        for w in self._workers:
            w.cancel()
        if self._login_task:
            self._login_task.cancel()
        await asyncio.gather(*self._workers, return_exceptions=True)
        for job in self._jobs.values():
            self.store.save(job)

    # ---- public API ------------------------------------------------------

    def list(self) -> list[Job]:
        return sorted(self._jobs.values(), key=lambda j: j.created_at, reverse=True)

    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def submit(self, url: str, options: JobOptions | None = None, capture: Capture | None = None,
               parent: str | None = None) -> Job:
        job = Job(url=url.strip(), options=options or JobOptions(), parent=parent)
        if capture:
            self._captures[job.id] = capture
            job.title = capture.title
        self._jobs[job.id] = job
        self.store.save(job)
        self._emit(job, force=True)
        self._queue.put_nowait(job.id)
        return job

    def cancel(self, job_id: str) -> Job | None:
        job = self._jobs.get(job_id)
        if job is None or job.status.terminal:
            return job
        if ev := self._cancel.get(job_id):
            ev.set()  # worker will mark it cancelled
            self._update(job_id, message="Cancelling...")
        else:
            self._finish(job, status=JobStatus.CANCELLED, message="Cancelled")
        return job

    def retry(self, job_id: str) -> Job | None:
        job = self._jobs.get(job_id)
        if job is None or not job.status.terminal:
            return job
        if job.status is JobStatus.DONE:
            job.options.force = True
        self._update(
            job_id,
            status=JobStatus.QUEUED,
            message="Queued",
            error=None,
            progress=None,
            speed=None,
            eta=None,
            method=None,
            hint=None,
            warning=None,
            files=[],
        )
        self._queue.put_nowait(job_id)
        return job

    @property
    def login_open(self) -> bool:
        return self._login_task is not None and not self._login_task.done()

    def start_login(self, url: str | None, retry_job_id: str | None = None) -> None:
        """Open the sign-in window; when the user closes it, optionally retry a job."""
        if self.login_open:
            raise VidgrabError("A sign-in window is already open.")
        if self.browser.busy:
            raise VidgrabError("A download is using the browser right now; try again when it finishes.")

        async def run() -> None:
            self._broadcast({"type": "login", "open": True, "url": url})
            try:
                await self.browser.login_window(url)
            except Exception as e:
                log.warning("Sign-in window failed: %s", e)
                self._broadcast({"type": "login", "open": False, "error": str(e)})
                return
            self._broadcast({"type": "login", "open": False})
            if retry_job_id:
                self.retry(retry_job_id)

        self._login_task = asyncio.ensure_future(run())

    def remove(self, job_id: str, delete_files: bool = False) -> bool:
        job = self._jobs.get(job_id)
        if job is None:
            return False
        if not job.status.terminal:
            self.cancel(job_id)
        if delete_files:
            root = self.settings.download_dir.resolve()
            for f in job.files:
                p = Path(f).resolve()
                if p.is_relative_to(root):
                    p.unlink(missing_ok=True)
        self._jobs.pop(job_id, None)
        self._captures.pop(job_id, None)
        self.store.delete(job_id)
        self._broadcast({"type": "deleted", "id": job_id})
        return True

    def add_listener(self, fn: Callable[[Job], None]) -> None:
        """Call `fn(job)` whenever a job reaches a final state."""
        self._listeners.append(fn)

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=1000)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)

    # ---- internals -------------------------------------------------------

    def reporter(self, job_id: str) -> Callable[..., None]:
        loop = self._loop
        assert loop is not None
        loop_thread = threading.get_ident()

        def report(**fields: Any) -> None:
            if threading.get_ident() == loop_thread:
                self._update(job_id, **fields)
            else:
                loop.call_soon_threadsafe(lambda: self._update(job_id, **fields))

        return report

    def _update(self, job_id: str, **fields: Any) -> None:
        job = self._jobs.get(job_id)
        if job is None:
            return
        # Late progress from a worker thread must not resurrect a finished job.
        if job.status.terminal and "status" not in fields:
            return
        status_changed = "status" in fields and fields["status"] != job.status
        for k, v in fields.items():
            setattr(job, k, JobStatus(v) if k == "status" else v)
        job.updated_at = time.time()
        progress_only = fields.keys() <= _PROGRESS_FIELDS and not status_changed
        self._emit(job, force=not progress_only)

    def _emit(self, job: Job, *, force: bool) -> None:
        now = time.monotonic()
        if not force and now - self._last_emit.get(job.id, 0) < _EMIT_INTERVAL:
            return
        self._last_emit[job.id] = now
        if force or now - self._last_persist.get(job.id, 0) >= _PERSIST_INTERVAL:
            self._last_persist[job.id] = now
            self.store.save(job)
        self._broadcast({"type": "job", "job": job.to_dict()})

    def _broadcast(self, event: dict[str, Any]) -> None:
        for q in list(self._subscribers):
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                self._subscribers.discard(q)  # slow client; it'll reconnect and resync

    def _finish(self, job: Job, **fields: Any) -> None:
        fields.setdefault("speed", None)
        fields.setdefault("eta", None)
        if fields.get("status") in (JobStatus.FAILED, JobStatus.DRM):
            log.warning("Job %s %s (%s): %s", job.id, fields["status"].value, job.url, fields.get("error"))
        self._update(job.id, **fields)
        self._last_emit.pop(job.id, None)
        self._last_persist.pop(job.id, None)
        shutil.rmtree(self.settings.tmp_dir / job.id, ignore_errors=True)
        if self.settings.download_tmp_dir != self.settings.tmp_dir:
            shutil.rmtree(self.settings.download_tmp_dir / job.id, ignore_errors=True)
        if job.status.terminal and job.status is not JobStatus.CANCELLED:
            for fn in self._listeners:
                try:
                    fn(job)
                except Exception:
                    log.exception("Job listener failed")

    async def _check_files(self, job: Job, files: list[Path]) -> dict[str, Any]:
        """Look inside each finished file: {"broken": why} when one can't be
        played, else what was learned ("duration", and a "warning")."""
        if not self.settings.ffmpeg or not files:
            return {}
        found: dict[str, Any] = {}
        warnings = []
        for f in files:
            try:
                c = await check_file(self.settings.ffmpeg, f, want_video=job.options.quality != "audio",
                                     expected_duration=job.duration if len(files) == 1 else None)
            except Exception:
                log.exception("Couldn't check %s", f)
                continue
            if c.broken:
                log.warning("Job %s: %s is broken: %s", job.id, f, c.broken)
                return {"broken": c.broken if len(files) == 1 else f"{f.name}: {c.broken}"}
            if c.warning:
                warnings.append(c.warning if len(files) == 1 else f"{f.name}: {c.warning}")
            if c.duration and "duration" not in found:
                found["duration"] = c.duration
        if job.duration:
            found.pop("duration", None)  # the site's figure is already shown
        if warnings:
            found["warning"] = " ".join(warnings)
        return found

    def _previous_download(self, job: Job) -> Job | None:
        """A finished job for the same URL and quality whose files still exist."""
        key = normalize_url(job.url)
        matches = [
            j for j in self._jobs.values()
            if j.id != job.id
            and j.status is JobStatus.DONE
            and j.files
            and j.options.quality == job.options.quality
            and normalize_url(j.url) == key
            and all(Path(f).is_file() for f in j.files)
        ]
        return max(matches, key=lambda j: j.updated_at, default=None)

    def _expand_playlist(self, job: Job, result: PipelineResult) -> None:
        opts = JobOptions(quality=job.options.quality)
        own = normalize_url(job.url)
        entries = [e for e in result.entries if normalize_url(e["url"]) != own]  # never re-queue the parent
        for entry in entries:
            child = self.submit(entry["url"], opts, parent=job.id)
            if entry.get("title"):
                self._update(child.id, title=entry["title"])
        n = len(entries)
        capped = " (limit reached)" if n >= self.settings.max_playlist_items else ""
        self._finish(
            job,
            status=JobStatus.DONE,
            message=f"Playlist: queued {n} video{'s' if n != 1 else ''}{capped}",
            progress=1.0,
            method="playlist",
            title=result.title or job.title,
        )
        log.info("Job %s expanded into %d jobs", job.id, n)

    async def _worker(self) -> None:
        while True:
            job_id = await self._queue.get()
            job = self._jobs.get(job_id)
            if job is None or job.status != JobStatus.QUEUED:
                continue
            if not job.options.force and (prev := self._previous_download(job)):
                self._finish(
                    job,
                    status=JobStatus.DONE,
                    message="Already downloaded (Retry downloads it again)",
                    progress=1.0,
                    files=list(prev.files),
                    method="already downloaded",
                    title=job.title or prev.title,
                )
                continue
            cancel = threading.Event()
            self._cancel[job_id] = cancel
            self._update(job_id, status=JobStatus.RESOLVING, message="Starting", error=None)
            ctx = JobContext(
                job=job,
                settings=self.settings,
                browser=self.browser,
                cancel=cancel,
                report=self.reporter(job_id),
                capture=self._captures.get(job_id),
                sites=self.sites,
            )
            try:
                result = await self._runner(ctx)
            except (JobCancelled, asyncio.CancelledError) as e:
                if self._shutting_down:
                    if isinstance(e, asyncio.CancelledError):
                        raise
                    continue  # leave status as-is; requeued on next start
                self._finish(job, status=JobStatus.CANCELLED, message="Cancelled")
                if isinstance(e, asyncio.CancelledError):
                    raise
            except DRMProtectedError as e:
                self._finish(job, status=JobStatus.DRM, message="DRM-protected", error=str(e))
            except LoginRequiredError as e:
                self._finish(job, status=JobStatus.FAILED, message="Sign-in needed", error=str(e), hint="login")
            except VidgrabError as e:
                if cancel.is_set() and not self._shutting_down:
                    self._finish(job, status=JobStatus.CANCELLED, message="Cancelled")
                else:
                    self._finish(job, status=JobStatus.FAILED, message="Failed", error=str(e))
            except Exception as e:
                log.exception("Job %s crashed", job_id)
                self._finish(job, status=JobStatus.FAILED, message="Failed", error=f"Unexpected error: {e}")
            else:
                if result.entries:
                    self._expand_playlist(job, result)
                    continue
                extra = await self._check_files(job, [Path(f) for f in result.files])
                if broken := extra.pop("broken", None):
                    # Useless as it is, and left in place it would make a retry
                    # think the video is already downloaded.
                    for f in result.files:
                        Path(f).unlink(missing_ok=True)
                    self._finish(job, status=JobStatus.FAILED, message="Failed", method=result.method,
                                 title=result.title or job.title,
                                 error=f"Downloaded, but the file can't be played: {broken}. "
                                       "Retry to download it again.")
                    continue
                if result.warning:  # says more than "shorter than expected"
                    extra["warning"] = result.warning
                self._finish(
                    job,
                    status=JobStatus.DONE,
                    message="Done",
                    progress=1.0,
                    files=[str(f) for f in result.files],
                    method=result.method,
                    title=result.title or job.title,
                    **extra,
                )
                log.info("Job %s done via %s: %s", job_id, result.method, result.files)
            finally:
                self._cancel.pop(job_id, None)
