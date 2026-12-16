"""ブラウザで話せる画面のサーバー。自分のPCで動かして、Chromeで開いた画面をDiscordで画面共有する。

起動: python web_talk/server.py  →  Chrome で http://127.0.0.1:8000 を開く
"""

import asyncio
import atexit
import hmac
from collections import defaultdict
import logging
import mimetypes
import os
import random
import re
import resource
import sys
import time
from datetime import datetime, timedelta, timezone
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
from services import bot_drive, code_store, knowledge, model_budget, stage as stage_service, usage_store, web_search  # noqa: E402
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

GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
# 上のモデルが上限（9割）に達したときの予備。ボットと同じ順番で使う
GROQ_FALLBACK_MODEL = os.getenv("GROQ_FALLBACK_MODEL", "qwen/qwen3.8-27b")
# Web画面は 120b → 20b → qwen の順に使う（上限に達したら次へ）
GROQ_WEB_BACKUP_MODEL = os.getenv("GROQ_WEB_BACKUP_MODEL", "openai/gpt-oss-20b")
WEB_CHAIN = [GROQ_MODEL, GROQ_WEB_BACKUP_MODEL, GROQ_FALLBACK_MODEL]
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
# 1人（1つのIPアドレス）が1日に話せる回数。開発者用のキーでは制限しない
WEB_DAILY_LIMIT = 30

MAX_REPLY_TOKENS = 2048
HISTORY_LIMIT = 6  # 直近の発言を何件まで覚えるか
TTS_CHAR_LIMIT = 300  # 音声にする文字数の上限
JST = timezone(timedelta(hours=9))

groq_client = Groq(api_key=os.getenv("GROQ_API_KEY"))
fish_client = FishAudio(api_key=os.getenv("FISH_API_KEY"))
fish_async = AsyncFishAudio(api_key=os.getenv("FISH_API_KEY"))

# 返事を作っている間に流す相づち（起動時に一度だけ音声を作って、使い回す）
FILLER_TEXT = "はい！"
filler_audio: dict = {}

history: list[dict] = []


def today() -> str:
    return datetime.now(JST).strftime("%Y-%m-%d")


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


def client_id(request: web.Request) -> str:
    forwarded = request.headers.get("X-Forwarded-For", "")
    return forwarded.split(",")[0].strip() or (request.remote or "unknown")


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


@web.middleware
async def require_access_key(request: web.Request, handler):
    # /api/ への呼び出しは、アクセスキーが合っている場合だけ通す
    if request.path.startswith("/api/"):
        given = request.headers.get("X-Access-Key", "")
        if DEV_ACCESS_KEY and hmac.compare_digest(given, DEV_ACCESS_KEY):
            request["unlimited"] = True
        elif not (ACCESS_KEY and hmac.compare_digest(given, ACCESS_KEY)):
            return json_error("アクセスキーが違います", 401)
    return await handler(request)


async def healthz(request: web.Request) -> web.Response:
    # Render がこのサーバーの生存を確かめるための応答（応答しなければ、Render が再起動する）
    return web.json_response({"ok": True})


async def index(request: web.Request) -> web.StreamResponse:
    return web.FileResponse(ROOT / "index.html")


# 画面の部品（CSS・JS・同梱ライブラリ）。Discordアクティビティでは外部CDNが
# CSPでブロックされるため、全部このサーバーから相対パスで配る。
STATIC_FILES = {
    "style.css": "text/css",
    "app.js": "text/javascript",
    "activity.js": "text/javascript",
}
VENDOR_FILES = {
    "comment-core-library.css": "text/css",
    "CommentCoreLibrary.min.js": "text/javascript",
    "danmaku.canvas.min.js": "text/javascript",
    "jszip.min.js": "text/javascript",
    "discord-embedded-app-sdk.mjs": "text/javascript",
}


async def static_file(request: web.Request) -> web.StreamResponse:
    name = request.match_info["name"]
    if name not in STATIC_FILES:
        raise web.HTTPNotFound()
    return web.FileResponse(ROOT / name, headers={"Content-Type": STATIC_FILES[name]})


