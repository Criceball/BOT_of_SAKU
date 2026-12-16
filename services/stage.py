"""舞台（Discord の同期チャンネルとサイトのβ版で共有する状態）。

狂気ゲージ・入室挨拶・リアクション・疑似スパチャ・クイズ・大喜利の状態を持つ。
Discord や HTTP のことは知らないので単体でテストできる。時刻は呼び出し側が渡す。
状態はメモリ内だけ（再起動でリセット）。
"""

import random

# Discord の絵文字（メッセージへのリアクション・絵文字だけの発言）: 絵文字 → (種類, 狂気ゲージへの加算)
REACTIONS = {"👏": ("clap", 4), "🔥": ("fire", 6), "😂": ("laugh", 5), "❤️": ("heart", 3), "⚡": ("zap", 10)}
REACTIONS_BY_EMOJI = {**REACTIONS, "❤": REACTIONS["❤️"]}   # 異体字セレクタの有無の両方を受け付ける

GAUGE_MAX = 100
GAUGE_AFTER_FULL = 30          # 満タンで狂ったあとは、ここまで下がる
GAUGE_ROUGH_AT = 80            # これを超えると口調が荒くなる
GAUGE_IDLE_SECONDS = 60        # 何も変化がなくなってから、この秒数たつと減り始める
GAUGE_DECAY_STEP = 4           # 減る量（%）
GAUGE_DECAY_EVERY = 10         # この秒数ごとに GAUGE_DECAY_STEP ずつ減る

GREETING_COOLDOWN_SECONDS = 30 * 60
REACTION_COOLDOWN_SECONDS = 2
SUPERCHAT_COOLDOWN_SECONDS = 30
SUPERCHAT_MAX = 50000

QUIZ_QUESTIONS = [
    {"q": "Pythonで、リストの末尾に要素を追加するメソッドはどれ？",
     "options": ["append", "push", "add_last", "insert_end"], "answer": 0,
     "why": "list.append() で末尾に追加できますよ〜"},
    {"q": "HTTPで「ページが見つからない」を表すステータスコードは？",
     "options": ["200", "301", "404", "500"], "answer": 2,
     "why": "404 Not Found ですね〜"},
    {"q": "2進数の 1010 は、10進数でいくつ？",
     "options": ["8", "10", "12", "16"], "answer": 1,
     "why": "8+2で10ですよ〜"},
    {"q": "パスワードをそのまま保存せず、変換して保存する仕組みを何という？",
     "options": ["圧縮", "ハッシュ化", "暗号化の鍵", "バックアップ"], "answer": 1,
     "why": "ハッシュ化して、元のパスワードは保存しないのが安全ですよ〜"},
    {"q": "Gitで、今の変更を記録する操作はどれ？",
     "options": ["clone", "commit", "branch", "merge"], "answer": 1,
     "why": "commit で記録しますね〜"},
    {"q": "1バイトは何ビット？",
     "options": ["4ビット", "8ビット", "16ビット", "100ビット"], "answer": 1,
     "why": "1バイトは8ビットですよ〜"},
    {"q": "ウェブサイトの見た目（色や配置）を決める言語は？",
     "options": ["HTML", "CSS", "SQL", "Python"], "answer": 1,
     "why": "見た目はCSS、骨組みはHTMLですね〜"},
    {"q": "コンピューターの頭脳にあたる部品は？",
     "options": ["HDD", "メモリ", "CPU", "電源"], "answer": 2,
     "why": "計算をするのはCPUですね〜"},
    {"q": "Pythonで画面に文字を表示する関数は？",
     "options": ["echo", "print", "show", "display"], "answer": 1,
     "why": "print() ですよ〜"},
    {"q": "Wi-Fiのパスワードを推測されにくくするには？",
     "options": ["誕生日を使う", "長くてランダムにする", "123456にする", "名前を使う"], "answer": 1,
     "why": "長くてランダムなものが安全ですよ〜"},
]

OOGIRI_PROMPTS = [
    "櫻井先生が絶対に言わない一言とは？",
    "コンピューター班の部室に、なぜか置いてある物とは？",
    "新しいプログラミング言語の名前と、その特徴とは？",
    "櫻井先生のスマホの待ち受け画面は、どんな画像？",
    "文化祭で大行列ができた、櫻井先生の出し物とは？",
    "AIが「もうあなたとは話したくない」と言った理由とは？",
    "とんぼ祭の新しい名物とは？",
    "狂気モードの櫻井先生を止める、意外な方法とは？",
]


