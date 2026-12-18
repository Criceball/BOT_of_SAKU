"""UI改善（メニュー整理・赤バー・下端の白線・クイズのアイコンと文言、
実機確認後の赤バー細さ・重なり順・キーボード維持・発光・アイコン位置）のテスト。"""
import re
import unittest
from pathlib import Path

from services.stage import Stage

ROOT = Path(__file__).resolve().parent.parent
ITEMS = [{"q": "Q", "options": ["a", "b", "c", "d"], "answer": 1, "why": "理由"}]
INDEX = (ROOT / "web_talk" / "index.html").read_text(encoding="utf-8")
APP = (ROOT / "web_talk" / "app.js").read_text(encoding="utf-8")
CSS = (ROOT / "web_talk" / "style.css").read_text(encoding="utf-8")


def quiz_with(answers):
    """answers: [(user_key, name, index, at)] を受け付けた終了済みクイズ。"""
    s = Stage()
    s.start_quiz(0, ITEMS, participants={a[0] for a in answers})
    for key, name, index, at in answers:
        s.answer_quiz(key, name, index, at)
    return s, s.end_quiz(9)


def quiz_summary_with(answers, reason="all"):
    s = Stage()
    s.start_quiz(0, ITEMS, participants={a[0] for a in answers})
    for key, name, index, at in answers:
        s.answer_quiz(key, name, index, at)
    return s, s.finish_quiz_question(9, reason)


class MenuTest(unittest.TestCase):
    def test_no_image_pick_button(self):
        self.assertNotIn(">画像を選ぶ<", INDEX)
        self.assertNotIn('id="file"', INDEX)
        self.assertNotIn("$('file')", APP)
        # 話している時の画像（設定の折りたたみ内）は残す
        self.assertIn("話している時の画像を選ぶ", INDEX)

    def test_menu_order_and_logout_label(self):
        acts = re.findall(r'data-act="(\w+)"', INDEX)
        # S-coinはスパチャの次（2026-12-18追加）。それ以外の順番は従来どおり
        self.assertEqual(acts, ["topic", "quiz", "vote", "oogiri", "superchat",
                                "scoin", "normal", "settings", "logout"])
        self.assertIn(">ログアウト</button>", INDEX)
        self.assertNotIn("ログイン保持を消す", INDEX)


class StageBarTest(unittest.TestCase):
    def test_red_bar_between_stage_and_chat(self):
        self.assertIn("#room.beta #stage::after", CSS)
        self.assertIn("background: #ff0033", CSS)

    def test_no_white_line_at_bottom(self):
        # β版では文書背景も暗くし、高さは切り上げて隙間を作らない
        self.assertIn("body:has(#room.beta:not([hidden])) { background: #1a191e; }", CSS)
        self.assertIn("Math.ceil(vv.height)", APP)
        self.assertNotIn("Math.round(vv.height)", APP)


class QuizChoicesTest(unittest.TestCase):
    def test_choices_sorted_by_speed(self):
        s, quiz = quiz_with([("u1", "遅い", 1, 5), ("u2", "速い", 1, 2),
                             ("u3", "中間", 1, 3), ("u4", "別", 0, 1)])
        result = s.quiz_result(quiz)
        self.assertEqual([c["name"] for c in result["choices"][1]],
                         ["速い", "中間", "遅い"])
        self.assertEqual([c["name"] for c in result["choices"][0]], ["別"])
        self.assertEqual(result["choices"][2], [])
        # 正解者も速い順
        self.assertEqual(result["correct_names"], ["速い", "中間", "遅い"])

    def test_same_time_keeps_arrival_order(self):
        s, quiz = quiz_with([("u1", "先", 1, 2), ("u2", "後", 1, 2)])
        names = [c["name"] for c in s.quiz_result(quiz)["choices"][1]]
        self.assertEqual(names, ["先", "後"])

    def test_avatar_carried(self):
        s = Stage()
        s.start_quiz(0, ITEMS)
        url = "https://cdn.discordapp.com/avatars/1/x.png?size=64"
        s.answer_quiz("u1", "a", 1, 1, avatar=url)
        s.answer_quiz("u2", "b", 1, 2)   # アイコン無し
        choices = s.quiz_result(s.end_quiz(3))["choices"][1]
        self.assertEqual(choices[0]["avatar"], url)
        self.assertIsNone(choices[1]["avatar"])

    def test_view_sends_no_counts(self):
        s = Stage()
        s.start_quiz(0, ITEMS)
        s.answer_quiz("u1", "a", 1, 1)
        view = s.quiz_view(2)
        self.assertNotIn("answered", view)
        self.assertNotIn("total", view)
        self.assertNotIn("choices", view)   # 回答中は他人の選択を見せない


