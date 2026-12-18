"""通知の出し分け・リンク遷移・クイズ20秒カウントダウンのテスト。"""

import unittest
from pathlib import Path

from services.stage import QUIZ_COUNTDOWN_SHOW_SECONDS, QUIZ_SECONDS, Stage


class ActivityPresenceTest(unittest.TestCase):
    def test_activity_presence_window(self):
        s = Stage()
        self.assertFalse(s.has_activity_presence(100))
        s.note_presence("u1", "a", 100)                    # 通常サイトだけ
        self.assertFalse(s.has_activity_presence(100))
        s.note_presence("u2", "b", 100, activity=True)     # アクティビティ内
        self.assertTrue(s.has_activity_presence(100))
        self.assertTrue(s.has_activity_presence(120))      # 20秒以内
        self.assertFalse(s.has_activity_presence(121))     # 離れたら通知に戻る

    def test_web_feed_does_not_clear_activity(self):
        s = Stage()
        s.note_presence("u1", "a", 100, activity=True)
        s.note_presence("u1", "a", 110)                    # 通常サイトの取得が混ざっても
        self.assertTrue(s.has_activity_presence(115))
        self.assertEqual(s.participants(115), {"u1"})


class QuizCountdownTest(unittest.TestCase):
    def test_twenty_seconds_and_show_from_fifteen(self):
        self.assertEqual(QUIZ_SECONDS, 20)
        self.assertEqual(QUIZ_COUNTDOWN_SHOW_SECONDS, 15)
        s = Stage()
        s.start_quiz(0, [{"q": "Q", "options": ["a", "b", "c", "d"],
                          "answer": 1, "why": "理由"}])
        self.assertEqual(s.quiz_view(4)["ends_in"], 16)    # まだ表示しない範囲
        self.assertEqual(s.quiz_view(5)["ends_in"], 15)    # ここから表示
        self.assertEqual(s.quiz_view(5)["countdown_show"], 15)


class WiringTest(unittest.TestCase):
    def test_app_link_opens_external_in_activity(self):
        app = Path("web_talk/app.js").read_text(encoding="utf-8")
        self.assertIn("openExternalLink({ url })", app)
        self.assertIn("openChatLink(card.url, event)", app)
        self.assertIn("openChatLink(url, event)", app)
        self.assertIn("&activity=1", app)
        self.assertIn("QUIZ_COUNTDOWN_SHOW_SECONDS = 15", app)
        self.assertIn("left <= QUIZ_COUNTDOWN_SHOW_SECONDS", app)

    def test_server_and_bot_use_activity_silent(self):
        server = Path("web_talk/server.py").read_text(encoding="utf-8")
        self.assertIn("def discord_silent", server)
        self.assertIn('request.query.get("activity") == "1"', server)
        self.assertIn("send(text, silent=discord_silent(), reply_to_id=reply_to_id)", server)
        bot = Path("bot.py").read_text(encoding="utf-8")
        self.assertNotIn("_color_embed", bot)
        self.assertIn("silent=_stage_server().discord_silent()", bot)
        self.assertIn("番号のリアクションか1〜4を書いて", bot)
        css = Path("web_talk/style.css").read_text(encoding="utf-8")
        self.assertIn("#quizCount.show", css)
        self.assertIn("#quizCount.warning", css)


if __name__ == "__main__":
    unittest.main()
