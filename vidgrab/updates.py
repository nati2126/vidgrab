"""yt-dlp update notifications (notify-only: nothing installs until the user clicks).

Checking is one ~7 KB request to GitHub a day. "Update" only bumps yt-dlp in
uv.lock; the new version is installed by a `uv sync` once vidgrab has exited
(see `restart_command`), so running downloads never see files change under
them, and the update isn't undone by the next sync.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from dataclasses import asdict, dataclass
from importlib import metadata
from pathlib import Path

log = logging.getLogger("vidgrab.updates")

GITHUB_LATEST = "https://api.github.com/repos/yt-dlp/yt-dlp/releases/latest"
PYPI_JSON = "https://pypi.org/pypi/yt-dlp/json"
CHECK_EVERY = 24 * 60 * 60
FIRST_CHECK_AFTER = 120  # let startup (and any resumed downloads) settle first
PROJECT_DIR = Path(__file__).resolve().parent.parent
_NO_WINDOW = {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}


# ---- uv: on PATH in a checkout, next to vidgrab in an installed copy ----------------

def is_installed_copy(project_dir: Path = PROJECT_DIR) -> bool:
    """Installed by vidgrab's setup program, which puts uv.exe in the app folder."""
    return (project_dir / "uv.exe").is_file()


def uv_exe(project_dir: Path = PROJECT_DIR) -> str | None:
    if is_installed_copy(project_dir):
        return str(project_dir / "uv.exe")
    return shutil.which("uv")


def uv_env(project_dir: Path = PROJECT_DIR) -> dict[str, str]:
    """An installed copy keeps uv's Python and cache inside the app folder, so
    uninstalling removes them (the setup program uses the same settings)."""
    if not is_installed_copy(project_dir):
        return {}
    return {
        "UV_CACHE_DIR": str(project_dir / ".uv-cache"),
        "UV_PYTHON_INSTALL_DIR": str(project_dir / ".python"),
        "UV_PYTHON_PREFERENCE": "only-managed",
        "UV_PYTHON": "3.11",  # what vidgrab is tested on (setup.cmd says the same)
    }


def sync_args(project_dir: Path = PROJECT_DIR) -> list[str]:
    # An installed copy has no use for the test tools.
    return ["sync", "--quiet", "--no-dev"] if is_installed_copy(project_dir) else ["sync", "--quiet"]


def parse_version(v: str) -> tuple[int, ...]:
    """yt-dlp versions are dates, sometimes with a build suffix: 2026.08.19(.1)."""
    return tuple(int(x) for x in re.findall(r"\d+", v.lstrip("v")))


def is_newer(latest: str | None, current: str | None) -> bool:
    if not latest or not current:
        return False
    try:
        return parse_version(latest) > parse_version(current)
    except ValueError:
        return False


def running_version() -> str:
    import yt_dlp.version

    return yt_dlp.version.__version__


def installed_version() -> str | None:
    """What's on disk (differs from running_version() after an update, until restart)."""
    try:
        return metadata.version("yt-dlp")
    except metadata.PackageNotFoundError:
        return None


def locked_version(lock: Path = PROJECT_DIR / "uv.lock") -> str | None:
    """The yt-dlp version the next `uv sync` will install."""
    try:
        text = lock.read_text(encoding="utf-8")
    except OSError:
        return None
    m = re.search(r'\[\[package\]\]\s*name = "yt-dlp"\s*version = "([^"]+)"', text)
    return m.group(1) if m else None


def fetch_latest(timeout: float = 15) -> str:
    """Latest yt-dlp release: GitHub first (tiny response), PyPI as fallback."""
    headers = {"User-Agent": "vidgrab-update-check", "Accept": "application/vnd.github+json"}
    try:
        with urllib.request.urlopen(urllib.request.Request(GITHUB_LATEST, headers=headers), timeout=timeout) as r:
            return json.load(r)["tag_name"]
    except Exception as e:
        log.info("GitHub release check failed (%s); trying PyPI", e)
    with urllib.request.urlopen(urllib.request.Request(PYPI_JSON, headers={"User-Agent": "vidgrab"}), timeout=timeout) as r:
        return json.load(r)["info"]["version"]


@dataclass
class UpdateState:
    running: str
    latest: str | None = None
    pending: str | None = None  # bumped in uv.lock, installs on next restart
    checked_at: float | None = None
    checking: bool = False
    applying: bool = False
    error: str | None = None

    @property
    def available(self) -> bool:
        return is_newer(self.latest, self.pending or self.running)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["available"] = self.available
        d["restart_needed"] = is_newer(self.pending, self.running)
        return d


