"""System-tray app: runs the server in the background, notifies when downloads
finish, and can start itself with Windows. Launched by `vidgrab-tray.exe`
(no console window) or `vidgrab tray`."""

from __future__ import annotations

import asyncio
import logging
import sys
import threading
from pathlib import Path

from .config import Settings
from .models import Job, JobStatus

log = logging.getLogger("vidgrab.tray")

APP_NAME = "vidgrab"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
NOTIFY_BATCH_SECONDS = 2.0  # a finished playlist becomes one notification, not fifty


def make_icon(size: int = 64):
    """The tray icon: vidgrab's icon (a download arrow on a blue tile)."""
    from .icon import draw

    return draw(size)


# ---- start with Windows ------------------------------------------------------

def launch_command() -> str:
    """How Windows should start vidgrab at login: the console-less launcher if
    it exists, else pythonw running this module. Quietly, into the tray,
    without opening its window."""
    scripts = Path(sys.executable).parent
    exe = scripts / "vidgrab-tray.exe"
    if exe.exists():
        return f'"{exe}" --background'
    pythonw = scripts / "pythonw.exe"
    return f'"{pythonw if pythonw.exists() else sys.executable}" -m vidgrab tray --background'


def autostart_enabled(name: str = APP_NAME) -> bool:
    return _autostart_command(name) is not None


def _autostart_command(name: str = APP_NAME) -> str | None:
    if sys.platform != "win32":
        return None
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            return str(winreg.QueryValueEx(key, name)[0])
    except FileNotFoundError:
        return None


def set_autostart(enabled: bool, name: str = APP_NAME, command: str | None = None) -> None:
    if sys.platform != "win32":
        raise OSError("Start with Windows is only available on Windows")
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, command or launch_command())
        else:
            try:
                winreg.DeleteValue(key, name)
            except FileNotFoundError:
                pass


# ---- notifications -------------------------------------------------------------

def summarize(jobs: list[Job]) -> tuple[str, str] | None:
    """(title, message) for a batch of finished jobs, or None if nothing is worth saying."""
    done = [j for j in jobs if j.status is JobStatus.DONE and j.method not in ("playlist", "already downloaded")]
    failed = [j for j in jobs if j.status in (JobStatus.FAILED, JobStatus.DRM)]
    if not done and not failed:
        return None
    name = lambda j: (j.title or j.url)[:80]  # noqa: E731
    if len(done) == 1 and not failed:
        return "Download finished", name(done[0])
    if len(failed) == 1 and not done:
        reason = (failed[0].error or "").split(". ")[0][:120]
        return "Download failed", f"{name(failed[0])}\n{reason}"
    parts = []
    if done:
        parts.append(f"{len(done)} finished")
    if failed:
        parts.append(f"{len(failed)} failed")
    return "Downloads", ", ".join(parts)


class Notifier:
    """Collects finished jobs for a moment, then shows one notification."""

    def __init__(self, show) -> None:
        self._show = show
        self._pending: list[Job] = []
        self._timer: threading.Timer | None = None
        self._lock = threading.Lock()

    def __call__(self, job: Job) -> None:
        with self._lock:
            self._pending.append(job)
            if self._timer is None:
                self._timer = threading.Timer(NOTIFY_BATCH_SECONDS, self._flush)
                self._timer.daemon = True
                self._timer.start()

    def _flush(self) -> None:
        with self._lock:
            jobs, self._pending, self._timer = self._pending, [], None
        if msg := summarize(jobs):
            try:
                self._show(msg[1], msg[0])
            except Exception as e:  # a missed notification must never break anything
                log.warning("Notification failed: %s", e)


# ---- server in a background thread --------------------------------------------

