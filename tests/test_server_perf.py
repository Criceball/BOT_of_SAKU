"""web_talk/server.py の軽量化まわりのテスト。

- 静的ファイルの Cache-Control と ETag / 304
- package・quiz・oogiri の ETag / 304（Drive を読み直さない）
- gzip（テキスト系だけ。ストリーミングは壊さない）
- 入力中インジケーター（beta_feed の typing）
- POST /api/package/reload（クールダウン・同時実行防止）
- 起動時の Drive 読み込みがポート開放を待たせないこと・再試行
"""

import asyncio
import gzip
import json
import os
import threading
import types
import unittest

os.environ["WEB_ACCESS_KEY"] = "test-access-key"
os.environ.setdefault("GROQ_API_KEY", "test")
os.environ.setdefault("FISH_API_KEY", "test")
# テストは外へ出ない。プロキシ設定があるとクライアント作成で落ちる環境があるため外す
for _proxy_var in ("http_proxy", "https_proxy", "all_proxy", "no_proxy",
                   "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
    os.environ.pop(_proxy_var, None)

try:
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
    from services import bot_drive
    from web_talk import server
except ImportError as e:  # 依存が無い環境では飛ばす（Docker では requirements が入る）
    if e.name and e.name.split(".")[0] in {"aiohttp", "google", "requests", "groq", "fishaudio", "dotenv"}:
        raise unittest.SkipTest(f"依存がありません: {e.name}")
    raise

KEY = {"X-Access-Key": "test-access-key"}


def make_app() -> web.Application:
    app = web.Application(middlewares=[server.gzip_middleware, server.require_access_key])
    app.router.add_get("/", server.index)
    app.router.add_get("/{name:style.css|app.js|activity.js}", server.static_file)
    app.router.add_get("/vendor/{name}", server.vendor_file)
    app.router.add_post("/api/package/reload", server.package_reload)
    app.router.add_get("/api/package/manifest", server.package_manifest)
    app.router.add_get("/api/package/file/{name}", server.package_file)
    app.router.add_get("/api/quiz/video", server.quiz_video)
    app.router.add_get("/api/oogiri/bg", server.oogiri_bg)
    app.router.add_get("/api/beta/feed", server.beta_feed)
    app.router.add_post("/api/beta/post", server.beta_post)
    app.router.add_post("/api/client-error", server.client_error)
    return app


def reset_drive_state():
    bot_drive._files = {}
    bot_drive._file_ids = {}
    bot_drive._file_sig = {}
    bot_drive._media = {}
    bot_drive._media_ids = {}
    bot_drive._media_sig = {}
    bot_drive._cache.clear()
    bot_drive._inflight.clear()


class ServerTestBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        reset_drive_state()
        server._gzip_cache.clear()
        server._package_reload_state.update(at=0.0, running=False)
        self._beta = dict(server.beta)
        server.beta.update(log=[], next_id=1, at=0.0, auto_next=0.0, seen=0.0, typing=None)
        self._identity = dict(server.BOT_IDENTITY)
        self.client = TestClient(TestServer(make_app()))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        server.beta.clear()
        server.beta.update(self._beta)
        server.BOT_IDENTITY.clear()
        server.BOT_IDENTITY.update(self._identity)
        reset_drive_state()


class StaticCacheTest(ServerTestBase):
    async def test_vendor_is_immutable_and_gzipped(self):
        resp = await self.client.get("/vendor/jszip.min.js",
                                     headers={"Accept-Encoding": "gzip"},
                                     auto_decompress=False)
        body = await resp.read()
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.headers["Cache-Control"], "public, max-age=2592000, immutable")
        self.assertEqual(resp.headers.get("Content-Encoding"), "gzip")
        raw = (server.ROOT / "vendor" / "jszip.min.js").read_bytes()
        self.assertEqual(gzip.decompress(body), raw)
        self.assertLess(len(body), len(raw) // 2)

    async def test_static_no_cache_and_304(self):
        resp = await self.client.get("/activity.js", headers={"Accept-Encoding": "gzip"},
                                     auto_decompress=False)
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.headers["Cache-Control"], "no-cache")
        etag = resp.headers["ETag"]
        await resp.read()
        resp2 = await self.client.get("/activity.js",
                                      headers={"Accept-Encoding": "gzip", "If-None-Match": etag},
                                      auto_decompress=False)
        self.assertEqual(resp2.status, 304)
        self.assertEqual(await resp2.read(), b"")

    async def test_index_no_cache_and_identity_not_gzipped(self):
        resp = await self.client.get("/", headers={"Accept-Encoding": "identity"},
                                     auto_decompress=False)
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.headers["Cache-Control"], "no-cache")
        self.assertNotIn("Content-Encoding", resp.headers)
        await resp.read()


