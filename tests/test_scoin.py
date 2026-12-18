"""S-coin（櫻井bot内の仮想通貨）のテスト。

- 台帳：初回／デイリーボーナス、冪等性、日次上限、残高不足、履歴、ランキング
- 賭け：上限（50S・残高の半分）、確定（クイズ3倍・大喜利4倍・返金）、二重確定防止
- 匿名参加者は口座を持てないこと、換金所の受け口、管理者調整
- 保存：Upstash（偽物）への書き込みと読み戻し、未確定の賭け金の返金
- サーバー連携：クイズ終了時の配布、投票報酬、S-coinスパチャ、パネル用API
"""

import json
import os
import time
import unittest
from unittest import mock
from datetime import datetime
from pathlib import Path

os.environ.setdefault("WEB_ACCESS_KEY", "test-access-key")
os.environ.setdefault("GROQ_API_KEY", "test")
os.environ.setdefault("FISH_API_KEY", "test")
for _proxy_var in ("http_proxy", "https_proxy", "all_proxy", "no_proxy",
                   "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
    os.environ.pop(_proxy_var, None)

from services import scoin  # noqa: E402
from services.common import JST  # noqa: E402
from services.scoin import ScoinError, ScoinLedger  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 12, 18, 12, 0, tzinfo=JST).timestamp()
DAY = 86400


class LedgerTest(unittest.TestCase):
    def setUp(self):
        self.ledger = ScoinLedger()

    def test_welcome_and_daily_bonus_once(self):
        acct = self.ledger.ensure_account("111", "部員", NOW)
        self.assertEqual(acct.balance, scoin.WELCOME_BONUS + scoin.DAILY_BONUS)
        # 同じ日に何度触れても増えない
        self.ledger.ensure_account("111", "部員", NOW + 3600)
        self.assertEqual(self.ledger.get_balance("111"), 120)
        # 翌日はデイリー分だけ増える
        self.ledger.ensure_account("111", "部員", NOW + DAY)
        self.assertEqual(self.ledger.get_balance("111"), 140)

    def test_idempotent_award(self):
        for _ in range(3):
            self.ledger.award("discord:111", "部員", 30, "quiz_correct",
                              "quiz-1:discord:111:reward", NOW, cap_category="quiz")
        self.assertEqual(self.ledger.get_balance("111"), 120 + 30)

    def test_daily_cap_partial_and_reset_next_day(self):
        for i in range(20):   # 30S×20回でもクイズは1日300Sまで
            self.ledger.award("discord:111", "部員", 30, "quiz_correct",
                              f"quiz-{i}:reward", NOW + i, cap_category="quiz")
        self.assertEqual(self.ledger.get_balance("111"), 120 + 300)
        result = self.ledger.award("discord:111", "部員", 30, "quiz_correct",
                                   "quiz-x:reward", NOW + 100, cap_category="quiz")
        self.assertTrue(result["capped"])
        self.assertEqual(result["delta"], 0)
        # 翌日はまた稼げる（デイリー20Sも付く）
        self.ledger.award("discord:111", "部員", 30, "quiz_correct",
                          "quiz-next:reward", NOW + DAY, cap_category="quiz")
        self.assertEqual(self.ledger.get_balance("111"), 120 + 300 + 20 + 30)

    def test_reaction_interval_and_cap(self):
        for i in range(30):
            self.ledger.award("discord:111", "部員", 1, "reaction",
                              f"reaction:{i}", NOW + i * 61,
                              cap_category="reaction",
                              min_interval=scoin.REACTION_INTERVAL)
        self.assertEqual(self.ledger.get_balance("111"), 120 + 10)  # 1日10Sまで
        # 間隔が短い分は付かない
        result = self.ledger.award("discord:222", "別人", 1, "reaction",
                                   "reaction:a", NOW, cap_category="reaction",
                                   min_interval=scoin.REACTION_INTERVAL)
        self.assertEqual(result["delta"], 1)
        result = self.ledger.award("discord:222", "別人", 1, "reaction",
                                   "reaction:b", NOW + 10, cap_category="reaction",
                                   min_interval=scoin.REACTION_INTERVAL)
        self.assertEqual(result["delta"], 0)

    def test_anonymous_has_no_account(self):
        self.assertIsNone(self.ledger.award(
            "web:203.0.113.1", "匿名", 30, "quiz_correct", "k", NOW,
            cap_category="quiz"))
        self.assertEqual(self.ledger.accounts, {})
        with self.assertRaises(ScoinError):
            self.ledger.place_bet("web:203.0.113.1", "匿名", "quiz", "e1", 10, NOW)
        with self.assertRaises(ScoinError):
            self.ledger.spend_superchat("web:203.0.113.1", "匿名", 10, NOW, "k")

    def test_balance_never_negative(self):
        self.ledger.ensure_account("111", "部員", NOW)   # 120S
        with self.assertRaises(ScoinError):
            self.ledger.apply_delta("111", "部員", -121, "superchat_scoin", "k1", NOW)
        self.assertEqual(self.ledger.get_balance("111"), 120)
        self.ledger.apply_delta("111", "部員", -120, "superchat_scoin", "k2", NOW)
        self.assertEqual(self.ledger.get_balance("111"), 0)

    def test_history_and_ranking(self):
        self.ledger.ensure_account("111", "あ", NOW)
        self.ledger.ensure_account("222", "い", NOW)
        self.ledger.award("discord:222", "い", 30, "quiz_correct", "k",
                          NOW, cap_category="quiz")
        ranking = self.ledger.ranking()
        self.assertEqual([(r["name"], r["balance"]) for r in ranking],
                         [("い", 150), ("あ", 120)])
        history = self.ledger.history("222")
        self.assertEqual(history[0]["reason"], "quiz_correct")
        self.assertEqual(history[0]["label"], "クイズ正解")
        self.assertEqual(history[0]["balance"], 150)
        self.assertEqual(self.ledger.history("999"), [])
        self.assertIsNone(self.ledger.get_balance("999"))


