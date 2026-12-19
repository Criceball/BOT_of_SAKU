"""ブラウザで話せる画面のサーバー。自分のPCで動かして、Chromeで開いた画面をDiscordで画面共有する。

起動: python web_talk/server.py  →  Chrome で http://127.0.0.1:8000 を開く
"""

import asyncio
import atexit
import gzip
import hashlib
import hmac
import json
from collections import OrderedDict, defaultdict
from dataclasses import dataclass
import logging
import mimetypes
import os
import random
import re
import resource
import secrets
from urllib.parse import urlencode
import sys
import time
from pathlib import Path

import aiohttp
from aiohttp import web
from dotenv import load_dotenv
from fishaudio import AsyncFishAudio, FishAudio
from groq import Groq

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parent
# 性格・安全対策・文字数の上限は、リポジトリの prompts.py を使う
sys.path.insert(0, str(REPO))
from services import bot_drive, chat_sync, code_store, knowledge, link_preview, model_budget, scoin, stage as stage_service, topic as topic_service, usage_store, web_search  # noqa: E402
from services.common import SkipHealthzLog, today_jst  # noqa: E402
from services.model_chain import web_models  # noqa: E402
from prompts import (  # noqa: E402
    MAX_CHAT_CHARS,
    build_system_prompt,
    is_crazy,
    parse_emotions,
    sanitize_reply,
    strip_emotions,
    tts_prefix,
    tts_speed,
    web_persona,
    wrap_user_message,
)

load_dotenv(REPO / ".env")

# Groq のモデルとチェーン（120b → 20b → qwen。上限に達したら次へ）。
# 組み立てと既定値は services/model_chain.py にある（botとの使い分けもそちら）
_models = web_models()
GROQ_MODEL = _models.model
GROQ_WEB_BACKUP_MODEL = _models.backup_model
GROQ_FALLBACK_MODEL = _models.fallback_model
WEB_CHAIN = _models.chain
FISH_MODEL = os.getenv("FISH_MODEL", "s3-pro-free")
FISH_REFERENCE_ID = os.getenv("FISH_REFERENCE_ID", "")
# Render などでは PORT が渡される。自分のPCで試すときは WEB_PORT（既定 8000）
PORT = int(os.getenv("PORT") or os.getenv("WEB_PORT", "8000"))
# 誰でも使えないように、画面とAPIにアクセスキーを必須にする
ACCESS_KEY = os.getenv("WEB_ACCESS_KEY", "")  # 空のときは、画面を無効にする（main.py が判断する）
# アクセスキーが合ったとき、最初に読み込むパッケージ（Google ドライブの共有リンク。zip）
PACKAGE_URL = os.getenv("PACKAGE_URL", "")
# 開発者用のアクセスキー。これで入ると、回数の制限がかからない
DEV_ACCESS_KEY = os.getenv("WEB_DEV_ACCESS_KEY", "")
# サイトの書き込みを同期チャンネルへ出す Webhook（任意。無ければ bot 経由で「名前：本文」と書く）
DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "")
# Discord ログイン（OAuth2、任意）。3つそろったときだけ有効。秘密情報は環境変数のみ
DISCORD_CLIENT_ID = os.getenv("DISCORD_CLIENT_ID", "")
DISCORD_CLIENT_SECRET = os.getenv("DISCORD_CLIENT_SECRET", "")
DISCORD_REDIRECT_URI = os.getenv("DISCORD_REDIRECT_URI", "")
DISCORD_GUILD_ID = os.getenv("DISCORD_GUILD_ID", "")   # 設定すると、そのサーバーのメンバーだけログインできる
OAUTH_STATE_SECRET = os.getenv("DISCORD_OAUTH_STATE_SECRET", "") or DISCORD_CLIENT_SECRET
# 1人（1つのIPアドレス）が1日に話せる回数。開発者用のキーでは制限しない
WEB_DAILY_LIMIT = 30

MAX_REPLY_TOKENS = 2048
HISTORY_LIMIT = 6  # 直近の発言を何件まで覚えるか
TTS_CHAR_LIMIT = 300  # 音声にする文字数の上限

groq_client = Groq(api_key=os.getenv("GROQ_API_KEY"))
fish_client = FishAudio(api_key=os.getenv("FISH_API_KEY"))
fish_async = AsyncFishAudio(api_key=os.getenv("FISH_API_KEY"))

# 返事を作っている間に流す相づち（起動時に一度だけ音声を作って、使い回す）
FILLER_TEXT = "はい！"
filler_audio: dict = {}

history: list[dict] = []


def today() -> str:
    return today_jst()


def cut_at_sentence(text: str, limit: int) -> str:
    """limit文字以内に収める。できるだけ文の区切り（。！？）で切る。"""
    if len(text) <= limit:
        return text
    head = text[:limit]
    cut = max(head.rfind("。"), head.rfind("！"), head.rfind("？"))
    return head[: cut + 1] if cut > 0 else head


def json_error(message: str, status: int) -> web.Response:
    return web.json_response({"error": message}, status=status)


# 回数の記録（利用者, 日付）→ 回数。利用者は、Render が渡す接続元のIPアドレス
web_usage: dict[tuple[str, str], int] = defaultdict(int)


# 前段のプロキシ（Render など）の数。X-Forwarded-For は各プロキシが末尾に
# 接続元を足すので、右から N 番目が利用者のIP。0 のときは偽装されうるヘッダーを見ない。
TRUSTED_PROXY_COUNT = max(0, int(os.environ.get("TRUSTED_PROXY_COUNT", "0") or 0))


def client_id(request: web.Request) -> str:
    if TRUSTED_PROXY_COUNT:
        hops = [h.strip() for h in request.headers.get("X-Forwarded-For", "").split(",") if h.strip()]
        if len(hops) >= TRUSTED_PROXY_COUNT:
            return hops[-TRUSTED_PROXY_COUNT]
    return request.remote or "unknown"


def remaining_for(request: web.Request) -> int | None:
    # 残りの回数。開発者用のキーなら None（無制限）
    if request.get("unlimited"):
        return None
    return max(0, WEB_DAILY_LIMIT - web_usage[(client_id(request), today())])


def count_use(request: web.Request) -> bool:
    # 1回分を数える。上限に達していたら False（数えない）
    if request.get("unlimited"):
        return True
    key = (client_id(request), today())
    if web_usage[key] >= WEB_DAILY_LIMIT:
        return False
    for old in [k for k in web_usage if k[1] != key[1]]:
        del web_usage[old]
    web_usage[key] += 1
    return True


def _budget_error() -> web.Response | None:
    """モデル予算（今日のトークン上限）が尽きていたら 429 の応答、そうでなければ None。"""
    if not model_budget.any_available(WEB_CHAIN):
        return json_error("もうあなたとは話したくない", 429)
    return None


def _talk_gate(request: web.Request, *, count_daily: bool = True) -> web.Response | None:
    """AI に話しかける前の門番。通れば None、止めるならその応答を返す。

    順番は従来どおり「予算 → 1日の回数」。count_daily=False は話題提供など
    1日の回数を使わない経路で、予算だけ確かめる。
    """
    if (error := _budget_error()) is not None:
        return error
    if count_daily and not count_use(request):
        return json_error(f"今日の利用回数（{WEB_DAILY_LIMIT}回）に達しました。明日また使えます。", 429)
    return None


def _refund_use(request: web.Request) -> None:
    """AI の呼び出しに失敗したとき、数えた1回分を戻す（開発者用キーは数えていない）。"""
    if not request.get("unlimited"):
        web_usage[(client_id(request), today())] -= 1


def _ai_error(error: Exception) -> web.Response:
    return json_error(f"AIとの通信に失敗しました: {error}", 502)


def _discord_error() -> web.Response:
    return json_error("Discordとの通信に失敗しました", 502)


def _drive_error(error: Exception) -> web.Response:
    # BotDriveError は利用者に説明できる文面を持っているので、そのまま出す
    return json_error(str(error), 502)


# ===== キャッシュと gzip（軽くするため）=====
# 静的ファイル: vendor は長期キャッシュ、app.js/style.css/index は ETag で再検証して 304。
# package・quiz・oogiri のファイルは private で1時間、ETag（Drive の版）で再検証する。
CACHE_NO_CACHE = "no-cache"
CACHE_VENDOR = "public, max-age=2592000, immutable"
CACHE_PRIVATE = "private, max-age=3600"
GZIP_CONTENT_TYPES = {"text/html", "text/css", "text/javascript", "application/javascript",
                      "application/json", "image/svg+xml"}
GZIP_MIN_BYTES = 1024
_gzip_cache: "OrderedDict[tuple[str, str], bytes]" = OrderedDict()   # (パス, ETag) → 圧縮済み
GZIP_CACHE_SIZE = 16


def _etag_header(raw: str) -> str:
    # gzip したものとしていないもので同じ版として扱えるよう、弱い ETag にする
    return 'W/"' + raw.replace('"', "") + '"'


def _if_none_match(request: web.Request, raw_etag: str) -> bool:
    header = request.headers.get("If-None-Match", "")
    for part in header.split(","):
        tag = part.strip()
        if tag == "*":
            return True
        if tag.startswith("W/"):
            tag = tag[2:]
        if tag.strip('"') == raw_etag:
            return True
    return False


def _not_modified(raw_etag: str, cache_control: str) -> web.Response:
    return web.Response(status=304, headers={
        "ETag": _etag_header(raw_etag), "Cache-Control": cache_control,
        "Vary": "Accept-Encoding",
    })


def _not_modified_if_match(request: web.Request, raw_etag: str,
                           cache_control: str) -> web.Response | None:
    """If-None-Match が合えば 304 の応答、合わなければ None（中身を取りに行く）。"""
    if _if_none_match(request, raw_etag):
        return _not_modified(raw_etag, cache_control)
    return None


def _cached_response(request: web.Request, data: bytes, content_type: str,
                     raw_etag: str, cache_control: str) -> web.Response:
    """ETag 付きの応答。If-None-Match が合えば中身なしの 304 を返す。"""
    if (not_modified := _not_modified_if_match(request, raw_etag, cache_control)) is not None:
        return not_modified
    return web.Response(body=data, content_type=content_type, headers={
        "ETag": _etag_header(raw_etag), "Cache-Control": cache_control,
        "Vary": "Accept-Encoding",
    })


def _accepts_gzip(header: str) -> bool:
    gzip_q = None
    star_q = None
    for part in header.split(","):
        bits = [b.strip() for b in part.split(";")]
        if not bits or not bits[0]:
            continue
        q = 1.0
        for param in bits[1:]:
            if param.startswith("q="):
                try:
                    q = float(param[2:])
                except ValueError:
                    q = 0.0
        if bits[0].lower() == "gzip":
            gzip_q = q
        elif bits[0] == "*":
            star_q = q
    if gzip_q is not None:
        return gzip_q > 0
    return bool(star_q)


@web.middleware
async def gzip_middleware(request: web.Request, handler):
    """テキスト系（html/css/js/json/svg、1KB超）を gzip する。

    ストリーミング応答（TTS など、すでに prepare 済みのもの）と動画・画像は触らない。
    """
    response = await handler(request)
    # フィードは小さく頻繁なので、毎回圧縮するCPUの方が高くつく（圧縮しない）
    if request.path == "/api/beta/feed":
        return response
    if (request.method not in ("GET", "HEAD") or response.status != 200
            or response.prepared or "Range" in request.headers
            or "Content-Encoding" in response.headers
            or (response.content_type or "") not in GZIP_CONTENT_TYPES
            or not _accepts_gzip(request.headers.get("Accept-Encoding", ""))):
        return response
    if not isinstance(response, web.Response) or not response.body:
        return response   # FileResponse やストリーミングは、そのまま返す
    body = response.body
    if len(body) <= GZIP_MIN_BYTES:
        return response
    etag = response.headers.get("ETag", "")
    key = (request.path, etag)
    compressed = _gzip_cache.get(key) if etag else None
    if compressed is None:
        # 圧縮でイベントループを止めない（Render無料枠はCPUが細い）
        compressed = await asyncio.to_thread(gzip.compress, body, 6)
        if etag:
            _gzip_cache[key] = compressed
            _gzip_cache.move_to_end(key)
            while len(_gzip_cache) > GZIP_CACHE_SIZE:
                _gzip_cache.popitem(last=False)
    else:
        _gzip_cache.move_to_end(key)
    if len(compressed) >= len(body):
        return response
    response.body = compressed
    response.headers["Content-Encoding"] = "gzip"
    vary = response.headers.get("Vary", "")
    if "accept-encoding" not in vary.lower():
        response.headers["Vary"] = f"{vary}, Accept-Encoding" if vary else "Accept-Encoding"
    return response


# ---- ログイン保持（次回はキー入力なしで入れる）----
# アクセスキー自体は保存しない。キーから導いた鍵で署名した期限付きトークンを
# HttpOnly Cookie で保持する。キーを変えると署名鍵も変わるので、古いトークンは
# 自動で失効する。アクティビティ内（別ドメイン iframe で Cookie が通らない）向けに
# 同じトークンを X-Remember-Token ヘッダーでも受け付ける（クライアントは
# localStorage に置く。トークンはこのサイトの入室だけに使える署名付きの値）。
REMEMBER_TTL_SECONDS = 30 * 24 * 3600   # 30日。部活の利用頻度と、漏れたときの被害の釣り合い
REMEMBER_COOKIE = "remember_token"


def _remember_secret() -> str:
    return hashlib.sha256(f"remember:{ACCESS_KEY}:{DEV_ACCESS_KEY}".encode()).hexdigest()


def issue_remember_token(unlimited: bool, now: float | None = None) -> str:
    return chat_sync.sign_session(
        {"kind": "remember", "unlimited": bool(unlimited)},
        _remember_secret(), time.time() if now is None else now,
        ttl=REMEMBER_TTL_SECONDS)


def remember_token_body(request: web.Request) -> dict | None:
    if not ACCESS_KEY:
        return None
    token = request.headers.get("X-Remember-Token", "") or request.cookies.get(REMEMBER_COOKIE, "")
    body = chat_sync.verify_session(token, _remember_secret(), time.time())
    if not body or body.get("kind") != "remember":
        return None
    return body


def set_remember_cookie(response: web.Response, request: web.Request, unlimited: bool) -> str:
    token = issue_remember_token(unlimited)
    response.set_cookie(REMEMBER_COOKIE, token, max_age=REMEMBER_TTL_SECONDS,
                        httponly=True, samesite="Lax", secure=request.scheme == "https",
                        path="/")
    return token


@web.middleware
async def require_access_key(request: web.Request, handler):
    # /api/ への呼び出しは、アクセスキーが合っている場合だけ通す
    # （ログイン保持トークン、またはアクティビティの Discord ログインでも通す）
    if request.path.startswith("/api/"):
        given = request.headers.get("X-Access-Key", "")
        if DEV_ACCESS_KEY and hmac.compare_digest(given, DEV_ACCESS_KEY):
            request["unlimited"] = True
        elif ACCESS_KEY and hmac.compare_digest(given, ACCESS_KEY):
            pass
        elif (body := remember_token_body(request)) is not None:
            if body.get("unlimited"):
                request["unlimited"] = True
        elif not discord_activity_session(request):
            return json_error("アクセスキーが違います", 401)
    return await handler(request)


async def healthz(request: web.Request) -> web.Response:
    # Render がこのサーバーの生存を確かめるための応答（応答しなければ、Render が再起動する）
    return web.json_response({"ok": True})


async def _static_response(request: web.Request, path: Path, content_type: str,
                           cache_control: str) -> web.Response:
    """静的ファイルを ETag 付きで返す。変わっていなければ 304（中身を送らない）。

    FileResponse に圧縮を任せると 304 のときに壊れるため、小さい静的ファイルは
    ここで読んで返し、gzip はミドルウェアに任せる。
    """
    try:
        st = path.stat()
    except OSError:
        raise web.HTTPNotFound()
    raw_etag = f"{st.st_mtime_ns:x}-{st.st_size:x}"
    if (not_modified := _not_modified_if_match(request, raw_etag, cache_control)) is not None:
        return not_modified
    data = await asyncio.to_thread(path.read_bytes)
    return _cached_response(request, data, content_type, raw_etag, cache_control)


async def index(request: web.Request) -> web.Response:
    return await _static_response(request, ROOT / "index.html", "text/html", CACHE_NO_CACHE)


