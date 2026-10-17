"""Send links from your phone: a private Telegram bot that vidgrab reads.

You make the bot with @BotFather and paste its token into Settings. vidgrab
then asks Telegram for the bot's new messages (long polling: nothing on this
PC is opened to the internet). The first chat to send the pairing code shown
in Settings becomes the bot's owner; messages from anyone else are ignored.

Links the owner sends start downloading right away (a quality word such as
"720" or "audio" before the link picks the quality). Each one gets a message
that updates itself with the progress and has a Cancel button; when the
download ends, that message is replaced by a new one (so the phone buzzes)
with the result: a frame of the video, or the mp3 itself when it's small
enough, or why it failed with a Retry button. /status and /recent list
what's going on.
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import secrets
import shutil
import socket
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from .config import Settings
from .jobs import JobManager
from .models import Job, JobOptions, JobStatus

log = logging.getLogger("vidgrab.telegram")
# httpx logs every request URL at INFO, and the bot token is part of the URL.
logging.getLogger("httpx").setLevel(logging.WARNING)

API = "https://api.telegram.org"
POLL_SECONDS = 50
TOKEN_RE = re.compile(r"^\d{5,}:[A-Za-z0-9_-]{30,}$")
URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
WRONG_CODES_LIMIT = 5  # then a new code, so it can't be guessed
TRACKED_JOBS = 200
TICK_SECONDS = 2.0
MIN_EDIT_SECONDS = 4.0  # Telegram allows about one message a second per chat
UPLOAD_LIMIT = 49 * 1024 * 1024  # bots can send files up to 50 MB
LIST_LIMIT = 10

COMMANDS = [
    {"command": "status", "description": "What's downloading now, and free space on the PC"},
    {"command": "recent", "description": "The last downloads, with Retry for failed ones"},
    {"command": "help", "description": "How to send links and pick the quality"},
]
HELP = (
    "Send or share a video link here, and vidgrab on your PC downloads it.\n\n"
    "To pick the quality, put it before the link:\n"
    "<code>720 https://…</code>   <code>1080 https://…</code>   <code>4k https://…</code>\n"
    "<code>audio https://…</code> saves an mp3 (and sends it here when it's under 50 MB).\n\n"
    "/status: what's downloading now\n/recent: the last downloads"
)
QUALITY_WORDS = {"best": "best", "4k": "2160", "uhd": "2160", "2k": "1440", "fullhd": "1080", "fhd": "1080",
                 "hd": "720", "sd": "480", "audio": "audio", "mp3": "audio", "music": "audio", "song": "audio"}
HEIGHTS = {"144", "240", "360", "480", "540", "576", "720", "1080", "1440", "2160", "4320"}
ACTIVE = (JobStatus.QUEUED, JobStatus.RESOLVING, JobStatus.DOWNLOADING, JobStatus.PROCESSING)


class TelegramError(Exception):
    def __init__(self, description: str, code: int | None = None, retry_after: float | None = None) -> None:
        super().__init__(description)
        self.code = code
        self.retry_after = retry_after


# ---- reading messages --------------------------------------------------------------


def extract_urls(message: dict[str, Any]) -> list[str]:
    """The http(s) links in a message: typed or shared, or behind link text."""
    text = message.get("text") or message.get("caption") or ""
    found = [u.rstrip(".,;:!?)]}>'\"") for u in URL_RE.findall(text)]
    for e in (message.get("entities") or []) + (message.get("caption_entities") or []):
        if e.get("type") == "text_link" and e.get("url"):
            found.append(e["url"])
    out: list[str] = []
    for u in found:
        parts = urlsplit(u)
        if parts.scheme.lower() in ("http", "https") and parts.hostname and u not in out:
            out.append(u)
    return out


def parse_quality(text: str) -> str | None:
    """A quality word outside the links: "720", "1080p", "4k", "audio"..."""
    for word in URL_RE.sub(" ", text).lower().split():
        word = word.strip(".,;:!?()[]")
        if word in QUALITY_WORDS:
            return QUALITY_WORDS[word]
        if (m := re.fullmatch(r"(\d{3,4})p?", word)) and m[1] in HEIGHTS:
            return m[1]
    return None


def _sender_name(message: dict[str, Any]) -> str:
    who = message.get("from") or message.get("chat") or {}
    name = " ".join(x for x in (who.get("first_name"), who.get("last_name")) if x)
    return name or (f"@{who['username']}" if who.get("username") else "you")


# ---- writing messages --------------------------------------------------------------


def _e(text: Any) -> str:
    return html.escape(str(text), quote=False)


def fmt_size(n: float | None) -> str:
    if not n:
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") or n >= 100 else f"{n:.1f} {unit}"
        n /= 1024
    return ""


def fmt_time(s: float | None) -> str:
    if not s or s < 0:
        return ""
    s = int(s)
    if s < 60:
        return f"{s} s"
    if s < 3600:
        return f"{s // 60} min"
    return f"{s // 3600} h {s % 3600 // 60} min"


def job_name(job: Job, limit: int = 120) -> str:
    if job.title:
        name = job.title
    else:
        parts = urlsplit(job.url)
        name = parts.netloc + (parts.path if len(parts.path) > 1 else "")
    return name if len(name) <= limit else name[:limit - 1] + "…"


def quality_note(job: Job) -> str:
    q = job.options.quality
    return "" if q == "best" else " · mp3" if q == "audio" else f" · {q}p"


def progress_line(job: Job) -> str:
    if job.status is JobStatus.QUEUED:
        return "Waiting for a free slot"
    if job.status is JobStatus.RESOLVING:
        return "Finding the video…"
    if job.status is JobStatus.PROCESSING:
        return "Finishing…"
    if job.status is JobStatus.DOWNLOADING:
        bits = []
        if job.progress is not None:
            bits.append(f"{job.progress * 100:.0f}%")
        elif job.downloaded_bytes:
            bits.append(fmt_size(job.downloaded_bytes))
        if job.speed:
            bits.append(f"{fmt_size(job.speed)}/s")
        if job.eta:
            bits.append(f"{fmt_time(job.eta)} left")
        return "Downloading " + " · ".join(bits) if bits else "Downloading…"
    return job.status.value


def progress_text(job: Job) -> str:
    return f"⬇️ <b>{_e(job_name(job))}</b>{_e(quality_note(job))}\n{_e(progress_line(job))}"


def next_step(job: Job) -> str:
    """What to do about a failure, when there's something to do."""
    if job.hint == "login":
        return "This site wants you signed in. On the PC, open vidgrab and press Sign in &amp; retry on this download."
    err = (job.error or "").lower()
    if "browser extension" in err:
        return ""  # the error already says what to do
    if any(w in err for w in ("timed out", "network", "connection", "unreachable", "offline", "403", "expired")):
        return "This is often temporary. Try Retry in a few minutes."
    return ""


