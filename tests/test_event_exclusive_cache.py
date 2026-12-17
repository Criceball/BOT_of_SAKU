"""イベント排他・履歴キャッシュ・送信ボタンの回帰テスト。"""

import os
import unittest
from pathlib import Path

os.environ.setdefault("WEB_ACCESS_KEY", "test-access-key")
os.environ.setdefault("GROQ_API_KEY", "test")
os.environ.setdefault("FISH_API_KEY", "test")

from services.stage import Stage, StageError

ITEMS = [{"q": "Q", "options": ["a", "b", "c", "d"], "answer": 1, "why": "why"}]
ROOT = Path(__file__).resolve().parent.parent


class EventExclusiveTest(unittest.TestCase):
    def test_quiz_blocks_other_events_until_reveal_ends(self):
        s = Stage()
        s.start_quiz(0, ITEMS, duration=60)
        for start in (lambda: s.start_oogiri(10, ["お題"]),
                      lambda: s.start_poll(10, "質問", ["a", "b"]),
                      lambda: s.superchat("u", "a", "500", 10)):
            with self.assertRaises(StageError):
                start()
        s.end_quiz(now=60)
        # 正解表示中（12秒）も次のイベントは始めない（画面で重なるため）
        with self.assertRaises(StageError):
            s.start_oogiri(65, ["お題"])
        s.start_oogiri(73, ["お題"])
        self.assertEqual(s.active_event(80), "oogiri")

    def test_oogiri_poll_superchat_block_each_other(self):
        s = Stage()
        s.start_oogiri(0, ["お題"], duration=120)
        with self.assertRaises(StageError):
            s.start_quiz(10, ITEMS)
        with self.assertRaises(StageError):
            s.superchat("u", "a", "500", 10)
        s.end_oogiri()
        s.start_poll(20, "質問", ["a", "b"], duration=60)
        with self.assertRaises(StageError):
            s.start_oogiri(30, ["お題"])
        s.end_poll()
        s.superchat("u", "a", "500", 40)
        # スパチャのカード表示中（9秒）は他のイベントも、重ねてのスパチャも始めない
        with self.assertRaises(StageError):
            s.start_quiz(45, ITEMS)
        with self.assertRaises(StageError):
            s.superchat("v", "b", "500", 45)
        s.start_quiz(50, ITEMS)
        self.assertEqual(s.active_event(55), "quiz")

    def test_expired_event_does_not_block(self):
        s = Stage()
        s.start_quiz(0, ITEMS, duration=60)
        # 終了処理が遅れていても、制限時間を過ぎていれば次を始められる
        s.start_oogiri(61, ["お題"])
        self.assertEqual(s.active_event(62), "oogiri")


class HistoryCacheTest(unittest.TestCase):
    def test_history_loaded_once_and_feed_diff(self):
        try:
            from web_talk import server
        except ImportError as e:
            raise unittest.SkipTest(f"依存がありません: {e.name}")
        old_loaded = server._chat_history_loaded
        try:
            server._chat_history_loaded = False
            added = server.load_chat_history(
                [{"discord_id": "9001", "name": "A", "text": "履歴キャッシュ確認", "at": 100}])
            self.assertTrue(server.chat_history_loaded())
            # 2回目は80件を読み直さない（キャッシュ保持）
            again = server.load_chat_history(
                [{"discord_id": "9002", "name": "B", "text": "読み直し分", "at": 200}])
            self.assertEqual(again, 0)
            texts = [e["text"] for e in server.chat_buffer.snapshot()]
            self.assertIn("履歴キャッシュ確認", texts)
            self.assertNotIn("読み直し分", texts)
            self.assertGreaterEqual(added, 0)
        finally:
            server._chat_history_loaded = old_loaded


class SendButtonTest(unittest.TestCase):
    def test_send_button_does_not_pass_click_event_as_override(self):
        # $('chatSend').onclick = sendChat だとクリックイベントが override に入り
        # text.trim() で例外になって送信ボタンが無反応になる
        app = (ROOT / "web_talk" / "app.js").read_text()
        self.assertIn("$('chatSend').onclick = () => sendChat();", app)
        self.assertNotIn("$('chatSend').onclick = sendChat;", app)
        # ＋メニューはアイコン部分のタップでも拾える（closest）
        self.assertIn("closest('[data-act]')", app)
        # キーボードを開いたまま＋メニューを開ける（フォーカスを奪わない）
        self.assertIn("$('chatPlus').addEventListener('pointerdown'", app)


if __name__ == "__main__":
    unittest.main()
