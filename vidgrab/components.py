"""What vidgrab needs besides its Python packages, fetched when missing.

ffmpeg joins video and audio, and checks finished files. On a PC without
it, `vidgrab setup` (which the installer runs) downloads Gyan's "essentials"
build from its GitHub releases (fast, and GitHub lists each file's SHA-256),
falling back to gyan.dev, checks the checksum, and keeps ffmpeg.exe and
ffprobe.exe in vidgrab's data folder.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import time
import urllib.error
import urllib.request
import zipfile
from collections.abc import Callable
from pathlib import Path

from .config import Settings

log = logging.getLogger("vidgrab.components")

FFMPEG_RELEASE_API = "https://api.github.com/repos/GyanD/codexffmpeg/releases/latest"
FFMPEG_ZIP = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"
FFMPEG_SHA256 = FFMPEG_ZIP + ".sha256"
_UA = {"User-Agent": "vidgrab-setup"}
ATTEMPTS = 4


def _get(url: str, timeout: float = 60, headers: dict | None = None):
    return urllib.request.urlopen(urllib.request.Request(url, headers={**_UA, **(headers or {})}), timeout=timeout)  # noqa: S310


def ffmpeg_source() -> tuple[str, str]:
    """(zip URL, its SHA-256): the GitHub release if it answers, else gyan.dev."""
    try:
        with _get(FFMPEG_RELEASE_API, timeout=30) as r:
            release = json.load(r)
        for asset in release.get("assets", []):
            digest = asset.get("digest") or ""
            if re.search(r"-essentials_build\.zip$", asset.get("name", "")) and digest.startswith("sha256:"):
                return asset["browser_download_url"], digest.removeprefix("sha256:").lower()
    except (OSError, ValueError, KeyError) as e:
        log.info("ffmpeg's GitHub release didn't answer (%s); using gyan.dev", e)
    with _get(FFMPEG_SHA256, timeout=30) as r:
        return FFMPEG_ZIP, r.read().decode().split()[0].strip().lower()


def _download(url: str, dest: Path, say: Callable[[str], None]) -> None:
    """Download to `dest`, resuming after a dropped connection."""
    for attempt in range(1, ATTEMPTS + 1):
        have = dest.stat().st_size if dest.exists() else 0
        try:
            with _get(url, timeout=60, headers={"Range": f"bytes={have}-"} if have else None) as r:
                if have and r.status != 206:  # the server ignored the range: start over
                    have = 0
                total = have + int(r.headers.get("Content-Length") or 0)
                shown = -1
                with dest.open("ab" if have else "wb") as out:
                    while chunk := r.read(1 << 20):
                        out.write(chunk)
                        have += len(chunk)
                        if total and (pct := have * 100 // total) // 10 != shown:
                            shown = pct // 10
                            say(f"  ffmpeg: {pct}% of {total // (1 << 20)} MB")
            if total and have < total:
                # A dropped connection can look like a normal end of the data.
                raise ConnectionError(f"got {have} of {total} bytes")
            return
        except (OSError, urllib.error.URLError) as e:
            if attempt == ATTEMPTS:
                raise
            say(f"  ffmpeg: connection dropped ({e}); resuming")
            time.sleep(2 * attempt)


def install_ffmpeg(settings: Settings, say: Callable[[str], None] = print) -> Path:
    """Download ffmpeg + ffprobe into the data folder; returns ffmpeg's path."""
    dest = settings.data_dir / "ffmpeg"
    dest.mkdir(parents=True, exist_ok=True)
    part = dest / "ffmpeg.zip.part"
    url, expected = ffmpeg_source()
    if len(expected) != 64:
        raise RuntimeError("couldn't read ffmpeg's published checksum")

    _download(url, part, say)
    digest = hashlib.sha256()
    with part.open("rb") as f:
        while block := f.read(1 << 20):
            digest.update(block)
    if digest.hexdigest() != expected:
        part.unlink(missing_ok=True)
        raise RuntimeError("the ffmpeg download didn't match its checksum; try again")

    with zipfile.ZipFile(part) as z:
        for name in ("ffmpeg.exe", "ffprobe.exe"):
            member = next((m for m in z.namelist() if m.endswith("/bin/" + name)), None)
            if member is None:
                raise RuntimeError(f"{name} wasn't in the ffmpeg download")
            with z.open(member) as src, (dest / (name + ".part")).open("wb") as out:
                shutil.copyfileobj(src, out)
            (dest / (name + ".part")).replace(dest / name)
    part.unlink(missing_ok=True)
    log.info("ffmpeg installed in %s from %s", dest, url)
    return dest / "ffmpeg.exe"


def setup(settings: Settings, say: Callable[[str], None] = print) -> int:
    """Make sure everything vidgrab needs is there. Returns 0 if it is."""
    ok = True
    if ff := settings.ffmpeg:
        say(f"ffmpeg: {ff}")
    else:
        say("ffmpeg: not found, downloading it (about 110 MB)…")
        try:
            say(f"ffmpeg: {install_ffmpeg(settings, say)}")
        except Exception as e:
            ok = False
            say(f"ffmpeg: couldn't download it ({e}). Install it later with: winget install Gyan.FFmpeg")

    channel = settings.browser_channel
    say("browser: " + {"chrome": "Google Chrome", "msedge": "Microsoft Edge"}.get(
        channel or "", "none found (install Google Chrome for pages that need a browser)"))

    from .engine import js_runtimes

    deno = js_runtimes()["deno"].get("path")
    say(f"JavaScript runtime (for YouTube): {deno or shutil.which('node') or 'none'}")
    return 0 if ok else 1
