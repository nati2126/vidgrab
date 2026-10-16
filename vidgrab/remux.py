"""ffmpeg helpers for turning captured MSE tracks into one playable file."""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path

from .browser import CapturedTrack
from .errors import JobCancelled, VidgrabError

log = logging.getLogger("vidgrab.remux")

# Without this, every ffmpeg call flashes a console window when vidgrab runs
# from the tray (no console of its own).
_NO_WINDOW = {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}


class FFmpegError(VidgrabError):
    pass


async def run_ffmpeg(ffmpeg: str, args: list[str], cancel: threading.Event) -> None:
    proc = await asyncio.create_subprocess_exec(
        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y", *args,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
        **_NO_WINDOW,
    )
    stderr_task = asyncio.ensure_future(proc.stderr.read())
    while True:
        try:
            await asyncio.wait_for(proc.wait(), timeout=0.5)
            break
        except asyncio.TimeoutError:
            if cancel.is_set():
                proc.kill()
                await proc.wait()
                raise JobCancelled()
    err = (await stderr_task).decode(errors="replace").strip()
    if proc.returncode != 0:
        raise FFmpegError(f"ffmpeg failed ({proc.returncode}): {err[-800:]}")


@dataclass
class StreamInfo:
    width: int | None
    height: int | None
    has_video: bool
    has_audio: bool


