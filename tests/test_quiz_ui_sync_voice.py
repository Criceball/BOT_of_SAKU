"""実機改善13点＋入力欄位置（2026-12-18）の回帰テスト。

- 選択肢の色は六角形SVGで付け、四角い背景色ではみ出さない
- 問題タイトルも六角形バーで2行まで、選択肢は必ず1行（文字を小さくする）
- 途中ランキングの文字は白、「第4問／7問・最大50点」は出さず「2/7」だけ
- アプリ側で選択してもDiscordへ数字を書かない（区切りは返信形式、書き込みは最小限）
- 「#」見出しに反応しない、「-」は外した形で出す、見出しは大きい太字
- ゲーム中の入室挨拶はアプリ内表示と読み上げだけ
- クイズ音声は1問目を先に生成してから開始し、次問を解いている間に作る
- 字幕は喋り終わったら消える
- 入力欄は本家スクショとの重ね実測でアクティビティ内55cuまで上げる
"""

import asyncio
import json
import os
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("WEB_ACCESS_KEY", "test-access-key")
os.environ.setdefault("GROQ_API_KEY", "test")
os.environ.setdefault("FISH_API_KEY", "test")
for _proxy_var in ("http_proxy", "https_proxy", "all_proxy", "no_proxy",
                   "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
    os.environ.pop(_proxy_var, None)

ROOT = Path(__file__).resolve().parent.parent

try:
    from services import chat_sync
    from services.stage import Stage
    from web_talk import server
except ImportError as e:  # 依存が無い環境では飛ばす
    if e.name and e.name.split(".")[0] in {"aiohttp", "google", "requests",
                                           "groq", "fishaudio", "dotenv"}:
        raise unittest.SkipTest(f"依存がありません: {e.name}")
    raise


def read(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


class QuizBarCssTest(unittest.TestCase):
    def test_state_colours_do_not_overflow_hexagon(self):
        millionaire = read("web_talk/vendor/millionaire.css")
        # 四角い背景色は六角形からはみ出すので、状態色はSVG素材に任せる
        self.assertNotIn("background-color: rgba(251, 158, 0", millionaire)
        self.assertNotIn("background-color: rgba(0, 255, 3", millionaire)
        self.assertNotIn("background-color: rgba(255, 0, 0", millionaire)
        self.assertNotIn("background: rgb(16, 48, 112)", millionaire)
        css = read("web_talk/style.css")
        for asset in ("quiz-bar-blue.svg", "quiz-bar-gold.svg",
                      "quiz-bar-green.svg", "quiz-bar-red.svg"):
            self.assertIn(asset, css)

    def test_title_two_lines_options_one_line(self):
        css = read("web_talk/style.css")
        app = read("web_talk/app.js")
        self.assertIn("-webkit-line-clamp: 2", css)          # タイトルは2行まで
        self.assertIn(".quizOption .quizText", css)
        self.assertIn("white-space: nowrap", css)            # 選択肢は1行
        self.assertIn("function fitQuizText(el, maxLines)", app)
        self.assertIn("fitQuizText($('quizQuestion'), 2)", app)
        self.assertIn("fitQuizText(textEl, 1)", app)
        # Canvas（合成PiP）側も同じ：タイトル2行まで、選択肢は縮小して1行
        self.assertIn(".slice(0, 2)", app)
        self.assertIn("optFont", app)

    def test_scoreboard_white_and_simple_label(self):
        css = read("web_talk/style.css")
        app = read("web_talk/app.js")
        index = read("web_talk/index.html")
        self.assertIn(".quizScoreRow.top { color: #fff; }", css)
        self.assertNotIn('id="quizMeta"', index)
        self.assertNotIn("最大${meta.max_points", app)
        self.assertNotIn("現在の順位", app)
        self.assertIn("`${board.question_no}/${board.total_questions}`", app)

    def test_heading_rendering_and_subtitle_hide(self):
        css = read("web_talk/style.css")
        app = read("web_talk/app.js")
        for cls in ("chatHeading1", "chatHeading2", "chatHeading3"):
            self.assertIn(cls, css)
            self.assertIn("chatHeading${m[1].length}", app)
        self.assertIn("hideSubtitle();   // 喋り終わったら字幕を消す", app)

    def test_input_bar_matches_native_overlay(self):
        css = read("web_talk/style.css")
        # 921px幅スクショ重ね実測：本家103px vs 自アプリ24px、差79px≒35cu
        self.assertIn("html.activity #room.beta #chatPanel "
                      "{ --input-bottom-pad: calc(var(--cu)*55", css)
        self.assertIn("#chatPanel.keyboard-open, "
                      "html.activity #room.beta #chatPanel.keyboard-open", css)
        # キーボード表示時は下余白なし
        self.assertIn("--input-bottom-pad: 0px; }", css)


class ServerStateBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._saved = (dict(server.discord_bridge), server.stage_state,
                       server.chat_buffer, server._announcer,
                       server._quiz_post_question, server.bot_drive.get_text,
                       dict(server._tts_cache), dict(server._tts_tasks))
        server.discord_bridge.clear()
        server.stage_state = Stage()
        server.chat_buffer = chat_sync.ChatBuffer()
        server._announcer = chat_sync.AnnounceCoalescer()
        server._quiz_post_question = None
        server._tts_cache.clear()
        server._tts_tasks.clear()

    async def asyncTearDown(self):
        for task in list(server._background_tasks):
            task.cancel()
        await asyncio.gather(*list(server._background_tasks),
                             return_exceptions=True)
        (bridge, stage_state, chat_buffer, announcer, post_question,
         get_text, tts_cache, tts_tasks) = self._saved
        server.discord_bridge.clear()
        server.discord_bridge.update(bridge)
        server.stage_state = stage_state
        server.chat_buffer = chat_buffer
        server._announcer = announcer
        server._quiz_post_question = post_question
        server.bot_drive.get_text = get_text
        server._tts_cache.clear()
        server._tts_cache.update(tts_cache)
        server._tts_tasks.clear()
        server._tts_tasks.update(tts_tasks)


class FakeRequest:
    def __init__(self, data):
        self._data = data
        self.remote = "203.0.113.1"
        self.headers = {}

    async def json(self):
        return self._data

    def get(self, key, default=None):
        return default


def body_of(response):
    return json.loads(response.body)


class SilentPostTest(ServerStateBase):
    async def test_dash_and_heading_go_to_chat_comment_and_discord(self):
        posted = []

        async def post_user(text, color=None, silent=True):
            posted.append(text)
            return 123

        server.discord_bridge["post_user"] = post_user
        for text, display in (("- 独り言です", "独り言です"),
                              ("## 見出しです", "## 見出しです")):
            response = await server.beta_post(
                FakeRequest({"text": text, "name": "部員"}))
            body = body_of(response)
            self.assertEqual(body["kind"], "silent")
            self.assertEqual(body["chat"]["text"], display)
        await asyncio.sleep(0.05)
        # Discord側にも「-」を外した形・見出しのまま書き込まれる
        self.assertIn("部員：独り言です", posted)
        self.assertIn("部員：## 見出しです", posted)
        # コメント（弾幕）にも流れる
        comments = [e["text"] for e in server.stage_log
                    if e["kind"] == "comment"]
        self.assertIn("独り言です", comments)
        self.assertIn("## 見出しです", comments)


class GreetingDuringGameTest(ServerStateBase):
    async def test_greeting_app_only_during_quiz(self):
        items = [{"q": f"Q{i}", "options": ["a", "b", "c", "d"],
                  "answer": 0, "why": "解説"} for i in range(7)]
        server.stage_state.start_quiz_set(time.time(), items, participants=set())
        # ゲーム中はDiscordへ書く文を返さない（アプリ内表示と読み上げだけ）
        self.assertIsNone(server.stage_greet("途中参加"))
        texts = [e["text"] for e in server.chat_buffer.snapshot()]
        self.assertTrue(any("途中参加" in t for t in texts))
        speak = [e for e in server.stage_log if e["kind"] == "greeting"]
        self.assertTrue(speak and speak[-1]["sentences"])

    async def test_greeting_announced_outside_game(self):
        greeting = server.stage_greet("通常入室")
        self.assertTrue(greeting and "通常入室" in greeting)


class QuizAnswerMarkerTest(ServerStateBase):
    async def test_answer_does_not_post_digit_marker(self):
        # 数字を書いてすぐ消しても、消えた時点で隣接関係が戻り区切りにならない。
        # うるさいので廃止し、区切りは返信形式、クイズ投稿は編集で最小限にする。
        items = [{"q": f"Q{i}", "options": ["a", "b", "c", "d"],
                  "answer": 0, "why": "解説"} for i in range(7)]
        server.stage_state.start_quiz_set(time.time(), items,
                                          participants={"other"})
        poster = server.Poster(user_key="web:1", name="部員", avatar=None,
                               color=None)
        response = await server._stage_action_quiz_answer(poster, {"index": 2})
        self.assertEqual(response.status, 200)
        self.assertNotIn("post_quiz_answer_marker", server.discord_bridge)

    def test_no_digit_marker_bridge(self):
        bot_src = read("bot.py")
        self.assertNotIn("_bridge_post_quiz_answer_marker", bot_src)
        self.assertIn("post_quiz_result=_bridge_post_quiz_result", bot_src)

class QuizVoicePrewarmTest(ServerStateBase):
    async def test_tts_cache_dedupes_generation(self):
        calls = []

        async def fake_generate(text, crazy, emotion):
            calls.append(text)
            await asyncio.sleep(0.01)
            return b"mp3:" + text.encode()

        with mock.patch.object(server, "_generate_tts_bytes", fake_generate):
            first, second = await asyncio.gather(
                server.get_tts_audio("第1問ですよ〜。"),
                server.get_tts_audio("第1問ですよ〜。"))
            third = await server.get_tts_audio("第1問ですよ〜。")
        self.assertEqual(first, second)
        self.assertEqual(first, third)
        self.assertEqual(calls, ["第1問ですよ〜。"])   # 生成は1回だけ

    async def test_quiz_starts_after_first_voice_ready(self):
        csv_text = "問題,選択肢1,選択肢2,選択肢3,選択肢4,正解,解説\n" + "\n".join(
            f"Q{i},a,b,c,d,2,解説{i}" for i in range(10))
        server.bot_drive.get_text = lambda name: csv_text
        order = []

        async def slow_prewarm(texts, crazy=False):
            if not order:
                # 1問目の生成中は問題が画面に出ていないこと
                self.assertIsNone(server.stage_state.quiz_view(time.time()))
            order.append(("prewarm", list(texts)))
            await asyncio.sleep(0.05)

        async def post_question(quiz):
            order.append(("discord", quiz["question_no"]))
            return True

        with mock.patch.object(server, "prewarm_tts", slow_prewarm):
            quiz = await server.start_quiz_from_web(
                "discord:1", post_question=post_question)
            # 出題後は次の問題等の先行生成が後ろで走る
            await asyncio.sleep(0.05)
        self.assertEqual(order[0][0], "prewarm")
        self.assertTrue(any("第1問ですよ〜" in t for t in order[0][1]))
        self.assertIsNotNone(server.stage_state.quiz_view(time.time()))
        # 回答時間は音声生成のあとから数える
        self.assertGreater(quiz["ends_at"] - time.time(), 19)
        # 解いている間に作る分：正解発表の頭＋次の問題文
        later = [texts for kind, texts in order if kind == "prewarm"][1:]
        self.assertTrue(any(any("正解は" in t for t in texts)
                            for texts in later))
        self.assertTrue(any(any("第2問ですよ〜" in t for t in texts)
                            for texts in later))


class QuizSoundLoadTest(unittest.TestCase):
    def test_sound_is_loaded_and_created_once_per_name(self):
        # 同時に2回鳴らしても Audio は1つ（2つ目が上書きして1つ目が止められなくなるのを防ぐ）
        app = read("web_talk/app.js")
        self.assertIn("function loadQuizSound(name)", app)
        load = app[app.index("function loadQuizSound(name)"):app.index("async function playQuizSound(name)")]
        # Promise を先に置いてから読み込みを待つ
        self.assertLess(load.index("quizSoundPlayers.set(name, loading)"), load.index("quizSoundPlayers.get(name)"))
        self.assertNotIn("quizSoundPlayers.set(name, audio)", app)
        self.assertIn("quizSoundNow = audio;", app)


if __name__ == "__main__":
    unittest.main()
