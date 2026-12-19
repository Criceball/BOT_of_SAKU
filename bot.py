import asyncio
import io
import os
import random
import re
import time
from collections import defaultdict, deque
from datetime import datetime, timezone

import discord

from config.messages import get_list, get_msg
from services import bot_drive, codegen, code_store, coding, knowledge, model_budget, scoin, topic as topic_service, usage_store, web_search
from services.common import JST, today_jst
from services.model_chain import bot_models
from services.gemini import GeminiError
from discord.ext import commands
from dotenv import load_dotenv
from groq import Groq
from fishaudio import FishAudio

from services import deta_drive, deta_search
from services.redact import mask_sensitive
from services.converter import (
    FORMAT_ALIASES,
    MAX_PDF_PAGES,
    UnsupportedConversion,
    convert_file,
    detect_target,
    normalize,
)
from prompts import (
    MAX_CHAT_CHARS,
    build_system_prompt,
    current_persona,
    is_crazy,
    reset_persona,
    sanitize_reply,
    set_persona,
    tts_speed,
    parse_emotions,
    strip_emotions,
    tts_prefix,
    wrap_user_message,
)

# 環境変数の読み込み
load_dotenv()
DISCORD_TOKEN = os.getenv("DISCORD_BOT_TOKEN")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
FISH_API_KEY = os.getenv("FISH_API_KEY")
# Fish Audioで取得した音声モデルのID（.env に設定してください）
FISH_REFERENCE_ID = os.getenv("FISH_REFERENCE_ID", "")
# 音声生成のモデル。既定は無料枠の s3-pro-free（有料に切り替えるなら s3-pro）
FISH_MODEL = os.getenv("FISH_MODEL", "s3-pro-free")

# 会話に使うGroqのモデルとチェーン（上から順に試し、制限に当たったら次へ）。
# 組み立てと既定値は services/model_chain.py にある（Web画面との使い分けもそちら）
_models = bot_models()
GROQ_MODEL = _models.model
GROQ_DEEP_MODEL = _models.deep_model
GROQ_SEARCH_MODEL = _models.search_model
GROQ_FALLBACK_MODEL = _models.fallback_model
NORMAL_CHAIN = _models.normal_chain
DEEP_CHAIN = _models.deep_chain
SEARCH_CHAIN = _models.search_chain
# 調べ物は、ウェブ検索（browser_search）が使える gpt-oss だけで答える。普段の会話とは別に上限を数える
SEARCH_MODELS = _models.search_models
SEARCH_KEYS = [m + model_budget.SEARCH_SUFFIX for m in SEARCH_MODELS]
SEARCH_LIMIT_MESSAGE = "今日は、調べ物の上限に達しました。明日また調べられますよ〜"
# メンションでの会話で、チャンネルごとに保持するメッセージ数の上限。
# 以前は下の SYNC_HISTORY_LIMIT と同名（HISTORY_LIMIT）で上書きされ、
# こちらの上限が意図した3件ではなく80件になっていた（トークン消費に直結）
MENTION_HISTORY_LIMIT = 3
# 履歴の返答1件あたりの文字数上限（入力トークンを抑えて、Groqの1分・1日の上限を守るため）
HISTORY_CHAR_LIMIT = 300
# 返答の最大トークン数（長すぎる返答で上限を使い切らないため）
# （gpt-ossは返事の前に思考の部分も書くので、少し余裕を持たせる）
MAX_REPLY_TOKENS = 2048
# 1日に使うトークンの上限。Groqの無料枠（1日20万）より手前で止める
BUDGET_MESSAGE = get_msg("budget_exhausted")
# 音声にする返答の文字数上限（Fish Audioの料金は文字数で決まるため）
TALK_CHAR_LIMIT = 300
# Discordの1メッセージあたりの文字数上限
DISCORD_MESSAGE_LIMIT = 2000
# Discordの添付ファイルの上限（ブーストなしのサーバー）と、1メッセージの添付数上限
MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_UPLOAD_FILES = 10
# 1人1日の会話回数（メンションの会話と /talk の合計）。日付は日本時間で切り替える
DAILY_LIMIT_PER_USER = 20
QUOTA_MESSAGE = get_msg("quota_reached", limit=DAILY_LIMIT_PER_USER)

# 各クライアントの初期化
groq_client = Groq(api_key=GROQ_API_KEY)
fish_client = FishAudio(api_key=FISH_API_KEY)

# 必要なインテントだけを使う（Intents.all() は特権インテントを全部要求してしまうため）
# メッセージ本文の読み取り（メンション会話）に Message Content Intent が必要
intents = discord.Intents.default()
intents.message_content = True
intents.reactions = True   # 同期チャンネルのリアクションをサイトの舞台に反映する
bot = commands.Bot(command_prefix="!", intents=intents)

# チャンネルごとの会話履歴（メンションでの会話用）
chat_history: dict[int, deque] = defaultdict(lambda: deque(maxlen=MENTION_HISTORY_LIMIT))
MENTION_PATTERN = re.compile(r"<@!?\d+>")
# 利用回数の記録（ユーザーID, 日付）→ 回数。再起動するとリセットされる
daily_usage: dict[tuple[int, str], int] = defaultdict(int)


def take_quota(user_id: int) -> tuple[int, str] | None:
    """利用回数を1つ使う。上限に達していれば None を返す。"""
    today = today_jst()
    # 前日以前の記録は捨てる
    for old_key in [k for k in daily_usage if k[1] != today]:
        del daily_usage[old_key]
    key = (user_id, today)
    if daily_usage[key] >= DAILY_LIMIT_PER_USER:
        return None
    daily_usage[key] += 1
    return key


def refund_quota(key: tuple[int, str] | None) -> None:
    # 失敗した場合は回数を戻す
    if key is not None and daily_usage[key] > 0:
        daily_usage[key] -= 1


# 日ごとの全体のトークン使用量（日付 → トークン数）。再起動するとリセットされる
daily_tokens: dict[str, int] = defaultdict(int)


class SearchLimitError(Exception):
    pass


async def search_complete(**kwargs):
    """調べ物の答えを作る。上限に達していない gpt-oss から順に試す。(応答, 数えるモデル名) を返す。"""
    last_error = None
    for model in SEARCH_MODELS:
        key = model + model_budget.SEARCH_SUFFIX
        if not model_budget.available(key):
            continue
        try:
            completion = await asyncio.to_thread(groq_client.chat.completions.create, model=model, **kwargs)
            return completion, key
        except Exception as e:
            last_error = e
    if last_error:
        raise last_error
    raise SearchLimitError()


def budget_available(models: list[str]) -> bool:
    # どれか1つでも上限に達していなければ使える（上限はモデルごとに数える）
    return model_budget.any_available(models)


async def record_tokens(used: int, user_id: int | None = None, model: str | None = None) -> None:
    today = today_jst()
    # 前日以前の記録は捨てる
    for old_day in [d for d in daily_tokens if d != today]:
        del daily_tokens[old_day]
    daily_tokens[today] += used
    if model is not None:
        # モデルごとの数（ボットとウェブ画面で共有）。再起動しても消えないように保存する
        await model_budget.record(used, model, user_id)
    else:
        await usage_store.add(today, used, user_id)


DEEP_TRIGGERS = ("詳しく教えて", "詳しく考えて", "詳しく答えて")


def is_deep(text: str) -> bool:
    return any(t in text for t in DEEP_TRIGGERS)


async def groq_complete(models: list[str], **kwargs):
    """上限に達していない、先頭のモデルで答える。(応答, 使ったモデル名) を返す。"""
    model = model_budget.pick(models)
    if model is None:
        raise RuntimeError("すべてのモデルが、今日の上限に達しています")
    # Groqの呼び出しは同期APIのため、別スレッドで実行してイベントループを止めない
    completion = await asyncio.to_thread(groq_client.chat.completions.create, model=model, **kwargs)
    return completion, model


async def generate_reply(messages: list[dict], models: list[str] = NORMAL_CHAIN) -> tuple[str, int, str]:
    completion, model = await groq_complete(
        models,
        messages=messages,
        max_completion_tokens=MAX_REPLY_TOKENS,
    )
    used = completion.usage.total_tokens if completion.usage else 0
    return completion.choices[0].message.content, used, model


# 管理者が /crazy で変える設定（再起動すると元に戻る）。ONの間は、メンションの返事がすべて狂います
force_crazy: bool = False


def discord_crazy(text: str = "") -> bool:
    """狂気の話し方か。Web と同じ判定（/crazy・「狂って」・舞台の狂気状態）を使う。"""
    return force_crazy or is_crazy(text) or web_server.stage_state.is_crazy(time.time())


async def synthesize_speech(text: str, crazy: bool = False) -> bytes:
    # 音声生成も同期APIのため、別スレッドで実行する。狂気モードのときは、タグと速さを変える
    return await asyncio.to_thread(
        fish_client.tts.convert,
        text=tts_prefix(crazy, None) + text,
        reference_id=FISH_REFERENCE_ID,
        format="mp3",
        model=FISH_MODEL,
        speed=tts_speed(crazy),
    )


def cut_at_sentence(text: str, limit: int) -> str:
    """limit文字以内に収める。できるだけ文の区切り（。！？）で切って、音声が途中で途切れないようにする。"""
    if len(text) <= limit:
        return text
    head = text[:limit]
    cut = max(head.rfind("。"), head.rfind("！"), head.rfind("？"))
    return head[: cut + 1] if cut > 0 else head


# 自分から、たまに一言かける（AUTO_CHANNEL_ID を設定したチャンネルだけ。未設定なら何もしない）
AUTO_CHANNEL_ID = int(os.getenv("AUTO_CHANNEL_ID", "0") or 0)
AUTO_MEAN_SECONDS = 3 * 3600  # 次に話すまでの間隔の平均（指数分布＝いつ話すかが本当にランダム）
AUTO_MIN_SECONDS = 10 * 60    # ただし、連続して話しすぎないように、最短は10分
AUTO_QUIET_SECONDS = 2 * 3600  # 最後の発言からこの時間が経っていたら、話さない（誰もいない所で話さない）


async def auto_talk_loop() -> None:
    while True:
        await asyncio.sleep(max(AUTO_MIN_SECONDS, random.expovariate(1 / AUTO_MEAN_SECONDS)))
        try:
            await auto_talk_once()
        except Exception as e:
            print(f"[自発] 話せませんでした: {e!r}", flush=True)


async def auto_talk_once() -> None:
    # チャンネルは Drive の settings.txt（AUTO_CHANNEL_ID=）を優先し、無ければ環境変数
    channel_id = int(bot_drive.setting("AUTO_CHANNEL_ID", str(AUTO_CHANNEL_ID)) or 0)
    channel = bot.get_channel(channel_id) if channel_id else None
    if channel is None or not (10 <= datetime.now(JST).hour < 22):
        return
    if not budget_available(NORMAL_CHAIN):
        return
    recent = [m async for m in channel.history(limit=12)]
    recent.reverse()
    if not recent or (datetime.now(timezone.utc) - recent[-1].created_at).total_seconds() > AUTO_QUIET_SECONDS:
        return
    lines = "\n".join(f"{m.author.display_name}：{m.content}" for m in recent if m.content)
    # 話題カードがあれば実際の出来事を話題にする。無ければ従来どおり一言だけ。
    card = await _stage_server().get_topic_card()
    if card is not None:
        ask = (f"<会話>\n{lines}\n</会話>\n"
               "会話の流れに割り込まない程度に、次の話題カードを使って話題を提供してください。3文までにしてください。\n"
               f"{card.prompt_block()}")
    else:
        ask = (f"<会話>\n{lines}\n</会話>\n"
               "この会話に、自然に一言だけ加えてください（相づち、感想、ちょっとした話題など）。2文までにしてください。")
    messages = [
        {"role": "system", "content": build_system_prompt()},
        {"role": "user", "content": ask},
    ]
    text, used, model = await generate_reply(messages)
    await record_tokens(used, None, model)
    text = (text or "").strip()
    if text:
        if card is not None and card.source_line():
            text = f"{text}\n{card.source_line()}"
        # アクティビティを開いている人がいるときだけ通知なし（全員共通の仕様）
        await _send_sakurai(channel, text,
                            silent=_stage_server().discord_silent())


