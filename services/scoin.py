"""S-coin（櫻井bot内の仮想通貨）の台帳。

方針（2026-12-18 ユーザー指示「櫻井BOT内でS-coinという通貨を作ろう。
それであとでそのbotの管理者と相談して換金所を作る」）:

- 口座は Discord ユーザーID がある人だけが持つ。サイトの匿名参加者
  （アクセスキーだけ・表示名は自己申告・接続元IPで数える人）は口座を
  持てない。名前やIPはなりすまし・共有があり得るためで、匿名の人も
  クイズ等のイベント自体には今まで通り参加できる。Discord ログイン
  （サイト／アクティビティ）か同期チャンネル経由なら同じ口座になる。
- 残高はマイナスにならない。増減は全部、理由コード・日時・増減量・
  関連イベントID付きで履歴に残る。二重加算は冪等キーで防ぐ。
- 保存は既存の Upstash Redis（UPSTASH_REDIS_REST_URL / _TOKEN）が
  設定されていればそこへ書き込む（再起動しても残る）。設定が無い・
  書けないときはメモリ内だけに残り、再起動で消える。その場合は
  persistent() が False を返すので、画面やコマンドで明記できる。
- 稼ぐ量には理由ごとの日次上限がある（連打・談合で無限に稼げない）。
  賭けの払い戻しは日次上限の対象外（賭け金というリスクを負っている）。

将来の換金所（S-coin ⇔ 他botの好感度など）への受け口:
外部連携はこのモジュールの関数だけを通すこと。HTTP で無認証に公開
しない（換金所を作るときに、相手bot管理者と決めた認証を付けて
薄いAPIを被せる）。使う関数は次の3つで、理由コードは exchange_*。

    get_balance(user_id)                    # 残高照会（口座が無ければ None）
    exchange_debit(user_id, amount, exchange_id, now, detail="")
    exchange_credit(user_id, amount, exchange_id, now, detail="")
    history(user_id, limit=20)              # 増減履歴（新しい順）

exchange_id は換金1件ごとに一意なIDを相手と共有し、再送されても
冪等キーで二重に動かない。手順は「先に exchange_debit で引き落とし、
相手側の加算が成功したら完了。失敗したら同じ exchange_id で
exchange_credit(..., detail="返金") して戻す」の2段階を想定する。
管理者の手動調整は admin_adjust()（理由必須・履歴に残る）。
"""

import asyncio
import json
import logging
import time
import uuid
from datetime import datetime, timedelta

from services import usage_store
from services.common import JST

log = logging.getLogger(__name__)

# ---- 金額の決めごと（ここを変えれば全体に効く） ----
WELCOME_BONUS = 100        # 口座を作ったときの初回分（賭けの元手・破産防止）
DAILY_BONUS = 20           # 1日1回、その日最初に触れたとき（残高0からでも戻れる）
QUIZ_CORRECT = 30          # クイズ正解
QUIZ_PARTICIPATE = 5       # クイズに答えた（不正解でも）
OOGIRI_PARTICIPATE = 10    # 大喜利に回答した
OOGIRI_BEST = 50           # 大喜利で一番良かった回答（参加分に上乗せ）
POLL_VOTE = 5              # 投票に参加した（1つの投票で1回だけ）
REACTION = 1               # 絵文字リアクション（下の間隔と日次上限付き）
REACTION_INTERVAL = 60     # リアクションで稼げるのは60秒に1回まで

# 理由ごとの「稼ぎ」の日次上限（JSTの日付で切り替わる）。
# 賭けの払い戻し・初回・デイリー・換金・管理者調整は対象外。
DAILY_CAPS = {
    "quiz": 300,       # クイズ（正解・参加の合計）
    "oogiri": 200,     # 大喜利（参加・入賞の合計）
    "poll": 50,        # 投票
    "reaction": 10,    # リアクション
}

