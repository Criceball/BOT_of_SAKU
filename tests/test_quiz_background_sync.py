"""実機フィードバック対応（2026-12-18）のテスト。

- カードの入場アニメーション無し、選択肢カードは画像素材
- 背景はクイズ中ずっと quiz.mp4（解説・途中順位・総合順位まで）
- 総合順位は区切って独立メッセージ
- Discord同期が未接続でも捨てずに再送する
- 途中順位のアイコンは Discord アイコン
- Discordへ番号を書いて参戦できる
"""

import ast
import asyncio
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

from services import chat_sync
from services.stage import Stage, parse_quiz_answer_text

ROOT = Path(__file__).resolve().parent.parent
ITEMS = [{"q": f"Q{i}", "options": ["a", "b", "c", "d"], "answer": 1,
          "why": f"解説{i}"} for i in range(10)]
AVATAR = "https://cdn.discordapp.com/avatars/123/abc.png?size=64"


class ParseQuizAnswerTest(unittest.TestCase):
    def test_number_letter_and_option_text(self):
        options = ["りんご", "みかん", "ぶどう", "もも"]
        self.assertEqual(parse_quiz_answer_text("1", options), 0)
        self.assertEqual(parse_quiz_answer_text("2番", options), 1)
        self.assertEqual(parse_quiz_answer_text("３", options), 2)
        self.assertEqual(parse_quiz_answer_text("④", options), 3)
        self.assertEqual(parse_quiz_answer_text("ぶどう", options), 2)

    def test_not_an_answer(self):
        options = ["a", "b", "c", "d"]
        for text in ("5", "100", "こんにちは", "1番だと思う", "", "0"):
            self.assertIsNone(parse_quiz_answer_text(text, options), text)

    def test_letters_are_not_answers(self):
        # 英字の a〜d や Ａ〜Ｄ は、普通の発言に多いので回答にしない（番号と①〜④だけ）
        options = ["りんご", "みかん", "ぶどう", "もも"]
        for text in ("a", "B", "c", "D", "Ａ", "ｂ"):
            self.assertIsNone(parse_quiz_answer_text(text, options), text)


def _bot_quiz_helpers():
    """bot.py の出題用の関数だけを取り出す（bot.py は Discord 接続を伴うので丸ごとは読まない）。"""
    tree = ast.parse((ROOT / "bot.py").read_text(encoding="utf-8"))
    nodes = [n for n in tree.body
             if (isinstance(n, ast.FunctionDef) and n.name == "_quiz_msg_run")
             or (isinstance(n, ast.Assign) and any(getattr(t, "id", "") == "_quiz_msg_lock"
                                                   for t in n.targets))]
    namespace = {"asyncio": asyncio, "stage_tasks": set()}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "bot_quiz_helpers", "exec"), namespace)
    return namespace


class QuizMessageQueueTest(unittest.IsolatedAsyncioTestCase):
    async def test_result_edit_cannot_overwrite_next_question(self):
        ns = _bot_quiz_helpers()
        shown = {"text": None}

        async def slow_result_edit():
            await asyncio.sleep(0.05)
            shown["text"] = "結果"

        async def next_question_post():
            shown["text"] = "第2問"

        first = ns["_quiz_msg_run"](slow_result_edit())
        second = ns["_quiz_msg_run"](next_question_post())
        await asyncio.gather(first, second)
        self.assertEqual(shown["text"], "第2問")

    async def test_send_that_outlives_wait_still_records_its_id(self):
        # 8秒の待ちで打ち切られても、送信は最後まで走り、id が残る（リアクションも付けられる）
        ns = _bot_quiz_helpers()
        recorded = {}

        async def slow_send():
            await asyncio.sleep(0.1)
            recorded["quiz_message_id"] = 42

        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.shield(ns["_quiz_msg_run"](slow_send())),
                                   timeout=0.02)
        await asyncio.sleep(0.2)
        self.assertEqual(recorded, {"quiz_message_id": 42})

    def test_bridges_go_through_the_queue_and_shield(self):
        bot_src = (ROOT / "bot.py").read_text(encoding="utf-8")
        self.assertIn("asyncio.shield(_quiz_msg_run(_post_quiz_question(channel, quiz)))", bot_src)
        self.assertIn("asyncio.shield(_quiz_msg_run(_edit_quiz_message(channel, text)))", bot_src)


class ReactionRemoveTest(unittest.TestCase):
    def test_any_removal_error_does_not_skip_all_answered_check(self):
        bot_src = (ROOT / "bot.py").read_text(encoding="utf-8")
        start = bot_src.index("async def on_raw_reaction_add")
        body = bot_src[start:bot_src.index("def color_hex", start)]
        self.assertIn("except discord.Forbidden as e:", body)
        self.assertIn("except Exception as e:", body)
        self.assertIn("quiz_all_answered", body)
        # 権限が無い場合は1回だけ出す
        self.assertIn("if not _quiz_reaction_warned:", body)


