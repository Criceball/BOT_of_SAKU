import os
import unittest

os.environ.setdefault("WEB_ACCESS_KEY", "test-access-key")
os.environ.setdefault("GROQ_API_KEY", "test")
os.environ.setdefault("FISH_API_KEY", "test")

from services import chat_sync
from services.chat_sync import ChatBuffer


class HistoryTest(unittest.TestCase):
    def test_load_history_orders_and_keeps_dash_stripped(self):
        # 「-」始まり（独り言）は除外せず、リアルタイム表示と同じく
        # 「-」を外した本文で履歴に残す
        buf = ChatBuffer()
        added = buf.load_history([
            {"discord_id": "2", "name": "B", "text": "2番目", "at": 200},
            {"discord_id": "1", "name": "A", "text": "1番目", "at": 100},
            {"discord_id": "3", "name": "C", "text": "- 独り言", "at": 300},
            {"discord_id": "4", "name": "櫻井", "text": "返事", "at": 400, "app": True},
            {"discord_id": "5", "name": "D", "text": "－全角の独り言", "at": 500},
            {"discord_id": "6", "name": "E", "text": "-", "at": 600},
        ])
        self.assertEqual(added, 5)
        texts = [e["text"] for e in buf.snapshot()]
        self.assertEqual(texts, ["1番目", "2番目", "独り言", "返事", "全角の独り言"])
        self.assertTrue(buf.snapshot()[3]["app"])

    def test_load_history_excludes_single_emoji(self):
        # 絵文字ちょうど1文字はリアクション扱いで、履歴のチャットには並ばない。
        # 絵文字2文字・文字混じりは通常の発言として残る
        buf = ChatBuffer()
        buf.add("今", "🎉", 50, src="discord", discord_id="0")
        added = buf.load_history([
            {"discord_id": "1", "name": "A", "text": "👏", "at": 100},
            {"discord_id": "2", "name": "B", "text": "<:cat:123456789>", "at": 200},
            {"discord_id": "3", "name": "C", "text": "👏👏", "at": 300},
            {"discord_id": "4", "name": "D", "text": "すごい👏", "at": 400},
            {"discord_id": "5", "name": "E", "text": "- 🎉", "at": 500},
        ])
        self.assertEqual(added, 2)
        self.assertEqual([e["text"] for e in buf.snapshot()], ["👏👏", "すごい👏"])

    def test_history_and_realtime_dedupe_by_discord_id(self):
        buf = ChatBuffer()
        buf.load_history([{"discord_id": "10", "name": "A", "text": "履歴", "at": 100}])
        again = buf.add("A", "履歴", 100, src="discord", discord_id="10")
        self.assertEqual(len(buf.snapshot()), 1)
        self.assertEqual(again["discord_id"], "10")
        # 履歴をもう一度読み込んでも増えない
        buf.load_history([{"discord_id": "10", "name": "A", "text": "履歴", "at": 100}])
        self.assertEqual(len(buf.snapshot()), 1)

    def test_history_merges_before_realtime(self):
        buf = ChatBuffer()
        buf.add("今", "新着", 500, src="web")
        buf.load_history([{"discord_id": "1", "name": "昔", "text": "履歴", "at": 100}])
        self.assertEqual([e["text"] for e in buf.snapshot()], ["履歴", "新着"])
        ids = [e["id"] for e in buf.snapshot()]
        self.assertEqual(ids, sorted(ids))


class RememberTokenTest(unittest.TestCase):
    def test_issue_verify_expire_and_key_change(self):
        try:
            from web_talk import server
        except ImportError as e:
            raise unittest.SkipTest(f"依存がありません: {e.name}")
        old_key, old_dev = server.ACCESS_KEY, server.DEV_ACCESS_KEY
        try:
            server.ACCESS_KEY = "key-one"
            server.DEV_ACCESS_KEY = ""
            token = server.issue_remember_token(False, now=1000)
            body = chat_sync.verify_session(token, server._remember_secret(), 1000 + 60)
            self.assertEqual(body["kind"], "remember")
            self.assertFalse(body["unlimited"])
            # 期限（30日）を過ぎたら失効
            expired = chat_sync.verify_session(
                token, server._remember_secret(), 1000 + server.REMEMBER_TTL_SECONDS + 1)
            self.assertIsNone(expired)
            # アクセスキーを変えると古いトークンは失効する
            server.ACCESS_KEY = "key-two"
            self.assertIsNone(chat_sync.verify_session(token, server._remember_secret(), 1000 + 60))
        finally:
            server.ACCESS_KEY, server.DEV_ACCESS_KEY = old_key, old_dev


class GreetingTest(unittest.TestCase):
    def test_greeting_goes_to_chat_snapshot(self):
        try:
            from web_talk import server
        except ImportError as e:
            raise unittest.SkipTest(f"依存がありません: {e.name}")
        server.stage_state.seen.clear()
        before = len(server.chat_buffer.snapshot())
        greeting = server.stage_greet("入室テスト")
        self.assertIsNotNone(greeting)
        snap = server.chat_buffer.snapshot()
        self.assertEqual(len(snap), before + 1)
        self.assertEqual(snap[-1]["text"], greeting)
        self.assertTrue(snap[-1]["app"])
        # クールダウン中は二重に出ない
        self.assertIsNone(server.stage_greet("入室テスト"))
        self.assertEqual(len(server.chat_buffer.snapshot()), before + 1)


class CustomEmojiTest(unittest.TestCase):
    def test_split_custom_emoji(self):
        parts = chat_sync.split_custom_emoji("やあ<:cat:12345>と<a:dance:67890>!")
        kinds = [k for k, _ in parts]
        self.assertEqual(kinds, ["text", "emoji", "text", "emoji", "text"])
        self.assertEqual(parts[1][1]["url"],
                         "https://cdn.discordapp.com/emojis/12345.png?size=48")
        self.assertTrue(parts[3][1]["animated"])
        self.assertTrue(parts[3][1]["url"].endswith(".gif?size=48"))

    def test_normalize_guild_emojis_filters_bad(self):
        out = chat_sync.normalize_guild_emojis([
            {"id": "12345", "name": "cat", "animated": False},
            {"id": "67890", "name": "dance", "animated": True},
            {"id": "abc", "name": "bad"},
            {"id": "12345", "name": "dup"},
            {"id": "11111", "name": "bad name!"},
        ])
        self.assertEqual([e["code"] for e in out],
                         ["<:cat:12345>", "<a:dance:67890>", "<:badname:11111>"])


if __name__ == "__main__":
    unittest.main()
