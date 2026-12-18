import unittest

from services import chat_sync
from services.chat_sync import ChatBuffer, RateLimiter
from services.stage import Stage, StageError


class CleanTest(unittest.TestCase):
    def test_clean_name_strips_mentions_and_controls(self):
        self.assertEqual(chat_sync.clean_name("  @テスト\n#1 "), "テスト1")
        self.assertEqual(chat_sync.clean_name(""), "参加者")
        self.assertEqual(len(chat_sync.clean_name("あ" * 50)), chat_sync.NAME_LIMIT)

    def test_silent_prefix_display_text(self):
        # 「-」は外した形、「#」は見出しのまま。どちらも無反応投稿
        self.assertEqual(chat_sync.silent_display_text("- 独り言"), "独り言")
        self.assertEqual(chat_sync.silent_display_text("－独り言"), "独り言")
        self.assertEqual(chat_sync.silent_display_text("## 見出し"), "## 見出し")
        self.assertIsNone(chat_sync.silent_display_text("こんにちは"))

    def test_avatar_only_discord_cdn(self):
        ok = "https://cdn.discordapp.com/avatars/123/abc.png?size=128"
        # 表示は小さいので size=64 にそろえる（履歴のアイコン読み込みを軽くする）
        self.assertEqual(chat_sync.safe_avatar_url(ok),
                         "https://cdn.discordapp.com/avatars/123/abc.png?size=64")
        self.assertIsNone(chat_sync.safe_avatar_url("https://example.com/x.png"))
        self.assertIsNone(chat_sync.safe_avatar_url("javascript:alert(1)"))


class FormatTest(unittest.TestCase):
    def test_bot_post_format(self):
        self.assertEqual(chat_sync.format_bot_post("テスト", "ハロー"), "テスト：ハロー")

    def test_webhook_payload_no_mentions(self):
        payload = chat_sync.webhook_payload("テスト", "@everyone 見て",
                                            "https://cdn.discordapp.com/avatars/1/a.png")
        self.assertEqual(payload["username"], "テスト")
        self.assertEqual(payload["allowed_mentions"], {"parse": []})
        self.assertIn("avatar_url", payload)

    def test_webhook_reserved_name_and_bad_avatar(self):
        payload = chat_sync.webhook_payload("discord", "hi", "https://example.com/a.png")
        self.assertNotEqual(payload["username"], "discord")
        self.assertNotIn("avatar_url", payload)