class BetTest(unittest.TestCase):
    def setUp(self):
        self.ledger = ScoinLedger()
        self.ledger.ensure_account("111", "部員", NOW)   # 120S

    def test_bet_cap_is_half_balance_and_max_50(self):
        self.assertEqual(scoin.bet_cap(0), 0)
        self.assertEqual(scoin.bet_cap(9), 0)
        self.assertEqual(scoin.bet_cap(15), 10)
        self.assertEqual(scoin.bet_cap(120), 50)
        self.assertEqual(scoin.bet_cap(10000), 50)
        with self.assertRaises(ScoinError):
            self.ledger.place_bet("discord:111", "部員", "quiz", "e1", 51, NOW)
        with self.assertRaises(ScoinError):
            self.ledger.place_bet("discord:111", "部員", "quiz", "e1", 5, NOW)

    def test_quiz_bet_payout_and_no_double_settle(self):
        self.ledger.place_bet("discord:111", "部員", "quiz", "e1", 50, NOW)
        self.assertEqual(self.ledger.get_balance("111"), 70)
        with self.assertRaises(ScoinError):   # 同じイベントに2回は賭けられない
            self.ledger.place_bet("discord:111", "部員", "quiz", "e1", 10, NOW)
        settled = self.ledger.settle_bets("quiz", "e1", ["discord:111"], 3, NOW + 20)
        self.assertEqual(settled[0]["payout"], 150)
        self.assertEqual(self.ledger.get_balance("111"), 220)
        # 二重確定しても増えない
        self.assertEqual(self.ledger.settle_bets("quiz", "e1", ["discord:111"], 3, NOW + 21), [])
        self.assertEqual(self.ledger.get_balance("111"), 220)

    def test_losing_bet_and_refund(self):
        self.ledger.place_bet("discord:111", "部員", "oogiri", "e2", 30, NOW)
        settled = self.ledger.settle_bets("oogiri", "e2", ["discord:999"], 4, NOW)
        self.assertEqual(settled[0]["payout"], 0)
        self.assertEqual(self.ledger.get_balance("111"), 90)
        # 回答が少なすぎた等の返金
        self.ledger.place_bet("discord:111", "部員", "oogiri", "e3", 30, NOW)
        settled = self.ledger.settle_bets("oogiri", "e3", [], 4, NOW, refund_all=True)
        self.assertTrue(settled[0]["refunded"])
        self.assertEqual(self.ledger.get_balance("111"), 90)

    def test_cancel_bet(self):
        self.ledger.place_bet("discord:111", "部員", "quiz", "e4", 10, NOW)
        self.assertTrue(self.ledger.cancel_bet("discord:111", "quiz", "e4", NOW))
        self.assertEqual(self.ledger.get_balance("111"), 120)


