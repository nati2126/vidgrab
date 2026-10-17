from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

import vidgrab.telegram as tgmod
from tests.test_jobs import FakeBrowser, make_runner, wait_terminal
from vidgrab.api import create_app
from vidgrab.jobs import JobManager
from vidgrab.models import JobStatus
from vidgrab.store import JobStore
from vidgrab.telegram import TelegramBridge, extract_urls, parse_quality

TOKEN = "123456789:AAHfakefakefakefakefakefakefakefake1"
ME, STRANGER = 1001, 2002


class FakeTelegram:
    """Just enough of the Bot API to play the phone's side."""

    def __init__(self) -> None:
        self.pending: list[dict] = []
        self.calls: list[tuple[str, dict]] = []
        self.next_id = 1
        self.transport = httpx.MockTransport(self.handle)

    def _update(self, **kind) -> None:
        self.next_id += 1
        self.pending.append({"update_id": 500 + self.next_id, **kind})

    def message(self, chat: int, text: str = "", **extra) -> int:
        mid = self.next_id
        self._update(message={"message_id": mid, "chat": {"id": chat, "type": "private"},
                              "from": {"id": chat, "first_name": "Nati" if chat == ME else "Eve"},
                              "text": text, **extra})
        return mid

    def press(self, data: str, chat: int = ME, message_id: int = 1) -> None:
        self._update(callback_query={"id": f"cq{self.next_id}", "from": {"id": chat}, "data": data,
                                     "message": {"message_id": message_id, "chat": {"id": chat}}})

    async def handle(self, request: httpx.Request) -> httpx.Response:
        token, method = request.url.path.removeprefix("/bot").split("/")
        if token != TOKEN:
            return httpx.Response(401, json={"ok": False, "error_code": 401, "description": "Unauthorized"})
        if request.headers.get("content-type", "").startswith("multipart/"):
            body = {"multipart": request.content.decode("utf-8", "replace")}
        else:
            body = json.loads(request.content or b"{}")
        if method == "getMe":
            return httpx.Response(200, json={"ok": True, "result": {"id": 1, "is_bot": True, "username": "my_vidgrab_bot"}})
        if method == "getUpdates":
            offset = body.get("offset") or 0
            self.pending = [u for u in self.pending if u["update_id"] >= offset]
            if not self.pending:
                await asyncio.sleep(0.02)  # a (very short) long poll
            return httpx.Response(200, json={"ok": True, "result": list(self.pending)})
        self.calls.append((method, body))
        if method.startswith("send"):
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 9000 + len(self.calls)}})
        return httpx.Response(200, json={"ok": True, "result": True})

    def sent(self, *methods: str) -> list[dict]:
        methods = methods or ("sendMessage",)
        return [b for m, b in self.calls if m in methods]

    async def wait_for(self, check, timeout: float = 8.0):
        for _ in range(int(timeout / 0.01)):
            if result := check():
                return result
            await asyncio.sleep(0.01)
        raise AssertionError(f"timed out; calls: {[(m, str(b)[:120]) for m, b in self.calls]}")

    async def wait_text(self, needle: str, *methods: str) -> dict:
        def find():
            for m, b in self.calls:
                if (not methods or m in methods) and needle in (b.get("text") or b.get("multipart") or ""):
                    return b
            return None

        return await self.wait_for(find)


@pytest.fixture
async def setup(settings, monkeypatch):
    monkeypatch.setattr(tgmod, "TICK_SECONDS", 0.05)
    monkeypatch.setattr(tgmod, "MIN_EDIT_SECONDS", 0.0)
    store = JobStore(settings.db_path)
    behaviour = {"https://x/bad": "none", "https://x/slow": "until_cancelled", "https://x/list": "playlist"}
    m = JobManager(settings, store, FakeBrowser(), runner=make_runner(settings, behaviour))
    m.behaviour = behaviour
    await m.start()
    tg = FakeTelegram()
    bridge = TelegramBridge(settings, m, api="https://tg.test", transport=tg.transport)
    yield m, bridge, tg
    await bridge.stop()
    await m.stop()
    store.close()