class PackageCacheTest(ServerTestBase):
    def seed(self):
        manifest = json.dumps({"idle": ["idle1"] * 200}).encode()   # 1KB超（gzip 対象）
        bot_drive._media = {"manifest.json": manifest}
        bot_drive._media_ids = {"manifest.json": "m1", "crazy": "m2"}
        bot_drive._media_sig = {"manifest.json": "v1", "crazy": "v2"}
        bot_drive._files = {"oogiri-bg.png": b"\x89PNG" + b"B" * 2000}
        bot_drive._file_ids = {"oogiri-bg.png": "f1", "quiz.mp4": "f2"}
        bot_drive._file_sig = {"oogiri-bg.png": "v3", "quiz.mp4": "v4"}
        return manifest

    async def test_manifest_etag_304_gzip_and_no_reload(self):
        manifest = self.seed()
        calls = []

        async def fake_reload():
            calls.append(1)
            return {}

        original = bot_drive.reload
        bot_drive.reload = fake_reload
        try:
            resp = await self.client.get("/api/package/manifest",
                                         headers={**KEY, "Accept-Encoding": "gzip"},
                                         auto_decompress=False)
            body = await resp.read()
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers["Cache-Control"], "private, max-age=3600")
            self.assertEqual(resp.headers.get("Content-Encoding"), "gzip")
            self.assertEqual(gzip.decompress(body), manifest)
            etag = resp.headers["ETag"]
            resp2 = await self.client.get("/api/package/manifest",
                                          headers={**KEY, "If-None-Match": etag})
            self.assertEqual(resp2.status, 304)
            self.assertEqual(calls, [])   # リクエストで Drive を読み直さない
        finally:
            bot_drive.reload = original

    async def test_manifest_requires_access_key(self):
        self.seed()
        resp = await self.client.get("/api/package/manifest")
        self.assertEqual(resp.status, 401)

    async def test_package_file_304_before_download_and_unknown_404(self):
        self.seed()
        fetched = []

        async def fake_get(name):
            fetched.append(name)
            return b"\x00\x00\x00\x18ftypmp42" + b"V" * 3000

        original = bot_drive.get_media_async
        bot_drive.get_media_async = fake_get
        try:
            etag = server._etag_header(bot_drive.media_etag("crazy"))
            resp = await self.client.get("/api/package/file/crazy",
                                         headers={**KEY, "If-None-Match": etag})
            self.assertEqual(resp.status, 304)
            self.assertEqual(fetched, [])   # Drive から取る前に 304
            resp = await self.client.get("/api/package/file/crazy", headers=KEY)
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers["Cache-Control"], "private, max-age=3600")
            self.assertEqual(resp.headers["Content-Type"], "video/mp4")
            await resp.read()
            resp = await self.client.get("/api/package/file/知らない名前", headers=KEY)
            self.assertEqual(resp.status, 404)
        finally:
            bot_drive.get_media_async = original

    async def test_quiz_video_and_oogiri_bg_etag(self):
        self.seed()

        async def fake_file(name):
            return b"\x00\x00\x00\x18ftypmp42" + b"Q" * 3000

        original = bot_drive.get_file_async
        bot_drive.get_file_async = fake_file
        try:
            resp = await self.client.get("/api/quiz/video", headers=KEY)
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers["Cache-Control"], "private, max-age=3600")
            etag = resp.headers["ETag"]
            await resp.read()
            resp = await self.client.get("/api/quiz/video",
                                         headers={**KEY, "If-None-Match": etag})
            self.assertEqual(resp.status, 304)
        finally:
            bot_drive.get_file_async = original
        resp = await self.client.get("/api/oogiri/bg", headers=KEY)
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.headers["Cache-Control"], "private, max-age=3600")
        etag = resp.headers["ETag"]
        await resp.read()
        resp = await self.client.get("/api/oogiri/bg", headers={**KEY, "If-None-Match": etag})
        self.assertEqual(resp.status, 304)


