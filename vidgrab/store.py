"""SQLite-backed job persistence. Jobs survive restarts; interrupted ones are requeued."""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

from .models import Job, JobStatus

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    created_at REAL NOT NULL,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS jobs_created ON jobs(created_at);
CREATE TABLE IF NOT EXISTS sites (
    site TEXT PRIMARY KEY,
    updated_at REAL NOT NULL,
    data TEXT NOT NULL
);
"""


class JobStore:
    def __init__(self, path: Path | str) -> None:
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.executescript(_SCHEMA)
        self._lock = threading.Lock()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def save(self, job: Job) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO jobs (id, status, created_at, data) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET status=excluded.status, data=excluded.data",
                (job.id, job.status.value, job.created_at, json.dumps(job.to_dict())),
            )

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            row = self._conn.execute("SELECT data FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return Job.from_dict(json.loads(row[0])) if row else None

    def list(self, limit: int = 500) -> list[Job]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT data FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [Job.from_dict(json.loads(r[0])) for r in rows]

    def delete(self, job_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
        return cur.rowcount > 0

    # ---- per-site memory (see sites.py) ----------------------------------

    def get_site(self, site: str) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT data FROM sites WHERE site = ?", (site,)).fetchone()
        return json.loads(row[0]) if row else None

    def save_site(self, site: str, data: dict) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO sites (site, updated_at, data) VALUES (?, ?, ?) "
                "ON CONFLICT(site) DO UPDATE SET updated_at=excluded.updated_at, data=excluded.data",
                (site, data.get("updated_at", 0.0), json.dumps(data)),
            )

    def delete_site(self, site: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM sites WHERE site = ?", (site,))
        return cur.rowcount > 0

    def list_sites(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute("SELECT data FROM sites ORDER BY updated_at DESC").fetchall()
        return [json.loads(r[0]) for r in rows]

    def requeue_interrupted(self) -> list[Job]:
        """Jobs that were mid-flight when the process died go back in the queue,
        oldest first. yt-dlp resumes from its .part files."""
        active = {JobStatus.RESOLVING, JobStatus.DOWNLOADING, JobStatus.PROCESSING}
        with self._lock:
            rows = self._conn.execute(
                "SELECT data FROM jobs WHERE status IN (?, ?, ?, ?) ORDER BY created_at",
                (JobStatus.QUEUED.value, *(s.value for s in active)),
            ).fetchall()
        jobs = []
        for (data,) in rows:
            job = Job.from_dict(json.loads(data))
            if job.status in active:
                job.status = JobStatus.QUEUED
                job.message = "Requeued after restart"
                job.progress = job.speed = job.eta = None
                self.save(job)
            jobs.append(job)
        return jobs
