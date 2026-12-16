import asyncio
import io
import os
import random
import re
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone

import discord

from config.messages import get_list, get_msg
from services import bot_drive, codegen, code_store, coding, knowledge, model_budget, usage_store, web_search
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

# 会話に使うGroqのモデル。llama-3.3-70b-versatile は2026年8月に停止されたため、後継を既定にする
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-20b")            # 普段の会話（軽くて安い）
GROQ_DEEP_MODEL = os.getenv("GROQ_DEEP_MODEL", "openai/gpt-oss-120b")  # 「詳しく教えて」や /deep で使う（賢い）
GROQ_SEARCH_MODEL = os.getenv("GROQ_SEARCH_MODEL", "openai/gpt-oss-20b")  # 調べ物（/search）で使う
GROQ_FALLBACK_MODEL = os.getenv("GROQ_FALLBACK_MODEL", "qwen/qwen3.8-27b")  # 上のモデルの1日・1分の上限に当たったときの予備
# 上から順に試す。制限（429）に当たったら、次のモデルで答える
NORMAL_CHAIN = [GROQ_MODEL, GROQ_FALLBACK_MODEL]
DEEP_CHAIN = [GROQ_DEEP_MODEL, GROQ_MODEL, GROQ_FALLBACK_MODEL]
SEARCH_CHAIN = [GROQ_SEARCH_MODEL, GROQ_FALLBACK_MODEL]
# 調べ物は、ウェブ検索（browser_search）が使える gpt-oss だけで答える。普段の会話とは別に上限を数える
SEARCH_MODELS = [m for m in SEARCH_CHAIN if m.startswith("openai/gpt-oss")]
SEARCH_KEYS = [m + model_budget.SEARCH_SUFFIX for m in SEARCH_MODELS]
SEARCH_LIMIT_MESSAGE = "今日は、調べ物の上限に達しました。明日また調べられますよ〜"
# メンションでの会話で、チャンネルごとに保持するメッセージ数の上限
HISTORY_LIMIT = 3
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
JST = timezone(timedelta(hours=9))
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
chat_history: dict[int, deque] = defaultdict(lambda: deque(maxlen=HISTORY_LIMIT))
MENTION_PATTERN = re.compile(r"<@!?\d+>")
# 利用回数の記録（ユーザーID, 日付）→ 回数。再起動するとリセットされる
daily_usage: dict[tuple[int, str], int] = defaultdict(int)


def take_quota(user_id: int) -> tuple[int, str] | None:
    """利用回数を1つ使う。上限に達していれば None を返す。"""
    today = datetime.now(JST).strftime("%Y-%m-%d")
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


def today_jst() -> str:
    return datetime.now(JST).strftime("%Y-%m-%d")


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
    if channel is None or not (10 <= datetime.now(timezone(timedelta(hours=9))).hour < 22):
        return
    if not budget_available(NORMAL_CHAIN):
        return
    recent = [m async for m in channel.history(limit=12)]
    recent.reverse()
    if not recent or (datetime.now(timezone.utc) - recent[-1].created_at).total_seconds() > AUTO_QUIET_SECONDS:
        return
    lines = "\n".join(f"{m.author.display_name}：{m.content}" for m in recent if m.content)
    messages = [
        {"role": "system", "content": build_system_prompt()},
        {"role": "user", "content": f"<会話>\n{lines}\n</会話>\n"
            "この会話に、自然に一言だけ加えてください（相づち、感想、ちょっとした話題など）。2文までにしてください。"},
    ]
    text, used, model = await generate_reply(messages)
    await record_tokens(used, None, model)
    text = (text or "").strip()
    if text:
        await channel.send(text, allowed_mentions=discord.AllowedMentions.none())


@bot.event
async def on_ready():
    print(f"ログイン成功ですよ〜: {bot.user.name}")


def is_sync_channel(channel) -> bool:
    # 指定したチャンネルの発言は、Web画面（β版）と同期する。チャンネルの名前（#なし）か ID。settings.txt の SYNC_CHANNEL か環境変数
    raw = (bot_drive.setting("SYNC_CHANNEL", os.getenv("SYNC_CHANNEL", "")) or "").strip().lstrip("#")
    if not raw:
        return False
    return channel.id == int(raw) if raw.isdigit() else channel.name == raw


# ===== 舞台：同期チャンネルとサイトで共有する遊び（AIは使わない） =====
# 入口は同期チャンネルでの「!投票」「!クイズ」「!大喜利」「!スパチャ」などの
# コマンドと、メッセージへのリアクション。状態は web_talk/server.py の舞台が持つ。
STAGE_NUMBER_EMOJIS = ["1️⃣", "2️⃣", "3️⃣", "4️⃣"]
stage_vote_message_id: int | None = None
stage_announced: set = set()   # 結果をもう発表した投票・クイズ・大喜利の目印


