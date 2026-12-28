from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi import WebSocketDisconnect
from fastapi.testclient import TestClient

from vidgrab.api import create_app
from vidgrab.errors import DRMProtectedError, JobCancelled, LoginRequiredError, NoMediaFoundError
from vidgrab.jobs import JobManager, normalize_url
from vidgrab.models import Job, JobOptions, JobStatus
from vidgrab.pipeline import JobContext, PipelineResult
from vidgrab.store import JobStore

_CLIP: bytes | None = None


def write_clip(path: Path) -> Path:
    """A real one-second video (finished files are checked with ffprobe)."""
    global _CLIP
    if _CLIP is None:
        import shutil
        import subprocess
        import tempfile

        if not shutil.which("ffmpeg"):
            _CLIP = b"data"  # no ffmpeg: no check either
        else:
            with tempfile.TemporaryDirectory() as d:
                clip = Path(d) / "clip.mp4"
                subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=64x36:rate=5",
                                "-f", "lavfi", "-i", "sine", "-t", "1", "-pix_fmt", "yuv420p", "-shortest", str(clip)],
                               check=True)
                _CLIP = clip.read_bytes()
    path.write_bytes(_CLIP)
    return path


class FakeBrowser:
    busy = False

    def __init__(self) -> None:
        self.logins: list[str | None] = []

    async def close(self) -> None:
        pass

    async def login_window(self, url: str | None) -> None:
        self.logins.append(url)
        await asyncio.sleep(0.05)  # "user signs in, closes the window"


def make_runner(settings, behaviour: dict[str, str]):
    """Runner whose outcome is chosen by the job URL's path."""

    async def runner(ctx: JobContext) -> PipelineResult:
        kind = behaviour.get(ctx.job.url, "ok")
        ctx.report(status=JobStatus.DOWNLOADING, progress=0.5, message="half")
        if kind == "slow":
            for _ in range(200):
                if ctx.cancel.is_set():
                    raise JobCancelled()
                await asyncio.sleep(0.01)
        if kind == "until_cancelled":
            if await asyncio.to_thread(ctx.cancel.wait, 10):
                raise JobCancelled()
        if kind == "drm":
            raise DRMProtectedError("test")
        if kind == "none":
            raise NoMediaFoundError("nothing")
        if kind == "boom":
            raise RuntimeError("kaboom")
        if kind == "untitled":
            out = write_clip(settings.download_dir / f"{ctx.job.id}.mp4")
            return PipelineResult([out], "fake", None)
        if kind == "playlist":
            return PipelineResult([], "playlist", "My list", [
                {"url": "https://x/v1", "title": "First"},
                {"url": "https://x/v2", "title": "Second"},
            ])
        if kind == "login":
            behaviour[ctx.job.url] = "ok"  # signing in fixes it
            raise LoginRequiredError("x", "test")
        if kind == "garbage":
            out = settings.download_dir / f"{ctx.job.id}.mp4"
            out.write_bytes(b"<html>Access denied</html>")  # what some servers send instead of the video
            return PipelineResult([out], "fake", "Title")
        out = write_clip(settings.download_dir / f"{ctx.job.id}.mp4")
        return PipelineResult([out], "fake", "Title")

    return runner


async def wait_terminal(m: JobManager, job_id: str, timeout: float = 5.0) -> Job:
    for _ in range(int(timeout / 0.01)):
        job = m.get(job_id)
        if job and job.status.terminal:
            return job
        await asyncio.sleep(0.01)
    raise AssertionError(f"job stuck in {m.get(job_id).status}")


@pytest.fixture
async def manager(settings):
    behaviour: dict[str, str] = {}
    store = JobStore(settings.db_path)
    m = JobManager(settings, store, FakeBrowser(), runner=make_runner(settings, behaviour))
    m.behaviour = behaviour
    await m.start()
    yield m
    await m.stop()
    store.close()


async def test_outcomes(manager: JobManager):
    manager.behaviour.update({"https://x/drm": "drm", "https://x/none": "none", "https://x/boom": "boom"})
    ok = manager.submit("https://x/ok")
    drm = manager.submit("https://x/drm")
    none = manager.submit("https://x/none")
    boom = manager.submit("https://x/boom")
    assert (await wait_terminal(manager, ok.id)).status is JobStatus.DONE
    assert manager.get(ok.id).files and manager.get(ok.id).method == "fake"
    assert (await wait_terminal(manager, drm.id)).status is JobStatus.DRM
    assert (await wait_terminal(manager, none.id)).status is JobStatus.FAILED
    j = await wait_terminal(manager, boom.id)
    assert j.status is JobStatus.FAILED and "kaboom" in j.error