class GzipMiddlewareTest(ServerTestBase):
    async def test_streaming_and_small_and_binary_are_not_gzipped(self):
        async def stream(request):
            resp = web.StreamResponse(headers={"Content-Type": "text/plain"})
            await resp.prepare(request)
            await resp.write(b"hello" * 500)
            await resp.write_eof()
            return resp

        async def small(request):
            return web.json_response({"ok": True})

        async def binary(request):
            return web.Response(body=b"V" * 5000, content_type="video/mp4")

        app = web.Application(middlewares=[server.gzip_middleware])
        app.router.add_get("/stream", stream)
        app.router.add_get("/small", small)
        app.router.add_get("/binary", binary)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            for path in ("/stream", "/small", "/binary"):
                resp = await client.get(path, headers={"Accept-Encoding": "gzip"},
                                        auto_decompress=False)
                self.assertEqual(resp.status, 200, path)
                self.assertNotIn("Content-Encoding", resp.headers, path)
                await resp.read()
        finally:
            await client.close()

    def test_accepts_gzip_parsing(self):
        self.assertTrue(server._accepts_gzip("gzip, deflate, br"))
        self.assertFalse(server._accepts_gzip("gzip;q=0, deflate"))
        self.assertFalse(server._accepts_gzip("identity"))
        self.assertTrue(server._accepts_gzip("*"))


class TypingTest(ServerTestBase):
    def fake_groq(self, release: threading.Event | None = None, error: Exception | None = None):
        entered = threading.Event()

        def create(**kwargs):
            entered.set()
            if release is not None:
                release.wait(timeout=5)
            if error is not None:
                raise error
            message = types.SimpleNamespace(content="はい。返事ですよ〜。")
            return types.SimpleNamespace(
                usage=None, choices=[types.SimpleNamespace(message=message)])

        client = types.SimpleNamespace(
            chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=create)))
        return client, entered

    async def test_typing_visible_in_feed_while_generating(self):
        server.set_bot_identity("櫻井", None)
        release = threading.Event()
        client, entered = self.fake_groq(release=release)
        original = server.groq_client
        server.groq_client = client
        try:
            task = asyncio.create_task(server.beta_reply("参加者", "こんにちは"))
            await asyncio.to_thread(entered.wait, 5)
            resp = await self.client.get("/api/beta/feed?since=0", headers=KEY)
            data = await resp.json()
            self.assertEqual(data["typing"], {"name": "櫻井"})
            release.set()
            entry = await task
            self.assertEqual(entry["speaker"], "AI")
            resp = await self.client.get("/api/beta/feed?since=0", headers=KEY)
            data = await resp.json()
            self.assertIsNone(data["typing"])   # 終わったら消える
        finally:
            release.set()
            server.groq_client = original

    async def test_typing_cleared_on_error_and_feed_initial(self):
        resp = await self.client.get("/api/beta/feed?since=-1", headers=KEY)
        self.assertIsNone((await resp.json())["typing"])
        client, _ = self.fake_groq(error=RuntimeError("モデルが失敗"))
        original = server.groq_client
        server.groq_client = client
        try:
            with self.assertRaises(RuntimeError):
                await server.beta_reply("参加者", "こんにちは")
            self.assertIsNone(server.beta_typing_view())
        finally:
            server.groq_client = original