BET_MIN = 10
BET_MAX = 50               # 1回の賭け金の上限。さらに残高の半分まで（下記 bet_cap）
QUIZ_BET_MULTIPLIER = 3    # クイズ正解で賭け金の3倍を払い戻す（純益は2倍）
OOGIRI_BET_MULTIPLIER = 4  # 大喜利で一番良かったら4倍（純益は3倍）
OOGIRI_BET_MIN_ANSWERS = 3  # 回答がこれ未満なら賭けは不成立で全額返金（1人だけなら必ず当たるため）
SUPERCHAT_AMOUNTS = (10, 50, 100)  # S-coinスパチャで選べる額

# 理由コード → 表示名。履歴・換金所・管理者調整はこのコードで記録する。
REASON_LABELS = {
    "welcome": "初回ボーナス",
    "daily_bonus": "デイリーボーナス",
    "quiz_correct": "クイズ正解",
    "quiz_participate": "クイズ参加",
    "oogiri_participate": "大喜利参加",
    "oogiri_best": "大喜利入賞",
    "poll_vote": "投票参加",
    "reaction": "リアクション",
    "bet_quiz_stake": "クイズの賭け金",
    "bet_quiz_payout": "クイズの払い戻し",
    "bet_oogiri_stake": "大喜利の賭け金",
    "bet_oogiri_payout": "大喜利の払い戻し",
    "bet_refund": "賭け金の返金",
    "superchat_scoin": "S-coinスパチャ",
    "admin_adjust": "管理者調整",
    "exchange_out": "換金（S-coin→他通貨）",
    "exchange_in": "換金（他通貨→S-coin）",
}

HISTORY_LIMIT = 50         # 口座ごとに保持する履歴の件数
PROCESSED_LIMIT = 300      # 口座ごとに保持する冪等キーの件数
_USERS_KEY = "scoin:users"
_ACCT_PREFIX = "scoin:acct:"


class ScoinError(ValueError):
    """そのまま利用者に見せてよいエラー（残高不足など）。"""


def day_of(now: float) -> str:
    """JSTでの日付（日次上限・デイリーボーナスの切り替え）。"""
    return datetime.fromtimestamp(now, JST).strftime("%Y-%m-%d")


def discord_user_id(user_key) -> str | None:
    """舞台の利用者キー（discord:<id> / web:<ip>）から Discord ID を取り出す。

    匿名（web:）や素の名前は None＝口座を持てない。
    """
    key = str(user_key or "")
    if key.startswith("discord:") and key[8:].isdigit():
        return key[8:]
    return None