@bot.event
async def on_ready():
    print(f"ログイン成功ですよ〜: {bot.user.name}")
    register_web_bridge()   # サイトの書き込みを、この bot 経由で同期チャンネルへ出せるようにする
    # サイトのチャットに出す bot の名前とアイコンは、同期チャンネルのサーバーでの表示名と、そのアイコン
    ch = find_sync_channel()
    me = ch.guild.me if ch and ch.guild and ch.guild.me else None
    _stage_server().set_bot_identity(
        (me.display_name if me else bot.user.display_name),
        str((me or bot.user).display_avatar.url))
    # サーバーのカスタム絵文字と同期チャンネルの直近履歴を、起動時に一度だけ読み込む
    # （サイトのリクエストごとに Discord API を叩かない）
    if ch is not None and ch.guild is not None:
        try:
            n = _stage_server().set_guild_emojis([
                {"id": e.id, "name": e.name, "animated": e.animated}
                for e in ch.guild.emojis if e.is_usable()])
            print(f"[同期] サーバーの絵文字を {n} 個読みました", flush=True)
        except Exception as e:
            print(f"[同期] サーバーの絵文字を読めませんでした: {e!r}", flush=True)
    if ch is not None:
        asyncio.create_task(load_sync_history(ch))


def member_identity(author, guild=None) -> dict:
    """発言者のサーバーでの名前・役職色・アイコン。

    message.author はキャッシュ次第で全体名しか持たない User のことが
    あるため、サーバーの Member を引き直してニックネームと役職色を取る。
    Webhook の発言者はメンバーではないので、そのままの名前を使う。
    """
    from services import chat_sync
    member = None
    if guild is not None and getattr(author, "id", None) is not None:
        try:
            member = guild.get_member(author.id)
        except Exception:
            member = None
    if member is None and hasattr(author, "roles"):
        member = author
    src = member or author
    name = chat_sync.guild_display_name(
        getattr(src, "nick", None), getattr(src, "display_name", None),
        getattr(src, "global_name", None), getattr(src, "name", None))
    color = chat_sync.top_role_color(getattr(member, "roles", None)) if member else None
    if color is None:
        color = color_hex(getattr(src, "color", None))
    avatar = None
    try:
        avatar = str(src.display_avatar.url)
    except Exception:
        avatar = None
    return {"name": name, "color": color, "avatar": avatar}


async def resolve_member_identity(author, guild=None) -> dict:
    """キャッシュに無いメンバーは REST で引き直してから名前・色を取る。"""
    ident = member_identity(author, guild)
    member = guild.get_member(author.id) if guild is not None else None
    if guild is not None and member is None and not getattr(author, "bot", False):
        try:
            member = await guild.fetch_member(author.id)
        except Exception:
            member = None
        if member is not None:
            ident = member_identity(member, guild)
    return ident


_member_identity_cache: dict = {}


async def _bridge_resolve_member(user_id) -> dict | None:
    """サイト投稿者のサーバーでの名前・役職色・アイコンを返す（橋渡し用）。

    Discord ログインの全体名のままでは、サーバーニックネームと役職色が
    サイトに出ない。同期チャンネルのサーバーでメンバーを引き直す。
    """
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return None
    now = time.time()
    cached = _member_identity_cache.get(uid)
    if cached and now - cached[0] < 300:
        return dict(cached[1])
    channel = find_sync_channel()
    guild = channel.guild if channel is not None else None
    if guild is None:
        return None
    member = guild.get_member(uid)
    if member is None:
        try:
            member = await guild.fetch_member(uid)
        except Exception:
            return None
    ident = member_identity(member, guild)
    _member_identity_cache[uid] = (now, ident)
    return dict(ident)


def _bridge_sync_guild_id() -> str:
    channel = find_sync_channel()
    return str(channel.guild.id) if channel is not None and channel.guild else ""


SYNC_HISTORY_LIMIT = 80   # サイトのチャットに再現する同期チャンネルの直近履歴


def history_entry(message) -> dict | None:
    """Discord のメッセージ1件をサイトのチャット表示用にする。出さないものは None。

    「-」始まり（独り言）も除外せず渡す。「-」を外す処理は取り込み側
    （ChatBuffer.load_history）で一度だけ行う。絵文字ちょうど1文字
    （サーバー絵文字1個を含む）は出さない（リアクション扱いで、履歴に
    並ぶと邪魔なため）。他の bot の発言は出さない（自分の bot と
    サイト投稿の Webhook は出す）。添付は名前だけ添える。
    """
    from services.stage import is_emoji_only
    if not message.attachments and is_emoji_only((message.content or "").strip()):
        return None
    is_own_bot = bot.user is not None and message.author.id == bot.user.id
    is_webhook = message.webhook_id is not None
    if message.author.bot and not is_own_bot and not is_webhook:
        return None
    from services import chat_sync as _cs
    text = (message.clean_content or "").strip() or _cs.embed_text(
        getattr(message, "embeds", None))
    if message.attachments:
        names = "、".join(a.filename for a in message.attachments[:3])
        text = f"{text} [添付: {names}]".strip()
    if not text:
        return None
    ident = member_identity(message.author, getattr(message, "guild", None))
    if not ident.get("color"):
        # 過去の色バー付き埋め込み（サイト投稿）の色を役職色として拾う
        for _e in getattr(message, "embeds", None) or []:
            _c = color_hex(getattr(_e, "color", None))
            if _c:
                ident["color"] = _c
                break
    # 返信の引用（履歴でも返信先が分かるように）
    reply_to = None
    ref = getattr(message, "reference", None)
    resolved = getattr(ref, "resolved", None) if ref else None
    if resolved is not None and getattr(resolved, "clean_content", ""):
        ref_ident = member_identity(resolved.author, getattr(message, "guild", None))
        reply_to = {"discord_id": str(resolved.id), "name": ref_ident["name"],
                    "text": resolved.clean_content.strip()[:200]}
    return {
        "discord_id": str(message.id),
        "reply_to": reply_to,
        "name": ident["name"],
        "text": text[:1000],
        "avatar": ident["avatar"],
        "color": ident["color"],
        "app": bool(is_own_bot),
        "src": "discord",
        "at": int(message.created_at.timestamp()),
    }


async def load_sync_history(channel) -> None:
    # 一度読み込んだらサーバー側キャッシュに残す。再接続のたびに80件を読み直さない
    if _stage_server().chat_history_loaded():
        return
    try:
        messages = [m async for m in channel.history(limit=SYNC_HISTORY_LIMIT)]
    except Exception as e:
        print(f"[同期] チャンネルの履歴を読めませんでした: {e!r}", flush=True)
        return
    messages.reverse()   # 古い順に
    entries = [e for e in (history_entry(m) for m in messages) if e]
    added = _stage_server().load_chat_history(entries)
    print(f"[同期] チャンネルの履歴を {added} 件読みました", flush=True)


def is_sync_channel(channel) -> bool:
    # 指定したチャンネルの発言は、Web画面（β版）と同期する。チャンネルの名前（#なし）か ID。settings.txt の SYNC_CHANNEL か環境変数
    raw = (bot_drive.setting("SYNC_CHANNEL", os.getenv("SYNC_CHANNEL", "")) or "").strip().lstrip("#")
    if not raw:
        return False
    return channel.id == int(raw) if raw.isdigit() else channel.name == raw


# ===== 舞台：同期チャンネルの遊び（クイズ・大喜利・スパチャ・絵文字・コメント）。状態は web_talk/server.py が持つ =====
# bot が Discord に書いた文は、サイトでも読み上げる（_stage_post）
NUMBER_EMOJIS = ["1️⃣", "2️⃣", "3️⃣", "4️⃣"]
STAGE_SUPERCHAT_RE = re.compile(r"0|[1-9]\d{0,4}")   # 0〜50000 の数字だけ
stage_quiz_message_id: int | None = None
stage_oogiri_open = False
stage_oogiri_message_id: int | None = None   # 大喜利のお題のメッセージ。これに返信した発言が回答になる
stage_tasks: set = set()   # 結果発表の予約（参照を持っておき、途中で消えないようにする）


def _stage_server():
    from web_talk import server as web_server
    return web_server


def find_sync_channel():
    """同期チャンネルを探す（サイトからの投稿先）。見つからなければ None。"""
    for guild in bot.guilds:
        for channel in guild.text_channels:
            if is_sync_channel(channel):
                return channel
    return None


# Discord は同じ作者の連続メッセージ（目安として7分以内・名前変更なし）を
# 1つのヘッダーにまとめて表示する。別メッセージにするだけでは区切れず、
# 間に書いてすぐ消す方法も、消えた時点で隣接関係が戻って効かない。
# 返信メッセージは既存グループに入らず新しいヘッダーになるため、櫻井の
# 区切りは「直前の櫻井発言（またはきっかけのユーザー発言）への返信」で出す。
# 間に別作者の発言が入れば自然に区切れるので、その場合は返信にしない。
DISCORD_GROUP_SECONDS = 7 * 60
_last_sakurai_message: dict = {}   # channel_id -> (message_id, 時刻)


def _note_sakurai_message(channel_id, message_id) -> None:
    if channel_id is not None and message_id is not None:
        _last_sakurai_message[int(channel_id)] = (int(message_id), time.time())


def _reset_sakurai_chain(channel_id) -> None:
    """別作者の発言が入った。次は自然に新しいヘッダーになる。"""
    if channel_id is not None:
        _last_sakurai_message.pop(int(channel_id), None)


def _sakurai_reply_target(channel, reply_to_id=None):
    if str(reply_to_id or "").isdigit():
        return int(reply_to_id)
    last = _last_sakurai_message.get(int(channel.id))
    if last and time.time() - last[1] < DISCORD_GROUP_SECONDS:
        return last[0]
    return None


async def _send_sakurai(channel, text: str, silent=True, reply_to_id=None):
    """櫻井の発言を、区切りが見える形（返信形式）で同期チャンネルへ出す。

    返信先は、きっかけの発言が分かればそれ、無ければ直前の櫻井発言。
    返信先が消えている等で失敗したら、通常投稿に落として本文は届ける。
    メンションは飛ばさない（返信通知も付けない）。
    """
    target = _sakurai_reply_target(channel, reply_to_id)
    kwargs = {"silent": silent,
              "allowed_mentions": discord.AllowedMentions.none()}
    if target is not None:
        kwargs["reference"] = channel.get_partial_message(target)
        kwargs["mention_author"] = False
    try:
        sent = await channel.send(text[:DISCORD_MESSAGE_LIMIT], **kwargs)
    except discord.HTTPException:
        if target is None:
            raise
        kwargs.pop("reference", None)
        kwargs.pop("mention_author", None)
        sent = await channel.send(text[:DISCORD_MESSAGE_LIMIT], **kwargs)
    _stage_server().note_own_post(sent.id)
    _note_sakurai_message(channel.id, sent.id)
    return sent


