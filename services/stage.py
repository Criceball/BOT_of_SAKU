"""サイト（β版）と Discord 同期チャンネルで共有する「舞台」の状態。

入室挨拶・リアクション・狂気ゲージ・投票・クイズ・大喜利・疑似スパチャの
状態だけを持つ。Discord や HTTP のことは知らないので、単体でテストできる。
時刻は呼び出し側が渡す（time.time() の値）。状態はメモリ内だけに置き、
再起動するとリセットされる（既存のβ版の会話と同じ扱い）。
"""

import random

# リアクションの種類: キー → (絵文字, 表示名, 狂気ゲージへの加算)
REACTIONS = {
    "clap": ("👏", "拍手", 4),
    "fire": ("🔥", "熱い", 6),
    "laugh": ("😂", "笑い", 5),
    "heart": ("❤️", "ハート", 3),
    "zap": ("⚡", "ビリビリ", 10),
}
EMOJI_TO_REACTION = {emoji: key for key, (emoji, _label, _pts) in REACTIONS.items()}
# Discord のリアクションは絵文字の表記が少し違うことがある（異体字セレクタの有無）
EMOJI_TO_REACTION["❤"] = "heart"

GAUGE_MAX = 100
GAUGE_DECAY_PER_SECOND = 0.5   # 何もないと少しずつ下がる
GAUGE_AFTER_FULL = 30          # 満タンで狂ったあとは、ここまで下がる
GREETING_COOLDOWN_SECONDS = 30 * 60   # 同じ人への入室挨拶は30分に1回まで
REACTION_COOLDOWN_SECONDS = 2         # 同じ人の同じリアクションは2秒に1回まで
SUPERCHAT_COOLDOWN_SECONDS = 30       # 疑似スパチャは1人30秒に1回まで
SUPERCHAT_MIN = 100
SUPERCHAT_MAX = 10000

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
    {"q": "「脆弱性」の読み方はどれ？",
     "options": ["きじゃくせい", "ぜいじゃくせい", "もろじゃくせい", "じゃくぜいせい"], "answer": 1,
     "why": "ぜいじゃくせい、ですよ〜。はい！？"},
    {"q": "コンピューターの頭脳にあたる部品は？",
     "options": ["HDD", "メモリ", "CPU", "電源"], "answer": 2,
     "why": "計算をするのはCPUですね〜"},
    {"q": "Pythonで画面に文字を表示する関数は？",
     "options": ["echo", "print", "show", "display"], "answer": 1,
     "why": "print() ですよ〜"},
    {"q": "Wi-Fiのパスワードを推測されにくくするには？",
     "options": ["誕生日を使う", "長くてランダムにする", "123456にする", "名前を使う"], "answer": 1,
     "why": "長くてランダムなものが安全ですよ〜"},
    {"q": "ファイルの拡張子「.png」は何のファイル？",
     "options": ["音声", "画像", "動画", "文書"], "answer": 1,
     "why": "PNGは画像の形式ですね〜"},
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


