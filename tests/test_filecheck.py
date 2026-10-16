"""Finished files are looked inside: broken ones fail, odd ones get a warning."""

from __future__ import annotations

import shutil
import subprocess

import pytest

from vidgrab.remux import check_file

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
FFMPEG = shutil.which("ffmpeg") or "ffmpeg"


def make(path, *inputs, seconds=3):
    subprocess.run([FFMPEG, "-loglevel", "error", "-y", *inputs, "-t", str(seconds), "-shortest", str(path)], check=True)
    return path


VIDEO = ("-f", "lavfi", "-i", "testsrc=size=64x36:rate=5")
AUDIO = ("-f", "lavfi", "-i", "sine")


async def test_a_good_video(tmp_path):
    c = await check_file(FFMPEG, make(tmp_path / "v.mp4", *VIDEO, *AUDIO), expected_duration=3)
    assert c.broken is None and c.warning is None and c.has_video and c.has_audio and 2.5 < c.duration < 3.5


async def test_broken_files(tmp_path):
    (tmp_path / "html.mp4").write_text("<html>Access denied</html>")
    (tmp_path / "empty.mp4").write_bytes(b"")
    assert "can read" in (await check_file(FFMPEG, tmp_path / "html.mp4")).broken
    assert (await check_file(FFMPEG, tmp_path / "empty.mp4")).broken == "the file is empty"
    assert (await check_file(FFMPEG, tmp_path / "gone.mp4")).broken


async def test_warnings(tmp_path):
    audio = make(tmp_path / "a.m4a", *AUDIO)
    assert "no picture" in (await check_file(FFMPEG, audio)).warning
    assert (await check_file(FFMPEG, audio, want_video=False)).warning is None  # audio was asked for

    short = make(tmp_path / "short.mp4", *VIDEO, *AUDIO)
    c = await check_file(FFMPEG, short, expected_duration=120)
    assert c.broken is None and "Shorter than expected: 0:03 of 2:00" in c.warning
    # Small differences (and short clips) are normal: no warning.
    assert (await check_file(FFMPEG, short, expected_duration=3.4)).warning is None