class ServerThread(threading.Thread):
    def __init__(self, settings: Settings, on_finished=None, on_restart=None) -> None:
        super().__init__(name="vidgrab-server", daemon=True)
        import uvicorn

        from .api import create_app

        app = create_app(settings, on_finished=on_finished, on_restart=on_restart)
        self.server = uvicorn.Server(
            uvicorn.Config(app, host=settings.host, port=settings.port, log_config=None, access_log=False)
        )
        self.error: BaseException | None = None

    def run(self) -> None:
        try:
            # Not server.run(): that may install a selector loop on Windows,
            # which can't start the browser. asyncio.run gives the Proactor loop.
            asyncio.run(self.server.serve())
        except BaseException as e:  # surfaced to the tray so it can say why
            self.error = e
            log.exception("Server stopped with an error")

    @property
    def started(self) -> bool:
        return self.server.started

    def stop(self, timeout: float = 15) -> None:
        self.server.should_exit = True
        self.join(timeout)


# ---- the tray icon ---------------------------------------------------------------

def build_menu(open_ui, open_folder, toggle_autostart, quit_app):
    import pystray

    return pystray.Menu(
        pystray.MenuItem("Open vidgrab", open_ui, default=True),
        pystray.MenuItem("Open downloads folder", open_folder),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(
            "Start with Windows",
            toggle_autostart,
            checked=lambda _item: autostart_enabled(),
            visible=sys.platform == "win32",
        ),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Quit", quit_app),
    )


def run(settings: Settings, background: bool = False) -> int:
    """Start vidgrab in the tray and open its window (not when `background`:
    starting with Windows). If it's already running, just show the window."""
    import time

    import pystray

    from . import updates
    from .cli import _server_url
    from .desktop import ensure_shortcuts_once, open_app
    from .reveal import reveal

    url = f"http://127.0.0.1:{settings.port}"
    if _server_url(settings):
        # Already running (tray or `vidgrab serve`): just bring up the UI.
        if not background:
            open_app(url)
        return 0

    if updates.lock_changed(settings.data_dir):
        # uv.lock changed since the last start (a `git pull`): install it
        # first. The helper waits for us to exit, syncs, and starts us again.
        log.info("uv.lock changed; syncing packages before starting")
        updates.spawn_restart(background=background)
        return 0
    if autostart_enabled() and "--background" not in _autostart_command():
        set_autostart(True)  # an older entry opened the window at every login

    icon = pystray.Icon(APP_NAME, make_icon(), "vidgrab")
    notifier = Notifier(lambda message, title: icon.notify(message, title))

    def restart() -> None:
        # Helper waits for us to exit, runs `uv sync` (installs the new
        # yt-dlp), and starts the tray again.
        updates.mark_synced(settings.data_dir)
        updates.spawn_restart()
        icon.visible = False
        icon.stop()  # run() then stops the server and the process exits

    server = ServerThread(settings, on_finished=notifier, on_restart=restart)
    server.start()
    for _ in range(200):
        if server.started or not server.is_alive():
            break
        time.sleep(0.05)
    if not server.started:
        log.error("Server failed to start: %s", server.error)
        return 1

    def open_ui(_icon=None, _item=None) -> None:
        open_app(url)

    def open_folder(_icon=None, _item=None) -> None:
        settings.download_dir.mkdir(parents=True, exist_ok=True)
        reveal(settings.download_dir, select=False)

    def toggle_autostart(_icon, _item) -> None:
        try:
            set_autostart(not autostart_enabled())
        except OSError as e:
            icon.notify(str(e), "vidgrab")

    def quit_app(_icon, _item) -> None:
        icon.visible = False
        server.stop()
        icon.stop()

    icon.menu = build_menu(open_ui, open_folder, toggle_autostart, quit_app)

    def on_ready(ic) -> None:
        ic.visible = True
        if not background:
            open_app(url)

    ensure_shortcuts_once(settings.data_dir)
    log.info("Tray started; UI at %s", url)
    icon.run(setup=on_ready)
    if server.is_alive():
        server.stop()
    return 0


def main() -> int:
    """Entry point for the console-less `vidgrab-tray.exe`."""
    from .cli import setup_logging

    settings = Settings.from_env()
    settings.ensure_dirs()
    setup_logging(settings)
    return run(settings, background="--background" in sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main())