# 画面の部品（CSS・JS・同梱ライブラリ）。Discordアクティビティでは外部CDNが
# CSPでブロックされるため、全部このサーバーから相対パスで配る。
STATIC_FILES = {
    "style.css": "text/css",
    "app.js": "text/javascript",
    "activity.js": "text/javascript",
}
VENDOR_FILES = {
    "figtree.css": "text/css",
    "comment-core-library.css": "text/css",
    "CommentCoreLibrary.min.js": "text/javascript",
    "danmaku.canvas.min.js": "text/javascript",
    "jszip.min.js": "text/javascript",
    "discord-embedded-app-sdk.mjs": "text/javascript",
    "icon-emoji.svg": "image/svg+xml",
    "icon-send.svg": "image/svg+xml",
    "quiz-bar-blue.svg": "image/svg+xml",
    "quiz-bar-gold.svg": "image/svg+xml",
    "quiz-bar-green.svg": "image/svg+xml",
    "quiz-bar-red.svg": "image/svg+xml",
    "millionaire.css": "text/css",
    # millionaire-js の音源（1つずつのファイル。鳴らすものだけ読み込む）
    "millionaire-sound-start.js": "text/javascript",
    "millionaire-sound-select.js": "text/javascript",
    "millionaire-sound-correct.js": "text/javascript",
    "millionaire-sound-wrong.js": "text/javascript",
    "millionaire-sound-scoreboard.js": "text/javascript",
    "millionaire-sound-final.js": "text/javascript",
}