def _stage_server():
    from web_talk import server as web_server
    return web_server


async def _stage_send(channel, text: str):
    return await channel.send(text, allowed_mentions=discord.AllowedMentions.none())


async def _announce_stage_later(channel, delay: float, key, make_text) -> None:
    """投票・クイズ・大喜利の締め切り後に、結果をチャンネルへ発表する。"""
    await asyncio.sleep(delay)
    if key in stage_announced:
        return
    stage_announced.add(key)
    if len(stage_announced) > 100:
        stage_announced.clear()
    try:
        web_server = _stage_server()
        web_server.stage_tick_events()   # サイト側が先に進めていても、結果は状態から読む
        text = make_text(web_server.stage_snapshot())
    except Exception as e:
        print(f"[舞台] 結果を発表できませんでした: {e!r}", flush=True)
        return
    if text and ("text", text) not in stage_announced:
        stage_announced.add(("text", text))   # 早めに締め切った場合など、二重に発表しない
        await _stage_send(channel, text)


def _vote_result_text(snapshot: dict) -> str | None:
    vote = snapshot.get("vote")
    if not vote or not vote["closed"] or not vote["result"]:
        return None
    winners = vote["result"]["winners"]
    if not winners:
        return "投票は、誰も入れないまま終わりましたね〜。"
    return f"投票の結果は「{'」と「'.join(winners)}」ですよ〜。サイトでも櫻井が反応しますね〜。"


def _quiz_result_text(snapshot: dict) -> str | None:
    quiz = snapshot.get("quiz")
    if not quiz or not quiz["closed"] or quiz["winner"]:
        return None   # 正解者がいた場合は、その場で発表済み
    return f"クイズは時間切れですよ〜。正解は「{quiz['options'][quiz['answer']]}」でした。{quiz['why']}"


def _oogiri_answers_text(snapshot: dict) -> str | None:
    oogiri = snapshot.get("oogiri")
    if not oogiri or oogiri["phase"] != "voting":
        return None
    lines = "\n".join(f"{i + 1}. {a['name']}さん「{a['text']}」" for i, a in enumerate(oogiri["answers"]))
    return f"大喜利の回答がそろいましたよ〜。気に入った回答に「!いいね 番号」で投票してくださいね〜。\n{lines}"


def _oogiri_result_text(snapshot: dict) -> str | None:
    oogiri = snapshot.get("oogiri")
    if not oogiri or oogiri["phase"] != "done" or not oogiri["result"]:
        return None
    winner = oogiri["result"]["winner"]
    if not winner:
        return "大喜利は、回答がないまま終わりましたね〜。"
    return f"大喜利の優勝は{winner['name']}さんですよ〜。「{winner['text']}」いけるね！"


