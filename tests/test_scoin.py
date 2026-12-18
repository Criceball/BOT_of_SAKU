"""S-coin（櫻井bot内の仮想通貨）のテスト。

- 台帳：初回100Sだけ（デイリーなし）、冪等性、日次上限、残高不足、履歴、ランキング
- 賭ける要素はないこと（旧仕様の未確定分だけ読み込み時に返金）
- 匿名参加者は口座を持てないこと、換金所の受け口、管理者調整
- 保存：Upstash（偽物）への書き込みと読み戻し
- サーバー連携：クイズ終了時の配布、投票報酬、S-coinスパチャ、パネル用API
"""

import asyncio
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

    def test_welcome_bonus_once_and_no_daily(self):
        acct = self.ledger.ensure_account("111", "部員", NOW)
        self.assertEqual(acct.balance, 100)
        self.ledger.ensure_account("111", "部員", NOW + 3600)
        self.assertEqual(self.ledger.get_balance("111"), 100)
        # 翌日でもデイリーは付かない
        self.ledger.ensure_account("111", "部員", NOW + DAY)
        self.assertEqual(self.ledger.get_balance("111"), 100)
        self.assertFalse(hasattr(scoin, "DAILY_BONUS"))

    def test_idempotent_award(self):
        for _ in range(3):
            self.ledger.award("discord:111", "部員", 30, "quiz_score",
                              "quiz-1:discord:111:score", NOW, cap_category="quiz")
        self.assertEqual(self.ledger.get_balance("111"), 100 + 30)

    def test_daily_cap_partial_and_reset_next_day(self):
        # クイズは7問セット満点400Sを踏まえ、1日1000Sまで
        for i in range(4):
            self.ledger.award("discord:111", "部員", 400, "quiz_score",
                              f"quiz-{i}:score", NOW + i, cap_category="quiz")
        self.assertEqual(self.ledger.get_balance("111"), 100 + 1000)
        result = self.ledger.award("discord:111", "部員", 30, "quiz_score",
                                   "quiz-x:score", NOW + 100, cap_category="quiz")
        self.assertTrue(result["capped"])
        self.assertEqual(result["delta"], 0)
        # 翌日はまた稼げる（デイリーは付かない）
        self.ledger.award("discord:111", "部員", 30, "quiz_score",
                          "quiz-next:score", NOW + DAY, cap_category="quiz")
        self.assertEqual(self.ledger.get_balance("111"), 100 + 1000 + 30)

    def test_reaction_interval_and_cap(self):
        for i in range(30):
            self.ledger.award("discord:111", "部員", 1, "reaction",
                              f"reaction:{i}", NOW + i * 61,
                              cap_category="reaction",
                              min_interval=scoin.REACTION_INTERVAL)
        self.assertEqual(self.ledger.get_balance("111"), 100 + 10)  # 1日10Sまで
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
            "web:203.0.113.1", "匿名", 30, "quiz_score", "k", NOW,
            cap_category="quiz"))
        self.assertEqual(self.ledger.accounts, {})
        with self.assertRaises(ScoinError):
            self.ledger.spend_superchat("web:203.0.113.1", "匿名", 10, NOW, "k")

    def test_balance_never_negative(self):
        self.ledger.ensure_account("111", "部員", NOW)   # 100S
        with self.assertRaises(ScoinError):
            self.ledger.apply_delta("111", "部員", -101, "superchat_scoin", "k1", NOW)
        self.assertEqual(self.ledger.get_balance("111"), 100)
        self.ledger.apply_delta("111", "部員", -100, "superchat_scoin", "k2", NOW)
        self.assertEqual(self.ledger.get_balance("111"), 0)

    def test_history_and_ranking(self):
        self.ledger.ensure_account("111", "あ", NOW)
        self.ledger.ensure_account("222", "い", NOW)
        self.ledger.award("discord:222", "い", 30, "quiz_score", "k",
                          NOW, cap_category="quiz")
        ranking = self.ledger.ranking()
        self.assertEqual([(r["name"], r["balance"]) for r in ranking],
                         [("い", 130), ("あ", 100)])
        history = self.ledger.history("222")
        self.assertEqual(history[0]["reason"], "quiz_score")
        self.assertEqual(history[0]["label"], "クイズのスコア")
        self.assertEqual(history[0]["balance"], 130)
        self.assertEqual(self.ledger.history("999"), [])
        self.assertIsNone(self.ledger.get_balance("999"))