class UpdateChecker:
    def __init__(self, on_change=None, *, fetch=fetch_latest, project_dir: Path = PROJECT_DIR) -> None:
        self._fetch = fetch
        self._project = project_dir
        self._on_change = on_change or (lambda state: None)
        locked = locked_version(project_dir / "uv.lock")
        self.state = UpdateState(running=running_version(),
                                 pending=locked if is_newer(locked, running_version()) else None)
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        self._task = asyncio.ensure_future(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    async def _loop(self) -> None:
        await asyncio.sleep(FIRST_CHECK_AFTER)
        while True:
            await self.check()
            await asyncio.sleep(CHECK_EVERY)

    def _changed(self) -> None:
        self._on_change(self.state)

    async def check(self) -> UpdateState:
        self.state.checking = True
        self._changed()
        try:
            self.state.latest = await asyncio.to_thread(self._fetch)
            self.state.error = None
            log.info("yt-dlp latest %s, running %s", self.state.latest, self.state.running)
        except Exception as e:
            self.state.error = f"Couldn't check for updates: {e}"
            log.info("Update check failed: %s", e)
        finally:
            self.state.checked_at = time.time()
            self.state.checking = False
            self._changed()
        return self.state

    async def apply(self) -> UpdateState:
        """Bump yt-dlp in uv.lock. Installs on the next start's `uv sync`."""
        uv = uv_exe(self._project)
        if not uv or not (self._project / "uv.lock").exists():
            raise RuntimeError(
                "Automatic updating needs uv and this project's uv.lock. "
                "Update manually with: uv lock --upgrade-package yt-dlp && uv sync"
            )
        self.state.applying = True
        self._changed()
        try:
            proc = await asyncio.to_thread(
                subprocess.run,
                [uv, "lock", "--upgrade-package", "yt-dlp"],
                cwd=self._project, capture_output=True, text=True, timeout=300, **_NO_WINDOW,
                env={**os.environ, **uv_env(self._project)},
            )
            if proc.returncode != 0:
                raise RuntimeError(f"uv lock failed: {(proc.stderr or proc.stdout).strip()[-500:]}")
            self.state.pending = locked_version(self._project / "uv.lock")
            self.state.error = None
            log.info("yt-dlp %s locked; installs on restart", self.state.pending)
        except Exception as e:
            self.state.error = str(e)
            raise
        finally:
            self.state.applying = False
            self._changed()
        return self.state


def restart_command(pid: int, project_dir: Path = PROJECT_DIR, *, background: bool = True) -> list[str]:
    """A detached helper that waits for process `pid` (this vidgrab) to exit,
    installs what uv.lock says (`uv sync`; vidgrab's files are no longer in
    use by then), and starts the tray app again: quietly (`background`) when
    the UI is already open and reconnects by itself, else opening its window.
    Uses only the standard library, so it never holds a package file uv needs
    to replace."""
    tray = project_dir / ".venv" / "Scripts" / "vidgrab-tray.exe"
    launch = [str(tray), "--background"] if background else [str(tray)]
    uv = uv_exe(project_dir) or "uv"
    code = (
        "import ctypes, os, subprocess, time\n"
        f"h = ctypes.windll.kernel32.OpenProcess(0x00100000, False, {pid})\n"  # SYNCHRONIZE
        "if h: ctypes.windll.kernel32.WaitForSingleObject(h, 120000)\n"
        "time.sleep(1)\n"
        f"subprocess.run([{uv!r}, *{sync_args(project_dir)!r}], cwd={str(project_dir)!r}, creationflags=0x08000000,"
        f" env={{**os.environ, **{uv_env(project_dir)!r}}})\n"
        f"subprocess.Popen({launch!r}, cwd={str(project_dir)!r})\n"
    )
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    return [str(pythonw if pythonw.exists() else sys.executable), "-c", code]


def spawn_restart(project_dir: Path = PROJECT_DIR, *, background: bool = True) -> None:
    import os

    flags = subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    subprocess.Popen(restart_command(os.getpid(), project_dir, background=background),
                     cwd=project_dir, creationflags=flags, close_fds=True)


def lock_changed(data_dir: Path, project_dir: Path = PROJECT_DIR) -> bool:
    """True once after uv.lock changes (a `git pull`, an update), meaning the
    installed packages may not match it and a `uv sync` is due. Remembers the
    lock it last saw, so a failed sync never turns into a restart loop. Only
    for a uv-managed checkout running from its own .venv."""
    lock = project_dir / "uv.lock"
    venv = (project_dir / ".venv").resolve()
    if not lock.exists() or Path(sys.prefix).resolve() != venv or not uv_exe(project_dir):
        return False
    stamp = data_dir / "synced-lock"
    seen = stamp.read_text().strip() if stamp.exists() else None
    digest = mark_synced(data_dir, project_dir)
    # No stamp yet: whoever installed vidgrab just ran `uv sync`.
    return seen is not None and seen != digest


def mark_synced(data_dir: Path, project_dir: Path = PROJECT_DIR) -> str:
    """Record uv.lock as installed (call before a restart that runs `uv sync`)."""
    import hashlib

    lock = project_dir / "uv.lock"
    digest = hashlib.sha256(lock.read_bytes()).hexdigest() if lock.exists() else ""
    (data_dir / "synced-lock").write_text(digest)
    return digest