async def handle_stage_command(message: discord.Message, text: str) -> bool:
    """同期チャンネルの舞台コマンドを処理する。処理したら True（AIには回さない）。"""
    global stage_vote_message_id
    from services.stage import EMOJI_TO_REACTION, StageError
    web_server = _stage_server()
    name = (message.author.display_name or "参加者")[:12]
    user_key = f"discord:{message.author.id}"
    body = text[1:].strip() if text[:1] in ("!", "！") else ""
    command, _, arg = body.partition(" ")
    arg = arg.strip()

    # 絵文字だけの発言はリアクションとして扱う
    if not body and text in EMOJI_TO_REACTION:
        command, arg = "リアクション", text
    if command not in ("投票", "クイズ", "答え", "大喜利", "大喜利終了", "回答", "いいね",
                       "スパチャ", "リアクション", "舞台"):
        return False
    try:
        web_server.stage_tick_events()
        if command == "舞台":
            await _stage_send(message.channel,
                              "舞台の遊びですよ〜\n"
                              "・!投票 ラーメン/踊る/寝る … 投票を始める（リアクションか !投票 番号 で投票）\n"
                              "・!クイズ … クイズを始める（答えは番号だけ送るか !答え 番号）\n"
                              "・!大喜利 … 大喜利を始める（!回答 文章、!大喜利終了、!いいね 番号）\n"
                              "・!スパチャ 500 応援メッセージ … 疑似スパチャ（実際の決済はありません）\n"
                              "・👏🔥😂❤️⚡ のリアクション … サイトに飛んで、狂気ゲージがたまります")
        elif command == "リアクション":
            reaction = EMOJI_TO_REACTION.get(arg)
            if not reaction:
                raise StageError("リアクションは 👏🔥😂❤️⚡ のどれかですよ〜")
            result = web_server.stage_react(user_key, name, reaction)
            if result["full"]:
                await _stage_send(message.channel, "うわぁぁぁああ！狂気ゲージが満タンですよ〜！はい！？")
        elif command == "スパチャ":
            amount, _, msg = arg.partition(" ")
            result = web_server.stage_superchat(user_key, name, amount, msg.strip())
            await _stage_send(message.channel,
                              f"🎉 疑似スパチャ（実際の決済はありません）\n"
                              f"{result['name']}さんから{result['amount']:,}円分「{result['message']}」"
                              f"ありがとうございますね〜。サイトにも大きく出していますよ〜。")
            if result["full"]:
                await _stage_send(message.channel, "うわぁぁぁああ！狂気ゲージが満タンですよ〜！はい！？")
        elif command == "投票" and arg.isdigit():
            snap = web_server.stage_state.cast_vote(user_key, int(arg) - 1, time.time())
            await _stage_send(message.channel, f"{name}さんの投票を受け付けましたよ〜（今{sum(snap['counts'])}票）。")
        elif command == "投票":
            title, sep, options_text = arg.partition(":")
            if not sep:
                title, sep, options_text = arg.partition("：")
            if not sep:
                title, options_text = "次に何をしますか？", arg
            options = [o.strip() for o in re.split(r"[/／、]", options_text) if o.strip()]
            snap = web_server.stage_start_vote(title.strip(), options, name)
            lines = "\n".join(f"{STAGE_NUMBER_EMOJIS[i]} {option}" for i, option in enumerate(snap["options"]))
            sent = await _stage_send(
                message.channel,
                f"投票ですよ〜。{snap['title']}\n{lines}\n"
                f"リアクションか「!投票 番号」で投票してくださいね〜（{snap['ends_in']}秒）。サイトからも投票できます。")
            stage_vote_message_id = sent.id
            for emoji in STAGE_NUMBER_EMOJIS[:len(snap["options"])]:
                try:
                    await sent.add_reaction(emoji)
                except discord.HTTPException:
                    pass
            asyncio.create_task(_announce_stage_later(
                message.channel, snap["ends_in"] + 1, ("vote", snap["title"], int(time.time())),
                _vote_result_text))
        elif command == "クイズ":
            snap = web_server.stage_start_quiz(name)
            lines = "\n".join(f"{i + 1}. {option}" for i, option in enumerate(snap["options"]))
            await _stage_send(message.channel,
                              f"クイズですよ〜。{snap['q']}\n{lines}\n"
                              f"答えの番号だけ送るか「!答え 番号」で答えてくださいね〜（{snap['ends_in']}秒、1人1回）。")
            asyncio.create_task(_announce_stage_later(
                message.channel, snap["ends_in"] + 1, ("quiz", snap["q"], int(time.time())), _quiz_result_text))
        elif command == "答え":
            if not arg.isdigit():
                raise StageError("答えは番号で入れてくださいね〜（例: !答え 2）")
            result = web_server.stage_answer_quiz(user_key, name, int(arg) - 1)
            if result["closed"]:
                await _stage_send(message.channel,
                                  f"正解ですよ〜。{result['name']}さん、いけるね！{result['why']}")
            else:
                await _stage_send(message.channel, f"{result['name']}さん、残念でしたね〜。")
        elif command == "大喜利":
            snap = web_server.stage_start_oogiri(name)
            await _stage_send(message.channel,
                              f"大喜利ですよ〜。お題は「{snap['prompt']}」\n"
                              f"「!回答 文章」で答えてくださいね〜（{snap['ends_in']}秒）。")
            asyncio.create_task(_announce_stage_later(
                message.channel, snap["ends_in"] + 1, ("oogiri-voting", snap["prompt"], int(time.time())),
                _oogiri_answers_text))
            asyncio.create_task(_announce_stage_later(
                message.channel, snap["ends_in"] + 32, ("oogiri-result", snap["prompt"], int(time.time())),
                _oogiri_result_text))
        elif command == "回答":
            snap = web_server.stage_state.submit_oogiri(user_key, name, arg, time.time())
            await _stage_send(message.channel,
                              f"{name}さんの回答を受け付けましたよ〜（今{len(snap['answers'])}件）。")
        elif command == "いいね":
            if not arg.isdigit():
                raise StageError("回答の番号を入れてくださいね〜（例: !いいね 1）")
            web_server.stage_state.like_oogiri(user_key, int(arg) - 1, time.time())
            await _stage_send(message.channel, f"{name}さんの投票を受け付けましたよ〜。")
        elif command == "大喜利終了":
            snap = web_server.stage_finish_oogiri()
            text_out = _oogiri_answers_text({"oogiri": snap}) or _oogiri_result_text({"oogiri": snap})
            if text_out:
                await _stage_send(message.channel, text_out)
            if snap["phase"] == "voting":
                asyncio.create_task(_announce_stage_later(
                    message.channel, snap["ends_in"] + 1, ("oogiri-result", snap["prompt"], int(time.time())),
                    _oogiri_result_text))
    except StageError as e:
        await _stage_send(message.channel, str(e))
    return True


