"""Open a folder (optionally with a file selected) and bring it to the front.

On Windows, a window opened by a background process, which is what the vidgrab
server is, doesn't get focus: focus-stealing protection parks it on the taskbar.
So after asking Explorer to open the folder we find that Explorer window and
raise it ourselves.
"""

from __future__ import annotations

import logging
import subprocess
import sys
import threading
import time
from pathlib import Path

log = logging.getLogger("vidgrab.reveal")


def reveal(path: Path, *, select: bool = True, wait: bool = False) -> None:
    """Show `path` in the file manager: its folder with it selected (`select`),
    or the folder itself. Returns at once unless `wait` (raising happens in the
    background, it can take a moment for Explorer to create the window)."""
    path = Path(path)
    if sys.platform == "win32":
        work = threading.Thread(target=_reveal_windows, args=(path, select), daemon=True, name="vidgrab-reveal")
        work.start()
        if wait:
            work.join()
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(path)] if select else ["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path.parent if select else path)])


# ---- Windows ------------------------------------------------------------------------

def _user32():
    import ctypes
    from ctypes import wintypes

    u = ctypes.WinDLL("user32", use_last_error=True)
    HWND = wintypes.HWND
    u.EnumWindows.argtypes = [ctypes.WINFUNCTYPE(wintypes.BOOL, HWND, wintypes.LPARAM), wintypes.LPARAM]
    u.GetClassNameW.argtypes = [HWND, wintypes.LPWSTR, ctypes.c_int]
    u.GetWindowTextW.argtypes = [HWND, wintypes.LPWSTR, ctypes.c_int]
    u.IsWindowVisible.argtypes = [HWND]
    u.IsIconic.argtypes = [HWND]
    u.ShowWindow.argtypes = [HWND, ctypes.c_int]
    u.GetForegroundWindow.restype = HWND
    u.GetWindowThreadProcessId.argtypes = [HWND, ctypes.POINTER(wintypes.DWORD)]
    u.GetWindowThreadProcessId.restype = wintypes.DWORD
    u.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    u.BringWindowToTop.argtypes = [HWND]
    u.SetForegroundWindow.argtypes = [HWND]
    u.keybd_event.argtypes = [wintypes.BYTE, wintypes.BYTE, wintypes.DWORD, ctypes.c_void_p]
    return u


def _explorer_windows(u) -> list[int]:
    """Visible File Explorer windows, front to back."""
    import ctypes
    from ctypes import wintypes

    found: list[int] = []
    buf = ctypes.create_unicode_buffer(64)

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def each(hwnd, _):
        if u.IsWindowVisible(hwnd) and u.GetClassNameW(hwnd, buf, 64) and buf.value == "CabinetWClass":
            found.append(hwnd)
        return True

    u.EnumWindows(each, 0)
    return found


def _title(u, hwnd: int) -> str:
    import ctypes

    buf = ctypes.create_unicode_buffer(512)
    u.GetWindowTextW(hwnd, buf, 512)
    return buf.value


def _find_window(u, folder: Path, before: set[int], timeout: float = 6.0) -> int | None:
    """The Explorer window showing `folder`: a newly created one, or an existing
    one Explorer reused (matched by its title: folder name, or full path when
    "Display the full path in the title bar" is on)."""
    names = {folder.name.lower(), str(folder).lower().rstrip("\\")}
    start = time.monotonic()
    while time.monotonic() - start < timeout:
        windows = _explorer_windows(u)
        new = [h for h in windows if h not in before]
        if new:
            return new[0]
        if time.monotonic() - start > 0.8:  # Explorer reused a window instead of opening one
            for h in windows:
                if _title(u, h).lower().rstrip("\\") in names:
                    return h
        time.sleep(0.1)
    return None


def bring_to_front(hwnd: int) -> bool:
    """Raise `hwnd` above the window the user is in. Returns True on success."""
    import ctypes

    u = _user32()
    kernel32 = ctypes.WinDLL("kernel32")
    u.ShowWindow(hwnd, 9 if u.IsIconic(hwnd) else 5)  # SW_RESTORE / SW_SHOW

    # Windows lets the foreground thread hand focus to any window. Briefly
    # sharing its input state lets us do the same, on the user's behalf.
    fg = u.GetForegroundWindow()
    fg_thread = u.GetWindowThreadProcessId(fg, None) if fg else 0
    me = kernel32.GetCurrentThreadId()
    attached = bool(fg_thread and fg_thread != me and u.AttachThreadInput(me, fg_thread, True))
    try:
        u.BringWindowToTop(hwnd)
        u.SetForegroundWindow(hwnd)
    finally:
        if attached:
            u.AttachThreadInput(me, fg_thread, False)
    if u.GetForegroundWindow() == hwnd:
        return True

    # Fallback: a synthetic Alt tap counts as user input and lifts the lock.
    u.keybd_event(0x12, 0, 0, None)  # VK_MENU down
    u.keybd_event(0x12, 0, 2, None)  # VK_MENU up (KEYEVENTF_KEYUP)
    u.SetForegroundWindow(hwnd)
    return u.GetForegroundWindow() == hwnd


def _reveal_windows(path: Path, select: bool) -> None:
    try:
        u = _user32()
        before = set(_explorer_windows(u))
        # "/select," and the path must be separate arguments: as one quoted
        # argument, Explorer can't parse a path with spaces and opens Documents.
        args = ["explorer", "/select,", str(path)] if select else ["explorer", str(path)]
        subprocess.Popen(args)
        folder = path.parent if select else path
        hwnd = _find_window(u, folder, before)
        if hwnd is None:
            log.info("Explorer window for %s not found; left as Windows placed it", folder)
        elif not bring_to_front(hwnd):
            log.info("Windows refused to bring the Explorer window to the front")
    except Exception:
        log.exception("Revealing %s failed", path)
