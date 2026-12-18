"""クイズ全員選択・大喜利全員回答・返信まわりのテスト。"""
import unittest

from services import chat_sync
from services.stage import Stage

ITEMS = [{"q": "Q", "options": ["a", "b", "c", "d"], "answer": 1, "why": "理由"}]


class QuizAllAnsweredTest(unittest.TestCase):
    def test_all_participants_selected(self):
        s = Stage()
        s.note_presence("u1", "a", 0)
        s.note_presence("u2", "b", 0)
        s.start_quiz(1, ITEMS)
        self.assertFalse(s.quiz_all_answered(2))
        s.answer_quiz("u1", "a", 1, 2)
        self.assertFalse(s.quiz_all_answered(2))
        s.answer_quiz("u2", "b", 0, 3)
        self.assertTrue(s.quiz_all_answered(3))   # 20秒を待たずに終了できる

    def test_twenty_seconds_limit(self):
        s = Stage()
        s.note_presence("u1", "a", 0)
        quiz = s.start_quiz(0, ITEMS)
        self.assertEqual(quiz["ends_at"], 20)
        self.assertIsNotNone(s.answer_quiz("u1", "a", 1, 19))
        self.assertIsNone(s.answer_quiz("u2", "b", 1, 20))   # 20秒経ったら受け付けない
        self.assertIsNone(s.quiz_view(20))

    def test_stale_presence_not_counted(self):
        s = Stage()
        s.note_presence("old", "x", 0)
        s.note_presence("u1", "a", 100)
        s.start_quiz(100, ITEMS)
        self.assertEqual(s.quiz["participants"], {"u1"})

    def test_discord_answerer_joins_participants(self):
        s = Stage()
        s.note_presence("u1", "a", 0)
        s.start_quiz(0, ITEMS)
        s.answer_quiz("discord:9", "d", 1, 1)   # Discord側だけの人
        self.assertFalse(s.quiz_all_answered(1))
        s.answer_quiz("u1", "a", 0, 2)
        self.assertTrue(s.quiz_all_answered(2))

    def test_no_participants_waits_for_timeout(self):
        s = Stage()
        s.start_quiz(0, ITEMS, participants=set())
        self.assertFalse(s.quiz_all_answered(1))

    def test_result_counts_and_names(self):
        s = Stage()
        s.start_quiz(0, ITEMS, participants={"u1", "u2", "u3"})
        s.answer_quiz("u1", "a", 1, 1)
        s.answer_quiz("u2", "b", 0, 1)
        result = s.quiz_result(s.end_quiz(2))
        self.assertEqual(result["counts"], [1, 1, 0, 0])
        self.assertEqual(result["correct_names"], ["a"])
        self.assertEqual(result["wrong_names"], ["b"])
        self.assertEqual(result["answered"], 2)
        self.assertEqual(result["total"], 3)


class OogiriAllAnsweredTest(unittest.TestCase):
    def test_all_answered_ends_early(self):
        s = Stage()
        s.note_presence("u1", "a", 0)
        s.note_presence("u2", "b", 0)
        s.start_oogiri(0, ["お題"])
        self.assertTrue(s.submit_oogiri("u1", "a", "回答1", 5))
        self.assertFalse(s.oogiri_all_answered(5))
        self.assertTrue(s.submit_oogiri("u2", "b", "回答2", 6))
        self.assertTrue(s.oogiri_all_answered(6))

    def test_no_reanswer(self):
        s = Stage()
        s.start_oogiri(0, ["お題"], participants={"u1"})
        self.assertTrue(s.submit_oogiri("u1", "a", "最初", 1))
        self.assertFalse(s.submit_oogiri("u1", "a", "直し", 2))   # 答え直しはできない
        self.assertEqual(s.oogiri["answers"]["u1"]["text"], "最初")


class ReplyTest(unittest.TestCase):
    def test_chat_buffer_reply_to(self):
        buf = chat_sync.ChatBuffer()
        prompt = buf.add("櫻井", "お題です", 0, app=True)
        ans = buf.add("a", "回答", 1, reply_to={"id": prompt["id"], "name": "櫻井",
                                               "text": "お題です", "discord_id": "123"})
        self.assertEqual(ans["reply_to"]["name"], "櫻井")
        self.assertEqual(ans["reply_to"]["discord_id"], "123")
        self.assertIs(buf.find(prompt["id"]), prompt)
        self.assertIs(buf.find(discord_id="123"), None)   # 引用先のIDでは引けない

    def test_history_keeps_reply_to(self):
        buf = chat_sync.ChatBuffer()
        buf.load_history([{
            "name": "a", "text": "回答", "at": 10, "discord_id": "200",
            "reply_to": {"discord_id": "100", "name": "櫻井", "text": "お題"},
        }])
        entry = buf.snapshot()[0]
        self.assertEqual(entry["reply_to"]["text"], "お題")
        self.assertEqual(entry["reply_to"]["discord_id"], "100")

    def test_clean_reply_to_rejects_empty(self):
        self.assertIsNone(chat_sync.clean_reply_to(None))
        self.assertIsNone(chat_sync.clean_reply_to({"name": "a", "text": ""}))
        self.assertIsNone(chat_sync.clean_reply_to("文字列"))


if __name__ == "__main__":
    unittest.main()
