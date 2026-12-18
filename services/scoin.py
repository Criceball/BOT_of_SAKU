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
- 賭ける要素はない。クイズのスコア等で稼ぎ、スパチャ等で使う。

将来の換金所（S-coin ⇔ 他botの好感度など）への受け口:
外部連携はこのモジュールの関数だけを通すこと。HTTP で無認証に公開
しない（換金所を作るときに、相手bot管理者と決めた認証を付けて
薄いAPIを被せる）。使う関数は次の3つで、理由コードは exchange_*。

    get_balance(user_id)                    # 残高照会（口座が無ければ None）
    exchange_debit(user_id, amount, exchange_id, now, detail="")
    exchange_credit(user_id, name, amount, exchange_id, now, detail="")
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
WELCOME_BONUS = 100        # 口座を作ったときの初回分だけ（デイリーはなし）
OOGIRI_PARTICIPATE = 10    # 大喜利に回答した
OOGIRI_BEST = 50           # 大喜利で一番良かった回答（参加分に上乗せ）
POLL_VOTE = 5              # 投票に参加した（1つの投票で1回だけ）
REACTION = 1               # 絵文字リアクション（下の間隔と日次上限付き）
REACTION_INTERVAL = 60     # リアクションで稼げるのは60秒に1回まで

# 理由ごとの「稼ぎ」の日次上限（JSTの日付で切り替わる）。
# 初回・換金・管理者調整は対象外。
# クイズは7問セットの総合スコアをそのまま付与する（満点400S）。
DAILY_CAPS = {
    "quiz": 1000,      # クイズ7問セットの総合スコア
    "oogiri": 200,     # 大喜利（参加・入賞の合計）
    "poll": 50,        # 投票
    "reaction": 10,    # リアクション
}

SUPERCHAT_AMOUNTS = (10, 50, 100)  # S-coinスパチャで選べる額

# 理由コード → 表示名。履歴・換金所・管理者調整はこのコードで記録する。
REASON_LABELS = {
    "welcome": "初回ボーナス",
    "daily_bonus": "デイリーボーナス",   # 旧履歴の表示用（新規付与はしない）
    "quiz_score": "クイズのスコア",
    "quiz_correct": "クイズ正解",        # 旧履歴の表示用
    "quiz_participate": "クイズ参加",    # 旧履歴の表示用
    "oogiri_participate": "大喜利参加",
    "oogiri_best": "大喜利入賞",
    "poll_vote": "投票参加",
    "reaction": "リアクション",
    "bet_quiz_stake": "クイズの賭け金",   # 旧履歴の表示用
    "bet_quiz_payout": "クイズの払い戻し",
    "bet_oogiri_stake": "大喜利の賭け金", # 旧履歴の表示用
    "bet_oogiri_payout": "大喜利の払い戻し",
    "bet_refund": "賭け金の返金",
    "superchat_scoin": "S-coinスパチャ",
    "admin_adjust": "管理者調整",
    "exchange_out": "換金（S-coin→他通貨）",
    "exchange_in": "換金（他通貨→S-coin）",
}

HISTORY_LIMIT = 50         # 口座ごとに保持する履歴の件数
# 冪等キーは件数ではなく期間で残す。再送は数分〜数時間以内に来るので、
# 30日あれば足りる（件数で捨てると古いキーが消え、同じ報酬が二重に付く）。
PROCESSED_KEEP_SECONDS = 30 * 86400
_USERS_KEY = "scoin:users"
_ACCT_PREFIX = "scoin:acct:"
LOADING_MESSAGE = ("S-coinの保存分を読み込み中です（まだ変更できません）。"
                   "少し待ってからもう一度送ってくださいね〜")
RETRY_SECONDS = 30         # 保存に失敗したら、この秒数後にまとめて書き直す


class ScoinError(ValueError):
    """そのまま利用者に見せてよいエラー（残高不足など）。"""


def whole_amount(value) -> int:
    """金額を整数にする。小数（50.9）・Infinity・NaN・真偽値は ScoinError。"""
    if isinstance(value, bool):
        raise ScoinError("金額は数字で送ってくださいね〜")
    try:
        number = float(value)
        if not number.is_integer():
            raise ValueError
        return int(number)
    except (TypeError, ValueError, OverflowError):
        raise ScoinError("金額は数字で送ってくださいね〜") from None


