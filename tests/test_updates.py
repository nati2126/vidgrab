from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from vidgrab import updates
from vidgrab.api import create_app
from vidgrab.jobs import JobManager
from vidgrab.store import JobStore

LOCK = '''version = 1

[[package]]
name = "websockets"
version = "17.2"

[[package]]
name = "yt-dlp"
version = "{v}"
source = {{ registry = "https://pypi.org/simple" }}
'''


def test_version_compare():
    assert updates.is_newer("2026.09.01", "2026.08.19")
    assert updates.is_newer("2026.08.19.1", "2026.08.19")  # build suffix
    assert not updates.is_newer("2026.8.19", "2026.08.19")  # lock vs runtime spelling: same
    assert not updates.is_newer("2026.07.01", "2026.08.19")
    assert not updates.is_newer(None, "2026.08.19")


def test_locked_version(tmp_path):
    (tmp_path / "uv.lock").write_text(LOCK.format(v="2026.9.1"), encoding="utf-8")
    assert updates.locked_version(tmp_path / "uv.lock") == "2026.9.1"
    assert updates.locked_version(tmp_path / "missing.lock") is None


def _project(tmp_path: Path, locked: str) -> Path:
    (tmp_path / "uv.lock").write_text(LOCK.format(v=locked), encoding="utf-8")
    return tmp_path


async def test_check_reports_available_and_errors(tmp_path, monkeypatch):
    monkeypatch.setattr(updates, "running_version", lambda: "2026.08.19")
    seen = []
    c = updates.UpdateChecker(on_change=lambda st: seen.append(st.checking), fetch=lambda: "2099.01.01",
                              project_dir=_project(tmp_path, "2026.8.19"))
    st = await c.check()
    assert st.available and st.latest == "2099.01.01" and st.error is None
    assert seen[0] is True and seen[-1] is False  # UI sees "checking…" then the result

    def offline():
        raise OSError("no network")

    c2 = updates.UpdateChecker(fetch=offline, project_dir=tmp_path)
    st2 = await c2.check()
    assert not st2.available and "no network" in st2.error


async def test_apply_bumps_lock_and_needs_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(updates, "running_version", lambda: "2026.08.19")
    project = _project(tmp_path, "2026.8.19")
    calls = []

    def fake_uv_lock(args, cwd, **kw):  # what `uv lock --upgrade-package yt-dlp` does to the lock
        calls.append(args)
        (Path(cwd) / "uv.lock").write_text(LOCK.format(v="2099.1.1"), encoding="utf-8")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(updates.shutil, "which", lambda name: "C:/bin/uv.exe")
    monkeypatch.setattr(updates.subprocess, "run", fake_uv_lock)
    c = updates.UpdateChecker(fetch=lambda: "2099.01.01", project_dir=project)
    await c.check()
    st = await c.apply()
    assert calls == [["C:/bin/uv.exe", "lock", "--upgrade-package", "yt-dlp"]]
    d = st.to_dict()
    assert d["pending"] == "2099.1.1" and d["restart_needed"] and not d["available"]

    # A restarted checker that hasn't restarted yet still knows an install is pending.
    again = updates.UpdateChecker(fetch=lambda: "2099.01.01", project_dir=project)
    assert again.state.to_dict()["restart_needed"]


async def test_apply_without_uv_explains(tmp_path, monkeypatch):
    monkeypatch.setattr(updates.shutil, "which", lambda name: None)
    c = updates.UpdateChecker(fetch=lambda: "2099.01.01", project_dir=_project(tmp_path, "2026.8.19"))
    with pytest.raises(RuntimeError, match="uv lock --upgrade-package yt-dlp"):
        await c.apply()


def test_restart_helper_waits_for_us_then_syncs_and_relaunches(tmp_path):
    cmd = updates.restart_command(4242, tmp_path)
    code = cmd[-1]
    compile(code, "<restart helper>", "exec")  # it's valid Python
    assert "OpenProcess(0x00100000, False, 4242)" in code and "WaitForSingleObject" in code
    assert code.index("WaitForSingleObject") < code.index("'sync'") < code.index("vidgrab-tray.exe")
    assert "import vidgrab" not in code  # stdlib only: holds no package files uv must replace


