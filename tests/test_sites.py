"""Per-site memory: what it learns, and how the pipeline uses it."""

from __future__ import annotations

import threading
import time

import pytest

from vidgrab import engine, pipeline
from vidgrab.browser import SniffResult
from vidgrab.errors import NoMediaFoundError
from vidgrab.models import Job
from vidgrab.pipeline import JobContext, PipelineResult, run_pipeline
from vidgrab.sites import SiteMemory, site_key
from vidgrab.store import JobStore

URL = "https://www.tricky.example/watch/42"


@pytest.mark.parametrize("url, key", [
    ("https://www.example.com/watch/1", "example.com"),
    ("https://m.video.example.co.uk/x", "example.co.uk"),
    ("http://127.0.0.1:8000/a", "127.0.0.1"),
    ("https://localhost/a", "localhost"),
])
def test_site_key(url, key):
    assert site_key(url) == key


class FakeBrowser:
    def __init__(self, *, mse: bool = True):
        self.mse = mse
        self.calls: list[str] = []

    async def warm_up(self) -> None:
        pass

    async def site_cookies(self, url):
        self.calls.append("cookies")
        return None

    async def sniff(self, url, *, cancel, record_to=None):
        self.calls.append("sniff")
        return SniffResult(candidates=[], cookies=[], title=None, user_agent=None, drm=None, mse=self.mse)


@pytest.fixture
def memory(settings):
    store = JobStore(settings.db_path)
    yield SiteMemory(store)
    store.close()


@pytest.fixture
def world(monkeypatch, tmp_path):
    """Fake yt-dlp and capture. `outcome["ytdlp"]` is an exception to raise or a
    DownloadResult; `outcome["capture"]` likewise for the capture step."""
    calls: list[tuple[str, dict]] = []
    outcome = {"ytdlp": engine.YtdlpUnsupported("no extractor"), "capture": "bytes"}

    def fake_download(url, settings, **kw):
        calls.append(("ytdlp", kw))
        o = outcome["ytdlp"]
        if isinstance(o, Exception):
            raise o
        return o

    async def fake_capture(ctx, title, session=None):
        calls.append(("capture", {}))
        o = outcome["capture"]
        if isinstance(o, Exception):
            raise o
        return PipelineResult([tmp_path / "v.mp4"], "follow-the-bytes" if o == "bytes" else "mse-capture", title)

    monkeypatch.setattr(engine, "download", fake_download)
    monkeypatch.setattr(pipeline, "_capture", fake_capture)
    return calls, outcome


async def run(settings, memory, browser, url=URL):
    ctx = JobContext(Job(url=url), settings, browser, threading.Event(), lambda **f: None, sites=memory)
    return await run_pipeline(ctx)


async def test_learns_and_then_skips_ytdlp(settings, memory, world):
    calls, _ = world
    for _ in range(2):  # yt-dlp fails twice, following the bytes works twice
        res = await run(settings, memory, FakeBrowser())
        assert res.method == "follow-the-bytes"
    rec = memory.recall(URL)
    assert (rec.route, rec.wins, rec.ytdlp_failures) == ("bytes", 2, 2)

    calls.clear()
    browser = FakeBrowser()
    res = await run(settings, memory, browser)
    assert res.method == "follow-the-bytes"
    assert [c for c, _ in calls] == ["capture"]  # no yt-dlp attempt
    assert browser.calls == []  # and no separate sniffing page load


async def test_wrong_memory_falls_back_to_ytdlp_and_relearns(settings, memory, world, tmp_path):
    calls, outcome = world
    rec = memory.recall(URL)
    rec.route, rec.ytdlp_failures, rec.ytdlp_tried_at = "capture", 3, time.time()
    memory.store.save_site(rec.site, rec.to_dict())

    outcome["capture"] = NoMediaFoundError("the player never started")
    outcome["ytdlp"] = engine.DownloadResult([tmp_path / "v.mp4"], "t")
    res = await run(settings, memory, FakeBrowser(mse=False))
    assert res.method == "yt-dlp"
    assert [c for c, _ in calls] == ["capture", "ytdlp"]
    rec = memory.recall(URL)
    assert (rec.route, rec.ytdlp_failures) == ("ytdlp", 0)


async def test_ytdlp_is_rechecked_after_a_week(settings, memory, world):
    calls, _ = world
    rec = memory.recall(URL)
    rec.route, rec.ytdlp_failures, rec.ytdlp_tried_at = "bytes", 5, time.time() - 8 * 24 * 3600
    memory.store.save_site(rec.site, rec.to_dict())
    await run(settings, memory, FakeBrowser())
    assert [c for c, _ in calls][0] == "ytdlp"


async def test_remembers_that_ytdlp_needs_impersonation(settings, memory, world, tmp_path):
    calls, outcome = world
    outcome["ytdlp"] = engine.DownloadResult([tmp_path / "v.mp4"], "t", impersonated=True)
    await run(settings, memory, FakeBrowser())
    assert memory.recall(URL).impersonate
    calls.clear()
    await run(settings, memory, FakeBrowser())
    assert calls[0][1]["impersonate"] is True


async def test_failure_after_acting_on_memory_forgets_the_site(settings, memory, world):
    _, outcome = world
    rec = memory.recall(URL)
    rec.route, rec.ytdlp_failures, rec.ytdlp_tried_at = "bytes", 2, time.time()
    memory.store.save_site(rec.site, rec.to_dict())
    outcome["capture"] = NoMediaFoundError("nothing")
    with pytest.raises(NoMediaFoundError):
        await run(settings, memory, FakeBrowser(mse=False))
    assert memory.recall(URL).route is None
    assert memory.list() == []
