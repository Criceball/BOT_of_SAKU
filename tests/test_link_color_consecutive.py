"""Webhook通常投稿・連続発言のまとめ・リンクプレビューのテスト。"""

import asyncio
import unittest

from services import chat_sync, link_preview


class WebhookColorTest(unittest.TestCase):
    def test_color_no_longer_becomes_embed_bar(self):
        # 名前の色は諦め、縦バー付き埋め込みはやめて通常投稿にする
        payload = chat_sync.webhook_payload("ソース", "こんにちは", color="#e91e63")
        self.assertEqual(payload["content"], "こんにちは")
        self.assertNotIn("embeds", payload)
        self.assertEqual(payload["allowed_mentions"], {"parse": []})
        self.assertEqual(payload["username"], "ソース")
        self.assertEqual(payload["flags"], 4096)   # 既定は通知なし

    def test_silent_false_notifies(self):
        payload = chat_sync.webhook_payload("ソース", "hi", silent=False)
        self.assertNotIn("flags", payload)

    def test_no_color_keeps_plain_content(self):
        payload = chat_sync.webhook_payload("ソース", "@everyone 見て")
        self.assertEqual(payload["content"], "@everyone 見て")
        self.assertNotIn("embeds", payload)
        self.assertEqual(payload["allowed_mentions"], {"parse": []})

    def test_bad_color_ignored(self):
        payload = chat_sync.webhook_payload("ソース", "hi", color="red")
        self.assertIn("content", payload)

    def test_embed_text_reads_description(self):
        class E:
            description = "本文です"
        self.assertEqual(chat_sync.embed_text([E()]), "本文です")
        self.assertEqual(chat_sync.embed_text([{"description": "辞書"}]), "辞書")
        self.assertEqual(chat_sync.embed_text([]), "")


class CoalescerTest(unittest.TestCase):
    def test_burst_merges_into_one(self):
        c = chat_sync.AnnounceCoalescer()
        self.assertTrue(c.add("挨拶です", 100.0))
        self.assertTrue(c.add("返事です", 101.0))
        self.assertEqual(c.flush(102.0), "挨拶です\n返事です")
        self.assertIsNone(c.flush(103.0))

    def test_duplicate_is_dropped(self):
        c = chat_sync.AnnounceCoalescer()
        c.add("同じ文", 100.0)
        self.assertFalse(c.add("同じ文", 100.5))
        c.flush(101.0)
        self.assertFalse(c.add("同じ文", 105.0))   # 直近の二重投稿
        self.assertTrue(c.add("同じ文", 200.0))    # 時間が経てば出せる