def finished_text(job: Job) -> str:
    name = f"<b>{_e(job_name(job))}</b>"
    if job.status is JobStatus.DONE:
        if job.method == "already downloaded":
            return f"✅ Already downloaded: {name}"
        size = sum(Path(f).stat().st_size for f in job.files if Path(f).is_file())
        details = " · ".join(x for x in (fmt_size(size), fmt_time(job.duration)) if x)
        text = f"✅ {name}" + (f"\n{_e(details)}" if details else "")
        return text + (f"\n⚠️ {_e(job.warning)}" if job.warning else "")
    if job.status is JobStatus.DRM:
        return f"🔒 {name} is DRM-protected (like Netflix or Disney+), so vidgrab can't save it."
    if job.status is JobStatus.CANCELLED:
        return f"✖️ Cancelled: {name}"
    error = _e((job.error or "it failed")[:600])
    step = next_step(job)
    return f"❌ Couldn't download {name}\n{error}" + (f"\n\n{step}" if step else "")


def _buttons(*rows: list[tuple[str, str]]) -> dict[str, Any]:
    return {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in rows if row]}


@dataclass
class Tracked:
    chat: int
    reply_to: int | None  # the message it answers
    message: int | None  # the bot's message that shows the progress
    playlist: bool = False
    last_text: str = ""
    last_edit: float = 0.0


