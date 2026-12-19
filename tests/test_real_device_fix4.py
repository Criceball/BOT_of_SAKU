"""実機不具合4点（2026-12-18）の回帰テスト。

- ランキング表示は4位まで（順位カード・最終ランキング・Discord行）
- 櫻井の発言は意味の切れ目で区切り、順番どおり・二重なしで出す
- アプリでクイズを開始しても、Discord出題を待たずにすぐ返る
- 入力欄の下余白を上げ、キーボード表示時だけ詰める
"""

import asyncio
import json
import os
import time
import unittest
from unittest import mock
from pathlib import Path

os.environ.setdefault("WEB_ACCESS_KEY", "test-access-key")
os.environ.setdefault("GROQ_API_KEY", "test")
os.environ.setdefault("FISH_API_KEY", "test")
for _proxy_var in ("http_proxy", "https_proxy", "all_proxy", "no_proxy",
                   "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
    os.environ.pop(_proxy_var, None)

from services import chat_sync
from services.stage import Stage

ROOT = Path(__file__).resolve().parent.parent
ITEMS = [{"q": f"Q{i}", "options": ["a", "b", "c", "d"], "answer": 1,
          "why": f"解説{i}"} for i in range(10)]


class RankingTopFourTest(unittest.TestCase):
    def _stage_with_six_players(self):
        s = Stage()
        keys = {f"discord:{i}" for i in range(6)}
        s.start_quiz_set(0, ITEMS, participants=keys)
        for i in range(6):   # 速い順に点が付く
            s.answer_quiz(f"discord:{i}", f"選手{i}", 1, 1 + i)
        summary = s.finish_quiz_question(20, "time")
        return s, summary

    def test_scoreboard_view_is_top_four_without_user_keys(self):
        s, _summary = self._stage_with_six_players()
        view = s.quiz_scoreboard_view(21)
        self.assertEqual(len(view["ranking"]), 4)
        self.assertEqual([r["rank"] for r in view["ranking"]], [1, 2, 3, 4])
        self.assertEqual(view["total_players"], 6)
        self.assertNotIn("user_key", json.dumps(view))

    def test_discord_lines_and_finish_meta_are_top_four(self):
        from web_talk import server
        _s, summary = self._stage_with_six_players()
        lines = server.quiz_ranking_lines(summary["ranking"])
        self.assertEqual(len(lines), 4)
        self.assertTrue(lines[0].startswith("1位"))
        self.assertTrue(lines[-1].startswith("4位"))
        meta = server.quiz_finish_meta(summary)
        self.assertEqual(len(meta["ranking"]), 4)
        self.assertEqual(meta["total_players"], 6)
        self.assertNotIn("user_key", json.dumps(meta))

    def test_client_slices_ranking_to_four(self):
        app = (ROOT / "web_talk" / "app.js").read_text(encoding="utf-8")
        self.assertIn("board.ranking.slice(0, 4)", app)
        self.assertIn("(board.ranking || []).slice(0, 4)", app)
        self.assertNotIn("slice(0, 8)", app)


class AnnounceSegmentTest(unittest.TestCase):
    def test_greeting_reply_and_result_are_separate_segments(self):
        c = chat_sync.AnnounceCoalescer()
        self.assertTrue(c.add("テストさん、いらっしゃいよ〜。", 100.0, separate=True))
        self.assertTrue(c.add("こんにちは。今日もいい一日になりそうですね〜。", 100.5,
                              separate=True))
        self.assertTrue(c.add("クイズですよ〜！", 101.0, separate=True))
        self.assertTrue(c.add("正解は3番でした。", 105.0, separate=True))
        self.assertEqual(c.flush_segments(106.0), [
            "テストさん、いらっしゃいよ〜。",
            "こんにちは。今日もいい一日になりそうですね〜。",
            "クイズですよ〜！",
            "正解は3番でした。",
        ])

    def test_fragments_merge_but_duplicate_across_segments_is_dropped(self):
        c = chat_sync.AnnounceCoalescer()
        c.add("挨拶です", 100.0, separate=True)
        c.add("返事の前半", 100.5)
        c.add("返事の後半", 101.0)
        self.assertEqual(c.flush_segments(102.0), ["挨拶です", "返事の前半\n返事の後半"])
        # 直近の区切りの中にある文は、別経路から来ても二重に出さない
        self.assertFalse(c.add("挨拶です", 105.0, separate=True))
        self.assertFalse(c.reserve("返事の前半", 105.0))
        # 時間が経てば出せる
        self.assertTrue(c.add("挨拶です", 200.0, separate=True))

    def test_reserve_blocks_direct_post_duplicate(self):
        c = chat_sync.AnnounceCoalescer()
        self.assertTrue(c.reserve("クイズですよ〜！第1問", 100.0))
        self.assertFalse(c.reserve("クイズですよ〜！第1問", 101.0))
        self.assertFalse(c.add("クイズですよ〜！第1問", 102.0, separate=True))


class ServerAnnounceAndQuizStartTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from web_talk import server
        self.server = server
        self.sent = []
        self._saved = (dict(server.discord_bridge), server._announcer,
                       server.stage_state, server._quiz_post_question,
                       server.ANNOUNCE_COALESCE_SECONDS,
                       server.ANNOUNCE_GAP_SECONDS,
                       server.bot_drive.get_text)

        async def post_bot(text, silent=True, reply_to_id=None):
            self.sent.append(text)
            return True

        server.discord_bridge.clear()
        server.discord_bridge["post_bot"] = post_bot
        server._announcer = chat_sync.AnnounceCoalescer()
        server.stage_state = Stage()
        server._quiz_post_question = None
        server.ANNOUNCE_COALESCE_SECONDS = 0.05
        server.ANNOUNCE_GAP_SECONDS = 0.01

    async def asyncTearDown(self):
        server = self.server
        for task in list(server._background_tasks):
            task.cancel()
        await asyncio.gather(*list(server._background_tasks),
                             return_exceptions=True)
        (bridge, announcer, stage_state, post_question, coalesce, gap,
         get_text) = self._saved
        server.discord_bridge.clear()
        server.discord_bridge.update(bridge)
        server._announcer = announcer
        server.stage_state = stage_state
        server._quiz_post_question = post_question
        server.ANNOUNCE_COALESCE_SECONDS = coalesce
        server.ANNOUNCE_GAP_SECONDS = gap
        server.bot_drive.get_text = get_text

    async def test_announce_queue_keeps_order_and_segments(self):
        server = self.server
        server.announce_later("挨拶ですよ〜。")
        server.announce_later("返事ですよ〜。")
        # 即時分が来ても、溜まっている分を追い越さない
        await server.announce_to_discord("クイズの結果ですよ〜。")
        self.assertEqual(self.sent,
                         ["挨拶ですよ〜。", "返事ですよ〜。", "クイズの結果ですよ〜。"])
        # 同じ文の二重投稿は止まる
        self.assertFalse(await server.announce_to_discord("返事ですよ〜。"))
        self.assertEqual(len(self.sent), 3)

    async def test_stage_event_splits_sentences(self):
        entry = self.server.stage_event(
            "bot", "表示文です。\n出典: example", speak=True,
            spoken_text="はい！はい！テストさん、いらっしゃいよ〜。ゆっくりしていってくださいね〜。")
        self.assertEqual([s["text"] for s in entry["sentences"]], [
            "はい！", "はい！", "テストさん、いらっしゃいよ〜。",
            "ゆっくりしていってくださいね〜。"])

    async def test_quiz_start_does_not_wait_for_discord(self):
        server = self.server
        csv_text = "問題,選択肢1,選択肢2,選択肢3,選択肢4,正解,解説\n" + "\n".join(
            f"Q{i},a,b,c,d,2,解説{i}" for i in range(10))
        server.bot_drive.get_text = lambda name: csv_text

        async def slow_post(quiz):
            await asyncio.sleep(3)   # Discordが遅い状況
            return True

        async def instant_prewarm(texts, crazy=False):
            return None
        started = time.monotonic()
        with mock.patch.object(server, "prewarm_tts", instant_prewarm):
            quiz = await server.start_quiz_from_web("discord:1",
                                                    post_question=slow_post)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 1.0)   # 開始応答はDiscord投稿を待たない
        self.assertEqual(quiz["question_no"], 1)
        # サイト側にはすぐ出ていて、締め切りタイマーも張られている
        self.assertIsNotNone(server.stage_state.quiz_view(time.time()))
        self.assertTrue(server._background_tasks)


