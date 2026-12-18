import random
import unittest

from services import stage
from services.stage import Stage, StageError, oogiri_plain, parse_oogiri, parse_quiz_csv

ITEMS = [{"q": "Q", "options": ["a", "b", "c", "d"], "answer": 1, "why": "why"}]


class GaugeTest(unittest.TestCase):
    def test_full_starts_crazy_and_stays_full(self):
        s = Stage()
        self.assertEqual(s.crazy_trigger(0), (100, True))
        self.assertTrue(s.is_crazy(10))
        self.assertEqual(s.add_gauge(-5, 20), (100, False))   # 狂気中は動かない
        self.assertEqual(s.gauge_value(30), 100)

    def test_calm_word_ends_crazy_and_drops(self):
        s = Stage()
        s.crazy_trigger(0)
        self.assertTrue(s.calm("ちょっと落ち着いて", 5))
        self.assertFalse(s.is_crazy(6))
        self.assertEqual(s.gauge_value(6), 90)
        self.assertFalse(s.calm("こんにちは", 7))

    def test_forced_reset_after_two_minutes_over_two_seconds(self):
        s = Stage()
        s.crazy_trigger(0)
        self.assertEqual(s.gauge_value(120), 100)   # 2分ちょうどから戻り始める
        self.assertEqual(s.gauge_value(121), 65)    # 1秒で半分
        self.assertEqual(s.gauge_value(122), 30)
        self.assertFalse(s.is_crazy(123))

    def test_reactions_are_small_random(self):
        random.seed(1)
        for i in range(30):
            s = Stage()
            s.add_gauge(50, 0)
            r = s.react(f"u{i}", "a", "👏", 0)
            self.assertTrue(45 <= r["gauge"] <= 55)

    def test_decay_starts_after_one_idle_minute_4_percent_per_10s(self):
        s = Stage()
        s.add_gauge(50, 0)
        self.assertEqual(s.gauge_value(60), 50)
        self.assertEqual(s.gauge_value(70), 46)
        self.assertEqual(s.gauge_value(80), 42)

    def test_rough_above_threshold(self):
        s = Stage()
        s.add_gauge(85, 0)
        self.assertTrue(s.rough(0))
        self.assertFalse(Stage().rough(0))


class EmojiTest(unittest.TestCase):
    def test_emoji_only(self):
        self.assertTrue(stage.is_emoji_only("🐱"))
        self.assertTrue(stage.is_emoji_only("<:cat:123456789>"))
        self.assertFalse(stage.is_emoji_only("猫🐱"))
        self.assertFalse(stage.is_emoji_only("123"))

    def test_single_emoji_only_counts_as_reaction(self):
        # 1文字として数えるもの（肌色・ZWJ・国旗・キーキャップ・カスタム絵文字）
        for ok in ["❤️", "👍🏽", "👨‍👩‍👧", "🇯🇵", "1️⃣", "#️⃣", "☀️",
                   "<a:dance:123456789>", "🏴󠁧󠁢󠁥󠁮󠁧󠁿"]:
            self.assertTrue(stage.is_emoji_only(ok), ok)
        # 2文字以上・文字混じりは通常の発言（リアクションに数えない）
        for ng in ["🐱🐱", "👍👍", "☀️☀️", "🇯🇵🇺🇸", "🐱あ", "あ🐱",
                   "<:cat:123456789><:dog:123456789>", "<:cat:123456789>🐱", ""]:
            self.assertFalse(stage.is_emoji_only(ng), ng)
        # リアクション受付でも2文字は弾く
        with self.assertRaises(StageError):
            Stage().react("u", "a", "🐱🐱", 0)

    def test_custom_emoji_image_url(self):
        self.assertEqual(stage.emoji_image_url("<a:dance:42>"), "https://cdn.discordapp.com/emojis/42.gif")
        self.assertIsNone(stage.emoji_image_url("🐱"))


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


