"""Send links from your phone: a private Telegram bot that vidgrab reads.

You make the bot with @BotFather and paste its token into Settings. vidgrab
then asks Telegram for the bot's new messages (long polling: nothing on this
PC is opened to the internet). The first chat to send the pairing code shown
in Settings becomes the bot's owner; messages from anyone else are ignored.
Links the owner sends start downloading right away, and the bot replies when
each one finishes or fails.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import socket
from collections import OrderedDict
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from .config import Settings
from .jobs import JobManager
from .models import Job, JobStatus

log = logging.getLogger("vidgrab.telegram")
# httpx logs every request URL at INFO, and the bot token is part of the URL.
logging.getLogger("httpx").setLevel(logging.WARNING)

API = "https://api.telegram.org"
POLL_SECONDS = 50
TOKEN_RE = re.compile(r"^\d{5,}:[A-Za-z0-9_-]{30,}$")
URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
WRONG_CODES_LIMIT = 5  # then a new code, so it can't be guessed
TRACKED_JOBS = 500
HELP = "Send or share a video link here, and vidgrab on your PC downloads it."


class TelegramError(Exception):
    def __init__(self, description: str, code: int | None = None) -> None:
        super().__init__(description)
        self.code = code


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


def _sender_name(message: dict[str, Any]) -> str:
    who = message.get("from") or message.get("chat") or {}
    name = " ".join(x for x in (who.get("first_name"), who.get("last_name")) if x)
    return name or (f"@{who['username']}" if who.get("username") else "you")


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
        self._task: asyncio.Task | None = None
        self._sends: set[asyncio.Task] = set()
        # job id -> (chat, message) it came from, for the "done"/"failed" reply.
        self._origins: OrderedDict[str, tuple[int, int]] = OrderedDict()
        manager.add_listener(self._on_finished)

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
        return self.state()

    # ---- lifecycle -------------------------------------------------------------

    async def start(self) -> None:
        if not self._config or self._task:
            return
        self._client = httpx.AsyncClient(transport=self._transport, timeout=httpx.Timeout(15, read=POLL_SECONDS + 15))
        self._task = asyncio.create_task(self._poll(), name="vidgrab-telegram")
        log.info("Reading links sent to @%s", self._config.get("bot"))

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        if self._sends:
            await asyncio.wait(self._sends, timeout=5)
        if self._client:
            await self._client.aclose()
            self._client = None

    # ---- Telegram --------------------------------------------------------------

    def _scrub(self, text: str) -> str:
        token = self._config.get("token")
        return text.replace(token, "<token>") if token else text

    async def _call(self, method: str, params: dict[str, Any] | None = None, *, token: str | None = None) -> Any:
        token = token or self._config["token"]
        client = self._client or httpx.AsyncClient(transport=self._transport, timeout=15)
        try:
            r = await client.post(f"{self._api}/bot{token}/{method}", json=params or {})
        finally:
            if client is not self._client:
                await client.aclose()
        try:
            body = r.json()
        except ValueError:
            raise TelegramError(f"unexpected reply ({r.status_code})", r.status_code) from None
        if not body.get("ok"):
            raise TelegramError(body.get("description") or "error", body.get("error_code") or r.status_code)
        return body.get("result")

    async def _poll(self) -> None:
        offset: int | None = None
        delay = 2.0
        while True:
            try:
                updates = await self._call("getUpdates", {"timeout": POLL_SECONDS, "offset": offset,
                                                          "allowed_updates": ["message"]})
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
                await asyncio.sleep(delay)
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
                if msg := update.get("message"):
                    try:
                        await self._handle(msg)
                    except Exception:
                        log.exception("Handling a Telegram message failed")

    async def _handle(self, msg: dict[str, Any]) -> None:
        chat = msg.get("chat") or {}
        if chat.get("type") != "private":
            return
        chat_id, text = chat["id"], (msg.get("text") or "").strip()
        owner = self._config.get("owner")
        if owner is None:
            if re.search(rf"\b{self._code}\b", text):
                self._config.update(owner=chat_id, owner_name=_sender_name(msg))
                self._save()
                self._code = None
                log.info("Telegram bot paired with %s", self._config["owner_name"])
                await self._reply(msg, f"Paired with vidgrab on {socket.gethostname()}. {HELP}")
            else:
                if re.fullmatch(r"\d{6}", text):
                    self._wrong_codes += 1
                    if self._wrong_codes >= WRONG_CODES_LIMIT:
                        self._code, self._wrong_codes = self._new_code(), 0
                await self._reply(msg, "Send the 6-digit code shown in vidgrab's Settings on your PC.")
            return
        if chat_id != owner:
            return  # someone else found the bot
        urls = extract_urls(msg)
        if not urls:
            await self._reply(msg, HELP)
            return
        for url in urls:
            job = self.manager.submit(url)
            self._origins[job.id] = (chat_id, msg["message_id"])
            while len(self._origins) > TRACKED_JOBS:
                self._origins.popitem(last=False)
        n = len(urls)
        await self._reply(msg, "Downloading…" if n == 1 else f"Downloading {n} videos…")

    async def _reply(self, msg: dict[str, Any], text: str) -> None:
        await self._send(msg["chat"]["id"], msg.get("message_id"), text)

    async def _send(self, chat_id: int, reply_to: int | None, text: str) -> None:
        params: dict[str, Any] = {"chat_id": chat_id, "text": text[:4000],
                                  "link_preview_options": {"is_disabled": True}}
        if reply_to:
            params["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        try:
            await self._call("sendMessage", params)
        except (TelegramError, httpx.HTTPError) as e:
            log.info("Telegram reply failed: %s", self._scrub(str(e)))

    def _on_finished(self, job: Job) -> None:
        origin = self._origins.get(job.id)
        if origin is None or self._task is None:
            return
        task = asyncio.get_running_loop().create_task(self._send(*origin, finished_text(job)))
        self._sends.add(task)
        task.add_done_callback(self._sends.discard)


def finished_text(job: Job) -> str:
    name = job.title or job.url
    if job.status is JobStatus.DONE:
        if job.method == "playlist":
            return f"{name}: {job.message}"
        if job.method == "already downloaded":
            return f"Already downloaded: {name}"
        return f"Done: {name}" + (f"\n({job.warning})" if job.warning else "")
    if job.status is JobStatus.DRM:
        return f"Can't download {name}: it's DRM-protected."
    return f"Couldn't download {name}: {job.error or 'failed'}"