async def _bridge_post_user(text: str, color=None, silent=True):
    """サイトのユーザー投稿を同期チャンネルへ bot 名義で書く（Webhookが無いとき）。

    本文は「名前：本文」の形。次の櫻井発言がこの発言への返信になるよう、
    区切りの起点として記録する（作者は同じbotなので、そのままでは
    櫻井の発言と1ヘッダーにまとまってしまうため）。
    """
    channel = find_sync_channel()
    if channel is None:
        return False
    sent = await channel.send(text[:DISCORD_MESSAGE_LIMIT], silent=silent,
                              allowed_mentions=discord.AllowedMentions.none())
    _stage_server().note_own_post(sent.id)
    _note_sakurai_message(channel.id, sent.id)
    return sent.id


async def _bridge_post_bot(text: str, color=None, silent=True, reply_to_id=None):
    """櫻井の発言を同期チャンネルへ書く。区切りは返信形式で見せる。"""
    channel = find_sync_channel()
    if channel is None:
        return False
    sent = await _send_sakurai(channel, text, silent=silent,
                               reply_to_id=reply_to_id)
    return sent.id


async def _bridge_post_reply(name: str, text: str, reply_discord_id: str, color=None, silent=True):
    """サイトからの返信を、同期チャンネルで本物の返信として出す。"""
    channel = find_sync_channel()
    if channel is None or not str(reply_discord_id).isdigit():
        return None
    from services import chat_sync
    reference = channel.get_partial_message(int(reply_discord_id))
    sent = await channel.send(chat_sync.format_bot_post(name, text)[:DISCORD_MESSAGE_LIMIT],
                              reference=reference, silent=silent,
                              allowed_mentions=discord.AllowedMentions.none())
    _stage_server().note_own_post(sent.id)
    _note_sakurai_message(channel.id, sent.id)
    return sent.id


# 出題メッセージへの投稿・編集を1本の列にする。結果の編集が遅れて次問の文を上書きしないように。
_quiz_msg_lock = asyncio.Lock()
_quiz_reaction_warned = False   # 「リアクションを消す権限が無い」は1回だけ出す


def _quiz_msg_run(coro) -> asyncio.Task:
    """出題メッセージの操作を、順番に走るタスクにして始める。

    呼び出し側が待ち時間で打ち切られても（wait_for）、送信や編集は最後まで走る。
    途中で止めると「送れたのに id を覚えていない」ことになるため。呼び出し側は shield で待つ。
    """
    async def run():
        async with _quiz_msg_lock:
            return await coro
    task = asyncio.create_task(run())
    stage_tasks.add(task)
    task.add_done_callback(stage_tasks.discard)
    return task


async def _bridge_post_quiz_question(quiz) -> bool:
    channel = find_sync_channel()
    if channel is None:
        return False
    return await asyncio.shield(_quiz_msg_run(_post_quiz_question(channel, quiz)))


async def _bridge_post_quiz_result(text: str, final: bool = False) -> bool:
    """クイズの結果を、出題メッセージの編集で見せる（新規投稿を増やさない）。"""
    channel = find_sync_channel()
    if channel is None or stage_quiz_message_id is None:
        return False
    return await asyncio.shield(_quiz_msg_run(_edit_quiz_message(channel, text)))


async def _bridge_finish_quiz(reason: str = "time") -> bool:
    channel = find_sync_channel()
    if channel is None:
        return False
    return await _finish_quiz_now(channel, reason)


async def _bridge_start_oogiri(user_key=None) -> bool:
    channel = find_sync_channel()
    if channel is None:
        return False
    await start_oogiri(channel, starter_key=user_key)
    return True


async def _bridge_finish_oogiri(reason: str = "time") -> bool:
    channel = find_sync_channel()
    if channel is None:
        return False
    return await _finish_oogiri_now(channel, reason)


def register_web_bridge() -> None:
    """サイト側に Discord への橋渡しを登録する（サイトの書き込みを同期チャンネルへ出すため）。"""
    _stage_server().register_discord_bridge(
        post_user=_bridge_post_user, post_bot=_bridge_post_bot, post_reply=_bridge_post_reply,
        post_quiz_question=_bridge_post_quiz_question,
        post_quiz_result=_bridge_post_quiz_result,
        start_oogiri=_bridge_start_oogiri,
        finish_quiz=_bridge_finish_quiz, finish_oogiri=_bridge_finish_oogiri,
        resolve_member=_bridge_resolve_member, sync_guild_id=_bridge_sync_guild_id)


# サイト投稿が bot の on_ready より前に来ても捨てないよう、橋渡し自体は
# 起動直後から登録しておく（同期チャンネルは投稿時に探す）。
try:
    register_web_bridge()
except Exception as e:
    print(f"[同期] 橋渡しの事前登録に失敗しました: {e!r}", flush=True)


async def _stage_post(channel, text: str, already_in_chat: bool = False, reply_to_id=None) -> None:
    """Discord に書き、サイトでも読み上げる。挨拶のように既にチャットへ入れた文は二重に出さない。

    直接投稿でも、サイト側の投稿キューと同じ二重判定を通す
    （別経路から同じ文がもう一度出ないように）。
    """
    if not _stage_server().reserve_announce(text):
        return
    if not already_in_chat:
        _stage_server().bot_say(text)
    await _send_sakurai(channel, text, silent=_stage_server().discord_silent(),
                        reply_to_id=reply_to_id)


def _stage_later(coro) -> None:
    task = asyncio.create_task(coro)
    stage_tasks.add(task)
    task.add_done_callback(stage_tasks.discard)


async def _add_quiz_reactions(sent) -> None:
    """番号リアクションを後ろで付ける。失敗しても出題自体は済んでいる。"""
    for emoji in NUMBER_EMOJIS:
        try:
            await asyncio.wait_for(sent.add_reaction(emoji), timeout=5)
        except Exception as e:
            print(f"[クイズ] リアクションを付けられませんでした: {e!r}", flush=True)
            return