class ExchangeAndAdminTest(unittest.TestCase):
    def setUp(self):
        self.ledger = ScoinLedger()
        self.ledger.ensure_account("111", "部員", NOW)   # 120S

    def test_exchange_debit_credit_idempotent(self):
        result = self.ledger.exchange_debit("111", 100, "ex-1", NOW, detail="好感度へ")
        self.assertEqual(result["balance"], 20)
        # 再送されても二重に引かれない
        result = self.ledger.exchange_debit("111", 100, "ex-1", NOW)
        self.assertTrue(result["duplicate"])
        self.assertEqual(self.ledger.get_balance("111"), 20)
        with self.assertRaises(ScoinError):   # 残高不足
            self.ledger.exchange_debit("111", 21, "ex-2", NOW)
        with self.assertRaises(ScoinError):   # 口座なし
            self.ledger.exchange_debit("999", 1, "ex-3", NOW)
        # 失敗時の返金（同じexchange_idでcredit）も1回だけ
        self.ledger.exchange_credit("111", "部員", 100, "ex-1", NOW, detail="返金")
        self.ledger.exchange_credit("111", "部員", 100, "ex-1", NOW, detail="返金")
        self.assertEqual(self.ledger.get_balance("111"), 120)
        reasons = [e["reason"] for e in self.ledger.history("111")]
        self.assertIn("exchange_out", reasons)
        self.assertIn("exchange_in", reasons)

    def test_admin_adjust_requires_reason_and_is_recorded(self):
        with self.assertRaises(ScoinError):
            self.ledger.admin_adjust("111", "部員", 50, "", "999", NOW)
        result = self.ledger.admin_adjust("111", "部員", 50, "イベント景品",
                                          "999", NOW, idempotency_key="admin:1")
        self.assertEqual(result["balance"], 170)
        # 同じ操作の再送は二重にならない
        self.ledger.admin_adjust("111", "部員", 50, "イベント景品",
                                 "999", NOW, idempotency_key="admin:1")
        self.assertEqual(self.ledger.get_balance("111"), 170)
        entry = self.ledger.history("111")[0]
        self.assertEqual(entry["reason"], "admin_adjust")
        self.assertIn("イベント景品", entry["detail"])
        self.assertIn("999", entry["detail"])


class FakeUpstash:
    """Upstash Redis のパイプラインの偽物（SADD/SMEMBERS/SET/GETだけ）。"""

    def __init__(self):
        self.sets = {}
        self.values = {}

    async def run(self, commands):
        results = []
        for cmd in commands:
            op = cmd[0]
            if op == "SADD":
                self.sets.setdefault(cmd[1], set()).add(cmd[2])
                results.append(1)
            elif op == "SMEMBERS":
                results.append(sorted(self.sets.get(cmd[1], set())))
            elif op == "SET":
                self.values[cmd[1]] = cmd[2]
                results.append("OK")
            elif op == "GET":
                results.append(self.values.get(cmd[1]))
            else:   # pragma: no cover
                raise AssertionError(op)
        return results


class PersistenceTest(unittest.IsolatedAsyncioTestCase):
    async def test_persist_and_reload_refunds_pending_bet(self):
        store = FakeUpstash()
        ledger = ScoinLedger(runner=store.run)
        self.assertTrue(ledger.persistent())
        ledger.ensure_account("111", "部員", NOW)
        ledger.place_bet("discord:111", "部員", "quiz", "e1", 50, NOW)
        await ledger.persist("111")
        self.assertEqual(ledger.get_balance("111"), 70)

        # 再起動を模す：新しい台帳で読み戻すと、未確定の賭け金は返金される
        ledger2 = ScoinLedger(runner=store.run)
        await ledger2.ensure_loaded()
        self.assertEqual(ledger2.get_balance("111"), 120)
        self.assertEqual(ledger2.history("111")[0]["reason"], "bet_refund")
        # 冪等キーも残っているので、同じ報酬は二重に付かない
        ledger.award("discord:111", "部員", 30, "quiz_correct", "k1", NOW,
                     cap_category="quiz")
        await ledger.persist("111")
        ledger3 = ScoinLedger(runner=store.run)
        await ledger3.ensure_loaded()
        result = ledger3.award("discord:111", "部員", 30, "quiz_correct", "k1",
                               NOW, cap_category="quiz")
        self.assertTrue(result["duplicate"])

    async def test_no_store_is_memory_only(self):
        ledger = ScoinLedger()
        # 環境変数が無い前提ではメモリ内だけ（明記できるよう False）
        if not os.getenv("UPSTASH_REDIS_REST_URL"):
            self.assertFalse(ledger.persistent())
            await ledger.ensure_loaded()   # 何も起きない
            self.assertTrue(ledger.loaded)