async def paired(bridge: TelegramBridge, tg: FakeTelegram) -> None:
    code = (await bridge.connect(TOKEN))["code"]
    tg.message(ME, code)
    await tg.wait_text("Paired")
    tg.calls.clear()


def test_extract_urls():
    assert extract_urls({"text": "look https://site.tv/v/1?a=b, and (https://other.net/x)."}) == [
        "https://site.tv/v/1?a=b", "https://other.net/x"]
    shared = {"text": "Great clip", "entities": [{"type": "text_link", "offset": 0, "length": 5, "url": "https://a.b/c"}]}
    assert extract_urls(shared) == ["https://a.b/c"]
    assert extract_urls({"caption": "https://a.b/c https://a.b/c"}) == ["https://a.b/c"]
    assert extract_urls({"text": "ftp://x/y javascript:alert(1) hello"}) == []


def test_parse_quality():
    assert parse_quality("720 https://a.b/c") == "720"
    assert parse_quality("https://a.b/1080/c 480p") == "480"  # numbers inside the link don't count
    assert parse_quality("4K https://a.b/c") == "2160"
    assert parse_quality("audio https://a.b/c") == "audio"
    assert parse_quality("mp3: https://a.b/c") == "audio"
    assert parse_quality("https://a.b/c") is None
    assert parse_quality("123 https://a.b/c") is None


async def test_pairing(setup):
    m, bridge, tg = setup
    with pytest.raises(ValueError, match="doesn't look like"):
        await bridge.connect("nope")
    with pytest.raises(ValueError, match="doesn't know"):
        await bridge.connect("123456789:AAHwrongwrongwrongwrongwrongwrong12")

    state = await bridge.connect(TOKEN)
    assert state["bot"] == "my_vidgrab_bot" and not state["paired"] and len(state["code"]) == 6
    assert "token" not in json.dumps(state)
    await tg.wait_for(lambda: tg.sent("setMyCommands"))

    tg.message(ME, "https://x/early")  # before pairing: not downloaded
    await tg.wait_text("6-digit code")
    assert not m.list()

    tg.message(ME, f"my code is {state['code']}")
    await tg.wait_text("Paired")
    assert bridge.state()["paired"] and bridge.state()["owner_name"] == "Nati" and bridge.state()["code"] is None

    # Strangers who find the bot are ignored, and so are their links and buttons.
    tg.calls.clear()
    tg.message(STRANGER, "https://x/theirs")
    tg.press("x:whatever", chat=STRANGER)
    tg.message(ME, "hello")  # a marker: once this is answered, the stranger's updates were handled
    await tg.wait_text("Send or share")
    assert not m.list() and all(b.get("chat_id") in (ME, None) for _, b in tg.calls if "chat_id" in b)


async def test_link_shows_progress_then_the_result(setup):
    m, bridge, tg = setup
    await paired(bridge, tg)
    mid = tg.message(ME, "720 https://x/clip")
    progress = await tg.wait_text("⬇️")
    assert progress["disable_notification"] is True
    assert progress["reply_parameters"]["message_id"] == mid
    assert progress["reply_markup"]["inline_keyboard"][0][0]["callback_data"].startswith("x:")
    job = m.list()[0]
    assert job.options.quality == "720"

    done = await tg.wait_text("✅", "sendPhoto", "sendMessage")  # a frame of the video, when ffmpeg is here
    assert tg.sent("deleteMessage")  # the progress message makes way for the result (so the phone buzzes)
    assert "Title" in (done.get("text") or done.get("multipart"))
    assert (await wait_terminal(m, job.id)).status is JobStatus.DONE

    tg.calls.clear()
    tg.message(ME, "720 https://x/clip")  # again, same quality
    await tg.wait_text("Already downloaded")
    again = tg.sent()[-1]
    assert again["reply_markup"]["inline_keyboard"][0][0]["text"].endswith("Download again")


async def test_failure_offers_retry(setup):
    m, bridge, tg = setup
    await paired(bridge, tg)
    tg.message(ME, "https://x/bad")
    failed = await tg.wait_text("Couldn't download")
    button = failed["reply_markup"]["inline_keyboard"][0][0]
    assert button["callback_data"].startswith("r:")

    m.behaviour["https://x/bad"] = "ok"  # the site works again
    tg.calls.clear()
    tg.press(button["callback_data"], message_id=4242)
    await tg.wait_text("✅", "sendPhoto", "sendMessage")
    assert tg.sent("answerCallbackQuery")[0]["text"].startswith("Trying again")


