"""サーバーでの名前・役職色と「アプリ」バッジまわりのテスト。"""

import asyncio
import os
import unittest
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("WEB_ACCESS_KEY", "test-access-key")
os.environ.setdefault("GROQ_API_KEY", "test")
os.environ.setdefault("FISH_API_KEY", "test")
for _proxy_var in ("http_proxy", "https_proxy", "all_proxy", "no_proxy",
                   "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
    os.environ.pop(_proxy_var, None)

from services import chat_sync


class GuildNameColorTest(unittest.TestCase):
    def test_nick_wins_over_global_name(self):
        self.assertEqual(
            chat_sync.guild_display_name("サーバー名", "表示名", "全体名", "user"),
            "サーバー名")
        self.assertEqual(
            chat_sync.guild_display_name(None, None, "全体名", "user"), "全体名")
        self.assertEqual(chat_sync.guild_display_name(None, None, None, None), "参加者")

    def test_top_colored_role_wins(self):
        roles = [
            {"position": 1, "color": "#111111"},
            {"position": 5, "color": 0},            # 一番上だが色なし
            {"position": 3, "color": 0x2F9BE0},
        ]
        self.assertEqual(chat_sync.top_role_color(roles), "#2f9be0")
        self.assertIsNone(chat_sync.top_role_color([{"position": 1, "color": 0}]))
        self.assertIsNone(chat_sync.top_role_color(None))

    def test_top_role_color_accepts_objects(self):
        role = SimpleNamespace(position=2, color=SimpleNamespace(value=0xE02B3C))
        self.assertEqual(chat_sync.top_role_color([role]), "#e02b3c")

    def test_guild_avatar_url_and_safe(self):
        url = chat_sync.guild_avatar_url("123", "456", "abc")
        self.assertEqual(
            url, "https://cdn.discordapp.com/guilds/123/users/456/avatars/abc.png?size=128")
        # サーバー専用アイコンも安全チェックを通り、size=64 にそろう
        self.assertTrue(chat_sync.safe_avatar_url(url).endswith("?size=64"))
        self.assertIsNone(chat_sync.guild_avatar_url("x", "456", "abc"))

    def test_merge_identity_overwrites_name_and_color(self):
        base = {"id": "1", "name": "全体名", "avatar": None, "color": None}
        merged = chat_sync.merge_identity(
            base, {"name": "サーバー名", "color": "#2f9be0", "avatar": None})
        self.assertEqual(merged["name"], "サーバー名")
        self.assertEqual(merged["color"], "#2f9be0")
        # 引けなかったときは元のまま
        self.assertEqual(chat_sync.merge_identity(base, None)["name"], "全体名")


class BadgeCssTest(unittest.TestCase):
    def test_badge_text_is_centered(self):
        css = (Path(__file__).parent.parent / "web_talk" / "style.css").read_text()
        block = css.split(".chatApp {", 1)[1].split("}", 1)[0]
        self.assertIn("display: inline-flex", block)
        self.assertIn("align-items: center", block)
        self.assertIn("height: calc(var(--cu)*18.8)", block)


try:
    from web_talk import server
except ImportError:  # 依存が無い環境ではサーバー側テストだけ飛ばす
    server = None


@unittest.skipIf(server is None, "依存がありません")
class EnrichIdentityTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._bridge = dict(server.discord_bridge)

    async def asyncTearDown(self):
        server.discord_bridge.clear()
        server.discord_bridge.update(self._bridge)

    async def test_enrich_uses_bridge_member(self):
        async def resolve(user_id):
            self.assertEqual(user_id, "42")
            return {"name": "サーバー名", "color": "#2f9be0", "avatar": None}
        server.discord_bridge["resolve_member"] = resolve
        out = await server.enrich_identity(
            {"id": "42", "name": "全体名", "avatar": None, "color": None})
        self.assertEqual(out["name"], "サーバー名")
        self.assertEqual(out["color"], "#2f9be0")

    async def test_enrich_falls_back_without_bridge(self):
        server.discord_bridge.pop("resolve_member", None)
        out = await server.enrich_identity(
            {"id": "42", "name": "全体名", "avatar": None, "color": None})
        self.assertEqual(out["name"], "全体名")

    def test_discord_payload_prefers_nick_and_guild_avatar(self):
        payload = server._discord_payload({
            "id": "42", "username": "user", "global_name": "全体名",
            "nick": "サーバー名", "avatar": "hash",
            "_avatar_url": "https://cdn.discordapp.com/guilds/1/users/42/avatars/g.png?size=128",
        })
        self.assertEqual(payload["name"], "サーバー名")
        self.assertIn("/guilds/1/users/42/avatars/", payload["avatar"])


if __name__ == "__main__":
    unittest.main()
