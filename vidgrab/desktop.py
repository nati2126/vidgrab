"""Making vidgrab feel like an installed app on Windows: its UI opens in its own
window (Chrome or Edge in app mode: no tabs, no address bar), an already open
window is brought back instead of opening another, and Desktop / Start menu
shortcuts with vidgrab's icon start it."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path

log = logging.getLogger("vidgrab.desktop")

APP_TITLE = "vidgrab"
SHORTCUT_NAME = "vidgrab.lnk"
WINDOW_SIZE = (1120, 820)


# ---- the app window ---------------------------------------------------------------

def app_browser() -> Path | None:
    """Chrome, else Edge (on every Windows 10/11 PC): both have an app mode."""
    if sys.platform != "win32":
        return None
    pf, pf86, local = (os.environ.get(k, "") for k in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"))
    for base, rel in (
        (pf, "Google/Chrome/Application/chrome.exe"),
        (pf86, "Google/Chrome/Application/chrome.exe"),
        (local, "Google/Chrome/Application/chrome.exe"),
        (pf86, "Microsoft/Edge/Application/msedge.exe"),
        (pf, "Microsoft/Edge/Application/msedge.exe"),
    ):
        if base and (p := Path(base) / rel).is_file():
            return p
    return None


def is_app_window_title(title: str) -> bool:
    """The page sets its title to "vidgrab", or "45% · 2 active · vidgrab"
    while working. An app window shows just that; a browser tab adds
    " - Google Chrome" and isn't ours to grab."""
    return title == APP_TITLE or title.endswith(" · " + APP_TITLE)


def find_app_window() -> int | None:
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    from .reveal import _title, _user32

    u = _user32()
    found: list[int] = []
    buf = ctypes.create_unicode_buffer(64)

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def each(hwnd, _):
        if (u.IsWindowVisible(hwnd) and u.GetClassNameW(hwnd, buf, 64) and buf.value == "Chrome_WidgetWin_1"
                and is_app_window_title(_title(u, hwnd))):
            found.append(hwnd)
        return True

    u.EnumWindows(each, 0)
    return found[0] if found else None


def open_app(url: str) -> None:
    """Show vidgrab's window: raise the open one, else open a new app window,
    else fall back to a tab in the default browser."""
    try:
        hwnd = find_app_window()
        if hwnd:
            from .reveal import bring_to_front

            bring_to_front(hwnd)
            return
        exe = app_browser()
        if exe:
            w, h = WINDOW_SIZE
            subprocess.Popen([str(exe), f"--app={url}", f"--window-size={w},{h}"], close_fds=True)
            return
    except Exception:
        log.exception("Couldn't open vidgrab's app window; using the default browser")
    from .api import open_in_browser

    open_in_browser(url)


# ---- shortcuts --------------------------------------------------------------------

def _known_folder(name: str) -> Path:
    """Desktop / Programs as Windows has them (the Desktop may live in OneDrive)."""
    out = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", f"[Environment]::GetFolderPath('{name}')"],
        capture_output=True, text=True, timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    path = out.stdout.strip()
    if out.returncode != 0 or not path:
        raise OSError(f"Couldn't find the {name} folder: {out.stderr.strip()}")
    return Path(path)


def shortcut_paths() -> list[Path]:
    return [_known_folder("Desktop") / SHORTCUT_NAME, _known_folder("Programs") / SHORTCUT_NAME]


def _ps_quote(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def write_shortcut(link: Path, target: str, args: str, icon: Path, workdir: Path) -> None:
    script = (
        "$s = (New-Object -ComObject WScript.Shell).CreateShortcut(" + _ps_quote(str(link)) + ");"
        f"$s.TargetPath = {_ps_quote(target)};"
        f"$s.Arguments = {_ps_quote(args)};"
        f"$s.WorkingDirectory = {_ps_quote(str(workdir))};"
        f"$s.IconLocation = {_ps_quote(str(icon) + ',0')};"
        "$s.Description = 'Download videos from any page';"
        "$s.Save()"
    )
    link.parent.mkdir(parents=True, exist_ok=True)
    out = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, text=True, timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if out.returncode != 0:
        raise OSError(f"Couldn't create {link}: {out.stderr.strip()}")


def launcher() -> tuple[str, str]:
    """What a shortcut runs: the console-less tray launcher, else pythonw."""
    scripts = Path(sys.executable).parent
    exe = scripts / "vidgrab-tray.exe"
    if exe.exists():
        return str(exe), ""
    pythonw = scripts / "pythonw.exe"
    return str(pythonw if pythonw.exists() else sys.executable), "-m vidgrab tray"


def install_shortcuts(data_dir: Path, links: list[Path] | None = None) -> list[Path]:
    """Desktop and Start menu shortcuts to vidgrab, with its icon."""
    if sys.platform != "win32":
        raise OSError("Shortcuts are only made on Windows")
    from .icon import save_ico

    icon = save_ico(data_dir / "vidgrab.ico")
    target, args = launcher()
    workdir = Path(__file__).resolve().parent.parent
    made = []
    for link in links or shortcut_paths():
        write_shortcut(link, target, args, icon, workdir)
        made.append(link)
    return made


def remove_shortcuts(links: list[Path] | None = None) -> list[Path]:
    removed = []
    for link in links or shortcut_paths():
        if link.exists():
            link.unlink()
            removed.append(link)
    return removed


def ensure_shortcuts_once(data_dir: Path) -> None:
    """Make the shortcuts the first time vidgrab runs. Only once: if the
    user deletes one later, it stays deleted. An installed copy leaves them
    to its setup program (which asked the user, and removes them on uninstall)."""
    from .updates import is_installed_copy

    marker = data_dir / "shortcuts-made"
    if sys.platform != "win32" or marker.exists() or is_installed_copy():
        return
    try:
        made = install_shortcuts(data_dir)
        log.info("Made shortcuts: %s", ", ".join(map(str, made)))
    except Exception:
        log.exception("Couldn't make shortcuts")
    marker.write_text("1")


# ---- small things the UI asks the PC to do --------------------------------------------

_picking = __import__("threading").Lock()


def pick_folder(start: str | None = None) -> str | None:
    """Windows' "choose a folder" dialog, in front of everything. Blocks until
    it closes; returns the folder, or None if cancelled (or one is already open)."""
    if not _picking.acquire(blocking=False):
        return None
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        root.update()
        try:
            path = filedialog.askdirectory(parent=root, initialdir=start or str(Path.home()),
                                           title="Choose where vidgrab saves videos", mustexist=False)
        finally:
            root.destroy()
        return str(Path(path)) if path else None
    finally:
        _picking.release()


def open_file(path: Path) -> None:
    """Open a downloaded file in its default app (the video player)."""
    if sys.platform == "win32":
        import ctypes

        # We're a background process; let the player we start take the foreground.
        ctypes.windll.user32.AllowSetForegroundWindow(-1)  # ASFW_ANY
        os.startfile(path)  # noqa: S606
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])