class NoBettingTest(unittest.TestCase):
    def test_betting_api_is_gone(self):
        ledger = ScoinLedger()
        for name in ("place_bet", "settle_bets", "cancel_bet", "pending_bet"):
            self.assertFalse(hasattr(ledger, name), name)
        for name in ("BET_MIN", "BET_MAX", "OOGIRI_BET_MULTIPLIER",
                     "OOGIRI_BET_MIN_ANSWERS", "bet_cap"):
            self.assertFalse(hasattr(scoin, name), name)


class ExchangeAndAdminTest(unittest.TestCase):
    def setUp(self):
        self.ledger = ScoinLedger()
        self.ledger.ensure_account("111", "部員", NOW)   # 100S

    def test_exchange_debit_credit_idempotent(self):
        result = self.ledger.exchange_debit("111", 80, "ex-1", NOW, detail="好感度へ")
        self.assertEqual(result["balance"], 20)
        # 再送されても二重に引かれない
        result = self.ledger.exchange_debit("111", 80, "ex-1", NOW)
        self.assertTrue(result["duplicate"])
        self.assertEqual(self.ledger.get_balance("111"), 20)
        with self.assertRaises(ScoinError):   # 残高不足
            self.ledger.exchange_debit("111", 21, "ex-2", NOW)
        with self.assertRaises(ScoinError):   # 口座なし
            self.ledger.exchange_debit("999", 1, "ex-3", NOW)
        # 失敗時の返金（同じexchange_idでcredit）も1回だけ
        self.ledger.exchange_credit("111", "部員", 80, "ex-1", NOW, detail="返金")
        self.ledger.exchange_credit("111", "部員", 80, "ex-1", NOW, detail="返金")
        self.assertEqual(self.ledger.get_balance("111"), 100)
        reasons = [e["reason"] for e in self.ledger.history("111")]
        self.assertIn("exchange_out", reasons)
        self.assertIn("exchange_in", reasons)

    def test_admin_adjust_requires_reason_and_is_recorded(self):
        with self.assertRaises(ScoinError):
            self.ledger.admin_adjust("111", "部員", 50, "", "999", NOW)
        result = self.ledger.admin_adjust("111", "部員", 50, "イベント景品",
                                          "999", NOW, idempotency_key="admin:1")
        self.assertEqual(result["balance"], 150)
        # 同じ操作の再送は二重にならない
        self.ledger.admin_adjust("111", "部員", 50, "イベント景品",
                                 "999", NOW, idempotency_key="admin:1")
        self.assertEqual(self.ledger.get_balance("111"), 150)
        entry = self.ledger.history("111")[0]
        self.assertEqual(entry["reason"], "admin_adjust")
        self.assertEqual(entry["detail"], "イベント景品")
        # 履歴は持ち主にも見えるので、管理者のIDは書かない（item 7）
        self.assertNotIn("999", entry["detail"])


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
    async def test_persist_and_reload_refunds_legacy_pending(self):
        store = FakeUpstash()
        ledger = ScoinLedger(runner=store.run)
        self.assertTrue(ledger.persistent())
        await ledger.ensure_loaded()
        ledger.ensure_account("111", "部員", NOW)
        # 旧仕様で未確定のまま保存されていた分を再現する（賭ける要素は廃止）
        acct = ledger.accounts["111"]
        acct.balance -= 50
        acct.pending_bets["quiz:e1"] = {"stake": 50, "at": int(NOW)}
        await ledger.persist("111")
        self.assertEqual(ledger.get_balance("111"), 50)

        # 新しい台帳で読み戻すと、旧未確定分は返金されて消える
        ledger2 = ScoinLedger(runner=store.run)
        await ledger2.ensure_loaded()
        self.assertEqual(ledger2.get_balance("111"), 100)
        self.assertEqual(ledger2.history("111")[0]["reason"], "bet_refund")
        self.assertEqual(ledger2.accounts["111"].pending_bets, {})
        # 冪等キーも残っているので、同じ報酬は二重に付かない
        ledger.award("discord:111", "部員", 30, "quiz_score", "k1", NOW,
                     cap_category="quiz")
        await ledger.persist("111")
        ledger3 = ScoinLedger(runner=store.run)
        await ledger3.ensure_loaded()
        result = ledger3.award("discord:111", "部員", 30, "quiz_score", "k1",
                               NOW, cap_category="quiz")
        self.assertTrue(result["duplicate"])

    async def test_no_store_is_memory_only(self):
        ledger = ScoinLedger()
        # 環境変数が無い前提ではメモリ内だけ（明記できるよう False）
        if not os.getenv("UPSTASH_REDIS_REST_URL"):
            self.assertFalse(ledger.persistent())
            await ledger.ensure_loaded()   # 何も起きない
            self.assertTrue(ledger.loaded)


