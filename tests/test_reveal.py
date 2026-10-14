import sys
from pathlib import Path

import pytest

from vidgrab import reveal as r

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows Explorer")


def test_explorer_gets_select_and_path_as_separate_args(monkeypatch):
    # As one quoted argument ("/select,C:\a b.mp4") Explorer can't parse a path
    # with spaces and silently opens Documents instead.
    launched, raised = [], []
    monkeypatch.setattr(r.subprocess, "Popen", lambda args: launched.append(args))
    monkeypatch.setattr(r, "_explorer_windows", lambda u: [])
    monkeypatch.setattr(r, "_find_window", lambda u, folder, before: 4242)
    monkeypatch.setattr(r, "bring_to_front", lambda hwnd: raised.append(hwnd) or True)
    target = Path(r"C:\Videos\vidgrab\La travestie (1988) [41e38123].mp4")

    r.reveal(target, wait=True)
    r.reveal(target.parent, select=False, wait=True)

    assert launched == [["explorer", "/select,", str(target)], ["explorer", str(target.parent)]]
    assert raised == [4242, 4242]  # and the window is brought to the front each time