class VoteParseTest(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(
            chat_sync.parse_vote_command("!投票 次に何する？：ラーメン/踊る/寝る"),
            ("次に何する？", ["ラーメン", "踊る", "寝る"]))
        self.assertEqual(
            chat_sync.parse_vote_command("！投票　質問: A／B"),
            ("質問", ["A", "B"]))

    def test_rejects_bad(self):
        self.assertIsNone(chat_sync.parse_vote_command("投票しよう"))
        self.assertIsNone(chat_sync.parse_vote_command("!投票 質問だけ"))
        self.assertIsNone(chat_sync.parse_vote_command("!投票 質問：1つだけ"))


class BufferTest(unittest.TestCase):
    def test_ring_and_since(self):
        buf = ChatBuffer(limit=3)
        for i in range(5):
            buf.add(f"u{i}", f"m{i}", now=100 + i)
        self.assertEqual([e["text"] for e in buf.snapshot()], ["m2", "m3", "m4"])
        self.assertEqual(buf.last_id, 5)
        self.assertEqual([e["id"] for e in buf.since(3)], [4, 5])
        self.assertEqual(buf.since(5), [])

    def test_entry_fields(self):
        buf = ChatBuffer()
        entry = buf.add("櫻井", "はい！", now=123, app=True, src="discord",
                        avatar="https://example.com/x.png")
        self.assertTrue(entry["app"])
        self.assertIsNone(entry["avatar"])   # Discord CDN 以外は落とす
        self.assertEqual(entry["at"], 123)


class RateLimitTest(unittest.TestCase):
    def test_limit_and_window(self):
        limiter = RateLimiter(limit=3, window=10)
        self.assertTrue(limiter.allow("a", 0))
        self.assertTrue(limiter.allow("a", 1))
        self.assertTrue(limiter.allow("a", 2))
        self.assertFalse(limiter.allow("a", 3))
        self.assertGreater(limiter.retry_after("a", 3), 0)
        self.assertTrue(limiter.allow("b", 3))      # 別の利用者は通る
        self.assertTrue(limiter.allow("a", 11))     # 窓が過ぎれば通る


class SessionTest(unittest.TestCase):
    def test_sign_verify(self):
        token = chat_sync.sign_session({"id": "1", "name": "テスト"}, "secret", now=100)
        body = chat_sync.verify_session(token, "secret", now=101)
        self.assertEqual(body["name"], "テスト")

    def test_tamper_and_expiry(self):
        token = chat_sync.sign_session({"id": "1"}, "secret", now=100, ttl=10)
        self.assertIsNone(chat_sync.verify_session(token, "other", now=101))
        self.assertIsNone(chat_sync.verify_session(token + "x", "secret", now=101))
        self.assertIsNone(chat_sync.verify_session(token, "secret", now=200))
        self.assertIsNone(chat_sync.verify_session("", "secret", now=101))


class ReplyGroupTest(unittest.TestCase):
    def test_reply_joins_group_without_splitting(self):
        # separate=False の返信先は、区切りを分けず、返信先がまだ無い区切りに付くだけ
        c = chat_sync.AnnounceCoalescer()
        c.add("一つ目", 100.0)
        c.add("二つ目", 101.0, reply_to_id="555")
        c.add("三つ目", 102.0, reply_to_id="666")
        self.assertEqual(c.flush_segment_items(103.0),
                         [{"text": "一つ目\n二つ目\n三つ目", "reply_to_id": "555"}])


class PollTest(unittest.TestCase):
    def test_vote_and_view(self):
        s = Stage()
        s.start_poll(0, "次に何する？", ["ラーメン", "踊る"])
        view = s.vote_poll("u1", 0, 1)
        self.assertEqual(view["counts"], [1, 0])
        view = s.vote_poll("u1", 1, 2)   # 入れ直し
        self.assertEqual(view["counts"], [0, 1])
        self.assertIsNone(s.vote_poll("u2", 5, 2))
        self.assertIsNone(s.poll_view(999))

    def test_start_twice_and_bad_options(self):
        s = Stage()
        s.start_poll(0, "q", ["a", "b"])
        with self.assertRaises(StageError):
            s.start_poll(1, "q2", ["a", "b"])
        with self.assertRaises(StageError):
            Stage().start_poll(0, "q", ["a"])


class SilentAndColorTest(unittest.TestCase):
    def test_silent_prefixes(self):
        for t in ["-独り言", "－独り言", "#見出し", "＃見出し", "  -x"]:
            self.assertTrue(chat_sync.is_silent(t), t)
        for t in ["こんにちは", "1000", "a-b"]:
            self.assertFalse(chat_sync.is_silent(t), t)

    def test_strip_dash_keeps_hash(self):
        self.assertEqual(chat_sync.strip_dash("- 独り言"), "独り言")
        self.assertEqual(chat_sync.strip_dash("－独り言"), "独り言")
        self.assertEqual(chat_sync.strip_dash("## 見出し"), "## 見出し")

    def test_safe_color_only_hex(self):
        self.assertEqual(chat_sync.safe_color("#1abc9c"), "#1abc9c")
        self.assertIsNone(chat_sync.safe_color("red"))
        self.assertIsNone(chat_sync.safe_color("#12345"))
        self.assertIsNone(chat_sync.safe_color(None))

    def test_buffer_keeps_color(self):
        buf = ChatBuffer()
        entry = buf.add("テスト", "こんにちは", 0, color="#ff0000")
        self.assertEqual(entry["color"], "#ff0000")
        self.assertIsNone(buf.add("テスト", "x", 0, color="bad")["color"])


if __name__ == "__main__":
    unittest.main()