class CountingUpstash(FakeUpstash):
    """書き込みの回数を数え、down のときは全部失敗させる。"""

    def __init__(self):
        super().__init__()
        self.down = False
        self.writes = 0

    async def run(self, commands):
        self.writes += sum(1 for c in commands if c[0] in ("SADD", "SET"))
        if self.down:
            raise OSError("Upstash down")
        return await super().run(commands)


class LoadSafetyTest(unittest.IsolatedAsyncioTestCase):
    async def seeded_store(self, balance=5000):
        store = CountingUpstash()
        writer = ScoinLedger(runner=store.run)
        await writer.ensure_loaded()
        writer.ensure_account("111", "部員", NOW)
        writer.accounts["111"].balance = balance
        await writer.persist("111")
        store.writes = 0
        return store

    async def test_failed_load_refuses_create_and_save(self):
        # item 1：読めなかったときに新規口座・保存をすると、保存済みの残高が上書きされる
        store = await self.seeded_store()
        store.down = True
        ledger = ScoinLedger(runner=store.run)
        await ledger.ensure_loaded()
        self.assertFalse(ledger.loaded)
        with self.assertRaises(ScoinError) as ctx:
            ledger.ensure_account("111", "部員", NOW)
        self.assertIn("読み込み中", str(ctx.exception))
        with self.assertRaises(ScoinError):
            ledger.ensure_account("222", "新人", NOW)
        self.assertIsNone(ledger.award("discord:111", "部員", 30, "quiz_score",
                                       "k", NOW, cap_category="quiz"))
        self.assertFalse(await ledger.persist("111"))
        self.assertEqual(ledger.accounts, {})
        self.assertEqual(store.writes, 0)
        # 復旧後に読み直すと、保存されていた5000Sがそのまま残っている
        store.down = False
        ledger._load_tried_at = 0
        await ledger.ensure_loaded()
        self.assertTrue(ledger.loaded)
        self.assertEqual(ledger.get_balance("111"), 5000)

    async def test_concurrent_first_use_waits_for_full_load(self):
        # item 2：読込中の2人目が空の台帳で口座を作り、保存分を上書きしていた
        store = await self.seeded_store()
        gate = asyncio.Event()

        async def slow_run(commands):
            await gate.wait()
            return await store.run(commands)

        ledger = ScoinLedger(runner=slow_run)
        first = asyncio.create_task(ledger.ensure_loaded())
        await asyncio.sleep(0)

        async def second():
            await ledger.ensure_loaded()
            return ledger.ensure_account("111", "部員", NOW).balance

        second_task = asyncio.create_task(second())
        await asyncio.sleep(0.01)
        self.assertFalse(second_task.done())   # 読み終わるまで待つ
        gate.set()
        self.assertEqual(await second_task, 5000)
        await first
        self.assertEqual(ledger.get_balance("111"), 5000)

    async def test_failed_save_is_retried_by_timer(self):
        # item 6：保存に失敗した口座は、次の変更がなくても後で書き直す
        store = CountingUpstash()
        ledger = ScoinLedger(runner=store.run)
        await ledger.ensure_loaded()
        store.down = True
        with mock.patch.object(scoin, "RETRY_SECONDS", 0.01):
            ledger.ensure_account("111", "部員", NOW)   # 保存はここで失敗する
            await asyncio.sleep(0.005)
            self.assertIn("111", ledger._dirty)
            store.down = False
            await asyncio.sleep(0.1)
        self.assertNotIn("111", ledger._dirty)
        saved = json.loads(store.values["scoin:acct:111"])
        self.assertEqual(saved["balance"], 100)
        self.assertTrue(saved["welcomed"])


