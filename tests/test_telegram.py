from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.test_jobs import FakeBrowser, make_runner, wait_terminal
from vidgrab.api import create_app
from vidgrab.jobs import JobManager
from vidgrab.store import JobStore
from vidgrab.telegram import TelegramBridge, extract_urls

TOKEN = "123456789:AAHfakefakefakefakefakefakefakefake1"
ME, STRANGER = 1001, 2002


class FakeTelegram:
    """Just enough of the Bot API: getMe, getUpdates, sendMessage."""

    def __init__(self) -> None:
        self.pending: list[dict] = []
        self.sent: list[dict] = []
        self.next_id = 1
        self.transport = httpx.MockTransport(self.handle)

    def message(self, chat: int, text: str = "", **extra) -> int:
        mid = self.next_id
        self.next_id += 1
        self.pending.append({"update_id": 500 + mid, "message": {
            "message_id": mid, "chat": {"id": chat, "type": "private"},
            "from": {"id": chat, "first_name": "Nati" if chat == ME else "Eve"}, "text": text, **extra}})
        return mid

    async def handle(self, request: httpx.Request) -> httpx.Response:
        token, method = request.url.path.removeprefix("/bot").split("/")
        if token != TOKEN:
            return httpx.Response(401, json={"ok": False, "error_code": 401, "description": "Unauthorized"})
        body = json.loads(request.content or b"{}")
        if method == "getMe":
            return httpx.Response(200, json={"ok": True, "result": {"id": 1, "is_bot": True, "username": "my_vidgrab_bot"}})
        if method == "getUpdates":
            offset = body.get("offset") or 0
            self.pending = [u for u in self.pending if u["update_id"] >= offset]
            if not self.pending:
                await asyncio.sleep(0.02)  # a (very short) long poll
            return httpx.Response(200, json={"ok": True, "result": list(self.pending)})
        if method == "sendMessage":
            self.sent.append(body)
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 9000 + len(self.sent)}})
        return httpx.Response(404, json={"ok": False, "error_code": 404, "description": "Not Found"})

    async def wait_sent(self, n: int, timeout: float = 5.0) -> list[dict]:
        for _ in range(int(timeout / 0.01)):
            if len(self.sent) >= n:
                return self.sent
            await asyncio.sleep(0.01)
        raise AssertionError(f"only {len(self.sent)} replies: {self.sent}")


@pytest.fixture
async def setup(settings):
    store = JobStore(settings.db_path)
    m = JobManager(settings, store, FakeBrowser(), runner=make_runner(settings, {"https://x/bad": "none"}))
    await m.start()
    tg = FakeTelegram()
    bridge = TelegramBridge(settings, m, api="https://tg.test", transport=tg.transport)
    yield m, bridge, tg
    await bridge.stop()
    await m.stop()
    store.close()


def test_extract_urls():
    assert extract_urls({"text": "look https://site.tv/v/1?a=b, and (https://other.net/x)."}) == [
        "https://site.tv/v/1?a=b", "https://other.net/x"]
    shared = {"text": "Great clip", "entities": [{"type": "text_link", "offset": 0, "length": 5, "url": "https://a.b/c"}]}
    assert extract_urls(shared) == ["https://a.b/c"]
    assert extract_urls({"caption": "https://a.b/c https://a.b/c"}) == ["https://a.b/c"]
    assert extract_urls({"text": "ftp://x/y javascript:alert(1) hello"}) == []


async def test_pair_then_links_download_and_get_a_reply(setup):
    m, bridge, tg = setup
    with pytest.raises(ValueError, match="doesn't look like"):
        await bridge.connect("nope")
    with pytest.raises(ValueError, match="doesn't know"):
        await bridge.connect("123456789:AAHwrongwrongwrongwrongwrongwrong12")

    state = await bridge.connect(TOKEN)
    assert state["bot"] == "my_vidgrab_bot" and not state["paired"] and len(state["code"]) == 6
    assert "token" not in json.dumps(state)

    # Before pairing, links are not downloaded.
    tg.message(ME, "https://x/early")
    await tg.wait_sent(1)
    assert "code" in tg.sent[-1]["text"] and not m.list()

    tg.message(ME, f"my code is {state['code']}")
    await tg.wait_sent(2)
    assert "Paired" in tg.sent[-1]["text"]
    assert bridge.state()["paired"] and bridge.state()["owner_name"] == "Nati" and bridge.state()["code"] is None

    mid = tg.message(ME, "https://x/clip")
    await tg.wait_sent(4)  # "Downloading…", then "Done"
    replies = {s["text"].split(":")[0].rstrip("…") for s in tg.sent[2:4]}
    assert replies == {"Downloading", "Done"}
    assert all(s["reply_parameters"]["message_id"] == mid for s in tg.sent[2:4])
    job = m.list()[0]
    assert job.url == "https://x/clip" and (await wait_terminal(m, job.id)).status == "done"

    tg.message(ME, "https://x/bad")
    await tg.wait_sent(6)
    assert tg.sent[-1]["text"].startswith("Couldn't download")

    # Strangers who find the bot are ignored, and so is their link.
    n_jobs, n_sent = len(m.list()), len(tg.sent)
    tg.message(STRANGER, "https://x/theirs")
    tg.message(ME, "hello")  # a marker: once this is answered, the stranger's message was handled
    await tg.wait_sent(n_sent + 1)
    assert len(m.list()) == n_jobs and tg.sent[-1]["chat_id"] == ME


async def test_wrong_codes_get_a_new_code(setup):
    _, bridge, tg = setup
    code = (await bridge.connect(TOKEN))["code"]
    wrong = f"{(int(code) + 1) % 1_000_000:06d}"
    for i in range(5):
        tg.message(STRANGER, wrong)
    await tg.wait_sent(5)
    assert bridge.state()["code"] != code and not bridge.state()["paired"]


async def test_pairing_survives_restart_and_disconnect_forgets(setup, settings):
    m, bridge, tg = setup
    code = (await bridge.connect(TOKEN))["code"]
    tg.message(ME, code)
    await tg.wait_sent(1)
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