class PackageReloadTest(ServerTestBase):
    async def test_reload_endpoint_counts_cooldown_and_key(self):
        bot_drive._media_ids = {"manifest.json": "m1", "crazy": "m2"}
        bot_drive._media = {"manifest.json": b"{}"}
        calls = []

        async def fake_reload():
            calls.append(1)
            return {"persona.txt": 10}

        original_reload, original_configured = bot_drive.reload, bot_drive.configured
        bot_drive.reload = fake_reload
        bot_drive.configured = lambda: True
        try:
            resp = await self.client.post("/api/package/reload")   # キーなし
            self.assertEqual(resp.status, 401)
            resp = await self.client.post("/api/package/reload", headers=KEY)
            data = await resp.json()
            self.assertEqual(resp.status, 200)
            self.assertTrue(data["ok"])
            self.assertEqual(data["files"], {"persona.txt": 10})
            self.assertEqual(data["counts"]["media"], 2)
            self.assertEqual(data["counts"]["media_lazy"], 1)
            resp = await self.client.post("/api/package/reload", headers=KEY)
            self.assertEqual(resp.status, 429)   # 60秒クールダウン
            self.assertEqual(len(calls), 1)
        finally:
            bot_drive.reload, bot_drive.configured = original_reload, original_configured

    async def test_reload_endpoint_concurrent_is_409(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def fake_reload():
            entered.set()
            await release.wait()
            return {}

        original_reload, original_configured = bot_drive.reload, bot_drive.configured
        bot_drive.reload = fake_reload
        bot_drive.configured = lambda: True
        try:
            first = asyncio.create_task(
                self.client.post("/api/package/reload", headers=KEY))
            await asyncio.wait_for(entered.wait(), 5)
            resp = await self.client.post("/api/package/reload", headers=KEY)
            self.assertEqual(resp.status, 409)
            release.set()
            resp = await first
            self.assertEqual(resp.status, 200)
        finally:
            release.set()
            bot_drive.reload, bot_drive.configured = original_reload, original_configured


class LoadDriveTest(ServerTestBase):
    async def test_load_drive_is_background_and_retries(self):
        attempts = []

        async def flaky_reload():
            attempts.append(1)
            if len(attempts) < 3:
                raise bot_drive.BotDriveError("まだ読めない")
            return {}

        original_reload = bot_drive.reload
        original_configured = bot_drive.configured
        original_delays = server.DRIVE_LOAD_RETRY_DELAYS
        bot_drive.reload = flaky_reload
        bot_drive.configured = lambda: True
        server.DRIVE_LOAD_RETRY_DELAYS = (0, 0, 0)
        try:
            app = web.Application()
            await server.load_drive(app)          # 待たずに戻る（ポート開放を塞がない）
            self.assertIn("drive_task", app)
            await asyncio.wait_for(app["drive_task"], 5)
            self.assertEqual(len(attempts), 3)    # 失敗したら間隔を空けて再試行
        finally:
            bot_drive.reload = original_reload
            bot_drive.configured = original_configured
            server.DRIVE_LOAD_RETRY_DELAYS = original_delays


if __name__ == "__main__":
    unittest.main()


class ReactionSpamTest(ServerTestBase):
    async def test_emoji_rapid_taps_do_not_429(self):
        # 絵文字連打（同じ絵文字10回・別の絵文字8回）で429にならない。
        # 通常発言の連投制限とは別枠で、間引きは throttled で返す。
        server.reaction_limiter.hits.clear()
        server.post_limiter.hits.clear()
        server.stage_state.reaction_last.clear()
        for _ in range(10):
            resp = await self.client.post("/api/beta/post", headers=KEY,
                                          json={"text": "👏", "name": "計測"})
            self.assertEqual(resp.status, 200)
            await resp.read()
        for emoji in ["🎉", "❤️", "😂", "💪", "🔥", "✨", "⭐", "💯"]:
            resp = await self.client.post("/api/beta/post", headers=KEY,
                                          json={"text": emoji, "name": "計測"})
            self.assertEqual(resp.status, 200, emoji)
            await resp.read()

    async def test_client_error_endpoint(self):
        server.client_error_limiter.hits.clear()
        resp = await self.client.post("/api/client-error", headers=KEY,
                                      json={"message": "boom", "source": "window"})
        self.assertEqual(resp.status, 200)
        await resp.read()

    def test_access_log_filter_keeps_errors(self):
        import logging
        f = server._SkipHealthzLog()
        def rec(msg):
            return logging.LogRecord("aiohttp.access", logging.INFO, "", 0, msg, (), None)
        self.assertFalse(f.filter(rec('1.2.3.4 "GET /api/beta/feed?since=0 HTTP/1.1" 200 744')))
        self.assertTrue(f.filter(rec('1.2.3.4 "POST /api/beta/post HTTP/1.1" 429 64')))
        self.assertFalse(f.filter(rec('1.2.3.4 "GET /healthz HTTP/1.1" 200 12')))