async def vendor_file(request: web.Request) -> web.StreamResponse:
    name = request.match_info["name"]
    if name not in VENDOR_FILES:
        raise web.HTTPNotFound()
    return web.FileResponse(ROOT / "vendor" / name, headers={"Content-Type": VENDOR_FILES[name]})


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
    if not model_budget.any_available(WEB_CHAIN):
        return json_error("もうあなたとは話したくない", 429)
    if not count_use(request):
        return json_error(f"今日の利用回数（{WEB_DAILY_LIMIT}回）に達しました。明日また使えます。", 429)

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
        if not request.get("unlimited"):
            web_usage[(client_id(request), today())] -= 1   # 失敗した分は数えない
        return json_error(f"AIとの通信に失敗しました: {e}", 502)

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
beta = {"log": [], "next_id": 1, "at": 0.0, "auto_next": 0.0, "seen": 0.0}

# ===== 舞台：狂気ゲージ・入室挨拶・リアクション・疑似スパチャ・コメント =====
# Discord の同期チャンネルとサイト（β版）で同じ状態を共有する。AIは使わないので回数制限は消費しない。
stage_state = stage_service.Stage()
stage_log: list[dict] = []
stage_next_id = 1
STAGE_LOG_LIMIT = 120


def stage_event(kind: str, text: str, meta: dict | None = None, speak: bool = False) -> dict:
    """舞台の出来事を1件記録する。speak=True のものは、サイトが読み上げる（bot が Discord に書いた文）。"""
    global stage_next_id
    entry = {"id": stage_next_id, "kind": kind, "text": text, "meta": meta or {},
             "crazy": kind == "gauge_full",
             "sentences": [{"emotion": None, "text": text}] if speak else None}
    stage_next_id += 1
    stage_log.append(entry)
    del stage_log[:-STAGE_LOG_LIMIT]
    return entry


def stage_snapshot() -> dict:
    now = time.time()
    return {"gauge": stage_state.gauge_value(now), "rough": stage_state.rough(now),
            "quiz": stage_state.quiz_view(now), "oogiri": stage_state.oogiri_view(now)}


def stage_greet(name: str) -> str | None:
    """新しい発言者なら入室挨拶を記録して、その文を返す（Discord 側でも書き込む）。"""
    greeting = stage_state.note_speaker(name, time.time())
    if greeting:
        stage_event("greeting", greeting, {"name": name}, speak=True)
    return greeting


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
    stage_event("reaction", f"{result['name']} {emoji}", result)
    stage_gauge_full(result)
    return result


def stage_superchat(user_key: str, name: str, amount) -> tuple[dict, str]:
    result = stage_state.superchat(user_key, name, amount, time.time())
    text = f"疑似スパチャですよ〜。{result['name']}さんから{result['amount']:,}円ですね〜。ありがとうございますね〜。"
    stage_event("superchat", text, result, speak=True)
    stage_gauge_full(result)
    return result, text


def stage_comment(name: str, text: str) -> None:
    """Discord のユーザーの発言を、サイトで右から左へ流すコメントとして記録する（読み上げはしない）。"""
    stage_event("comment", text[:60], {"name": name, "src": "discord"})


def bot_say(text: str, kind: str = "bot", meta: dict | None = None) -> dict:
    """Discord に bot が書いた文を、サイトでも読み上げる。"""
    return stage_event(kind, text, meta, speak=True)


