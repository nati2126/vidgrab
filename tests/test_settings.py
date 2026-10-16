"""Settings saved from the UI, and the finished-download conveniences:
thumbnails, playing a file, and noticing a file that's gone."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

from vidgrab import config
from vidgrab.api import create_app
from vidgrab.config import Settings, load_prefs, save_prefs, validate_prefs
from vidgrab.jobs import JobManager
from vidgrab.models import Job, JobStatus
from vidgrab.store import JobStore


@pytest.fixture
def client(settings):
    from tests.test_jobs import FakeBrowser, make_runner

    store = JobStore(settings.db_path)
    m = JobManager(settings, store, FakeBrowser(), runner=make_runner(settings, {}))
    with TestClient(create_app(settings, manager=m), base_url="http://127.0.0.1") as c:
        yield c
    store.close()


@pytest.fixture
def no_env(monkeypatch):
    for env in config.PREFS.values():
        monkeypatch.delenv(f"VIDGRAB_{env}", raising=False)


def test_saved_settings_are_used_at_the_next_start(tmp_path, monkeypatch, no_env):
    monkeypatch.setenv("VIDGRAB_DATA_DIR", str(tmp_path / "data"))
    save_prefs(tmp_path / "data" / "settings.json", {
        "download_dir": str(tmp_path / "Films"), "max_concurrent_jobs": 5, "subtitles": False, "adblock": False,
    })
    s = Settings.from_env()
    assert s.download_dir == tmp_path / "Films" and (tmp_path / "Films").is_dir()
    assert s.max_concurrent_jobs == 5 and s.sub_langs == "" and s.adblock is False
    assert s.embed_extras is True  # not saved: the default

    monkeypatch.setenv("VIDGRAB_MAX_JOBS", "2")  # an environment variable still wins
    assert Settings.from_env().max_concurrent_jobs == 2
    assert Settings.from_env(prefs=False).download_dir != tmp_path / "Films"


def test_bad_settings_are_refused(tmp_path):
    for bad in ({"download_dir": "relative\\path"}, {"download_dir": ""}, {"max_concurrent_jobs": 0},
                {"max_concurrent_jobs": 99}, {"max_concurrent_jobs": True}, {"adblock": "yes"}, {"nope": 1}):
        with pytest.raises(ValueError):
            validate_prefs(bad)
    p = tmp_path / "settings.json"
    p.write_text("{not json")
    assert load_prefs(p) == {}  # a broken file never stops vidgrab from starting
    p.write_text(json.dumps({"max_concurrent_jobs": 42}))
    assert load_prefs(p) == {}


def test_settings_api_saves_and_says_a_restart_is_needed(client, settings, tmp_path, no_env):
    s = client.get("/api/settings").json()
    assert s["restart_needed"] is False and s["saved"]["download_dir"] == str(settings.download_dir)

    r = client.put("/api/settings", json={"max_concurrent_jobs": 4, "subtitles": False})
    assert r.status_code == 200
    s = r.json()
    assert s["saved"]["max_concurrent_jobs"] == 4 and s["saved"]["subtitles"] is False
    assert s["max_concurrent_jobs"] == settings.max_concurrent_jobs  # in effect: unchanged until restart
    assert s["restart_needed"] is True
    assert json.loads(settings.prefs_path.read_text())["max_concurrent_jobs"] == 4

    r = client.put("/api/settings", json={"download_dir": "not/absolute"})
    assert r.status_code == 400 and "full folder path" in r.json()["detail"]


def test_settings_set_by_environment_are_locked(client, settings, monkeypatch):
    monkeypatch.setenv("VIDGRAB_ADBLOCK", "0")
    assert "adblock" in client.get("/api/settings").json()["locked"]
    client.put("/api/settings", json={"adblock": True, "subtitles": False})
    assert load_prefs(settings.prefs_path) == {"subtitles": False}  # the locked one isn't saved


def _done_job(client, path) -> Job:
    m = client.app.state.manager
    job = Job(url="https://example.com/v", status=JobStatus.DONE, title="Clip", files=[str(path)])
    m._jobs[job.id] = job
    return job


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_a_finished_video_gets_a_thumbnail_from_its_own_frames(client, settings):
    clip = settings.download_dir / "clip.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=320x180:rate=10",
                    "-t", "3", "-pix_fmt", "yuv420p", str(clip)], check=True)
    job = _done_job(client, clip)
    r = client.get(f"/api/jobs/{job.id}/thumb")
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg" and r.content[:2] == b"\xff\xd8"
    assert (settings.data_dir / "thumbs" / f"{job.id}.jpg").exists()  # kept for next time

    client.delete(f"/api/jobs/{job.id}")
    assert not (settings.data_dir / "thumbs" / f"{job.id}.jpg").exists()


def test_play_opens_the_file_and_a_deleted_one_is_noticed(client, settings, monkeypatch):
    from vidgrab import desktop

    played = []
    monkeypatch.setattr(desktop, "open_file", played.append)
    clip = settings.download_dir / "clip.mp4"
    clip.write_bytes(b"\0" * 10)
    job = _done_job(client, clip)

    assert client.post(f"/api/jobs/{job.id}/files/0/open").status_code == 204
    assert played == [clip.resolve()]
    assert job.to_dict()["missing"] is False

    clip.unlink()
    assert job.to_dict()["missing"] is True
    r = client.post(f"/api/jobs/{job.id}/files/0/open")
    assert r.status_code == 404 and "moved or deleted" in r.json()["detail"]


def test_only_media_files_are_opened(client, settings, monkeypatch):
    from vidgrab import desktop

    monkeypatch.setattr(desktop, "open_file", lambda p: pytest.fail("opened a non-media file"))
    bad = settings.download_dir / "evil.exe"
    bad.write_bytes(b"MZ")
    job = _done_job(client, bad)
    assert client.post(f"/api/jobs/{job.id}/files/0/open").status_code == 404


def test_other_websites_cant_make_changes_through_the_browser(client):
    evil = {"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"}
    for method, path in (("POST", "/api/restart"), ("POST", "/api/jobs"), ("PUT", "/api/settings"),
                         ("POST", "/api/updates/apply"), ("DELETE", "/api/jobs/x")):
        r = client.request(method, path, headers=evil, json={})
        assert r.status_code == 403, (method, path)
    assert client.post("/api/restart", headers={"Sec-Fetch-Site": "same-site"}).status_code == 403  # localhost:3000 etc.
    assert client.post("/api/restart", headers={"Origin": "null"}).status_code == 403  # sandboxed frame, file://
    assert client.post("/api/restart", headers={"Origin": "http://localhost:3000"}).status_code == 403

    # vidgrab's own page, the extension, and tools that aren't browsers still work.
    own = {"Origin": "http://127.0.0.1", "Sec-Fetch-Site": "same-origin"}
    assert client.post("/api/restart", headers=own).status_code == 409  # reached it (not in tray mode)
    ext = {"Origin": "chrome-extension://abcdefghijklmnop", "Sec-Fetch-Site": "none"}
    assert client.post("/api/restart", headers=ext).status_code == 409
    assert client.post("/api/restart").status_code == 409
    assert client.get("/api/jobs", headers=evil).status_code == 200  # reading is the browser's job (CORS) to stop
