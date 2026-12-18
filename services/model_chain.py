"""Groq のモデルチェーン（上から順に試し、制限に当たったら次へ）の組み立て。

以前は bot.py（Discord）と web_talk/server.py（Web画面）が別々に組み立てて
いて、同じ環境変数 GROQ_MODEL の既定値が食い違っていた（bot は軽い 20b、
Web は賢い 120b）。これは「Discord の通常会話は軽く安く、Web画面は
120b を優先する」という使い分けなので、既定値は統一せず、ここに
並べて書いて見えるようにする。GROQ_MODEL を設定すると両方に効く点も
従来どおり（設定したモデルが両方の先頭になる）。
"""

import os
from collections.abc import Callable
from dataclasses import dataclass

# llama-3.3-70b-versatile は2026年8月に停止されたため、gpt-oss を既定にする
BOT_MODEL_DEFAULT = "openai/gpt-oss-20b"    # Discord の普段の会話（軽くて安い）
WEB_MODEL_DEFAULT = "openai/gpt-oss-120b"   # Web画面の先頭（賢い方を優先）
DEEP_MODEL_DEFAULT = "openai/gpt-oss-120b"  # 「詳しく教えて」や /deep（賢い）
SEARCH_MODEL_DEFAULT = "openai/gpt-oss-20b"  # 調べ物（/search）
WEB_BACKUP_MODEL_DEFAULT = "openai/gpt-oss-20b"  # Web画面で 120b が上限のときの次
FALLBACK_MODEL_DEFAULT = "qwen/qwen3.8-27b"  # 上のモデルの1日・1分の上限に当たったときの予備

EnvGetter = Callable[[str, str], str]


@dataclass(frozen=True)
class BotModels:
    """Discord 側（bot.py）のモデルとチェーン。"""

    model: str
    deep_model: str
    search_model: str
    fallback_model: str
    normal_chain: list[str]
    deep_chain: list[str]
    search_chain: list[str]
    # 調べ物は、ウェブ検索（browser_search）が使える gpt-oss だけで答える
    search_models: list[str]


@dataclass(frozen=True)
class WebModels:
    """Web画面側（web_talk/server.py）のモデルとチェーン。"""

    model: str
    backup_model: str
    fallback_model: str
    chain: list[str]


def bot_models(getenv: EnvGetter = os.getenv) -> BotModels:
    model = getenv("GROQ_MODEL", BOT_MODEL_DEFAULT)
    deep_model = getenv("GROQ_DEEP_MODEL", DEEP_MODEL_DEFAULT)
    search_model = getenv("GROQ_SEARCH_MODEL", SEARCH_MODEL_DEFAULT)
    fallback_model = getenv("GROQ_FALLBACK_MODEL", FALLBACK_MODEL_DEFAULT)
    search_chain = [search_model, fallback_model]
    return BotModels(
        model=model,
        deep_model=deep_model,
        search_model=search_model,
        fallback_model=fallback_model,
        normal_chain=[model, fallback_model],
        deep_chain=[deep_model, model, fallback_model],
        search_chain=search_chain,
        search_models=[m for m in search_chain if m.startswith("openai/gpt-oss")],
    )


def web_models(getenv: EnvGetter = os.getenv) -> WebModels:
    model = getenv("GROQ_MODEL", WEB_MODEL_DEFAULT)
    backup_model = getenv("GROQ_WEB_BACKUP_MODEL", WEB_BACKUP_MODEL_DEFAULT)
    fallback_model = getenv("GROQ_FALLBACK_MODEL", FALLBACK_MODEL_DEFAULT)
    # Web画面は 120b → 20b → qwen の順に使う（上限に達したら次へ）
    return WebModels(
        model=model,
        backup_model=backup_model,
        fallback_model=fallback_model,
        chain=[model, backup_model, fallback_model],
    )