class InputBarCssTest(unittest.TestCase):
    def test_input_bottom_padding_raised_and_keyboard_tightens(self):
        css = (ROOT / "web_talk" / "style.css").read_text(encoding="utf-8")
        app = (ROOT / "web_talk" / "app.js").read_text(encoding="utf-8")
        self.assertIn("--input-bottom-pad: calc(var(--cu)*28", css)
        # アクティビティ内は本家スクショとの重ね実測で55cuまで上げる
        self.assertIn("html.activity #room.beta #chatPanel { --input-bottom-pad: calc(var(--cu)*55", css)
        self.assertIn("#chatPanel.keyboard-open, html.activity #room.beta #chatPanel.keyboard-open", css)
        # キーボード表示時は下余白を無くしてキーボードのすぐ上に付ける
        self.assertIn("--input-bottom-pad: 0px; }", css)
        self.assertIn("padding: calc(var(--cu)*6) calc(var(--cu)*15) var(--input-bottom-pad)", css)
        self.assertIn("classList.toggle('keyboard-open', keyboardOpen)", app)
        # アクティビティ内はiframe自体が縮むため、最大表示高さとの差でも検出する
        self.assertIn("vv.height < viewportBaseHeight - 120", app)
        # ↓ボタン・＋メニュー・トースト・S-coinパネルも入力欄に付いて上がる
        self.assertIn("bottom: calc(var(--input-bottom-pad) + var(--cu)*62", css)
        self.assertEqual(css.count("bottom: calc(var(--input-bottom-pad) + 86px"), 2)


if __name__ == "__main__":
    unittest.main()
