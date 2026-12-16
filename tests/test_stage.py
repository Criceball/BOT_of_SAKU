import unittest

from services import stage
from services.stage import Stage, StageError


class GaugeTest(unittest.TestCase):
    def test_full_gauge_resets_to_after_full(self):
        s = Stage()
        s.crazy_trigger(0)
        self.assertEqual(s.gauge_value(0), stage.GAUGE_AFTER_FULL)

    def test_rough_above_threshold(self):
        s = Stage()
        s.add_gauge(85, 0)
        self.assertTrue(s.rough(0))
        s.add_gauge(-0, 0)
        self.assertFalse(Stage().rough(0))

    def test_decay_starts_after_one_idle_minute_4_percent_per_10s(self):
        s = Stage()
        s.add_gauge(50, 0)
        self.assertEqual(s.gauge_value(60), 50)          # 1分たつまでは減らない
        self.assertEqual(s.gauge_value(70), 46)          # 10秒で4%
        self.assertEqual(s.gauge_value(80), 42)

    def test_change_resets_idle_timer(self):
        s = Stage()
        s.add_gauge(50, 0)
        s.add_gauge(0, 50)   # 変化があった時刻
        self.assertEqual(s.gauge_value(90), 50)           # 50秒後の時点ではまだ減らない
        self.assertLess(s.gauge_value(120), 50)


class SuperchatTest(unittest.TestCase):
    def test_digits_only_within_range(self):
        s = Stage()
        for bad in ["-1", "50001", "abc", "1.5", ""]:
            with self.assertRaises(StageError):
                s.superchat("u", "a", bad, 0)
        self.assertEqual(s.superchat("u", "a", "50000", 0)["tier"], "red")

    def test_cooldown(self):
        s = Stage()
        s.superchat("u", "a", "100", 0)
        with self.assertRaises(StageError):
            s.superchat("u", "a", "100", 10)
        s.superchat("u", "a", "100", 31)

    def test_tiers(self):
        self.assertEqual(stage.superchat_tier(100), "blue")
        self.assertEqual(stage.superchat_tier(777), "green")
        self.assertEqual(stage.superchat_tier(3000), "orange")


class ReactionTest(unittest.TestCase):
    def test_single_emoji_only_known(self):
        s = Stage()
        self.assertEqual(s.react("u", "a", "👏", 0)["emoji"], "👏")
        with self.assertRaises(StageError):
            s.react("u", "a", "🐱", 10)


class QuizTest(unittest.TestCase):
    def test_first_answer_counts(self):
        s = Stage()
        quiz = s.start_quiz(0)
        self.assertTrue(s.answer_quiz("u", "a", 0, 1))
        s.answer_quiz("u", "a", 1, 2)
        self.assertEqual(quiz["answers"]["u"], ("a", 0))
        self.assertFalse(s.answer_quiz("v", "b", 0, 999))   # 時間切れ後は受け付けない


class OogiriTest(unittest.TestCase):
    def test_submit_while_open(self):
        s = Stage()
        s.start_oogiri(0)
        self.assertTrue(s.submit_oogiri("u", "a", "回答", 10))
        self.assertFalse(s.submit_oogiri("v", "b", "遅い", 999))
        self.assertEqual(len(s.end_oogiri()["answers"]), 1)


class GreetingTest(unittest.TestCase):
    def test_greets_once_per_cooldown(self):
        s = Stage()
        self.assertIsNotNone(s.note_speaker("a", 0))
        self.assertIsNone(s.note_speaker("a", 60))
        self.assertIsNotNone(s.note_speaker("a", stage.GREETING_COOLDOWN_SECONDS + 1))


if __name__ == "__main__":
    unittest.main()
