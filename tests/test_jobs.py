from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from vidgrab.api import create_app
from vidgrab.errors import DRMProtectedError, JobCancelled, LoginRequiredError, NoMediaFoundError
from vidgrab.jobs import JobManager
from vidgrab.models import Job, JobOptions, JobStatus
from vidgrab.jobs import normalize_url
from vidgrab.pipeline import JobContext, PipelineResult
from vidgrab.store import JobStore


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
        if kind == "drm":
            raise DRMProtectedError("test")
        if kind == "none":
            raise NoMediaFoundError("nothing")
        if kind == "boom":
            raise RuntimeError("kaboom")
        if kind == "untitled":
            out = settings.download_dir / f"{ctx.job.id}.mp4"
            out.write_bytes(b"data")
            return PipelineResult([out], "fake", None)
        if kind == "playlist":
            return PipelineResult([], "playlist", "My list", [
                {"url": "https://x/v1", "title": "First"},
                {"url": "https://x/v2", "title": "Second"},
            ])
        if kind == "login":
            behaviour[ctx.job.url] = "ok"  # signing in fixes it
            raise LoginRequiredError("x", "test")
        out = settings.download_dir / f"{ctx.job.id}.mp4"
        out.write_bytes(b"data")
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
        assert r.status_code == 200 and r.content == b"data"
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
        with pytest.raises(Exception):
            with client.websocket_connect("ws://127.0.0.1/api/events", headers={"origin": "https://attacker.com"}) as ws:
                ws.receive_json()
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