class PromptTest(unittest.TestCase):
    def test_parse_quiz_csv_skips_header_and_bad_rows(self):
        text = ("問題,選択肢1,選択肢2,選択肢3,選択肢4,正解,解説\n"
                "1+1は？,1,2,3,4,2,2です\n"
                "壊れた行,a,b\n")
        items = parse_quiz_csv(text)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["answer"], 1)
        self.assertEqual(items[0]["options"][1], "2")

    def test_parse_oogiri_lines(self):
        self.assertEqual(parse_oogiri("お題A\n\n お題B \n"), ["お題A", "お題B"])

    def test_parse_oogiri_newline_marker(self):
        # oogiri.txt の \n は表示用の改行。読み上げ・投稿では取り除く
        items = parse_oogiri(r"櫻井が図書室で本を探す\n案内ロボットを作りました。\n最初に案内した本とは何？" + "\n")
        self.assertEqual(items, ["櫻井が図書室で本を探す\n案内ロボットを作りました。\n最初に案内した本とは何？"])
        self.assertEqual(oogiri_plain(items[0]),
                         "櫻井が図書室で本を探す案内ロボットを作りました。最初に案内した本とは何？")
        self.assertEqual(oogiri_plain(r"改行\n記号"), "改行記号")

    def test_quiz_needs_items(self):
        with self.assertRaises(StageError):
            Stage().start_quiz(0, [])


class QuizTest(unittest.TestCase):
    def test_first_answer_counts(self):
        s = Stage()
        quiz = s.start_quiz(0, ITEMS)
        self.assertEqual(s.answer_quiz("u", "a", 0, 1), ("a", 0))
        self.assertIsNone(s.answer_quiz("u", "a", 1, 2))   # 2回目は数えない
        self.assertEqual(quiz["answers"]["u"]["name"], "a")
        self.assertEqual(quiz["answers"]["u"]["index"], 0)
        self.assertIsNone(s.answer_quiz("v", "b", 0, 999))   # 時間切れ後


class ViewTest(unittest.TestCase):
    def test_quiz_view_hides_answer(self):
        s = Stage()
        self.assertIsNone(s.quiz_view(0))
        s.start_quiz(0, ITEMS)   # 制限時間は20秒
        view = s.quiz_view(4)
        self.assertEqual(view["q"], "Q")
        self.assertEqual(view["options"], ["a", "b", "c", "d"])
        self.assertEqual(view["ends_in"], 16)
        self.assertEqual(view["duration"], 20)
        self.assertEqual(view["countdown_show"], 15)
        self.assertNotIn("answer", view)
        self.assertNotIn("why", view)
        self.assertIsNone(s.quiz_view(999))   # 時間切れ後は出さない

    def test_oogiri_view(self):
        s = Stage()
        self.assertIsNone(s.oogiri_view(0))
        s.start_oogiri(0, ["お題"])
        view = s.oogiri_view(20)
        self.assertEqual(view["prompt"], "お題")
        self.assertEqual(view["ends_in"], 100)
        self.assertEqual(view["answered"], 0)
        self.assertIsNone(s.oogiri_view(999))


class OogiriTest(unittest.TestCase):
    def test_submit_while_open(self):
        s = Stage()
        s.start_oogiri(0, ["お題"])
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


class IdleViewTest(unittest.TestCase):
    def test_server_decides_one_idle_for_everyone(self):
        random.seed(3)
        s = Stage()
        names = ["idle1", "idle2", "idle3"]
        first = s.idle_view(100, names)
        self.assertIn(first["name"], names)
        # 同じ時間帯は誰が聞いても同じもの（途中参加者も同じ）
        self.assertEqual(s.idle_view(105, names)["name"], first["name"])
        self.assertEqual(s.idle_view(119, names)["name"], first["name"])
        # 切り替え時刻を過ぎたら選び直し、同じものは続けない
        nxt = s.idle_view(100 + stage.IDLE_ROTATE_SECONDS, names)
        self.assertNotEqual(nxt["name"], first["name"])
        self.assertGreater(nxt["until_in"], 0)

    def test_idle_view_without_names(self):
        self.assertIsNone(Stage().idle_view(0, []))
        self.assertIsNone(Stage().idle_view(0, None))
        # 一覧から消えたら選び直す
        s = Stage()
        s.idle_view(0, ["idle1", "idle2"])
        self.assertEqual(s.idle_view(1, ["idle9"])["name"], "idle9")


class ReactionThrottleTest(unittest.TestCase):
    def test_same_emoji_rapid_tap_is_throttled_not_error(self):
        # 連打で429にせず、ゲージだけ間引く（タップ無反応に見せない）
        s = Stage()
        first = s.react("u", "a", "👏", 100.0)
        second = s.react("u", "a", "👏", 100.5)
        self.assertFalse(first["throttled"])
        self.assertTrue(second["throttled"])
        self.assertEqual(second["gauge"], first["gauge"])
        third = s.react("u", "a", "🎉", 100.6)   # 別の絵文字は通る
        self.assertFalse(third["throttled"])