def day_of(now: float) -> str:
    """JSTでの日付（日次上限の切り替え）。"""
    return datetime.fromtimestamp(now, JST).strftime("%Y-%m-%d")


def discord_user_id(user_key) -> str | None:
    """舞台の利用者キー（discord:<id> / web:<ip>）から Discord ID を取り出す。

    匿名（web:）や素の名前は None＝口座を持てない。
    """
    key = str(user_key or "")
    if key.startswith("discord:") and key[8:].isdigit():
        return key[8:]
    return None


class _Account:
    __slots__ = ("user_id", "name", "balance", "history", "daily", "welcomed",
                 "processed", "pending_bets", "last_credit_at")

    def __init__(self, user_id: str, name: str = ""):
        self.user_id = user_id
        self.name = name or "参加者"
        self.balance = 0
        self.history: list[dict] = []          # 古い順
        self.daily: dict[str, dict[str, int]] = {}   # 日付 -> 分類 -> 稼いだ額
        # 初回ボーナスを付与済みか。冪等キーの期限切れに左右されないよう口座に持つ
        self.welcomed = False
        self.processed: dict[str, float] = {}  # 冪等キー -> 記録時刻（古い順）
        self.pending_bets: dict[str, dict] = {}  # 旧仕様の未確定分（読み込み時に返金して消す）
        self.last_credit_at: dict[str, float] = {}  # 理由 -> 最後に稼いだ時刻

    def to_json(self) -> str:
        return json.dumps({
            "name": self.name, "balance": self.balance,
            "history": self.history[-HISTORY_LIMIT:],
            "daily": self.daily, "welcomed": self.welcomed,
            "processed": self.processed,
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
        raw_processed = data.get("processed") or {}
        if isinstance(raw_processed, list):
            # 旧形式（件数の上限で切っていた時代）。期限は読み込み時点から数える。
            # 初回分の記録が残っていれば付与済み。件数が上限に達していた口座は
            # 初回分の記録が消えた可能性があるので、付与済みとみなす。
            now = time.time()
            acct.processed = {str(k): now for k in raw_processed}
            acct.welcomed = (f"welcome:{user_id}" in acct.processed
                             or len(raw_processed) >= 300
                             or any(h.get("reason") == "welcome" for h in acct.history))
        else:
            acct.processed = {str(k): float(v) for k, v in raw_processed.items()}
            acct.welcomed = bool(data.get("welcomed"))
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
        self._load_lock: asyncio.Lock | None = None
        self._dirty: set[str] = set()      # 保存に失敗して、まだ書けていない口座
        self._retry_task = None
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

        賭ける要素は廃止したので、旧仕様で残っていた未確定分は
        読み込んだ時点で全部返金する（取りっぱなしにしない）。
        """
        if self._loaded or not self.persistent():
            return
        # 読込中に来た呼び出しは、読み終わるまで待つ。空のまま口座を作ると保存分を上書きする。
        if self._load_lock is None:
            self._load_lock = asyncio.Lock()
        async with self._load_lock:
            await self._load_once()

    async def _load_once(self) -> None:
        if self._loaded:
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
            log.warning("S-coin の保存分を読めませんでした（変更は止めて再試行します）: %s", e)
            return
        now = time.time()
        for acct in list(self.accounts.values()):
            for bet_key in list(acct.pending_bets):
                self._refund_legacy_bet(acct, bet_key, now)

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
        """変更のあった口座を Upstash へ書く。失敗してもメモリの値は残す。

        読込前は書かない（保存分を空の状態で上書きしないため）。失敗した口座は
        保留に残し、次の保存のときにまとめて書き直す（保存が無いときは
        RETRY_SECONDS 後に1回だけ再試行する）。
        """
        if not self.persistent() or not self.loaded:
            return False
        if self.accounts.get(str(user_id)) is not None:
            self._dirty.add(str(user_id))
        if not self._dirty:
            return False
        # 保留は一度空にしてから送る（送信中に来た変更は新しい保留へ入る）
        batch, self._dirty = self._dirty, set()
        commands = []
        for uid in sorted(batch):
            acct = self.accounts.get(uid)
            if acct is not None:
                commands += [["SADD", _USERS_KEY, uid],
                             ["SET", _ACCT_PREFIX + uid, acct.to_json()]]
        try:
            if commands:
                await self._run(commands)
            return True
        except Exception as e:
            self._dirty |= batch
            self._schedule_retry()
            log.warning("S-coin を保存できませんでした（次の保存で書き直します）: %s", e)
            return False

    def _schedule_retry(self) -> None:
        if self._retry_task is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._retry_task = loop.create_task(self._retry_later())

    async def _retry_later(self) -> None:
        await asyncio.sleep(RETRY_SECONDS)
        self._retry_task = None
        if self._dirty:
            await self.persist(next(iter(self._dirty)))

    # ---- 口座 ----
    def _account(self, user_id, name: str = "") -> _Account:
        """口座だけ用意する（ボーナスは付けない。管理者調整・換金用）。"""
        if not self.loaded:
            # 保存分を読む前に口座を作ると、保存済みの残高を空で上書きしてしまう
            raise ScoinError(LOADING_MESSAGE)
        uid = str(user_id)
        acct = self.accounts.get(uid)
        if acct is None:
            acct = _Account(uid, name)
            self.accounts[uid] = acct
        elif name:
            acct.name = str(name)[:12] or acct.name
        return acct

    def ensure_account(self, user_id, name: str, now: float) -> _Account:
        """口座を用意する。初回だけ100S（デイリーはなし）。"""
        acct = self._account(user_id, name)
        if not acct.welcomed:
            self._apply(acct, WELCOME_BONUS, "welcome", f"welcome:{acct.user_id}", now)
            acct.welcomed = True   # 冪等キーではなく口座の印で一度きりにする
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
        acct.processed[key] = now
        # 挿入順＝時刻順なので、期限切れは先頭から捨てる
        while acct.processed and next(iter(acct.processed.values())) < now - PROCESSED_KEEP_SECONDS:
            del acct.processed[next(iter(acct.processed))]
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
        """イベント報酬。匿名（Discord IDなし）や保存分の読込前は付けず None を返す。"""
        uid = discord_user_id(user_key)
        if uid is None or not self.loaded:
            return None
        return self.apply_delta(uid, name, amount, reason, idempotency_key, now,
                                event_id=event_id, cap_category=cap_category,
                                min_interval=min_interval)

    def _refund_legacy_bet(self, acct: _Account, bet_key: str, now: float) -> None:
        """旧仕様の未確定分を返金する（賭ける要素の廃止に伴う移行処理だけ）。"""
        bet = acct.pending_bets.pop(bet_key, None)
        if not bet:
            return
        _, _, event_id = bet_key.partition(":")
        self._apply(acct, int(bet.get("stake") or 0), "bet_refund",
                    f"bet:{bet_key}:{acct.user_id}:refund", now,
                    detail="賭ける要素の廃止のため返金", event_id=event_id or None)

    # ---- スパチャ・管理者調整・換金所の受け口 ----
    def spend_superchat(self, user_key, name: str, amount, now: float,
                        idempotency_key: str) -> dict:
        uid = discord_user_id(user_key)
        if uid is None:
            raise ScoinError("S-coinスパチャにはDiscordログインが必要ですよ〜")
        amount = whole_amount(amount)
        if amount not in SUPERCHAT_AMOUNTS:
            raise ScoinError(
                "S-coinスパチャは" + "／".join(f"{a} S" for a in SUPERCHAT_AMOUNTS)
                + "から選んでくださいね〜")
        return self.apply_delta(uid, name, -amount, "superchat_scoin",
                                idempotency_key, now)

    def admin_adjust(self, user_id, name: str, amount: int, reason_text: str,
                     admin_id, now: float, *, idempotency_key: str | None = None) -> dict:
        """管理者の手動調整。理由は必須で、履歴に残る。

        履歴は口座の持ち主にも見えるので、管理者のDiscord IDは書かない
        （監査用の保存先は今の台帳には無い。必要になったら別の記録に残す）。
        """
        reason_text = str(reason_text or "").strip()
        if not reason_text:
            raise ScoinError("調整の理由を書いてくださいね〜")
        if not int(amount):
            raise ScoinError("調整額が0ですよ〜")
        acct = self._account(user_id, name)
        return self._apply(
            acct, int(amount), "admin_adjust",
            idempotency_key or f"admin:{uuid.uuid4().hex}", now,
            detail=reason_text)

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