try:
    from services import chat_sync, stage as stage_service
    from web_talk import server
except ImportError as e:  # 依存が無い環境では飛ばす
    if e.name and e.name.split(".")[0] in {"aiohttp", "groq", "fishaudio", "dotenv"}:
        raise unittest.SkipTest(f"依存がありません: {e.name}")
    raise


class FakeRequest:
    def __init__(self, data=None, cookies=None):
        self._data = data or {}
        self.headers = {}
        self.cookies = cookies or {}
        self.remote = "203.0.113.1"

    async def json(self):
        return self._data

    def get(self, key, default=None):
        return default


def body_of(response):
    return json.loads(response.body.decode("utf-8"))


class ServerScoinTest(unittest.IsolatedAsyncioTestCase):
    """サーバー連携：配布・賭け・スパチャ・匿名の扱い。"""

    async def asyncSetUp(self):
        self._saved = (server.stage_state, server.scoin.ledger,
                       server.DISCORD_CLIENT_ID, server.DISCORD_CLIENT_SECRET,
                       server.DISCORD_REDIRECT_URI, server.OAUTH_STATE_SECRET,
                       list(server.stage_log), dict(server.discord_bridge))
        server.stage_state = stage_service.Stage()
        server.scoin.ledger = ScoinLedger()
        server.DISCORD_CLIENT_ID = "test-client"
        server.DISCORD_CLIENT_SECRET = "test-secret"
        server.DISCORD_REDIRECT_URI = "https://example.invalid/callback"
        server.OAUTH_STATE_SECRET = "test-state-secret"
        server.stage_log.clear()
        server.discord_bridge.clear()

    async def asyncTearDown(self):
        (server.stage_state, server.scoin.ledger, server.DISCORD_CLIENT_ID,
         server.DISCORD_CLIENT_SECRET, server.DISCORD_REDIRECT_URI,
         server.OAUTH_STATE_SECRET, stage_log, bridge) = self._saved
        server.stage_log[:] = stage_log
        server.discord_bridge.clear()
        server.discord_bridge.update(bridge)

    def login_cookies(self, user_id="111", name="部員"):
        token = chat_sync.sign_session(
            {"id": user_id, "name": name, "avatar": None, "color": None},
            "test-state-secret", time.time())
        return {"discord_session": token}

    async def act(self, data, cookies=None):
        return await server.stage_action(
            FakeRequest({"name": "部員", **data}, cookies=cookies))

    async def test_scoin_me_login_and_anonymous(self):
        response = await self.act({"action": "scoin_me"}, self.login_cookies())
        info = body_of(response)["scoin"]
        self.assertTrue(info["eligible"])
        self.assertEqual(info["balance"], 120)   # 初回100＋デイリー20
        self.assertEqual(info["ranking"][0]["name"], "部員")
        # 匿名は口座を持てない
        response = await self.act({"action": "scoin_me"})
        info = body_of(response)["scoin"]
        self.assertFalse(info["eligible"])
        self.assertIsNone(info["balance"])

    async def test_quiz_reward_bet_and_anonymous(self):
        items = [{"q": "Q", "options": ["a", "b", "c", "d"], "answer": 1, "why": "理由"}]
        now = time.time()
        quiz = server.stage_state.start_quiz(now, items, participants=set())
        # ログイン済み：50S賭けて正解
        response = await self.act({"action": "quiz_answer", "index": 1, "bet": 50},
                                  self.login_cookies())
        self.assertEqual(body_of(response)["bet"], 50)
        self.assertEqual(server.scoin.ledger.get_balance("111"), 70)
        # 匿名：賭けはできないが、答えること自体はできる
        response = await self.act({"action": "quiz_answer", "index": 0, "bet": 10})
        self.assertEqual(response.status, 409)
        response = await self.act({"action": "quiz_answer", "index": 0})
        self.assertTrue(body_of(response)["ok"])
        # 終了：正解30S＋賭け50S→150S。匿名には付かない
        finished = server.stage_state.end_quiz(time.time())
        text = await server.quiz_finish_text(finished, "all")
        self.assertIn("S-coin", text)
        self.assertEqual(server.scoin.ledger.get_balance("111"), 70 + 30 + 150)
        self.assertEqual(list(server.scoin.ledger.accounts), ["111"])
        # 終了文をもう一度作っても二重に配らない
        await server.quiz_finish_text(finished, "all")
        self.assertEqual(server.scoin.ledger.get_balance("111"), 250)
        self.assertEqual(quiz["event_id"], finished["event_id"])

    async def test_oogiri_reward_and_bet_refund_when_few_answers(self):
        now = time.time()
        oogiri = server.stage_state.start_oogiri(now, ["お題"], participants=set())
        server.stage_state.submit_oogiri("discord:111", "部員", "回答", now)
        server.stage_state.submit_oogiri("discord:222", "別人", "回答2", now)
        response = await self.act({"action": "scoin_bet_oogiri", "amount": 30},
                                  self.login_cookies())
        self.assertTrue(body_of(response)["ok"])
        self.assertEqual(server.scoin.ledger.get_balance("111"), 90)
        finished = server.stage_state.end_oogiri()
        # 回答2件（3件未満）なので賭けは返金、参加10Sが付く。入賞は222に固定
        async def judge(prompt, answers):
            return 1
        with mock.patch.object(server, "stage_judge_oogiri", judge):
            await server.oogiri_finish_text(finished)
        self.assertEqual(server.scoin.ledger.get_balance("111"), 90 + 30 + 10)
        self.assertEqual(server.scoin.ledger.get_balance("222"), 120 + 10 + 50)
        self.assertEqual(oogiri["event_id"], finished["event_id"])

    async def test_poll_vote_reward_once(self):
        server.stage_state.start_poll(time.time(), "質問", ["a", "b"])
        response = await self.act({"action": "poll_vote", "index": 0},
                                  self.login_cookies())
        self.assertEqual(body_of(response)["scoin"]["balance"], 125)
        # 入れ直しても増えない
        response = await self.act({"action": "poll_vote", "index": 1},
                                  self.login_cookies())
        self.assertEqual(body_of(response)["scoin"]["balance"], 125)

    async def test_superchat_scoin_and_yen_unchanged(self):
        response = await self.act({"action": "superchat_scoin", "amount": 50},
                                  self.login_cookies())
        body = body_of(response)
        self.assertEqual(body["superchat"]["unit"], "S-coin")
        self.assertEqual(body["scoin"]["balance"], 70)
        # 残高不足・匿名は弾く（カードも出ない）
        server.stage_state.superchat_until = 0
        response = await self.act({"action": "superchat_scoin", "amount": 100},
                                  self.login_cookies())
        self.assertEqual(response.status, 409)
        self.assertEqual(server.scoin.ledger.get_balance("111"), 70)
        response = await self.act({"action": "superchat_scoin", "amount": 10})
        self.assertEqual(response.status, 409)
        # 従来の円スパチャは匿名でも今まで通り
        server.stage_state.superchat_until = 0
        server.stage_state.superchat_last.clear()
        response = await self.act({"action": "superchat", "amount": "500"})
        body = body_of(response)
        self.assertEqual(body["superchat"]["unit"], "円")
        self.assertEqual(server.scoin.ledger.get_balance("111"), 70)


class UiMarkupTest(unittest.TestCase):
    def test_scoin_ui_present(self):
        index = (ROOT / "web_talk" / "index.html").read_text(encoding="utf-8")
        app = (ROOT / "web_talk" / "app.js").read_text(encoding="utf-8")
        css = (ROOT / "web_talk" / "style.css").read_text(encoding="utf-8")
        self.assertIn('data-act="scoin"', index)
        self.assertIn('id="scoinPanel"', index)
        self.assertIn('id="quizBet"', index)
        self.assertIn("scoin_me", app)
        self.assertIn("superchat_scoin", app)
        self.assertIn("#scoinPanel", css)
        # Discord側コマンド
        bot = (ROOT / "bot.py").read_text(encoding="utf-8")
        self.assertIn('name="scoin"', bot)
        self.assertIn('name="scoin_ranking"', bot)
        self.assertIn('name="scoin_adjust"', bot)


if __name__ == "__main__":
    unittest.main()
