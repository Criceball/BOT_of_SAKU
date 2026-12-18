"""クイズ7問セット（Kahoot式スコア＋順位カード）のテスト。

- スコア計算式（最大50点／最終問100点、速いほど高い、不正解・未回答は0）
- 7問進行、各問の合間5秒、最終ランキング、順位の移行
- 解説は表示文に入るが読み上げ文に入らない
- 総合スコアのS-coin付与はセット終了時に1回だけ（冪等）
- 途中参加、全員選択での早期終了判定、画面まわりの有無
"""

import json
import os
import time
import unittest
from pathlib import Path

os.environ.setdefault("WEB_ACCESS_KEY", "test-access-key")
os.environ.setdefault("GROQ_API_KEY", "test")
os.environ.setdefault("FISH_API_KEY", "test")
for _proxy_var in ("http_proxy", "https_proxy", "all_proxy", "no_proxy",
                   "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
    os.environ.pop(_proxy_var, None)

from services import stage as stage_service
from services.stage import Stage, quiz_score

ROOT = Path(__file__).resolve().parent.parent
ITEMS = [{"q": f"Q{i}", "options": ["a", "b", "c", "d"], "answer": 1,
          "why": f"解説{i}"} for i in range(10)]


def run_question(stage, now, answers):
    """answers: [(key, name, index, elapsed)] で1問を締める。"""
    for key, name, index, elapsed in answers:
        stage.answer_quiz(key, name, index, now + elapsed)
    return stage.finish_quiz_question(now + 20, "time")


class QuizScoreTest(unittest.TestCase):
    def test_kahoot_formula_examples(self):
        # ユーザーの例：最大50点、2秒／30秒 → 48点
        self.assertEqual(quiz_score(50, 2, 30), 48)
        self.assertEqual(quiz_score(50, 0, 20), 50)      # 即答は最大
        self.assertEqual(quiz_score(50, 20, 20), 25)     # 時間いっぱいは半分
        self.assertEqual(quiz_score(50, 10, 20), 38)     # 50×(1-0.25)=37.5→38
        self.assertEqual(quiz_score(100, 2, 20), 95)     # 最終問
        self.assertEqual(quiz_score(100, 20, 20), 50)
        # 範囲外は丸める
        self.assertEqual(quiz_score(50, -5, 20), 50)
        self.assertEqual(quiz_score(50, 999, 20), 25)
        self.assertEqual(quiz_score(0, 1, 20), 0)
        self.assertEqual(quiz_score(50, 1, 0), 0)
        # 半分は切り上げる（round() の偶数丸めだと 42.5→42 になっていた）
        self.assertEqual(quiz_score(50, 6, 20), 43)
        self.assertEqual(quiz_score(50, 4, 20), 45)      # 50×0.9=45 ちょうど

    def test_wrong_and_unanswered_are_zero(self):
        s = Stage()
        s.start_quiz_set(0, ITEMS, participants={"u1", "u2", "u3"})
        summary = run_question(s, 0, [("u1", "正解", 1, 2),
                                      ("u2", "不正解", 0, 1)])
        rows = {r["name"]: r for r in summary["ranking"]}
        self.assertEqual(rows["正解"]["gained"], quiz_score(50, 2, 20))
        self.assertEqual(rows["不正解"]["gained"], 0)
        self.assertEqual(rows["参加者"]["score"], 0)   # 未回答のu3


class QuizSetFlowTest(unittest.TestCase):
    def test_seven_questions_final_is_100_and_ranking(self):
        s = Stage()
        quiz = s.start_quiz_set(0, ITEMS, participants={"u1", "u2"})
        now = 0
        for no in range(1, 8):
            self.assertEqual(quiz["question_no"], no)
            self.assertEqual(quiz["total_questions"], 7)
            self.assertEqual(quiz["max_points"], 100 if no == 7 else 50)
            # u1は毎回2秒で正解、u2は毎回10秒で正解
            summary = run_question(s, now, [("u1", "速い", 1, 2),
                                            ("u2", "遅い", 1, 10)])
            self.assertEqual(summary["final"], no == 7)
            if no < 7:
                self.assertEqual(summary["next_in"], 5)
                # 合間5秒の前には次問へ進まない
                self.assertIsNone(s.advance_quiz_set(now + 24))
                board = s.quiz_scoreboard_view(now + 24)
                self.assertIsNotNone(board)
                self.assertFalse(board["final"])
                now += 25
                quiz = s.advance_quiz_set(now)
                self.assertIsNotNone(quiz)
        ranking = summary["ranking"]
        self.assertEqual([r["name"] for r in ranking], ["速い", "遅い"])
        expected_fast = 6 * quiz_score(50, 2, 20) + quiz_score(100, 2, 20)
        expected_slow = 6 * quiz_score(50, 10, 20) + quiz_score(100, 10, 20)
        self.assertEqual(ranking[0]["score"], expected_fast)
        self.assertEqual(ranking[1]["score"], expected_slow)
        self.assertEqual(ranking[0]["rank"], 1)
        # 最終ランキング表示が終わるまではセットが閉じない
        self.assertIsNone(s.advance_quiz_set(now + 25))
        s.advance_quiz_set(now + 20 + stage_service.QUIZ_REVEAL_SECONDS)
        self.assertIsNone(s.quiz_set)

    def test_questions_do_not_repeat_when_enough_items(self):
        s = Stage()
        s.start_quiz_set(0, ITEMS, participants=set())
        questions = [item["q"] for item in s.quiz_set["items"]]
        self.assertEqual(len(questions), 7)
        self.assertEqual(len(set(questions)), 7)

    def test_few_items_still_make_seven_without_consecutive_repeat(self):
        s = Stage()
        s.start_quiz_set(0, ITEMS[:2], participants=set())
        questions = [item["q"] for item in s.quiz_set["items"]]
        self.assertEqual(len(questions), 7)
        for a, b in zip(questions, questions[1:]):
            self.assertNotEqual(a, b)

    def test_rank_delta_shows_movement(self):
        s = Stage()
        s.start_quiz_set(0, ITEMS, participants={"u1", "u2"})
        # 1問目：u2だけ正解して1位
        summary = run_question(s, 0, [("u2", "先行", 1, 2), ("u1", "追走", 0, 2)])
        rows = {r["name"]: r for r in summary["ranking"]}
        self.assertEqual(rows["先行"]["rank"], 1)
        quiz = s.advance_quiz_set(25)
        self.assertEqual(quiz["question_no"], 2)
        # 2問目：u1が速く正解、u2は不正解 → 入れ替わる
        summary = run_question(s, 25, [("u1", "追走", 1, 1), ("u2", "先行", 0, 1)])
        rows = {r["name"]: r for r in summary["ranking"]}
        self.assertEqual(rows["追走"]["rank"], 1)
        self.assertEqual(rows["追走"]["rank_delta"], 1)    # ▲1
        self.assertEqual(rows["先行"]["rank_delta"], -1)   # ▼1

    def test_no_arrow_until_someone_has_points(self):
        s = Stage()
        s.start_quiz_set(0, ITEMS, participants={"u1", "u2"})
        # 1問目は全員0点で同順位。▼も▲も出さない
        summary = run_question(s, 0, [("u1", "追走", 0, 2), ("u2", "先行", 0, 2)])
        for row in summary["ranking"]:
            self.assertIsNone(row["prev_rank"])
            self.assertEqual(row["rank_delta"], 0)
        quiz = s.advance_quiz_set(25)
        self.assertEqual(quiz["question_no"], 2)
        # 2問目で初めて得点が入る。0点だった人は2位になっても、前問の順位が無いので▼は出ない
        summary = run_question(s, 25, [("u1", "追走", 1, 1), ("u2", "先行", 0, 1)])
        rows = {r["name"]: r for r in summary["ranking"]}
        self.assertEqual(rows["先行"]["rank"], 2)
        self.assertIsNone(rows["先行"]["prev_rank"])
        self.assertEqual(rows["先行"]["rank_delta"], 0)

    def test_mid_join_and_all_answered(self):
        s = Stage()
        s.start_quiz_set(0, ITEMS, participants={"u1"})
        s.answer_quiz("u1", "最初", 1, 1)
        self.assertTrue(s.quiz_all_answered(2))
        # 途中参加者は答えた時点で参加者に入り、全員判定にも含まれる
        s2 = Stage()
        s2.start_quiz_set(0, ITEMS, participants={"u1"})
        s2.answer_quiz("u9", "途中", 1, 3)
        self.assertFalse(s2.quiz_all_answered(4))   # u1がまだ
        s2.answer_quiz("u1", "最初", 0, 5)
        self.assertTrue(s2.quiz_all_answered(6))
        summary = s2.finish_quiz_question(6, "all")
        self.assertIn("途中", [r["name"] for r in summary["ranking"]])

    def test_view_has_question_meta_and_no_answer(self):
        s = Stage()
        s.start_quiz_set(0, ITEMS, participants=set())
        view = s.quiz_view(1)
        self.assertEqual(view["question_no"], 1)
        self.assertEqual(view["total_questions"], 7)
        self.assertEqual(view["max_points"], 50)
        self.assertEqual(view["duration"], 20)
        self.assertEqual(view["countdown_show"], 15)
        self.assertNotIn("answer", view)
        self.assertNotIn("why", view)

    def test_scoreboard_view_hides_user_keys(self):
        # 画面用データにDiscord ID等の利用者キーを出さない
        from web_talk import server
        s = Stage()
        s.start_quiz_set(0, ITEMS, participants={"discord:111"})
        summary = run_question(s, 0, [("discord:111", "部員", 1, 2)])
        meta = server.quiz_finish_meta(summary)
        self.assertNotIn("user_key", json.dumps(meta))
        self.assertEqual(meta["ranking"][0]["player_id"], "p1")


class QuizTextAndPayoutTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from services.scoin import ScoinLedger
        from web_talk import server
        self.server = server
        self._saved = (server.stage_state, server.scoin.ledger)
        server.stage_state = Stage()
        server.scoin.ledger = ScoinLedger()

    async def asyncTearDown(self):
        self.server.stage_state, self.server.scoin.ledger = self._saved

    def _finished_set(self):
        s = self.server.stage_state
        s.start_quiz_set(time.time(), ITEMS, participants={"discord:111", "web:1.2.3.4"})
        now = time.time()
        summary = None
        for no in range(7):
            summary = run_question(s, now, [("discord:111", "部員", 1, 2),
                                            ("web:1.2.3.4", "匿名", 1, 2)])
            if no < 6:
                now += 25
                s.advance_quiz_set(now)
        return summary

    async def test_explanation_displayed_but_not_spoken(self):
        summary = self._finished_set()
        quiz = summary["quiz"]
        display = self.server.quiz_result_text(quiz, "time", summary)
        spoken = self.server.quiz_spoken_text(quiz, "time", summary)
        self.assertIn(quiz["why"], display)       # 表示には解説が入る
        self.assertNotIn(quiz["why"], spoken)     # 読み上げには入らない
        self.assertNotIn("最終ランキング", display)  # 総合順位は別メッセージ
        self.assertIn("最終ランキング",
                      self.server.quiz_final_ranking_text(summary))
        self.assertIn("優勝", spoken)

    async def test_payout_once_at_set_end(self):
        summary = self._finished_set()
        total = summary["ranking"][0]["score"]
        text = await self.server.quiz_set_payout(summary)
        self.assertIn(f"+{total}S", text)
        # 初回100S＋総合スコア。匿名には口座が付かない
        self.assertEqual(self.server.scoin.ledger.get_balance("111"), 100 + total)
        self.assertEqual(list(self.server.scoin.ledger.accounts), ["111"])
        # もう一度呼んでも二重に付かない
        await self.server.quiz_set_payout(summary)
        self.assertEqual(self.server.scoin.ledger.get_balance("111"), 100 + total)

    async def test_no_payout_before_final(self):
        s = self.server.stage_state
        s.start_quiz_set(time.time(), ITEMS, participants={"discord:111"})
        summary = run_question(s, time.time(), [("discord:111", "部員", 1, 2)])
        self.assertEqual(await self.server.quiz_set_payout(summary), "")
        self.assertEqual(self.server.scoin.ledger.accounts, {})


class QuizUiTest(unittest.TestCase):
    def test_scoreboard_and_no_betting_ui(self):
        index = (ROOT / "web_talk" / "index.html").read_text(encoding="utf-8")
        app = (ROOT / "web_talk" / "app.js").read_text(encoding="utf-8")
        css = (ROOT / "web_talk" / "style.css").read_text(encoding="utf-8")
        self.assertIn('id="quizScoreboard"', index)
        self.assertNotIn('id="quizMeta"', index)   # 「第4問／7問・最大50点」は出さない
        self.assertIn('id="oogiriResult"', index)
        self.assertNotIn('id="quizBet"', index)
        self.assertNotIn("quizBet", app)
        self.assertIn("showQuizScoreboard", app)
        self.assertNotIn("countUpScore", app)  # 入場・数え上げアニメーションは無し
        self.assertIn("#quizScoreboard", css)
        self.assertIn("prefers-reduced-motion", css)
        self.assertNotIn("quizBarIn", css)


if __name__ == "__main__":
    unittest.main()
