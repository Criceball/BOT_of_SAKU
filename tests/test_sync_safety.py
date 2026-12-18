"""Web同期・リンクプレビューの安全対策の回帰テスト。

- 取得先をIPに固定する（DNS再解決で内部へ向かない）
- 前段プロキシの数だけ X-Forwarded-For を信じる（偽装で回数制限を抜けない）
- リンクプレビューの同時取得数に上限を付ける
- Webhook が成功した投稿を bot 経由で二重に出さない
- Discord が4xxで拒んだ投稿は再送せず捨て、後ろの区切りを止めない
"""

import asyncio
import json
import os
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("WEB_ACCESS_KEY", "test-access-key")
os.environ.setdefault("GROQ_API_KEY", "test")
os.environ.setdefault("FISH_API_KEY", "test")
for _proxy_var in ("http_proxy", "https_proxy", "all_proxy", "no_proxy",
                   "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
    os.environ.pop(_proxy_var, None)

try:
    from aiohttp import web
    from aiohttp.test_utils import TestServer
    from services import chat_sync, link_preview
    from web_talk import server
except ImportError as e:
    if e.name and e.name.split(".")[0] in {"aiohttp", "google", "requests",
                                           "groq", "fishaudio", "dotenv"}:
        raise unittest.SkipTest(f"依存がありません: {e.name}")
    raise


class FakeHTTPException(Exception):
    """discord.HTTPException の代わり（discord.py が無い環境でも動かすため）。"""

    def __init__(self, status):
        super().__init__(f"HTTP {status}")
        self.status = status


def fake_discord_modules():
    mod = types.ModuleType("discord")
    mod.HTTPException = FakeHTTPException
    return mock.patch.dict(sys.modules, {"discord": mod})


class FakeRequest:
    def __init__(self, headers, remote):
        self.headers = headers
        self.remote = remote


class ClientIdTest(unittest.TestCase):
    def test_default_ignores_forwarded_for(self):
        req = FakeRequest({"X-Forwarded-For": "6.6.6.6"}, "10.0.0.5")
        with mock.patch.object(server, "TRUSTED_PROXY_COUNT", 0):
            self.assertEqual(server.client_id(req), "10.0.0.5")

    def test_trusted_proxy_uses_nth_from_right(self):
        req = FakeRequest({"X-Forwarded-For": "6.6.6.6, 203.0.113.9"}, "10.0.0.5")
        with mock.patch.object(server, "TRUSTED_PROXY_COUNT", 1):
            self.assertEqual(server.client_id(req), "203.0.113.9")
        with mock.patch.object(server, "TRUSTED_PROXY_COUNT", 2):
            self.assertEqual(server.client_id(req), "6.6.6.6")

    def test_too_few_hops_falls_back_to_remote(self):
        req = FakeRequest({"X-Forwarded-For": "203.0.113.9"}, "10.0.0.5")
        with mock.patch.object(server, "TRUSTED_PROXY_COUNT", 2):
            self.assertEqual(server.client_id(req), "10.0.0.5")


class LinkPreviewLimitTest(unittest.IsolatedAsyncioTestCase):
    async def test_busy_server_returns_no_card_without_fetching(self):
        fetched = []

        async def fake_fetch(url):
            fetched.append(url)
            return {"title": "x"}

        url = "https://example.com/busy-" + str(id(self))
        req = _request_for(url)
        with mock.patch.object(server, "_link_preview_slots", asyncio.Semaphore(0)), \
                mock.patch.object(server, "_fetch_link_preview", fake_fetch):
            resp = await server.link_preview_api(req)
        self.assertEqual(json.loads(resp.text), {"preview": None})
        self.assertEqual(fetched, [])
        self.assertNotIn(url, server._link_preview_cache)   # 混雑時はキャッシュしない

    async def test_fetch_is_pinned_to_checked_address(self):
        # 検証で許可したIP（127.0.0.1）へだけつなぐ。名前 pinned.test は DNS では引けない
        async def handle(request):
            return web.Response(text="<title>固定された先</title>", content_type="text/html")

        app = web.Application()
        app.router.add_get("/", handle)
        ts = TestServer(app, host="127.0.0.1")
        await ts.start_server()
        try:
            url = f"http://pinned.test:{ts.port}/"
            with mock.patch.object(link_preview, "check_public_url",
                                   lambda u, resolver=None: (u, ["127.0.0.1"])):
                card = await server._fetch_link_preview(url)
        finally:
            await ts.close()
        self.assertIsNotNone(card)
        self.assertEqual(card["title"], "固定された先")


def _request_for(url):
    from aiohttp.test_utils import make_mocked_request
    return make_mocked_request("GET", "/api/link-preview?" + "url=" + url)


class WebhookNoDoublePostTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot_calls = []
        self.saved = (server.DISCORD_WEBHOOK_URL, dict(server.discord_bridge))
        server.discord_bridge.clear()

        async def post_user(text, color=None, silent=True):
            self.bot_calls.append(text)
            return 777

        server.discord_bridge["post_user"] = post_user

    async def asyncTearDown(self):
        server.DISCORD_WEBHOOK_URL = self.saved[0]
        server.discord_bridge.clear()
        server.discord_bridge.update(self.saved[1])

    async def _with_webhook(self, handler, status_fn=None):
        app = web.Application()
        app.router.add_post("/hook", handler)
        ts = TestServer(app, host="127.0.0.1")
        await ts.start_server()
        server.DISCORD_WEBHOOK_URL = f"http://127.0.0.1:{ts.port}/hook"
        try:
            return await server.post_to_discord("櫻井", "本文です")
        finally:
            await ts.close()

    async def test_2xx_with_unparseable_body_is_not_reposted(self):
        async def handler(request):
            return web.Response(text="not json", status=200)

        result = await self._with_webhook(handler)
        self.assertTrue(result)                 # 投稿済み（IDは不明）
        self.assertEqual(self.bot_calls, [])

    async def test_2xx_with_id_returns_id(self):
        async def handler(request):
            return web.json_response({"id": "123456789012345678"}, status=200)

        self.assertEqual(await self._with_webhook(handler), "123456789012345678")
        self.assertEqual(self.bot_calls, [])

    async def test_rejected_webhook_falls_back_to_bot(self):
        async def handler(request):
            return web.Response(text="no", status=500)

        self.assertEqual(await self._with_webhook(handler), 777)
        self.assertEqual(len(self.bot_calls), 1)

    async def test_unreachable_webhook_falls_back_to_bot(self):
        server.DISCORD_WEBHOOK_URL = "http://127.0.0.1:1/hook"   # 接続できない
        self.assertEqual(await server.post_to_discord("櫻井", "本文です"), 777)
        self.assertEqual(len(self.bot_calls), 1)


class AnnouncePermanentErrorTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.saved = dict(server.discord_bridge)
        server.discord_bridge.clear()
        self.saved_announcer = server._announcer
        server._announcer = chat_sync.AnnounceCoalescer()

    async def asyncTearDown(self):
        server.discord_bridge.clear()
        server.discord_bridge.update(self.saved)
        server._announcer = self.saved_announcer

    def _bot_raising(self, exc):
        calls = []

        async def post_bot(text, silent=True, reply_to_id=None):
            calls.append(text)
            if exc is not None and len(calls) == 1:
                raise exc
            return 1

        server.discord_bridge["post_bot"] = post_bot
        return calls

    async def test_4xx_is_dropped_not_retried(self):
        with fake_discord_modules():
            for status in (400, 403, 404):
                calls = self._bot_raising(FakeHTTPException(status))
                self.assertTrue(await server._send_announce("告知"), status)
                self.assertEqual(len(calls), 1)

    async def test_429_and_5xx_are_retried(self):
        with fake_discord_modules():
            for status in (429, 500, 503):
                self._bot_raising(FakeHTTPException(status))
                self.assertFalse(await server._send_announce("告知"), status)

    async def test_timeout_is_retried(self):
        with fake_discord_modules():
            self._bot_raising(asyncio.TimeoutError())
            self.assertFalse(await server._send_announce("告知"))

    async def test_dropped_item_does_not_block_later_announcements(self):
        server._announcer.add("一つ目（拒否される）", 100.0, separate=True)
        server._announcer.add("二つ目", 100.0, separate=True)
        sent = []

        async def post_bot(text, silent=True, reply_to_id=None):
            sent.append(text)
            if text.startswith("一つ目"):
                raise FakeHTTPException(403)
            return 1

        server.discord_bridge["post_bot"] = post_bot
        with fake_discord_modules():
            await server._announce_worker(0)
        self.assertEqual(sent, ["一つ目（拒否される）", "二つ目"])
        self.assertEqual(server._announcer.pending, [])


if __name__ == "__main__":
    unittest.main()