class TelegramBridge:
    def __init__(self, settings: Settings, manager: JobManager, *, api: str = API,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.settings = settings
        self.manager = manager
        self._api = api
        self._transport = transport
        self._config = self._load()
        self._code = self._new_code()
        self._wrong_codes = 0
        self._error: str | None = None
        self._client: httpx.AsyncClient | None = None
        self._tasks: list[asyncio.Task] = []
        self._quiet_until = 0.0  # Telegram said "too many requests"
        # job id -> its progress message, until the job ends (kept across
        # restarts: interrupted downloads resume, and still get their reply)
        self._tracked: OrderedDict[str, Tracked] = self._load_tracked()

    # ---- settings ------------------------------------------------------------

    @property
    def path(self) -> Path:
        return self.settings.data_dir / "telegram.json"

    def _load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) and TOKEN_RE.match(str(data.get("token", ""))) else {}

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._config, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    @property
    def tracked_path(self) -> Path:
        return self.settings.data_dir / "telegram-progress.json"

    def _load_tracked(self) -> OrderedDict[str, Tracked]:
        try:
            data = json.loads(self.tracked_path.read_text(encoding="utf-8"))
            return OrderedDict((k, Tracked(v["chat"], v.get("reply_to"), v.get("message"), bool(v.get("playlist"))))
                               for k, v in data.items())
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            return OrderedDict()

    def _save_tracked(self) -> None:
        data = {k: {"chat": t.chat, "reply_to": t.reply_to, "message": t.message, "playlist": t.playlist}
                for k, t in self._tracked.items()}
        try:
            tmp = self.tracked_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data), encoding="utf-8")
            tmp.replace(self.tracked_path)
        except OSError as e:
            log.info("Can't save the Telegram progress list: %s", e)

    @staticmethod
    def _new_code() -> str:
        return f"{secrets.randbelow(1_000_000):06d}"

    def state(self) -> dict[str, Any]:
        """For Settings. Never includes the token."""
        c = self._config
        paired = c.get("owner") is not None
        return {
            "connected": bool(c),
            "bot": c.get("bot"),
            "paired": paired,
            "owner_name": c.get("owner_name") if paired else None,
            "code": self._code if c and not paired else None,
            "error": self._error,
        }

    async def connect(self, token: str) -> dict[str, Any]:
        """Check a bot token with Telegram and start reading the bot's messages.
        Raises ValueError with a message for the user."""
        token = token.strip()
        if not TOKEN_RE.match(token):
            raise ValueError("That doesn't look like a bot token. Copy the whole token BotFather sent, "
                             "like 123456789:AAH...")
        try:
            me = await self._call("getMe", token=token)
        except TelegramError as e:
            if e.code in (401, 404):
                raise ValueError("Telegram doesn't know that token. Copy it again from BotFather.") from None
            raise ValueError(f"Telegram said: {e}") from None
        except httpx.HTTPError:
            raise ValueError("Can't reach Telegram. Check the internet connection and try again.") from None
        same_bot = self._config.get("token", "").split(":")[0] == token.split(":")[0]
        await self.stop()
        self._config = {"token": token, "bot": me.get("username"),
                        **({k: self._config[k] for k in ("owner", "owner_name") if k in self._config}
                           if same_bot else {})}
        self._save()
        self._code, self._wrong_codes, self._error = self._new_code(), 0, None
        await self.start()
        return self.state()

    async def disconnect(self) -> dict[str, Any]:
        await self.stop()
        self._config = {}
        self.path.unlink(missing_ok=True)
        self._error = None
        self._tracked.clear()
        self.tracked_path.unlink(missing_ok=True)
        return self.state()

    # ---- lifecycle -------------------------------------------------------------

    async def start(self) -> None:
        if not self._config or self._tasks:
            return
        self._client = httpx.AsyncClient(transport=self._transport, timeout=httpx.Timeout(15, read=POLL_SECONDS + 15))
        self._tasks = [asyncio.create_task(self._poll(), name="vidgrab-telegram"),
                       asyncio.create_task(self._tick(), name="vidgrab-telegram-progress")]
        log.info("Reading links sent to @%s", self._config.get("bot"))

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []
        if self._client:
            await self._client.aclose()
            self._client = None

    # ---- Telegram --------------------------------------------------------------

    def _scrub(self, text: str) -> str:
        token = self._config.get("token")
        return text.replace(token, "<token>") if token else text

    async def _call(self, method: str, params: dict[str, Any] | None = None, *, token: str | None = None,
                    files: dict[str, tuple[str, bytes]] | None = None) -> Any:
        token = token or self._config["token"]
        client = self._client or httpx.AsyncClient(transport=self._transport, timeout=15)
        url = f"{self._api}/bot{token}/{method}"
        try:
            if files:  # an upload: form fields, objects as JSON
                data = {k: json.dumps(v) if isinstance(v, (dict, list)) else str(v)
                        for k, v in (params or {}).items()}
                r = await client.post(url, data=data, files=files, timeout=120)
            else:
                r = await client.post(url, json=params or {})
        finally:
            if client is not self._client:
                await client.aclose()
        try:
            body = r.json()
        except ValueError:
            raise TelegramError(f"unexpected reply ({r.status_code})", r.status_code) from None
        if not body.get("ok"):
            retry_after = (body.get("parameters") or {}).get("retry_after")
            if retry_after:
                self._quiet_until = time.monotonic() + float(retry_after)
            raise TelegramError(body.get("description") or "error", body.get("error_code") or r.status_code,
                                retry_after)
        return body.get("result")

    async def _try(self, method: str, params: dict[str, Any], **kw) -> Any:
        """A call whose failure isn't worth more than a log line."""
        try:
            return await self._call(method, params, **kw)
        except (TelegramError, httpx.HTTPError) as e:
            if "not modified" not in str(e):
                log.info("Telegram %s failed: %s", method, self._scrub(str(e)))
            return None

    async def _send(self, chat: int, text: str, *, reply_to: int | None = None, markup: dict | None = None,
                    silent: bool = False) -> int | None:
        params: dict[str, Any] = {"chat_id": chat, "text": text[:4000], "parse_mode": "HTML",
                                  "link_preview_options": {"is_disabled": True}, "disable_notification": silent}
        if reply_to:
            params["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        if markup:
            params["reply_markup"] = markup
        sent = await self._try("sendMessage", params)
        return sent.get("message_id") if sent else None

    async def _edit(self, chat: int, message: int, text: str, markup: dict | None = None) -> bool:
        params: dict[str, Any] = {"chat_id": chat, "message_id": message, "text": text[:4000], "parse_mode": "HTML",
                                  "link_preview_options": {"is_disabled": True},
                                  "reply_markup": markup or {"inline_keyboard": []}}
        return await self._try("editMessageText", params) is not None

    async def _poll(self) -> None:
        offset: int | None = None
        delay = 2.0
        await self._try("setMyCommands", {"commands": COMMANDS})
        while True:
            try:
                updates = await self._call("getUpdates", {"timeout": POLL_SECONDS, "offset": offset,
                                                          "allowed_updates": ["message", "callback_query"]})
                self._error, delay = None, 2.0
            except asyncio.CancelledError:
                raise
            except TelegramError as e:
                if e.code in (401, 404):
                    self._error = "Telegram no longer accepts the bot's token. Connect the bot again."
                    log.warning("Telegram rejected the bot token; stopped reading messages")
                    return
                if e.code == 409:
                    self._error = "Another program is reading this bot's messages (another vidgrab?)."
                else:
                    self._error = f"Telegram said: {e}"
                log.warning("Telegram: %s", self._scrub(str(e)))
                await asyncio.sleep(max(delay, e.retry_after or 0))
                delay = min(delay * 2, 60)
                continue
            except httpx.HTTPError as e:
                self._error = "Can't reach Telegram right now; vidgrab keeps trying."
                log.info("Telegram unreachable: %s", self._scrub(f"{type(e).__name__}: {e}"))
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)
                continue
            for update in updates or []:
                offset = update["update_id"] + 1
                try:
                    if msg := update.get("message"):
                        await self._handle(msg)
                    elif cq := update.get("callback_query"):
                        await self._on_button(cq)
                except Exception:
                    log.exception("Handling a Telegram update failed")

    # ---- messages from the phone -------------------------------------------------

    async def _handle(self, msg: dict[str, Any]) -> None:
        chat = msg.get("chat") or {}
        if chat.get("type") != "private":
            return
        chat_id, text = chat["id"], (msg.get("text") or msg.get("caption") or "").strip()
        owner = self._config.get("owner")
        if owner is None:
            await self._pair(msg, chat_id, text)
            return
        if chat_id != owner:
            return  # someone else found the bot
        urls = extract_urls(msg)
        if not urls:
            command = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
            if command == "/status":
                await self._status(chat_id)
            elif command == "/recent":
                await self._recent(chat_id)
            else:
                await self._send(chat_id, HELP)
            return
        quality = parse_quality(text) or "best"
        for url in urls:
            job = self.manager.submit(url, JobOptions(quality=quality))
            await self._follow(job, chat_id, msg["message_id"])

    async def _pair(self, msg: dict[str, Any], chat_id: int, text: str) -> None:
        if re.search(rf"\b{self._code}\b", text):
            self._config.update(owner=chat_id, owner_name=_sender_name(msg))
            self._save()
            self._code = None
            log.info("Telegram bot paired with %s", self._config["owner_name"])
            await self._send(chat_id, f"Paired with vidgrab on {_e(socket.gethostname())}.\n\n{HELP}")
            return
        if re.fullmatch(r"\d{6}", text):
            self._wrong_codes += 1
            if self._wrong_codes >= WRONG_CODES_LIMIT:
                self._code, self._wrong_codes = self._new_code(), 0
        await self._send(chat_id, "Send the 6-digit code shown in vidgrab's Settings on your PC.")

    async def _follow(self, job: Job, chat: int, reply_to: int | None, *, playlist: bool = False) -> None:
        """Post a message that shows the job's progress until it ends."""
        text = self._playlist_text(job) if playlist else progress_text(job)
        markup = None if playlist else _buttons([("✖️ Cancel", f"x:{job.id}")])
        message = await self._send(chat, text, reply_to=reply_to, markup=markup, silent=True)
        self._tracked[job.id] = Tracked(chat, reply_to, message, playlist, text, time.monotonic())
        self._tracked.move_to_end(job.id)
        while len(self._tracked) > TRACKED_JOBS:
            self._tracked.popitem(last=False)
        self._save_tracked()

    # ---- buttons -----------------------------------------------------------------

    async def _on_button(self, cq: dict[str, Any]) -> None:
        async def answer(text: str = "") -> None:
            await self._try("answerCallbackQuery", {"callback_query_id": cq["id"], "text": text})

        if (cq.get("from") or {}).get("id") != self._config.get("owner"):
            await answer()
            return
        action, _, job_id = (cq.get("data") or "").partition(":")
        msg = cq.get("message") or {}
        chat = (msg.get("chat") or {}).get("id") or self._config["owner"]
        job = self.manager.get(job_id)
        if job is None:
            await answer("That download was removed on the PC.")
            return
        if action == "x":
            if job.status.terminal:
                await answer("It already ended.")
                return
            self.manager.cancel(job_id)
            await answer("Cancelling…")
        elif action == "r":
            if not job.status.terminal:
                await answer("It's already downloading.")
                return
            self.manager.retry(job_id)
            await answer("Trying again…")
            if msg.get("message_id") and job_id not in self._tracked:
                await self._try("editMessageReplyMarkup", {"chat_id": chat, "message_id": msg["message_id"],
                                                           "reply_markup": {"inline_keyboard": []}})
            if job_id not in self._tracked:
                await self._follow(job, chat, msg.get("message_id"))
        elif action == "rp":
            failed = [c for c in self._children(job_id) if c.status in (JobStatus.FAILED, JobStatus.CANCELLED)]
            for c in failed:
                self.manager.retry(c.id)
            await answer(f"Trying {len(failed)} again…" if failed else "Nothing to retry.")
            if failed and msg.get("message_id"):
                await self._try("editMessageReplyMarkup", {"chat_id": chat, "message_id": msg["message_id"],
                                                           "reply_markup": {"inline_keyboard": []}})
                await self._follow(job, chat, msg["message_id"], playlist=True)
        else:
            await answer()

    # ---- /status and /recent -------------------------------------------------------

    async def _status(self, chat: int) -> None:
        jobs = [j for j in self.manager.list() if j.status in ACTIVE]
        running = [j for j in jobs if j.status is not JobStatus.QUEUED]
        waiting = len(jobs) - len(running)
        lines = [f"• <b>{_e(job_name(j, 60))}</b>\n   {_e(progress_line(j))}" for j in running[:LIST_LIMIT]]
        if not jobs:
            lines = ["Nothing is downloading right now."]
        if len(running) > LIST_LIMIT:
            lines.append(f"…and {len(running) - LIST_LIMIT} more downloading")
        if waiting:
            lines.append(f"{waiting} waiting for a free slot")
        try:
            free = shutil.disk_usage(self.settings.download_dir).free
            lines.append(f"\n💾 {fmt_size(free)} free on the PC")
        except OSError:
            pass
        markup = _buttons(*[[(f"✖️ {job_name(j, 28)}", f"x:{j.id}")] for j in running[:LIST_LIMIT]])
        await self._send(chat, "\n".join(lines), markup=markup if running else None)

    async def _recent(self, chat: int) -> None:
        icons = {JobStatus.DONE: "✅", JobStatus.FAILED: "❌", JobStatus.DRM: "🔒", JobStatus.CANCELLED: "✖️"}
        jobs = [j for j in self.manager.list() if j.status.terminal and j.method != "playlist"]
        jobs.sort(key=lambda j: j.updated_at, reverse=True)
        jobs = jobs[:LIST_LIMIT]
        if not jobs:
            await self._send(chat, "No downloads yet.")
            return
        lines = []
        for j in jobs:
            extra = ""
            if j.status is JobStatus.DONE:
                size = sum(Path(f).stat().st_size for f in j.files if Path(f).is_file())
                extra = f" · {fmt_size(size)}" if size else ""
            elif j.status is JobStatus.FAILED and j.error:
                extra = f"\n   {_e(j.error[:90])}"
            lines.append(f"{icons[j.status]} {_e(job_name(j, 60))}{extra}")
        retry = [[(f"↻ {job_name(j, 28)}", f"r:{j.id}")] for j in jobs
                 if j.status in (JobStatus.FAILED, JobStatus.CANCELLED)]
        await self._send(chat, "\n".join(lines), markup=_buttons(*retry) if retry else None)

    # ---- progress ------------------------------------------------------------------

    def _children(self, parent: str) -> list[Job]:
        return [j for j in self.manager.list() if j.parent == parent]

    def _playlist_text(self, job: Job) -> str:
        kids = self._children(job.id)
        done = sum(k.status is JobStatus.DONE for k in kids)
        failed = sum(k.status in (JobStatus.FAILED, JobStatus.DRM, JobStatus.CANCELLED) for k in kids)
        line = f"{done} of {len(kids)} done" + (f" · {failed} failed" if failed else "")
        now = next((k for k in kids if k.status is JobStatus.DOWNLOADING), None)
        if now:
            line += f"\nNow: {job_name(now, 60)}, {progress_line(now).removeprefix('Downloading ')}"
        return f"📃 <b>{_e(job_name(job))}</b>\n{_e(line)}"

    async def _tick(self) -> None:
        while True:
            await asyncio.sleep(TICK_SECONDS)
            try:
                await self._update_all()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Updating Telegram progress failed")

    async def _update_all(self) -> None:
        live = len(self._tracked)
        for job_id, t in list(self._tracked.items()):
            job = self.manager.get(job_id)
            if job is None:  # removed on the PC
                self._tracked.pop(job_id, None)
                self._save_tracked()
                if t.message:
                    await self._edit(t.chat, t.message, "Removed on the PC.")
                continue
            if t.playlist:
                kids = self._children(job_id)
                if all(k.status.terminal for k in kids):
                    await self._playlist_finished(job, t, kids)
                    continue
            elif job.status.terminal:
                if job.status is JobStatus.DONE and job.method == "playlist":
                    t.playlist = True  # now follow its videos
                    self._save_tracked()
                    continue
                await self._finished(job, t)
                continue
            if time.monotonic() < self._quiet_until or not t.message:
                continue
            text = self._playlist_text(job) if t.playlist else progress_text(job)
            if text != t.last_text and time.monotonic() - t.last_edit >= max(MIN_EDIT_SECONDS, live):
                t.last_text, t.last_edit = text, time.monotonic()
                markup = None if t.playlist else _buttons([("✖️ Cancel", f"x:{job_id}")])
                await self._edit(t.chat, t.message, text, markup)

    async def _finished(self, job: Job, t: Tracked) -> None:
        self._tracked.pop(job.id, None)
        self._save_tracked()
        if job.status is JobStatus.CANCELLED and t.message:
            # Cancelled from here or on the PC: no need to buzz.
            await self._edit(t.chat, t.message, finished_text(job), _buttons([("↻ Retry", f"r:{job.id}")]))
            return
        if t.message:
            await self._try("deleteMessage", {"chat_id": t.chat, "message_id": t.message})
        text = finished_text(job)
        markup = None
        if job.status is JobStatus.FAILED:
            markup = _buttons([("↻ Retry", f"r:{job.id}")])
        elif job.method == "already downloaded":
            markup = _buttons([("⬇️ Download again", f"r:{job.id}")])
        if job.status is JobStatus.DONE and job.method != "already downloaded" and job.files:
            if await self._send_media(job, t, text):
                return
        await self._send(t.chat, text, reply_to=t.reply_to, markup=markup)

    async def _send_media(self, job: Job, t: Tracked, caption: str) -> bool:
        """The mp3 itself when it's small enough, else a frame of the video."""
        f = Path(job.files[0])
        if not f.is_file():
            return False
        params: dict[str, Any] = {"chat_id": t.chat, "caption": caption[:1000], "parse_mode": "HTML"}
        if t.reply_to:
            params["reply_parameters"] = {"message_id": t.reply_to, "allow_sending_without_reply": True}
        if job.options.quality == "audio":
            if f.stat().st_size <= UPLOAD_LIMIT:
                sent = await self._try("sendAudio", {**params, "title": job_name(job, 60)},
                                       files={"audio": (f.name, await asyncio.to_thread(f.read_bytes))})
                return sent is not None
            params["caption"] += "\n(Too big for Telegram's 50 MB limit; it's on the PC.)"
        thumb = self.settings.data_dir / "thumbs" / f"{job.id}.jpg"
        if not thumb.is_file() and self.settings.ffmpeg:
            from .remux import snapshot

            try:
                await snapshot(self.settings.ffmpeg, f, thumb)
            except OSError:
                pass
        if not thumb.is_file():
            if params["caption"] != caption:
                await self._send(t.chat, params["caption"], reply_to=t.reply_to)
                return True
            return False
        sent = await self._try("sendPhoto", params, files={"photo": ("thumb.jpg", thumb.read_bytes())})
        return sent is not None

    async def _playlist_finished(self, job: Job, t: Tracked, kids: list[Job]) -> None:
        self._tracked.pop(job.id, None)
        self._save_tracked()
        if t.message:
            await self._try("deleteMessage", {"chat_id": t.chat, "message_id": t.message})
        done = sum(k.status is JobStatus.DONE for k in kids)
        failed = [k for k in kids if k.status in (JobStatus.FAILED, JobStatus.CANCELLED)]
        drm = sum(k.status is JobStatus.DRM for k in kids)
        lines = [f"{'✅' if not failed and not drm else '📃'} <b>{_e(job_name(job))}</b>",
                 f"{done} of {len(kids)} saved"]
        if failed:
            lines.append(f"{len(failed)} failed: " + ", ".join(_e(job_name(k, 40)) for k in failed[:5])
                         + ("…" if len(failed) > 5 else ""))
        if drm:
            lines.append(f"{drm} DRM-protected (can't be saved)")
        markup = _buttons([(f"↻ Retry {len(failed)} failed", f"rp:{job.id}")]) if failed else None
        await self._send(t.chat, "\n".join(lines), reply_to=t.reply_to, markup=markup)