async def _edit_quiz_message(channel, text: str) -> bool:
    """クイズ用の1メッセージを編集する。消えていたら False。"""
    if stage_quiz_message_id is None:
        return False
    try:
        await channel.get_partial_message(stage_quiz_message_id).edit(
            content=text[:DISCORD_MESSAGE_LIMIT],
            allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException as e:
        print(f"[クイズ] 出題メッセージを編集できませんでした: {e!r}", flush=True)
        return False
    _note_sakurai_message(channel.id, stage_quiz_message_id)
    return True


async def _post_quiz_question(channel, quiz, starter_message_id=None) -> bool:
    """7問セットの1問をDiscordへ出す。送れたら True。

    Discord側の書き込みは最小限にする: 1問目だけ新規メッセージ
    （開始した人の発言への返信）で出し、2問目以降は同じメッセージを
    編集する。途中結果・順位も同じメッセージの編集で見せ、新規投稿は
    最終ランキングだけにする。番号リアクションは最初の1回だけ付ける。
    """
    global stage_quiz_message_id
    web_server = _stage_server()
    lines = "\n".join(f"{NUMBER_EMOJIS[i]} {o}" for i, o in enumerate(quiz["options"]))
    text = (f"クイズですよ〜！第{quiz['question_no']}問／{quiz['total_questions']}問"
            f"（最大{quiz['max_points']}点）\n{quiz['q']}\n{lines}\n"
            "20秒以内に、番号のリアクションか1〜4を書いて答えてくださいね〜。")
    if not web_server.reserve_announce(text):
        return True   # 同じ出題が既に出ている（二重に出さない）
    if quiz.get("question_no", 1) > 1 and await _edit_quiz_message(channel, text):
        return True
    sent = await _send_sakurai(channel, text, silent=web_server.discord_silent(),
                               reply_to_id=starter_message_id)
    stage_quiz_message_id = sent.id
    _stage_later(_add_quiz_reactions(sent))
    return True


async def start_quiz(channel, starter_key=None, starter_name=None,
                     starter_avatar=None, starter_message_id=None) -> None:
    """7問セットを開始する。進行（合間5秒・順位・最終ランキング）はサーバー側が持つ。"""
    web_server = _stage_server()

    async def post_question(quiz):
        return await _post_quiz_question(channel, quiz,
                                         starter_message_id=starter_message_id)

    await web_server.start_quiz_from_web(
        starter_key, post_question=post_question,
        starter_name=starter_name, starter_avatar=starter_avatar)


async def _finish_quiz_now(channel, reason: str = "time") -> bool:
    """いまの1問を締める。結果と順位はサーバー側がサイトとDiscordへ出す。"""
    # 出題メッセージIDは結果の編集と最終ランキングの返信先に使うので残す。
    # 次のセットの1問目で新しいメッセージに置き換わる。
    return await _stage_server().finish_quiz_now(reason)


async def start_oogiri(channel, starter_key=None, starter_message_id=None) -> None:
    global stage_oogiri_open, stage_oogiri_message_id
    from services.stage import oogiri_plain, parse_oogiri
    items = parse_oogiri(bot_drive.get_text("oogiri.txt") or "")
    now = time.time()
    oogiri = _stage_server().stage_state.start_oogiri(
        now, items, participants=_stage_server().stage_state.participants(now, [starter_key]))
    stage_oogiri_open = True
    sent = await _send_sakurai(
        channel,
        f"大喜利ですよ〜！お題は「{oogiri_plain(oogiri['prompt'])}」\n2分以内に、このメッセージに返信して回答してくださいね〜。",
        silent=_stage_server().discord_silent(), reply_to_id=starter_message_id)
    stage_oogiri_message_id = sent.id
    said = _stage_server().bot_say(f"大喜利ですよ〜。お題は、{oogiri_plain(oogiri['prompt'])}")
    _stage_server().set_oogiri_prompt_chat(said.get("chat"), discord_id=sent.id)
    # サイトでは背景画像の中央にお題を出す
    _stage_server().stage_event("oogiri", "", {"on": True, **_stage_server().stage_state.oogiri_view(time.time())})
    _stage_later(_finish_oogiri_later(channel, oogiri["ends_at"] - time.time()))


async def _finish_oogiri_now(channel, reason: str = "time") -> bool:
    """大喜利を終わらせて採点・発表する（二重発表はしない）。"""
    global stage_oogiri_open, stage_oogiri_message_id
    web_server = _stage_server()
    oogiri = web_server.stage_state.end_oogiri()
    stage_oogiri_open = False
    prompt_message_id = stage_oogiri_message_id
    stage_oogiri_message_id = None
    if not oogiri:
        return False
    text = await web_server.oogiri_finish_text(oogiri)
    web_server.note_oogiri_result(oogiri["prompt"], text)
    web_server.stage_event("oogiri", "", {"on": False, "prompt": oogiri["prompt"],
                                          "reason": reason, "result_text": text})
    await _stage_post(channel, text, reply_to_id=prompt_message_id)
    return True


async def _finish_oogiri_later(channel, delay: float) -> None:
    await asyncio.sleep(max(delay, 0))
    if _stage_server().stage_state.oogiri:   # 全員回答で既に終わっていたら何もしない
        await _finish_oogiri_now(channel, "time")


def stage_intent(text: str) -> str | None:
    # 「!クイズ」や「クイズしよう」なら quiz、「大喜利やろ」なら oogiri。それ以外は None（AI の会話に回す）
    for word, kind in (("クイズ", "quiz"), ("大喜利", "oogiri")):
        if word in text and (text.startswith("!") or re.search(r"しよ|やろ|やって|出して|出題|始め|スタート", text)):
            return kind
    return None


async def handle_stage_command(message: discord.Message, text: str) -> bool:
    from services import chat_sync
    vote = chat_sync.parse_vote_command(text)
    if vote:
        from services.stage import StageError
        web_server = _stage_server()
        ident = await resolve_member_identity(message.author, getattr(message, "guild", None))
        web_server.chat_add(ident["name"], text, avatar=ident["avatar"], color=ident["color"],
                            src="discord", discord_id=message.id)
        try:
            await web_server.start_poll_from_web(*vote)
        except StageError as e:
            await message.reply(str(e), mention_author=False,
                                allowed_mentions=discord.AllowedMentions.none())
        return True
    kind = stage_intent(text)
    if not kind:
        return False
    from services.stage import StageError
    ident = await resolve_member_identity(message.author, getattr(message, "guild", None))
    _stage_server().chat_add(ident["name"], text, avatar=ident["avatar"], color=ident["color"],
                             src="discord", discord_id=message.id)
    try:
        if kind == "quiz":
            await start_quiz(message.channel, starter_key=f"discord:{message.author.id}",
                             starter_name=ident["name"], starter_avatar=ident["avatar"],
                             starter_message_id=message.id)
        else:
            await start_oogiri(message.channel, starter_key=f"discord:{message.author.id}",
                               starter_message_id=message.id)
    except StageError as e:
        await message.reply(str(e), mention_author=False,
                            allowed_mentions=discord.AllowedMentions.none())
    return True


async def _stage_slash(interaction: discord.Interaction, start) -> None:
    from services.stage import StageError
    await interaction.response.defer(ephemeral=True)
    try:
        await start(interaction.channel, starter_key=f"discord:{interaction.user.id}")
        await interaction.followup.send("出しましたよ〜", ephemeral=True)
    except StageError as e:
        await interaction.followup.send(str(e), ephemeral=True)


@bot.tree.command(name="quiz", description="クイズ7問セットを出しますよ〜（各20秒・速く正解するほど高得点です）")
async def quiz_command(interaction: discord.Interaction):
    await _stage_slash(interaction, start_quiz)


@bot.tree.command(name="oogiri", description="大喜利のお題を出しますよ〜（2分間、チャンネルに書かれた発言が回答になります）")
async def oogiri_command(interaction: discord.Interaction):
    await _stage_slash(interaction, start_oogiri)


# ===== S-coin（櫻井bot内の仮想通貨。台帳は services/scoin.py） =====

def scoin_storage_note() -> str:
    """保存先の明記。Upstash未設定なら再起動で消えることを伝える。"""
    if scoin.ledger.persistent() and not scoin.ledger.load_failed:
        return ""
    return "（保存先が未設定なので、再起動で残高は消えますよ〜）"


def scoin_ranking_text() -> str:
    rows = scoin.ledger.ranking(10)
    if not rows:
        return "S-coinを持っている人はまだいませんね〜。クイズや大喜利で稼げますよ〜。"
    lines = [f"{i + 1}位 {row['name']}さん {row['balance']:,} S"
             for i, row in enumerate(rows)]
    return "S-coinランキングですよ〜！\n" + "\n".join(lines) + scoin_storage_note()


@bot.tree.command(name="scoin", description="自分のS-coin残高と直近の増減を見ますよ〜")
async def scoin_command(interaction: discord.Interaction):
    await scoin.ledger.ensure_loaded()
    name = member_identity(interaction.user, interaction.guild)["name"]
    try:
        acct = scoin.ledger.ensure_account(interaction.user.id, name, time.time())
    except scoin.ScoinError as e:
        await interaction.response.send_message(str(e), ephemeral=True)
        return
    lines = [f"{name}さんのS-coinは {acct.balance:,} S ですよ〜{scoin_storage_note()}"]
    for entry in scoin.ledger.history(interaction.user.id, 5):
        sign = "+" if entry["delta"] > 0 else ""
        lines.append(f"- {entry['label']} {sign}{entry['delta']} S（残高 {entry['balance']} S）")
    lines.append("稼ぎ方：クイズ7問セットの総合スコアがそのままS-coinになります。大喜利入賞50S・投票5Sなど。"
                 "サイトの＋メニュー「S-coin」から残高やスパチャも見られますよ〜。")
    await interaction.response.send_message("\n".join(lines), ephemeral=True)


@bot.tree.command(name="scoin_ranking", description="S-coinの残高ランキングを見ますよ〜")
async def scoin_ranking_command(interaction: discord.Interaction):
    await scoin.ledger.ensure_loaded()
    await interaction.response.send_message(scoin_ranking_text(), ephemeral=True)


@bot.tree.command(name="scoin_adjust", description="S-coinを手動で調整しますよ〜（管理者だけ・理由必須）")
@discord.app_commands.describe(user="対象の人", amount="増減（マイナスも可）", reason="理由（履歴に残ります）")
async def scoin_adjust_command(interaction: discord.Interaction,
                               user: discord.User, amount: int, reason: str):
    if not is_admin(interaction):
        await interaction.response.send_message(ADMIN_ONLY_MESSAGE, ephemeral=True)
        return
    await scoin.ledger.ensure_loaded()
    name = member_identity(user, interaction.guild)["name"]
    try:
        result = scoin.ledger.admin_adjust(
            user.id, name, amount, reason, interaction.user.id, time.time(),
            idempotency_key=f"admin:{interaction.id}")
    except scoin.ScoinError as e:
        await interaction.response.send_message(str(e), ephemeral=True)
        return
    await interaction.response.send_message(
        f"{name}さんのS-coinを {amount:+,} S 調整しましたよ〜"
        f"（残高 {result['balance']:,} S、理由：{reason}）", ephemeral=True)


@bot.event
async def on_raw_reaction_add(payload: discord.RawReactionActionEvent):
    global _quiz_reaction_warned
    # クイズの番号リアクションを答えとして受け取る。押したリアクションはすぐ消して、正解・不正解を書く
    if bot.user and payload.user_id == bot.user.id:
        return
    if payload.message_id != stage_quiz_message_id or str(payload.emoji) not in NUMBER_EMOJIS:
        return
    channel = bot.get_channel(payload.channel_id)
    if channel is None:
        return
    member = payload.member
    ident = member_identity(member, getattr(channel, "guild", None)) if member else {}
    name = ident.get("name") or "参加者"
    from services import chat_sync
    avatar = chat_sync.safe_avatar_url(ident.get("avatar"))
    web_server = _stage_server()
    idx = NUMBER_EMOJIS.index(str(payload.emoji))
    accepted = web_server.stage_state.answer_quiz(
        f"discord:{payload.user_id}", name, idx, time.time(), avatar=avatar)
    try:
        await channel.get_partial_message(payload.message_id).remove_reaction(payload.emoji, member or discord.Object(id=payload.user_id))
    except discord.Forbidden as e:   # 「メッセージの管理」権限がないと消せない。何度も出さない
        if not _quiz_reaction_warned:
            _quiz_reaction_warned = True
            print(f"[クイズ] リアクションを消せませんでした（権限がありません）: {e!r}", flush=True)
    except Exception as e:   # 消せなくても回答は数える。ここで落ちると全員回答の終了判定が飛ぶ
        print(f"[クイズ] リアクションを消せませんでした: {e!r}", flush=True)
    if not accepted:
        return   # 2回目以降の答えと、時間切れのあとは数えない
    # 正解かどうかは終了後にだけ出す。全員が選んだらそこで終わる。
    if web_server.stage_state.quiz_all_answered(time.time()):
        await _finish_quiz_now(channel, "all")


def color_hex(colour) -> str | None:
    """役職の色（Discord の Colour）を #rrggbb に。色が無い（既定）なら None。"""
    value = getattr(colour, "value", 0) or 0
    return f"#{value:06x}" if value else None


async def sync_channel_reply(message: discord.Message) -> None:
    # Web画面と同じ会話の部屋に入れて、返事を作る（性格は web_persona）。返事はこのチャンネルにも出し、Web画面でも読み上げる
    from prompts import is_crazy
    from services.stage import StageError, is_emoji_only
    from web_talk import server as web_server   # Web画面と同じプログラムの中にある会話の部屋を使う（ここで読むのは、動いている時だけ）
    from services import chat_sync
    ident = await resolve_member_identity(message.author, getattr(message, "guild", None))
    name, color, avatar = ident["name"], ident["color"], ident["avatar"]
    # 「-」（独り言）と「#」（見出し）は、AI は返事せず、サイトのチャットとコメントに出すだけ（「-」は外して出す）
    if chat_sync.is_silent(message.content):
        body = chat_sync.strip_dash(message.clean_content)[:300]
        if body:
            web_server.chat_add(name, body, avatar=avatar, src="discord", color=color, discord_id=message.id)
            web_server.stage_comment(name, body, f"discord:{message.author.id}")
        return
    text = message.clean_content.strip()[:300]
    if not text:
        return
    user_key = f"discord:{message.author.id}"

    # 絵文字ちょうど1文字の発言はリアクションとしてだけ数え、サイトの
    # チャットには出さない（Discord 側の元の発言は消さない。
    # 絵文字2文字以上・文字混じりは通常の発言として扱う）
    raw = message.content.strip()
    if is_emoji_only(raw):
        try:
            web_server.stage_react(user_key, name, raw)
        except StageError:
            pass   # 連打はリアクションに数えない
        return

    # 大喜利の受付中は、bot のお題に返信した発言を回答として集める
    if stage_oogiri_open and message.reference and message.reference.message_id == stage_oogiri_message_id:
        accepted = web_server.stage_state.submit_oogiri(user_key, name, text, time.time())
        # 回答をチャットにも引用付きで出し、全員回答ならそこで終了する
        prompt_chat = (web_server.stage_state.oogiri or {}).get("prompt_chat")
        web_server.chat_add(name, text, avatar=avatar, src="discord", color=color,
                            discord_id=message.id, reply_to=prompt_chat)
        if accepted and web_server.stage_state.oogiri_all_answered(time.time()):
            await _finish_oogiri_now(message.channel, "all")
            return

    # クイズ中は、番号（1〜4・①〜④）・選択肢そのものを書いても参戦できる。
    # スパチャの数字判定より先に見る（「1」がスパチャにならないように）。
    # 回答はチャットにも出し、AIの通常返信には回さない。
    quiz_now = web_server.stage_state.quiz
    if quiz_now:
        from services.stage import parse_quiz_answer_text
        answer_index = parse_quiz_answer_text(text, quiz_now.get("options") or [])
        if answer_index is not None:
            accepted = web_server.stage_state.answer_quiz(
                user_key, name, answer_index, time.time(), avatar=avatar)
            web_server.chat_add(name, text, avatar=avatar, src="discord",
                                color=color, discord_id=message.id)
            web_server.stage_comment(name, text, user_key)
            if accepted and web_server.stage_state.quiz_all_answered(time.time()):
                await _finish_quiz_now(message.channel, "all")
            return

    # 0〜50000 の数字だけの発言は、スパチャ（サイトで読み上げ、Discord にも書く）
    if STAGE_SUPERCHAT_RE.fullmatch(text):
        try:
            _, sc_text = web_server.stage_superchat(user_key, name, text)
        except StageError as e:
            await message.reply(str(e), mention_author=False,
                                allowed_mentions=discord.AllowedMentions.none())
            return
        web_server.chat_add(name, text, avatar=avatar, color=color, src="discord", discord_id=message.id)
        web_server.chat_add(web_server.ai_display_name(), sc_text, app=True, src="discord")
        await _send_sakurai(message.channel, sc_text, reply_to_id=message.id)
        return

    # S-coinの残高・ランキング（!残高 / !ランキング。AIには回さない）
    if text in ("!残高", "!scoin", "!S-coin", "!ランキング"):
        await scoin.ledger.ensure_loaded()
        if text == "!ランキング":
            await _send_sakurai(message.channel, scoin_ranking_text(),
                                reply_to_id=message.id)
        else:
            try:
                acct = scoin.ledger.ensure_account(message.author.id, name, time.time())
            except scoin.ScoinError as e:
                await _send_sakurai(message.channel, str(e), reply_to_id=message.id)
                return
            await _send_sakurai(
                message.channel,
                f"{name}さんのS-coinは {acct.balance:,} S ですよ〜{scoin_storage_note()}",
                reply_to_id=message.id)
        return

    # 舞台のコマンド（!クイズ・!大喜利・!投票）はAIに回さず、このチャンネルで出題する
    if await handle_stage_command(message, text):
        return

    # この発言は、サイトの右から左へ流れるコメントにも出す。
    # チャット一覧へは返事の生成より先に入れる（AIの上限や失敗で
    # Discord→サイトの同期まで消えないように）。
    web_server.stage_comment(name, text, user_key)
    reply_to = None
    ref = getattr(message, "reference", None)
    resolved = getattr(ref, "resolved", None) if ref else None
    if resolved is not None and getattr(resolved, "clean_content", ""):
        reply_to = {"discord_id": str(resolved.id),
                    "name": member_identity(resolved.author, getattr(message, "guild", None))["name"],
                    "text": resolved.clean_content.strip()[:200]}
    user_chat = web_server.chat_add(name, text, avatar=avatar, src="discord",
                                    color=color, discord_id=message.id,
                                    reply_to=reply_to)
    if not web_server.model_budget.any_available(web_server.WEB_CHAIN):
        return
    greeting = web_server.stage_greet(name)   # 新しい発言者なら入室挨拶
    # 挨拶と返事は意味の切れ目で区切り、別メッセージで順番に出す
    try:
        async with message.channel.typing():
            entry = await web_server.beta_reply(name, text, is_crazy(text), avatar=avatar,
                                                color=color, reply_to=reply_to,
                                                user_chat=user_chat)
    except Exception as e:
        print(f"[同期] 返事を作れませんでした: {e!r}", flush=True)
        if greeting:
            await _stage_post(message.channel, greeting, already_in_chat=True,
                              reply_to_id=message.id)
        return
    # サイト側と同じ投稿キューを通す（区切り・順番・二重投稿を守る）
    # 挨拶はユーザーの発言への返信、返事は挨拶（無ければユーザーの発言）への
    # 返信にして、どちらも新しいヘッダーで区切れるようにする
    if greeting:
        await web_server.announce_to_discord(greeting, reply_to_id=message.id)
        await web_server.announce_to_discord(entry["text"])
    else:
        await web_server.announce_to_discord(entry["text"], reply_to_id=message.id)


@bot.event
async def on_message(message: discord.Message):
    # ボット自身や他のボット、Webhook（他のボットの中継）の発言には反応しない（メンションの往復を防ぐ）
    # サイトから出した自前投稿（Webhook / bot 経由）も ID で判別して反応しない（二重反応防止）
    if message.author.bot or message.webhook_id is not None:
        # 別作者（サイト投稿のWebhook・他bot）の発言が入れば、次は自然に
        # 新しいヘッダーになる。櫻井自身の投稿では区切りの起点を消さない。
        if is_sync_channel(message.channel) and not (
                bot.user is not None and message.author.id == bot.user.id
                and message.webhook_id is None):
            _reset_sakurai_chain(message.channel.id)
        return
    try:
        if _stage_server().is_own_post(message.id):
            return
    except Exception:
        pass

    # 同期するチャンネルの発言は、Web画面の会話として返事する
    if is_sync_channel(message.channel):
        _reset_sakurai_chain(message.channel.id)
        await sync_channel_reply(message)
        return

    # 「ウェブで話そう」と送られたら、リンクとアクセスコードを個人宛てに送る
    if WEB_TALK_TRIGGER in message.content:
        await send_web_talk_dm(message)
        return

    # コマンド（!join など）以外で、ボットがメンションされたら会話する
    if (
        bot.user in message.mentions
        and not message.content.startswith(bot.command_prefix)
    ):
        natural = MENTION_PATTERN.sub("", message.content).strip()
        # 添付ファイルがあるときは、変換として扱う（言葉の反応はしない）
        if message.attachments or not await handle_natural_command(message, natural):
            await handle_mention(message)

    await bot.process_commands(message)


# ウェブで話す画面の案内（リンクとアクセスコード）。コードは || で囲み、Discord で隠す
WEB_TALK_TRIGGER = "ウェブで話そう"


def web_talk_message() -> str | None:
    # リンクは WEB_TALK_URL、なければ Render が自動で入れる RENDER_EXTERNAL_URL を使う
    url = os.getenv("WEB_TALK_URL") or os.getenv("RENDER_EXTERNAL_URL", "")
    key = os.getenv("WEB_ACCESS_KEY", "")
    if not url or not key:
        return None
    return f"ウェブで話せますよ〜\n{url}\nアクセスコード：||{key}||"


async def send_web_talk_dm(message: discord.Message) -> None:
    text = web_talk_message()
    if text is None:
        await message.reply(get_msg("web_link_missing"))
        return
    try:
        await message.author.send(text)
        await message.reply("個人宛てにリンクをお送りしましたよ〜")
    except discord.Forbidden:
        await message.reply("個人宛てに送れませんでした。このサーバーからのDMを許可してくださいね〜")


def get_attachments(message: discord.Message) -> list[discord.Attachment]:
    # 自分の添付がなければ、返信先のメッセージの添付を使う
    if message.attachments:
        return list(message.attachments)
    ref = message.reference.resolved if message.reference else None
    if isinstance(ref, discord.Message):
        return list(ref.attachments)
    return []


async def handle_conversion(message: discord.Message, attachment: discord.Attachment, text: str) -> None:
    src = normalize(os.path.splitext(attachment.filename)[1])
    if not src:
        await message.reply("このファイル形式は変換に対応していませんよ〜")
        return

    dst = detect_target(text, src)
    if dst is None:
        supported = ", ".join(sorted(FORMAT_ALIASES))
        await message.reply(f"変換先の形式を指定してくださいね〜（例: 「これをjpegにして」）。\n対応形式: {supported}")
        return

    if attachment.size > MAX_FILE_BYTES:
        await message.reply("ファイルが大きすぎますよ〜（25MBまで）。")
        return

    async with message.channel.typing():
        try:
            data = await attachment.read()
            outputs = await asyncio.to_thread(convert_file, data, src, dst)
        except UnsupportedConversion as e:
            await message.reply(f"{e}")
            return
        except Exception as e:
            await message.reply(f"変換に失敗しましたね〜: `{e}`")
            return

    if any(len(b) > MAX_FILE_BYTES for _, b in outputs):
        await message.reply("変換後のファイルが大きすぎて送信できませんよ〜")
        return

    files = [discord.File(io.BytesIO(b), filename=n) for n, b in outputs[:MAX_UPLOAD_FILES]]
    note = "（先頭ページのみ）" if src == "pdf" and dst != "txt" and len(outputs) == MAX_PDF_PAGES else ""
    await message.reply(f"{src} → {dst} に変換しましたよ〜{note}", files=files)


async def handle_mention(message: discord.Message) -> None:
    # メンション部分を取り除いて本文だけを取り出す
    text = MENTION_PATTERN.sub("", message.content).strip()

    # 添付ファイルがあれば、会話ではなくファイル変換として扱う
    attachments = get_attachments(message)
    if attachments:
        await handle_conversion(message, attachments[0], text)
        return

    if not text:
        await message.reply("何かお話しかけてくださいね！")
        return

    if len(text) > MAX_CHAT_CHARS:
        await message.reply(f"長すぎますね〜（{MAX_CHAT_CHARS}文字までです）。")
        return

    chain = DEEP_CHAIN if is_deep(text) else NORMAL_CHAIN
    if not budget_available(chain):
        await message.reply(BUDGET_MESSAGE)
        return

    quota_key = take_quota(message.author.id)
    if quota_key is None:
        await message.reply(QUOTA_MESSAGE)
        return

    history = chat_history[message.channel.id]
    # 誰の発言か分かるように名前を付け、タグで囲んでデータとして渡す
    history.append({
        "role": "user",
        "content": wrap_user_message(text, message.author.name),
    })

    async with message.channel.typing():
        try:
            reply_text, used_tokens, used_model = await generate_reply([
                {"role": "system", "content": build_system_prompt(extra=await knowledge.lookup(text), crazy=discord_crazy(text))},
                *history,
            ], models=chain)
            await record_tokens(used_tokens, message.author.id, used_model)
        except Exception as e:
            history.pop()  # 失敗した発言は履歴に残さない
            refund_quota(quota_key)
            if "429" in str(e):
                # 無料枠の上限（1分・1日）に当たった場合は、分かりやすく案内する
                await message.reply("今は混み合っています。少し待ってから、もう一度話しかけてくださいね〜")
            else:
                await message.reply(f"はい！はい！エラーが発生しました: `{e}`")
            return

    reply_text = strip_emotions(sanitize_reply(reply_text))
    history.append({"role": "assistant", "content": reply_text[:HISTORY_CHAR_LIMIT]})
    # AIの返答で @everyone などが鳴らないように、メンションを無効にする
    files = []
    if wants_voice_reply(text):
        # 「音声で話して」と言われたときは、返事も音声で付ける（失敗したら文字だけ）
        try:
            audio_bytes = await synthesize_speech(cut_at_sentence(reply_text, TALK_CHAR_LIMIT), crazy=discord_crazy(text))
            files.append(discord.File(io.BytesIO(audio_bytes), filename="reply.mp3"))
        except Exception:
            pass
    await message.reply(
        reply_text[:DISCORD_MESSAGE_LIMIT],
        files=files,
        allowed_mentions=discord.AllowedMentions.none(),
    )


# Groq と Fish Audio で返事を作り、音声ファイル（mp3）を添付して送る（/talk）
# （VCの再生は、Renderの音声通信が使えないため使わない）
TALK_INPUT_LIMIT = 300


@bot.tree.command(name="talk", description="AIに話しかけますよ〜（返事と音声が届きますよ〜）")
@discord.app_commands.describe(text="話しかける文章")
async def talk_command(interaction: discord.Interaction, text: str):
    await run_talk(interaction, text, NORMAL_CHAIN)


@bot.tree.command(name="deep", description="詳しく答えてほしいときに使いますよ〜（賢いモデルで答えますよ〜）")
@discord.app_commands.describe(text="聞きたいこと")
async def deep_command(interaction: discord.Interaction, text: str):
    await run_talk(interaction, text, DEEP_CHAIN)


async def run_talk(interaction: discord.Interaction, text: str, models: list[str]) -> None:
    if not text:
        await interaction.response.send_message(get_msg("talk_empty"), ephemeral=True)
        return
    if len(text) > TALK_INPUT_LIMIT:
        await interaction.response.send_message(get_msg("talk_too_long", limit=TALK_INPUT_LIMIT), ephemeral=True)
        return
    if not budget_available(models):
        await interaction.response.send_message(BUDGET_MESSAGE, ephemeral=True)
        return
    quota_key = take_quota(interaction.user.id)
    if quota_key is None:
        await interaction.response.send_message(QUOTA_MESSAGE, ephemeral=True)
        return

    await interaction.response.defer(thinking=True)
    try:
        # ① Groq APIでAIの返答テキストを生成
        raw_reply, used_tokens, used_model = await generate_reply([
            {"role": "system", "content": build_system_prompt(extra=await knowledge.lookup(text), crazy=discord_crazy(text))},
            {"role": "user", "content": wrap_user_message(text, interaction.user.name)},
        ], models=models)
        await record_tokens(used_tokens, interaction.user.id, used_model)
        reply_text = strip_emotions(sanitize_reply(raw_reply))[:DISCORD_MESSAGE_LIMIT - 10]

        # 音声にする分は短くして、音声の料金を抑える
        audio_bytes = await synthesize_speech(
            cut_at_sentence(reply_text, TALK_CHAR_LIMIT), crazy=discord_crazy(text)
        )
        audio_file = discord.File(io.BytesIO(audio_bytes), filename="reply.mp3")
        await interaction.followup.send(
            reply_text,
            file=audio_file,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except Exception as e:
        refund_quota(quota_key)
        await interaction.followup.send(get_msg("error_generic", error=e), ephemeral=True)


PERSONA_MAX_CHARS = 1000


# 性格の確認・変更・リセット（サーバーの管理者だけが使える）。結果は本人にだけ見える。
@bot.tree.command(name="persona", description="AIの性格を確認・変更・リセットしますよ〜（管理者だけ）")
@discord.app_commands.describe(action="確認・変更・リセットのどれか", text="変更するときの性格の文章")
@discord.app_commands.choices(action=[
    discord.app_commands.Choice(name="確認", value="show"),
    discord.app_commands.Choice(name="変更", value="set"),
    discord.app_commands.Choice(name="リセット", value="reset"),
])
async def persona_command(
    interaction: discord.Interaction,
    action: discord.app_commands.Choice[str],
    text: str = "",
):
    if not is_admin(interaction):
        await interaction.response.send_message(get_msg("admin_only_persona"), ephemeral=True)
        return

    if action.value == "show":
        msg = f"現在の性格:\n```\n{current_persona()[:1500]}\n```"
    elif action.value == "set":
        if not text.strip():
            msg = "変更するには text に性格の文章を入れてください。"
        elif len(text) > PERSONA_MAX_CHARS:
            msg = f"長すぎます（{PERSONA_MAX_CHARS}文字までです）。"
        else:
            set_persona(text)
            msg = "性格を変えました。再起動すると元に戻ります。"
    else:
        reset_persona()
        msg = "元の性格に戻しました。"
    await interaction.response.send_message(msg, ephemeral=True)


# ファイルを指定の形式に変換する（/convert）。変換結果は、チャンネルに送る。
# 変換元は添付ファイルの拡張子で決める。変換先は選んでもらう。
CONVERT_TARGETS = ["jpg", "png", "webp", "gif", "bmp", "pdf", "txt", "mp3", "wav", "ogg", "mp4"]


@bot.tree.command(name="convert", description="添付したファイルを、選んだ形式に変換しますよ〜")
@discord.app_commands.describe(
    file="変換するファイル（25MBまで）",
    format="変換先の形式",
)
@discord.app_commands.choices(format=[
    discord.app_commands.Choice(name=f, value=f) for f in CONVERT_TARGETS
])
async def convert_command(
    interaction: discord.Interaction,
    file: discord.Attachment,
    format: str,
):
    src = normalize(os.path.splitext(file.filename)[1])
    if not src:
        await interaction.response.send_message("このファイル形式は変換に対応していませんよ〜", ephemeral=True)
        return
    if src == format:
        await interaction.response.send_message("同じ形式には変換できませんよ〜", ephemeral=True)
        return
    if file.size > MAX_FILE_BYTES:
        await interaction.response.send_message("ファイルが大きすぎますよ〜（25MBまで）。", ephemeral=True)
        return

    await interaction.response.defer(thinking=True)
    try:
        data = await file.read()
        outputs = await asyncio.to_thread(convert_file, data, src, format)
    except UnsupportedConversion as e:
        await interaction.followup.send(f"{e}", ephemeral=True)
        return
    except Exception as e:
        await interaction.followup.send(f"変換に失敗しましたね〜: `{e}`", ephemeral=True)
        return

    if any(len(b) > MAX_FILE_BYTES for _, b in outputs):
        await interaction.followup.send("変換後のファイルが大きすぎて送信できませんよ〜", ephemeral=True)
        return

    files = [discord.File(io.BytesIO(b), filename=n) for n, b in outputs[:MAX_UPLOAD_FILES]]
    note = "（先頭ページのみ）" if src == "pdf" and format != "txt" and len(outputs) == MAX_PDF_PAGES else ""
    await interaction.followup.send(
        f"{src} → {format} に変換しましたよ〜{note}",
        files=files,
        allowed_mentions=discord.AllowedMentions.none(),
    )


# 今日の使用量を表示する（/usage）。結果は本人にだけ見える。
@bot.tree.command(name="usage", description="今日のAIの使用量を表示しますよ〜")
async def usage_command(interaction: discord.Interaction):
    today = today_jst()
    stored = await usage_store.totals(today, interaction.user.id)
    mine = daily_usage.get((interaction.user.id, today), 0)
    msg = (
        "今日の使用量\n"
        f"- 全体のトークン：{stored['tokens']:,}（{stored['requests']}回）\n"
        f"- あなたのトークン：{stored['user_tokens']:,}（{stored['user_requests']}回）\n"
        f"- あなたの回数：{mine} / {DAILY_LIMIT_PER_USER}"
    )
    await interaction.response.send_message(msg, ephemeral=True)


# 話題カードを使って話題を振る（/topic と、メンションでの話題リクエスト）
async def topic_speech(category: str | None = None) -> str | None:
    """話題カードを使って櫻井の話題文を作る。カードが無ければ None。"""
    card = await _stage_server().get_topic_card(category)
    if card is None:
        return None
    messages = [
        {"role": "system", "content": build_system_prompt()},
        {"role": "user", "content": "次の話題カードを使って、みんなに話題を提供してください。3文までにしてください。\n"
                                    f"{card.prompt_block()}"},
    ]
    text, used, model = await generate_reply(messages)
    await record_tokens(used, None, model)
    text = (text or "").strip()
    if not text:
        return None
    if card.source_line():
        text = f"{text}\n{card.source_line()}"
    return text


@bot.tree.command(name="topic", description="櫻井が実際のニュースや出来事から話題を振りますよ〜")
@discord.app_commands.describe(category="話題の種類（省略するとおまかせ）")
@discord.app_commands.choices(category=[
    discord.app_commands.Choice(name=label, value=key)
    for key, label in topic_service.CATEGORY_LABELS.items()])
async def topic_command(interaction: discord.Interaction,
                        category: discord.app_commands.Choice[str] | None = None):
    if not budget_available(NORMAL_CHAIN):
        await interaction.response.send_message("もうあなたとは話したくない", ephemeral=True)
        return
    await interaction.response.defer()
    text = await topic_speech(category.value if category else None)
    if text is None:
        text = "えー、今は話題の材料が集まっていないんですよね〜。少し待ってからもう一度どうぞ〜"
    await interaction.followup.send(text, allowed_mentions=discord.AllowedMentions.none())


# 使えるコマンドの一覧と使い方を表示する（/help）。本人にだけ見える。
@bot.tree.command(name="help", description="コマンドの一覧と使い方を表示しますよ〜")
async def help_command(interaction: discord.Interaction):
    lines = ["コマンドの一覧ですよ〜"]
    for cmd in sorted(bot.tree.get_commands(), key=lambda c: c.name):
        lines.append(f"- `/{cmd.name}`：{cmd.description}")
    lines += [
        "",
        "使い方の例",
        f"- `/talk text:こんにちは`：AIに話しかけますよ〜（{TALK_INPUT_LIMIT}文字まで）。返事は文字と音声で届きますよ〜",
        "- `/say text:…`：文章を、みんなに送りますよ〜。voice:音声ありを選ぶと、音声も付きますよ〜",
        "- `/cheer`：チャンネルのみんなに応援メッセージを送りますよ〜（30秒の間隔があります）",
        "- `/virtual`：ウェブで話す画面のリンクとアクセスコードを見せますよ〜",
        "- `/usage`：今日の使用量と、あなたの残りの回数を見せますよ〜",
        "- `/convert`：添付したファイルを、選んだ形式（jpg・png・pdf・mp3 など）に変換しますよ〜",
        "- `/search`：まず会話の記録から探して、無ければウェブで調べますよ〜",
        "- `/topic`：実際のニュースや出来事から話題を振りますよ〜（種類も選べます）",
        "- `/code`：HTMLのページを作りますよ〜（直すときは fix_of に前のページのIDを入れてね）",
        "- `/reset`：このチャンネルの会話の履歴を消しますよ〜",
        "- `/deep`：詳しく答えてほしいときに使いますよ〜（賢いモデルで答えますよ〜）",
        "- `/model`：AIが使っているモデルを見せますよ〜",
        "- `/persona`：AIの性格を見る・変える・元に戻しますよ〜（管理者だけ）",
        "- `/deta`：チャンネルの会話を、件数（既定1000）と前から・後ろからを選んで、テキストで取り出しますよ〜（管理者だけ）",
        "",
        "※ この一覧と結果は、あなただけに見えますよ〜",
    ]
    await interaction.response.send_message("\n".join(lines), ephemeral=True)


# 使っているモデルを表示する（/model）。本人にだけ見える。
@bot.tree.command(name="model", description="AIが使っているモデルと、今日の残りを表示しますよ〜")
async def model_command(interaction: discord.Interaction):
    def line(model: str) -> str:
        used = model_budget.used_today(model)
        limit = model_budget.model_limit(model)
        state = "" if model_budget.available(model) else "（今日は上限です）"
        return f"  - `{model}`：{used:,} / {limit:,}{state}"

    msg = "使っているモデル（今日の使用量 / 切り替えの上限）\n"
    msg += "- 普段の会話と検索：\n" + "\n".join(line(m) for m in NORMAL_CHAIN) + "\n"
    msg += "- 詳しく答えるとき（/deep など）：\n" + "\n".join(line(m) for m in DEEP_CHAIN) + "\n"
    msg += f"- 音声：`{FISH_MODEL}`（Fish Audio）"
    await interaction.response.send_message(msg, ephemeral=True)

# 管理者用コマンドを使える役職の名前（カンマ区切りで ADMIN_ROLE_NAMES に変えられる）
ADMIN_ROLE_NAMES = {
    name.strip()
    for name in os.getenv("ADMIN_ROLE_NAMES", "幹部,班長,副班長").split(",")
    if name.strip()
}


def is_admin(interaction: discord.Interaction) -> bool:
    """サーバーの管理者、または ADMIN_ROLE_NAMES の役職を持つ人かどうか。"""
    if interaction.guild is None:
        return False
    member = interaction.user
    if getattr(member, "guild_permissions", None) and member.guild_permissions.administrator:
        return True
    return any(role.name in ADMIN_ROLE_NAMES for role in getattr(member, "roles", []))


ADMIN_ONLY_MESSAGE = get_msg("admin_only")


# このチャンネルの会話の履歴を消す（/reset）。結果は本人にだけ見える。
@bot.tree.command(name="reset", description="このチャンネルの会話の履歴を消しますよ〜")
async def reset_command(interaction: discord.Interaction):
    chat_history[interaction.channel_id].clear()
    await interaction.response.send_message(get_msg("reset_done"), ephemeral=True)


# 応答の速さを確かめる（/ping）
@bot.tree.command(name="ping", description="ボットが動いているか、応答の速さを確かめますよ〜")
async def ping_command(interaction: discord.Interaction):
    ms = round(bot.latency * 1000)
    await interaction.response.send_message(get_msg("pong", ms=ms), ephemeral=True)


# 今日の利用状況（全体）を表示する（/stats。管理者だけ）
@bot.tree.command(name="stats", description="今日の利用状況を表示しますよ〜（管理者だけ）")
async def stats_command(interaction: discord.Interaction):
    if not is_admin(interaction):
        await interaction.response.send_message(ADMIN_ONLY_MESSAGE, ephemeral=True)
        return
    today = today_jst()
    stored = await usage_store.totals(today_jst())
    total_tokens = stored["tokens"]
    requests = stored["requests"]
    users = len({uid for (uid, day), n in daily_usage.items() if day == today and n > 0})
    channels = sum(1 for history in chat_history.values() if history)
    models = sorted(set(NORMAL_CHAIN + DEEP_CHAIN + SEARCH_CHAIN + SEARCH_KEYS))
    model_lines = "\n".join(
        f"  - `{m}`：{model_budget.used_today(m):,} / {model_budget.model_limit(m):,}" for m in models
    )
    msg = (
        "今日の利用状況（全体）\n"
        f"- トークン（全部）：{total_tokens:,}\n"
        f"- 回数：{requests}回（{users}人）\n"
        f"- モデルごと（使用量 / 切り替えの上限）：\n{model_lines}\n"
        f"- 会話中のチャンネル：{channels}\n"
        f"- 狂気モード：{'ON' if force_crazy else 'OFF'}"
    )
    await interaction.response.send_message(msg, ephemeral=True)


# Google ドライブの bot フォルダを読み直す（/load）。管理者だけ
@bot.tree.command(name="load", description="Google ドライブの bot フォルダを読み直しますよ〜（管理者だけ）")
async def load_command(interaction: discord.Interaction):
    if not is_admin(interaction):
        await interaction.response.send_message(ADMIN_ONLY_MESSAGE, ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    try:
        sizes = await bot_drive.reload()
    except bot_drive.BotDriveError as e:
        await interaction.followup.send(get_msg("load_failed", error=str(e)), ephemeral=True)
        return
    files = "\n".join(f"- {name}：{size:,} バイト" for name, size in sizes.items()) or "（対象のファイルがありません）"
    await interaction.followup.send(get_msg("load_done", files=files), ephemeral=True)


# 狂気モードを切り替える（/crazy。管理者だけ）
@bot.tree.command(name="crazy", description="狂気モードをON/OFFしますよ〜。ONの間は、メンションの返事がすべて狂いますよ〜（管理者だけ）")
@discord.app_commands.describe(state="ON か OFF")
@discord.app_commands.choices(state=[
    discord.app_commands.Choice(name="ON", value="on"),
    discord.app_commands.Choice(name="OFF", value="off"),
])
async def crazy_command(interaction: discord.Interaction, state: discord.app_commands.Choice[str]):
    global force_crazy
    if not is_admin(interaction):
        await interaction.response.send_message(ADMIN_ONLY_MESSAGE, ephemeral=True)
        return
    force_crazy = state.value == "on"
    msg = "狂気モードを強制的にONにしました。" if force_crazy else "狂気モードをOFFにしました。"
    await interaction.response.send_message(msg, ephemeral=True)


CHEER_MESSAGES = get_list("cheer_messages")
CHEER_COOLDOWN_SECONDS = 30
cheer_last_sent: dict[int, float] = {}


# チャンネルのみんなに応援メッセージを送る（/cheer）。全員に見える。連続で送れないように間隔を空ける。
def cheer_text(channel_id: int) -> str:
    """応援メッセージの文章を返す。続けて送られないように、制限中は案内の文章を返す。"""
    now = time.monotonic()
    last = cheer_last_sent.get(channel_id)
    if last is not None and now - last < CHEER_COOLDOWN_SECONDS:
        wait = int(CHEER_COOLDOWN_SECONDS - (now - last))
        return get_msg("cooldown", wait=wait)
    cheer_last_sent[channel_id] = now
    return f"## {random.choice(CHEER_MESSAGES)}"


@bot.tree.command(name="cheer", description="チャンネルのみんなに応援メッセージを送りますよ〜！")
async def cheer_command(interaction: discord.Interaction):
    text = cheer_text(interaction.channel_id)
    await interaction.response.send_message(
        text,
        ephemeral=not text.startswith("## "),
        allowed_mentions=discord.AllowedMentions.none(),
    )


# ウェブで話す画面のリンクとアクセスコードを、本人にだけ表示する（/virtual）
@bot.tree.command(name="virtual", description="ウェブで話すためのリンクとアクセスコードを表示しますよ〜")
async def virtual_command(interaction: discord.Interaction):
    text = web_talk_message()
    if text is None:
        await interaction.response.send_message(get_msg("web_link_missing"), ephemeral=True)
        return
    await interaction.response.send_message(text, ephemeral=True)


# 入力した文章を、みんなに送る（/say）。管理者も、ほかの人と同じ表示・同じ上限にする（管理者だとわからないように）。
@bot.tree.command(name="say", description="入力した文章を、みんなに送りますよ〜（音声も付けられますよ〜）")
@discord.app_commands.describe(text="送る文章（300文字まで）", voice="音声も作るか（省略するとテキストだけ）")
@discord.app_commands.choices(voice=[
    discord.app_commands.Choice(name="音声あり", value="yes"),
    discord.app_commands.Choice(name="テキストだけ", value="no"),
])
async def say_command(
    interaction: discord.Interaction,
    text: str,
    voice: discord.app_commands.Choice[str] | None = None,
):
    if len(text) > TALK_INPUT_LIMIT:
        await interaction.response.send_message(get_msg("talk_too_long", limit=TALK_INPUT_LIMIT), ephemeral=True)
        return
    # /say は AI を使わないので、AI の上限では止めない
    quota_key = take_quota(interaction.user.id)
    if quota_key is None:
        await interaction.response.send_message(QUOTA_MESSAGE, ephemeral=True)
        return
    # Web画面（β版）でも読み上げる
    try:
        from web_talk import server as web_server
        web_server.beta_add("AI", text, [{"emotion": None, "text": text}])
    except Exception as e:
        print(f"[/say] サイトへ送れませんでした: {e!r}", flush=True)
    mentions = discord.AllowedMentions.none()
    with_voice = voice is not None and voice.value == "yes"
    if not with_voice:
        await interaction.response.send_message(text, allowed_mentions=mentions)
        return
    await interaction.response.defer()
    try:
        audio = await synthesize_speech(text)
    except Exception:
        daily_usage[quota_key] -= 1   # 音声が作れなかった分は数えない
        await interaction.followup.send(get_msg("voice_failed"), ephemeral=True)
        return
    await interaction.followup.send(
        text,
        file=discord.File(io.BytesIO(audio), filename="say.mp3"),
        allowed_mentions=mentions,
    )

# 指定したチャンネルの会話を取り出して、テキストファイルで本人にだけ渡す（/deta。管理者だけ）
# 1行＝1発言：[日時] 名前: 内容。ボットの発言は含めない（件数にも数えない）。
# 件数の既定は1000件。古い順（前から）か、新しい順（後ろから・最新から遡る）で取る。出力は、どちらでも古い順。
@bot.tree.command(name="deta", description="指定したチャンネルの会話を取り出しますよ〜（既定は前から1000件。管理者だけ）")
@discord.app_commands.describe(
    channel="取り出すチャンネル（省略すると、今のチャンネル）",
    count="取り出す件数（ボットの発言を除く。既定は1000）",
    order="どちらから取るか（既定は前から）",
)
@discord.app_commands.choices(order=[
    discord.app_commands.Choice(name="前から（古い順）", value="oldest"),
    discord.app_commands.Choice(name="後ろから（最新から遡る）", value="newest"),
])
async def deta_command(
    interaction: discord.Interaction,
    channel: discord.TextChannel | None = None,
    count: discord.app_commands.Range[int, 1, 10000] = 1000,
    order: str = "oldest",
):
    if not is_admin(interaction):
        await interaction.response.send_message(ADMIN_ONLY_MESSAGE, ephemeral=True)
        return
    target = channel or interaction.channel
    perms = target.permissions_for(interaction.guild.me)
    if not (perms.view_channel and perms.read_message_history):
        await interaction.response.send_message(get_msg("no_history_permission"), ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    # ボットの発言を除いて、人の発言を count 件集める。新しい順の場合は、集めたあとで古い順に並べ直す
    picked = []
    async for message in target.history(limit=None, oldest_first=(order == "oldest")):
        if len(picked) >= count:
            break
        if message.author.bot:
            continue
        picked.append(message)
    if order != "oldest":
        picked.reverse()
    lines = []
    for message in picked:
        stamp = message.created_at.astimezone(JST).strftime("%Y-%m-%d %H:%M")
        # メールアドレス・パスワード・||伏せ字|| は、AIを使わずに伏せてから書き出す
        text = mask_sensitive(message.content.replace("\r", "").replace("\n", " / "))
        for attachment in message.attachments:
            text += f" [添付: {attachment.filename}]"
        lines.append(f"[{stamp}] {message.author.display_name}: {text}")
    body = "\n".join(lines) or "（発言がありませんでした）"
    file = discord.File(io.BytesIO(body.encode("utf-8-sig")), filename=f"{target.name}-history.txt")
    await interaction.followup.send(
        get_msg("deta_done", mention=target.mention, count=len(lines)),
        file=file,
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )

# 「音声で話して」と言われたときは、返事も音声で送る
VOICE_REPLY_TRIGGERS = ("音声で話して", "声で話して", "音声で答えて", "声で答えて")


def wants_voice_reply(text: str) -> bool:
    return any(t in text for t in VOICE_REPLY_TRIGGERS)


async def start_health_server() -> None:
    # Koyeb などのWebサービスは、PORT で HTTP に応答しないと「異常」と判定される。
    # PORT が設定されているときだけ、ヘルスチェック用の小さなサーバーを立てる。
    port = os.getenv("PORT")
    if not port:
        return

    from aiohttp import web

    app = web.Application()
    app.router.add_get("/", lambda request: web.Response(text="ok"))
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(port)).start()


async def sync_global_commands() -> None:
    # Activity のエントリーポイント（type 4）は、全体上書きに含めないと消せず 50240 で失敗する。
    # 既存のものを、そのままの形で上書きの内容に含める（全サーバーで今までどおり出る）。
    app_id = bot.application_id
    payload = [c.to_dict(bot.tree) for c in bot.tree._get_all_commands()]
    for c in await bot.http.get_global_commands(app_id):
        if c.get("type") == 4:
            payload.append({k: v for k, v in c.items() if k not in ("id", "application_id", "version")})
    await bot.http.bulk_upsert_global_commands(app_id, payload=payload)


async def setup_hook() -> None:
    # 再起動の後も、今日の使用量を続きから数えられるように、保存された値を読み直す
    today = today_jst()
    daily_tokens[today] = (await usage_store.totals(today))["tokens"]
    # モデルごとの使用量も、続きから数えられるように読み直す
    await model_budget.load_today(NORMAL_CHAIN + DEEP_CHAIN + SEARCH_CHAIN + SEARCH_KEYS)
    # HTTP の応答は main.py（Web画面と同じポート）が受け持つので、ここでは立てない
    # Google ドライブの bot フォルダを読む（失敗しても、ボットは起動する）
    if bot_drive.configured():
        try:
            await bot_drive.reload()
            print("[Drive] bot フォルダを読みました", flush=True)
        except Exception as e:
            print(f"[Drive] 読めませんでした: {e!r}", flush=True)
    # スラッシュコマンドを Discord に登録する（反映まで数分〜1時間かかることがある）
    # 全体上書きは、Activity のエントリーポイント（自動のコマンド）を消せずに失敗することがある（50240）
    # 失敗してもボットは起動し続ける（登録済みのコマンドはそのまま使える）
    try:
        await sync_global_commands()
    except discord.HTTPException as e:
        print(f"[同期] スラッシュコマンドを登録できませんでした: {e!r}", flush=True)
    bot.loop.create_task(auto_talk_loop())   # 話すチャンネルが無ければ、何もしない


bot.setup_hook = setup_hook

@bot.tree.command(name="code", description="HTMLのページを作りますよ〜（リンクで結果を見られますよ〜）")
@discord.app_commands.describe(
    request="作ってほしいページの内容",
    fix_of="直したいページのID（前に作ったページのリンクの最後の部分。直すときだけ入れますよ〜）",
)
async def build_code_page(user_id: int, request: str, fix_of: str | None) -> tuple[str, discord.File | None]:
    """HTMLのページを作り、返す文章と .html ファイルを返す。失敗したときは理由の文章だけを返す。"""
    try:
        keys = await code_store.take_quota(user_id)
    except code_store.QuotaError as e:
        return f"{e}", None

    previous = None
    if fix_of:
        previous = await code_store.load_page(fix_of.rstrip("/").split("/")[-1])
        if previous is None:
            await code_store.refund_quota(keys)
            return get_msg("code_fix_missing"), None

    try:
        html_text, used = await codegen.generate_html(request, previous)
    except codegen.CodeGenError as e:
        await code_store.refund_quota(keys)
        return f"{e}", None
    except Exception as e:
        print(f"[/code] 作れませんでした: {e!r}", flush=True)
        await code_store.refund_quota(keys)
        return get_msg("code_failed"), None

    await record_tokens(used, user_id)
    page_id = await code_store.save_page(html_text)
    base = os.getenv("WEB_TALK_URL") or os.getenv("RENDER_EXTERNAL_URL", "")
    link = f"{base}/view/{page_id}" if base else f"（ページID：{page_id}）"
    title = code_store.page_title(html_text)
    file = discord.File(io.BytesIO(html_text.encode("utf-8")), filename=f"{page_id}.html")
    return get_msg("code_done", title=title, link=link, page_id=page_id), file


async def code_command(interaction: discord.Interaction, request: str, fix_of: str | None = None):
    await interaction.response.defer(thinking=True)
    text, file = await build_code_page(interaction.user.id, request, fix_of)
    kwargs = {"file": file} if file else {}
    await interaction.followup.send(text, allowed_mentions=discord.AllowedMentions.none(), **kwargs)


# 言葉で /code・/cheer を呼ぶ（メンションの本文で判断する）
CODE_PATTERN = re.compile(r"(html|HTML).*(作って|作成して|制作して|書いて)|ゲーム.*(作って|作成して|制作して)")
CHEER_TRIGGERS = ("励まして", "応援して", "元気づけて")


def wants_code(text: str) -> bool:
    return bool(CODE_PATTERN.search(text))


def wants_cheer(text: str) -> bool:
    return any(t in text for t in CHEER_TRIGGERS)


# コードの相談（エラーの修正、動きの説明など）の言葉。強い言葉は単独で、弱い言葉は参照や コード があるときだけ使う
CODING_STRONG_WORDS = ("エラー", "error", "Error", "バグ", "直して", "動かない", "コード", "関数", "プログラム", "python", "Python", "javascript", "JavaScript", "discord.py", "html", "HTML", "css", "CSS")
CODING_WEAK_WORDS = ("なんで", "どうして", "なぜ", "説明して", "どういう意味")


def wants_coding_help(text: str, has_reference: bool) -> bool:
    if "```" in text:
        return True
    if any(w in text for w in CODING_STRONG_WORDS):
        return True
    return has_reference and any(w in text for w in CODING_WEAK_WORDS)


async def referenced_text(message: discord.Message) -> str | None:
    """返信先の発言の本文を返す（無ければ None）。"""
    ref = message.reference
    if ref is None or ref.message_id is None:
        return None
    target = ref.resolved if isinstance(ref.resolved, discord.Message) else None
    if target is None:
        try:
            target = await message.channel.fetch_message(ref.message_id)
        except discord.HTTPException:
            return None
    content = target.content.strip()
    return content[:3000] if content else None


async def build_coding_answer(user_id: int, question: str, referenced: str | None) -> tuple[list[str], discord.File | None]:
    """コードの相談に答える。返す文章の一覧と、長いときの全文ファイルを返す。"""
    try:
        keys = await code_store.take_quota(user_id)
    except code_store.QuotaError as e:
        return [f"{e}"], None
    try:
        text, used, truncated = await coding.answer(question, referenced)
    except GeminiError as e:
        await code_store.refund_quota(keys)
        return [str(e)], None
    except Exception as e:
        print(f"[コード相談] 答えられませんでした: {e!r}", flush=True)
        await code_store.refund_quota(keys)
        return [get_msg("code_failed")], None

    await record_tokens(used, user_id)
    if truncated:
        text += "\n\n（長すぎて途中で切れましたよ〜。もう少し絞って聞いてくださいね〜）"
    chunks = coding.split_for_discord(text)
    if len(chunks) > 3:
        file = discord.File(io.BytesIO(text.encode("utf-8")), filename="answer.md")
        return [chunks[0], "続きは、ファイルにしましたよ〜"], file
    return chunks, None


async def send_chunks_reply(message: discord.Message, chunks: list[str], file: discord.File | None) -> None:
    for i, chunk in enumerate(chunks):
        kwargs = {"file": file} if (file and i == len(chunks) - 1) else {}
        if i == 0:
            await message.reply(chunk, allowed_mentions=discord.AllowedMentions.none(), **kwargs)
        else:
            await message.channel.send(chunk, allowed_mentions=discord.AllowedMentions.none(), **kwargs)


async def handle_natural_command(message: discord.Message, text: str) -> bool:
    """メンションの言葉が /code・/cheer・コードの相談に当たれば処理して True を返す。"""
    if wants_code(text):
        if not text:
            return False
        async with message.channel.typing():
            reply_text, file = await build_code_page(message.author.id, text, None)
        kwargs = {"file": file} if file else {}
        await message.reply(reply_text, allowed_mentions=discord.AllowedMentions.none(), **kwargs)
        return True
    want_topic, asked_category = topic_service.detect_topic_request(text)
    if want_topic:
        async with message.channel.typing():
            reply_text = await topic_speech(asked_category)
        if reply_text is None:
            reply_text = "えー、今は話題の材料が集まっていないんですよね〜。少し待ってからもう一度どうぞ〜"
        await message.reply(reply_text, allowed_mentions=discord.AllowedMentions.none())
        return True
    if wants_cheer(text):
        await message.channel.send(cheer_text(message.channel.id), allowed_mentions=discord.AllowedMentions.none())
        return True
    if wants_search(text):
        async with message.channel.typing():
            chunks, file = await run_search(message.author.id, text)
        await send_chunks_reply(message, chunks, file)
        return True
    if not text:
        return False
    reference = await referenced_text(message)
    if wants_coding_help(text, has_reference=reference is not None):
        async with message.channel.typing():
            chunks, file = await build_coding_answer(message.author.id, text, reference)
        await send_chunks_reply(message, chunks, file)
        return True
    return False


# 調べ物（/search と「調べて」などの言葉）。Groq のウェブ検索、Drive の資料、最近の会話を使う
SEARCH_TRIGGERS = ("調べて", "検索して", "ググって", "調べてほしい", "調べてくれ")


def wants_search(text: str) -> bool:
    return any(t in text for t in SEARCH_TRIGGERS)


async def run_search(user_id: int, query: str) -> tuple[list[str], discord.File | None]:
    """調べて、答えの文章の一覧と長いときの全文ファイルを返す。"""
    quota_key = take_quota(user_id)
    if quota_key is None:
        return [QUOTA_MESSAGE], None
    if not any(model_budget.available(k) for k in SEARCH_KEYS):
        refund_quota(quota_key)
        return [SEARCH_LIMIT_MESSAGE], None
    try:
        knowledge_text = await knowledge.lookup(query)
        # まず /deta の記録から、質問に関係する行を探す。見つかれば、記録だけで答える（ウェブは使わない）
        records_text = await deta_search.excerpts(query)
        text, used, used_model = "", 0, None
        if records_text:
            completion, used_model = await search_complete(
                messages=web_search.build_record_messages(query, knowledge_text, records_text),
                reasoning_effort="low",
                max_completion_tokens=MAX_REPLY_TOKENS,
            )
            text = web_search.clean_answer(completion.choices[0].message.content)
            used = completion.usage.total_tokens if completion.usage else 0
            if "見当たら" in text:
                # 記録に答えが無ければ、記録の答えは捨ててウェブで調べる（「分からない」で終わらせない）
                await record_tokens(used, user_id, used_model)
                text = ""
        if not text:
            completion, used_model = await search_complete(
                messages=web_search.build_messages(query, knowledge_text, None),
                tools=web_search.GROQ_SEARCH_TOOLS,
                tool_choice="required",
                reasoning_effort="low",
                max_completion_tokens=MAX_REPLY_TOKENS,
            )
            text = web_search.clean_answer(completion.choices[0].message.content)
            used += completion.usage.total_tokens if completion.usage else 0
    except SearchLimitError:
        refund_quota(quota_key)
        return [SEARCH_LIMIT_MESSAGE], None
    except Exception as e:
        print(f"[調べる] 失敗: {e!r}", flush=True)
        refund_quota(quota_key)
        return [get_msg("search_failed")], None

    await record_tokens(used, user_id, used_model)
    if not text:
        return [get_msg("search_failed")], None
    chunks = coding.split_for_discord(text)
    if len(chunks) > 3:
        file = discord.File(io.BytesIO(text.encode("utf-8")), filename="search.md")
        return [chunks[0], "続きは、ファイルにしましたよ〜"], file
    return chunks, None


@bot.tree.command(name="search", description="調べますよ〜（まず会話の記録から探して、無ければウェブで調べますよ〜）")
@discord.app_commands.describe(query="調べたいこと")
async def search_command(interaction: discord.Interaction, query: str):
    await interaction.response.defer(thinking=True)
    chunks, file = await run_search(interaction.user.id, query)
    for i, chunk in enumerate(chunks):
        kwargs = {"file": file} if (file and i == len(chunks) - 1) else {}
        await interaction.followup.send(chunk, allowed_mentions=discord.AllowedMentions.none(), **kwargs)


# ボットの起動（main.py から import されたときは起動しない）
if __name__ == "__main__":
    bot.run(DISCORD_TOKEN)