def test_update_and_restart_endpoints(settings, monkeypatch):
    from tests.test_jobs import FakeBrowser, make_runner

    restarted = []
    store = JobStore(settings.db_path)
    m = JobManager(settings, store, FakeBrowser(), runner=make_runner(settings, {}))
    with TestClient(create_app(settings, manager=m), base_url="http://127.0.0.1") as client:
        assert client.get("/api/updates").json()["can_restart"] is False
        client.app.state.updates._fetch = lambda: "2099.01.01"
        st = client.post("/api/updates/check").json()
        assert st["available"] and st["latest"] == "2099.01.01"
        monkeypatch.setattr(updates.shutil, "which", lambda name: None)
        r = client.post("/api/updates/apply")
        assert r.status_code == 409 and "uv lock" in r.json()["detail"]
        assert client.post("/api/restart").status_code == 409  # not in tray mode
    store.close()

    store = JobStore(settings.db_path)
    m = JobManager(settings, store, FakeBrowser(), runner=make_runner(settings, {}))
    app = create_app(settings, manager=m, on_restart=lambda: restarted.append(True))
    with TestClient(app, base_url="http://127.0.0.1") as client:
        assert client.get("/api/updates").json()["can_restart"] is True
        assert client.post("/api/restart").status_code == 202
        import time

        for _ in range(40):
            if restarted:
                break
            time.sleep(0.05)
    assert restarted == [True]
    store.close()


def test_restart_helper_starts_quietly_unless_asked_to_show_the_window(tmp_path):
    assert "'--background'" in updates.restart_command(1, tmp_path)[-1]
    assert "--background" not in updates.restart_command(1, tmp_path, background=False)[-1]


def test_a_changed_lock_asks_for_one_sync(tmp_path, monkeypatch):
    project, data = tmp_path / "proj", tmp_path / "data"
    (project / ".venv").mkdir(parents=True)
    data.mkdir()
    (project / "uv.lock").write_text(LOCK.format(v="2026.01.01"))
    monkeypatch.setattr(updates.sys, "prefix", str(project / ".venv"))
    monkeypatch.setattr(updates.shutil, "which", lambda name: "uv")

    assert updates.lock_changed(data, project) is False  # first start: just installed
    assert updates.lock_changed(data, project) is False
    (project / "uv.lock").write_text(LOCK.format(v="2026.02.02"))  # a git pull
    assert updates.lock_changed(data, project) is True
    assert updates.lock_changed(data, project) is False  # once, even if that sync failed

    (project / "uv.lock").write_text(LOCK.format(v="2026.03.03"))  # an in-app update...
    updates.mark_synced(data, project)  # ...whose restart syncs it
    assert updates.lock_changed(data, project) is False


def test_lock_check_is_off_outside_a_uv_checkout(tmp_path, monkeypatch):
    (tmp_path / "uv.lock").write_text("x")
    monkeypatch.setattr(updates.sys, "prefix", str(tmp_path / "elsewhere"))
    assert updates.lock_changed(tmp_path, tmp_path) is False


def test_app_icon_and_manifest_are_served(settings):
    from tests.test_jobs import FakeBrowser, make_runner

    store = JobStore(settings.db_path)
    m = JobManager(settings, store, FakeBrowser(), runner=make_runner(settings, {}))
    with TestClient(create_app(settings, manager=m), base_url="http://127.0.0.1") as client:
        man = client.get("/manifest.webmanifest").json()
        assert man["display"] == "standalone"
        for i in man["icons"]:
            r = client.get(i["src"])
            assert r.status_code == 200 and r.content.startswith(b"\x89PNG")
        assert client.get("/icon.svg").text.startswith("<svg")
        assert client.get("/icon-999.png").status_code == 404
    store.close()
