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

CHAT_LOG_LIMIT = 120          # サイトに残す直近メッセージ数
NAME_LIMIT = 32              # 表示名の上限（Discord の表示名に合わせる）
TEXT_LIMIT = 500             # Web 投稿の本文上限（AI 会話の上限とは別に、投稿自体の上限）

# Webhook のユーザー名に使えない名前（Discord の制限）。当たったら後ろに印を付ける
_RESERVED_NAMES = {"discord", "clyde", "everyone", "here"}
_AVATAR_RE = re.compile(r"^https://cdn\.discordapp\.com/(?:avatars|embed/avatars|guilds/\d+/users/\d+/avatars)/[\w./-]+(?:\?size=\d+)?$")


def clean_name(name, fallback="参加者"):
    """表示名を整える。改行・制御文字・メンション記号を除き、長さを切る。"""
    text = re.sub(r"[\x00-\x1f\x7f@#`]", "", str(name or "")).strip()
    return text[:NAME_LIMIT] or fallback


def guild_display_name(nick=None, display_name=None, global_name=None, username=None):
    """サーバーでの名前を優先する（ニックネーム → サーバー表示名 → 全体名）。"""
    for value in (nick, display_name, global_name, username):
        if str(value or "").strip():
            return clean_name(value)
    return "参加者"


def top_role_color(roles):
    """役職一覧から、一番上にある色付き役職の色を #rrggbb で返す。

    roles は discord.py の Role でも {"position":…, "color":…} でもよい。
    色は Colour オブジェクト・int・"#rrggbb" のどれでも受ける。
    """
    best = None
    for role in roles or []:
        if isinstance(role, dict):
            position = role.get("position", 0)
            colour = role.get("color", role.get("colour"))
        else:
            position = getattr(role, "position", 0)
            colour = getattr(role, "color", getattr(role, "colour", None))
        if isinstance(colour, str):
            value = safe_color(colour)
            numeric = int(value[1:], 16) if value else 0
        else:
            numeric = getattr(colour, "value", colour) or 0
            try:
                numeric = int(numeric)
            except (TypeError, ValueError):
                numeric = 0
            value = f"#{numeric:06x}" if numeric else None
        if not value:
            continue
        try:
            position = int(position or 0)
        except (TypeError, ValueError):
            position = 0
        if best is None or position > best[0]:
            best = (position, value)
    return best[1] if best else None


def guild_avatar_url(guild_id, user_id, avatar_hash):
    """サーバー専用アイコンの CDN URL。無ければ None。"""
    if not (str(guild_id).isdigit() and str(user_id).isdigit() and avatar_hash):
        return None
    ext = "gif" if str(avatar_hash).startswith("a_") else "png"
    return (f"https://cdn.discordapp.com/guilds/{guild_id}/users/{user_id}"
            f"/avatars/{avatar_hash}.{ext}?size=128")


def merge_identity(base, resolved):
    """ログイン情報に、サーバーでの名前・色・アイコンを上書きする。"""
    out = dict(base or {})
    if isinstance(resolved, dict):
        if str(resolved.get("name") or "").strip():
            out["name"] = clean_name(resolved["name"])
        avatar = safe_avatar_url(resolved.get("avatar"))
        if avatar:
            out["avatar"] = avatar
        color = safe_color(resolved.get("color"))
        if color:
            out["color"] = color
    out["name"] = clean_name(out.get("name"))
    out["avatar"] = safe_avatar_url(out.get("avatar"))
    out["color"] = safe_color(out.get("color"))
    return out


def clean_text(text, limit=TEXT_LIMIT):
    return str(text or "").strip()[:limit]


_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


def safe_color(color):
    """Discord の役職色（#rrggbb）だけを通す。それ以外は None。"""
    c = str(color or "")
    return c if _COLOR_RE.match(c) else None


# ---- ニコニコ風コメントコマンド ----
# ニコニコではコマンド欄と本文が分かれているが、Discord / アプリの入力欄は
# 1つしかないので、先頭の [red big ue] の形で受ける。コマンド付きは
# 「-」「#」と同じく櫻井は返事せず、チャットと弾幕に出すだけにする
# （色付きコメントのたびに AI が返事して回数を食わないように）。
# 同じ種類のコマンドが複数あれば、ニコニコと同じく左にあるものを優先する。
NICO_COLORS = {
    "white": "#FFFFFF", "red": "#FF0000", "pink": "#FF8080",
    "orange": "#FFC000", "yellow": "#FFFF00", "green": "#00FF00",
    "cyan": "#00FFFF", "blue": "#0000FF", "purple": "#C000FF",
    "black": "#000000",
    # プレミアム色
    "white2": "#CCCC99", "red2": "#CC0033", "pink2": "#FF33CC",
    "orange2": "#FF6600", "yellow2": "#999900", "green2": "#00CC66",
    "cyan2": "#00CCCC", "blue2": "#3399FF", "purple2": "#6633CC",
    "black2": "#666666",
    # プレミアム色の別名（ニコニコではどちらでも同じ色）
    "niconicowhite": "#CCCC99", "truered": "#CC0033",
    "passionorange": "#FF6600", "madyellow": "#999900",
    "elementalgreen": "#00CC66", "marineblue": "#3399FF",
    "nobleviolet": "#6633CC",
}
NICO_SIZES = ("small", "medium", "big")
NICO_POSITIONS = ("ue", "shita", "naka")
NICO_TEXT_LIMIT = 75        # ニコニコの動画コメントと同じ上限（弾幕に出す分）
_NICO_COMMAND_RE = re.compile(r"^\[([^\[\]\n]{1,80})\]\s*(.+)$", re.S)