async def static_file(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    if name not in STATIC_FILES:
        raise web.HTTPNotFound()
    # app.js / style.css はデプロイで変わるので、毎回 ETag で確かめて 304 にする
    return await _static_response(request, ROOT / name, STATIC_FILES[name], CACHE_NO_CACHE)


async def vendor_file(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    if name not in VENDOR_FILES:
        raise web.HTTPNotFound()
    # 同梱ライブラリは変わらないので長くキャッシュさせる。ただし
    # millionaire.css は自前で調整するファイルなので、ETag で毎回確かめる
    # （同名のまま中身を変えると、immutable キャッシュで古い版が残るため）
    cache = CACHE_NO_CACHE if name == "millionaire.css" else CACHE_VENDOR
    return await _static_response(request, ROOT / "vendor" / name, VENDOR_FILES[name], cache)


async def avatar(request: web.Request) -> web.StreamResponse:
    path = ROOT / "avatar.png"
    if not path.exists():
        raise web.HTTPNotFound()
    return web.FileResponse(path)


async def chat(request: web.Request) -> web.Response:
    data = await request.json()
    text = str(data.get("text", "")).strip()
    if not text:
        return json_error("入力が空です", 400)
    if len(text) > MAX_CHAT_CHARS:
        return json_error(f"{MAX_CHAT_CHARS}文字までです", 400)
    if (error := _talk_gate(request)) is not None:
        return error

    crazy = is_crazy(text) or discord_force_crazy()
    history.append({"role": "user", "content": wrap_user_message(text, "相手")})
    del history[:-HISTORY_LIMIT]
    messages = [{"role": "system", "content": build_system_prompt(web_persona(), extra=await knowledge.lookup(text))}, *history]
    model = model_budget.pick(WEB_CHAIN)
    try:
        completion = await asyncio.to_thread(
            groq_client.chat.completions.create,
            messages=messages,
            model=model,
            max_completion_tokens=MAX_REPLY_TOKENS,
        )
    except Exception as e:
        history.pop()
        _refund_use(request)   # 失敗した分は数えない
        return _ai_error(e)

    if completion.usage:
        # モデルごとの数に足す（ボットと共有。再起動しても消えないように保存される）
        await model_budget.record(completion.usage.total_tokens, model)
    raw = sanitize_reply(completion.choices[0].message.content or "", web_persona())
    reply = strip_emotions(raw)
    history.append({"role": "assistant", "content": reply[:300]})
    del history[:-HISTORY_LIMIT]
    return web.json_response({
        "reply": reply,
        "crazy": crazy,
        "sentences": parse_emotions(raw),
        "remaining": remaining_for(request),
    })


# ===== β版：ネットで調べて、みんなで話す（部活のデータは読まない）=====
BETA_NAME = os.getenv("BETA_NAME", "AI")   # 自分の名前（既定。Drive の settings.txt の BETA_NAME が優先）


BETA_RULES = """【みんなで話すとき】
- あなたの名前は「{name}」です。同じチャットで、いくつかの人が話しています。発言の先頭の名前で、誰が話しているかを区別してください。
- 文の区切りは「。」にします。「、」で長くつなげないでください。
- 自分から話題を振るときや、熱中して話すときは、数文から少し長めに話してもかまいません。
- 事実や最新の情報は、ウェブで調べてから答えます。調べても分からないことは、分からないと言います。
- 自分が見た・行った・読んだことは話しません。
"""


ROUGH_RULE = "今は狂気ゲージが高いので、口調を荒っぽく、語気強めに話してください。"


def beta_persona(crazy: bool = False, rough: bool = False) -> str:
    # 普通の版と同じ性格・語尾・感情のルールを使い、みんなで話す用のルールを足す（部活の情報は入れない）
    name = bot_drive.setting("BETA_NAME", BETA_NAME)
    rules = bot_drive.get_text("beta_persona.txt") or BETA_RULES
    extra = f"\n{ROUGH_RULE}" if rough else ""
    return f"{build_system_prompt(web_persona(), club=False, crazy=crazy)}\n{rules}{extra}".replace("{name}", name)
BETA_MAX_TOKENS = 1024
BETA_QUESTION = re.compile(r"[？?]|何|誰|いつ|どこ|なぜ|調べ|教えて|とは|知って|ですか|ますか")  # 事実を聞かれているらしい発言
BETA_LOG_LIMIT = 60
BETA_IDLE_SECONDS = 60       # 誰も話さない時間が、これ以上続いたら話題を出す
BETA_AUTO_MIN_SECONDS = 30   # 自分から話す間隔は、この範囲でランダム
BETA_AUTO_MAX_SECONDS = 300
BETA_ACTIVE_SECONDS = 120    # 最後に画面が見られてから、この時間が過ぎたら話さない
beta = {"log": [], "next_id": 1, "at": 0.0, "auto_next": 0.0, "seen": 0.0,
        "typing": None}   # 返事を作っている間だけ {"name": 表示名, "until": 期限, "count": 件数}
# 話題カード（事実担当は Gemini、話す担当は Groq）。プールと使用済み記録は
# メモリ内だけなので、再起動すると同じ話題がまた出ることがある（舞台機能と同じ扱い）。
topic_engine = topic_service.TopicEngine()


def topic_materials() -> tuple[str, str, str]:
    """話題カード生成に渡す (interests, knowledge, club)。Drive に無い分は既定値・空。"""
    interests = bot_drive.get_text("interests.txt") or topic_service.DEFAULT_INTERESTS
    return interests, bot_drive.get_text("knowledge.txt") or "", bot_drive.get_text("club.txt") or ""


async def get_topic_card(category: str | None = None):
    """話題カードを1枚取る。取れなければ None（呼び出し側が従来の話題出しに戻る）。"""
    try:
        return await topic_engine.get_card(category, *topic_materials())
    except Exception as e:
        print(f"[話題] カードを取れませんでした: {e!r}", flush=True)
        return None
BETA_TYPING_SECONDS = 300   # 万一消し忘れても、この時間が過ぎたら表示しない


def beta_typing_view(now: float | None = None) -> dict | None:
    """入力中インジケーター用。返事を作っている間だけ {"name": 表示名} を返す。"""
    typing = beta.get("typing")
    if not typing or typing.get("count", 0) <= 0:
        return None
    if typing.get("until", 0) <= (time.time() if now is None else now):
        return None
    return {"name": typing["name"]}


def _beta_typing_start() -> None:
    typing = beta.get("typing") or {"name": ai_display_name(), "until": 0.0, "count": 0}
    typing["name"] = ai_display_name()
    typing["until"] = time.time() + BETA_TYPING_SECONDS
    typing["count"] = typing.get("count", 0) + 1
    beta["typing"] = typing


def _beta_typing_stop() -> None:
    typing = beta.get("typing")
    if not typing:
        return
    typing["count"] = max(0, typing.get("count", 0) - 1)
    if typing["count"] <= 0:
        beta["typing"] = None

# ===== 舞台：狂気ゲージ・入室挨拶・リアクション・スパチャ・コメント =====
# Discord の同期チャンネルとサイト（β版）で同じ状態を共有する。AIは使わないので回数制限は消費しない。
stage_state = stage_service.Stage()
stage_log: list[dict] = []
stage_next_id = 1
STAGE_LOG_LIMIT = 120

# サイトと同期チャンネルで共有するチャット一覧（直近分だけメモリに持つ）。
# Discord の履歴80件は起動時に一度だけ読み取り、ここにキャッシュする。
# 再接続のたびに読み直さない。クライアントも直近分をキャッシュし、
# 次回入室時は差分だけ受け取る（chat_epoch が変わったら取り直す）。
chat_buffer = chat_sync.ChatBuffer()
CHAT_EPOCH = secrets.token_hex(8)   # サーバー起動ごとに変わる。クライアントのキャッシュ判定用
_chat_history_loaded = False
post_limiter = chat_sync.RateLimiter(limit=5, window=10)    # Web 投稿の連投対策（利用者ごと）
action_limiter = chat_sync.RateLimiter(limit=10, window=10)  # 舞台の操作（クイズ開始等）
topic_limiter = chat_sync.RateLimiter(limit=3, window=60)  # 「話題を振る」の連打対策（利用者ごと）
# 絵文字リアクションはタップ即送信なので、通常発言とは別枠にする。
# 通常発言と同じ枠だと連打で429になり「タップしても反応しない」ように見えた。
# 荒らし対策として上限自体は残す（10秒に30回。超えた分は静かに間引く）。
reaction_limiter = chat_sync.RateLimiter(limit=30, window=10)
# 弾幕コメントの連投対策（ニコニコでも同じコメントの連続・短時間の連投は規制される）。
# チャット自体は止めず、弾幕に出す分だけ間引く。
comment_limiter = chat_sync.RateLimiter(limit=8, window=10)
_last_comment_by_user: dict[str, tuple[str, float]] = {}
client_error_limiter = chat_sync.RateLimiter(limit=10, window=60)  # 画面エラーの報告（利用者ごと）
# bot.py が登録する Discord への橋渡し（同期チャンネルへの投稿・クイズ開始など）。
# 未登録（Web だけ起動・bot 未接続）のときは、サイト内だけで完結する。
discord_bridge: dict = {}
# 自分たちが出した Discord メッセージの ID（Webhook・bot 経由）。
# これが戻ってきても反応しない（二重反応・無限ループ防止）。判別は ID で行うので、
# 他の人が同じ文面を書いても自前投稿にはならない（偽装できない）。
own_post_ids: set[int] = set()


def register_discord_bridge(**funcs) -> None:
    discord_bridge.update(funcs)
    # bot接続前に溜まった投稿があれば、登録された時点ですぐ出す
    if funcs.get("post_bot") and _announcer.pending:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        _ensure_announce_worker(0)


def note_own_post(message_id) -> None:
    try:
        own_post_ids.add(int(message_id))
    except (TypeError, ValueError):
        return
    if len(own_post_ids) > 500:
        own_post_ids.difference_update(list(own_post_ids)[:250])


def is_own_post(message_id) -> bool:
    try:
        return int(message_id) in own_post_ids
    except (TypeError, ValueError):
        return False


# bot の名前とアイコン（Discord の表示名・サーバーのアイコン）。起動時に bot が入れる
BOT_IDENTITY = {"name": "", "avatar": None}


def set_bot_identity(name: str, avatar: str | None) -> None:
    BOT_IDENTITY["name"] = chat_sync.clean_name(name)
    BOT_IDENTITY["avatar"] = chat_sync.safe_avatar_url(avatar)


def ai_display_name() -> str:
    return BOT_IDENTITY["name"] or "櫻井"


def chat_add(name: str, text: str, avatar=None, app: bool = False, src: str = "web",
             color=None, discord_id=None, at: float | None = None, reply_to=None) -> dict:
    if app and avatar is None:
        avatar = BOT_IDENTITY["avatar"]   # bot の発言は、bot と同じアイコンで出す
    return chat_buffer.add(name, text, time.time() if at is None else at,
                           avatar=avatar, app=app, src=src, color=color,
                           discord_id=discord_id, reply_to=reply_to)


def reply_quote(entry: dict | None) -> dict | None:
    """チャット1件を、返信の引用表示用にする。"""
    if not entry:
        return None
    return {"id": entry.get("id"), "discord_id": entry.get("discord_id"),
            "name": entry.get("name"), "text": entry.get("text")}


def find_reply_target(data: dict) -> dict | None:
    """投稿データの返信先（サイト側IDか Discord ID）を、実在する発言だけに絞る。"""
    try:
        entry_id = int(data.get("reply_to_id")) if data.get("reply_to_id") is not None else None
    except (TypeError, ValueError):
        entry_id = None
    discord_id = str(data.get("reply_to_discord_id") or "")
    if entry_id is None and not discord_id.isdigit():
        return None
    return chat_buffer.find(entry_id, discord_id if discord_id.isdigit() else None)


# Discord サーバーのカスタム絵文字（起動時に bot が入れる。リクエストごとに API は叩かない）
GUILD_EMOJIS: list[dict] = []


def set_guild_emojis(raw_list) -> int:
    GUILD_EMOJIS[:] = chat_sync.normalize_guild_emojis(raw_list)
    return len(GUILD_EMOJIS)


def load_chat_history(raw_entries, force: bool = False) -> int:
    """同期チャンネルの履歴をチャット一覧へ取り込む（起動時に bot が呼ぶ）。

    一度読み込んだらキャッシュとして保持し、再接続のたびに80件を
    読み直さない。読み直したいときだけ force=True で呼ぶ。
    """
    global _chat_history_loaded
    if _chat_history_loaded and not force:
        return 0
    added = chat_buffer.load_history(raw_entries)
    _chat_history_loaded = True
    return added


def chat_history_loaded() -> bool:
    """Discord 履歴を読み込み済みか（再接続時に80件を読み直さないため）。"""
    return _chat_history_loaded


async def guild_emojis(request: web.Request) -> web.Response:
    return web.json_response({"emojis": GUILD_EMOJIS})


# ---- リンクプレビュー（Discord風カード） ----
# 取得はサーバー側だけ。SSRF対策として、公開IPへ解決する http/https のみ、
# リダイレクト先も毎回検証し、時間・大きさ・回数に上限を付ける。
LINK_PREVIEW_CACHE_LIMIT = 128
LINK_PREVIEW_TTL = 3600.0
LINK_PREVIEW_FAIL_TTL = 300.0
_link_preview_cache: OrderedDict = OrderedDict()   # url -> (期限, カード or None)
link_preview_limiter = chat_sync.RateLimiter(limit=30, window=60)
LINK_PREVIEW_CONCURRENCY = 4   # 同時に取りに行く数。埋まっているときは待たせない
_link_preview_slots = asyncio.Semaphore(LINK_PREVIEW_CONCURRENCY)


async def _fetch_link_preview(url: str):
    current = url
    timeout = aiohttp.ClientTimeout(total=5)
    headers = {"User-Agent": "BOT_of_SAKU link preview", "Accept": "text/html"}
    for _ in range(4):   # リダイレクトは3回まで、各回で検証し直す
        # DNS解決はブロッキングなので別スレッドで。許可したIPだけへつなぐ
        checked = await asyncio.to_thread(link_preview.check_public_url, current)
        if not checked:
            return None
        checked_url, addresses = checked
        connector = aiohttp.TCPConnector(resolver=link_preview.PinnedResolver(addresses))
        async with aiohttp.ClientSession(connector=connector, timeout=timeout, headers=headers) as session:
            async with session.get(checked_url, allow_redirects=False) as resp:
                if resp.status in (301, 302, 303, 307, 308):
                    location = resp.headers.get("Location", "")
                    if not location:
                        return None
                    from urllib.parse import urljoin
                    current = urljoin(checked_url, location)
                    continue
                if resp.status != 200:
                    return None
                ctype = resp.headers.get("Content-Type", "")
                if "html" not in ctype:
                    return None
                body = await link_preview.read_limited(resp.content, 512 * 1024)
                return link_preview.parse_preview(
                    link_preview.decode_body(body, resp.charset), checked_url)
    return None


async def link_preview_api(request: web.Request) -> web.Response:
    """URL1件のプレビューカード。取れなければ preview=null（リンクだけ出す）。"""
    url = str(request.query.get("url", "")).strip()[:2000]
    if not url or not link_preview.extract_urls(url):
        return json_error("URLが違います", 400)
    now = time.time()
    cached = _link_preview_cache.get(url)
    if cached and cached[0] > now:
        _link_preview_cache.move_to_end(url)
        return web.json_response({"preview": cached[1]})
    if not link_preview_limiter.allow(client_id(request), now):
        return web.json_response({"preview": None})
    if _link_preview_slots.locked():
        return web.json_response({"preview": None})   # 混んでいるときは待たず、キャッシュもしない
    async with _link_preview_slots:
        try:
            card = await _fetch_link_preview(url)
        except Exception:
            card = None
    ttl = LINK_PREVIEW_TTL if card else LINK_PREVIEW_FAIL_TTL
    _link_preview_cache[url] = (now + ttl, card)
    _link_preview_cache.move_to_end(url)
    while len(_link_preview_cache) > LINK_PREVIEW_CACHE_LIMIT:
        _link_preview_cache.popitem(last=False)
    return web.json_response({"preview": card})


def discord_silent(now: float | None = None) -> bool:
    """Discord 投稿を通知なしにするか。

    suppress_notifications はメッセージ単位で全員共通のため、ユーザーごとに
    出し分けることはできない。代わりに、アクティビティを開いている人が
    直近にいるときだけ通知なしにし（Discord を開いている判定）、
    いないときは通常どおり通知する。
    """
    return stage_state.has_activity_presence(time.time() if now is None else now)


async def post_to_discord(name: str, text: str, avatar=None, reply_discord_id=None, color=None):
    """Web 投稿を同期チャンネルへ出す。戻り値は Discord メッセージID（無ければ None）。

    返信のときは bot 経由で本物の返信として出す（Webhook では返信にできない）。
    bot がいない環境では、引用を付けた通常投稿に落とす。
    """
    if reply_discord_id:
        send_reply = discord_bridge.get("post_reply")
        if send_reply:
            try:
                sent_id = await send_reply(name, text, str(reply_discord_id), color, silent=discord_silent())
                if sent_id:
                    return sent_id
            except Exception as e:
                print(f"[同期] 返信の投稿に失敗しました: {e!r}", flush=True)
        target = chat_buffer.find(discord_id=str(reply_discord_id))
        if target:
            text = f"> {target['name']}：{target['text'][:80]}\n{text}"
    if DISCORD_WEBHOOK_URL:
        payload = chat_sync.webhook_payload(name, text, avatar, color, silent=discord_silent())
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
                async with session.post(DISCORD_WEBHOOK_URL, params={"wait": "true"}, json=payload) as resp:
                    if resp.status in (200, 204):
                        # 2xx なら投稿済み。ここから先で bot 経由に落とすと二重投稿になる
                        try:
                            sent_id = (await resp.json()).get("id") if resp.status == 200 else None
                        except Exception:
                            sent_id = None
                        if sent_id:
                            note_own_post(sent_id)
                            return sent_id
                        return True   # 投稿は済んでいるがIDは不明
                    print(f"[同期] Webhook 投稿に失敗しました: {resp.status}", flush=True)
        except aiohttp.ClientConnectorError as e:
            # 接続できていなければ送っていない
            print(f"[同期] Webhook 投稿に失敗しました: {e!r}", flush=True)
        except Exception as e:
            # 送った後の時間切れ等は投稿されたかわからない。落とすと二重になるので止める
            print(f"[同期] Webhook の応答を待てませんでした（再送しません）: {e!r}", flush=True)
            return True
        # 非2xx（拒否＝投稿されていない）と未接続のときだけ bot 経由に落とす
    send = discord_bridge.get("post_user")
    if send:
        try:
            sent_id = await send(chat_sync.format_bot_post(name, text), color, silent=discord_silent())
            if sent_id:
                return sent_id if isinstance(sent_id, (int, str)) else True
        except Exception as e:
            print(f"[同期] bot 経由の投稿に失敗しました: {e!r}", flush=True)
    return None


def post_to_discord_later(name: str, text: str, avatar=None, entry: dict | None = None,
                          reply_discord_id=None, color=None) -> asyncio.Task:
    """同期チャンネルへの投稿を後ろで進め、終わったら発言に Discord ID を付ける。

    ID が付くと、その発言への返信を Discord 側でも本物の返信にできる。
    """
    async def run():
        # bot 未接続・同期チャンネル未発見の間に出た分を捨てない。
        # 少し待って数回試し、それでもだめならログに残す（無言で消えないように）。
        if not DISCORD_WEBHOOK_URL and not discord_bridge.get("post_user") \
                and not discord_bridge.get("post_reply"):
            print("[同期] Discordへの投稿先が未設定です（Webhookかbot接続を確認してください）",
                  flush=True)
            return None
        sent_id = None
        for attempt in range(6):
            sent_id = await post_to_discord(name, text, avatar, reply_discord_id, color)
            if sent_id:
                break
            if attempt < 5:
                await asyncio.sleep(2 * (attempt + 1))
        if not sent_id:
            print("[同期] Discordへの投稿をあきらめました（接続と同期チャンネルを確認してください）",
                  flush=True)
        if entry is not None and sent_id and str(sent_id).isdigit():
            entry["discord_id"] = str(sent_id)
        return sent_id
    task = asyncio.create_task(run())
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


# 櫻井の Discord 投稿は、時間で統合せず、意味の切れ目で明示的に区切る。
# 区切る場面: 挨拶／返事／話題提供／クイズ出題／各問の結果／総合順位／
# 大喜利の結果／投票結果／スパチャ告知（呼び出し側が1区切り=1回呼ぶ）。
# 統合する場面: 1つの返事の中の複数文、クイズ出題の問題文と選択肢、
# 結果文の中の正解と解説と途中順位（1メッセージの中で改行する）。
# キューは順番と二重投稿防止のためだけに使い、待ち時間で束ねない。
# 区切りが入ったらすぐ出し、画面応答を待たせない分だけ後ろで送る。
# Discord は同じ作者の連続投稿を1ヘッダーにまとめるため、区切りは
# 返信形式で出す（bot 側が直前の櫻井発言への返信にし、新グループにする）。
ANNOUNCE_COALESCE_SECONDS = 0.0   # 互換用。時間統合はしない
ANNOUNCE_SEND_TIMEOUT = 8.0       # Discord 投稿1件の上限（止まっても次へ進む）
ANNOUNCE_GAP_SECONDS = 0.1        # 区切りと区切りの最小間隔（順番維持用）
ANNOUNCE_RETRY_SECONDS = 5.0      # Discord未接続のとき、捨てずに待って出し直す間隔
ANNOUNCE_RETRY_MAX = 60           # 再送の上限（約5分）。超えたらログを出して捨てる
ANNOUNCE_WAIT_SECONDS = 2.0       # 即時投稿で呼び出し側が待つ上限（超えたら後ろで続ける）
_announcer = chat_sync.AnnounceCoalescer()
_announce_task: asyncio.Task | None = None
_announce_wake: asyncio.Event | None = None
_background_tasks: set = set()


def _background(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


def _is_permanent_discord_error(e) -> bool:
    """Discord が4xxで拒んだ（権限不足・不正な内容など）なら、再送しても同じ。429 は除く。"""
    try:
        import discord
    except ImportError:
        return False
    status = getattr(e, "status", None)
    return (isinstance(e, discord.HTTPException) and isinstance(status, int)
            and 400 <= status < 500 and status != 429)


async def _send_announce(text: str, reply_to_id=None) -> bool:
    """True=出せた、または再送しても無駄なので捨てた（次へ進む）。False=一時的な失敗（再送）。
    None=橋渡し未登録（登録時に再開）。"""
    send = discord_bridge.get("post_bot")
    if not send:
        # 橋渡し自体が無い間はタスクを回し続けず、キューに保持だけする。
        # register_discord_bridge() が来たらその時点で出す。
        print("[同期] Discordへの橋渡しが未登録です（bot接続待ち）。投稿は保持します", flush=True)
        return None
    try:
        await asyncio.wait_for(
            send(text, silent=discord_silent(), reply_to_id=reply_to_id),
            timeout=ANNOUNCE_SEND_TIMEOUT)
        return True
    except Exception as e:
        if _is_permanent_discord_error(e):
            print(f"[同期] Discord が受け付けないため捨てました（再送しません）: {e!r}", flush=True)
            return True
        print(f"[同期] Discord への書き込みに失敗しました: {e!r}", flush=True)
        return False


async def _announce_worker(delay: float) -> None:
    """溜まっている区切りを順番に出す。待っている間に即時分が来たら早める。"""
    global _announce_task, _announce_wake
    wake = asyncio.Event()
    _announce_wake = wake
    try:
        if delay:
            try:
                await asyncio.wait_for(wake.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass
        failures = 0
        while True:
            segments = _announcer.flush_segment_items(time.time())
            if not segments:
                return
            for i, segment in enumerate(segments):
                if i:
                    await asyncio.sleep(ANNOUNCE_GAP_SECONDS)
                sent = await _send_announce(segment["text"], segment.get("reply_to_id"))
                if sent:
                    failures = 0
                    continue
                if sent is None:
                    _announcer.requeue_front(segments[i:])
                    return   # 橋渡しの登録待ち。登録時に再開する
                # bot未接続・同期チャンネル未発見で出せなかった分は捨てず、
                # 残りと一緒に先頭へ戻して少し待ってから出し直す。
                # （以前はここで消え、Discord側に何も同期されないことがあった）
                failures += 1
                if failures > ANNOUNCE_RETRY_MAX:
                    print("[同期] Discordへの投稿をあきらめました（接続と同期チャンネルを確認してください）",
                          flush=True)
                    failures = 0
                    continue
                _announcer.requeue_front(segments[i:])
                await asyncio.sleep(ANNOUNCE_RETRY_SECONDS)
                break
            # 出している間に新しい分が溜まっていたら、待たずに続けて出す
    finally:
        if _announce_wake is wake:
            _announce_wake = None
        _announce_task = None
        # 終わりかけに新しい分が入っていたら、取りこぼさず次を回す。
        # ただし終了処理で止められているときは蘇らせない（無限に残るため）。
        current = asyncio.current_task()
        if (_announcer.pending and discord_bridge.get("post_bot")
                and not (current and current.cancelling())):
            _ensure_announce_worker(0)


def _ensure_announce_worker(delay: float) -> asyncio.Task:
    global _announce_task
    if _announce_task is None or _announce_task.done():
        _announce_task = _background(_announce_worker(delay))
    elif delay == 0 and _announce_wake is not None:
        _announce_wake.set()   # 待機中なら起こして、溜まっている分から出す
    return _announce_task


def reserve_announce(text: str) -> bool:
    """直接投稿する経路（リアクション付きクイズ出題など）の二重防止。"""
    return _announcer.reserve(text, time.time())


async def announce_to_discord(text: str, separate: bool = True, reply_to_id=None) -> bool:
    """櫻井の発言を同期チャンネルへ bot 名義で書く（即時・順番厳守）。

    溜まっている分が先に出る。同じ文の二重投稿は止める。
    戻り値は、キューに入ったかどうか。
    """
    if not _announcer.add(text, time.time(), separate=separate,
                          reply_to_id=reply_to_id):
        return False
    task = _ensure_announce_worker(0)
    try:
        # 通常はすぐ送れるので待つ。未接続で再送中なら、呼び出し側は止めず
        # キューに保持したまま後ろで続ける（同期待ちで返事全体を固めない）。
        await asyncio.wait_for(asyncio.shield(task), timeout=ANNOUNCE_WAIT_SECONDS)
    except asyncio.TimeoutError:
        pass
    return True


def announce_later(text: str, separate: bool = True, reply_to_id=None) -> None:
    """Discord への書き込みを待たずに画面へ返すための、後ろでの書き込み。

    「later」は画面応答を待たせないという意味だけで、投稿自体はすぐ始める。
    時間で束ねると同期が遅れて見えるため、区切りごとに即時送信する。
    """
    if not _announcer.add(text, time.time(), separate=separate,
                          reply_to_id=reply_to_id):
        return
    _ensure_announce_worker(0)


def stage_event(kind: str, text: str, meta: dict | None = None, speak: bool = False,
                spoken_text: str | None = None) -> dict:
    """舞台の出来事を1件記録する。speak=True のものは、サイトが読み上げる。

    spoken_text を渡すと、表示文（text）と読み上げ文を分けられる
    （クイズの解説は表示だけして読み上げない、など）。
    """
    global stage_next_id
    spoken = text if spoken_text is None else spoken_text
    # 読み上げ・字幕は文ごとに区切る（長い発言を1文として一気に読まない）。
    # 改行は意味の切れ目として扱い、出典URLのような行は読み上げ文に入れない
    # 呼び出し側の責任とする（spoken_text で分けてある）。
    sentences = None
    if speak and spoken:
        sentences = []
        for line in str(spoken).splitlines():
            for part in parse_emotions(line):
                if part["text"]:
                    sentences.append({"emotion": part.get("emotion"),
                                      "text": part["text"]})
        sentences = sentences or None
    entry = {"id": stage_next_id, "kind": kind, "text": text, "meta": meta or {},
             "crazy": stage_state.is_crazy(time.time()),   # 狂気状態の間は、どの読み上げも狂気の声
             "sentences": sentences}
    stage_next_id += 1
    stage_log.append(entry)
    del stage_log[:-STAGE_LOG_LIMIT]
    return entry


_idle_names_cache: dict = {"etag": None, "names": []}


def manifest_idle_names() -> list:
    """manifest の idle 一覧（起動時に読んだもの。版が変わったときだけ読み直す）。"""
    data = bot_drive.get_media("manifest.json")
    if not data:
        return []
    etag = bot_drive.media_etag("manifest.json") or hashlib.sha256(data).hexdigest()
    if _idle_names_cache["etag"] != etag:
        try:
            manifest = json.loads(data.decode("utf-8-sig"))
            names = []
            for n in manifest.get("idle") or []:
                name = str(n.get("file") if isinstance(n, dict) else n or "").strip()
                if name:
                    names.append(name)
        except Exception:
            names = []
        _idle_names_cache.update(etag=etag, names=names)
    return _idle_names_cache["names"]


_oogiri_result_view: dict | None = None


def note_oogiri_result(prompt: str, result_text: str) -> None:
    """大喜利の結果カードを、途中参加者にも少しの間見せられるよう覚える。"""
    global _oogiri_result_view
    _oogiri_result_view = {"prompt": prompt, "result_text": result_text,
                           "until": time.time() + 9}


def stage_snapshot() -> dict:
    now = time.time()
    oogiri_result = None
    if _oogiri_result_view and now < _oogiri_result_view["until"]:
        oogiri_result = {**_oogiri_result_view,
                         "ends_in": round(_oogiri_result_view["until"] - now, 1)}
        del oogiri_result["until"]
    return {"gauge": stage_state.gauge_value(now), "rough": stage_state.rough(now),
            "quiz": stage_state.quiz_view(now),
            "quiz_scoreboard": stage_state.quiz_scoreboard_view(now),
            "oogiri": stage_state.oogiri_view(now),
            "oogiri_result": oogiri_result,
            "poll": stage_state.poll_view(now),
            # 待機動画はサーバー側で1つに決めて配る（各自ランダムにしない）
            "idle": stage_state.idle_view(now, manifest_idle_names())}


def stage_greet(name: str) -> str | None:
    """新しい発言者なら入室挨拶を記録して、その文を返す（Discord 側でも書き込む）。

    挨拶は舞台イベント（読み上げ）だけでなくチャット一覧にも入れる。
    入室した本人の画面にも、既にいる人の画面にも、途中参加者の
    スナップショットにも表示される。
    """
    greeting = stage_state.note_speaker(name, time.time())
    if greeting:
        chat_add(ai_display_name(), greeting, app=True, src="greeting")
        stage_event("greeting", greeting, {"name": name}, speak=True)
        # ゲーム中（クイズ・大喜利・投票）の入室挨拶はアプリ内表示と
        # 読み上げだけにして、Discord側には書き込まない
        if stage_state.active_event(time.time()) in ("quiz", "oogiri", "poll"):
            return None
    return greeting


async def beta_join(request: web.Request) -> web.Response:
    """サイトへ入室したときに呼ぶ。新しい人なら入室挨拶をチャットへ出す。"""
    try:
        data = await request.json()
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    poster = await poster_identity_async(request, data)
    stage_state.note_presence(poster.user_key, poster.name, time.time(), avatar=poster.avatar)
    greeting = stage_greet(poster.name)
    chat = chat_buffer.snapshot()[-1] if greeting else None
    # S-coin：Discordログイン済みなら口座を用意する（初回100Sだけ。デイリーはなし）。
    # 匿名参加者は口座を持てない（名前・IPはなりすまし／共有があり得るため）
    await scoin.ledger.ensure_loaded()
    uid = scoin.discord_user_id(poster.user_key)
    if uid:
        try:
            scoin.ledger.ensure_account(uid, poster.name, time.time())
        except scoin.ScoinError:
            pass   # 読込中は口座を作らない（挨拶はそのまま返す）
    return web.json_response({"ok": True, "greeting": greeting, "chat": chat,
                              "scoin": scoin_view(poster)})


def stage_gauge_full(result: dict) -> None:
    if result.get("full"):
        stage_event("gauge_full", "うわぁぁぁああ！狂気ゲージが満タンですよ〜！はい！？",
                    {"gauge": result.get("gauge")}, speak=True)


def stage_crazy_word(name: str) -> None:
    """「狂って」と言われたとき。ゲージを100%にして、狂気状態に入る。"""
    gauge, full = stage_state.crazy_trigger(time.time())
    stage_gauge_full({"gauge": gauge, "full": full})


def stage_react(user_key: str, name: str, emoji: str) -> dict:
    result = stage_state.react(user_key, name, emoji, time.time())
    # 同じ絵文字の連打（間引き中）は全員へ配信しない。本人の画面では
    # タップした瞬間に浮かぶので、反応していないようには見えない。
    if not result.get("throttled"):
        stage_event("reaction", f"{result['name']} {emoji}", result)
        stage_gauge_full(result)
        # S-coin：リアクションで1S（60秒に1回・1日10Sまで。連打では稼げない）。
        # 保存分をまだ読めていない間は、保存済み残高を上書きしないよう付けない
        if scoin.ledger.loaded:
            now = time.time()
            scoin.ledger.award(user_key, name, scoin.REACTION, "reaction",
                               f"reaction:{user_key}:{int(now)}", now,
                               cap_category="reaction",
                               min_interval=scoin.REACTION_INTERVAL)
    return result


def stage_superchat(user_key: str, name: str, amount, unit: str = "円") -> tuple[dict, str]:
    result = stage_state.superchat(user_key, name, amount, time.time())
    result["unit"] = unit   # "円"（従来の疑似スパチャ）か "S-coin"
    text = f"スパチャですよ〜。{result['name']}さんから{result['amount']:,}{unit}ですね〜。ありがとうございますね〜。"
    stage_event("superchat", text, result, speak=True)
    stage_gauge_full(result)
    return result, text


# ===== S-coin（櫻井bot内の仮想通貨。台帳は services/scoin.py） =====
# 口座は Discord ID がある人だけ。匿名参加者はイベントには参加できるが貯まらない。

def scoin_view(poster) -> dict:  # poster は Poster（定義が後ろなので注釈なし）
    """画面用のS-coin情報（残高・履歴・ランキング・保存先）。"""
    uid = scoin.discord_user_id(poster.user_key)
    view = {"eligible": uid is not None,
            "persistent": scoin.ledger.persistent() and not scoin.ledger.load_failed,
            "ranking": scoin.ledger.ranking(10)}
    if uid is None:
        view.update(balance=None, history=[])
        return view
    balance = scoin.ledger.get_balance(uid)
    view.update(balance=balance, history=scoin.ledger.history(uid, 10))
    return view


def _scoin_suffix(parts: list[str]) -> str:
    return f"（S-coin：{'、'.join(parts)}）" if parts else ""


def quiz_ranking_lines(ranking: list[dict],
                       limit: int = stage_service.QUIZ_RANKING_LIMIT) -> list[str]:
    """順位カードと同じ内容を、Discord／チャット用の行にする（4位まで）。"""
    lines = []
    for row in ranking[:limit]:
        delta = row.get("rank_delta") or 0
        arrow = f" ▲{delta}" if delta > 0 else f" ▼{-delta}" if delta < 0 else ""
        gained = f"（+{row['gained']}）" if row.get("gained") else ""
        lines.append(f"{row['rank']}位 {row['name']}さん {row['score']}点{gained}{arrow}")
    return lines


async def quiz_set_payout(summary: dict) -> str:
    """セット終了時に、総合スコアをそのままS-coinとして付与する。

    付与は最終問のあとに1回だけ。冪等キーはセットID入りなので、
    再呼び出ししても二重に増えない。匿名参加者は口座が無いので付かない。
    """
    if not summary.get("final"):
        return ""
    await scoin.ledger.ensure_loaded()
    now = time.time()
    paid = []
    for row in summary["ranking"]:
        if not row["score"]:
            continue
        result = scoin.ledger.award(
            row["user_key"], row["name"], row["score"], "quiz_score",
            f"{summary['set_id']}:{row['user_key']}:score", now,
            cap_category="quiz", event_id=summary["set_id"])
        if result and result["delta"]:
            paid.append(f"{row['name']}さん+{result['delta']}S")
    return _scoin_suffix(paid)


async def oogiri_finish_text(oogiri: dict) -> str:
    """大喜利終了文＋S-coinの配布。参加10S・入賞+50S（1日200Sまで）。"""
    await scoin.ledger.ensure_loaded()
    text, best_key = await oogiri_result(oogiri)
    now = time.time()
    event_id = oogiri.get("event_id") or f"oogiri-unknown-{int(oogiri.get('ends_at', now))}"
    answers = oogiri.get("answers") or {}
    paid = False
    for user_key, entry in answers.items():
        result = scoin.ledger.award(
            user_key, entry.get("name", ""), scoin.OOGIRI_PARTICIPATE,
            "oogiri_participate", f"{event_id}:{user_key}:reward", now,
            cap_category="oogiri", event_id=event_id)
        paid = paid or bool(result and result["delta"])
        if user_key == best_key:
            result = scoin.ledger.award(
                user_key, entry.get("name", ""), scoin.OOGIRI_BEST,
                "oogiri_best", f"{event_id}:{user_key}:best", now,
                cap_category="oogiri", event_id=event_id)
            paid = paid or bool(result and result["delta"])
    parts = [f"参加+{scoin.OOGIRI_PARTICIPATE}S・入賞+{scoin.OOGIRI_BEST}S"] if paid else []
    return text + _scoin_suffix(parts)


def stage_comment(name: str, text: str, user_key: str | None = None,
                  src: str = "discord") -> bool:
    """発言をサイトで流す弾幕コメントとして記録する（読み上げはしない）。

    [red big ue] のようなニコニコ風コマンドはここで分解し、色・大きさ・
    位置を meta で配る。本文はニコニコと同じ75文字まで。同じ人の同じ
    コメントの連続と短時間の連投は、チャットを止めず弾幕だけ間引く。
    """
    nico = chat_sync.parse_nico_comment(text)
    body = nico["text"] if nico else str(text or "").strip()[:chat_sync.NICO_TEXT_LIMIT]
    if not body:
        return False
    key = str(user_key or name or "参加者")
    now = time.time()
    signature = (body, nico["color"], nico["size"], nico["position"]) if nico else (body,)
    last = _last_comment_by_user.get(key)
    if last and last[0] == signature and now - last[1] < 10:
        return False   # 同じコメントの連続は流さない
    if not comment_limiter.allow(key, now):
        return False
    _last_comment_by_user[key] = (signature, now)
    if len(_last_comment_by_user) > 1000:
        for old in [k for k, v in _last_comment_by_user.items() if now - v[1] >= 10]:
            del _last_comment_by_user[old]
    meta = {"name": name, "src": src}
    if nico:
        meta["nico"] = {k: nico[k] for k in ("color", "size", "position")}
    stage_event("comment", body, meta)
    return True


def bot_say(text: str, kind: str = "bot", meta: dict | None = None,
            spoken_text: str | None = None) -> dict:
    """Discord に bot が書いた文を、サイトでも読み上げ、チャット一覧にも出す。

    spoken_text で読み上げだけ変えられる（解説は表示だけ、など）。
    """
    chat = chat_add(ai_display_name(), text, app=True, src="discord")
    entry = stage_event(kind, text, meta, speak=True, spoken_text=spoken_text)
    entry["chat"] = chat   # 大喜利のお題など、返信先にしたい発言を呼び出し側が使えるように
    return entry


def set_oogiri_prompt_chat(chat: dict | None, discord_id=None) -> None:
    """大喜利のお題メッセージを覚える（アプリ側の「お題に返信」導線用）。"""
    if not stage_state.oogiri:
        return
    if chat:
        if discord_id:
            chat["discord_id"] = str(discord_id)
        stage_state.oogiri["prompt_chat"] = reply_quote(chat)


async def stage_judge_oogiri(prompt: str, answers: list[dict]) -> int | None:
    """大喜利の回答から、一番良いものの番号（0始まり）を AI に選んでもらう。"""
    lines = "\n".join(f"{i}: {a['text']}" for i, a in enumerate(answers))
    messages = [
        {"role": "system", "content": "大喜利の採点係です。お題に対して一番面白い回答を選び、その番号だけを半角数字で答えてください。"},
        {"role": "user", "content": f"お題：{stage_service.oogiri_plain(prompt)}\n回答：\n{lines}"},
    ]
    model = model_budget.pick(WEB_CHAIN)
    completion = await asyncio.to_thread(lambda: groq_client.chat.completions.create(
        messages=messages, model=model, max_completion_tokens=20, reasoning_effort="low"))
    if completion.usage:
        await model_budget.record(completion.usage.total_tokens, model)
    m = re.search(r"\d+", completion.choices[0].message.content or "")
    if not m or int(m.group()) >= len(answers):
        return None
    return int(m.group())


def _safe(text: str) -> str:
    return text.replace("<", "＜").replace(">", "＞")


def beta_add(speaker: str, text: str, sentences: list | None = None, avatar=None, color=None, reply_to=None,
             chat_entry: dict | None = None) -> dict:
    entry = {"id": beta["next_id"], "speaker": speaker, "text": text, "sentences": sentences}
    if speaker == "AI":
        entry["chat"] = chat_add(ai_display_name(), text, app=True, src="ai")
    elif speaker:
        # Discord側の発言は、先にチャットへ入れてから返事を作る（AIが止まっても
        # 同期だけは残るように）。その場合は既存の1件を使い、二重に出さない。
        entry["chat"] = chat_entry or chat_add(
            speaker, text, avatar=avatar, src="chat", color=color, reply_to=reply_to)
    beta["next_id"] += 1
    beta["log"].append(entry)
    del beta["log"][:-BETA_LOG_LIMIT]
    beta["at"] = time.time()
    return entry


def discord_force_crazy() -> bool:
    # Discord の /crazy で狂気モードが ON のとき、Web画面（通常・β版・同期）も狂う
    try:
        import bot as discord_bot
        return bool(getattr(discord_bot, "force_crazy", False))
    except Exception:
        return False


@dataclass(frozen=True)
class BetaReplyRequest:
    """櫻井の返事1回分の依頼。name と text があれば、その発言への返事。

    なければ自分から話題を出す。以前は _beta_reply の引数が8個あり、
    呼び出し側で順番や付け忘れを間違えやすかったので、ひとまとめにした。
    """

    name: str | None
    text: str | None
    crazy: bool = False
    avatar: str | None = None
    color: str | None = None
    reply_to: dict | None = None
    force_topic: bool = False
    topic_category: str | None = None
    user_chat: dict | None = None   # 既にチャットへ入れた発言（Discord同期分）


async def beta_reply(name: str | None, text: str | None, crazy: bool = False, avatar=None, color=None, reply_to=None,
                     force_topic: bool = False, topic_category: str | None = None,
                     user_chat: dict | None = None) -> dict:
    # 返事を作っている間は、フィードに入力中インジケーターを出す。失敗しても必ず消す
    _beta_typing_start()
    try:
        return await _beta_reply(BetaReplyRequest(
            name, text, crazy, avatar=avatar, color=color, reply_to=reply_to,
            force_topic=force_topic, topic_category=topic_category, user_chat=user_chat))
    finally:
        _beta_typing_stop()


async def _beta_reply(reply_request: BetaReplyRequest) -> dict:
    # name と text があれば、その発言を入れてから返事を作る。なければ自分から話題を出す
    name, text = reply_request.name, reply_request.text
    crazy = reply_request.crazy or discord_force_crazy()
    now = time.time()
    if name and text:
        if is_crazy(text):
            stage_crazy_word(name)   # 「狂って」で満タンになり、狂気状態に入る
        stage_state.calm(text, now)   # 「落ち着いて」「本物」などで、ゲージが下がる
    crazy = crazy or stage_state.is_crazy(now)   # 狂気状態の間は、ずっと狂って話す
    rough = stage_state.rough(now)
    user_entry = (beta_add(name, text, avatar=reply_request.avatar,
                           color=reply_request.color, reply_to=reply_request.reply_to,
                           chat_entry=reply_request.user_chat)
                  if name else None)
    ai_name = bot_drive.setting("BETA_NAME", BETA_NAME)
    lines = "\n".join(f"{_safe(ai_name if e['speaker'] == 'AI' else e['speaker'])}：{_safe(e['text'])}" for e in beta["log"][-12:])
    # 話題提供: 自分から話すとき、「話題を振る」のとき、話題を頼まれたときは
    # 話題カード（Gemini が素材から作った事実）を使って話す。カードが取れなければ
    # 従来どおりキャラ設定だけで話題を出す（話題が止まらないように）。
    want_topic, asked_category = (False, None)
    if user_entry and text:
        want_topic, asked_category = topic_service.detect_topic_request(text)
    card = None
    if reply_request.force_topic or want_topic or not user_entry:
        card = await get_topic_card(reply_request.topic_category or asked_category)
    if card is not None:
        ask = ("次の話題カードを使って、みんなに話題を提供してください。\n"
               f"{card.prompt_block()}")
    elif user_entry:
        ask = "次の発言に、AI として返事をしてください。"
    else:
        ask = "会話が止まっています。話題を出すか、自然に会話に入ってください。話題を振るときは、少し長めに話してもかまいません。"
    messages = [
        {"role": "system", "content": beta_persona(crazy, rough)},
        {"role": "user", "content": f"<会話>\n{lines}\n</会話>\n{ask}"},
    ]
    model = model_budget.pick(WEB_CHAIN)

    # ウェブ検索（browser_search）は gpt-oss のモデルだけで使える。予備のモデルでは使わない
    searchable = model.startswith("openai/gpt-oss")

    def ask_model(choice: str):
        extra = {"tools": web_search.GROQ_SEARCH_TOOLS, "tool_choice": choice} if searchable else {}
        return groq_client.chat.completions.create(
            messages=messages,
            model=model,
            max_completion_tokens=BETA_MAX_TOKENS,
            reasoning_effort="low",
            **extra,
        )
    # 事実を聞かれたら必ず調べる（auto だと調べずに答えてしまうことが多かった）。
    # ただし、調べずに答えられると Groq がエラーにするので、そのときは auto で答え直す
    # 話題カードがあるときは検索しない（事実はカードの範囲だけ使う）
    want = "required" if searchable and card is None and user_entry and BETA_QUESTION.search(text) else "auto"
    try:
        completion = await asyncio.to_thread(ask_model, want)
    except Exception as e:
        if want == "auto" or "tool_use_failed" not in str(e):
            raise
        completion = await asyncio.to_thread(ask_model, "auto")
    if completion.usage:
        await model_budget.record(completion.usage.total_tokens, model)
    answer = web_search.clean_answer(completion.choices[0].message.content)
    if not answer.strip():
        raise RuntimeError("返事が空でした（もう一度、話しかけてください）")
    raw = sanitize_reply(answer, web_persona())
    display = strip_emotions(raw)
    if card is not None and card.source_line():
        # 出典はチャット表示にだけ小さく添える（読み上げ・字幕には入れない）
        display = f"{display}\n{card.source_line()}"
    entry = beta_add("AI", display, parse_emotions(raw))
    if card is not None:
        entry["topic"] = {"category": card.category, "title": card.title,
                          "source_name": card.source_name, "source_url": card.source_url}
    entry["crazy"] = crazy   # みんなの画面でも、狂気の動画に切り替えるため
    if user_entry is not None:
        entry["user_chat"] = user_entry.get("chat")
    return entry


async def beta_say(request: web.Request) -> web.Response:
    data = await request.json()
    text = str(data.get("text", "")).strip()
    if not text:
        return json_error("入力が空です", 400)
    if len(text) > MAX_CHAT_CHARS:
        return json_error(f"{MAX_CHAT_CHARS}文字までです", 400)
    if (error := _talk_gate(request)) is not None:
        return error
    name = (str(data.get("name", "")).strip()[:12]) or "参加者"
    stage_greet(name)   # 新しい発言者なら入室挨拶（サイトの全員に届く）
    try:
        entry = await beta_reply(name, text, is_crazy(text))
    except Exception as e:
        _refund_use(request)
        return _ai_error(e)
    return web.json_response({
        "id": entry["id"], "reply": entry["text"], "sentences": entry["sentences"],
        "crazy": entry["crazy"], "remaining": remaining_for(request),
    })


async def beta_feed(request: web.Request) -> web.Response:
    # 新しい発言を返す。since が -1 のときは、今までの分は読まずに、いまの番号だけを返す
    # 舞台の出来事（リアクション・投票など）も一緒に返す。stage_since がその番号
    beta["seen"] = time.time()
    # 舞台にいる人の記録（クイズ・大喜利の「全員」判定用）。
    # ログイン時は Discord ID、未ログイン時は接続元で数える。
    _ident = identity_from_request(request)
    _activity = request.query.get("activity") == "1"
    if _ident:
        stage_state.note_presence(f"discord:{_ident['id']}", _ident["name"], time.time(),
                                  activity=_activity, avatar=_ident.get("avatar"))
    else:
        stage_state.note_presence(f"web:{client_id(request)}",
                                  request.query.get("name", ""), time.time(),
                                  activity=_activity)
    try:
        since = int(request.query.get("since", "-1"))
        stage_since = int(request.query.get("stage_since", "-1"))
        chat_since = int(request.query.get("chat_since", "-1"))
    except ValueError:
        return json_error("番号が違います", 400)
    last = beta["next_id"] - 1
    stage_last = stage_next_id - 1
    snapshot = stage_snapshot()
    # S-coinの残高（ログイン済みで口座がある人だけ。ポーリングでは口座を作らない）
    scoin_info = None
    if _ident:
        _uid = scoin.discord_user_id(f"discord:{_ident['id']}")
        _balance = scoin.ledger.get_balance(_uid) if _uid else None
        if _balance is not None:
            scoin_info = {"eligible": True, "balance": _balance}
    typing = beta_typing_view()   # 「◯◯ が入力中...」用（返事を作っている間だけ）
    if since < 0:
        # 途中参加者には、直近のチャット一覧を渡す（読み上げはしない）。
        # クライアントがキャッシュを持っていて epoch が同じなら、80件を
        # 送り直さず差分だけ返す。epoch が違う（サーバー再起動）ときや
        # 番号が先を行っているときは、スナップショットを送り直す。
        client_epoch = request.query.get("chat_epoch", "")
        if client_epoch == CHAT_EPOCH and 0 <= chat_since <= chat_buffer.last_id:
            entries = chat_buffer.since(chat_since)
        else:
            entries = chat_buffer.snapshot()
        return web.json_response({"entries": [], "last": last, "stage_entries": [],
                                  "stage_last": stage_last, "stage": snapshot,
                                  "chat_entries": entries, "chat_epoch": CHAT_EPOCH,
                                  "chat_last": chat_buffer.last_id, "typing": typing,
                                  "scoin": scoin_info})
    return web.json_response({
        # chat は投稿者へ即返すためのもの。フィードでは chat_entries と重なるので外す
        "entries": [{k: v for k, v in e.items() if k != "chat"}
                    for e in beta["log"] if e["id"] > since], "last": last,
        "stage_entries": [e for e in stage_log if e["id"] > stage_since],
        "stage_last": stage_last, "stage": snapshot,
        "chat_entries": chat_buffer.since(chat_since) if chat_since >= 0 else [],
        "chat_epoch": CHAT_EPOCH,
        "chat_last": chat_buffer.last_id, "typing": typing, "scoin": scoin_info,
    })



# ===== サイトからの書き込みと舞台の操作（Discord風画面） =====

def oauth_enabled() -> bool:
    return bool(DISCORD_CLIENT_ID and DISCORD_CLIENT_SECRET and DISCORD_REDIRECT_URI)


def discord_activity_session(request: web.Request) -> bool:
    """アクティビティ内で Discord ログイン済み（X-Discord-Session が正しい）なら、アクセスキーの代わりになる。"""
    if not oauth_enabled():
        return False
    body = chat_sync.verify_session(request.headers.get("X-Discord-Session", ""), OAUTH_STATE_SECRET, time.time())
    return bool(body)


def identity_from_request(request: web.Request) -> dict | None:
    """Discord ログイン済みなら、その人の表示名・アイコンを返す（未ログインは None）。"""
    if not oauth_enabled():
        return None
    token = request.headers.get("X-Discord-Session") or request.cookies.get("discord_session", "")
    body = chat_sync.verify_session(token, OAUTH_STATE_SECRET, time.time())
    if not body:
        return None
    return {"id": str(body.get("id", "")), "name": chat_sync.clean_name(body.get("name")),
            "avatar": chat_sync.safe_avatar_url(body.get("avatar")),
            "color": chat_sync.safe_color(body.get("color"))}


@dataclass(frozen=True)
class Poster:
    """投稿者。表示名・アイコンURL・利用者キー・役職色をひとまとめに持つ。

    以前は4要素のタプルで受け渡していて、順番を間違えやすかった。
    """

    name: str
    avatar: str | None
    user_key: str
    color: str | None


def poster_identity(request: web.Request, data: dict) -> Poster:
    """投稿者。ログイン時はクライアントの名前を使わない。"""
    identity = identity_from_request(request)
    if identity:
        return Poster(identity["name"], identity["avatar"],
                      f"discord:{identity['id']}", identity.get("color"))
    return Poster(chat_sync.clean_name(data.get("name")), None,
                  f"web:{client_id(request)}", None)


async def enrich_identity(identity: dict | None) -> dict | None:
    """ログイン情報へ、同期サーバーでの名前・役職色・アイコンを反映する。

    Discord ログインだけでは全体名しか分からず、サーバーニックネームと
    役職色がサイトに出ない。bot が登録した橋渡しでメンバーを引き直す。
    引けない環境（bot 未接続・メンバーでない）では元のまま返す。
    """
    if not identity:
        return identity
    resolve = discord_bridge.get("resolve_member")
    if not resolve or not identity.get("id"):
        return identity
    try:
        resolved = await resolve(identity["id"])
    except Exception:
        resolved = None
    if not resolved:
        return identity
    merged = chat_sync.merge_identity(identity, resolved)
    merged["id"] = identity["id"]
    return merged


async def poster_identity_async(request: web.Request, data: dict) -> Poster:
    """poster_identity のサーバー名・役職色つき版。"""
    identity = await enrich_identity(identity_from_request(request))
    if identity:
        return Poster(identity["name"], identity["avatar"],
                      f"discord:{identity['id']}", identity.get("color"))
    return Poster(chat_sync.clean_name(data.get("name")), None,
                  f"web:{client_id(request)}", None)


def quiz_result_text(quiz: dict, reason: str, summary: dict | None = None) -> str:
    """1問終了後の表示文（正解・解説・順位）。解説は表示だけして読み上げない。"""
    right = quiz["answer"]
    result = summary["result"] if summary else stage_state.quiz_result(quiz)
    # 「時間切れですね〜。」は、誰も選ばずに時間が来たときだけ
    head = "時間切れですね〜。" if reason == "time" and not result["answered"] else ""
    no = quiz.get("question_no", 1)
    total = quiz.get("total_questions", stage_service.QUIZ_SET_QUESTIONS)
    text = (f"{head}第{no}問／{total}問、正解は {right + 1}番「{quiz['options'][right]}」でした。"
            f"{quiz['why']}")
    if result["correct_names"]:
        text += f" 正解は{'、'.join(result['correct_names'])}さんですよ〜！"
    elif result["answered"]:
        text += " 正解者はいませんでしたね〜。"
    if summary and not summary["final"]:
        lines = quiz_ranking_lines(summary["ranking"])
        if lines:
            text += "\n現在の順位：\n" + "\n".join(lines)
    return text


def quiz_final_ranking_text(summary: dict) -> str:
    """総合順位は、正解・解説とは区切って独立したメッセージで出す。"""
    lines = quiz_ranking_lines(summary["ranking"])
    if not lines:
        return "最終ランキング：参加者はいませんでしたね〜。"
    return "最終ランキングですよ〜！\n" + "\n".join(lines)


def quiz_spoken_text(quiz: dict, reason: str, summary: dict | None = None) -> str:
    """読み上げ文。解説（why）は入れない。"""
    right = quiz["answer"]
    result = summary["result"] if summary else stage_state.quiz_result(quiz)
    head = "時間切れですね〜。" if reason == "time" and not result["answered"] else ""
    text = f"{head}正解は {right + 1}番「{quiz['options'][right]}」でした。"
    if result["correct_names"]:
        text += f" 正解は{'、'.join(result['correct_names'])}さんですよ〜！"
    elif result["answered"]:
        text += " 正解者はいませんでしたね〜。"
    if summary and summary["ranking"]:
        top = summary["ranking"][0]
        if summary["final"]:
            text += f" 最終結果は、{top['name']}さんが{top['score']}点で優勝ですよ〜！"
        else:
            text += f" 現在の1位は{top['name']}さん、{top['score']}点ですよ〜。"
    return text


def quiz_finish_meta(summary: dict) -> dict:
    """1問終了時の画面用データ（正解・解説・順位カード）。"""
    quiz = summary["quiz"]
    result = summary["result"]
    return {"on": False, "q": quiz["q"], "options": quiz["options"],
            "answer": quiz["answer"], "why": quiz["why"],
            "reason": summary["reason"], "choices": result["choices"],
            "set_id": summary["set_id"],
            "question_no": summary["question_no"],
            "total_questions": summary["total_questions"],
            "max_points": summary["max_points"], "final": summary["final"],
            "ranking": [{k: v for k, v in row.items() if k != "user_key"}
                        for row in summary["ranking"][:stage_service.QUIZ_RANKING_LIMIT]],
            "total_players": len(summary["ranking"]),
            "next_in": summary["next_in"]}


def quiz_question_text(quiz: dict) -> str:
    lines = "\n".join(f"{i + 1}番 {o}" for i, o in enumerate(quiz["options"]))
    return (f"クイズですよ〜！第{quiz['question_no']}問／{quiz['total_questions']}問"
            f"（最大{quiz['max_points']}点）\n{quiz['q']}\n{lines}\n"
            "20秒以内に答えてくださいね〜。Discordでは番号（1〜4）を書いても参戦できますよ〜。速く正解するほど点が高くなりますよ〜。")


# クイズの出題先（Discordへ問題を出す関数）。セットの間だけ保持する。
_quiz_post_question = None
_quiz_finish_lock = asyncio.Lock()


def quiz_question_spoken_text(quiz: dict) -> str:
    spoken = " ".join(f"{i + 1}番は{o}。" for i, o in enumerate(quiz["options"]))
    return f"第{quiz['question_no']}問ですよ〜。{quiz['q']} {spoken}"


def quiz_voice_sentences(quiz: dict) -> list[str]:
    """出題の読み上げ文を、画面が1文ずつ取りに来る形に分ける。"""
    return [part["text"] for part in parse_emotions(quiz_question_spoken_text(quiz))]


def _next_quiz_voice_texts(quiz: dict) -> list[str]:
    """解いている間に先に作る音声：この問の正解発表の頭と、次の問題文。"""
    texts = [f"正解は {quiz['answer'] + 1}番「{quiz['options'][quiz['answer']]}」でした。"]
    quiz_set = stage_state.quiz_set or {}
    items = quiz_set.get("items") or []
    index = int(quiz.get("question_no") or 1)   # 次問は0始まりでこの位置
    if index < len(items):
        texts += quiz_voice_sentences({**items[index], "question_no": index + 1})
    return texts


def _present_quiz_question(quiz: dict) -> None:
    """1問をサイト側へすぐ出す（チャット・読み上げ・舞台）。Discordは別。"""
    bot_say(quiz_question_text(quiz), spoken_text=quiz_question_spoken_text(quiz),
            meta={"quiz": "question"})
    stage_event("quiz", "", {"on": True, **stage_state.quiz_view(time.time())})
    # 解いている間に、正解発表と次の問題の音声を先に生成しておく
    _background(prewarm_tts(_next_quiz_voice_texts(quiz), stage_state.is_crazy(time.time())))


async def _post_quiz_question_to_discord(quiz: dict) -> None:
    """1問をDiscordへ出す。遅くても・失敗してもクイズ進行は止めない。

    以前は開始処理がDiscord投稿（送信＋番号リアクション4件）を待ち切って
    から締め切りタイマーを張っていたため、Discordが遅いとアプリ側が
    止まったように見え、回答時間も削られていた。いまは後ろで出し、
    上限時間で打ち切る。出題メッセージ自体が送れたあとのリアクション
    失敗では、同じ問題をもう一度出さない（bot側で分けてある）。
    """
    post = _quiz_post_question or discord_bridge.get("post_quiz_question")
    if post:
        try:
            posted = await asyncio.wait_for(post(quiz),
                                            timeout=ANNOUNCE_SEND_TIMEOUT)
            if posted:
                return
        except Exception as e:
            print(f"[クイズ] Discordへの出題に失敗しました: {e!r}", flush=True)
            return   # 送れたかどうか分からないときは二重出題しない
    # 橋渡しが無い環境では、Discordへは最初の1問だけ出す（毎問書かない）。
    if quiz.get("question_no") == 1:
        await announce_to_discord(quiz_question_text(quiz))


async def _announce_quiz_question(quiz: dict) -> None:
    """互換用：サイト表示とDiscord出題の両方を行う。"""
    _present_quiz_question(quiz)
    await _post_quiz_question_to_discord(quiz)


async def start_quiz_from_web(user_key: str | None = None, post_question=None,
                              starter_name: str | None = None,
                              starter_avatar: str | None = None) -> dict:
    """7問セットを開始する。Discord経由でもサイト経由でもここを通す。

    まず7問を決め、1問目の音声生成が終わってから問題を出して
    締め切りタイマーを張る（読み上げ待ちで回答時間が削れない）。
    解いている間に次の問題等の音声を先に生成する。Discord出題は
    後ろで出すので、開始ボタンの応答はDiscord投稿を待たない。
    音声生成が失敗・時間切れでもクイズ自体は始める。
    """
    global _quiz_post_question
    items = stage_service.parse_quiz_csv(bot_drive.get_text("quiz.csv") or "")
    now = time.time()
    quiz = stage_state.start_quiz_set(
        now, items, participants=stage_state.participants(now, [user_key]),
        participant_names={user_key: starter_name} if user_key and starter_name else None,
        participant_avatars={user_key: starter_avatar} if user_key and starter_avatar else None)
    _quiz_post_question = post_question
    if stage_state.quiz_set is not None:
        stage_state.quiz_set["phase"] = "preparing"   # 音声ができるまで問題を出さない
    try:
        await asyncio.wait_for(prewarm_tts(quiz_voice_sentences(quiz)),
                               timeout=QUIZ_VOICE_PREWARM_TIMEOUT)
    except Exception as e:
        print(f"[クイズ] 1問目の音声の先行生成に失敗しました: {e!r}", flush=True)
    if stage_state.quiz_set is not None:
        stage_state.quiz_set["phase"] = "question"
    started = time.time()
    quiz["started_at"] = started
    quiz["ends_at"] = started + quiz.get("duration", stage_service.QUIZ_SECONDS)
    _present_quiz_question(quiz)
    _schedule_quiz_finish(quiz)
    _background(_post_quiz_question_to_discord(quiz))
    return quiz


def _schedule_quiz_finish(quiz: dict) -> None:
    task = asyncio.create_task(
        _finish_quiz_later(quiz["set_id"], quiz["question_no"],
                           quiz["ends_at"] - time.time()))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def _finish_quiz_later(set_id: str, question_no: int, delay: float) -> None:
    await asyncio.sleep(max(delay, 0))
    quiz = stage_state.quiz
    if quiz and quiz.get("set_id") == set_id and quiz.get("question_no") == question_no:
        await finish_quiz_now("time")


async def finish_quiz_now(reason: str = "time") -> bool:
    """いまの1問を締めて正解と順位を出し、5秒後に次問へ進める。"""
    async with _quiz_finish_lock:
        summary = stage_state.finish_quiz_question(time.time(), reason)
        if not summary:
            return False
        quiz = summary["quiz"]
        stage_event("quiz", "", quiz_finish_meta(summary))
        text = quiz_result_text(quiz, reason, summary)
        ranking_text = None
        if summary["final"]:
            ranking_text = quiz_final_ranking_text(summary) + await quiz_set_payout(summary)
        bot_say(text, spoken_text=quiz_spoken_text(quiz, reason, summary),
                meta={"quiz": "explain"})
        if ranking_text:
            # 総合順位は区切って別メッセージ（アプリ側もDiscord側も同じ順番）
            bot_say(ranking_text, spoken_text="")
        # 次問／終了のタイマーを先に張り、Discordへの結果発表は後ろで出す
        # （投稿が遅いと合間5秒が削れて進行が止まったように見えるため）
        if summary["final"]:
            _background(_close_quiz_set_later(summary["set_id"]))
        else:
            _background(_advance_quiz_later(summary["set_id"]))
        async def announce_result():
            # Discord側は最小限に: 途中結果・順位は出題メッセージを編集して
            # 見せ、新しいメッセージは最終ランキングだけにする。
            # （アプリ側のチャット・順位カードは従来どおり毎問出す）
            post_result = discord_bridge.get("post_quiz_result")
            if post_result:
                try:
                    await asyncio.wait_for(
                        post_result(text, final=bool(summary["final"])),
                        timeout=ANNOUNCE_SEND_TIMEOUT)
                except Exception as e:
                    print(f"[クイズ] Discordへの結果表示に失敗しました: {e!r}", flush=True)
            elif summary["final"]:
                await announce_to_discord(text)
            if ranking_text:
                await announce_to_discord(ranking_text)
        _background(announce_result())
        return True


async def _advance_quiz_later(set_id: str) -> None:
    """合間の5秒（順位カード）が過ぎたら次の問題を出す。"""
    await asyncio.sleep(stage_service.QUIZ_INTERMISSION_SECONDS)
    quiz_set = stage_state.quiz_set
    if not quiz_set or quiz_set["event_id"] != set_id:
        return
    quiz = stage_state.advance_quiz_set(time.time())
    if quiz:
        _present_quiz_question(quiz)
        _schedule_quiz_finish(quiz)
        _background(_post_quiz_question_to_discord(quiz))


async def _close_quiz_set_later(set_id: str) -> None:
    """最終ランキングを見せ終わったらセットを閉じる。"""
    global _quiz_post_question
    await asyncio.sleep(stage_service.QUIZ_REVEAL_SECONDS)
    quiz_set = stage_state.quiz_set
    if quiz_set and quiz_set["event_id"] == set_id:
        stage_state.advance_quiz_set(time.time())
        _quiz_post_question = None


def maybe_finish_quiz_early() -> None:
    """全員が選択済みなら、制限時間を待たずに終了させる。"""
    if stage_state.quiz_all_answered(time.time()):
        task = asyncio.create_task(finish_quiz_now("all"))
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)


async def start_oogiri_from_web(user_key: str | None = None) -> None:
    start = discord_bridge.get("start_oogiri")
    if start and await start(user_key):
        return
    items = stage_service.parse_oogiri(bot_drive.get_text("oogiri.txt") or "")
    now = time.time()
    oogiri = stage_state.start_oogiri(now, items,
                                      participants=stage_state.participants(now, [user_key]))
    said = bot_say(f"大喜利ですよ〜。お題は、{stage_service.oogiri_plain(oogiri['prompt'])}")
    set_oogiri_prompt_chat(said.get("chat"))
    stage_event("oogiri", "", {"on": True, **stage_state.oogiri_view(time.time())})
    asyncio.create_task(_finish_oogiri_local(oogiri["ends_at"] - time.time()))


async def finish_oogiri_now(reason: str = "time") -> bool:
    """大喜利を終わらせて採点・発表する。bot 経由で始めた分は bot 側に任せる。"""
    finish = discord_bridge.get("finish_oogiri")
    if finish:
        return bool(await finish(reason))
    return await _finish_oogiri_now_local(reason)


async def oogiri_result(oogiri: dict) -> tuple[str, str | None]:
    """大喜利の結果文と、一番良かった回答の利用者キー（S-coin配布用）。"""
    keys = list(oogiri["answers"].keys())
    answers = list(oogiri["answers"].values())
    if not answers:
        return "回答はありませんでしたね〜。", None
    best = None
    if len(answers) > 1:
        try:
            best = await stage_judge_oogiri(oogiri["prompt"], answers)
        except Exception as e:
            print(f"[大喜利] 採点できませんでした: {e!r}", flush=True)
    if best is None:
        best = random.randrange(len(answers))
    a = answers[best]
    return f"一番良かった回答は、{a['name']}さんの「{a['text']}」ですよ〜！", keys[best]


async def oogiri_result_text(oogiri: dict) -> str:
    text, _best_key = await oogiri_result(oogiri)
    return text


async def _finish_oogiri_now_local(reason: str = "time") -> bool:
    oogiri = stage_state.end_oogiri()
    if not oogiri:
        return False
    text = await oogiri_finish_text(oogiri)
    note_oogiri_result(oogiri["prompt"], text)
    stage_event("oogiri", "", {"on": False, "prompt": oogiri["prompt"],
                               "reason": reason, "result_text": text})
    bot_say(text)
    await announce_to_discord(text)
    return True


async def _finish_oogiri_local(delay: float) -> None:
    await asyncio.sleep(max(delay, 0))
    if stage_state.oogiri:
        await _finish_oogiri_now_local("time")


def maybe_finish_oogiri_early() -> None:
    """全員が回答済みなら、制限時間を待たずに終了させる。"""
    if stage_state.oogiri_all_answered(time.time()):
        task = asyncio.create_task(finish_oogiri_now("all"))
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)


async def start_poll_from_web(question: str, options: list) -> dict:
    poll = stage_state.start_poll(time.time(), question, options)
    view = stage_state.poll_view(time.time())
    stage_event("poll", "", {"on": True, **view})
    text = f"投票ですよ〜。{poll['q']}（{' / '.join(poll['options'])}）"
    bot_say(text)
    announce_later(text)
    asyncio.create_task(_finish_poll_local(poll["ends_at"] - time.time()))
    return view


async def _finish_poll_local(delay: float) -> None:
    await asyncio.sleep(max(delay, 0))
    counts = stage_state.poll_counts()
    poll = stage_state.end_poll()
    if not poll:
        return
    stage_event("poll", "", {"on": False, "q": poll["q"], "options": poll["options"],
                             "counts": counts})
    best = max(range(len(counts)), key=lambda i: counts[i]) if counts else 0
    text = f"投票の結果ですよ〜。「{poll['options'][best]}」が{counts[best]}票で一番でしたね〜。"
    bot_say(text)
    await announce_to_discord(text)


def _superchat_response(poster: Poster, amount, unit: str = "円") -> web.Response:
    """スパチャを受け付けて、その応答を返す。受け付けられないときは StageError。

    エラーのステータスは経路で違う（入力欄からは 429、＋メニューからは
    409）ので、ここでは捕まえず、呼び出し側で決める。
    """
    result, sc_text = stage_superchat(poster.user_key, poster.name, amount, unit=unit)
    chat = chat_add(ai_display_name(), sc_text, app=True, src="web")
    announce_later(sc_text)
    return web.json_response({"ok": True, "kind": "superchat", "gauge": result["gauge"],
                              "chat": chat, "stage": stage_snapshot(),
                              "superchat": result, "scoin": scoin_view(poster)})


def _topic_gate(poster: Poster) -> web.Response | None:
    """話題提供を始めてよいか。止めるならその応答、よければ None。

    イベント中は割り込ませず、連打は利用者ごとに間引く。予算も確かめる。
    順番は従来どおり（イベント → 連打 → 予算）。
    """
    if stage_state.active_event(time.time()):
        return json_error("今はイベント中ですよ〜。終わってからにしてくださいね〜", 409)
    if not topic_limiter.allow(poster.user_key, time.time()):
        return json_error("少し待ってくださいね〜", 429)
    return _budget_error()


def _topic_reply_response(reply: dict, entry: dict | None = None) -> web.Response:
    """話題提供の返事の応答。entry は入力欄から頼んだときの自分の発言。"""
    body = {"ok": True, "kind": "topic", "id": reply["id"],
            "reply": reply["text"], "sentences": reply["sentences"],
            "crazy": reply["crazy"]}
    if entry is not None:
        body["chat"] = entry
    body["reply_chat"] = reply.get("chat")
    body["stage"] = stage_snapshot()
    return web.json_response(body)


async def _beta_post_reaction(poster: Poster, text: str) -> web.Response:
    """絵文字ちょうど1文字 → リアクションだけ。

    アプリ側チャットにも同期チャンネルにも出さない（絵文字が縦に並んで
    邪魔なため）。通常発言の連投制限とは別枠にし、連打で429にしない
    （上限を超えた分はエラーにせず静かに間引く。本人の画面では即座に浮かぶ）。
    """
    if not reaction_limiter.allow(poster.user_key, time.time()):
        return web.json_response({"ok": True, "kind": "reaction", "throttled": True,
                                  "gauge": stage_state.gauge_value(time.time())})
    try:
        result = stage_react(poster.user_key, poster.name, text)
    except stage_service.StageError as e:
        return json_error(str(e), 429)
    return web.json_response({"ok": True, "kind": "reaction", "gauge": result["gauge"],
                              "throttled": bool(result.get("throttled"))})


def _beta_post_superchat(poster: Poster, text: str) -> web.Response:
    """数字だけ → スパチャ。"""
    try:
        return _superchat_response(poster, text)
    except stage_service.StageError as e:
        return json_error(str(e), 429)


async def _beta_post_topic(poster: Poster, text: str) -> web.Response:
    """「!話題」→ 話題提供。自分の発言はチャットと同期チャンネルに出す。"""
    if (error := _topic_gate(poster)) is not None:
        return error
    entry = chat_add(poster.name, text, avatar=poster.avatar, color=poster.color, src="web")
    post_to_discord_later(poster.name, text, poster.avatar, entry=entry, color=poster.color)
    try:
        reply = await beta_reply(None, None, force_topic=True)
    except Exception as e:
        return _ai_error(e)
    announce_later(reply["text"])
    return _topic_reply_response(reply, entry)


async def _beta_post_stage_command(poster: Poster, text: str, vote) -> web.Response:
    """「!クイズ」「!大喜利」「!投票 …」→ 舞台のイベントを始める。"""
    entry = chat_add(poster.name, text, avatar=poster.avatar, color=poster.color, src="web")
    post_to_discord_later(poster.name, text, poster.avatar, entry=entry, color=poster.color)
    try:
        if vote:
            await start_poll_from_web(*vote)
        elif "クイズ" in text:
            await start_quiz_from_web(poster.user_key, starter_name=poster.name,
                                      starter_avatar=poster.avatar)
        else:
            await start_oogiri_from_web(poster.user_key)
    except stage_service.StageError as e:
        return json_error(str(e), 409)
    # 舞台の今の様子も返す（次のポーリングを待たずにクイズ等を出せる）
    return web.json_response({"ok": True, "kind": "command", "chat": entry,
                              "stage": stage_snapshot()})


def _beta_post_oogiri_answer(poster: Poster, text: str, reply_to) -> web.Response:
    """大喜利の受付中の投稿 → 回答として集める（AI は返事しない）。

    お題への返信の形にし、Discord 側でもお題メッセージへの返信として出す。
    返信先が指定されていなくても、お題に付けた回答として扱う。
    """
    prompt_chat = (stage_state.oogiri or {}).get("prompt_chat")
    if not reply_to and prompt_chat:
        reply_to = prompt_chat
    entry = chat_add(poster.name, text, avatar=poster.avatar, color=poster.color,
                     src="web", reply_to=reply_to)
    accepted = stage_state.submit_oogiri(poster.user_key, poster.name, text, time.time())
    stage_comment(poster.name, text, poster.user_key, src="web")
    post_to_discord_later(poster.name, text, poster.avatar, entry=entry,
                          reply_discord_id=(reply_to or {}).get("discord_id"),
                          color=poster.color)
    if accepted:
        maybe_finish_oogiri_early()   # 全員回答なら制限時間を待たずに終了
    return web.json_response({"ok": True, "kind": "oogiri_answer", "chat": entry,
                              "accepted": accepted, "stage": stage_snapshot()})


def _beta_post_silent(poster: Poster, text: str, reply_to) -> web.Response:
    """「-」独り言・「#」見出し：櫻井は反応せず、表示だけする。

    「-」は取り外した形でコメント・アプリのチャット・Discordへ出す。
    「#」は見出しのまま出す（アプリ側はDiscord標準の大きさで描く）。
    """
    display = chat_sync.silent_display_text(text)
    if not display:
        return json_error("入力が空です", 400)
    greeting = stage_greet(poster.name)
    if greeting:
        announce_later(greeting)
    entry = chat_add(poster.name, display, avatar=poster.avatar,
                     color=poster.color, src="web", reply_to=reply_to)
    stage_comment(poster.name, display, poster.user_key, src="web")
    post_to_discord_later(poster.name, display, poster.avatar, entry=entry,
                          reply_discord_id=(reply_to or {}).get("discord_id"),
                          color=poster.color)
    return web.json_response({"ok": True, "kind": "silent", "chat": entry})


async def _beta_post_chat(request: web.Request, poster: Poster, text: str,
                          reply_to) -> web.Response:
    """通常の発言：同期チャンネルへ出し、櫻井が反応して、返事も同期チャンネルへ書く。"""
    if len(text) > MAX_CHAT_CHARS:
        return json_error(f"{MAX_CHAT_CHARS}文字までです", 400)
    if (error := _talk_gate(request)) is not None:
        return error
    greeting = stage_greet(poster.name)   # チャット一覧への追加は stage_greet が行う
    # 挨拶と返事は意味の切れ目で区切り、別メッセージで順番に出す
    # 同期チャンネルへの投稿は返事の生成と並行に行う（直列に待つと、
    # Webhook が遅いときに画面の応答まで遅れて無反応に見える）
    post_task = post_to_discord_later(poster.name, text, poster.avatar,
                                      reply_discord_id=(reply_to or {}).get("discord_id"),
                                      color=poster.color)
    stage_comment(poster.name, text, poster.user_key, src="web")   # 弾幕にも流す
    try:
        entry = await beta_reply(poster.name, text, is_crazy(text),
                                 avatar=poster.avatar, color=poster.color,
                                 reply_to=reply_to)
    except Exception as e:
        if greeting:
            announce_later(greeting)
        _refund_use(request)
        return _ai_error(e)
    # Discord へ出した自分の発言のIDを、チャット側にも付ける（返信先にできるように）
    user_chat = entry.get("user_chat")
    if user_chat and post_task.done() and not post_task.cancelled():
        sent_id = post_task.result()
        if sent_id and str(sent_id).isdigit():
            user_chat["discord_id"] = str(sent_id)
    if greeting:
        announce_later(greeting)
    announce_later(entry["text"])
    return web.json_response({
        "ok": True, "kind": "chat", "id": entry["id"], "reply": entry["text"],
        "sentences": entry["sentences"], "crazy": entry["crazy"],
        "remaining": remaining_for(request),
        # 自分の発言と返事は、次のポーリングを待たずにチャットへ出せるよう返す
        "chat": entry.get("user_chat"), "reply_chat": entry.get("chat"),
    })


async def beta_post(request: web.Request) -> web.Response:
    """Discord風画面の入力欄からの投稿。同期チャンネルへ出し、櫻井が反応する。

    「-」始まりと「#」始まりは櫻井が反応せず、「-」は外した形で
    コメント・アプリのチャット・Discordへ出す。絵文字だけ・数字だけ・
    !クイズ / !大喜利 / !投票 は舞台の遊びとして扱い、AI の回数は使わない。

    経路の判定だけをここに置き、各経路の中身は上の _beta_post_* に分けた。
    判定の順番（絵文字は連投制限の前、など）は従来どおり。
    """
    data = await request.json()
    text = chat_sync.clean_text(data.get("text"), chat_sync.TEXT_LIMIT)
    if not text:
        return json_error("入力が空です", 400)
    poster = await poster_identity_async(request, data)
    stage_state.note_presence(poster.user_key, poster.name, time.time(), avatar=poster.avatar)
    reply_to = reply_quote(find_reply_target(data))
    if stage_service.is_emoji_only(text):
        return await _beta_post_reaction(poster, text)

    if not post_limiter.allow(poster.user_key, time.time()):
        wait = post_limiter.retry_after(poster.user_key, time.time())
        return json_error(f"少し待ってくださいね〜（あと{wait}秒）", 429)

    if chat_sync.is_silent(text):
        return _beta_post_silent(poster, text, reply_to)

    if re.fullmatch(r"0|[1-9]\d{0,4}", text):
        return _beta_post_superchat(poster, text)

    # 舞台のコマンド
    vote = chat_sync.parse_vote_command(text)
    if text in ("!話題", "！話題"):
        return await _beta_post_topic(poster, text)
    if vote or text in ("!クイズ", "！クイズ", "!大喜利", "！大喜利"):
        return await _beta_post_stage_command(poster, text, vote)

    if stage_state.oogiri_view(time.time()):
        return _beta_post_oogiri_answer(poster, text, reply_to)

    return await _beta_post_chat(request, poster, text, reply_to)


# ===== ＋メニューと絵文字ボタンからの舞台操作 =====
# アクションごとにハンドラを分け、stage_action は制限と振り分けだけを持つ。
# StageError（409）と入力の型違い（400）の扱いは stage_action 側で共通。

async def _stage_action_react(poster: Poster, data: dict) -> web.Response:
    result = stage_react(poster.user_key, poster.name, str(data.get("emoji", "👍")))
    return web.json_response({"ok": True, "gauge": result["gauge"],
                              "throttled": bool(result.get("throttled"))})


async def _stage_action_superchat(poster: Poster, data: dict) -> web.Response:
    return _superchat_response(poster, str(data.get("amount", "")))


async def _stage_action_topic(poster: Poster, data: dict) -> web.Response:
    if (error := _topic_gate(poster)) is not None:
        return error
    category = str(data.get("category") or "") or None
    if category not in topic_service.CATEGORY_WEIGHTS:
        category = None
    try:
        reply = await beta_reply(None, None, force_topic=True, topic_category=category)
    except Exception as e:
        return _ai_error(e)
    announce_later(reply["text"])
    return _topic_reply_response(reply)


async def _stage_action_quiz(poster: Poster, data: dict) -> web.Response:
    await start_quiz_from_web(poster.user_key, starter_name=poster.name,
                                      starter_avatar=poster.avatar)
    return web.json_response({"ok": True, "stage": stage_snapshot()})


async def _stage_action_oogiri(poster: Poster, data: dict) -> web.Response:
    await start_oogiri_from_web(poster.user_key)
    return web.json_response({"ok": True, "stage": stage_snapshot()})


async def _stage_action_poll(poster: Poster, data: dict) -> web.Response:
    question = str(data.get("question", "")).strip()
    options = data.get("options") or []
    if not isinstance(options, list):
        return json_error("選択肢が違います", 400)
    view = await start_poll_from_web(question, [str(o) for o in options])
    return web.json_response({"ok": True, "poll": view})


async def _stage_action_poll_vote(poster: Poster, data: dict) -> web.Response:
    poll = stage_state.poll
    first_vote = bool(poll) and poster.user_key not in poll.get("votes", {})
    view = stage_state.vote_poll(poster.user_key, int(data.get("index", -1)),
                                 time.time(), name=poster.name)
    if view is None:
        return json_error("投票は終わっていますね〜", 409)
    if first_vote and poll:
        await scoin.ledger.ensure_loaded()
        now = time.time()
        event_id = poll.get("event_id") or "poll-unknown"
        scoin.ledger.award(poster.user_key, poster.name, scoin.POLL_VOTE,
                           "poll_vote", f"{event_id}:{poster.user_key}:reward",
                           now, cap_category="poll", event_id=event_id)
    stage_event("poll", "", {"on": True, **view})
    return web.json_response({"ok": True, "poll": view, "scoin": scoin_view(poster)})


async def _stage_action_quiz_answer(poster: Poster, data: dict) -> web.Response:
    # クイズはKahoot式スコア自体がS-coin報酬（賭ける要素はない）
    index = int(data.get("index", -1))
    accepted = stage_state.answer_quiz(poster.user_key, poster.name, index,
                                       time.time(), avatar=poster.avatar)
    if not accepted:
        return json_error("答えは受け付けていませんね〜", 409)
    # 正解かどうかは終了後にだけ出す（回答中に漏らさない）
    maybe_finish_quiz_early()   # 全員選択なら制限時間を待たずに終了
    return web.json_response({"ok": True, "selected": index,
                              "stage": stage_snapshot(),
                              "scoin": scoin_view(poster)})


async def _stage_action_scoin_me(poster: Poster, data: dict) -> web.Response:
    """S-coinパネル用。ログイン済みなら口座を用意して残高・履歴・ランキングを返す。"""
    await scoin.ledger.ensure_loaded()
    uid = scoin.discord_user_id(poster.user_key)
    if uid:
        try:
            scoin.ledger.ensure_account(uid, poster.name, time.time())
        except scoin.ScoinError as e:
            return json_error(str(e), 503)
    return web.json_response({"ok": True, "scoin": scoin_view(poster)})


async def _stage_action_superchat_scoin(poster: Poster, data: dict) -> web.Response:
    """S-coinでスパチャする（10／50／100 S。従来の円スパチャはそのまま残す）。"""
    await scoin.ledger.ensure_loaded()
    try:
        amount = scoin.whole_amount(data.get("amount"))
    except scoin.ScoinError as e:
        return json_error(str(e), 400)
    uid = scoin.discord_user_id(poster.user_key)
    if uid is None:
        return json_error("S-coinスパチャにはDiscordログインが必要ですよ〜", 409)
    # 先に残高と額だけ確かめ、カードが出せたら引き落とす
    # （イベント中・連投制限で弾かれたときにS-coinだけ減らないように）
    try:
        balance = scoin.ledger.ensure_account(uid, poster.name, time.time()).balance
    except scoin.ScoinError as e:
        return json_error(str(e), 503)
    if amount not in scoin.SUPERCHAT_AMOUNTS:
        return json_error("S-coinスパチャは10／50／100 Sから選んでくださいね〜", 409)
    if balance < amount:
        return json_error(f"S-coinが足りませんね〜（残高 {balance} S）", 409)
    response = _superchat_response(poster, amount, unit="S-coin")
    scoin.ledger.spend_superchat(
        poster.user_key, poster.name, amount, time.time(),
        f"superchat:{poster.user_key}:{int(time.time() * 1000)}")
    # 引き落とし後の残高で応答を作り直す
    body = json.loads(response.body)
    body["scoin"] = scoin_view(poster)
    return web.json_response(body)


_STAGE_ACTION_HANDLERS = {
    "react": _stage_action_react,
    "superchat": _stage_action_superchat,
    "topic": _stage_action_topic,
    "quiz": _stage_action_quiz,
    "oogiri": _stage_action_oogiri,
    "poll": _stage_action_poll,
    "poll_vote": _stage_action_poll_vote,
    "quiz_answer": _stage_action_quiz_answer,
    "scoin_me": _stage_action_scoin_me,
    "superchat_scoin": _stage_action_superchat_scoin,
}


async def stage_action(request: web.Request) -> web.Response:
    """＋メニューと絵文字ボタンからの舞台操作。"""
    data = await request.json()
    action = str(data.get("action", ""))
    poster = await poster_identity_async(request, data)
    stage_state.note_presence(poster.user_key, poster.name, time.time(), avatar=poster.avatar)
    # リアクションは連打が前提なので別枠（超えた分は429にせず間引く）
    if action == "react":
        if not reaction_limiter.allow(poster.user_key, time.time()):
            return web.json_response({"ok": True, "throttled": True,
                                      "gauge": stage_state.gauge_value(time.time())})
    elif not action_limiter.allow(poster.user_key, time.time()):
        return json_error("少し待ってくださいね〜", 429)
    handler = _STAGE_ACTION_HANDLERS.get(action)
    if handler is None:
        return json_error("知らない操作です", 400)
    try:
        return await handler(poster, data)
    except stage_service.StageError as e:
        return json_error(str(e), 409)
    except (TypeError, ValueError):
        return json_error("入力が違います", 400)


# ===== Discord ログイン（OAuth2、任意。アクセスキーは今まで通り必須） =====

async def auth_config(request: web.Request) -> web.Response:
    guild_known = bool(DISCORD_GUILD_ID)
    if not guild_known:
        sync_guild_id = discord_bridge.get("sync_guild_id")
        try:
            guild_known = bool(sync_guild_id and sync_guild_id())
        except Exception:
            guild_known = False
    return web.json_response({"discord_login": oauth_enabled(), "guild": guild_known})


async def auth_me(request: web.Request) -> web.Response:
    identity = await enrich_identity(identity_from_request(request))
    return web.json_response({"identity": identity})


async def auth_discord_start(request: web.Request) -> web.Response:
    if not oauth_enabled():
        return json_error("Discordログインは設定されていません", 404)
    state = secrets.token_urlsafe(24)
    scopes = "identify guilds.members.read"   # サーバーでの名前を読むため
    params = {
        "client_id": DISCORD_CLIENT_ID,
        "redirect_uri": DISCORD_REDIRECT_URI,
        "response_type": "code",
        "scope": scopes,
        "state": state,
    }
    response = web.HTTPFound("https://discord.com/oauth2/authorize?" + urlencode(params))
    response.set_cookie("discord_oauth_state", state, max_age=600, httponly=True,
                        samesite="Lax", secure=request.scheme == "https")
    return response


async def _discord_profile(session, headers):
    """Discord の本人情報を返す。部活サーバーの設定があれば、そのサーバーでの名前も使う。失敗時は (None, 応答)。"""
    async with session.get("https://discord.com/api/users/@me", headers=headers) as resp:
        if resp.status != 200:
            return None, _discord_error()
        me = await resp.json()
    guild_id = DISCORD_GUILD_ID
    if not guild_id:
        sync_guild_id = discord_bridge.get("sync_guild_id")
        try:
            guild_id = str(sync_guild_id() or "") if sync_guild_id else ""
        except Exception:
            guild_id = ""
    if guild_id:
        url = f"https://discord.com/api/users/@me/guilds/{guild_id}/member"
        async with session.get(url, headers=headers) as resp:
            if resp.status != 200:
                # 環境変数で制限しているときだけ弾く。同期サーバーから
                # 推測した場合は、引けなければ全体名のまま進める
                if DISCORD_GUILD_ID:
                    return None, json_error("部活サーバーのメンバーだけログインできます", 403)
            else:
                member = await resp.json()
                # サーバーでの名前（ニックネーム）を全体名より優先する
                me["global_name"] = member.get("nick") or me.get("global_name")
                guild_avatar = chat_sync.guild_avatar_url(guild_id, me.get("id"), member.get("avatar"))
                if guild_avatar:
                    me["_avatar_url"] = guild_avatar
    return me, None


def _discord_payload(me):
    avatar = me.get("_avatar_url")
    if not avatar and me.get("avatar"):
        avatar = f"https://cdn.discordapp.com/avatars/{me['id']}/{me['avatar']}.png?size=128"
    return {"id": str(me.get("id", "")),
            "name": chat_sync.guild_display_name(
                me.get("nick"), None, me.get("global_name"), me.get("username")),
            "avatar": chat_sync.safe_avatar_url(avatar),
            "color": chat_sync.safe_color(me.get("color"))}


async def auth_discord_activity(request: web.Request) -> web.Response:
    # アクティビティ内のログイン。SDK の authorize で得た code を、ここでトークンに交換する（リダイレクトは使わない）
    if not oauth_enabled():
        return json_error("Discordログインは設定されていません", 404)
    try:
        data = await request.json()
    except Exception:
        data = {}
    code = str(data.get("code", "")) if isinstance(data, dict) else ""
    if not code:
        return json_error("認可コードがありません", 400)
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
            async with session.post("https://discord.com/api/oauth2/token", data={
                "client_id": DISCORD_CLIENT_ID,
                "client_secret": DISCORD_CLIENT_SECRET,
                "grant_type": "authorization_code",
                "code": code,
            }) as resp:
                if resp.status != 200:
                    return _discord_error()
                access_token = (await resp.json()).get("access_token", "")
            me, err = await _discord_profile(session, {"Authorization": f"Bearer {access_token}"})
            if err:
                return err
    except aiohttp.ClientError:
        return _discord_error()
    payload = await enrich_identity(_discord_payload(me))
    return web.json_response({
        "access_token": access_token,   # SDK の authenticate に渡す（アクティビティ内だけで使う）
        "session": chat_sync.sign_session(payload, OAUTH_STATE_SECRET, time.time(), ttl=REMEMBER_TTL_SECONDS),
        "identity": payload,
    })


async def auth_discord_callback(request: web.Request) -> web.Response:
    if not oauth_enabled():
        return json_error("Discordログインは設定されていません", 404)
    state = request.query.get("state", "")
    if not state or not hmac.compare_digest(state, request.cookies.get("discord_oauth_state", "")):
        return json_error("ログインの確認に失敗しました。もう一度お試しください", 400)
    code = request.query.get("code", "")
    if not code:
        return json_error("ログインがキャンセルされました", 400)
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
            async with session.post("https://discord.com/api/oauth2/token", data={
                "client_id": DISCORD_CLIENT_ID,
                "client_secret": DISCORD_CLIENT_SECRET,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": DISCORD_REDIRECT_URI,
            }) as resp:
                if resp.status != 200:
                    return _discord_error()
                token = (await resp.json()).get("access_token", "")
            me, err = await _discord_profile(session, {"Authorization": f"Bearer {token}"})
            if err:
                return err
    except aiohttp.ClientError:
        return _discord_error()
    payload = await enrich_identity(_discord_payload(me))
    response = web.HTTPFound("/?discord=1")
    response.set_cookie("discord_session",
                        chat_sync.sign_session(payload, OAUTH_STATE_SECRET, time.time(), ttl=REMEMBER_TTL_SECONDS),
                        max_age=REMEMBER_TTL_SECONDS, httponly=True, samesite="Lax",
                        secure=request.scheme == "https")
    response.del_cookie("discord_oauth_state")
    return response


async def beta_loop(app: web.Application) -> None:
    # 誰かが画面を見ている間、会話が止まったら、AI が自分から話題を出す
    while True:
        await asyncio.sleep(15)
        now = time.time()
        if not beta["log"] or now - beta["seen"] > BETA_ACTIVE_SECONDS:
            continue
        if now - beta["at"] < BETA_IDLE_SECONDS or now < beta["auto_next"]:
            continue
        if not model_budget.any_available(WEB_CHAIN):
            continue
        beta["auto_next"] = now + random.uniform(BETA_AUTO_MIN_SECONDS, BETA_AUTO_MAX_SECONDS)
        try:
            await beta_reply(None, None)
        except Exception as e:
            print(f"[β] 自分から話せませんでした: {e!r}", flush=True)


async def topic_loop(app: web.Application) -> None:
    # 話題カードのプールを定期的に補充する（エンジン側で最小間隔と1日上限を持つ）。
    # 失敗しても話題出しは従来方式に落ちるだけなので、ここでは止めない。
    await asyncio.sleep(60)
    while True:
        try:
            added = await topic_engine.refresh(*topic_materials())
            if added:
                print(f"[話題] カードを{added}枚補充しました（プール{topic_engine.pool_size()}枚）", flush=True)
        except Exception as e:
            print(f"[話題] カード補充に失敗しました: {e!r}", flush=True)
        await asyncio.sleep(3600)


async def start_beta(app: web.Application) -> None:
    app["beta_task"] = asyncio.create_task(beta_loop(app))
    app["topic_task"] = asyncio.create_task(topic_loop(app))


DRIVE_LOAD_RETRY_DELAYS = (5, 15, 45)   # 起動時の読み込みに失敗したら、この間隔で再試行する


async def _load_drive_with_retry() -> None:
    # パッケージはデプロイ時（起動時）に読む。失敗しても前のキャッシュで動き続け、
    # 間隔を空けて数回だけ再試行する
    for attempt in range(len(DRIVE_LOAD_RETRY_DELAYS) + 1):
        try:
            await bot_drive.reload()
            _diag("Drive の bot フォルダを読みました（Web）")
            return
        except Exception as e:
            _diag(f"Drive を読めませんでした（Web）: {e!r}")
            if attempt < len(DRIVE_LOAD_RETRY_DELAYS):
                await asyncio.sleep(DRIVE_LOAD_RETRY_DELAYS[attempt])


async def load_drive(app: web.Application) -> None:
    # Discord が 429 などでログインできなくても、Web画面は Drive の package を使えるように、ここでも読む。
    # ポートを開くのを待たせないよう、後ろで読む（画面のリクエストでは読み直さない）
    if not bot_drive.configured():
        return
    app["drive_task"] = asyncio.create_task(_load_drive_with_retry())


# 更新を反映するための読み直し（POST /api/package/reload）。連打で Drive を叩かないよう制限する
PACKAGE_RELOAD_COOLDOWN = 60
_package_reload_state = {"at": 0.0, "running": False}


async def package_reload(request: web.Request) -> web.Response:
    """Drive の bot フォルダを読み直す。アクセスキーはミドルウェアで必須。

    普段の更新は再デプロイ（起動時に読む）か Discord の /load で行い、これは手動の逃げ道。
    """
    if not bot_drive.configured():
        return json_error("Google ドライブの設定がありません", 503)
    if _package_reload_state["running"]:
        return json_error("いま読み直しているところです", 409)
    wait = PACKAGE_RELOAD_COOLDOWN - (time.monotonic() - _package_reload_state["at"])
    if _package_reload_state["at"] and wait > 0:
        return web.json_response(
            {"error": f"少し待ってくださいね〜（あと{int(wait) + 1}秒）", "retry_after": int(wait) + 1},
            status=429)
    _package_reload_state["running"] = True
    _package_reload_state["at"] = time.monotonic()
    try:
        sizes = await bot_drive.reload()
    except bot_drive.BotDriveError as e:
        return _drive_error(e)
    except Exception as e:
        return json_error(f"Drive を読めませんでした: {e}", 502)
    finally:
        _package_reload_state["running"] = False
    return web.json_response({"ok": True, "files": sizes, "counts": bot_drive.stats()})


async def package_manifest(request: web.Request) -> web.Response:
    # Google ドライブの bot フォルダの「package」フォルダの manifest.json（起動時に読んだもの）
    data = bot_drive.get_media("manifest.json")
    if data is None:
        return json_error("パッケージは設定されていません", 404)
    raw_etag = bot_drive.media_etag("manifest.json") or hashlib.sha256(data).hexdigest()
    return _cached_response(request, data, "application/json", raw_etag, CACHE_PRIVATE)


async def quiz_video(request: web.Request) -> web.Response:
    # Drive のボットフォルダ直下の quiz.mp4（クイズ中に流す。必要なときに取る）
    raw_etag = bot_drive.file_etag("quiz.mp4")
    if raw_etag is None:
        return json_error("quiz.mp4 がありません", 404)
    if (not_modified := _not_modified_if_match(request, raw_etag, CACHE_PRIVATE)) is not None:
        return not_modified
    try:
        data = await bot_drive.get_file_async("quiz.mp4")
    except bot_drive.BotDriveError as e:
        return _drive_error(e)
    if data is None:
        return json_error("quiz.mp4 がありません", 404)
    return _cached_response(request, data, "video/mp4", raw_etag, CACHE_PRIVATE)


async def oogiri_bg(request: web.Request) -> web.Response:
    # Drive のボットフォルダ直下の oogiri-bg.png（大喜利中にサイトへ出す背景）
    data = bot_drive.get_file("oogiri-bg.png")
    if data is None:
        return json_error("oogiri-bg.png がありません", 404)
    raw_etag = bot_drive.file_etag("oogiri-bg.png") or hashlib.sha256(data).hexdigest()
    return _cached_response(request, data, "image/png", raw_etag, CACHE_PRIVATE)


def _sniff_content_type(name: str, data: bytes) -> str:
    """拡張子の無い package のファイル（talk、crazy など）の中身から種類を当てる。"""
    guessed = mimetypes.guess_type(name)[0]
    if guessed:
        return guessed
    if len(data) >= 12 and data[4:8] == b"ftyp":
        return "video/mp4"
    if data.startswith(b"\x89PNG"):
        return "image/png"
    if data.startswith(b"\xff\xd8"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"\x1a\x45\xdf\xa3"):
        return "video/webm"
    return "application/octet-stream"


async def package_file(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    raw_etag = bot_drive.media_etag(name)
    if raw_etag is None:
        # 知らないファイルでも Drive は読み直さない（更新は再デプロイ・/load・reload で）
        return json_error("そのファイルはありません", 404)
    # Drive から取る前に 304 で済ませる
    if (not_modified := _not_modified_if_match(request, raw_etag, CACHE_PRIVATE)) is not None:
        return not_modified
    try:
        data = await bot_drive.get_media_async(name)
    except bot_drive.BotDriveError as e:
        return _drive_error(e)
    if data is None:
        return json_error("そのファイルはありません", 404)
    return _cached_response(request, data, _sniff_content_type(name, data), raw_etag, CACHE_PRIVATE)


# 読み上げ音声のキャッシュ。クイズでは問題文などを先に生成しておき、
# 画面が取りに来たときにすぐ返せるようにする（同じ文は作り直さない）。
TTS_CACHE_LIMIT = 64
QUIZ_VOICE_PREWARM_TIMEOUT = 20.0   # 1問目の音声を待つ上限（超えたら開始する）
_tts_cache: OrderedDict = OrderedDict()
_tts_tasks: dict = {}


async def _generate_tts_bytes(text: str, crazy: bool, emotion) -> bytes:
    stream = await fish_async.tts.stream(
        text=tts_prefix(crazy, emotion) + text,
        reference_id=FISH_REFERENCE_ID,
        format="mp3",
        model=FISH_MODEL,
        speed=tts_speed(crazy),
    )
    chunks = []
    async for chunk in stream:
        chunks.append(chunk)
    return b"".join(chunks)


async def get_tts_audio(text: str, crazy: bool = False, emotion=None) -> bytes:
    """音声を返す。生成済み・生成中ならそれを使い、二重に生成しない。"""
    text = cut_at_sentence(str(text or "").strip(), TTS_CHAR_LIMIT)
    if not text:
        raise ValueError("読み上げる文字がありません")
    emotion = str(emotion) if emotion else None
    key = (text, bool(crazy), emotion)
    if key in _tts_cache:
        _tts_cache.move_to_end(key)
        return _tts_cache[key]
    task = _tts_tasks.get(key)
    if task is None:
        task = asyncio.create_task(_generate_tts_bytes(text, bool(crazy), emotion))
        _tts_tasks[key] = task
    try:
        data = await asyncio.shield(task)
    finally:
        if task.done() and _tts_tasks.get(key) is task:
            del _tts_tasks[key]
    _tts_cache[key] = data
    while len(_tts_cache) > TTS_CACHE_LIMIT:
        _tts_cache.popitem(last=False)
    return data


async def prewarm_tts(texts, crazy: bool = False) -> None:
    """文の音声を先に生成してキャッシュへ入れる。失敗した分は捨てる。"""
    await asyncio.gather(*(get_tts_audio(t, crazy) for t in texts if str(t or "").strip()),
                         return_exceptions=True)


async def tts(request: web.Request) -> web.Response:
    data = await request.json()
    if not str(data.get("text", "")).strip():
        return json_error("読み上げる文字がありません", 400)
    try:
        audio = await get_tts_audio(data.get("text"), bool(data.get("crazy")),
                                    data.get("emotion"))
    except Exception as e:
        return json_error(f"音声の生成に失敗しました: {e}", 502)
    return web.Response(body=audio, content_type="audio/mpeg")


async def filler(request: web.Request) -> web.Response:
    if not filler_audio.get("data"):
        raise web.HTTPNotFound()
    return web.Response(body=filler_audio["data"], content_type="audio/mpeg")


async def _make_filler() -> None:
    try:
        # Fish の応答が遅くても止まらないように、時間の上限を付ける
        filler_audio["data"] = await asyncio.wait_for(
            asyncio.to_thread(
                fish_client.tts.convert,
                text=FILLER_TEXT,
                reference_id=FISH_REFERENCE_ID,
                format="mp3",
                model=FISH_MODEL,
            ),
            timeout=30,
        )
    except Exception as e:
        print(f"相づちの音声を作れませんでした: {e}")


async def load_filler(app: web.Application) -> None:
    # 再起動の後も、今日の使用量を続きから数えられるように、保存された値を読み直す
    await model_budget.load_today(WEB_CHAIN)
    # S-coinの保存分も読む（旧仕様の未確定分はこのとき返金される）
    await scoin.ledger.ensure_loaded()
    # 相づちの音声は、後ろで作る。終わるのを待つと、画面が開くまで時間がかかるため
    app["filler_task"] = asyncio.create_task(_make_filler())


def drive_download_url(link: str) -> str:
    # 共有リンク（/file/d/ID/view など）を、直接ダウンロードするリンクに変える
    m = re.search(r"/d/([\w-]+)", link) or re.search(r"[?&]id=([\w-]+)", link)
    if not m:
        return link
    return f"https://drive.google.com/uc?export=download&id={m.group(1)}"


async def check(request: web.Request) -> web.Response:
    # 画面の参加前に、アクセスキーが合っているかを確かめる（合わなければ、ミドルウェアが 401 を返す）
    # 合っていたらログイン保持トークンを発行し、次回はキー入力なしで入れるようにする。
    # トークンは Cookie（HttpOnly）と、アクティビティ向けに本文でも返す。
    remaining = remaining_for(request)
    response = web.json_response({"ok": True, "unlimited": remaining is None,
                                  "remaining": remaining})
    token = set_remember_cookie(response, request, remaining is None)
    body = json.loads(response.body)
    body["remember_token"] = token
    response.body = json.dumps(body, ensure_ascii=False).encode()
    return response


async def auth_logout(request: web.Request) -> web.Response:
    # ログイン保持を消す（Cookie 削除。クライアント側の localStorage も消してもらう）
    response = web.json_response({"ok": True})
    response.del_cookie(REMEMBER_COOKIE, path="/")
    response.del_cookie("discord_session", path="/")
    return response


async def package(request: web.Request) -> web.StreamResponse:
    # Google ドライブの bot フォルダの web_package.zip があれば、それを渡す。
    # package フォルダ（manifest.json）があるときは zip 自体を持っていないので、ここには来ない。
    # 読み直しは起動時・Discord の /load・POST /api/package/reload のときだけ
    raw_etag = bot_drive.file_etag("web_package.zip")
    if raw_etag is not None:
        if (not_modified := _not_modified_if_match(request, raw_etag, CACHE_PRIVATE)) is not None:
            return not_modified
        try:
            drive_zip = await bot_drive.get_file_async("web_package.zip")
        except bot_drive.BotDriveError:
            drive_zip = None   # 取れなければ、下の PACKAGE_URL に落とす
        if drive_zip:
            return _cached_response(request, drive_zip, "application/zip", raw_etag, CACHE_PRIVATE)
    # Google ドライブの zip を、サーバー経由で渡す（ブラウザから直接取ると、Google が通信を止めるため）
    if not PACKAGE_URL:
        raise web.HTTPNotFound()
    session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=300))
    try:
        url = drive_download_url(PACKAGE_URL)
        upstream = await session.get(url)
        if "text/html" in upstream.headers.get("Content-Type", ""):
            # 大きいファイルは、Google が確認の画面を出す。確認の印を付けて、もう一度取りに行く
            page = await upstream.text()
            upstream.release()
            m = re.search(r"confirm=([0-9A-Za-z_-]+)", page)
            upstream = await session.get(f"{url}&confirm={m.group(1) if m else 't'}")
        if upstream.status != 200 or "text/html" in upstream.headers.get("Content-Type", ""):
            upstream.release()
            return json_error("Googleドライブからパッケージを取れませんでした（共有を「リンクを知っている全員」にしてください）", 502)
        response = web.StreamResponse(headers={"Content-Type": "application/zip"})
        await response.prepare(request)
        async for chunk in upstream.content.iter_chunked(64 * 1024):
            await response.write(chunk)
        await response.write_eof()
        upstream.release()
        return response
    finally:
        await session.close()


async def client_error(request: web.Request) -> web.Response:
    """画面側で起きたエラーをログに残す（静かなエラーの切り分け用）。

    個人情報は受け取らない。文面は切り詰め、利用者ごとに回数を制限する。
    """
    if not client_error_limiter.allow(client_id(request), time.time()):
        return web.json_response({"ok": True, "throttled": True})
    try:
        data = await request.json()
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    message = re.sub(r"[\x00-\x1f\x7f]", " ", str(data.get("message", "")))[:300]
    source = re.sub(r"[^\w./:-]", "", str(data.get("source", "")))[:80]
    if message:
        print(f"[画面エラー] {source} {message}", flush=True)
    return web.json_response({"ok": True})


async def reset(request: web.Request) -> web.Response:
    history.clear()
    return web.json_response({"ok": True})


# ===== 診断用：プログラムが止まった理由を、ログに残す =====
# 「終了の処理」が出ずに止まったら、強制終了（メモリ不足など）の可能性が高い。
def _diag(message: str) -> None:
    print(f"[診断] {message}", flush=True)


def _on_exit() -> None:
    _diag(f"プロセスが終了しました（pid={os.getpid()}）")


atexit.register(_on_exit)


def _on_loop_error(loop, context) -> None:
    _diag(f"予期しないエラー: {context.get('message')} {context.get('exception')!r}")


async def start_diagnostics(app: web.Application) -> None:
    _diag(f"起動しました（pid={os.getpid()}）")
    asyncio.get_running_loop().set_exception_handler(_on_loop_error)

    async def memory_report() -> None:
        # 5分ごとに、これまでのメモリの最大使用量（MB）を出す（Linux では KB 単位）
        while True:
            await asyncio.sleep(300)
            mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
            _diag(f"メモリの最大使用量: {mb:.0f}MB")

    app["memory_report"] = asyncio.create_task(memory_report())


async def stop_diagnostics(app: web.Application) -> None:
    # SIGTERM（終了の依頼）や Ctrl+C で止まったとき、ここに来る
    _diag("終了の処理を始めました（SIGTERM など）")


class _SkipHealthzLog(SkipHealthzLog):
    # Render のヘルスチェックと、正常なフィードのポーリング（数秒ごとに出る）は
    # ログを埋めてしまうので省く。エラー・429 などは残す（本体は services.common）
    def __init__(self) -> None:
        super().__init__(skip_feed_success=True)


app = web.Application(middlewares=[gzip_middleware, require_access_key])
app.on_startup.append(start_diagnostics)
app.on_startup.append(load_filler)
app.on_startup.append(start_beta)
app.on_startup.append(load_drive)
app.on_cleanup.append(stop_diagnostics)
app.router.add_get("/", index)
app.router.add_get("/healthz", healthz)   # Render のヘルスチェック用（軽くて、鍵もいらない）
app.router.add_get("/avatar.png", avatar)
app.router.add_get("/{name:style.css|app.js|activity.js}", static_file)
app.router.add_get("/vendor/{name}", vendor_file)
app.router.add_post("/api/chat", chat)
app.router.add_post("/api/tts", tts)
app.router.add_get("/api/filler", filler)
app.router.add_post("/api/check", check)
app.router.add_get("/api/package", package)
app.router.add_post("/api/reset", reset)
app.router.add_post("/api/beta/say", beta_say)
app.router.add_post("/api/beta/post", beta_post)
app.router.add_post("/api/beta/join", beta_join)
app.router.add_get("/api/emojis", guild_emojis)
app.router.add_get("/api/link-preview", link_preview_api)
app.router.add_post("/api/auth/logout", auth_logout)
app.router.add_post("/api/stage/action", stage_action)
app.router.add_post("/api/client-error", client_error)
app.router.add_get("/auth/discord/config", auth_config)
app.router.add_get("/api/auth/me", auth_me)
app.router.add_get("/auth/discord/start", auth_discord_start)
app.router.add_get("/auth/discord/callback", auth_discord_callback)
app.router.add_post("/auth/discord/activity", auth_discord_activity)
app.router.add_post("/api/package/reload", package_reload)
app.router.add_get("/api/package/manifest", package_manifest)
app.router.add_get("/api/package/file/{name}", package_file)
app.router.add_get("/api/quiz/video", quiz_video)
app.router.add_get("/api/oogiri/bg", oogiri_bg)
app.router.add_get("/api/beta/feed", beta_feed)
code_store.add_routes(app)  # /code で作ったページの表示（/view/<id>、/raw/<id>）

if __name__ == "__main__":
    if not ACCESS_KEY:
        raise SystemExit("WEB_ACCESS_KEY を設定してください（画面にアクセスするための合言葉です）")
    # Render などの外部サーバーでは 0.0.0.0 で待ち受ける。自分のPCで試すときは 127.0.0.1 にする
    host = "0.0.0.0" if os.getenv("PORT") else "127.0.0.1"
    # アクセスの記録（いつ、どのリクエストが来て、何秒で応答したか）をログに出す
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    access_log = logging.getLogger("aiohttp.access")
    access_log.setLevel(logging.INFO)
    access_log.addFilter(_SkipHealthzLog())
    web.run_app(app, host=host, port=PORT, access_log=access_log)