def bet_cap(balance: int) -> int:
    """1回に賭けられる上限。最大50S、かつ残高の半分まで（負けても破産しない）。

    残高が20S未満のときは最低賭け金10Sだけ許す（残高が10S未満なら賭けられない）。
    """
    if balance < BET_MIN:
        return 0
    return min(BET_MAX, max(BET_MIN, balance // 2))


class _Account:
    __slots__ = ("user_id", "name", "balance", "history", "daily",
                 "processed", "pending_bets", "last_credit_at")

    def __init__(self, user_id: str, name: str = ""):
        self.user_id = user_id
        self.name = name or "参加者"
        self.balance = 0
        self.history: list[dict] = []          # 古い順
        self.daily: dict[str, dict[str, int]] = {}   # 日付 -> 分類 -> 稼いだ額
        self.processed: list[str] = []         # 冪等キー（古い順）
        self.pending_bets: dict[str, dict] = {}  # "quiz:<event_id>" -> {stake, at}
        self.last_credit_at: dict[str, float] = {}  # 理由 -> 最後に稼いだ時刻

    def to_json(self) -> str:
        return json.dumps({
            "name": self.name, "balance": self.balance,
            "history": self.history[-HISTORY_LIMIT:],
            "daily": self.daily, "processed": self.processed[-PROCESSED_LIMIT:],
            "pending_bets": self.pending_bets,
            "last_credit_at": self.last_credit_at,
        }, ensure_ascii=False)

    @classmethod
    def from_json(cls, user_id: str, raw: str) -> "_Account":
        data = json.loads(raw)
        acct = cls(user_id, str(data.get("name") or "参加者"))
        acct.balance = max(0, int(data.get("balance") or 0))
        acct.history = list(data.get("history") or [])[-HISTORY_LIMIT:]
        acct.daily = {str(k): {str(c): int(v) for c, v in (cats or {}).items()}
                      for k, cats in (data.get("daily") or {}).items()}
        acct.processed = [str(k) for k in (data.get("processed") or [])][-PROCESSED_LIMIT:]
        acct.pending_bets = {str(k): dict(v) for k, v in (data.get("pending_bets") or {}).items()}
        acct.last_credit_at = {str(k): float(v) for k, v in (data.get("last_credit_at") or {}).items()}
        return acct


class ScoinLedger:
    """S-coin の台帳。増減は同期（メモリが正）で、Upstash へは後ろで書き込む。

    runner は Upstash のパイプライン実行関数（テストで差し替え可能）。
    省略時は usage_store の設定（環境変数）に従う。
    """

    def __init__(self, runner=None):
        self._runner = runner
        self.accounts: dict[str, _Account] = {}
        self._loaded = False
        self._load_failed = False
        self._load_tried_at = 0.0
        self._persist_tasks: set = set()

    # ---- 保存（Upstash） ----
    def persistent(self) -> bool:
        """再起動しても残る保存先があるか。False ならメモリ内だけ（明記用）。"""
        if self._runner is not None:
            return True
        return usage_store.enabled()

    @property
    def load_failed(self) -> bool:
        """保存先はあるが直近の読み込みに失敗したか（表示の注記用）。"""
        return self._load_failed

    @property
    def loaded(self) -> bool:
        """保存分を読み込み済みか（未読込のまま書くと保存分を上書きしかねない）。"""
        return self._loaded or not self.persistent()

    async def _run(self, commands: list[list]) -> list:
        if self._runner is not None:
            return await self._runner(commands)
        return await usage_store._run(commands)

    async def ensure_loaded(self) -> None:
        """Upstash に保存済みの口座を読み込む（1回だけ。失敗したら次回再試行）。

        イベント（クイズ等）の状態は再起動で消えるので、読み込んだ時点で
        未確定の賭け金は全部返金する（賭けっぱなしで消えないように）。
        """
        if self._loaded or not self.persistent():
            return
        if time.time() - self._load_tried_at < 60:
            return   # 読めないときは1分に1回までしか再試行しない（ポーリングで叩かない）
        self._load_tried_at = time.time()
        try:
            users = await self._run([["SMEMBERS", _USERS_KEY]])
            ids = [str(u) for u in (users[0] or []) if str(u).isdigit()]
            if ids:
                rows = await self._run([["GET", _ACCT_PREFIX + uid] for uid in ids])
                for uid, raw in zip(ids, rows):
                    if raw and uid not in self.accounts:
                        self.accounts[uid] = _Account.from_json(uid, raw)
            self._loaded = True
            self._load_failed = False
        except Exception as e:
            self._load_failed = True
            log.warning("S-coin の保存分を読めませんでした（メモリで続けます）: %s", e)
            return
        now = time.time()
        for acct in list(self.accounts.values()):
            for bet_key in list(acct.pending_bets):
                self._refund_bet(acct, bet_key, now, "再起動のため返金")

    def _schedule_persist(self, user_id: str) -> None:
        if not self.persistent():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return   # 同期テスト等では書かない（persist() を直接呼ぶ）
        task = loop.create_task(self.persist(user_id))
        self._persist_tasks.add(task)
        task.add_done_callback(self._persist_tasks.discard)

    async def persist(self, user_id: str) -> bool:
        """1口座分を Upstash へ書く。失敗してもメモリの値は残す。"""
        acct = self.accounts.get(str(user_id))
        if acct is None or not self.persistent():
            return False
        try:
            await self._run([
                ["SADD", _USERS_KEY, acct.user_id],
                ["SET", _ACCT_PREFIX + acct.user_id, acct.to_json()],
            ])
            return True
        except Exception as e:
            log.warning("S-coin を保存できませんでした（メモリに残します）: %s", e)
            return False

    # ---- 口座 ----
    def _account(self, user_id, name: str = "") -> _Account:
        """口座だけ用意する（ボーナスは付けない。管理者調整・換金用）。"""
        uid = str(user_id)
        acct = self.accounts.get(uid)
        if acct is None:
            acct = _Account(uid, name)
            self.accounts[uid] = acct
        elif name:
            acct.name = str(name)[:12] or acct.name
        return acct

    def ensure_account(self, user_id, name: str, now: float) -> _Account:
        """口座を用意する。初回は初回ボーナス、その日最初ならデイリーボーナス。"""
        acct = self._account(user_id, name)
        self._apply(acct, WELCOME_BONUS, "welcome", f"welcome:{acct.user_id}", now)
        self._apply(acct, DAILY_BONUS, "daily_bonus",
                    f"daily:{day_of(now)}:{acct.user_id}", now)
        return acct

    def get_balance(self, user_id) -> int | None:
        """残高照会（換金所の受け口）。口座が無ければ None（0とは区別する）。"""
        acct = self.accounts.get(str(user_id))
        return acct.balance if acct else None

    def history(self, user_id, limit: int = 20) -> list[dict]:
        """増減履歴（新しい順）。理由コード・表示名・日時・増減・残高を含む。"""
        acct = self.accounts.get(str(user_id))
        if not acct:
            return []
        return [dict(e) for e in reversed(acct.history[-max(0, limit):])]

    def ranking(self, limit: int = 10) -> list[dict]:
        """残高ランキング（多い順。同額は名前順で安定させる）。"""
        rows = sorted(self.accounts.values(),
                      key=lambda a: (-a.balance, a.name, a.user_id))
        return [{"user_id": a.user_id, "name": a.name, "balance": a.balance}
                for a in rows[:max(0, limit)]]

    # ---- 増減の本体 ----
    def _apply(self, acct: _Account, delta: int, reason: str,
               idempotency_key: str, now: float, *, detail: str = "",
               event_id: str | None = None, cap_category: str | None = None,
               min_interval: float = 0) -> dict:
        """増減を1件記録する。冪等キー・日次上限・残高不足をここで一括して守る。

        戻り値: {applied, duplicate, capped, delta(実際に動いた額), balance}
        引き落とし（delta<0）で残高が足りなければ ScoinError。
        稼ぎ（delta>0）で日次上限に当たった分は切り捨てて capped=True。
        """
        key = str(idempotency_key)
        if key in acct.processed:
            return {"applied": False, "duplicate": True, "capped": False,
                    "delta": 0, "balance": acct.balance}
        actual = int(delta)
        capped = False
        if actual > 0 and min_interval:
            last = acct.last_credit_at.get(reason, 0)
            if now - last < min_interval:
                actual, capped = 0, True
        if actual > 0 and cap_category:
            cap = DAILY_CAPS.get(cap_category)
            if cap is not None:
                earned = acct.daily.get(day_of(now), {}).get(cap_category, 0)
                room = max(0, cap - earned)
                if actual > room:
                    actual, capped = room, True
        if actual < 0 and acct.balance + actual < 0:
            raise ScoinError(
                f"S-coinが足りませんね〜（残高 {acct.balance} S、必要 {-actual} S）")
        # 上限で0になった分も処理済みにして、同じ出来事で再加算しない
        acct.processed.append(key)
        del acct.processed[:-PROCESSED_LIMIT]
        if actual == 0:
            self._schedule_persist(acct.user_id)
            return {"applied": False, "duplicate": False, "capped": capped,
                    "delta": 0, "balance": acct.balance}
        acct.balance += actual
        if actual > 0:
            acct.last_credit_at[reason] = now
            if cap_category:
                day = day_of(now)
                cats = acct.daily.setdefault(day, {})
                cats[cap_category] = cats.get(cap_category, 0) + actual
                # 古い日の記録は捨てる（今日と昨日だけ残す）
                yesterday = (datetime.fromtimestamp(now, JST)
                             - timedelta(days=1)).strftime("%Y-%m-%d")
                for old in [d for d in acct.daily if d < yesterday]:
                    del acct.daily[old]
        acct.history.append({
            "at": int(now), "delta": actual, "reason": reason,
            "label": REASON_LABELS.get(reason, reason),
            "detail": str(detail or "")[:80], "event_id": event_id,
            "balance": acct.balance, "key": key,
        })
        del acct.history[:-HISTORY_LIMIT]
        self._schedule_persist(acct.user_id)
        return {"applied": True, "duplicate": False, "capped": capped,
                "delta": actual, "balance": acct.balance}

    def apply_delta(self, user_id, name: str, delta: int, reason: str,
                    idempotency_key: str, now: float, *, detail: str = "",
                    event_id: str | None = None,
                    cap_category: str | None = None,
                    min_interval: float = 0) -> dict:
        """汎用の増減（外部連携・イベント報酬の入口）。理由コードは既知のものだけ。"""
        if reason not in REASON_LABELS:
            raise ScoinError(f"知らない理由コードです: {reason}")
        acct = self.ensure_account(user_id, name, now)
        return self._apply(acct, delta, reason, idempotency_key, now,
                           detail=detail, event_id=event_id,
                           cap_category=cap_category, min_interval=min_interval)

    def award(self, user_key, name: str, amount: int, reason: str,
              idempotency_key: str, now: float, *, cap_category: str,
              event_id: str | None = None, min_interval: float = 0) -> dict | None:
        """イベント報酬。匿名（Discord IDなし）は口座が無いので None を返す。"""
        uid = discord_user_id(user_key)
        if uid is None:
            return None
        return self.apply_delta(uid, name, amount, reason, idempotency_key, now,
                                event_id=event_id, cap_category=cap_category,
                                min_interval=min_interval)

    # ---- 賭け ----
    def place_bet(self, user_key, name: str, kind: str, event_id: str,
                  amount, now: float) -> dict:
        """クイズ／大喜利への賭け金を受け付ける（その場で引き落とし、未確定として保持）。

        1つのイベントに1人1回だけ。金額は10〜50S、かつ残高の半分まで。
        """
        uid = discord_user_id(user_key)
        if uid is None:
            raise ScoinError("S-coinを賭けるにはDiscordログインが必要ですよ〜")
        if kind not in ("quiz", "oogiri"):
            raise ScoinError("知らない賭けです")
        try:
            stake = int(amount)
        except (TypeError, ValueError):
            raise ScoinError("賭け金は数字で送ってくださいね〜") from None
        acct = self.ensure_account(uid, name, now)
        bet_key = f"{kind}:{event_id}"
        if bet_key in acct.pending_bets:
            raise ScoinError("このイベントにはもう賭けていますよ〜")
        cap = bet_cap(acct.balance)
        if not BET_MIN <= stake <= cap:
            raise ScoinError(
                f"賭け金は{BET_MIN}〜{cap} Sまでですよ〜（残高 {acct.balance} S）"
                if cap else f"S-coinが足りませんね〜（残高 {acct.balance} S）")
        result = self._apply(acct, -stake, f"bet_{kind}_stake",
                             f"bet:{bet_key}:{uid}:stake", now, event_id=str(event_id))
        acct.pending_bets[bet_key] = {"stake": stake, "at": int(now)}
        self._schedule_persist(uid)
        return {"stake": stake, "balance": result["balance"], "cap": cap}

    def _refund_bet(self, acct: _Account, bet_key: str, now: float,
                    detail: str) -> dict | None:
        bet = acct.pending_bets.pop(bet_key, None)
        if not bet:
            return None
        kind, _, event_id = bet_key.partition(":")
        return self._apply(acct, int(bet["stake"]), "bet_refund",
                           f"bet:{bet_key}:{acct.user_id}:refund", now,
                           detail=detail, event_id=event_id or None)

    def cancel_bet(self, user_key, kind: str, event_id: str, now: float) -> bool:
        """受け付けられなかった賭けを戻す（回答が弾かれたときなど）。"""
        uid = discord_user_id(user_key)
        acct = self.accounts.get(uid or "")
        if not acct:
            return False
        return self._refund_bet(acct, f"{kind}:{event_id}", now, "受付取消") is not None

    def settle_bets(self, kind: str, event_id: str, winner_user_keys,
                    multiplier: int, now: float, *, refund_all: bool = False) -> list[dict]:
        """イベント終了時の賭け確定。当たった人に賭け金×倍率を払い戻す。

        refund_all のときは全員に賭け金を返す（大喜利の回答が少なすぎた等）。
        外れた人の賭け金はそのまま（引き落とし済み）。二重確定は冪等キーで防ぐ。
        戻り値は [{user_id, name, stake, payout}]（賭けていた人だけ）。
        """
        winners = {discord_user_id(k) for k in winner_user_keys}
        bet_key = f"{kind}:{event_id}"
        settled = []
        for acct in list(self.accounts.values()):
            bet = acct.pending_bets.get(bet_key)
            if not bet:
                continue
            stake = int(bet["stake"])
            if refund_all:
                self._refund_bet(acct, bet_key, now, "賭け不成立のため返金")
                settled.append({"user_id": acct.user_id, "name": acct.name,
                                "stake": stake, "payout": stake, "refunded": True})
                continue
            del acct.pending_bets[bet_key]
            payout = stake * multiplier if acct.user_id in winners else 0
            if payout:
                self._apply(acct, payout, f"bet_{kind}_payout",
                            f"bet:{bet_key}:{acct.user_id}:payout", now,
                            event_id=str(event_id))
            else:
                self._schedule_persist(acct.user_id)
            settled.append({"user_id": acct.user_id, "name": acct.name,
                            "stake": stake, "payout": payout, "refunded": False})
        return settled

    def pending_bet(self, user_key, kind: str, event_id: str) -> int | None:
        uid = discord_user_id(user_key)
        acct = self.accounts.get(uid or "")
        bet = acct.pending_bets.get(f"{kind}:{event_id}") if acct else None
        return int(bet["stake"]) if bet else None

    # ---- スパチャ・管理者調整・換金所の受け口 ----
    def spend_superchat(self, user_key, name: str, amount, now: float,
                        idempotency_key: str) -> dict:
        uid = discord_user_id(user_key)
        if uid is None:
            raise ScoinError("S-coinスパチャにはDiscordログインが必要ですよ〜")
        try:
            amount = int(amount)
        except (TypeError, ValueError):
            raise ScoinError("金額は数字で送ってくださいね〜") from None
        if amount not in SUPERCHAT_AMOUNTS:
            raise ScoinError(
                "S-coinスパチャは" + "／".join(f"{a} S" for a in SUPERCHAT_AMOUNTS)
                + "から選んでくださいね〜")
        return self.apply_delta(uid, name, -amount, "superchat_scoin",
                                idempotency_key, now)

    def admin_adjust(self, user_id, name: str, amount: int, reason_text: str,
                     admin_id, now: float, *, idempotency_key: str | None = None) -> dict:
        """管理者の手動調整。理由は必須で、履歴に管理者IDと一緒に残る。"""
        reason_text = str(reason_text or "").strip()
        if not reason_text:
            raise ScoinError("調整の理由を書いてくださいね〜")
        if not int(amount):
            raise ScoinError("調整額が0ですよ〜")
        acct = self._account(user_id, name)
        return self._apply(
            acct, int(amount), "admin_adjust",
            idempotency_key or f"admin:{uuid.uuid4().hex}", now,
            detail=f"{reason_text}（管理者 {admin_id}）")

    def exchange_debit(self, user_id, amount: int, exchange_id: str,
                       now: float, *, detail: str = "") -> dict:
        """換金所用：S-coinを引き落とす（残高不足は ScoinError、二重実行は冪等）。"""
        if int(amount) <= 0:
            raise ScoinError("換金額は正の数にしてください")
        acct = self.accounts.get(str(user_id))
        if acct is None:
            raise ScoinError("S-coinの口座がありません")
        return self._apply(acct, -int(amount), "exchange_out",
                           f"exchange:{exchange_id}:debit", now, detail=detail)

    def exchange_credit(self, user_id, name: str, amount: int, exchange_id: str,
                        now: float, *, detail: str = "") -> dict:
        """換金所用：S-coinを加算する（口座が無ければ作る。二重実行は冪等）。"""
        if int(amount) <= 0:
            raise ScoinError("換金額は正の数にしてください")
        acct = self._account(user_id, name)
        return self._apply(acct, int(amount), "exchange_in",
                           f"exchange:{exchange_id}:credit", now, detail=detail)


# bot・Web画面で共有する台帳（同じプロセスで動くため1つでよい）
ledger = ScoinLedger()