async def probe(ffmpeg: str, path: Path) -> StreamInfo:
    ffprobe = Path(ffmpeg).with_name("ffprobe" + Path(ffmpeg).suffix)
    proc = await asyncio.create_subprocess_exec(
        str(ffprobe), "-v", "error", "-show_entries", "stream=codec_type,width,height", "-of", "json", str(path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        **_NO_WINDOW,
    )
    out, _ = await proc.communicate()
    streams = json.loads(out or b"{}").get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    return StreamInfo(
        width=video.get("width") if video else None,
        height=video.get("height") if video else None,
        has_video=video is not None,
        has_audio=any(s.get("codec_type") == "audio" for s in streams),
    )


async def join_parts(ffmpeg: str, track: CapturedTrack, out_dir: Path, cancel: threading.Event) -> Path:
    """One file per track. Multiple parts mean the player switched rendition
    mid-stream; those are re-encoded and scaled to the largest one, because
    their codec parameters differ and can't simply be concatenated."""
    if len(track.parts) == 1:
        return track.parts[0]

    infos = [await probe(ffmpeg, p) for p in track.parts]
    keep = [(p, i) for p, i in zip(track.parts, infos) if i.has_video or i.has_audio]
    if not keep:
        raise FFmpegError("Captured track contains no decodable streams")
    parts, infos = zip(*keep)
    n = len(parts)
    inputs = [arg for p in parts for arg in ("-i", str(p))]
    has_video = all(i.has_video for i in infos)
    has_audio = all(i.has_audio for i in infos)

    chains, labels = [], []
    if has_video:
        w = max(i.width or 0 for i in infos)
        h = max(i.height or 0 for i in infos)
        w, h = w - w % 2, h - h % 2
        for k in range(n):
            chains.append(
                f"[{k}:v:0]scale={w}:{h}:force_original_aspect_ratio=decrease,"
                f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p[v{k}]"
            )
    if has_audio:
        for k in range(n):
            chains.append(f"[{k}:a:0]aresample=48000,aformat=channel_layouts=stereo[a{k}]")
    for k in range(n):
        labels.append((f"[v{k}]" if has_video else "") + (f"[a{k}]" if has_audio else ""))
    outs = ("[v]" if has_video else "") + ("[a]" if has_audio else "")
    graph = ";".join(chains) + ";" + "".join(labels) + f"concat=n={n}:v={int(has_video)}:a={int(has_audio)}{outs}"

    out = out_dir / f"track{track.index}-joined.mkv"
    args = [*inputs, "-filter_complex", graph]
    if has_video:
        args += ["-map", "[v]", "-c:v", "libx264", "-preset", "veryfast", "-crf", "18"]
    if has_audio:
        args += ["-map", "[a]", "-c:a", "aac", "-b:a", "192k"]
    log.info("Joining %d parts of track %d (rendition switches)", n, track.index)
    await run_ffmpeg(ffmpeg, [*args, str(out)], cancel)
    return out


async def mux_capture(
    ffmpeg: str, tracks: list[CapturedTrack], work_dir: Path, dest_stem: Path, cancel: threading.Event
) -> Path:
    inputs = [await join_parts(ffmpeg, t, work_dir, cancel) for t in tracks]
    ext = ".mkv" if any(t.is_webm for t in tracks) else ".mp4"
    dest = dest_stem.with_name(dest_stem.name + ext)
    args = [arg for p in inputs for arg in ("-i", str(p))]
    for k in range(len(inputs)):
        args += ["-map", f"{k}:v?", "-map", f"{k}:a?"]
    args += ["-c", "copy"]
    if ext == ".mp4":
        args += ["-movflags", "+faststart"]
    tmp = dest.with_name(dest.stem + ".partial" + ext)
    await run_ffmpeg(ffmpeg, [*args, str(tmp)], cancel)
    tmp.replace(dest)
    return dest


async def media_duration(ffmpeg: str, path: Path) -> float | None:
    """Container duration in seconds, or None if ffprobe can't tell."""
    ffprobe = Path(ffmpeg).with_name("ffprobe" + Path(ffmpeg).suffix)
    proc = await asyncio.create_subprocess_exec(
        str(ffprobe), "-v", "error", "-show_entries", "format=duration", "-of", "json", str(path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        **_NO_WINDOW,
    )
    out, _ = await proc.communicate()
    try:
        return float(json.loads(out or b"{}")["format"]["duration"])
    except (KeyError, ValueError, TypeError):
        return None


async def snapshot(ffmpeg: str, src: Path, dest: Path, width: int = 480) -> Path | None:
    """A JPEG of one frame, a tenth of the way in (past most intros), for the
    UI's thumbnail. For audio, its embedded cover art. None if there's no picture."""
    duration = await media_duration(ffmpeg, src)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.stem + ".partial.jpg")
    starts = [f"{min(duration * 0.1, 60):.2f}"] if duration and duration > 2 else []
    for seek in [*(["-ss", s] for s in starts), []]:  # a frame in, else the first (or the cover)
        proc = await asyncio.create_subprocess_exec(
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y", *seek, "-i", str(src),
            "-map", "0:v:0", "-frames:v", "1", "-vf", f"scale={width}:-2", "-q:v", "4", str(tmp),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL, **_NO_WINDOW,
        )
        if await proc.wait() == 0 and tmp.exists() and tmp.stat().st_size:
            tmp.replace(dest)
            return dest
    tmp.unlink(missing_ok=True)
    return None


@dataclass
class FileCheck:
    """What a finished file turned out to hold, and what's wrong with it."""
    duration: float | None
    has_video: bool
    has_audio: bool
    broken: str | None = None  # unplayable: the job fails
    warning: str | None = None  # playable, but not what was expected


def _clock(s: float) -> str:
    s = round(s)
    return f"{s // 3600}:{s // 60 % 60:02}:{s % 60:02}" if s >= 3600 else f"{s // 60}:{s % 60:02}"


async def check_file(ffmpeg: str, path: Path, *, want_video: bool = True,
                     expected_duration: float | None = None) -> FileCheck:
    """Look inside a downloaded file with ffprobe (one quick call that reads
    the header, not the whole file)."""
    try:
        size = path.stat().st_size
    except OSError:
        return FileCheck(None, False, False, broken="the file isn't there")
    if size == 0:
        return FileCheck(None, False, False, broken="the file is empty")
    ffprobe = Path(ffmpeg).with_name("ffprobe" + Path(ffmpeg).suffix)
    proc = await asyncio.create_subprocess_exec(
        str(ffprobe), "-v", "error", "-show_entries", "stream=codec_type:format=duration", "-of", "json", str(path),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, **_NO_WINDOW,
    )
    out, err = await proc.communicate()
    try:
        data = json.loads(out or b"{}")
    except ValueError:
        data = {}
    types = {s.get("codec_type") for s in data.get("streams", [])}
    try:
        duration = float(data["format"]["duration"])
    except (KeyError, ValueError, TypeError):
        duration = None
    check = FileCheck(duration, "video" in types, "audio" in types)
    if proc.returncode != 0 and not types:
        reason = (err or b"").decode(errors="replace").strip().splitlines()
        check.broken = "it isn't a video or audio file ffmpeg can read" + (f" ({reason[-1][:160]})" if reason else "")
    elif not (check.has_video or check.has_audio):
        check.broken = "it has no video or audio in it"
    elif want_video and not check.has_video:
        check.warning = "This file has sound but no picture."
    elif (expected_duration and duration and expected_duration >= 30
          and duration < expected_duration * 0.9 and expected_duration - duration > 5):
        check.warning = (f"Shorter than expected: {_clock(duration)} of {_clock(expected_duration)}. "
                         "The site may have cut the download short; Download again may get all of it.")
    return check