class IdempotencyAndWelcomeTest(unittest.TestCase):
    def setUp(self):
        self.ledger = ScoinLedger()

    def test_welcome_not_granted_again_after_many_events(self):
        # item 3：冪等キーの件数上限で初回キーが消え、100Sが何度も付いていた
        self.ledger.ensure_account("111", "部員", NOW)
        for i in range(400):
            self.ledger.apply_delta("111", "部員", 1, "reaction", f"r:{i}", NOW + i)
        self.ledger.ensure_account("111", "部員", NOW + 1000)
        self.assertEqual(self.ledger.get_balance("111"), 100 + 400)

    def test_idempotency_key_survives_many_events_within_window(self):
        self.ledger.ensure_account("111", "部員", NOW)
        self.ledger.apply_delta("111", "部員", 10, "reaction", "early", NOW)
        for i in range(400):
            self.ledger.apply_delta("111", "部員", 1, "reaction", f"k{i}", NOW + i)
        result = self.ledger.apply_delta("111", "部員", 10, "reaction", "early", NOW + 1000)
        self.assertTrue(result["duplicate"])
        self.assertEqual(self.ledger.get_balance("111"), 100 + 10 + 400)
        # 30日を過ぎた冪等キーは捨てる
        self.ledger.apply_delta("111", "部員", 1, "reaction", "late", NOW + 31 * DAY)
        self.assertNotIn("early", self.ledger.accounts["111"].processed)

    def test_legacy_saved_welcome_is_kept_as_granted(self):
        raw = json.dumps({"name": "部員", "balance": 50, "processed": ["welcome:111"]})
        self.ledger.accounts["111"] = scoin._Account.from_json("111", raw)
        self.ledger.ensure_account("111", "部員", NOW)
        self.assertEqual(self.ledger.get_balance("111"), 50)

    def test_exchange_credit_docstring_matches_signature(self):
        import inspect
        params = list(inspect.signature(ScoinLedger.exchange_credit).parameters)[1:]
        expected = ", ".join(p for p in params if p != "detail")
        self.assertIn(f"exchange_credit({expected}", scoin.__doc__)
        self.assertIn("name, amount", scoin.__doc__)