class RankingAvatarTest(unittest.TestCase):
    def test_presence_avatar_reaches_scoreboard(self):
        s = Stage()
        s.note_presence("discord:1", "部員", 100, avatar=AVATAR)
        s.start_quiz_set(100, ITEMS)
        s.answer_quiz("discord:1", "部員", 1, 102, avatar=AVATAR)
        summary = s.finish_quiz_question(120, "time")
        self.assertEqual(summary["ranking"][0]["avatar"], AVATAR)
        view = s.quiz_scoreboard_view(121)
        self.assertEqual(view["ranking"][0]["avatar"], AVATAR)
        self.assertNotIn("user_key", view["ranking"][0])

    def test_starter_avatar_without_answering(self):
        s = Stage()
        s.start_quiz_set(0, ITEMS, participants={"discord:1"},
                         participant_names={"discord:1": "部員"},
                         participant_avatars={"discord:1": AVATAR})
        summary = s.finish_quiz_question(20, "time")
        self.assertEqual(summary["ranking"][0]["avatar"], AVATAR)


class UiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = (ROOT / "web_talk" / "app.js").read_text(encoding="utf-8")
        cls.css = (ROOT / "web_talk" / "style.css").read_text(encoding="utf-8")

    def test_no_card_entrance_animation(self):
        for name in ("quizBarIn", "quizBoardIn", "quizScoreRowIn",
                     "oogiriPromptIn", "oogiriResultIn", "countUpScore"):
            self.assertNotIn(name, self.css + self.app)
        self.assertNotIn("classList.add('enter')", self.app)

    def test_option_cards_use_image_assets(self):
        for name in ("quiz-bar-blue.svg", "quiz-bar-gold.svg",
                     "quiz-bar-green.svg", "quiz-bar-red.svg"):
            self.assertIn(f'vendor/{name}', self.css)
            self.assertTrue((ROOT / "web_talk" / "vendor" / name).exists())

    def test_quiz_background_kept_through_reveal_and_ranking(self):
        self.assertIn("quizBackgroundOn", self.app)
        self.assertIn("endQuizBackground", self.app)
        # 順位カードの背景は不透明にしない（quiz.mp4 が見える）
        self.assertNotIn("rgba(3,10,46,.96)", self.css)


class ServerSyncTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from web_talk import server
        self.server = server
        self.sent = []
        self._saved = (dict(server.discord_bridge), server._announcer,
                       server.stage_state, server.ANNOUNCE_GAP_SECONDS,
                       server.ANNOUNCE_RETRY_SECONDS)

    async def asyncTearDown(self):
        server = self.server
        for task in list(server._background_tasks):
            task.cancel()
        await asyncio.gather(*list(server._background_tasks),
                             return_exceptions=True)
        bridge, announcer, stage_state, gap, retry = self._saved
        server.discord_bridge.clear()
        server.discord_bridge.update(bridge)
        server._announcer = announcer
        server.stage_state = stage_state
        server.ANNOUNCE_GAP_SECONDS = gap
        server.ANNOUNCE_RETRY_SECONDS = retry

    async def test_announce_retries_until_bridge_ready(self):
        server = self.server
        server.discord_bridge.clear()   # bot未接続の状態
        server._announcer = chat_sync.AnnounceCoalescer()
        server.ANNOUNCE_GAP_SECONDS = 0.01
        server.ANNOUNCE_RETRY_SECONDS = 0.05
        server.announce_later("同期してほしい発言ですよ〜。")
        await asyncio.sleep(0.15)
        self.assertEqual(self.sent, [])   # まだ出ていないが、捨てられていない

        async def post_bot(text, silent=True, reply_to_id=None):
            self.sent.append(text)
            return True

        server.register_discord_bridge(post_bot=post_bot)
        for _ in range(50):
            if self.sent:
                break
            await asyncio.sleep(0.05)
        self.assertEqual(self.sent, ["同期してほしい発言ですよ〜。"])

    async def test_announce_later_sends_immediately_without_coalescing(self):
        server = self.server
        server._announcer = chat_sync.AnnounceCoalescer()
        server.ANNOUNCE_GAP_SECONDS = 0.01

        async def post_bot(text, silent=True, reply_to_id=None):
            self.sent.append(text)
            return True

        server.discord_bridge.clear()
        server.discord_bridge["post_bot"] = post_bot
        server.announce_later("挨拶ですよ〜。")
        server.announce_later("返事ですよ〜。")
        for _ in range(50):
            if len(self.sent) == 2:
                break
            await asyncio.sleep(0.02)
        # 2秒待たず、区切りごとに別メッセージで出る
        self.assertEqual(self.sent, ["挨拶ですよ〜。", "返事ですよ〜。"])
        self.assertEqual(server.ANNOUNCE_COALESCE_SECONDS, 0.0)

    async def test_final_ranking_is_separate_message(self):
        server = self.server
        server.stage_state = Stage()
        s = server.stage_state
        s.start_quiz_set(time.time(), ITEMS, participants={"discord:1"})
        now = time.time()
        summary = None
        for no in range(7):
            s.answer_quiz("discord:1", "部員", 1, now + 2, avatar=AVATAR)
            summary = s.finish_quiz_question(now + 20, "time")
            if no < 6:
                now += 25
                s.advance_quiz_set(now)
        result = server.quiz_result_text(summary["quiz"], "time", summary)
        ranking = server.quiz_final_ranking_text(summary)
        self.assertNotIn("最終ランキング", result)   # 結果文には混ぜない
        self.assertIn("最終ランキング", ranking)
        self.assertIn("1位 部員さん", ranking)


if __name__ == "__main__":
    unittest.main()