@bot.event
async def on_raw_reaction_add(payload: discord.RawReactionActionEvent):
    # 同期チャンネルのリアクションを、サイトの舞台に反映する
    if bot.user and payload.user_id == bot.user.id:
        return
    channel = bot.get_channel(payload.channel_id)
    if channel is None or not is_sync_channel(channel):
        return
    from services.stage import EMOJI_TO_REACTION, StageError
    web_server = _stage_server()
    member = None
    if payload.guild_id:
        guild = bot.get_guild(payload.guild_id)
        member = guild.get_member(payload.user_id) if guild else None
    name = (member.display_name if member else "参加者")[:12]
    emoji = str(payload.emoji)
    try:
        web_server.stage_tick_events()
        if payload.message_id == stage_vote_message_id and emoji in STAGE_NUMBER_EMOJIS:
            web_server.stage_state.cast_vote(
                f"discord:{payload.user_id}", STAGE_NUMBER_EMOJIS.index(emoji), time.time())
            return
        reaction = EMOJI_TO_REACTION.get(emoji)
        if not reaction:
            return
        result = web_server.stage_react(f"discord:{payload.user_id}", name, reaction)
        if result["full"]:
            await _stage_send(channel, "うわぁぁぁああ！狂気ゲージが満タンですよ〜！はい！？")
    except StageError:
        pass   # 連打などは静かに無視する（チャンネルを荒らさない）


async def sync_channel_reply(message: discord.Message) -> None:
    # Web画面と同じ会話の部屋に入れて、返事を作る（性格は web_persona）。返事はこのチャンネルにも出し、Web画面でも読み上げる
    from prompts import is_crazy
    from web_talk import server as web_server   # Web画面と同じプログラムの中にある会話の部屋を使う（ここで読むのは、動いている時だけ）
    # 「-」で始まる発言は、返事もサイトへの共有もしない（独り言など）
    if message.content.strip().startswith(("-", "－")):
        return
    text = message.clean_content.strip()[:300]
    if not text:
        return
    # 舞台のコマンド（!投票 など）はAIに回さず、サイトと共有する遊びとして処理する
    if await handle_stage_command(message, text):
        return
    # クイズ中は、番号だけの発言を答えとして受け取る
    if text in ("1", "2", "3", "4"):
        quiz = web_server.stage_state.quiz
        if quiz and not quiz["closed"] and time.time() < quiz["ends_at"]:
            await handle_stage_command(message, f"!答え {text}")
            return
    if not web_server.model_budget.any_available(web_server.WEB_CHAIN):
        return
    name = (message.author.display_name or "参加者")[:12]
    greeting = web_server.stage_greet(name)   # 新しい発言者なら入室挨拶
    if greeting:
        await _stage_send(message.channel, greeting)
    try:
        async with message.channel.typing():
            entry = await web_server.beta_reply(name, text, is_crazy(text))
    except Exception as e:
        print(f"[同期] 返事を作れませんでした: {e!r}", flush=True)
        return
    await message.channel.send(entry["text"], allowed_mentions=discord.AllowedMentions.none())


@bot.event
async def on_message(message: discord.Message):
    # ボット自身や他のボット、Webhook（他のボットの中継）の発言には反応しない（メンションの往復を防ぐ）
    if message.author.bot or message.webhook_id is not None:
        return

    # 同期するチャンネルの発言は、Web画面の会話として返事する
    if is_sync_channel(message.channel):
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
                {"role": "system", "content": build_system_prompt(extra=await knowledge.lookup(text), crazy=force_crazy)},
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
            audio_bytes = await synthesize_speech(cut_at_sentence(reply_text, TALK_CHAR_LIMIT), crazy=force_crazy)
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
            {"role": "system", "content": build_system_prompt(extra=await knowledge.lookup(text), crazy=force_crazy)},
            {"role": "user", "content": wrap_user_message(text, interaction.user.name)},
        ], models=models)
        await record_tokens(used_tokens, interaction.user.id, used_model)
        reply_text = strip_emotions(sanitize_reply(raw_reply))[:DISCORD_MESSAGE_LIMIT - 10]

        # 音声にする分は短くして、音声の料金を抑える
        audio_bytes = await synthesize_speech(
            cut_at_sentence(reply_text, TALK_CHAR_LIMIT), crazy=force_crazy or is_crazy(text)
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
    today = datetime.now(JST).strftime("%Y-%m-%d")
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
    await bot.tree.sync()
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