async def test_cancel_running_and_retry(manager: JobManager):
    manager.behaviour["https://x/slow"] = "slow"
    job = manager.submit("https://x/slow")
    for _ in range(100):
        if manager.get(job.id).status is JobStatus.DOWNLOADING:
            break
        await asyncio.sleep(0.01)
    manager.cancel(job.id)
    assert (await wait_terminal(manager, job.id)).status is JobStatus.CANCELLED
    manager.behaviour["https://x/slow"] = "ok"
    manager.retry(job.id)
    assert (await wait_terminal(manager, job.id)).status is JobStatus.DONE


async def test_events_and_remove(manager: JobManager):
    q = manager.subscribe()
    job = manager.submit("https://x/ok")
    await wait_terminal(manager, job.id)
    statuses = []
    while not q.empty():
        ev = q.get_nowait()
        if ev["type"] == "job":
            statuses.append(ev["job"]["status"])
    assert statuses[0] == "queued" and statuses[-1] == "done"
    path = Path(manager.get(job.id).files[0])
    assert manager.remove(job.id, delete_files=True)
    assert not path.exists() and manager.get(job.id) is None
    assert q.get_nowait() == {"type": "deleted", "id": job.id}


async def test_interrupted_jobs_resume_after_restart(settings):
    store = JobStore(settings.db_path)
    stuck = Job(url="https://x/ok", status=JobStatus.DOWNLOADING)
    store.save(stuck)
    m = JobManager(settings, store, FakeBrowser(), runner=make_runner(settings, {}))
    await m.start()
    try:
        assert (await wait_terminal(m, stuck.id)).status is JobStatus.DONE
        assert store.get(stuck.id).status is JobStatus.DONE
    finally:
        await m.stop()
        store.close()


def test_api_roundtrip(settings):
    store = JobStore(settings.db_path)
    m = JobManager(settings, store, FakeBrowser(), runner=make_runner(settings, {}))
    app = create_app(settings, manager=m)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        r = client.post("/api/jobs", json={"urls": ["https://x/ok"], "quality": "720"})
        assert r.status_code == 201
        job_id = r.json()[0]["id"]
        with client.websocket_connect("ws://127.0.0.1/api/events") as ws:
            snap = ws.receive_json()
            assert snap["type"] == "snapshot"
            status = next(j["status"] for j in snap["jobs"] if j["id"] == job_id)
            while status != "done":
                ev = ws.receive_json()
                if ev["type"] == "job" and ev["job"]["id"] == job_id:
                    status = ev["job"]["status"]
        r = client.get(f"/api/jobs/{job_id}/files/0")
        assert r.status_code == 200 and r.content == write_clip(settings.data_dir / "same.mp4").read_bytes()
        assert client.get(f"/api/jobs/{job_id}/files/5").status_code == 404

        assert client.post("/api/jobs", json={"urls": ["file:///etc/passwd"]}).status_code == 422
        assert client.post("/api/jobs", json={"urls": ["https://x"], "quality": "8k"}).status_code == 422
        assert client.post("/api/jobs", json={"urls": ["https://x"], "quality": "50"}).status_code == 422
        assert client.post("/api/jobs", json={"urls": ["https://x"], "quality": "540"}).status_code == 201
        assert client.delete(f"/api/jobs/{job_id}").status_code == 204
        assert client.get(f"/api/jobs/{job_id}").status_code == 404
    store.close()


def test_api_rejects_foreign_hosts_and_origins(settings):
    store = JobStore(settings.db_path)
    m = JobManager(settings, store, FakeBrowser(), runner=make_runner(settings, {}))
    app = create_app(settings, manager=m)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        # DNS rebinding: attacker.com resolving to 127.0.0.1
        assert client.get("/api/jobs", headers={"host": "attacker.com"}).status_code == 400
        # "null" is what a sandboxed frame sends, on any website.
        for origin in ("https://attacker.com", "null", "", "file://", "http://127.0.0.1:9999"):
            with pytest.raises(WebSocketDisconnect):
                with client.websocket_connect("ws://127.0.0.1/api/events", headers={"origin": origin}) as ws:
                    ws.receive_json()
        with client.websocket_connect("ws://127.0.0.1/api/events", headers={"origin": "http://127.0.0.1"}) as ws:
            assert ws.receive_json()["type"] == "snapshot"
    store.close()