class WholeAmountTest(unittest.TestCase):
    def test_only_whole_numbers_are_accepted(self):
        self.assertEqual(scoin.whole_amount(50), 50)
        self.assertEqual(scoin.whole_amount("50"), 50)
        self.assertEqual(scoin.whole_amount(50.0), 50)
        for bad in (50.9, float("inf"), float("nan"), 10 ** 400, True, None, "abc"):
            with self.assertRaises(ScoinError, msg=repr(bad)):
                scoin.whole_amount(bad)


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
    """サーバー連携：配布・スパチャ・匿名の扱い（賭ける要素はない）。"""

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
        self.assertEqual(info["balance"], 100)   # 初回100Sだけ
        self.assertEqual(info["ranking"][0]["name"], "部員")
        # 匿名は口座を持てない
        response = await self.act({"action": "scoin_me"})
        info = body_of(response)["scoin"]
        self.assertFalse(info["eligible"])
        self.assertIsNone(info["balance"])

    async def test_quiz_answer_has_no_bet_and_anonymous_can_answer(self):
        items = [{"q": "Q", "options": ["a", "b", "c", "d"], "answer": 1, "why": "理由"}]
        now = time.time()
        server.stage_state.start_quiz_set(now, items, participants=set())
        # bet を送っても無視され、残高は動かない
        response = await self.act({"action": "quiz_answer", "index": 1, "bet": 50},
                                  self.login_cookies())
        body = body_of(response)
        self.assertTrue(body["ok"])
        self.assertNotIn("bet", body)
        self.assertEqual(server.scoin.ledger.accounts, {})   # 回答だけでは口座も残高も動かない
        # 匿名も答えること自体はできる
        response = await self.act({"action": "quiz_answer", "index": 0})
        self.assertTrue(body_of(response)["ok"])
        self.assertEqual(server.scoin.ledger.accounts, {})

    async def test_oogiri_reward_without_betting(self):
        now = time.time()
        oogiri = server.stage_state.start_oogiri(now, ["お題"], participants=set())
        server.stage_state.submit_oogiri("discord:111", "部員", "回答", now)
        server.stage_state.submit_oogiri("discord:222", "別人", "回答2", now)
        # 大喜利の賭けアクションは存在しない
        response = await self.act({"action": "scoin_bet_oogiri", "amount": 30},
                                  self.login_cookies())
        self.assertEqual(response.status, 400)
        finished = server.stage_state.end_oogiri()
        async def judge(prompt, answers):
            return 1
        with mock.patch.object(server, "stage_judge_oogiri", judge):
            await server.oogiri_finish_text(finished)
        self.assertEqual(server.scoin.ledger.get_balance("111"), 100 + 10)
        self.assertEqual(server.scoin.ledger.get_balance("222"), 100 + 10 + 50)
        self.assertEqual(oogiri["event_id"], finished["event_id"])

    async def test_poll_vote_reward_once(self):
        server.stage_state.start_poll(time.time(), "質問", ["a", "b"])
        response = await self.act({"action": "poll_vote", "index": 0},
                                  self.login_cookies())
        self.assertEqual(body_of(response)["scoin"]["balance"], 105)
        # 入れ直しても増えない
        response = await self.act({"action": "poll_vote", "index": 1},
                                  self.login_cookies())
        self.assertEqual(body_of(response)["scoin"]["balance"], 105)

    async def test_superchat_scoin_and_yen_unchanged(self):
        response = await self.act({"action": "superchat_scoin", "amount": 50},
                                  self.login_cookies())
        body = body_of(response)
        self.assertEqual(body["superchat"]["unit"], "S-coin")
        self.assertEqual(body["scoin"]["balance"], 50)
        # 残高不足・匿名は弾く（カードも出ない）
        server.stage_state.superchat_until = 0
        response = await self.act({"action": "superchat_scoin", "amount": 100},
                                  self.login_cookies())
        self.assertEqual(response.status, 409)
        self.assertEqual(server.scoin.ledger.get_balance("111"), 50)
        response = await self.act({"action": "superchat_scoin", "amount": 10})
        self.assertEqual(response.status, 409)
        # 従来の円スパチャは匿名でも今まで通り
        server.stage_state.superchat_until = 0
        server.stage_state.superchat_last.clear()
        response = await self.act({"action": "superchat", "amount": "500"})
        body = body_of(response)
        self.assertEqual(body["superchat"]["unit"], "円")
        self.assertEqual(server.scoin.ledger.get_balance("111"), 50)


    async def test_superchat_scoin_bad_amount_is_400_not_500(self):
        # item 5：小数・Infinity は 500 ではなく 400 の JSON エラー
        with mock.patch.object(server.action_limiter, "allow", return_value=True):
            for bad in (50.9, float("inf"), "abc"):
                response = await self.act({"action": "superchat_scoin", "amount": bad},
                                          self.login_cookies())
                self.assertEqual(response.status, 400, repr(bad))
                self.assertIn("error", body_of(response))
        self.assertIsNone(server.scoin.ledger.get_balance("111"))   # 残高は動いていない

    async def test_scoin_me_while_loading_is_503_and_creates_nothing(self):
        # item 1 の画面側：読込に失敗中は口座を作らず、待ってほしい旨を返す
        store = CountingUpstash()
        store.down = True
        server.scoin.ledger = ScoinLedger(runner=store.run)
        response = await self.act({"action": "scoin_me"}, self.login_cookies())
        self.assertEqual(response.status, 503)
        self.assertEqual(server.scoin.ledger.accounts, {})
        self.assertEqual(store.writes, 0)


class UiMarkupTest(unittest.TestCase):
    def test_scoin_ui_present(self):
        index = (ROOT / "web_talk" / "index.html").read_text(encoding="utf-8")
        app = (ROOT / "web_talk" / "app.js").read_text(encoding="utf-8")
        css = (ROOT / "web_talk" / "style.css").read_text(encoding="utf-8")
        self.assertIn('data-act="scoin"', index)
        self.assertIn('id="scoinPanel"', index)
        self.assertNotIn('id="quizBet"', index)
        self.assertIn('id="quizScoreboard"', index)
        self.assertNotIn("quizBet", app)
        self.assertNotIn("scoin_bet_oogiri", app)
        self.assertNotIn("#quizBet", css)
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