def parse_nico_comment(text):
    """「[red big ue] 本文」を弾幕用に分解する。コマンドでなければ None。

    戻り値は {"text", "color", "size", "position"}。色・大きさ・位置は
    省略時の既定（白・medium・naka）を入れて返す。知らない言葉が混ざった
    角括弧は通常の発言として扱い、本文を勝手に削らない。
    """
    m = _NICO_COMMAND_RE.match(str(text or "").strip())
    if not m:
        return None
    body = m.group(2).strip()
    if not body:
        return None
    color = size = position = None
    for token in m.group(1).replace("　", " ").split():
        word = token.lower()
        if word in NICO_COLORS or _COLOR_RE.match(word):
            if color is None:   # 同種は左優先
                color = NICO_COLORS.get(word, word.upper())
        elif word in NICO_SIZES:
            if size is None:
                size = word
        elif word in NICO_POSITIONS:
            if position is None:
                position = word
        else:
            return None
    if color is None and size is None and position is None:
        return None
    return {
        "text": body[:NICO_TEXT_LIMIT],
        "color": color or NICO_COLORS["white"],
        "size": size or "medium",
        "position": position or "naka",
    }


def is_silent(text):
    """「-」（独り言）・「#」（見出し）・ニコニコ風コマンドで始まる発言は、
    AI は返事せず、チャットとコメントに出すだけ。"""
    return (str(text or "").strip().startswith(("-", "－", "#", "＃"))
            or parse_nico_comment(text) is not None)


def strip_dash(text):
    """「-」で始まる独り言は、先頭の「-」を外して出す。「#」はコメントの大きさに使うので残す。"""
    return re.sub(r"^[-－]\s*", "", str(text or "").strip())


def silent_display_text(text):
    """無反応投稿（「-」独り言・「#」見出し）の表示用本文。

    「-」は取り外した形でコメント・アプリのチャット・Discordへ出す。
    「#」は見出しの大きさに使うので残す。どちらでもなければ None。
    アプリ側でもDiscord側でも同じ扱いにそろえる。
    """
    if not is_silent(text):
        return None
    return strip_dash(text)


def safe_avatar_url(url):
    """アイコン URL は Discord の CDN のものだけ通す（任意URLの読み込みを防ぐ）。

    表示は 39px 程度なので、大きい画像を取りに行かないよう size=64 にそろえる
    （履歴80件ぶんのアイコン読み込みが重さにつながるため）。
    """
    url = str(url or "").strip()
    if not _AVATAR_RE.match(url):
        return None
    return re.sub(r"\?size=\d+$", "", url) + "?size=64"


def format_bot_post(name, text):
    """bot 経由で同期チャンネルへ書く形。名前は表示名だけを使い、本文と混ざらないようにする。"""
    return f"{clean_name(name)}：{clean_text(text)}"


def webhook_payload(name, text, avatar_url=None, color=None, silent=True):
    """Webhook 投稿のペイロード。メンションは一切飛ばさない。

    Discord の Webhook はサーバーのメンバーではないので、表示名に
    役職色を付ける仕様がない（username / avatar_url の上書きだけ）。
    名前の色は諦め、通常投稿にする（color は互換のため受けるだけ）。
    silent はメッセージ単位で全員共通。アクティビティを開いている人が
    いるときだけ True にして、それ以外は通常どおり通知する。
    """
    username = clean_name(name)
    if username.lower() in _RESERVED_NAMES:
        username = f"{username}（Web）"
    payload = {
        "username": username[:80],
        "content": clean_text(text, 2000),
        "allowed_mentions": {"parse": []},
    }
    if silent:
        payload["flags"] = 4096   # SUPPRESS_NOTIFICATIONS: 通知を出さない
    avatar = safe_avatar_url(avatar_url)
    if avatar:
        payload["avatar_url"] = avatar
    return payload