class LinkPreviewTest(unittest.TestCase):
    def test_extract_urls(self):
        text = "出典: 4Gamer\nhttps://www.4gamer.net/games/520/G052062/20261217044/。見てね https://example.com/a_(b)"
        self.assertEqual(link_preview.extract_urls(text), [
            "https://www.4gamer.net/games/520/G052062/20261217044/",
            "https://example.com/a_(b)"])

    def test_validate_public_url(self):
        public = lambda host: ["93.184.216.34"]
        self.assertTrue(link_preview.validate_public_url("https://example.com/x", public))
        # プライベートIP・ループバック・メタデータIPは止める
        for ip in ("127.0.0.1", "10.0.0.1", "192.168.1.1", "169.254.169.254", "::1"):
            self.assertIsNone(link_preview.validate_public_url(
                "https://example.com/", lambda host, ip=ip: [ip]), ip)
        self.assertIsNone(link_preview.validate_public_url("http://127.0.0.1/admin"))
        self.assertIsNone(link_preview.validate_public_url("https://localhost/"))
        self.assertIsNone(link_preview.validate_public_url("file:///etc/passwd"))
        self.assertIsNone(link_preview.validate_public_url("https://user:pass@example.com/", public))
        self.assertIsNone(link_preview.validate_public_url("https://example.com:8443/", public))
        # 解決先に1つでもプライベートが混ざれば止める（DNSリバインディング対策）
        self.assertIsNone(link_preview.validate_public_url(
            "https://example.com/", lambda host: ["93.184.216.34", "10.0.0.1"]))

    def test_validate_rejects_ipv6_and_link_local(self):
        # IPv6のループバック・ULA・リンクローカル、IPv4埋め込みのループバックも止める
        for ip in ("::1", "fd00::1", "fc00::5", "fe80::1", "::ffff:127.0.0.1", "169.254.0.1"):
            self.assertIsNone(link_preview.validate_public_url(
                "https://example.com/", lambda host, ip=ip: [ip]), ip)
            self.assertIsNone(link_preview.validate_public_url(f"http://[{ip}]/"), ip)

    def test_check_returns_pinned_addresses(self):
        # 検証で許可したIPを返し、取得側はそのIPへだけつなぐ（DNS再解決をしない）
        checked = link_preview.check_public_url("https://example.com/x", lambda host: ["93.184.216.34"])
        self.assertEqual(checked, ("https://example.com/x", ["93.184.216.34"]))
        resolved = asyncio.run(link_preview.PinnedResolver(["93.184.216.34"]).resolve("example.com", 443))
        self.assertEqual([(r["host"], r["hostname"], r["port"]) for r in resolved],
                         [("93.184.216.34", "example.com", 443)])

    def test_decode_body_uses_meta_charset_when_header_has_none(self):
        body = '<html><head><meta charset="shift_jis"><title>日本語の題名</title></head></html>'.encode("shift_jis")
        card = link_preview.parse_preview(link_preview.decode_body(body, None), "https://example.jp/")
        self.assertEqual(card["title"], "日本語の題名")
        # ヘッダーの charset があればそちらが優先される
        self.assertIn("題名", link_preview.decode_body("<title>題名</title>".encode("utf-8"), "utf-8"))
        self.assertTrue(link_preview.decode_body(b"abc", "no-such-charset"))

    def test_read_limited_reads_until_limit(self):
        class Stream:   # 1回の read は少なめにしか返さない
            def __init__(self):
                self.data = b"x" * 100
            async def read(self, n):
                chunk, self.data = self.data[:min(n, 7)], self.data[min(n, 7):]
                return chunk
        self.assertEqual(len(asyncio.run(link_preview.read_limited(Stream(), 50))), 50)
        self.assertEqual(len(asyncio.run(link_preview.read_limited(Stream(), 500))), 100)

    def test_parse_preview(self):
        html = """<html><head>
        <meta property="og:site_name" content="4Gamer.net">
        <meta property="og:title" content="体験版をリリース">
        <meta content="セーブデータは引き継ぎ可能" property="og:description">
        <meta property="og:image" content="/img/thumb.jpg">
        </head></html>"""
        card = link_preview.parse_preview(html, "https://www.4gamer.net/games/x/")
        self.assertEqual(card["site_name"], "4Gamer.net")
        self.assertEqual(card["title"], "体験版をリリース")
        self.assertEqual(card["description"], "セーブデータは引き継ぎ可能")
        self.assertEqual(card["image"], "https://www.4gamer.net/img/thumb.jpg")

    def test_parse_preview_title_fallback_and_empty(self):
        card = link_preview.parse_preview("<title>題名 &amp; 続き</title>", "https://example.com/")
        self.assertEqual(card["title"], "題名 & 続き")
        self.assertEqual(card["site_name"], "example.com")
        self.assertIsNone(link_preview.parse_preview("<html></html>", "https://example.com/"))


class AppLinkTest(unittest.TestCase):
    def test_app_linkifies_and_loads_preview(self):
        from pathlib import Path
        app = Path("web_talk/app.js").read_text(encoding="utf-8")
        self.assertIn("chatLink", app)
        self.assertIn("api/link-preview?url=", app)
        self.assertIn("loadLinkPreview(urls[0], body)", app)
        css = Path("web_talk/style.css").read_text(encoding="utf-8")
        self.assertIn(".linkCard", css)


if __name__ == "__main__":
    unittest.main()
