from __future__ import annotations

import os
import time
import uuid
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import Any


class JobStatus(StrEnum):
    QUEUED = "queued"
    RESOLVING = "resolving"
    DOWNLOADING = "downloading"
    PROCESSING = "processing"
    DONE = "done"
    FAILED = "failed"
    DRM = "drm"
    CANCELLED = "cancelled"

    @property
    def terminal(self) -> bool:
        return self in {JobStatus.DONE, JobStatus.FAILED, JobStatus.DRM, JobStatus.CANCELLED}


QUALITIES = ("best", "2160", "1440", "1080", "720", "480", "360", "audio")


def valid_quality(q: str) -> bool:
    """The presets, or any explicit height cap (the picker offers exact heights)."""
    return q in QUALITIES or (q.isdigit() and 100 <= int(q) <= 8640)


@dataclass
class JobOptions:
    quality: str = "best"
    # Download even if the same URL was already downloaded at this quality.
    force: bool = False

    def __post_init__(self) -> None:
        if not valid_quality(self.quality):
            raise ValueError(f"quality must be one of {', '.join(QUALITIES)} or a height like 1080")


@dataclass
class Job:
    url: str
    options: JobOptions = field(default_factory=JobOptions)
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    status: JobStatus = JobStatus.QUEUED
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    title: str | None = None
    message: str | None = None
    # 0..1, or None when unknown (e.g. live streams).
    progress: float | None = None
    speed: float | None = None  # bytes/s
    eta: float | None = None  # seconds
    downloaded_bytes: int | None = None
    total_bytes: int | None = None
    method: str | None = None  # which resolver produced the file
    files: list[str] = field(default_factory=list)
    # The site's thumbnail URL and the video's length, once known: the UI
    # shows them while downloading (a finished file gets a frame of its own).
    thumbnail: str | None = None
    duration: float | None = None
    error: str | None = None
    # Finished, but something about the file isn't right (e.g. cut short).
    warning: str | None = None
    # Machine-readable follow-up the UI can offer, e.g. "login".
    hint: str | None = None
    # The playlist job this one came from.
    parent: str | None = None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["status"] = self.status.value
        if self.status is JobStatus.DONE and self.files:
            # Moved or deleted since: the UI stops offering to play it.
            d["missing"] = not any(os.path.exists(f) for f in self.files)
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Job:
        d = dict(d)
        d["status"] = JobStatus(d["status"])
        d["options"] = JobOptions(**d.get("options") or {})
        known = cls.__dataclass_fields__.keys()
        return cls(**{k: v for k, v in d.items() if k in known})


class MediaKind(StrEnum):
    HLS = "hls"
    DASH = "dash"
    FILE = "file"


@dataclass
class MediaCandidate:
    """A media URL observed while the page was loading/playing."""

    url: str
    kind: MediaKind
    headers: dict[str, str] = field(default_factory=dict)
    content_type: str | None = None
    size: int | None = None
    is_master: bool = False  # HLS master playlist / DASH manifest with renditions
    drm: bool = False
    live: bool = False
    score: float = 0.0
    # Reported by the page's player (or a playlist it built in memory) rather
    # than recognised from the network.
    from_player: bool = False
    # Length in seconds, when known: from the playlist itself, or from the
    # <video> element playing it.
    duration: float | None = None
    # Requested by a frame nobody can see (a 0x0 iframe): pre-loaded trailers,
    # ads and trackers, not the player the page shows.
    hidden: bool = False