def embed_text(embeds):
    """埋め込みの description を本文として読む（過去の色バー付き投稿の履歴再現用）。"""
    for embed in embeds or []:
        description = getattr(embed, "description", None)
        if description is None and isinstance(embed, dict):
            description = embed.get("description")
        if str(description or "").strip():
            return str(description).strip()
    return ""


class AnnounceCoalescer:
    """櫻井の Discord 投稿を、意味の切れ目で区切って順番に出すための判定。

    Discord は同じ作者の連続メッセージ（目安として7分以内）を1つの
    ヘッダーにまとめて表示する。別メッセージにするだけでは見た目は
    区切れないため、各区切りには返信先（reply_to_id）を持たせられる。

    separate=True の発言は単独の区切りにする。separate=False の断片は
    直前の区切りにくっつくが、断片に返信先があり区切りにまだ返信先が
    無ければ、その区切りに返信先を付けるだけで、区切りは分けない。
    同じ文の二重投稿は直近の区切り全体を見て
    dedupe_seconds 以内なら捨てる。時刻は呼び出し側が渡す。
    """

    def __init__(self, dedupe_seconds=15.0):
        self.dedupe_seconds = dedupe_seconds
        self.groups = []        # {"texts": [...], "reply_to_id": ...} の一覧
        self.current = None     # いま溜めている区切り（同じ形）または None
        self.recent = []        # (本文, 時刻) 二重投稿の判定用

    @property
    def pending(self):
        texts = [t for group in self.groups for t in group["texts"]]
        if self.current:
            texts += self.current["texts"]
        return texts

    def _is_duplicate(self, text, now):
        if text in self.pending:
            return True
        return any(text == old and now - at < self.dedupe_seconds
                   for old, at in self.recent)

    @staticmethod
    def _group(text, reply_to_id=None):
        return {"texts": [text],
                "reply_to_id": str(reply_to_id) if str(reply_to_id or "").isdigit() else None}

    def add(self, text, now, separate=False, reply_to_id=None):
        text = str(text or "").strip()
        if not text or self._is_duplicate(text, now):
            return False
        if separate:
            if self.current:
                self.groups.append(self.current)
                self.current = None
            self.groups.append(self._group(text, reply_to_id))
        else:
            if self.current is None:
                self.current = self._group(text, reply_to_id)
            else:
                self.current["texts"].append(text)
                if reply_to_id and not self.current.get("reply_to_id"):
                    self.current["reply_to_id"] = str(reply_to_id)
        return True

    def reserve(self, text, now):
        """直接投稿する経路用：二重でなければ「出した」ことにして True。"""
        text = str(text or "").strip()
        if not text or self._is_duplicate(text, now):
            return False
        self._remember(text, now)
        return True

    def _remember(self, text, now):
        self.recent.append((text, now))
        del self.recent[:-20]

    def flush_segment_items(self, now):
        """溜まっている分を [{"text", "reply_to_id"}] で返し、空にする。"""
        groups = list(self.groups)
        if self.current:
            groups.append(self.current)
        self.groups = []
        self.current = None
        items = []
        for group in groups:
            text = "\n".join(group["texts"])[:2000]
            if text:
                items.append({"text": text,
                              "reply_to_id": group.get("reply_to_id")})
                for part in group["texts"]:
                    self._remember(part, now)
                self._remember(text, now)
        return items

    def requeue_front(self, items):
        """出せなかった区切りを、順番を保って先頭へ戻す。"""
        groups = [self._group(item["text"], item.get("reply_to_id"))
                  for item in items if item.get("text")]
        self.groups = groups + self.groups

    def flush_segments(self, now):
        """互換用：区切りごとの本文だけを返す。"""
        return [item["text"] for item in self.flush_segment_items(now)]

    def flush(self, now):
        segments = self.flush_segments(now)
        return "\n".join(segments)[:2000] if segments else None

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


def clean_reply_to(raw):
    """返信先の引用（名前・本文・ID）を表示用に整える。無ければ None。"""
    if not isinstance(raw, dict):
        return None
    text = clean_text(raw.get("text"), 200)
    if not text:
        return None
    out = {"name": clean_name(raw.get("name")), "text": text}
    if raw.get("id") is not None:
        try:
            out["id"] = int(raw["id"])
        except (TypeError, ValueError):
            pass
    if str(raw.get("discord_id") or "").isdigit():
        out["discord_id"] = str(raw["discord_id"])
    return out