async def stage_judge_oogiri(prompt: str, answers: list[dict]) -> int | None:
    """大喜利の回答から、一番良いものの番号（0始まり）を AI に選んでもらう。"""
    lines = "\n".join(f"{i}: {a['text']}" for i, a in enumerate(answers))
    messages = [
        {"role": "system", "content": "大喜利の採点係です。お題に対して一番面白い回答を選び、その番号だけを半角数字で答えてください。"},
        {"role": "user", "content": f"お題：{prompt}\n回答：\n{lines}"},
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


def beta_add(speaker: str, text: str, sentences: list | None = None) -> dict:
    entry = {"id": beta["next_id"], "speaker": speaker, "text": text, "sentences": sentences}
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


async def beta_reply(name: str | None, text: str | None, crazy: bool = False) -> dict:
    # name と text があれば、その発言を入れてから返事を作る。なければ自分から話題を出す
    crazy = crazy or discord_force_crazy()
    now = time.time()
    if name and text:
        if is_crazy(text):
            stage_crazy_word(name)   # 「狂って」で満タンになり、狂気状態に入る
        stage_state.calm(text, now)   # 「落ち着いて」「本物」などで、ゲージが下がる
    crazy = crazy or stage_state.is_crazy(now)   # 狂気状態の間は、ずっと狂って話す
    rough = stage_state.rough(now)
    user_entry = beta_add(name, text) if name else None
    ai_name = bot_drive.setting("BETA_NAME", BETA_NAME)
    lines = "\n".join(f"{_safe(ai_name if e['speaker'] == 'AI' else e['speaker'])}：{_safe(e['text'])}" for e in beta["log"][-12:])
    ask = "次の発言に、AI として返事をしてください。" if user_entry else "会話が止まっています。話題を出すか、自然に会話に入ってください。話題を振るときは、少し長めに話してもかまいません。"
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
    want = "required" if searchable and user_entry and BETA_QUESTION.search(text) else "auto"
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
    entry = beta_add("AI", strip_emotions(raw), parse_emotions(raw))
    entry["crazy"] = crazy   # みんなの画面でも、狂気の動画に切り替えるため
    return entry


async def beta_say(request: web.Request) -> web.Response:
    data = await request.json()
    text = str(data.get("text", "")).strip()
    if not text:
        return json_error("入力が空です", 400)
    if len(text) > MAX_CHAT_CHARS:
        return json_error(f"{MAX_CHAT_CHARS}文字までです", 400)
    if not model_budget.any_available(WEB_CHAIN):
        return json_error("もうあなたとは話したくない", 429)
    if not count_use(request):
        return json_error(f"今日の利用回数（{WEB_DAILY_LIMIT}回）に達しました。明日また使えます。", 429)
    name = (str(data.get("name", "")).strip()[:12]) or "参加者"
    stage_greet(name)   # 新しい発言者なら入室挨拶（サイトの全員に届く）
    try:
        entry = await beta_reply(name, text, is_crazy(text))
    except Exception as e:
        if not request.get("unlimited"):
            web_usage[(client_id(request), today())] -= 1
        return json_error(f"AIとの通信に失敗しました: {e}", 502)
    return web.json_response({
        "id": entry["id"], "reply": entry["text"], "sentences": entry["sentences"],
        "crazy": entry["crazy"], "remaining": remaining_for(request),
    })


async def beta_feed(request: web.Request) -> web.Response:
    # 新しい発言を返す。since が -1 のときは、今までの分は読まずに、いまの番号だけを返す
    # 舞台の出来事（リアクション・投票など）も一緒に返す。stage_since がその番号
    beta["seen"] = time.time()
    try:
        since = int(request.query.get("since", "-1"))
        stage_since = int(request.query.get("stage_since", "-1"))
    except ValueError:
        return json_error("番号が違います", 400)
    last = beta["next_id"] - 1
    stage_last = stage_next_id - 1
    snapshot = stage_snapshot()
    if since < 0:
        return web.json_response({"entries": [], "last": last, "stage_entries": [],
                                  "stage_last": stage_last, "stage": snapshot})
    return web.json_response({
        "entries": [e for e in beta["log"] if e["id"] > since], "last": last,
        "stage_entries": [e for e in stage_log if e["id"] > stage_since],
        "stage_last": stage_last, "stage": snapshot,
    })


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


async def start_beta(app: web.Application) -> None:
    app["beta_task"] = asyncio.create_task(beta_loop(app))


async def load_drive(app: web.Application) -> None:
    # Discord が 429 などでログインできなくても、Web画面は Drive の package を使えるように、ここでも読む
    if not bot_drive.configured():
        return
    try:
        await bot_drive.reload()
        _diag("Drive の bot フォルダを読みました（Web）")
    except Exception as e:
        _diag(f"Drive を読めませんでした（Web）: {e!r}")


_drive_lock = asyncio.Lock()
_drive_at = 0.0


async def refresh_drive() -> None:
    # 画面を読み込むたびに Drive の最新を読む。短時間に続けて来たときは、一度だけ読む
    global _drive_at
    if not bot_drive.configured():
        return
    async with _drive_lock:
        if time.monotonic() - _drive_at < 5:
            return
        try:
            await bot_drive.reload()
            _drive_at = time.monotonic()
        except Exception as e:
            _diag(f"Drive を読めませんでした（Web）: {e!r}")


async def package_manifest(request: web.Request) -> web.Response:
    # Google ドライブの bot フォルダの「package」フォルダの manifest.json
    await refresh_drive()
    data = bot_drive.get_media("manifest.json")
    if data is None:
        return json_error("パッケージは設定されていません", 404)
    return web.Response(body=data, content_type="application/json")


async def quiz_video(request: web.Request) -> web.Response:
    # Drive のボットフォルダ直下の quiz.mp4（クイズ中に流す）
    data = bot_drive.get_file("quiz.mp4")
    if data is None:
        return json_error("quiz.mp4 がありません", 404)
    return web.Response(body=data, content_type="video/mp4")


async def oogiri_bg(request: web.Request) -> web.Response:
    # Drive のボットフォルダ直下の oogiri-bg.png（大喜利中にサイトへ出す背景）
    await refresh_drive()
    data = bot_drive.get_file("oogiri-bg.png")
    if data is None:
        return json_error("oogiri-bg.png がありません", 404)
    return web.Response(body=data, content_type="image/png")


async def package_file(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    try:
        data = await bot_drive.get_media_async(name)
    except bot_drive.BotDriveError as e:
        return json_error(str(e), 502)
    if data is None:
        return json_error("そのファイルはありません", 404)
    return web.Response(body=data, content_type=mimetypes.guess_type(name)[0] or "application/octet-stream")


async def tts(request: web.Request) -> web.StreamResponse:
    # 音声は全部作り終わるのを待たず、できた部分から順に返す（再生を早く始めるため）
    data = await request.json()
    text = cut_at_sentence(str(data.get("text", "")).strip(), TTS_CHAR_LIMIT)
    if not text:
        return json_error("読み上げる文字がありません", 400)
    # 感情のタグ（角かっこ）を付けて、声の調子を変える
    crazy = bool(data.get("crazy"))
    text = tts_prefix(crazy, data.get("emotion")) + text
    try:
        stream = await fish_async.tts.stream(
            text=text,
            reference_id=FISH_REFERENCE_ID,
            format="mp3",
            model=FISH_MODEL,
            speed=tts_speed(crazy),
        )
    except Exception as e:
        return json_error(f"音声の生成に失敗しました: {e}", 502)

    response = web.StreamResponse(headers={"Content-Type": "audio/mpeg"})
    await response.prepare(request)
    async for chunk in stream:
        await response.write(chunk)
    await response.write_eof()
    return response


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
    remaining = remaining_for(request)
    return web.json_response({"ok": True, "unlimited": remaining is None, "remaining": remaining})


async def package(request: web.Request) -> web.StreamResponse:
    # Google ドライブの bot フォルダの web_package.zip があれば、それを渡す（/load で読み直す）
    await refresh_drive()
    drive_zip = bot_drive.get_bytes("web_package.zip")
    if drive_zip:
        return web.Response(body=drive_zip, content_type="application/zip")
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


class _SkipHealthzLog(logging.Filter):
    # Render のヘルスチェック（/healthz）の記録は、ログを見やすくするため省く
    def filter(self, record: logging.LogRecord) -> bool:
        return "/healthz" not in record.getMessage()


app = web.Application(middlewares=[require_access_key])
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
