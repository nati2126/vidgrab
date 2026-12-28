"""Runtime settings, read from VIDGRAB_* environment variables."""

from __future__ import annotations

import ctypes
import os
import shutil
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path


def _default_data_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    return Path(base) / "vidgrab" if base else Path.home() / ".vidgrab"


def _default_download_dir() -> Path:
    videos = Path.home() / "Videos"
    return (videos if videos.is_dir() else Path.home() / "Downloads") / "vidgrab"


def _env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(f"VIDGRAB_{name}")
    return value if value not in (None, "") else default


def _env_bool(name: str, default: bool) -> bool:
    value = _env(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _detect_browser_channel() -> str | None:
    """Prefer installed Chrome: Playwright's bundled Chromium lacks H.264/AAC,
    so many players refuse to start and MSE capture gets nothing."""
    candidates = [
        Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
        Path("/Applications/Google Chrome.app"),
    ]
    if any(p.exists() for p in candidates) or shutil.which("google-chrome"):
        return "chrome"
    # Edge comes with every Windows 10/11 PC and decodes H.264/AAC too.
    edge = [Path(os.environ.get(k, "")) / "Microsoft/Edge/Application/msedge.exe"
            for k in ("PROGRAMFILES(X86)", "PROGRAMFILES") if os.environ.get(k)]
    if any(p.exists() for p in edge):
        return "msedge"
    return None


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    download_dir: Path
    host: str = "127.0.0.1"
    port: int = 8765
    max_concurrent_jobs: int = 3
    # Connections per download (HLS/DASH fragments, or byte ranges of one file).
    connections: int = 8
    # Streams in pieces (HLS/DASH) start at `connections` and go up to this many
    # while it makes them faster.
    stream_connections: int = 32
    # Seconds to wait on a page for a media request to show up.
    browser_timeout: float = 45.0
    # Hard cap on real-time MSE capture of a single video.
    capture_timeout: float = 3 * 60 * 60
    # Playback speed used during MSE capture; players may clamp it.
    capture_playback_rate: float = 4.0
    headless: bool = True
    # Playwright channel: "chrome", "msedge", or None for bundled Chromium.
    browser_channel: str | None = None
    # yt-dlp --cookies-from-browser value, e.g. "firefox". Chrome's cookie
    # store is locked/encrypted on Windows; use `vidgrab login` instead.
    cookies_from_browser: str | None = None
    ffmpeg_path: str | None = None
    # Embed thumbnail, chapters, title/uploader metadata and subtitles in each file.
    embed_extras: bool = True
    # yt-dlp subtitle language patterns, comma separated; "" disables subtitles.
    sub_langs: str = "en.*,-live_chat"
    # Cap on how many videos one pasted playlist/channel turns into.
    max_playlist_items: int = 500
    # Look for yt-dlp updates once a day (notify only; nothing installs on its own).
    check_updates: bool = True
    # Block ads in vidgrab's browser with EasyList (refreshed weekly from easylist.to).
    adblock: bool = True
    # Optional shared secret for the HTTP API (needed only if host isn't loopback).
    api_token: str | None = None

    @property
    def db_path(self) -> Path:
        return self.data_dir / "jobs.sqlite3"

    @property
    def profile_dir(self) -> Path:
        return self.data_dir / "browser-profile"

    @property
    def tmp_dir(self) -> Path:
        return self.data_dir / "tmp"

    @cached_property
    def download_tmp_dir(self) -> Path:
        """Where yt-dlp assembles files. On the download folder's drive, so a
        finished multi-GB file is renamed into place instead of copied across drives."""
        try:
            if os.stat(self.download_dir).st_dev != os.stat(self.tmp_dir).st_dev:
                d = self.download_dir / ".vidgrab-tmp"
                d.mkdir(exist_ok=True)
                if os.name == "nt":
                    ctypes.windll.kernel32.SetFileAttributesW(str(d), 0x2)  # hidden
                return d
        except OSError:
            pass
        return self.tmp_dir

    @property
    def adblock_list(self) -> Path:
        return self.data_dir / "easylist.txt"

    @property
    def log_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def ffmpeg(self) -> str | None:
        """VIDGRAB_FFMPEG, else ffmpeg on PATH, else the copy `vidgrab setup` fetched."""
        if found := self.ffmpeg_path or shutil.which("ffmpeg"):
            return found
        own = self.data_dir / "ffmpeg" / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
        return str(own) if own.is_file() else None

    def ensure_dirs(self) -> None:
        for d in (self.data_dir, self.download_dir, self.tmp_dir, self.log_dir, self.profile_dir):
            d.mkdir(parents=True, exist_ok=True)

    @property
    def prefs_path(self) -> Path:
        return self.data_dir / "settings.json"

    @classmethod
    def from_env(cls, *, prefs: bool = True) -> Settings:
        """Defaults, overridden by what the user saved in Settings (the
        data dir's settings.json), overridden by VIDGRAB_* variables."""
        channel = _env("BROWSER_CHANNEL")
        if channel is None:
            channel = _detect_browser_channel()
        elif channel.lower() in {"chromium", "bundled", "none"}:
            channel = None
        data_dir = Path(_env("DATA_DIR") or _default_data_dir())
        saved = load_prefs(data_dir / "settings.json") if prefs else {}

        def pick(key: str, default):
            return saved[key] if key in saved and not env_locked(key) else default

        sub_langs = _env("SUB_LANGS", "en.*,-live_chat") if _env("SUB_LANGS") != "none" else ""
        return cls(
            data_dir=data_dir,
            download_dir=Path(_env("DOWNLOAD_DIR") or pick("download_dir", None) or _default_download_dir()),
            host=_env("HOST", "127.0.0.1"),
            port=int(_env("PORT", "8765")),
            max_concurrent_jobs=max(1, int(_env("MAX_JOBS") or pick("max_concurrent_jobs", 3))),
            connections=max(1, int(_env("CONNECTIONS", "8"))),
            # Whoever set CONNECTIONS meant it as the limit for everything.
            stream_connections=max(1, int(_env("STREAM_CONNECTIONS") or _env("CONNECTIONS") or "32")),
            browser_timeout=float(_env("BROWSER_TIMEOUT", "45")),
            capture_timeout=float(_env("CAPTURE_TIMEOUT", str(3 * 60 * 60))),
            capture_playback_rate=float(_env("CAPTURE_RATE", "4")),
            headless=_env_bool("HEADLESS", True),
            browser_channel=channel,
            cookies_from_browser=_env("COOKIES_FROM_BROWSER"),
            ffmpeg_path=_env("FFMPEG"),
            embed_extras=_env_bool("EMBED", pick("embed_extras", True)),
            sub_langs=sub_langs if pick("subtitles", True) else "",
            max_playlist_items=max(1, int(_env("MAX_PLAYLIST", "500"))),
            check_updates=_env_bool("CHECK_UPDATES", pick("check_updates", True)),
            adblock=_env_bool("ADBLOCK", pick("adblock", True)),
            api_token=_env("API_TOKEN"),
        )


# ---- what the user changes in Settings ----------------------------------------------

# Saved setting -> the VIDGRAB_* variable that overrides it.
PREFS = {
    "download_dir": "DOWNLOAD_DIR",
    "max_concurrent_jobs": "MAX_JOBS",
    "subtitles": "SUB_LANGS",
    "embed_extras": "EMBED",
    "adblock": "ADBLOCK",
    "check_updates": "CHECK_UPDATES",
}
MAX_JOBS_LIMIT = 6


def env_locked(key: str) -> bool:
    """Set by an environment variable, which wins over the saved value."""
    return _env(PREFS[key]) is not None


def load_prefs(path: Path) -> dict:
    import json

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    try:
        return validate_prefs({k: v for k, v in data.items() if k in PREFS})
    except ValueError:
        return {}


def validate_prefs(data: dict) -> dict:
    """Check and normalize settings sent by the UI; raises ValueError."""
    out: dict = {}
    for key, value in data.items():
        if key not in PREFS:
            raise ValueError(f"unknown setting: {key}")
        if key == "download_dir":
            p = Path(str(value)).expanduser()
            if not str(value).strip() or not p.is_absolute():
                raise ValueError("Choose a full folder path, like C:\\Users\\you\\Videos")
            out[key] = str(p)
        elif key == "max_concurrent_jobs":
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_JOBS_LIMIT:
                raise ValueError(f"Downloads at the same time must be 1 to {MAX_JOBS_LIMIT}")
            out[key] = value
        else:
            if not isinstance(value, bool):
                raise ValueError(f"{key} must be true or false")
            out[key] = value
    return out


def save_prefs(path: Path, changes: dict) -> dict:
    """Merge `changes` into the saved settings; returns everything saved."""
    import json

    changes = validate_prefs(changes)
    if "download_dir" in changes:
        Path(changes["download_dir"]).mkdir(parents=True, exist_ok=True)
    saved = {**load_prefs(path), **changes}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(saved, indent=2), encoding="utf-8")
    tmp.replace(path)
    return saved