class QuizTextTest(unittest.TestCase):
    def result_text(self, answers, reason):
        from web_talk import server
        _s, summary = quiz_summary_with(answers, reason)
        return server.quiz_result_text(summary["quiz"], reason, summary)

    def test_timeout_phrase_only_when_nobody_answered(self):
        text = self.result_text([], "time")
        self.assertTrue(text.startswith("時間切れですね〜。第1問／7問、正解は"))

    def test_no_timeout_phrase_when_someone_answered(self):
        text = self.result_text([("u1", "a", 1, 1)], "time")
        self.assertNotIn("時間切れ", text)
        self.assertTrue(text.startswith("第1問／7問、正解は"))

    def test_all_answered_is_plain_announcement(self):
        text = self.result_text([("u1", "a", 1, 1)], "all")
        self.assertNotIn("時間切れ", text)
        self.assertTrue(text.startswith("第1問／7問、正解は"))

    def test_finish_meta_has_choices_not_counts(self):
        from web_talk import server
        _s, summary = quiz_summary_with([("u1", "a", 1, 1)])
        meta = server.quiz_finish_meta(summary)
        self.assertEqual([c["name"] for c in meta["choices"][1]], ["a"])
        for key in ("counts", "answered", "total"):
            self.assertNotIn(key, meta)


class QuizDisplayTest(unittest.TestCase):
    def test_timer_is_number_only_and_no_people_count(self):
        self.assertNotIn("人選択", APP)
        self.assertNotIn("quizVotes", APP)
        self.assertNotIn("quizVotes", CSS)
        self.assertIn("return left <= QUIZ_COUNTDOWN_SHOW_SECONDS ? String(left) : '';", APP)

    def test_picks_markup_and_cap(self):
        self.assertEqual(INDEX.count('class="quizPicks"'), 4)
        self.assertIn("QUIZ_PICK_MAX = 10", APP)
        self.assertIn(".quizPicks", CSS)

    def test_picks_hidden_while_answering(self):
        # 選択中はアイコンを出さず、正解発表時だけ選んだ全員を並べる
        self.assertIn("選択中はアイコンを出さない", APP)
        self.assertIn("選択中は出さず、発表時は選んだ全員を速さ順に", APP)
        self.assertNotIn("回答中：自分のアイコンだけ", APP)
        self.assertNotIn("myQuizChoice === i ? [{ name: betaName }]", APP)


class RealDeviceFixTest(unittest.TestCase):
    def test_red_bar_thinner(self):
        self.assertIn("height: 2px; background: #ff0033", CSS)
        self.assertNotIn("height: 3px; background: #ff0033", CSS)

    def test_menus_above_red_bar(self):
        # 舞台（赤バーを含む）よりチャット側が上、メニューはその中でも最上位
        self.assertIn("#room.beta #stage {", CSS)
        self.assertRegex(CSS, r"#room\.beta #stage \{[^}]*z-index: 1;")
        self.assertRegex(CSS, r"#room\.beta #chatPanel \{[^}]*z-index: 2;")
        self.assertRegex(CSS, r"#plusMenu \{[^}]*z-index: 40;")
        self.assertRegex(CSS, r"#msgSheet \{[^}]*z-index: 39;")
        self.assertRegex(CSS, r"#msgSheetBackdrop \{[^}]*z-index: 38;")

    def test_settings_keeps_keyboard_state(self):
        self.assertIn("function openSettings()", APP)
        self.assertIn("function closeSettings()", APP)
        self.assertIn("settingsWasFocused", APP)
        self.assertIn("$('settingsClose').onclick = closeSettings;", APP)
        # 設定内のボタン等でフォーカスを奪わない
        self.assertIn("$('ui').addEventListener('pointerdown'", APP)

    def test_quiz_glow_reduced_but_colors_kept(self):
        for strong in ("drop-shadow(0 0 6px", "drop-shadow(0 0 8px",
                       "box-shadow: 0 0 6px rgba(60,160,255,.8)"):
            self.assertNotIn(strong, CSS)
        for asset in ("quiz-bar-green.svg", "quiz-bar-gold.svg", "quiz-bar-red.svg"):
            self.assertIn(asset, CSS)   # 緑・黄・赤は画像素材で残す

    def test_picks_smaller_and_further_right(self):
        self.assertIn(".quizPicks { position: absolute; right: 3%;", CSS)
        self.assertIn("width: clamp(15px, 3.8cqw, 24px)", CSS)
        self.assertNotIn("right: 7%; bottom: -10px", CSS)


if __name__ == "__main__":
    unittest.main()