class ChatBuffer:
    """直近メッセージのリングバッファ。id は単調増加し、途中参加者は snapshot を受け取る。"""

    def __init__(self, limit=CHAT_LOG_LIMIT):
        self.limit = limit
        self.entries = deque(maxlen=limit)
        self.next_id = 1

    def add(self, name, text, now, avatar=None, app=False, src="web", color=None,
            discord_id=None, reply_to=None):
        if discord_id is not None:
            for e in self.entries:
                if e.get("discord_id") == str(discord_id):
                    return e
        entry = {
            "id": self.next_id,
            "name": clean_name(name),
            "text": clean_text(text, 1000),
            "avatar": safe_avatar_url(avatar),
            "color": safe_color(color),
            "app": bool(app),
            "src": src,
            "at": int(now),
            "discord_id": str(discord_id) if discord_id is not None else None,
            "reply_to": clean_reply_to(reply_to),
        }
        self.next_id += 1
        self.entries.append(entry)
        return entry

    def load_history(self, raw_entries):
        """Discord の履歴（古い順）を既存分と合わせて時刻順に並べ直す。

        discord_id で重複排除し、「-」始まり（独り言）はリアルタイム表示と
        同じく「-」を外して残し、絵文字ちょうど1文字は入れない。途中参加者の
        スナップショットが履歴→新着の順になるよう id も振り直す
        （クライアント側は discord_id でも重複排除する）。
        戻り値は実際に入った履歴の件数。
        """
        from services.stage import is_emoji_only
        by_key = {}
        for e in self.entries:
            if is_emoji_only(e.get("text", "")):
                continue   # 既に入っている絵文字1文字も履歴表示から外す
            key = ("discord", e["discord_id"]) if e.get("discord_id") else ("local", e["id"])
            by_key[key] = dict(e)
        added = 0
        for raw in raw_entries or []:
            if not isinstance(raw, dict):
                continue
            text = clean_text(strip_dash(raw.get("text")), 1000)
            if not text or is_emoji_only(text):
                continue
            did = str(raw.get("discord_id") or "") or None
            key = ("discord", did) if did else ("hist", raw.get("at"), raw.get("name"), text)
            if key in by_key:
                continue
            by_key[key] = {
                "name": clean_name(raw.get("name")),
                "text": text,
                "avatar": safe_avatar_url(raw.get("avatar")),
                "color": safe_color(raw.get("color")),
                "app": bool(raw.get("app")),
                "src": raw.get("src") or "discord",
                "at": int(raw.get("at") or 0),
                "discord_id": did,
                "reply_to": clean_reply_to(raw.get("reply_to")),
            }
            added += 1
        merged = sorted(by_key.values(), key=lambda e: (e["at"], e.get("discord_id") or ""))
        merged = merged[-self.limit:]
        self.entries = deque(merged, maxlen=self.limit)
        for i, e in enumerate(self.entries, 1):
            e["id"] = i
        self.next_id = len(self.entries) + 1
        return added

    def find(self, entry_id=None, discord_id=None):
        """ID（サイト側）か Discord メッセージIDで1件探す。無ければ None。"""
        for e in self.entries:
            if entry_id is not None and e.get("id") == entry_id:
                return e
            if discord_id and e.get("discord_id") == str(discord_id):
                return e
        return None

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


# ---- Discord サーバーのカスタム絵文字 ----

CUSTOM_EMOJI_RE = re.compile(r"<(a?):(\w{2,32}):(\d{5,25})>")


def custom_emoji_url(emoji_id, animated=False, size=48):
    if not str(emoji_id).isdigit():
        return None
    ext = "gif" if animated else "png"
    return f"https://cdn.discordapp.com/emojis/{emoji_id}.{ext}?size={int(size)}"


def split_custom_emoji(text):
    """本文を [("text", 文字列), ("emoji", {name,id,animated,url,raw})] に分ける。"""
    parts = []
    pos = 0
    for m in CUSTOM_EMOJI_RE.finditer(str(text or "")):
        if m.start() > pos:
            parts.append(("text", str(text)[pos:m.start()]))
        animated = m.group(1) == "a"
        parts.append(("emoji", {
            "name": m.group(2), "id": m.group(3), "animated": animated,
            "url": custom_emoji_url(m.group(3), animated), "raw": m.group(0),
        }))
        pos = m.end()
    if pos < len(str(text or "")):
        parts.append(("text", str(text)[pos:]))
    return parts


def normalize_guild_emojis(raw_list, limit=200):
    """ギルド絵文字一覧をサイト表示用に整える（id・名前が正しいものだけ）。"""
    out, seen = [], set()
    for raw in raw_list or []:
        if not isinstance(raw, dict):
            continue
        eid = str(raw.get("id") or "")
        name = re.sub(r"[^\w]", "", str(raw.get("name") or ""))[:32]
        if not eid.isdigit() or not name or eid in seen:
            continue
        seen.add(eid)
        animated = bool(raw.get("animated"))
        out.append({
            "id": eid, "name": name, "animated": animated,
            "url": custom_emoji_url(eid, animated, 64),
            "code": f"<{'a' if animated else ''}:{name}:{eid}>",
        })
        if len(out) >= limit:
            break
    return out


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
