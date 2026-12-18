"""話題提供の統合テスト（サイト側の接続・出典付与・フォールバック・排他）。"""

import asyncio
import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("WEB_ACCESS_KEY", "test-access-key")
os.environ.setdefault("GROQ_API_KEY", "test")
os.environ.setdefault("FISH_API_KEY", "test")

ROOT = Path(__file__).resolve().parent.parent


def make_card():
    from services.topic import TopicCard
    return TopicCard(
        id="card1", category="game", title="新作ゲーム発表",
        facts="新作ゲームの発売日が発表された。",
        source_name="4Gamer", source_url="https://www.4gamer.net/games/example/001/",
        hook="楽しみですね〜", question="君はどの機種で遊ぶ？",
        expires_at=9999999999.0, created_at=0.0)


def fake_groq(answer="はい。ということで、新作ゲームの発売日が発表されましたよ〜。君はどの機種で遊びますか？"):
    completion = SimpleNamespace(
        usage=SimpleNamespace(total_tokens=10),
        choices=[SimpleNamespace(message=SimpleNamespace(content=answer))])
    calls = []

    def create(**kwargs):
        calls.append(kwargs)
        return completion

    client = SimpleNamespace(chat=SimpleNamespace(
        completions=SimpleNamespace(create=create)))
    return client, calls


class TopicIntegrationTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        try:
            from web_talk import server
        except ImportError as e:
            raise unittest.SkipTest(f"依存がありません: {e.name}")
        self.server = server
        self.old_engine = server.topic_engine
        self.old_client = server.groq_client
        self.old_log = list(server.beta["log"])

    def tearDown(self):
        self.server.topic_engine = self.old_engine
        self.server.groq_client = self.old_client
        self.server.beta["log"] = self.old_log

    async def test_auto_topic_uses_card_and_adds_source_to_chat_only(self):
        server = self.server
        server.topic_engine = SimpleNamespace(
            get_card=AsyncMock(return_value=make_card()))
        server.groq_client, calls = fake_groq()
        entry = await server.beta_reply(None, None)
        # チャット表示には出典が付く
        self.assertIn("出典: 4Gamer https://www.4gamer.net/games/example/001/",
                      entry["text"])
        self.assertEqual(entry["topic"]["category"], "game")
        # 読み上げ文には出典URLを入れない
        spoken = "".join(s["text"] for s in entry["sentences"])
        self.assertNotIn("https://", spoken)
        # カードの事実と指示がGroqへ渡り、検索は強制されない
        prompt = calls[0]["messages"][1]["content"]
        self.assertIn("新作ゲームの発売日が発表された。", prompt)
        self.assertIn("カードにない事実を足さない", prompt)
        self.assertEqual(calls[0].get("tool_choice"), "auto")

    async def test_topic_request_from_user_uses_category(self):
        server = self.server
        engine = SimpleNamespace(get_card=AsyncMock(return_value=make_card()))
        server.topic_engine = engine
        server.groq_client, _ = fake_groq()
        await server.beta_reply("部員", "ゲームの話題ちょうだい")
        engine.get_card.assert_awaited()
        self.assertEqual(engine.get_card.await_args.args[0], "game")

    async def test_fallback_when_no_card(self):
        server = self.server
        server.topic_engine = SimpleNamespace(
            get_card=AsyncMock(return_value=None))
        server.groq_client, calls = fake_groq("はい。ということで、今日もいい天気ですね〜。")
        entry = await server.beta_reply(None, None)
        self.assertNotIn("出典:", entry["text"])
        self.assertIn("話題を出すか", calls[0]["messages"][1]["content"])

    async def test_normal_chat_does_not_take_card(self):
        server = self.server
        engine = SimpleNamespace(get_card=AsyncMock(return_value=make_card()))
        server.topic_engine = engine
        server.groq_client, _ = fake_groq("はい。ということで、元気ですよ〜。")
        await server.beta_reply("部員", "昨日のゲーム楽しかった")
        engine.get_card.assert_not_awaited()


class TopicWiringTest(unittest.TestCase):
    def test_interests_supported_and_example_exists(self):
        from services.bot_drive import SUPPORTED_NAMES
        self.assertIn("interests.txt", SUPPORTED_NAMES)
        self.assertTrue((ROOT / "interests.example.txt").exists())

    def test_plus_menu_has_topic(self):
        html = (ROOT / "web_talk" / "index.html").read_text()
        app = (ROOT / "web_talk" / "app.js").read_text()
        self.assertIn('data-act="topic"', html)
        self.assertIn("話題を振る", html)
        self.assertIn("act === 'topic'", app)

    def test_discord_auto_talk_is_silent_and_topic_command_exists(self):
        bot = (ROOT / "bot.py").read_text()
        # 自発発言は通知なし
        auto = bot.split("async def auto_talk_once")[1].split("@bot.event")[0]
        self.assertIn("silent=_stage_server().discord_silent()", auto)
        self.assertIn('name="topic"', bot)

    def test_topic_action_blocked_during_event(self):
        # 話題提供の門番（イベント中・連打）は _topic_gate に共通化され、
        # 入力欄（!話題）と＋メニューの両方から使われる
        server_src = (ROOT / "web_talk" / "server.py").read_text()
        gate_block = server_src.split("def _topic_gate")[1].split("def _topic_reply_response")[0]
        self.assertIn("active_event", gate_block)
        self.assertIn("topic_limiter", gate_block)
        self.assertEqual(server_src.count("_topic_gate(poster)"), 2)


if __name__ == "__main__":
    unittest.main()