async def test_login_required_offers_sign_in_then_retries(manager: JobManager):
    manager.behaviour["https://x/members"] = "login"
    job = manager.submit("https://x/members")
    j = await wait_terminal(manager, job.id)
    assert j.status is JobStatus.FAILED and j.hint == "login"
    q = manager.subscribe()
    manager.start_login(job.url, retry_job_id=job.id)
    assert manager.login_open
    for _ in range(300):
        if manager.get(job.id).status is JobStatus.DONE:
            break
        await asyncio.sleep(0.01)
    assert manager.get(job.id).status is JobStatus.DONE and manager.get(job.id).hint is None
    assert manager.browser.logins == ["https://x/members"]
    events = []
    while not q.empty():
        events.append(q.get_nowait())
    assert [e["open"] for e in events if e["type"] == "login"] == [True, False]


def test_api_login_endpoints(settings):
    store = JobStore(settings.db_path)
    m = JobManager(settings, store, FakeBrowser(), runner=make_runner(settings, {}))
    app = create_app(settings, manager=m)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        assert client.post("/api/login", json={"url": "javascript:alert(1)"}).status_code == 422
        assert client.post("/api/login", json={"url": "https://www.reddit.com/login"}).status_code == 202
        # one window at a time
        assert client.post("/api/login", json={"url": "https://www.reddit.com/login"}).status_code == 409
    store.close()


async def test_playlist_becomes_one_job_per_video(manager: JobManager):
    manager.behaviour.update({"https://x/list": "playlist", "https://x/v1": "untitled", "https://x/v2": "untitled"})
    parent = manager.submit("https://x/list", JobOptions(quality="720"))
    p = await wait_terminal(manager, parent.id)
    assert p.status is JobStatus.DONE and p.method == "playlist" and "queued 2 videos" in p.message
    children = [j for j in manager.list() if j.url in ("https://x/v1", "https://x/v2")]
    assert {c.title for c in children} == {"First", "Second"}
    assert all(c.options.quality == "720" for c in children)
    for c in children:
        assert (await wait_terminal(manager, c.id)).status is JobStatus.DONE


async def test_duplicate_is_skipped_until_download_again(manager: JobManager):
    first = manager.submit("https://x/clip")
    await wait_terminal(manager, first.id)
    files = manager.get(first.id).files

    again = manager.submit("https://X/clip/#t=10")  # same video, different spelling
    j = await wait_terminal(manager, again.id)
    assert j.method == "already downloaded" and j.files == files

    other_quality = manager.submit("https://x/clip", JobOptions(quality="480"))
    assert (await wait_terminal(manager, other_quality.id)).method == "fake"

    manager.retry(again.id)  # "Download again"
    for _ in range(300):
        if manager.get(again.id).method == "fake":
            break
        await asyncio.sleep(0.01)
    assert manager.get(again.id).method == "fake"


def test_normalize_url():
    assert normalize_url("https://Example.com/a/") == normalize_url("http://example.com/a#x")
    assert normalize_url("https://e.com/watch?v=1") != normalize_url("https://e.com/watch?v=2")


@pytest.mark.skipif(not __import__("shutil").which("ffmpeg"), reason="needs ffprobe")
async def test_a_file_that_isnt_a_video_fails_and_is_removed(manager: JobManager):
    manager.behaviour["https://x/garbage"] = "garbage"
    job = await wait_terminal(manager, manager.submit("https://x/garbage").id)
    assert job.status is JobStatus.FAILED and "can't be played" in job.error and "Retry" in job.error
    assert not list(manager.settings.download_dir.glob(f"{job.id}*"))  # a retry starts clean

    ok = await wait_terminal(manager, manager.submit("https://x/fine").id)
    assert ok.status is JobStatus.DONE and ok.warning is None and ok.duration and 0.5 < ok.duration < 2