class Stage:
    def __init__(self):
        self.gauge = 0.0
        self.gauge_at = 0.0
        self.seen = {}             # 名前 → 最後に挨拶した時刻
        self.reaction_last = {}    # (利用者, 種類) → 時刻
        self.superchat_last = {}   # 利用者 → 時刻
        self.vote = None
        self.quiz = None
        self.oogiri = None
        self.scores = {}           # 名前 → 点（クイズ・大喜利）
        self._quiz_order = []
        self._oogiri_order = []

    # ---- 狂気ゲージ ----
    def _decay(self, now):
        if self.gauge_at and now > self.gauge_at:
            self.gauge = max(0.0, self.gauge - (now - self.gauge_at) * GAUGE_DECAY_PER_SECOND)
        self.gauge_at = now

    def gauge_value(self, now):
        self._decay(now)
        return int(round(self.gauge))

    def add_gauge(self, points, now):
        """ゲージを増やす。(今の値, 満タンになったか) を返す。満タンなら少し下げる。"""
        self._decay(now)
        self.gauge = min(float(GAUGE_MAX), self.gauge + points)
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
        # 記録が増えすぎないように、古いものは捨てる
        if len(self.seen) > 200:
            for old in [k for k, v in self.seen.items() if now - v >= GREETING_COOLDOWN_SECONDS]:
                del self.seen[old]
        return f"はい！はい！{name}さん、いらっしゃいですよ〜。ゆっくりしていってくださいね〜。"

    # ---- リアクション ----
    def react(self, user_key, name, reaction, now):
        if reaction not in REACTIONS:
            raise StageError("そのリアクションはありませんよ〜")
        key = (str(user_key), reaction)
        last = self.reaction_last.get(key)
        if last is not None and now - last < REACTION_COOLDOWN_SECONDS:
            raise StageError("少し待ってくださいね〜")
        self.reaction_last[key] = now
        if len(self.reaction_last) > 500:
            for old in [k for k, v in self.reaction_last.items() if now - v > 60]:
                del self.reaction_last[old]
        emoji, label, points = REACTIONS[reaction]
        gauge, full = self.add_gauge(points, now)
        return {"reaction": reaction, "emoji": emoji, "label": label,
                "name": _clean(name, 12) or "参加者", "gauge": gauge, "full": full}

    # ---- 疑似スパチャ（実際の決済はしない） ----
    def superchat(self, user_key, name, amount, message, now):
        try:
            amount = int(amount)
        except (TypeError, ValueError):
            raise StageError("金額は数字で入れてくださいね〜")
        if not SUPERCHAT_MIN <= amount <= SUPERCHAT_MAX:
            raise StageError(f"疑似スパチャは{SUPERCHAT_MIN}〜{SUPERCHAT_MAX}円分までですよ〜")
        message = _clean(message, 100)
        if not message:
            raise StageError("応援メッセージを入れてくださいね〜")
        last = self.superchat_last.get(str(user_key))
        if last is not None and now - last < SUPERCHAT_COOLDOWN_SECONDS:
            wait = int(SUPERCHAT_COOLDOWN_SECONDS - (now - last)) + 1
            raise StageError(f"疑似スパチャはあと{wait}秒待ってくださいね〜")
        self.superchat_last[str(user_key)] = now
        tier = "gold" if amount >= 5000 else "pink" if amount >= 1000 else "blue"
        gauge, full = self.add_gauge(min(30, amount // 100), now)
        return {"name": _clean(name, 12) or "参加者", "amount": amount, "message": message,
                "tier": tier, "gauge": gauge, "full": full}

    # ---- 投票 ----
    def start_vote(self, title, options, starter, now, duration=60):
        if self.vote and not self.vote["closed"] and now < self.vote["ends_at"]:
            raise StageError("今の投票が終わるまで待ってくださいね〜")
        options = [_clean(o, 20) for o in options if _clean(o, 20)]
        if not 2 <= len(options) <= 4 or len(set(options)) != len(options):
            raise StageError("選択肢は、重ならないものを2〜4個入れてくださいね〜")
        self.vote = {"title": _clean(title, 60) or "次に何をしますか？", "options": options,
                     "votes": {}, "starter": _clean(starter, 12), "ends_at": now + duration,
                     "closed": False, "result": None}
        return self.vote_snapshot(now)

    def cast_vote(self, user_key, index, now):
        if not self.vote or self.vote["closed"] or now >= self.vote["ends_at"]:
            raise StageError("今は投票を受け付けていませんよ〜")
        if not isinstance(index, int) or not 0 <= index < len(self.vote["options"]):
            raise StageError("選択肢の番号が違いますよ〜")
        self.vote["votes"][str(user_key)] = index   # 入れ直しで変更できる
        return self.vote_snapshot(now)

    def vote_snapshot(self, now):
        if not self.vote:
            return None
        counts = [0] * len(self.vote["options"])
        for idx in self.vote["votes"].values():
            counts[idx] += 1
        return {"title": self.vote["title"], "options": self.vote["options"], "counts": counts,
                "total": sum(counts), "ends_in": max(0, int(self.vote["ends_at"] - now)),
                "closed": self.vote["closed"], "result": self.vote["result"]}

    def _close_vote(self, now):
        vote = self.vote
        vote["closed"] = True
        snap = self.vote_snapshot(now)
        top = max(snap["counts"]) if snap["counts"] else 0
        winners = [vote["options"][i] for i, c in enumerate(snap["counts"]) if c == top and top > 0]
        vote["result"] = {"winners": winners, "counts": snap["counts"], "total": snap["total"]}
        gauge, full = self.add_gauge(5, now) if winners else (self.gauge_value(now), False)
        if winners:
            text = f"投票の結果は「{'」と「'.join(winners)}」ですよ〜（{top}票）。"
        else:
            text = "投票は、誰も入れないまま終わりましたね〜。"
        return {"kind": "vote_result", "text": text,
                "meta": {"winners": winners, "counts": snap["counts"], "gauge": gauge, "full": full}}

    # ---- クイズ ----
    def start_quiz(self, starter, now, duration=60):
        if self.quiz and not self.quiz["closed"] and now < self.quiz["ends_at"]:
            raise StageError("今のクイズが終わるまで待ってくださいね〜")
        if not self._quiz_order:
            self._quiz_order = list(range(len(QUIZ_QUESTIONS)))
            random.shuffle(self._quiz_order)
        item = QUIZ_QUESTIONS[self._quiz_order.pop()]
        self.quiz = {**item, "starter": _clean(starter, 12), "ends_at": now + duration,
                     "answered": {}, "winner": None, "closed": False}
        return self.quiz_snapshot(now)

    def answer_quiz(self, user_key, name, index, now):
        if not self.quiz or self.quiz["closed"] or now >= self.quiz["ends_at"]:
            raise StageError("今はクイズを受け付けていませんよ〜")
        if not isinstance(index, int) or not 0 <= index < len(self.quiz["options"]):
            raise StageError("選択肢の番号が違いますよ〜")
        user_key = str(user_key)
        if user_key in self.quiz["answered"]:
            raise StageError("もう答えていますよ〜")
        self.quiz["answered"][user_key] = index
        correct = index == self.quiz["answer"]
        result = {"correct": correct, "name": _clean(name, 12) or "参加者", "closed": False}
        if correct:
            self.quiz["closed"] = True
            self.quiz["winner"] = result["name"]
            self.scores[result["name"]] = self.scores.get(result["name"], 0) + 10
            gauge, full = self.add_gauge(10, now)
            result.update({"closed": True, "answer": self.quiz["answer"], "why": self.quiz["why"],
                           "gauge": gauge, "full": full})
        return result

    def quiz_snapshot(self, now):
        if not self.quiz:
            return None
        snap = {"q": self.quiz["q"], "options": self.quiz["options"],
                "ends_in": max(0, int(self.quiz["ends_at"] - now)),
                "closed": self.quiz["closed"], "winner": self.quiz["winner"],
                "answered": len(self.quiz["answered"])}
        if self.quiz["closed"]:
            snap["answer"] = self.quiz["answer"]
            snap["why"] = self.quiz["why"]
        return snap

    def _close_quiz(self, now):
        self.quiz["closed"] = True
        answer = self.quiz["options"][self.quiz["answer"]]
        return {"kind": "quiz_result",
                "text": f"時間切れですよ〜。正解は「{answer}」でした。{self.quiz['why']}",
                "meta": {"answer": self.quiz["answer"], "winner": None}}

    # ---- 大喜利 ----
    def start_oogiri(self, starter, now, duration=120, vote_duration=30):
        if self.oogiri and self.oogiri["phase"] != "done" and now < self.oogiri["ends_at"]:
            raise StageError("今の大喜利が終わるまで待ってくださいね〜")
        if not self._oogiri_order:
            self._oogiri_order = list(range(len(OOGIRI_PROMPTS)))
            random.shuffle(self._oogiri_order)
        self.oogiri = {"prompt": OOGIRI_PROMPTS[self._oogiri_order.pop()],
                       "starter": _clean(starter, 12), "phase": "collect",
                       "ends_at": now + duration, "vote_duration": vote_duration,
                       "answers": {}, "order": [], "likes": {}, "result": None}
        return self.oogiri_snapshot(now)

    def submit_oogiri(self, user_key, name, text, now):
        if not self.oogiri or self.oogiri["phase"] != "collect" or now >= self.oogiri["ends_at"]:
            raise StageError("今は大喜利の回答を受け付けていませんよ〜")
        text = _clean(text, 80)
        if not text:
            raise StageError("回答を入れてくださいね〜")
        user_key = str(user_key)
        if user_key not in self.oogiri["answers"]:
            if len(self.oogiri["order"]) >= 20:
                raise StageError("回答が集まりすぎましたよ〜")
            self.oogiri["order"].append(user_key)
        self.oogiri["answers"][user_key] = {"name": _clean(name, 12) or "参加者", "text": text}
        return self.oogiri_snapshot(now)

    def like_oogiri(self, user_key, index, now):
        if not self.oogiri or self.oogiri["phase"] != "voting" or now >= self.oogiri["ends_at"]:
            raise StageError("今は大喜利の投票を受け付けていませんよ〜")
        if not isinstance(index, int) or not 0 <= index < len(self.oogiri["order"]):
            raise StageError("回答の番号が違いますよ〜")
        self.oogiri["likes"][str(user_key)] = self.oogiri["order"][index]
        return self.oogiri_snapshot(now)

    def oogiri_snapshot(self, now):
        if not self.oogiri:
            return None
        likes = [0] * len(self.oogiri["order"])
        for target in self.oogiri["likes"].values():
            if target in self.oogiri["order"]:
                likes[self.oogiri["order"].index(target)] += 1
        return {"prompt": self.oogiri["prompt"], "phase": self.oogiri["phase"],
                "ends_in": max(0, int(self.oogiri["ends_at"] - now)),
                "answers": [{**self.oogiri["answers"][k], "likes": likes[i]}
                            for i, k in enumerate(self.oogiri["order"])],
                "result": self.oogiri["result"]}

    def _oogiri_to_voting(self, now):
        self.oogiri["phase"] = "voting"
        self.oogiri["ends_at"] = now + self.oogiri["vote_duration"]
        return {"kind": "oogiri_voting",
                "text": "大喜利の回答がそろいましたよ〜。気に入った回答に投票してくださいね〜。",
                "meta": {"answers": self.oogiri_snapshot(now)["answers"]}}

    def _close_oogiri(self, now):
        self.oogiri["phase"] = "done"
        snap = self.oogiri_snapshot(now)
        if not snap["answers"]:
            self.oogiri["result"] = {"winner": None}
            return {"kind": "oogiri_result", "text": "大喜利は、回答がないまま終わりましたね〜。",
                    "meta": {"winner": None}}
        best = max(range(len(snap["answers"])), key=lambda i: snap["answers"][i]["likes"])
        winner = snap["answers"][best]
        self.oogiri["result"] = {"winner": winner}
        self.scores[winner["name"]] = self.scores.get(winner["name"], 0) + 10
        gauge, full = self.add_gauge(10, now)
        return {"kind": "oogiri_result",
                "text": f"大喜利の優勝は{winner['name']}さんですよ〜。「{winner['text']}」いけるね！",
                "meta": {"winner": winner, "gauge": gauge, "full": full}}

    def finish_oogiri_collect(self, now):
        """回答の受付を早めに締め切って、投票に移る（回答が無ければ終了）。"""
        if not self.oogiri or self.oogiri["phase"] != "collect":
            raise StageError("今は大喜利の回答を受け付けていませんよ〜")
        if len(self.oogiri["order"]) < 2:
            return self._close_oogiri(now)
        return self._oogiri_to_voting(now)

    # ---- 時間切れの処理と全体の様子 ----
    def tick(self, now):
        """時間切れになったものを進め、起きた出来事の一覧を返す。"""
        events = []
        if self.vote and not self.vote["closed"] and now >= self.vote["ends_at"]:
            events.append(self._close_vote(now))
        if self.quiz and not self.quiz["closed"] and now >= self.quiz["ends_at"]:
            events.append(self._close_quiz(now))
        if self.oogiri and self.oogiri["phase"] != "done" and now >= self.oogiri["ends_at"]:
            if self.oogiri["phase"] == "collect" and len(self.oogiri["order"]) >= 2:
                events.append(self._oogiri_to_voting(now))
            else:
                events.append(self._close_oogiri(now))
        return events

    def snapshot(self, now):
        top = sorted(self.scores.items(), key=lambda kv: -kv[1])[:5]
        return {"gauge": self.gauge_value(now),
                "vote": self.vote_snapshot(now),
                "quiz": self.quiz_snapshot(now),
                "oogiri": self.oogiri_snapshot(now),
                "scores": [{"name": name, "points": points} for name, points in top]}
