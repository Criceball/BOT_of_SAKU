"""コード品質改善（リファクタリング）で振る舞いが変わっていないことのテスト。

- HISTORY_LIMIT の同名上書きを用途別に分けたこと（メンション3件・同期履歴80件）
- JST・ログ除外・モデルチェーンの共通化（既定値は従来どおり）
- 予算チェック＋429／502応答、ETag判定の共通化
- beta_post の経路別・stage_action のアクション別ハンドラ
- _beta_reply のパラメータオブジェクト化、bot_drive.get_bytes の削除
"""

import ast
import asyncio
import json
import logging
import os
import re
import time
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

os.environ.setdefault("WEB_ACCESS_KEY", "test-access-key")
os.environ.setdefault("GROQ_API_KEY", "test")
os.environ.setdefault("FISH_API_KEY", "test")
for _proxy_var in ("http_proxy", "https_proxy", "all_proxy", "no_proxy",
                   "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
    os.environ.pop(_proxy_var, None)

ROOT = Path(__file__).resolve().parent.parent

try:
    from services import bot_drive, chat_sync, stage as stage_service
    from services.common import JST, SkipHealthzLog, today_jst
    from services.model_chain import bot_models, web_models
    from web_talk import server
except ImportError as e:  # 依存が無い環境では飛ばす
    if e.name and e.name.split(".")[0] in {"aiohttp", "google", "requests", "groq", "fishaudio", "dotenv"}:
        raise unittest.SkipTest(f"依存がありません: {e.name}")
    raise


class HistoryLimitTest(unittest.TestCase):
    """メンション履歴3件と同期履歴80件が、同名で上書きされ合わないこと。

    bot.py は discord が無い環境では読み込めないので、構文木で確かめる。
    """

    @classmethod
    def setUpClass(cls):
        cls.tree = ast.parse((ROOT / "bot.py").read_text(encoding="utf-8"))

    def assignments(self):
        found = {}
        for node in self.tree.body:
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                target = node.targets[0]
                if isinstance(target, ast.Name) and isinstance(node.value, ast.Constant):
                    found.setdefault(target.id, []).append(node.value.value)
        return found

    def test_limits_are_separate_names(self):
        found = self.assignments()
        self.assertEqual(found.get("MENTION_HISTORY_LIMIT"), [3])
        self.assertEqual(found.get("SYNC_HISTORY_LIMIT"), [80])
        self.assertNotIn("HISTORY_LIMIT", found)

    def test_mention_history_uses_mention_limit(self):
        src = (ROOT / "bot.py").read_text(encoding="utf-8")
        self.assertIn("deque(maxlen=MENTION_HISTORY_LIMIT)", src)
        self.assertIn("channel.history(limit=SYNC_HISTORY_LIMIT)", src)
        self.assertNotIn("HISTORY_LIMIT)", src.replace("MENTION_HISTORY_LIMIT)", "")
                         .replace("SYNC_HISTORY_LIMIT)", ""))


class CommonModuleTest(unittest.TestCase):
    def test_jst_is_plus_nine(self):
        self.assertEqual(JST.utcoffset(None), timedelta(hours=9))
        self.assertRegex(today_jst(), r"^\d{4}-\d{2}-\d{2}$")

    def test_jst_defined_once(self):
        definitions = []
        for path in [ROOT / "bot.py", ROOT / "main.py",
                     *sorted((ROOT / "services").glob("*.py")),
                     *sorted((ROOT / "web_talk").glob("*.py"))]:
            if re.search(r"^JST = ", path.read_text(encoding="utf-8"), re.M):
                definitions.append(path.name)
        self.assertEqual(definitions, ["common.py"])

    def record(self, message):
        return logging.LogRecord("aiohttp.access", logging.INFO, __file__, 1,
                                 message, (), None)

    def test_skip_healthz_only_by_default(self):
        log_filter = SkipHealthzLog()
        self.assertFalse(log_filter.filter(self.record('GET /healthz HTTP/1.1" 200')))
        # main.py 経由では従来どおりフィードの正常応答も残す
        self.assertTrue(log_filter.filter(self.record('GET /api/beta/feed HTTP/1.1" 200')))
        self.assertTrue(log_filter.filter(self.record('GET / HTTP/1.1" 200')))

    def test_skip_feed_success_when_asked(self):
        log_filter = server._SkipHealthzLog()
        self.assertFalse(log_filter.filter(self.record('GET /healthz HTTP/1.1" 200')))
        self.assertFalse(log_filter.filter(self.record('GET /api/beta/feed?since=1 HTTP/1.1" 200')))
        self.assertTrue(log_filter.filter(self.record('GET /api/beta/feed?since=1 HTTP/1.1" 429')))
        self.assertTrue(log_filter.filter(self.record('GET / HTTP/1.1" 200')))


class ModelChainTest(unittest.TestCase):
    def test_bot_defaults(self):
        models = bot_models(lambda key, default: default)
        self.assertEqual(models.model, "openai/gpt-oss-20b")
        self.assertEqual(models.normal_chain, ["openai/gpt-oss-20b", "qwen/qwen3.8-27b"])
        self.assertEqual(models.deep_chain,
                         ["openai/gpt-oss-120b", "openai/gpt-oss-20b", "qwen/qwen3.8-27b"])
        self.assertEqual(models.search_chain, ["openai/gpt-oss-20b", "qwen/qwen3.8-27b"])
        self.assertEqual(models.search_models, ["openai/gpt-oss-20b"])

    def test_web_defaults_keep_120b_first(self):
        # 既定値の食い違い（bot 20b / Web 120b）は使い分けなので統一しない
        models = web_models(lambda key, default: default)
        self.assertEqual(models.model, "openai/gpt-oss-120b")
        self.assertEqual(models.chain,
                         ["openai/gpt-oss-120b", "openai/gpt-oss-20b", "qwen/qwen3.8-27b"])

    def test_env_override_applies_to_both(self):
        env = {"GROQ_MODEL": "custom/model", "GROQ_FALLBACK_MODEL": "custom/fallback"}
        getenv = lambda key, default: env.get(key, default)  # noqa: E731
        self.assertEqual(bot_models(getenv).normal_chain, ["custom/model", "custom/fallback"])
        self.assertEqual(web_models(getenv).chain,
                         ["custom/model", "openai/gpt-oss-20b", "custom/fallback"])

    def test_dead_code_removed(self):
        self.assertFalse(hasattr(bot_drive, "get_bytes"))
        self.assertTrue(callable(bot_drive.get_file))


class FakeRequest:
    def __init__(self, data=None, headers=None, unlimited=False):
        self._data = data or {}
        self.headers = headers or {}
        self.cookies = {}
        self.remote = "203.0.113.1"
        self._unlimited = unlimited

    async def json(self):
        return self._data

    def get(self, key, default=None):
        return self._unlimited if key == "unlimited" else default


def body_of(response):
    return json.loads(response.body.decode("utf-8"))


class ServerStateTestBase(unittest.IsolatedAsyncioTestCase):
    """server のグローバル状態を退避して、テストごとにまっさらにする。"""

    async def asyncSetUp(self):
        self._saved = {
            "stage_state": server.stage_state,
            "chat_buffer": server.chat_buffer,
            "stage_log": list(server.stage_log),
            "stage_next_id": server.stage_next_id,
            "beta": dict(server.beta),
            "web_usage": dict(server.web_usage),
            "discord_bridge": dict(server.discord_bridge),
            "webhook": server.DISCORD_WEBHOOK_URL,
            "limiters": (server.post_limiter, server.action_limiter,
                         server.topic_limiter, server.reaction_limiter),
        }
        server.stage_state = stage_service.Stage()
        server.chat_buffer = chat_sync.ChatBuffer()
        server.stage_log.clear()
        server.stage_next_id = 1
        server.beta.update(log=[], next_id=1, at=0.0, auto_next=0.0, seen=0.0, typing=None)
        server.web_usage.clear()
        server.discord_bridge.clear()
        server.DISCORD_WEBHOOK_URL = ""
        server.post_limiter = chat_sync.RateLimiter(limit=5, window=10)
        server.action_limiter = chat_sync.RateLimiter(limit=10, window=10)
        server.topic_limiter = chat_sync.RateLimiter(limit=3, window=60)
        server.reaction_limiter = chat_sync.RateLimiter(limit=30, window=10)

    async def asyncTearDown(self):
        if server._background_tasks:
            await asyncio.gather(*list(server._background_tasks), return_exceptions=True)
        saved = self._saved
        server.stage_state = saved["stage_state"]
        server.chat_buffer = saved["chat_buffer"]
        server.stage_log[:] = saved["stage_log"]
        server.stage_next_id = saved["stage_next_id"]
        server.beta.clear()
        server.beta.update(saved["beta"])
        server.web_usage.clear()
        server.web_usage.update(saved["web_usage"])
        server.discord_bridge.clear()
        server.discord_bridge.update(saved["discord_bridge"])
        server.DISCORD_WEBHOOK_URL = saved["webhook"]
        (server.post_limiter, server.action_limiter,
         server.topic_limiter, server.reaction_limiter) = saved["limiters"]


class TalkGateTest(ServerStateTestBase):
    async def test_budget_exhausted_is_429_and_does_not_count(self):
        with mock.patch.object(server.model_budget, "any_available", return_value=False):
            error = server._talk_gate(FakeRequest())
        self.assertEqual(error.status, 429)
        self.assertEqual(body_of(error), {"error": "もうあなたとは話したくない"})
        self.assertEqual(dict(server.web_usage), {})

    async def test_daily_limit_is_429(self):
        server.web_usage[("203.0.113.1", server.today())] = server.WEB_DAILY_LIMIT
        with mock.patch.object(server.model_budget, "any_available", return_value=True):
            error = server._talk_gate(FakeRequest())
        self.assertEqual(error.status, 429)
        self.assertIn("今日の利用回数", body_of(error)["error"])

    async def test_success_counts_once_and_refund_returns_it(self):
        request = FakeRequest()
        with mock.patch.object(server.model_budget, "any_available", return_value=True):
            self.assertIsNone(server._talk_gate(request))
        self.assertEqual(server.web_usage[("203.0.113.1", server.today())], 1)
        server._refund_use(request)
        self.assertEqual(server.web_usage[("203.0.113.1", server.today())], 0)

    async def test_without_daily_count_does_not_count(self):
        # 話題提供の経路は1日の回数を使わない
        with mock.patch.object(server.model_budget, "any_available", return_value=True):
            self.assertIsNone(server._talk_gate(FakeRequest(), count_daily=False))
        self.assertEqual(dict(server.web_usage), {})

    async def test_error_responses(self):
        ai = server._ai_error(RuntimeError("boom"))
        self.assertEqual((ai.status, body_of(ai)),
                         (502, {"error": "AIとの通信に失敗しました: boom"}))
        discord = server._discord_error()
        self.assertEqual((discord.status, body_of(discord)),
                         (502, {"error": "Discordとの通信に失敗しました"}))
        drive = server._drive_error(bot_drive.BotDriveError("読めません"))
        self.assertEqual((drive.status, body_of(drive)), (502, {"error": "読めません"}))

    async def test_not_modified_if_match(self):
        matched = server._not_modified_if_match(
            FakeRequest(headers={"If-None-Match": 'W/"abc"'}), "abc", "private")
        self.assertEqual(matched.status, 304)
        self.assertEqual(matched.headers["ETag"], 'W/"abc"')
        self.assertIsNone(server._not_modified_if_match(FakeRequest(), "abc", "private"))


class BetaPostRouteTest(ServerStateTestBase):
    async def post(self, text, name="部員"):
        return await server.beta_post(FakeRequest({"text": text, "name": name}))

    async def test_dash_text_is_shared_without_dash(self):
        # 「-」は外した形でチャットに出て、櫻井は反応しない
        response = await self.post("- 独り言")
        body = body_of(response)
        self.assertEqual(body["kind"], "silent")
        self.assertEqual(body["chat"]["text"], "独り言")
        self.assertEqual([e["text"] for e in server.chat_buffer.snapshot()
                          if e["src"] == "web"], ["独り言"])

    async def test_heading_text_is_silent(self):
        response = await self.post("## 見出しです")
        body = body_of(response)
        self.assertEqual(body["kind"], "silent")
        self.assertEqual(body["chat"]["text"], "## 見出しです")

    async def test_emoji_only_is_reaction_without_chat(self):
        response = await self.post("🎉")
        body = body_of(response)
        self.assertEqual(body["kind"], "reaction")
        self.assertEqual(server.chat_buffer.snapshot(), [])

    async def test_digits_are_superchat(self):
        response = await self.post("100")
        body = body_of(response)
        self.assertEqual(body["kind"], "superchat")
        self.assertIn("chat", body)

    async def test_topic_blocked_during_event(self):
        server.stage_state.start_oogiri(time.time(), ["お題"], participants=set())
        response = await self.post("!話題")
        self.assertEqual(response.status, 409)
        # 門番の順番どおり、連打制限は消費していない
        self.assertEqual(server.topic_limiter.hits, {})

    async def test_stage_command(self):
        started = []

        async def fake_start_quiz(user_key=None, **kwargs):
            started.append(user_key)

        with mock.patch.object(server, "start_quiz_from_web", fake_start_quiz):
            response = await self.post("!クイズ")
        self.assertEqual(body_of(response)["kind"], "command")
        self.assertEqual(len(started), 1)

    async def test_oogiri_answer(self):
        server.stage_state.start_oogiri(time.time(), ["お題"], participants={"other"})
        response = await self.post("私の回答")
        body = body_of(response)
        self.assertEqual(body["kind"], "oogiri_answer")
        self.assertTrue(body["accepted"])

    async def test_normal_chat(self):
        async def fake_beta_reply(name, text, crazy=False, **kwargs):
            return {"id": 7, "text": "はい！", "sentences": [], "crazy": False,
                    "user_chat": {"name": name, "text": text}, "chat": {"name": "AI"}}

        with mock.patch.object(server.model_budget, "any_available", return_value=True), \
                mock.patch.object(server, "beta_reply", fake_beta_reply):
            response = await self.post("こんにちは")
        body = body_of(response)
        self.assertEqual(body["kind"], "chat")
        self.assertEqual(body["reply"], "はい！")
        self.assertEqual(body["remaining"], server.WEB_DAILY_LIMIT - 1)

    async def test_normal_chat_failure_refunds_and_is_502(self):
        async def failing_beta_reply(*args, **kwargs):
            raise RuntimeError("down")

        with mock.patch.object(server.model_budget, "any_available", return_value=True), \
                mock.patch.object(server, "beta_reply", failing_beta_reply):
            response = await self.post("こんにちは")
        self.assertEqual(response.status, 502)
        self.assertEqual(body_of(response)["error"], "AIとの通信に失敗しました: down")
        self.assertEqual(server.web_usage[("203.0.113.1", server.today())], 0)


class StageActionRouteTest(ServerStateTestBase):
    async def act(self, data):
        return await server.stage_action(FakeRequest({"name": "部員", **data}))

    async def test_superchat_and_invalid_amount_status(self):
        response = await self.act({"action": "superchat", "amount": "200"})
        self.assertEqual(body_of(response)["kind"], "superchat")
        # ＋メニュー経由の受け付け不可は従来どおり 409（入力欄経由は 429）
        response = await self.act({"action": "superchat", "amount": "abc"})
        self.assertEqual(response.status, 409)

    async def test_topic_blocked_during_event(self):
        server.stage_state.start_oogiri(time.time(), ["お題"], participants=set())
        response = await self.act({"action": "topic"})
        self.assertEqual(response.status, 409)
        self.assertEqual(server.topic_limiter.hits, {})

    async def test_unknown_action_and_bad_input(self):
        self.assertEqual((await self.act({"action": "nope"})).status, 400)
        response = await self.act({"action": "quiz_answer", "index": "x"})
        self.assertEqual((response.status, body_of(response)["error"]), (400, "入力が違います"))
        response = await self.act({"action": "poll", "question": "q", "options": "ab"})
        self.assertEqual((response.status, body_of(response)["error"]), (400, "選択肢が違います"))

    async def test_react(self):
        response = await self.act({"action": "react", "emoji": "👍"})
        self.assertTrue(body_of(response)["ok"])


class ParameterObjectTest(unittest.TestCase):
    def test_beta_reply_request_defaults(self):
        request = server.BetaReplyRequest("部員", "こんにちは")
        self.assertFalse(request.crazy)
        self.assertIsNone(request.avatar)
        self.assertFalse(request.force_topic)
        self.assertIsNone(request.topic_category)

    def test_poster_identity(self):
        poster = server.poster_identity(FakeRequest(), {"name": " 部員 "})
        self.assertEqual(poster, server.Poster("部員", None, "web:203.0.113.1", None))


if __name__ == "__main__":
    unittest.main()
