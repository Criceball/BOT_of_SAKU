"""舞台（Discord の同期チャンネルとサイトのβ版で共有する状態）。

狂気ゲージ・入室挨拶・絵文字・疑似スパチャ・クイズ・大喜利の状態を持つ。
Discord や HTTP のことは知らないので単体でテストできる。時刻は呼び出し側が渡す。
状態はメモリ内だけ（再起動でリセット）。お題は Drive の quiz.csv / oogiri.txt から渡される。
"""

import csv
import io
import random
import re

GAUGE_MAX = 100
GAUGE_AFTER_FULL = 30          # 狂気状態が終わったあとの値
GAUGE_ROUGH_AT = 80            # これを超えると口調が荒くなる
GAUGE_IDLE_SECONDS = 60        # 何も変化がなくなってから、この秒数たつと減り始める
GAUGE_DECAY_STEP = 4           # 減る量（%）
GAUGE_DECAY_EVERY = 10         # この秒数ごとに GAUGE_DECAY_STEP ずつ減る
GAUGE_REACTION_SPAN = 5        # 絵文字は −5〜+5 のどれか
GAUGE_CALM_DROP = 10           # 「落ち着いて」「本物」などで下がる量
GAUGE_CRAZY_SECONDS = 120      # 満タンになってから、この秒数たつと強制的に戻す
GAUGE_RESET_SECONDS = 2        # 戻すのにかける秒数
CALM_RE = re.compile(r"落ち着|本物|すごい|天才|さすが|かっこいい|尊敬|最高|素晴らし")
EMOJI_ONLY_RE = re.compile(
    r"(?:<a?:\w+:\d+>|(?:[\U0001F000-\U0001FAFF☀-➿⌀-⏿⬀-⯿"
    r"←-⇿〰〽㊗㊙\U0001F1E6-\U0001F1FF️‍⃣]|\d️⃣))+")

GREETING_COOLDOWN_SECONDS = 30 * 60
REACTION_COOLDOWN_SECONDS = 2
SUPERCHAT_COOLDOWN_SECONDS = 30
SUPERCHAT_MAX = 50000


class StageError(ValueError):
    """そのまま利用者に見せてよいエラー。"""


def _clean(text, limit):
    return str(text or "").strip()[:limit]


def is_emoji_only(text: str) -> bool:
    return bool(EMOJI_ONLY_RE.fullmatch(text.strip()))


def emoji_image_url(text: str) -> str | None:
    """サーバーの絵文字（<:name:id>）なら画像の URL を返す。普通の絵文字なら None。"""
    m = re.fullmatch(r"<(a?):\w+:(\d+)>", text.strip())
    if not m:
        return None
    return f"https://cdn.discordapp.com/emojis/{m.group(2)}.{'gif' if m.group(1) else 'png'}"


def superchat_tier(amount: int) -> str:
    """YouTube のスーパーチャットに近い色の段階（サイトの色と対応）。"""
    for limit, tier in ((200, "blue"), (500, "cyan"), (1000, "green"), (2000, "yellow"),
                        (5000, "orange"), (20000, "magenta")):
        if amount < limit:
            return tier
    return "red"


def parse_quiz_csv(text: str) -> list[dict]:
    """quiz.csv: 問題,選択肢1,選択肢2,選択肢3,選択肢4,正解(1〜4),解説。1行目が見出しなら読み飛ばす。"""
    items = []
    for row in csv.reader(io.StringIO(text)):
        if len(row) < 7 or not row[5].strip().isdigit() or not 1 <= int(row[5]) <= 4:
            continue
        items.append({"q": row[0].strip(), "options": [o.strip() for o in row[1:5]],
                      "answer": int(row[5]) - 1, "why": row[6].strip()})
    return items


def parse_oogiri(text: str) -> list[str]:
    """oogiri.txt: お題を1行に1つ。"""
    return [line.strip() for line in text.splitlines() if line.strip()]