class StageError(ValueError):
    """そのまま利用者に見せてよいエラー。"""


def _clean(text, limit):
    return str(text or "").strip()[:limit]


def superchat_tier(amount: int) -> str:
    """YouTube のスーパーチャットに近い色の段階（サイトの色と対応）。"""
    for limit, tier in ((200, "blue"), (500, "cyan"), (1000, "green"), (2000, "yellow"),
                        (5000, "orange"), (20000, "magenta")):
        if amount < limit:
            return tier
    return "red"


class Stage:
    def __init__(self):
        self.gauge = 0.0
        self.gauge_at = 0.0       # 最後に計算した時刻
        self.changed_at = 0.0     # 最後に変化があった時刻
        self.seen = {}            # 名前 → 最後に挨拶した時刻
        self.reaction_last = {}   # (利用者, 種類) → 時刻
        self.superchat_last = {}  # 利用者 → 時刻
        self.quiz = None          # 出題中のクイズ（bot が時間を見る）
        self.oogiri = None        # 受付中の大喜利

    # ---- 狂気ゲージ ----
    def _decay(self, now):
        start = max(self.gauge_at, self.changed_at + GAUGE_IDLE_SECONDS)
        if self.gauge > 0 and now > start:
            steps = (now - start) / GAUGE_DECAY_EVERY
            self.gauge = max(0.0, self.gauge - steps * GAUGE_DECAY_STEP)
        self.gauge_at = now

    def gauge_value(self, now):
        self._decay(now)
        return int(round(self.gauge))

    def rough(self, now):
        return self.gauge_value(now) > GAUGE_ROUGH_AT

    def add_gauge(self, points, now):
        """ゲージを増やす。(今の値, 満タンになったか) を返す。満タンなら、狂ったあとの値まで下げる。"""
        self._decay(now)
        self.gauge = min(float(GAUGE_MAX), self.gauge + points)
        self.changed_at = now
        full = self.gauge >= GAUGE_MAX
        if full:
            self.gauge = float(GAUGE_AFTER_FULL)
        return int(round(self.gauge)), full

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

    # ---- リアクション（絵文字） ----
    def react(self, user_key, name, emoji, now):
        if emoji not in REACTIONS_BY_EMOJI:
            raise StageError("そのリアクションはありませんよ〜")
        kind, points = REACTIONS_BY_EMOJI[emoji]
        key = (str(user_key), kind)
        last = self.reaction_last.get(key)
        if last is not None and now - last < REACTION_COOLDOWN_SECONDS:
            raise StageError("少し待ってくださいね〜")
        self.reaction_last[key] = now
        if len(self.reaction_last) > 500:
            for old in [k for k, v in self.reaction_last.items() if now - v > 60]:
                del self.reaction_last[old]
        gauge, full = self.add_gauge(points, now)
        return {"emoji": emoji, "name": _clean(name, 12) or "参加者", "gauge": gauge, "full": full}

    # ---- 狂って（ゲージを満タンにする） ----
    def crazy_trigger(self, now):
        return self.add_gauge(GAUGE_MAX, now)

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
    def start_quiz(self, now, duration=60):
        if self.quiz and now < self.quiz["ends_at"]:
            raise StageError("今のクイズが終わるまで待ってくださいね〜")
        item = random.choice(QUIZ_QUESTIONS)
        self.quiz = {**item, "ends_at": now + duration, "answers": {}}
        return self.quiz

    def answer_quiz(self, user_key, name, index, now):
        """リアクションの番号（0始まり）を受け付ける。同じ人は最初の答えだけ数える。"""
        if not self.quiz or now >= self.quiz["ends_at"] or not 0 <= index < len(self.quiz["options"]):
            return False
        self.quiz["answers"].setdefault(str(user_key), (_clean(name, 12) or "参加者", index))
        return True

    def end_quiz(self):
        quiz, self.quiz = self.quiz, None
        return quiz

    # ---- 大喜利（回答の受付と、終わったあとの回答の一覧） ----
    def start_oogiri(self, now, duration=120):
        if self.oogiri and now < self.oogiri["ends_at"]:
            raise StageError("今の大喜利が終わるまで待ってくださいね〜")
        self.oogiri = {"prompt": random.choice(OOGIRI_PROMPTS), "ends_at": now + duration, "answers": {}}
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