async def test_cancel_button(setup):
    m, bridge, tg = setup
    await paired(bridge, tg)
    tg.message(ME, "https://x/slow")
    progress = await tg.wait_text("⬇️")
    tg.press(progress["reply_markup"]["inline_keyboard"][0][0]["callback_data"])
    cancelled = await tg.wait_text("Cancelled", "editMessageText")
    assert cancelled["reply_markup"]["inline_keyboard"][0][0]["callback_data"].startswith("r:")
    assert m.list()[0].status is JobStatus.CANCELLED


async def test_status_and_recent(setup, settings):
    m, bridge, tg = setup
    await paired(bridge, tg)
    tg.message(ME, "/status")
    status = await tg.wait_text("free on the PC")
    assert "Nothing is downloading" in status["text"]

    ok = m.submit("https://x/clip")
    bad = m.submit("https://x/bad")
    await wait_terminal(m, ok.id)
    await wait_terminal(m, bad.id)
    tg.message(ME, "/recent")
    recent = await tg.wait_text("❌")
    assert "✅" in recent["text"]
    assert [b[0]["callback_data"] for b in recent["reply_markup"]["inline_keyboard"]] == [f"r:{bad.id}"]


async def test_playlist_gets_one_summary(setup):
    m, bridge, tg = setup
    await paired(bridge, tg)
    tg.message(ME, "https://x/list")
    summary = await tg.wait_text("2 of 2 saved")
    assert "My list" in summary["text"]
    assert not tg.sent("sendPhoto")  # no message per video


async def test_audio_is_sent_to_the_phone(setup):
    m, bridge, tg = setup
    await paired(bridge, tg)
    tg.message(ME, "audio https://x/song")
    await tg.wait_for(lambda: tg.sent("sendAudio"))
    assert m.list()[0].options.quality == "audio"


async def test_wrong_codes_get_a_new_code(setup):
    _, bridge, tg = setup
    code = (await bridge.connect(TOKEN))["code"]
    wrong = f"{(int(code) + 1) % 1_000_000:06d}"
    for _ in range(5):
        tg.message(STRANGER, wrong)
    await tg.wait_for(lambda: len(tg.sent()) >= 5)
    assert bridge.state()["code"] != code and not bridge.state()["paired"]


async def test_pairing_survives_restart_and_disconnect_forgets(setup, settings):
    m, bridge, tg = setup
    await paired(bridge, tg)
    await bridge.stop()

    again = TelegramBridge(settings, m, api="https://tg.test", transport=tg.transport)
    assert again.state()["paired"] and again.state()["bot"] == "my_vidgrab_bot"
    await again.disconnect()
    assert not again.state()["connected"] and not (settings.data_dir / "telegram.json").exists()


def test_api_endpoints(settings):
    store = JobStore(settings.db_path)
    m = JobManager(settings, store, FakeBrowser(), runner=make_runner(settings, {}))
    with TestClient(create_app(settings, manager=m), base_url="http://127.0.0.1") as client:
        assert client.get("/api/telegram").json()["connected"] is False
        r = client.put("/api/telegram", json={"token": "not a token"})
        assert r.status_code == 400 and "doesn't look like" in r.json()["detail"]
        assert client.delete("/api/telegram").json()["connected"] is False
    store.close()


async def test_progress_messages_survive_a_restart(setup, settings):
    m, bridge, tg = setup
    await paired(bridge, tg)
    tg.message(ME, "https://x/slow")
    await tg.wait_text("⬇️")
    await bridge.stop()  # vidgrab quits mid-download...

    again = TelegramBridge(settings, m, api="https://tg.test", transport=tg.transport)
    await again.start()  # ...and starts again: the download still gets its reply
    tg.calls.clear()
    m.cancel(m.list()[0].id)
    await tg.wait_text("Cancelled", "editMessageText")
    await again.stop()
