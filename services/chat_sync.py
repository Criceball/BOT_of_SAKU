"""サイト（β版）と Discord 同期チャンネルのチャット共有まわりの純粋ロジック。

Discord や HTTP のことは知らないので単体でテストできる。時刻は呼び出し側が渡す。
- 直近メッセージのリングバッファ（途中参加者に渡す）
- 連投対策のレート制限
- Web 投稿の整形（bot 経由投稿・Webhook ペイロード）
- Discord ログイン（OAuth2）のセッション署名
"""

import base64
import hashlib
import hmac
import json
import re
from collections import deque

CHAT_LOG_LIMIT = 80          # サイトに残す直近メッセージ数
NAME_LIMIT = 32              # 表示名の上限（Discord の表示名に合わせる）
TEXT_LIMIT = 500             # Web 投稿の本文上限（AI 会話の上限とは別に、投稿自体の上限）

# Webhook のユーザー名に使えない名前（Discord の制限）。当たったら後ろに印を付ける
_RESERVED_NAMES = {"discord", "clyde", "everyone", "here"}
_AVATAR_RE = re.compile(r"^https://cdn\.discordapp\.com/(?:avatars|embed/avatars)/[\w./-]+(?:\?size=\d+)?$")


def clean_name(name, fallback="参加者"):
    """表示名を整える。改行・制御文字・メンション記号を除き、長さを切る。"""
    text = re.sub(r"[\x00-\x1f\x7f@#`]", "", str(name or "")).strip()
    return text[:NAME_LIMIT] or fallback


def clean_text(text, limit=TEXT_LIMIT):
    return str(text or "").strip()[:limit]


_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


def safe_color(color):
    """Discord の役職色（#rrggbb）だけを通す。それ以外は None。"""
    c = str(color or "")
    return c if _COLOR_RE.match(c) else None


def is_silent(text):
    """「-」（独り言）と「#」（見出し）で始まる発言は、AI は返事せず、チャットとコメントに出すだけ。"""
    return str(text or "").strip().startswith(("-", "－", "#", "＃"))


def strip_dash(text):
    """「-」で始まる独り言は、先頭の「-」を外して出す。「#」はコメントの大きさに使うので残す。"""
    return re.sub(r"^[-－]\s*", "", str(text or "").strip())


def is_private(text):
    """「-」始まりは共有しない（同期チャンネルの既存ルールを Web 投稿にも適用する）。"""
    return str(text or "").strip().startswith(("-", "－"))


def safe_avatar_url(url):
    """アイコン URL は Discord の CDN のものだけ通す（任意URLの読み込みを防ぐ）。"""
    url = str(url or "").strip()
    return url if _AVATAR_RE.match(url) else None


def format_bot_post(name, text):
    """bot 経由で同期チャンネルへ書く形。名前は表示名だけを使い、本文と混ざらないようにする。"""
    return f"{clean_name(name)}：{clean_text(text)}"


def webhook_payload(name, text, avatar_url=None):
    """Webhook 投稿のペイロード。メンションは一切飛ばさない。"""
    username = clean_name(name)
    if username.lower() in _RESERVED_NAMES:
        username = f"{username}（Web）"
    payload = {
        "content": clean_text(text, 2000),
        "username": username[:80],
        "allowed_mentions": {"parse": []},
        "flags": 4096,   # SUPPRESS_NOTIFICATIONS: 通知（プッシュ・デスクトップ）を出さない
    }
    avatar = safe_avatar_url(avatar_url)
    if avatar:
        payload["avatar_url"] = avatar
    return payload


_VOTE_RE = re.compile(r"^[!！]投票[\s　]+(.+)$", re.S)


def parse_vote_command(text):
    """「!投票 質問：選択肢1/選択肢2/...」を (質問, [選択肢]) にする。違えば None。"""
    m = _VOTE_RE.match(str(text or "").strip())
    if not m:
        return None
    body = m.group(1).strip()
    for sep in ("：", ":"):
        if sep in body:
            question, rest = body.split(sep, 1)
            break
    else:
        return None
    options = [o.strip()[:40] for o in re.split(r"[/／]", rest) if o.strip()]
    question = question.strip()[:80]
    if not question or not 2 <= len(options) <= 6:
        return None
    return question, options


class ChatBuffer:
    """直近メッセージのリングバッファ。id は単調増加し、途中参加者は snapshot を受け取る。"""

    def __init__(self, limit=CHAT_LOG_LIMIT):
        self.limit = limit
        self.entries = deque(maxlen=limit)
        self.next_id = 1

    def add(self, name, text, now, avatar=None, app=False, src="web", color=None):
        entry = {
            "id": self.next_id,
            "name": clean_name(name),
            "text": clean_text(text, 1000),
            "avatar": safe_avatar_url(avatar),
            "color": safe_color(color),
            "app": bool(app),
            "src": src,
            "at": int(now),
        }
        self.next_id += 1
        self.entries.append(entry)
        return entry

    @property
    def last_id(self):
        return self.next_id - 1

    def since(self, since_id):
        return [e for e in self.entries if e["id"] > since_id]

    def snapshot(self):
        return list(self.entries)


class RateLimiter:
    """利用者ごとの連投制限。window 秒の間に limit 回まで。"""

    def __init__(self, limit=5, window=10.0):
        self.limit = limit
        self.window = window
        self.hits = {}   # key -> [時刻]

    def allow(self, key, now):
        """通してよければ記録して True。制限に当たったら False（記録しない）。"""
        key = str(key)
        recent = [t for t in self.hits.get(key, []) if now - t < self.window]
        if len(recent) >= self.limit:
            self.hits[key] = recent
            return False
        recent.append(now)
        self.hits[key] = recent
        if len(self.hits) > 1000:   # 古い利用者の記録は捨てる
            for old in [k for k, v in self.hits.items() if not v or now - v[-1] >= self.window]:
                del self.hits[old]
        return True

    def retry_after(self, key, now):
        recent = [t for t in self.hits.get(str(key), []) if now - t < self.window]
        if len(recent) < self.limit:
            return 0
        return max(1, int(self.window - (now - recent[0])) + 1)


# ---- Discord ログインのセッション（署名付きクッキー。中身は表示名とアイコンだけ） ----

def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def sign_session(payload: dict, secret: str, now: float, ttl: float = 7 * 24 * 3600) -> str:
    body = dict(payload)
    body["exp"] = int(now + ttl)
    raw = _b64(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode())
    sig = hmac.new(secret.encode(), raw.encode(), hashlib.sha256).hexdigest()
    return f"{raw}.{sig}"


def verify_session(token, secret, now):
    """署名と期限が合えば中身を返す。合わなければ None。"""
    if not token or not secret or "." not in str(token):
        return None
    raw, sig = str(token).rsplit(".", 1)
    expected = hmac.new(secret.encode(), raw.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        body = json.loads(_unb64(raw))
    except Exception:
        return None
    if not isinstance(body, dict) or int(body.get("exp", 0)) <= now:
        return None
    return body
