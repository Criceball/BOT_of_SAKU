"""Discord発言の区切り（返信形式）とニコニコ風弾幕の回帰テスト。

- Discordは同じ作者の連続投稿を1ヘッダーにまとめるため、区切りは
  返信形式で出す。クイズのDiscord書き込みは編集中心で最小限にする。
- 弾幕は [red big ue] のようなニコニコ風コマンドを受け付け、色・
  大きさ・位置を付ける。75文字制限・同じコメント連続不可・連投制限。
"""

import asyncio
import os
import shutil
import subprocess
import time
import unittest
from pathlib import Path

os.environ.setdefault("WEB_ACCESS_KEY", "test-access-key")
os.environ.setdefault("GROQ_API_KEY", "test")
os.environ.setdefault("FISH_API_KEY", "test")
for _proxy_var in ("http_proxy", "https_proxy", "all_proxy", "no_proxy",
                   "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
    os.environ.pop(_proxy_var, None)

ROOT = Path(__file__).resolve().parent.parent

try:
    from services import chat_sync
    from web_talk import server
except ImportError as e:
    if e.name and e.name.split(".")[0] in {"aiohttp", "google", "requests",
                                           "groq", "fishaudio", "dotenv"}:
        raise unittest.SkipTest(f"依存がありません: {e.name}")
    raise


def read(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


class NicoParseTest(unittest.TestCase):
    def test_color_size_position(self):
        parsed = chat_sync.parse_nico_comment("[red big ue] こんにちは")
        self.assertEqual(parsed, {"color": "#FF0000", "size": "big",
                                  "position": "ue", "text": "こんにちは"})

    def test_defaults_and_premium_color(self):
        parsed = chat_sync.parse_nico_comment("[blue2] やあ")
        self.assertEqual(parsed["color"], "#3399FF")
        self.assertEqual(parsed["size"], "medium")
        self.assertEqual(parsed["position"], "naka")

    def test_leftmost_command_wins(self):
        parsed = chat_sync.parse_nico_comment("[red blue big small shita ue] 本文")
        self.assertEqual(parsed["color"], "#FF0000")
        self.assertEqual(parsed["size"], "big")
        self.assertEqual(parsed["position"], "shita")

    def test_html_color_code(self):
        parsed = chat_sync.parse_nico_comment("[#ff8800] 本文")
        self.assertEqual(parsed["color"], "#FF8800")

    def test_unknown_bracket_is_normal_text(self):
        self.assertIsNone(chat_sync.parse_nico_comment("[メモ] 買い物リスト"))
        self.assertIsNone(chat_sync.parse_nico_comment("[red]"))
        self.assertIsNone(chat_sync.parse_nico_comment("普通の発言"))

    def test_text_limited_to_75(self):
        parsed = chat_sync.parse_nico_comment("[red] " + "あ" * 100)
        self.assertEqual(len(parsed["text"]), 75)

    def test_command_is_silent(self):
        # コマンド付きは櫻井が返事せず、チャットと弾幕に出すだけ
        self.assertTrue(chat_sync.is_silent("[red big ue] こんにちは"))
        self.assertFalse(chat_sync.is_silent("[メモ] こんにちは"))


class AnnounceReplyTest(unittest.TestCase):
    def test_segments_carry_reply_target(self):
        coalescer = chat_sync.AnnounceCoalescer()
        coalescer.add("挨拶です", 100.0, separate=True, reply_to_id=123)
        coalescer.add("返事です", 100.1, separate=True)
        items = coalescer.flush_segment_items(101.0)
        self.assertEqual(items, [{"text": "挨拶です", "reply_to_id": "123"},
                                 {"text": "返事です", "reply_to_id": None}])

    def test_requeue_keeps_reply_target(self):
        coalescer = chat_sync.AnnounceCoalescer()
        coalescer.add("挨拶です", 100.0, separate=True, reply_to_id="123")
        items = coalescer.flush_segment_items(101.0)
        coalescer.requeue_front(items)
        self.assertEqual(coalescer.flush_segment_items(102.0), items)


class StageCommentTest(unittest.TestCase):
    def setUp(self):
        server.stage_log.clear()
        server._last_comment_by_user.clear()
        server.comment_limiter = chat_sync.RateLimiter(limit=8, window=10)

    def test_nico_meta_and_body(self):
        self.assertTrue(server.stage_comment(
            "部員", "[red big ue] こんにちは", "web:1", src="web"))
        event = server.stage_log[-1]
        self.assertEqual(event["kind"], "comment")
        self.assertEqual(event["text"], "こんにちは")
        self.assertEqual(event["meta"]["nico"],
                         {"color": "#FF0000", "size": "big", "position": "ue"})

    def test_same_comment_not_repeated(self):
        self.assertTrue(server.stage_comment("部員", "同じ", "web:1"))
        self.assertFalse(server.stage_comment("部員", "同じ", "web:1"))
        self.assertTrue(server.stage_comment("部員", "同じ", "web:2"))

    def test_rate_limit_only_thins_danmaku(self):
        for i in range(8):
            self.assertTrue(server.stage_comment("部員", f"コメント{i}", "web:1"))
        self.assertFalse(server.stage_comment("部員", "コメント8", "web:1"))

    def test_plain_text_limited_to_75(self):
        server.stage_comment("部員", "あ" * 100, "web:1")
        self.assertEqual(len(server.stage_log[-1]["text"]), 75)


class DiscordWiringTest(unittest.TestCase):
    def test_reply_form_separator(self):
        bot = read("bot.py")
        self.assertIn("async def _send_sakurai", bot)
        self.assertIn('kwargs["reference"] = channel.get_partial_message(target)', bot)
        self.assertIn('kwargs["mention_author"] = False', bot)
        self.assertIn("DISCORD_GROUP_SECONDS = 7 * 60", bot)
        self.assertIn("_reset_sakurai_chain(message.channel.id)", bot)
        # 返事はユーザーの発言へ、出題は開始した人の発言へ返信する
        self.assertIn("announce_to_discord(entry[\"text\"], reply_to_id=message.id)", bot)
        self.assertIn("starter_message_id=message.id", bot)
        self.assertIn("reply_to_id=starter_message_id", bot)

    def test_quiz_discord_writes_are_minimal(self):
        bot = read("bot.py")
        server_src = read("web_talk/server.py")
        # 2問目以降と途中結果は同じメッセージの編集。新規は最終ランキングだけ
        self.assertIn('quiz.get("question_no", 1) > 1 and await _edit_quiz_message', bot)
        self.assertIn("post_quiz_result=_bridge_post_quiz_result", bot)
        self.assertIn('post_result(text, final=bool(summary["final"]))', server_src)
        self.assertNotIn("post_quiz_answer_marker", bot + server_src)

    def test_chat_text_split_terminates_on_any_newline(self):
        # \r や U+2028 で割れる見出しで、appendChatText が同じ文字列を呼び続けないこと
        node = shutil.which("node")
        if not node:
            self.skipTest("node がありません")
        script = r"""
const src = require('fs').readFileSync(process.argv[1], 'utf8');
const start = src.indexOf('function appendChatText(');
let depth = 0, end = -1;
for (let i = src.indexOf('{', start); i < src.length; i++) {
  if (src[i] === '{') depth++;
  else if (src[i] === '}' && --depth === 0) { end = i + 1; break; }
}
const mk = (tag) => ({ tag, children: [], className: '', appendChild(c) { this.children.push(c); return c; },
  addEventListener() {} });
const document = { createElement: mk, createTextNode: (t) => ({ tag: '#text', text: t }) };
const appendChatText = new Function('document', 'openChatLink',
  src.slice(start, end) + '; return appendChatText;')(document, () => {});
for (const text of ['x\r# y', 'x\u2028# y', 'a\r\n## b\rc']) appendChatText(mk('div'), text);
console.log('terminated');
"""
        out = subprocess.run([node, "-e", script, str(ROOT / "web_talk/app.js")],
                             capture_output=True, text=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("terminated", out.stdout)

    def test_danmaku_emoji_replaced_for_plain_text_too(self):
        app = read("web_talk/app.js")
        # 絵文字の置き換えは見出しの判定より前に1回だけ行い、本文（見出しなし）にも使う
        self.assertIn("const flat = String(raw).replace(/<a?:(\\w{2,32}):\\d{5,25}>/g, ':$1:');", app)
        self.assertIn("(h ? h[2] : flat).slice(0, 75)", app)

    def test_app_danmaku_style(self):
        app = read("web_talk/app.js")
        self.assertIn("const NICO_MODE = { naka: 1, shita: 4, ue: 5 }", app)
        self.assertIn("flowComment(e.text, meta)", app)
        self.assertIn("shadow: true", app)
        css = read("web_talk/style.css")
        self.assertIn("#commentStage .cmt.reverse-shadow", css)


class QuizResultAnnounceTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        server.stage_log.clear()
        server.chat_buffer = chat_sync.ChatBuffer()
        server.discord_bridge.clear()
        server._announcer = chat_sync.AnnounceCoalescer()
        server._quiz_post_question = None
        items = [{"q": f"Q{i}", "options": ["a", "b", "c", "d"],
                  "answer": 0, "why": "解説"} for i in range(7)]
        server.stage_state.start_quiz_set(time.time(), items,
                                          participants={"other"})

    async def test_interim_result_edits_instead_of_posting(self):
        edits = []
        posts = []

        async def post_quiz_result(text, final=False):
            edits.append((text, final))
            return True

        async def post_bot(text, silent=True, reply_to_id=None):
            posts.append(text)
            return True

        server.discord_bridge["post_quiz_result"] = post_quiz_result
        server.discord_bridge["post_bot"] = post_bot
        self.assertTrue(await server.finish_quiz_now("time"))
        await asyncio.sleep(0.2)
        self.assertEqual(len(edits), 1)          # 途中結果は編集だけ
        self.assertFalse(edits[0][1])
        self.assertEqual(posts, [])              # 新規メッセージは出さない
        for task in list(server._background_tasks):
            task.cancel()


if __name__ == "__main__":
    unittest.main()
