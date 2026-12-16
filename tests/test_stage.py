"""services/stage.py の単体テスト。python -m unittest discover -s tests で実行。"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from services.stage import Stage, StageError  # noqa: E402


class StageTest(unittest.TestCase):
    def setUp(self):
        self.stage = Stage()
        self.now = 1_000_000.0

    def test_greeting_once_per_cooldown(self):
        self.assertIn("Aさん", self.stage.note_speaker("A", self.now))
        self.assertIsNone(self.stage.note_speaker("A", self.now + 60))
        self.assertIn("Aさん", self.stage.note_speaker("A", self.now + 31 * 60))

    def test_reaction_gauge_decay_and_full(self):
        result = self.stage.react("u1", "A", "zap", self.now)
        self.assertEqual(result["gauge"], 10)
        with self.assertRaises(StageError):
            self.stage.react("u1", "A", "zap", self.now + 1)   # 連打は止める
        self.assertEqual(self.stage.gauge_value(self.now + 10), 5)   # 時間で下がる
        full = None
        for i in range(20):
            full = self.stage.react(f"u{i + 2}", "B", "zap", self.now + 10)
            if full["full"]:
                break
        self.assertTrue(full["full"])
        self.assertEqual(full["gauge"], 30)   # 満タン後は下がる

    def test_superchat_validation_and_cooldown(self):
        result = self.stage.superchat("u1", "A", 1000, "応援しています", self.now)
        self.assertEqual(result["tier"], "pink")
        with self.assertRaises(StageError):
            self.stage.superchat("u1", "A", 1000, "もう一度", self.now + 1)
        with self.assertRaises(StageError):
            self.stage.superchat("u2", "B", 50, "安すぎ", self.now)
        with self.assertRaises(StageError):
            self.stage.superchat("u2", "B", 500, "", self.now)

    def test_vote_flow(self):
        snap = self.stage.start_vote("次は何する？", ["ラーメン", "踊る", "寝る"], "A", self.now, duration=60)
        self.assertEqual(snap["counts"], [0, 0, 0])
        self.stage.cast_vote("u1", 0, self.now + 1)
        self.stage.cast_vote("u2", 0, self.now + 1)
        snap = self.stage.cast_vote("u1", 1, self.now + 2)   # 入れ直しで変更できる
        self.assertEqual(snap["counts"], [1, 1, 0])
        events = self.stage.tick(self.now + 61)
        self.assertEqual(events[0]["kind"], "vote_result")
        self.assertEqual(set(events[0]["meta"]["winners"]), {"ラーメン", "踊る"})
        with self.assertRaises(StageError):
            self.stage.cast_vote("u3", 0, self.now + 62)

    def test_quiz_first_correct_wins(self):
        snap = self.stage.start_quiz("A", self.now, duration=60)
        self.assertNotIn("answer", snap)   # 答えは見せない
        answer = self.stage.quiz["answer"]
        wrong = (answer + 1) % len(snap["options"])
        self.assertFalse(self.stage.answer_quiz("u1", "A", wrong, self.now + 1)["correct"])
        with self.assertRaises(StageError):
            self.stage.answer_quiz("u1", "A", answer, self.now + 2)   # 1人1回
        result = self.stage.answer_quiz("u2", "B", answer, self.now + 3)
        self.assertTrue(result["correct"])
        self.assertEqual(self.stage.scores["B"], 10)
        self.assertEqual(self.stage.quiz_snapshot(self.now + 4)["winner"], "B")

    def test_quiz_timeout(self):
        self.stage.start_quiz("A", self.now, duration=60)
        events = self.stage.tick(self.now + 61)
        self.assertEqual(events[0]["kind"], "quiz_result")
        self.assertTrue(self.stage.quiz_snapshot(self.now + 61)["closed"])

    def test_oogiri_flow(self):
        self.stage.start_oogiri("A", self.now, duration=120, vote_duration=30)
        self.stage.submit_oogiri("u1", "A", "回答その1", self.now + 1)
        self.stage.submit_oogiri("u2", "B", "回答その2", self.now + 2)
        event = self.stage.finish_oogiri_collect(self.now + 3)
        self.assertEqual(event["kind"], "oogiri_voting")
        self.stage.like_oogiri("u3", 1, self.now + 4)
        self.stage.like_oogiri("u4", 1, self.now + 4)
        events = self.stage.tick(self.now + 40)
        self.assertEqual(events[0]["kind"], "oogiri_result")
        self.assertEqual(events[0]["meta"]["winner"]["name"], "B")
        self.assertEqual(self.stage.scores["B"], 10)

    def test_snapshot_shape(self):
        snap = self.stage.snapshot(self.now)
        self.assertEqual(snap["gauge"], 0)
        self.assertIsNone(snap["vote"])
        self.assertEqual(snap["scores"], [])


if __name__ == "__main__":
    unittest.main()
