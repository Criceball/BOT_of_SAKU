"""舞台（Discord の同期チャンネルとサイトのβ版で共有する状態）。

狂気ゲージ・入室挨拶・絵文字・スパチャ・クイズ・大喜利の状態を持つ。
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
# 絵文字ちょうど1文字（書記素クラスタ1つ）だけをリアクションとして数える。
# 肌色修飾・異体字セレクタ・ZWJ でつながった家族絵文字・国旗・キーキャップは1文字として扱う。
_EMOJI_BASE = r"[\U0001F000-\U0001F1E5\U0001F200-\U0001F3FA\U0001F400-\U0001FAFF\u2600-\u27ff\u2300-\u23ff\u2b00-\u2bff\u2190-\u21ff\u3030\u303d\u3297\u3299\u00a9\u00ae]"
_EMOJI_MOD = r"(?:[\U0001F3FB-\U0001F3FF\ufe0f]|[\U000E0020-\U000E007F])*"
_EMOJI_ONE = rf"(?:{_EMOJI_BASE}{_EMOJI_MOD}(?:\u200d{_EMOJI_BASE}{_EMOJI_MOD})*)"
EMOJI_ONLY_RE = re.compile(
    rf"(?:<a?:\w{{2,32}}:\d{{5,25}}>"
    rf"|[\U0001F1E6-\U0001F1FF]{{2}}"
    rf"|[0-9#*]\ufe0f?\u20e3"
    rf"|{_EMOJI_ONE})")

GREETING_COOLDOWN_SECONDS = 30 * 60
REACTION_COOLDOWN_SECONDS = 2
SUPERCHAT_COOLDOWN_SECONDS = 30
SUPERCHAT_MAX = 50000
SUPERCHAT_CARD_SECONDS = 9     # スパチャのカードを出す時間（この間は他のイベントを始めない）
QUIZ_REVEAL_SECONDS = 12       # 正解を見せている時間（この間は他のイベントを始めない）
QUIZ_SECONDS = 20              # クイズの制限時間（全員が選んだら、この前でも終わる）
QUIZ_COUNTDOWN_SHOW_SECONDS = 15  # カウントダウンは残り15秒から表示する
OOGIRI_SECONDS = 120           # 大喜利の制限時間（全員が答えたら、この前でも終わる）
PRESENCE_TTL_SECONDS = 20      # この秒数以内にサイトを見ていた人を「舞台にいる人」とみなす
EVENT_LABELS = {"quiz": "クイズ", "oogiri": "大喜利", "poll": "投票", "superchat": "スパチャ"}
IDLE_ROTATE_SECONDS = 20       # サーバーが決める待機動画を、この秒数ごとに選び直す


class StageError(ValueError):
    """そのまま利用者に見せてよいエラー。"""


def _clean(text, limit):
    return str(text or "").strip()[:limit]


def is_emoji_only(text: str) -> bool:
    """本文が絵文字ちょうど1文字（カスタム絵文字1個を含む）のときだけ True。

    絵文字2文字以上・絵文字＋文字・文字＋絵文字は通常の発言として扱う。
    """
    return bool(EMOJI_ONLY_RE.fullmatch(str(text or "").strip()))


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
    """oogiri.txt: お題を1行に1つ。

    表示の改行位置は、1行の中に \n という2文字で入れる
    （舞台の画面枠で1行14文字程度に収まるよう、文言側で決めてある）。
    ここでは実際の改行に直して返す。読み上げ・チャットでは
    oogiri_plain() で改行を取り除くこと。
    """
    return [line.strip().replace("\\n", "\n")
            for line in text.splitlines() if line.strip()]


def oogiri_plain(prompt: str) -> str:
    """お題を表示用改行なしの1文にする（読み上げ・Discord投稿・採点用）。"""
    return str(prompt or "").replace("\\n", "").replace("\n", "").strip()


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
        self.idle_name = None      # サーバーが決めた現在の待機動画（全員で同じものを見る）
        self.idle_until = 0.0      # 次に選び直す時刻
        self.presence = {}         # 利用者キー -> (名前, 最後にサイトを見た時刻, アクティビティ内か)
        self.superchat_until = 0.0  # スパチャのカードが出ている間（イベント排他用）
        self.quiz_reveal_until = 0.0  # クイズの正解を見せている間（イベント排他用）
        self.event_seq = 0         # イベントIDの連番（S-coinの二重加算防止に使う）

    def _next_event_id(self, kind, now):
        """イベント1回ごとに一意なID。S-coinの報酬・賭けの冪等キーになる。"""
        self.event_seq += 1
        return f"{kind}-{int(now)}-{self.event_seq}"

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
        """絵文字リアクション。同じ絵文字の連打は、ゲージだけ間引く。

        以前は2秒以内の再送をエラー（429）にしていたため、タップしても
        何も起きないように見えた。今は受け付けたことにして（throttled=True）、
        ゲージの増減だけを間引く。呼び出し側は throttled のとき
        全員への配信を省いてよい（本人の画面では即座に浮かぶ）。
        """
        if not is_emoji_only(emoji):
            raise StageError("絵文字だけ送ってくださいね〜")
        key = (str(user_key), emoji)
        last = self.reaction_last.get(key)
        if last is not None and now - last < REACTION_COOLDOWN_SECONDS:
            return {"emoji": emoji, "url": emoji_image_url(emoji),
                    "name": _clean(name, 12) or "参加者",
                    "gauge": self.gauge_value(now), "full": False, "throttled": True}
        self.reaction_last[key] = now
        if len(self.reaction_last) > 500:
            for old in [k for k, v in self.reaction_last.items() if now - v > 60]:
                del self.reaction_last[old]
        gauge, full = self.add_gauge(random.randint(-GAUGE_REACTION_SPAN, GAUGE_REACTION_SPAN), now)
        return {"emoji": emoji, "url": emoji_image_url(emoji), "name": _clean(name, 12) or "参加者",
                "gauge": gauge, "full": full, "throttled": False}

    # ---- 待機動画（サーバー側で1つに決めて、全員に配る） ----
    def idle_view(self, now, names):
        """現在の待機動画を返す。一定時間ごとにランダムに選び直す（同じものは続けない）。

        names は manifest の idle 一覧。空なら None（クライアントは今まで通り各自で選ぶ）。
        途中参加者も同じものを返すので、全員がほぼ同時に切り替わる。
        """
        pool = []
        for n in names or []:
            n = str(n or "").strip()
            if n and n not in pool:
                pool.append(n)
        if not pool:
            return None
        if self.idle_name not in pool or now >= self.idle_until:
            choices = [n for n in pool if n != self.idle_name] or pool
            self.idle_name = random.choice(choices)
            self.idle_until = now + IDLE_ROTATE_SECONDS
        return {"name": self.idle_name, "until_in": round(max(0.0, self.idle_until - now), 1),
                "rotate_seconds": IDLE_ROTATE_SECONDS}

    # ---- イベント排他（スパチャ・大喜利・クイズ・投票は同時に1つだけ） ----
    def active_event(self, now):
        """いま発生しているイベントの種類を返す。無ければ None。

        クイズは正解表示中、スパチャはカード表示中も「発生中」とみなす
        （画面で重なって見えるため）。
        """
        if self.quiz and now < self.quiz["ends_at"]:
            return "quiz"
        if now < self.quiz_reveal_until:
            return "quiz"
        if self.oogiri and now < self.oogiri["ends_at"]:
            return "oogiri"
        if getattr(self, "poll", None) and now < self.poll["ends_at"]:
            return "poll"
        if now < self.superchat_until:
            return "superchat"
        return None

    def ensure_event_free(self, kind, now):
        """kind 以外のイベントが発生していたら、開始させずに知らせる。"""
        active = self.active_event(now)
        if active and active != kind:
            raise StageError(
                f"今は{EVENT_LABELS[active]}中ですよ〜。終わってからにしてくださいね〜")

    # ---- スパチャ（実際の決済はしない） ----
    def superchat(self, user_key, name, amount, now):
        self.ensure_event_free("superchat", now)
        if now < self.superchat_until:
            raise StageError("今はスパチャ中ですよ〜。終わってからにしてくださいね〜")
        if not str(amount).isdigit() or not 0 <= int(amount) <= SUPERCHAT_MAX:
            raise StageError(f"0〜{SUPERCHAT_MAX}の数字だけ送ってくださいね〜")
        amount = int(amount)
        last = self.superchat_last.get(str(user_key))
        if last is not None and now - last < SUPERCHAT_COOLDOWN_SECONDS:
            wait = int(SUPERCHAT_COOLDOWN_SECONDS - (now - last)) + 1
            raise StageError(f"スパチャはあと{wait}秒待ってくださいね〜")
        self.superchat_last[str(user_key)] = now
        self.superchat_until = now + SUPERCHAT_CARD_SECONDS
        gauge, full = self.add_gauge(min(30, amount // 100), now)
        return {"name": _clean(name, 12) or "参加者", "amount": amount, "tier": superchat_tier(amount),
                "gauge": gauge, "full": full}

    # ---- 舞台にいる人（クイズ・大喜利の「全員」の判定用） ----
    def note_presence(self, user_key, name, now, activity=False):
        """サイトを見ている人を記録する。フィード取得・入室・投稿・操作のたびに呼ぶ。

        activity は Discord アクティビティ内で開いているか。通知の出し分けに使う。
        同じ人が通常サイトも開いていても、直近のアクティビティ在室は消さない。
        """
        if not user_key:
            return
        key = str(user_key)
        prev = self.presence.get(key)
        keep_activity = bool(activity) or bool(
            prev and len(prev) > 2 and prev[2] and now - prev[1] <= PRESENCE_TTL_SECONDS)
        self.presence[key] = (_clean(name, 12) or "参加者", now, keep_activity)
        if len(self.presence) > 200:
            for old in [k for k, v in self.presence.items()
                        if now - v[1] > PRESENCE_TTL_SECONDS]:
                del self.presence[old]

    def has_activity_presence(self, now):
        """直近に Discord アクティビティを開いている人がいるか。"""
        return any(len(v) > 2 and v[2] and now - v[1] <= PRESENCE_TTL_SECONDS
                   for v in self.presence.values())

    def participants(self, now, extra=None):
        """開始時点で舞台にいる人の利用者キー集合。

        直近 PRESENCE_TTL_SECONDS 秒以内にサイトを見ていた人＋開始した人（extra）。
        Discord 側だけの人は開始時点では数えず、答えた時点で参加者に入る
        （答えた人は回答済みなので、全員判定を遅らせることはない）。
        途中参加でまだ答えていない人も数えない（既に始まっているため）。
        """
        keys = {k for k, v in self.presence.items()
                if now - v[1] <= PRESENCE_TTL_SECONDS}
        for k in extra or ():
            if k:
                keys.add(str(k))
        return keys

    # ---- クイズ（出題と答えの判定は bot が行う。ここは出題中の状態だけ） ----
    def start_quiz(self, now, items, duration=QUIZ_SECONDS, participants=None):
        self.ensure_event_free("quiz", now)
        if (self.quiz and now < self.quiz["ends_at"]) or now < self.quiz_reveal_until:
            raise StageError("今のクイズが終わるまで待ってくださいね〜")
        if not items:
            raise StageError("クイズの問題（quiz.csv）が見つかりませんでした〜")
        self.quiz = {**random.choice(items), "event_id": self._next_event_id("quiz", now),
                     "ends_at": now + duration,
                     "duration": duration, "answers": {},
                     "participants": set(participants) if participants is not None
                     else self.participants(now)}
        return self.quiz

    def answer_quiz(self, user_key, name, index, now, avatar=None):
        """番号（0始まり）を受け付ける。その人の最初の答えだけ (名前, 番号) を返す。2回目以降と時間切れは None。

        選択した時刻と順番（seq）も残す。正解発表で、選んだ人を選択した
        速さ順に並べるため。avatar は呼び出し側で検証済みのアイコンURL。
        """
        if not self.quiz or now >= self.quiz["ends_at"] or not 0 <= index < len(self.quiz["options"]):
            return None
        if str(user_key) in self.quiz["answers"]:
            return None   # 選び直しはできない（1人1回）
        entry = {"name": _clean(name, 12) or "参加者", "index": index,
                 "avatar": _clean(avatar, 300) or None, "at": now,
                 "seq": len(self.quiz["answers"])}
        self.quiz["answers"][str(user_key)] = entry
        # Discord 側だけの人・途中参加者は、答えた時点で参加者に入る
        self.quiz.setdefault("participants", set()).add(str(user_key))
        return (entry["name"], index)

    def quiz_all_answered(self, now):
        """舞台にいる全員が選択済みか。参加者が分からないときは False（時間切れで終わる）。"""
        if not self.quiz or now >= self.quiz["ends_at"]:
            return False
        people = self.quiz.get("participants") or set()
        return bool(people) and people <= set(self.quiz["answers"])

    def quiz_result(self, quiz):
        """終了したクイズの集計（選択肢ごとに選んだ人・正解者・不正解者）。

        choices は選択肢ごとに、選んだ人を選択した速さ順（時刻→受付順）で
        並べたもの。正解発表でアイコンをその順に出す。人数そのものは
        画面に出さない方針なので、集計は内部用にだけ持つ。
        """
        counts = [0] * len(quiz["options"])
        choices = [[] for _ in quiz["options"]]
        correct, wrong = [], []
        entries = sorted(quiz.get("answers", {}).values(),
                         key=lambda e: (e.get("at", 0), e.get("seq", 0)))
        for entry in entries:
            name, index = entry["name"], entry["index"]
            if 0 <= index < len(counts):
                counts[index] += 1
                choices[index].append({"name": name, "avatar": entry.get("avatar")})
            (correct if index == quiz["answer"] else wrong).append(name)
        return {"counts": counts, "choices": choices,
                "correct_names": correct, "wrong_names": wrong,
                "answered": len(quiz.get("answers", {})),
                "total": len(quiz.get("participants") or set())}

    def end_quiz(self, now=None):
        quiz, self.quiz = self.quiz, None
        if quiz is not None and now is not None:
            # 正解表示が消えるまでは次のイベントを始めない（画面で重なるため）
            self.quiz_reveal_until = now + QUIZ_REVEAL_SECONDS
        return quiz

    def quiz_view(self, now):
        """サイト表示用のクイズ（出題中だけ。正解と解説は含めない）。"""
        if not self.quiz or now >= self.quiz["ends_at"]:
            return None
        # 選択している人数は画面に出さないので送らない（タイマーは数字だけ）
        return {"q": self.quiz["q"], "options": list(self.quiz["options"]),
                "ends_in": round(max(0.0, self.quiz["ends_at"] - now), 1),
                "duration": self.quiz.get("duration", QUIZ_SECONDS),
                "countdown_show": QUIZ_COUNTDOWN_SHOW_SECONDS}

    def oogiri_view(self, now):
        """サイト表示用の大喜利（受付中だけ）。"""
        if not self.oogiri or now >= self.oogiri["ends_at"]:
            return None
        view = {"prompt": self.oogiri["prompt"],
                "ends_in": round(max(0.0, self.oogiri["ends_at"] - now), 1),
                "duration": self.oogiri.get("duration", OOGIRI_SECONDS),
                "answered": len(self.oogiri["answers"]),
                "total": len(self.oogiri.get("participants") or set())}
        if self.oogiri.get("prompt_chat"):
            view["prompt_chat"] = self.oogiri["prompt_chat"]
        return view

    # ---- 大喜利（回答の受付と、終わったあとの回答の一覧） ----
    def start_oogiri(self, now, items, duration=OOGIRI_SECONDS, participants=None):
        self.ensure_event_free("oogiri", now)
        if self.oogiri and now < self.oogiri["ends_at"]:
            raise StageError("今の大喜利が終わるまで待ってくださいね〜")
        if not items:
            raise StageError("大喜利のお題（oogiri.txt）が見つかりませんでした〜")
        self.oogiri = {"prompt": random.choice(items),
                       "event_id": self._next_event_id("oogiri", now),
                       "ends_at": now + duration,
                       "duration": duration, "answers": {},
                       "participants": set(participants) if participants is not None
                       else self.participants(now),
                       "prompt_chat": None}
        return self.oogiri

    def submit_oogiri(self, user_key, name, text, now):
        """回答を受け付ける。1人1回答で、答え直しはできない。受け付けたら True。"""
        if not self.oogiri or now >= self.oogiri["ends_at"]:
            return False
        if str(user_key) in self.oogiri["answers"]:
            return False
        text = _clean(text, 80)
        if not text:
            return False
        self.oogiri["answers"][str(user_key)] = {"name": _clean(name, 12) or "参加者", "text": text}
        self.oogiri.setdefault("participants", set()).add(str(user_key))
        return True

    def oogiri_all_answered(self, now):
        """舞台にいる全員が回答済みか。参加者が分からないときは False（時間切れで終わる）。"""
        if not self.oogiri or now >= self.oogiri["ends_at"]:
            return False
        people = self.oogiri.get("participants") or set()
        return bool(people) and people <= set(self.oogiri["answers"])

    def end_oogiri(self):
        oogiri, self.oogiri = self.oogiri, None
        return oogiri

    # ---- 投票（サイトと同期チャンネルで共有。1人1票、入れ直し可） ----
    def start_poll(self, now, question, options, duration=60):
        self.ensure_event_free("poll", now)
        if getattr(self, "poll", None) and now < self.poll["ends_at"]:
            raise StageError("今の投票が終わるまで待ってくださいね〜")
        options = [_clean(o, 40) for o in options if _clean(o, 40)]
        if not _clean(question, 80) or not 2 <= len(options) <= 6:
            raise StageError("投票は「!投票 質問：選択肢1/選択肢2」の形で送ってくださいね〜")
        self.poll = {"q": _clean(question, 80), "options": options,
                     "event_id": self._next_event_id("poll", now),
                     "ends_at": now + duration, "votes": {}, "names": {}}
        return self.poll

    def vote_poll(self, user_key, index, now, name=None):
        """票を受け付ける。受付中なら集計を返し、そうでなければ None。"""
        poll = getattr(self, "poll", None)
        if not poll or now >= poll["ends_at"] or not 0 <= index < len(poll["options"]):
            return None
        poll["votes"][str(user_key)] = index
        if name:
            poll.setdefault("names", {})[str(user_key)] = _clean(name, 12) or "参加者"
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