class Stage:
    def __init__(self):
        self.gauge = 0.0
        self.gauge_at = 0.0        # 最後に計算した時刻
        self.changed_at = 0.0      # 最後に変化があった時刻
        self.crazy_since = None    # 満タンになった時刻（狂気状態の間だけ値がある）
        self.seen = {}             # 名前 → 最後に挨拶した時刻
        self.reaction_last = {}    # (利用者, 絵文字) → 時刻
        self.superchat_last = {}   # 利用者 → 時刻
        self.quiz = None           # 出題中のクイズ
        self.oogiri = None         # 受付中の大喜利
        self.poll = None           # 受付中の投票

    # ---- 狂気ゲージ ----
    def _update(self, now):
        if self.crazy_since is not None:
            over = now - self.crazy_since - GAUGE_CRAZY_SECONDS
            if over >= 0:   # 時間切れ：2秒かけて少しずつ GAUGE_AFTER_FULL まで戻す
                t = min(1.0, over / GAUGE_RESET_SECONDS)
                self.gauge = GAUGE_MAX - (GAUGE_MAX - GAUGE_AFTER_FULL) * t
                if t >= 1:
                    self.crazy_since = None
                    self.changed_at = self.gauge_at = now
            return
        if self.gauge > 0 and now > max(self.gauge_at, self.changed_at + GAUGE_IDLE_SECONDS):
            steps = (now - max(self.gauge_at, self.changed_at + GAUGE_IDLE_SECONDS)) / GAUGE_DECAY_EVERY
            self.gauge = max(0.0, self.gauge - steps * GAUGE_DECAY_STEP)
        self.gauge_at = now

    def gauge_value(self, now):
        self._update(now)
        return int(round(self.gauge))

    def rough(self, now):
        return self.gauge_value(now) > GAUGE_ROUGH_AT

    def is_crazy(self, now):
        self._update(now)
        return self.crazy_since is not None

    def _start_crazy(self, now):
        self.gauge = float(GAUGE_MAX)
        self.crazy_since = now
        self.changed_at = now
        return True

    def crazy_trigger(self, now):
        """「狂って」。満タンにして狂気状態に入る。入ったときだけ True を返す。"""
        self._update(now)
        if self.crazy_since is not None:
            return GAUGE_MAX, False
        return GAUGE_MAX, self._start_crazy(now)

    def add_gauge(self, points, now):
        """ゲージを増減する。満タンになった瞬間だけ (100, True)。狂気中は100%のまま動かない。"""
        self._update(now)
        if self.crazy_since is not None:
            return GAUGE_MAX, False
        self.gauge = max(0.0, min(float(GAUGE_MAX), self.gauge + points))
        self.changed_at = now
        if self.gauge >= GAUGE_MAX:
            return GAUGE_MAX, self._start_crazy(now)
        return int(round(self.gauge)), False

    def calm(self, text, now):
        """「落ち着いて」「本物」などの言葉で下がる。狂気中なら狂気を終える。"""
        if not CALM_RE.search(text):
            return False
        self._update(now)
        self.crazy_since = None
        self.gauge = max(0.0, self.gauge - GAUGE_CALM_DROP)
        self.changed_at = self.gauge_at = now
        return True

    # ---- 入室挨拶 ----
    def note_speaker(self, name, now):
        """新しい発言者なら挨拶文を返す。同じ人には30分に1回まで。"""
        name = _clean(name, 12) or "参加者"
        last = self.seen.get(name)
        if last is not None and now - last < GREETING_COOLDOWN_SECONDS:
            return None
        self.seen[name] = now
        if len(self.seen) > 200:
            for old in [k for k, v in self.seen.items() if now - v >= GREETING_COOLDOWN_SECONDS]:
                del self.seen[old]
        return f"はい！はい！{name}さん、いらっしゃいですよ〜。ゆっくりしていってくださいね〜。"

    # ---- 絵文字（−5〜+5 のランダム） ----
    def react(self, user_key, name, emoji, now):
        if not is_emoji_only(emoji):
            raise StageError("絵文字だけ送ってくださいね〜")
        key = (str(user_key), emoji)
        last = self.reaction_last.get(key)
        if last is not None and now - last < REACTION_COOLDOWN_SECONDS:
            raise StageError("少し待ってくださいね〜")
        self.reaction_last[key] = now
        if len(self.reaction_last) > 500:
            for old in [k for k, v in self.reaction_last.items() if now - v > 60]:
                del self.reaction_last[old]
        gauge, full = self.add_gauge(random.randint(-GAUGE_REACTION_SPAN, GAUGE_REACTION_SPAN), now)
        return {"emoji": emoji, "url": emoji_image_url(emoji), "name": _clean(name, 12) or "参加者",
                "gauge": gauge, "full": full}

    # ---- 疑似スパチャ（実際の決済はしない） ----
    def superchat(self, user_key, name, amount, now):
        if not str(amount).isdigit() or not 0 <= int(amount) <= SUPERCHAT_MAX:
            raise StageError(f"0〜{SUPERCHAT_MAX}の数字だけ送ってくださいね〜")
        amount = int(amount)
        last = self.superchat_last.get(str(user_key))
        if last is not None and now - last < SUPERCHAT_COOLDOWN_SECONDS:
            wait = int(SUPERCHAT_COOLDOWN_SECONDS - (now - last)) + 1
            raise StageError(f"スパチャはあと{wait}秒待ってくださいね〜")
        self.superchat_last[str(user_key)] = now
        gauge, full = self.add_gauge(min(30, amount // 100), now)
        return {"name": _clean(name, 12) or "参加者", "amount": amount, "tier": superchat_tier(amount),
                "gauge": gauge, "full": full}

    # ---- クイズ（出題と答えの判定は bot が行う。ここは出題中の状態だけ） ----
    def start_quiz(self, now, items, duration=60):
        if self.quiz and now < self.quiz["ends_at"]:
            raise StageError("今のクイズが終わるまで待ってくださいね〜")
        if not items:
            raise StageError("クイズの問題（quiz.csv）が見つかりませんでした〜")
        self.quiz = {**random.choice(items), "ends_at": now + duration, "answers": {}}
        return self.quiz

    def answer_quiz(self, user_key, name, index, now):
        """番号（0始まり）を受け付ける。その人の最初の答えだけ (名前, 番号) を返す。2回目以降と時間切れは None。"""
        if not self.quiz or now >= self.quiz["ends_at"] or not 0 <= index < len(self.quiz["options"]):
            return None
        if str(user_key) in self.quiz["answers"]:
            return None
        self.quiz["answers"][str(user_key)] = (_clean(name, 12) or "参加者", index)
        return self.quiz["answers"][str(user_key)]

    def end_quiz(self):
        quiz, self.quiz = self.quiz, None
        return quiz

    def quiz_view(self, now):
        """サイト表示用のクイズ（出題中だけ。正解と解説は含めない）。"""
        if not self.quiz or now >= self.quiz["ends_at"]:
            return None
        return {"q": self.quiz["q"], "options": list(self.quiz["options"]),
                "ends_in": max(0, round(self.quiz["ends_at"] - now))}

    def oogiri_view(self, now):
        """サイト表示用の大喜利（受付中だけ）。"""
        if not self.oogiri or now >= self.oogiri["ends_at"]:
            return None
        return {"prompt": self.oogiri["prompt"],
                "ends_in": max(0, round(self.oogiri["ends_at"] - now))}

    # ---- 大喜利（回答の受付と、終わったあとの回答の一覧） ----
    def start_oogiri(self, now, items, duration=120):
        if self.oogiri and now < self.oogiri["ends_at"]:
            raise StageError("今の大喜利が終わるまで待ってくださいね〜")
        if not items:
            raise StageError("大喜利のお題（oogiri.txt）が見つかりませんでした〜")
        self.oogiri = {"prompt": random.choice(items), "ends_at": now + duration, "answers": {}}
        return self.oogiri

    def submit_oogiri(self, user_key, name, text, now):
        """回答を受け付ける。受け付けていなければ False。"""
        if not self.oogiri or now >= self.oogiri["ends_at"]:
            return False
        text = _clean(text, 80)
        if text:
            self.oogiri["answers"][str(user_key)] = {"name": _clean(name, 12) or "参加者", "text": text}
        return True

    def end_oogiri(self):
        oogiri, self.oogiri = self.oogiri, None
        return oogiri

    # ---- 投票（サイトと同期チャンネルで共有。1人1票、入れ直し可） ----
    def start_poll(self, now, question, options, duration=60):
        if getattr(self, "poll", None) and now < self.poll["ends_at"]:
            raise StageError("今の投票が終わるまで待ってくださいね〜")
        options = [_clean(o, 40) for o in options if _clean(o, 40)]
        if not _clean(question, 80) or not 2 <= len(options) <= 6:
            raise StageError("投票は「!投票 質問：選択肢1/選択肢2」の形で送ってくださいね〜")
        self.poll = {"q": _clean(question, 80), "options": options,
                     "ends_at": now + duration, "votes": {}}
        return self.poll

    def vote_poll(self, user_key, index, now):
        """票を受け付ける。受付中なら集計を返し、そうでなければ None。"""
        poll = getattr(self, "poll", None)
        if not poll or now >= poll["ends_at"] or not 0 <= index < len(poll["options"]):
            return None
        poll["votes"][str(user_key)] = index
        return self.poll_view(now)

    def poll_counts(self):
        poll = getattr(self, "poll", None)
        counts = [0] * len(poll["options"]) if poll else []
        for index in (poll["votes"].values() if poll else []):
            counts[index] += 1
        return counts

    def end_poll(self):
        poll, self.poll = getattr(self, "poll", None), None
        return poll

    def poll_view(self, now):
        """サイト表示用の投票（受付中だけ）。"""
        poll = getattr(self, "poll", None)
        if not poll or now >= poll["ends_at"]:
            return None
        return {"q": poll["q"], "options": list(poll["options"]),
                "counts": self.poll_counts(),
                "ends_in": max(0, round(poll["ends_at"] - now))}
