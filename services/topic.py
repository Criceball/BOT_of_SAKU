"""櫻井botの「話題提供」機能のコアサービス。

ニュース等の素材（RSS/Atom/RDF、季節、今日は何の日、知識・部活・興味メモ）を
集め、Geminiに「話題カード」へ加工させてプールに貯める。会話側（Groq）は
``TopicCard.prompt_block()`` を受け取り、カードの事実の範囲内で話す。

設計上の約束:
- 出典URLは素材のURLをそのまま使い、GeminiにURLを作らせない。
- 重い話題（事件・事故・災害・戦争・死傷・逮捕・炎上・対立など）は出さない。
- 成人向け寄り・お酒・ギャンブル寄りなど、高校生の部活向けでない話題も出さない。
- フィード素材は公開日で鮮度を判定し、古い記事や公開日不明の記事は使わない。
  公開日はGeminiと会話側へ渡し、「○月○日の発表です」と言える形にする。
- 天気予報の数値や受験日程など、素材にない事実は捏造しない。
- refresh は失敗しても例外を投げず 0 を返す（呼び出し側がフォールバックする）。
"""

from __future__ import annotations

import asyncio
import email.utils
import html
import inspect
import json
import logging
import os
import random
import re
import time
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

log = logging.getLogger(__name__)

JST = timezone(timedelta(hours=9), "JST")

# カテゴリの重み（合計104。IT・ゲーム多め、一般ニュースは控えめ、
# 政治・スポーツはさらに控えめ）
CATEGORY_WEIGHTS: dict[str, int] = {
    "it": 18,
    "game": 18,
    "news": 6,
    "science": 8,
    "math": 8,
    "season": 8,
    "exam": 8,
    "earth": 5,
    "chemistry": 5,
    "physics": 5,
    "history": 5,
    "politics": 3,
    "sports": 3,
    "club": 4,
}

CATEGORY_LABELS: dict[str, str] = {
    "it": "IT",
    "game": "ゲーム",
    "news": "ニュース",
    "science": "科学",
    "math": "数学",
    "season": "季節",
    "exam": "受験",
    "earth": "地学",
    "chemistry": "化学",
    "physics": "物理",
    "history": "歴史",
    "politics": "政治",
    "sports": "スポーツ",
    "club": "部活",
}

# ニュース系カードの有効期限（時間）。季節・部活・知識系は7日。
NEWS_TTL_HOURS = 48
LONG_TTL_HOURS = 24 * 7

# フィード素材の鮮度上限（公開日からの日数）。これより古い記事は素材にしない。
# ニュース系は短め、科学系は少し長め（公開日を添えて話す）、季節は暦の話題
# なので1か月まで許す。カードの期限も「公開日＋鮮度上限」を超えない。
FRESHNESS_DAYS: dict[str, int] = {
    "it": 3,
    "game": 3,
    "news": 2,
    "politics": 3,
    "sports": 3,
    "science": 14,
    "earth": 14,
    "chemistry": 14,
    "physics": 14,
    "math": 14,
    "history": 14,
    "exam": 14,
    "season": 31,
    "club": 31,
}
DEFAULT_FRESHNESS_DAYS = 3

# 取得先フィード。規約配慮（いずれも非商用の部活内利用で、見出しと短い
# 要約・出典名・出典リンクのみ使い、本文は転載しない）:
# - 4Gamer: RSSの範囲での利用は自由と明記されている。
# - Publickey: 見出しと出典リンクのみ利用し、本文は転載しない。
# - JAXA / 国立天文台暦計算室: 公的機関の公開RSS。
# - Zenn: 公開フィード。
# - Nature: 公式RSS。私的・非商用利用の範囲で、見出しと短い要約・出典
#   リンクのみ使う。英語見出しはGeminiのカード化で日本語要約にする。
# - NPR: 利用規約で、個人のサイトやアプリへのContent Feedsの表示・抜粋・
#   リンクが出典明記を条件に認められている。一般ニュースとして使う。
# なお ITmedia はアプリ組み込みに相談が必要、NHK は再配信禁止のため使わない。
# BBC・朝日新聞・時事通信なども、再配信やAIへの素材利用に制限があるため使わない。
FEEDS: list[dict] = [
    {"name": "4Gamer", "url": "https://www.4gamer.net/rss/index.xml", "category": "game"},
    {"name": "Publickey", "url": "https://www.publickey1.jp/atom.xml", "category": "it"},
    {"name": "JAXA", "url": "https://www.jaxa.jp/rss/press_j.rdf", "category": "science"},
    # 国立天文台暦計算室は季節・暦の素材として扱う（科学寄りの内容も含む）。
    {"name": "国立天文台暦計算室", "url": "https://eco.mtk.nao.ac.jp/koyomi/site/koyomi.rdf", "category": "season"},
    {"name": "Zenn", "url": "https://zenn.dev/feed", "category": "it"},
    {"name": "Nature", "url": "https://www.nature.com/nature.rss", "category": "science"},
    {"name": "NPR", "url": "https://feeds.npr.org/1001/rss.xml", "category": "news"},
]

# 櫻井の好きなもの（初期値）。事実の主張ではなく、一般的な好みとして書く。
DEFAULT_INTERESTS = """\
ITとプログラミングが好きで、特にPythonの話になると熱が入る。
コンピューター室の機材や、部員が作ったプログラムを見るのが好き。
ゲームの新作やアップデートの話題も好き。
数学パズルや、科学のちょっと不思議な話が好き。
季節の行事や暦の話も好き。
部員のがんばりや、深志学術ネットワークの活動を応援している。
"""

# 重い話題のキーワード。安全側に倒して広めに取る。
_HEAVY_KEYWORDS = (
    "事件", "事故", "災害", "戦争", "紛争", "侵攻", "テロ", "銃撃", "爆発",
    "死傷", "死亡", "死者", "負傷", "重傷", "重体", "殺人", "殺害", "刺殺",
    "逮捕", "容疑", "犯罪", "詐欺", "窃盗", "強盗", "暴力", "虐待", "誘拐",
    "人質", "行方不明", "自殺", "いじめ", "炎上", "対立", "衝突", "抗議デモ",
    "ミサイル", "空爆", "砲撃", "虐殺", "火災", "墜落", "脱線", "倒壊",
    "津波", "洪水被害", "台風被害", "地震被害", "震度6", "震度7", "避難指示",
    "被災", "スキャンダル", "不祥事", "差別発言", "ヘイト", "破産", "倒産",
    "感染拡大", "パンデミック", "食中毒", "リコール", "不正アクセス被害",
    "情報漏えい", "情報漏洩", "ランサムウェア被害",
)


# 英語フィード（Nature / NPR）向けの重い話題。単語境界で判定して
# "warm" の "war" のような誤判定を避ける。
_HEAVY_EN_RE = re.compile(
    r"\b(?:death|deaths|died|dead|killed|killing|murder\w*|suicide|war|wars|"
    r"attack\w*|bomb\w*|terror\w*|arrest\w*|shooting|hostage\w*|kidnap\w*|"
    r"abuse|scandal|crash(?:ed|es)?|disaster|far-right|far-left)\b"
)


def is_heavy(text: str) -> bool:
    """事件・事故・災害・戦争・死傷・逮捕・炎上・対立など重い話題かどうか。"""
    if not text:
        return False
    lowered = str(text).lower()
    if any(keyword in lowered for keyword in _HEAVY_KEYWORDS):
        return True
    return bool(_HEAVY_EN_RE.search(lowered))


# 部活向けでない話題（成人向け寄り・お酒・ギャンブル寄り・喫煙など）。
# 対象は高校2〜3年生なので、安全側に倒して広めに取る。
# 「酒」単体は人名（酒井など）に当たるため複合語で判定する。
_INAPPROPRIATE_KEYWORDS = (
    # 成人向け寄り
    "成人向け", "18禁", "r-18", "エロ", "セクシー", "水着", "下着", "ヌード",
    "裸の", "全裸", "風俗", "出会い系", "キャバクラ", "ホストクラブ",
    # お酒
    "お酒", "飲酒", "酒場", "酒造", "日本酒", "梅酒", "地酒", "ビール",
    "ワイン", "ウイスキー", "焼酎", "カクテル", "シャンパン", "居酒屋",
    "ほろ酔い", "泥酔", "酔っ払", "アルコール飲料", "乾杯",
    # ギャンブル寄り
    "ギャンブル", "カジノ", "パチンコ", "スロットマシン", "競馬", "競輪",
    "競艇", "オートレース", "賭け", "賭博", "麻雀", "宝くじ",
    # 喫煙・その他
    "たばこ", "タバコ", "喫煙", "電子タバコ", "大麻",
)
_INAPPROPRIATE_EN_RE = re.compile(
    r"\b(?:alcohol\w*|beer|wine|whisky|whiskey|cocktail\w*|drunk|casino\w*|"
    r"gambling|betting|lottery|nude|erotic|porn\w*|sexual|tobacco|cigarette\w*)\b"
)


def is_inappropriate(text: str) -> bool:
    """成人向け寄り・お酒・ギャンブル寄りなど部活向けでない話題かどうか。"""
    if not text:
        return False
    lowered = str(text).lower()
    if any(keyword in lowered for keyword in _INAPPROPRIATE_KEYWORDS):
        return True
    return bool(_INAPPROPRIATE_EN_RE.search(lowered))


def is_excluded_topic(text: str) -> bool:
    """重い話題、または部活向けでない話題なら True。"""
    return is_heavy(text) or is_inappropriate(text)


def parse_published(value: str) -> float | None:
    """フィードの公開日文字列を epoch 秒へ変換する。読めなければ None。

    RSS2.0 の RFC 2822 形式、Atom/RDF の ISO 8601 形式、日付だけの形式
    （Nature の dc:date など）に対応する。時刻が無い場合は日本時間の
    正午として扱う（日付単位の鮮度判定で前後1日ずれないように）。
    """
    text = (value or "").strip()
    if not text:
        return None
    # ISO 8601（2026-12-18T09:00:00+09:00 / 2026-12-17 など）
    iso = text.replace("Z", "+00:00") if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(iso)
    except ValueError:
        parsed = None
    if parsed is not None:
        if parsed.tzinfo is None:
            if "T" not in text and " " not in text:
                parsed = parsed.replace(hour=12)
            parsed = parsed.replace(tzinfo=JST)
        return parsed.timestamp()
    # RFC 2822（Fri, 18 Dec 2026 09:00:00 +0900 など）
    try:
        parsed = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def published_label(published_at: float | None) -> str:
    """公開日を「2026年12月17日」形式にする。無ければ空文字。"""
    if not published_at:
        return ""
    day = datetime.fromtimestamp(published_at, JST)
    return f"{day.year}年{day.month}月{day.day}日"


@dataclass
class TopicCard:
    id: str
    category: str
    title: str
    facts: str
    source_name: str
    source_url: str
    hook: str
    question: str
    expires_at: float
    created_at: float
    # 素材の公開日（epoch秒）。フィード素材以外は None。
    published_at: float | None = None

    def source_line(self) -> str:
        """出典行。URLが無ければ空文字。"""
        if not self.source_url:
            return ""
        if self.source_name:
            return f"出典: {self.source_name} {self.source_url}"
        return f"出典: {self.source_url}"

    def prompt_block(self) -> str:
        """Groqへ渡す話題カードのブロック。"""
        label = CATEGORY_LABELS.get(self.category, self.category)
        lines = [
            "【話題カード】",
            f"カテゴリ: {label}",
            f"タイトル: {self.title}",
            f"事実: {self.facts}",
            f"切り口: {self.hook or '（指定なし）'}",
            f"質問: {self.question or '（指定なし）'}",
            f"出典名: {self.source_name or '（なし）'}",
        ]
        if self.published_at:
            lines.append(f"公開日: {published_label(self.published_at)}")
        lines += [
            "【話し方の指示】",
            "- カードにない事実を足さないこと。数字・日付・固有名詞を変えないこと。",
            "- 見た・行った・読んだとは言わないこと。体験したふりをしないこと。",
            "- 最初はニュースっぽく事実を伝え、そのあと感想や質問につなげること。",
            "- 公開日が今日でない場合は「○月○日の発表です」のように日付に触れ、"
            "今日の出来事のように言わないこと。",
            "- 出典名には触れてよいが、URLは自分で書かないこと（システムが添える）。",
        ]
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# 話題リクエストの検出
# ---------------------------------------------------------------------------

# カテゴリ判定用キーワード（英字は単語境界相当の判定をする）。
_CATEGORY_KEYWORDS: list[tuple[str, tuple[str, ...]]] = [
    # 「ニュース教えて」だけならカテゴリ指定なし（全般）として扱い、
    # 明示的に一般ニュースと言われたときだけ news にする。
    ("news", ("一般ニュース", "ニュース全般", "時事ニュース")),
    ("club", ("部活", "コンピューター班", "コンピュータ班", "深志学術ネットワーク", "学術ネットワーク")),
    ("exam", ("受験", "入試", "共通テスト", "模試", "試験勉強")),
    ("chemistry", ("化学",)),
    ("physics", ("物理",)),
    ("earth", ("地学", "地球科学", "地層", "鉱物", "天文")),
    ("history", ("歴史", "日本史", "世界史")),
    ("politics", ("政治", "選挙", "国会")),
    ("game", ("ゲーム", "eスポーツ")),
    ("sports", ("スポーツ", "野球", "サッカー", "バスケ", "テニス", "陸上競技", "水泳", "バレーボール", "卓球", "バドミントン")),
    ("math", ("数学", "算数", "幾何", "代数")),
    ("season", ("季節", "二十四節気", "暦の話", "天気の話")),
    ("science", ("科学", "サイエンス", "宇宙", "生物", "実験", "研究")),
    ("it", ("プログラミング", "コンピューター", "コンピュータ", "パソコン", "情報技術",
            "プログラム", "ソフトウェア", "インターネット", "セキュリティ", "脆弱性", "アプリ")),
]
_CATEGORY_ASCII_KEYWORDS: list[tuple[str, tuple[str, ...]]] = [
    ("it", ("it", "ai", "python")),
]

# 「話して」等の依頼表現。過去・進行形（話してた/話してる）は依頼ではないので除く。
_REQUEST_SUFFIX = (
    r"(?:ちょうだい|ください|下さい|頂戴|振って|ふって|出して|教えて(?![たたいる])|"
    r"聞かせて|欲しい|ほしい|お願い|知りたい|くれ|もらえる|もらえ)"
)
_TALK_REQUEST = r"話して(?![たたいるき])"
# 「〜の話して」「〜について話そう」の「話」の後ろに付く依頼表現。
_AFTER_TALK = rf"(?:して(?![たたいるき])|そう|しよう|{_REQUEST_SUFFIX})"


def _normalize(text: str) -> str:
    return re.sub(r"[\s　]+", "", str(text or "")).lower()


def _detect_category(normalized: str) -> str | None:
    """文中に出てくるカテゴリキーワードのうち、最も早い位置のものを返す。

    同じ位置なら長いキーワードを優先する（例: コンピューター班→club、
    eスポーツ→game）。
    """
    best: tuple[int, int, str] | None = None  # (位置, -長さ, カテゴリ)
    for category, keywords in _CATEGORY_KEYWORDS:
        for keyword in keywords:
            pos = normalized.find(keyword)
            if pos < 0:
                continue
            candidate = (pos, -len(keyword), category)
            if best is None or candidate < best:
                best = candidate
    for category, keywords in _CATEGORY_ASCII_KEYWORDS:
        for keyword in keywords:
            match = re.search(rf"(?<![a-z]){keyword}(?![a-z])", normalized)
            if not match:
                continue
            candidate = (match.start(), -len(keyword), category)
            if best is None or candidate < best:
                best = candidate
    return best[2] if best else None


def detect_topic_request(text: str) -> tuple[bool, str | None]:
    """「話題ちょうだい」等の依頼かどうかと、指定カテゴリを返す。

    普通の会話（「昨日のゲーム楽しかった」など）では依頼表現を伴わない限り
    True にしない。
    """
    normalized = _normalize(text)
    if not normalized:
        return (False, None)

    # 「今日は何の日」は歴史カテゴリの話題依頼として扱う。
    if "今日は何の日" in normalized:
        return (True, _detect_category(normalized) or "history")

    patterns = [
        r"^[!！/]話題",                                        # !話題
        r"^[!！/]topic(?![a-z])",
        rf"話題(?:を|が|は)?(?:{_REQUEST_SUFFIX}|変え|提供)",   # 話題ちょうだい/話題を変えたい
        r"話題(?:は|が)?ある(?:か|かな|？|\?|$)",               # 話題ある？
        r"(?:新しい|別の|次の)話題(?:は|を)?(?:？|\?|$)",       # 新しい話題は？
        rf"(?:何か|なにか|なんか).{{0,8}}?{_TALK_REQUEST}",    # 何か話して
        r"(?:何か|なにか|なんか)(?:面白い|おもしろい)?(?:話|話題)(?:しよう|ちょうだい|ください|ある)",
        rf"ニュース(?:を|が|は)?(?:{_REQUEST_SUFFIX}|ある(?:か|かな|？|\?|$))",  # ニュース教えて
        r"今日の(?:ニュース|話題)(?:は|を)?(?:？|\?|$)",       # 今日のニュースは？
        rf"(?:面白い|おもしろい)(?:話題|話)(?:を|が|は)?(?:{_REQUEST_SUFFIX}|ある|{_AFTER_TALK})",
        r"雑談(?:しよう|したい|ちょうだい|して|お願い)",
        rf"(?:話のネタ|ネタ)(?:{_REQUEST_SUFFIX}|ある)",
        rf"トピック(?:{_REQUEST_SUFFIX})",
        r"話(?:を)?(?:振って|ふって)",                          # 話を振って
    ]
    requested = any(re.search(pattern, normalized) for pattern in patterns)

    category = _detect_category(normalized)
    if not requested and category is not None:
        # 「ITの話題」「ゲームの話して」「科学について話そう」のような
        # カテゴリ指定＋依頼表現の組み合わせ。
        category_patterns = [
            rf"(?:の|について|に関する)(?:話題|ニュース)(?:を|が|は)?(?:{_REQUEST_SUFFIX}|ある(?:か|かな|？|\?|$))",
            rf"(?:の|について|に関する)話(?:を|が|は)?{_AFTER_TALK}",
            rf"ニュース(?:を|が|は)?{_REQUEST_SUFFIX}",
            r"(?:の話題|の話)(?:は|を)?(?:？|\?|$)",
            r"の話題$",  # 「ITの話題」とだけ言われた場合
        ]
        requested = any(re.search(pattern, normalized) for pattern in category_patterns)

    if not requested:
        return (False, None)
    return (True, category)


# ---------------------------------------------------------------------------
# フィードのパース（RSS2.0 / Atom / RDF）
# ---------------------------------------------------------------------------

_TAG_RE = re.compile(r"<[^>]+>")
_SCRIPT_STYLE_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)


def _strip_html(text: str) -> str:
    text = _SCRIPT_STYLE_RE.sub(" ", text or "")
    text = _TAG_RE.sub(" ", text)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


def _child_text(element: ET.Element, names: tuple[str, ...]) -> str:
    for name in names:
        for child in element:
            if _local_name(child.tag) == name:
                text = "".join(child.itertext()).strip()
                if text:
                    return text
    return ""


def _item_link(element: ET.Element) -> str:
    # RSS/RDF: <link>URL</link>、Atom: <link href="URL" rel="alternate"/>
    fallback = ""
    for child in element:
        if _local_name(child.tag) != "link":
            continue
        href = (child.get("href") or "").strip()
        if href:
            rel = (child.get("rel") or "alternate").strip().lower()
            if rel == "alternate":
                return href
            fallback = fallback or href
        text = "".join(child.itertext()).strip()
        if text:
            return text
    return fallback


def parse_feed(xml_text: str, source_name: str, category: str) -> list[dict]:
    """RSS2.0/Atom/RDFをパースして {title, link, summary, published} のリストを返す。

    summary はHTMLタグを除去して200字以内。壊れたXMLは空リスト。
    source_name / category は呼び出し側の文脈用で、戻り値には含めない。
    """
    del source_name, category  # 戻り値の形を仕様どおりに保つ
    if not xml_text:
        return []
    try:
        # encoding宣言付き文字列でも読めるよう bytes にして渡す。
        data = xml_text.encode("utf-8") if isinstance(xml_text, str) else xml_text
        root = ET.fromstring(data)
    except (ET.ParseError, ValueError, TypeError):
        return []

    items: list[dict] = []
    for element in root.iter():
        if _local_name(element.tag) not in ("item", "entry"):
            continue
        title = _strip_html(_child_text(element, ("title",)))
        if not title:
            continue
        summary = _strip_html(
            _child_text(element, ("description", "summary", "content", "encoded", "subtitle"))
        )
        if len(summary) > 200:
            summary = summary[:199].rstrip() + "…"
        items.append(
            {
                "title": title,
                "link": _item_link(element),
                "summary": summary,
                "published": _child_text(
                    element, ("pubdate", "published", "updated", "date")
                ),
            }
        )
    return items


# ---------------------------------------------------------------------------
# 話題エンジン
# ---------------------------------------------------------------------------

_SEASON_BY_MONTH = {
    1: ("冬", "新年で冬本番の頃"),
    2: ("冬", "節分やバレンタインの頃で、少しずつ春の気配が近づく頃"),
    3: ("春", "卒業の季節で、桜の便りが気になり始める頃"),
    4: ("春", "入学や新学期で、桜の季節"),
    5: ("春", "新緑がまぶしく、ゴールデンウィークのある頃"),
    6: ("夏", "梅雨入りが気になる頃で、夏至の頃"),
    7: ("夏", "七夕や夏休みで、暑さが本格化する頃"),
    8: ("夏", "夏祭りやお盆で、残暑の頃"),
    9: ("秋", "新学期が始まり、秋の気配と月見の頃"),
    10: ("秋", "紅葉が進み、文化祭シーズンの頃"),
    11: ("秋", "秋が深まり、冬支度を始める頃"),
    12: ("冬", "冬至の頃で、年末に向かう頃"),
}

_CATEGORY_ALIASES = {
    "technology": "it", "tech": "it", "games": "game", "gaming": "game",
    "maths": "math", "mathematics": "math", "exams": "exam",
    "geo": "earth", "geology": "earth", "chem": "chemistry",
    "sport": "sports", "seasonal": "season", "general": "news",
}


def _normalize_category(value) -> str | None:
    if not isinstance(value, str):
        return None
    key = value.strip().lower()
    if key in CATEGORY_WEIGHTS:
        return key
    if key in _CATEGORY_ALIASES:
        return _CATEGORY_ALIASES[key]
    for category, label in CATEGORY_LABELS.items():
        if value.strip() == label:
            return category
    return None


def _env_number(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except (TypeError, ValueError):
        return default


class TopicEngine:
    """素材収集→Geminiでカード化→プール管理を行う。依存は注入可能。"""

    def __init__(self, gemini_generate=None, fetch=None, now=None, rng=None):
        self._gemini_generate = gemini_generate
        self._fetch = fetch
        self._now_fn = now
        self._rng = rng if rng is not None else random.Random()
        self._pool: list[TopicCard] = []
        self._seen_keys: set[str] = set()
        self._gemini_day: str | None = None
        self._gemini_calls_today = 0
        self._last_refresh_at: float | None = None
        self._lock: asyncio.Lock | None = None

    # -- 時刻・乱数 -------------------------------------------------------
    def _now(self) -> float:
        if self._now_fn is None:
            return time.time()
        value = self._now_fn()
        if isinstance(value, datetime):
            return value.timestamp()
        return float(value)

    def _random(self) -> float:
        random_method = getattr(self._rng, "random", None)
        if callable(random_method):
            return float(random_method())
        if callable(self._rng):
            return float(self._rng())
        return random.random()

    # -- プール -----------------------------------------------------------
    def _prune(self) -> None:
        now = self._now()
        self._pool = [card for card in self._pool if card.expires_at > now]

    def pool_size(self) -> int:
        """未使用・期限内のカード枚数。"""
        self._prune()
        return len(self._pool)

    def take(self, category: str | None = None) -> TopicCard | None:
        """未使用・期限内のカードからカテゴリ重みで1枚選ぶ（使用済みにする）。

        category 指定時はそのカテゴリだけから選び、無ければ None。
        """
        self._prune()
        if category is not None:
            normalized = _normalize_category(category)
            if normalized is None:
                return None
            candidates = [card for card in self._pool if card.category == normalized]
        else:
            candidates = list(self._pool)
        if not candidates:
            return None

        weights = [max(1, CATEGORY_WEIGHTS.get(card.category, 1)) for card in candidates]
        pick = self._random() * sum(weights)
        chosen = candidates[-1]
        for card, weight in zip(candidates, weights):
            pick -= weight
            if pick < 0:
                chosen = card
                break
        self._pool.remove(chosen)
        self._seen_keys.add(self._card_key(chosen.title, chosen.source_url))
        return chosen

    @staticmethod
    def _card_key(title: str, source_url: str) -> str:
        return f"{source_url}\n{re.sub(r'\s+', ' ', (title or '').strip().lower())}"

    async def get_card(
        self,
        category: str | None,
        interests: str,
        knowledge: str,
        club: str,
    ) -> TopicCard | None:
        """プールに無ければ refresh してから take する。失敗時は None。"""
        card = self.take(category)
        if card is not None:
            return card
        try:
            await self.refresh(interests, knowledge, club)
        except Exception:  # refresh 自体も例外を投げない想定だが念のため
            log.exception("話題カードのrefreshに失敗しました")
            return None
        return self.take(category)

    # -- 素材収集 ---------------------------------------------------------
    async def _fetch_text(self, url: str) -> str | None:
        try:
            if self._fetch is not None:
                result = self._fetch(url)
                if inspect.isawaitable(result):
                    result = await result
                return result if isinstance(result, str) and result else None
            return await self._default_fetch(url)
        except Exception as error:
            log.warning("話題素材の取得に失敗しました: %s (%s)", url, error)
            return None

    @staticmethod
    async def _default_fetch(url: str) -> str | None:
        import aiohttp  # 遅延import（テストでは注入したfetchを使う）

        timeout = aiohttp.ClientTimeout(total=10)
        headers = {"User-Agent": "BOT_of_SAKU topic fetcher (RSS reader)"}
        async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
            async with session.get(url) as response:
                if response.status >= 400:
                    return None
                return await response.text()

    def _season_material(self, now: float) -> dict:
        today = datetime.fromtimestamp(now, JST)
        season, note = _SEASON_BY_MONTH[today.month]
        return {
            "title": f"{today.month}月の季節の話題",
            "summary": (
                f"今日は{today.year}年{today.month}月{today.day}日。{season}で、{note}。"
                "天気予報の数値ではなく、季節感として話すための素材です。"
            ),
            "source_name": "季節の暦（日付からの一般情報）",
            "source_url": "",
            "category": "season",
            "ttl_hours": LONG_TTL_HOURS,
        }

    async def _onthisday_materials(self, now: float) -> list[dict]:
        today = datetime.fromtimestamp(now, JST)
        url = (
            "https://ja.wikipedia.org/api/rest_v1/feed/onthisday/events/"
            f"{today.month:02d}/{today.day:02d}"
        )
        text = await self._fetch_text(url)
        if not text:
            return []
        try:
            data = json.loads(text)
        except (ValueError, TypeError):
            return []
        if not isinstance(data, dict):
            return []
        events = data.get("selected") or data.get("events") or []
        materials: list[dict] = []
        for event in events:
            if len(materials) >= 5 or not isinstance(event, dict):
                continue
            summary = _strip_html(str(event.get("text") or ""))
            if not summary or is_excluded_topic(summary):
                continue
            year = event.get("year")
            title = (
                f"{year}年の今日（{today.month}月{today.day}日）"
                if year else f"今日は何の日（{today.month}月{today.day}日）"
            )
            source_url = ""
            pages = event.get("pages") or []
            if pages and isinstance(pages[0], dict):
                desktop = (pages[0].get("content_urls") or {}).get("desktop") or {}
                source_url = str(desktop.get("page") or "")
            materials.append(
                {
                    "title": title,
                    "summary": summary[:200],
                    "source_name": "Wikipedia（今日は何の日）",
                    "source_url": source_url,
                    "category": "history",
                    "ttl_hours": NEWS_TTL_HOURS,
                }
            )
        return materials

    @staticmethod
    def _memo_material(title: str, body: str, source_name: str, category: str) -> dict | None:
        excerpt = (body or "").strip()
        if not excerpt:
            return None
        return {
            "title": title,
            "summary": excerpt[:800],
            "source_name": source_name,
            "source_url": "",
            "category": category,
            "ttl_hours": LONG_TTL_HOURS,
        }

    async def _collect_materials(
        self, interests: str, knowledge: str, club: str, now: float
    ) -> list[dict]:
        materials: list[dict] = []
        seen: set[str] = set()

        def add(material: dict) -> None:
            key = self._card_key(material["title"], material.get("source_url", ""))
            if key in seen:
                return
            seen.add(key)
            materials.append(material)

        for feed in FEEDS:
            text = await self._fetch_text(feed["url"])
            if not text:
                continue
            freshness_days = FRESHNESS_DAYS.get(
                feed["category"], DEFAULT_FRESHNESS_DAYS
            )
            count = 0
            # 除外・古い記事を飛ばして新しい順に最大8件。走査は40件まで。
            for item in parse_feed(text, feed["name"], feed["category"])[:40]:
                if count >= 8:
                    break
                if is_excluded_topic(f"{item['title']} {item['summary']}"):
                    continue
                published_at = parse_published(item["published"])
                if published_at is None:
                    # 公開日が読めない記事は鮮度を保証できないので使わない。
                    continue
                age_seconds = now - published_at
                if age_seconds > freshness_days * 86400:
                    continue
                if age_seconds < -86400:
                    # 1日以上未来の日付は誤りとみなして使わない。
                    continue
                add(
                    {
                        "title": item["title"],
                        "summary": item["summary"],
                        "source_name": feed["name"],
                        "source_url": item["link"],
                        "category": feed["category"],
                        "ttl_hours": NEWS_TTL_HOURS,
                        "published_at": published_at,
                        "freshness_days": freshness_days,
                    }
                )
                count += 1

        add(self._season_material(now))
        for material in await self._onthisday_materials(now):
            add(material)
        for material in (
            self._memo_material("知識メモ", knowledge, "知識メモ", "science"),
            self._memo_material("部活・深志学術ネットワークのメモ", club, "部活メモ", "club"),
            self._memo_material("櫻井の好きなもの", interests, "櫻井の興味・関心メモ", "club"),
        ):
            if material is not None:
                add(material)
        return materials

    # -- Geminiでカード化 -------------------------------------------------
    def _build_prompts(self, materials: list[dict], now: float) -> tuple[str, str]:
        today = datetime.fromtimestamp(now, JST)
        weights_text = "、".join(
            f"{category}({CATEGORY_LABELS[category]})={weight}"
            for category, weight in CATEGORY_WEIGHTS.items()
        )
        system = f"""あなたは高校の情報科教師「櫻井」の話題カードを作る編集者です。
対象は高校2〜3年生です。与えられた素材一覧だけから、最大8枚の話題カードをJSON配列で返してください。

カテゴリと重み（出現割合の目安）: {weights_text}
カテゴリは上記のキー（it, game, science など）だけを使ってください。

守ること:
- 事実は素材の見出し・要約の範囲内だけにし、素材にない事実・数字・日付・固有名詞を足さない。
- 各カードは素材番号（source_index）で素材を参照すること。URLは出力しない（システムが素材のURLを使う）。
- 事件・事故・災害・戦争・死傷・逮捕・炎上・対立など重い話題はカードにしない。
- 成人向け寄り・お酒・ギャンブル寄り・喫煙など、高校生の部活向けでない話題はカードにしない。
- 素材に公開日がある場合は、その日付を事実に含めること（例:「12月17日に発表された」）。
  今日の出来事のように書かない。公開日が今日なら日付は省略してよい。
- 英語の素材（Nature、NPRなど）は、title・facts・hook・question をすべて日本語で書くこと。
  固有名詞は日本語で一般的な表記にし、素材にない説明を足さない。
- 一般ニュース（news）でも政治・スポーツは控えめにし、政治は事実のみを書き、
  思想・賛否・政党や人物の評価を入れない。
- 受験は時期に配慮し、日付は素材にあるものだけを使う。怪しい日付や試験日程を作らない。
- 部活・深志学術ネットワークの賞賛は素材の範囲内だけにし、素材にない実績を作らない。
- 天気予報の数値（気温・降水確率など）を作らない。季節は一般的な季節感として書く。
- hook は櫻井らしい切り口にする。見た・行った・読んだとは書かない。
- question は高校生が答えやすい質問を1つ書く。
- title は短く、facts は1〜3文で簡潔に書く。

出力はJSON配列だけにし、説明文やコードフェンスを付けないでください。
形式: [{{"source_index": 1, "category": "game", "title": "...", "facts": "...", "hook": "...", "question": "..."}}]"""

        lines = [
            f"今日の日付: {today.year}年{today.month}月{today.day}日",
            "",
            "素材一覧:",
        ]
        for index, material in enumerate(materials, start=1):
            label = CATEGORY_LABELS.get(material["category"], material["category"])
            published = published_label(material.get("published_at"))
            lines.append(
                f"[{index}] カテゴリ候補: {material['category']}({label}) / "
                f"出典: {material['source_name']} / "
                f"公開日: {published or '（なし）'} / "
                f"URL: {material['source_url'] or '（なし）'}"
            )
            lines.append(f"見出し: {material['title']}")
            if material["summary"]:
                lines.append(f"要約: {material['summary']}")
            lines.append("")
        return system, "\n".join(lines).strip()

    async def _call_gemini(self, system: str, user: str) -> str:
        generate = self._gemini_generate
        if generate is None:
            from services.gemini import generate as default_generate

            generate = default_generate
        result = generate(
            system,
            user,
            max_output_tokens=4096,
            thinking_budget=1024,
            temperature=0.7,
        )
        if inspect.isawaitable(result):
            result = await result
        if isinstance(result, tuple):
            return str(result[0]) if result else ""
        return str(result or "")

    @staticmethod
    def _parse_cards_json(text: str) -> list:
        cleaned = (text or "").strip()
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE)
        candidates = [cleaned]
        start, end = cleaned.find("["), cleaned.rfind("]")
        if 0 <= start < end:
            candidates.append(cleaned[start : end + 1])
        start, end = cleaned.find("{"), cleaned.rfind("}")
        if 0 <= start < end:
            candidates.append(cleaned[start : end + 1])
        for candidate in candidates:
            try:
                data = json.loads(candidate)
            except (ValueError, TypeError):
                continue
            if isinstance(data, list):
                return data
            if isinstance(data, dict):
                for key in ("cards", "topics", "items"):
                    if isinstance(data.get(key), list):
                        return data[key]
        return []

    @staticmethod
    def _source_index(card: dict) -> int | None:
        for key in ("source_index", "material_index", "material_id", "source_id", "index"):
            value = card.get(key)
            if isinstance(value, bool):
                continue
            if isinstance(value, int):
                return value
            if isinstance(value, str) and value.strip().isdigit():
                return int(value.strip())
        return None

    @staticmethod
    def _card_text(card: dict, *keys: str) -> str:
        for key in keys:
            value = card.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ""

    def _validate_cards(self, raw_cards: list, materials: list[dict], now: float) -> list[TopicCard]:
        cards: list[TopicCard] = []
        batch_keys: set[str] = set()
        for raw in raw_cards:
            if len(cards) >= 8 or not isinstance(raw, dict):
                continue
            category = _normalize_category(raw.get("category") or raw.get("カテゴリ"))
            facts = self._card_text(raw, "facts", "fact", "事実")
            index = self._source_index(raw)
            if category is None or not facts:
                continue
            if index is None or not (1 <= index <= len(materials)):
                continue
            material = materials[index - 1]
            title = self._card_text(raw, "title", "見出し") or material["title"]
            hook = self._card_text(raw, "hook", "切り口")
            question = self._card_text(raw, "question", "質問")
            # カード本文だけでなく素材自体も判定する（言い換えで
            # 部活向けでない素材を通さないため）。
            if is_excluded_topic(
                f"{title} {facts} {hook} {question} "
                f"{material['title']} {material.get('summary', '')}"
            ):
                continue
            # 期限は「作成時刻＋TTL」と「公開日＋鮮度上限」の早い方。
            expires_at = now + material["ttl_hours"] * 3600
            published_at = material.get("published_at")
            if published_at:
                freshness_days = material.get(
                    "freshness_days",
                    FRESHNESS_DAYS.get(material["category"], DEFAULT_FRESHNESS_DAYS),
                )
                expires_at = min(expires_at, published_at + freshness_days * 86400)
            if expires_at <= now:
                continue
            # 同じ素材・同じタイトルのカードは繰り返さない。
            material_key = self._card_key(material["title"], material["source_url"])
            card_key = self._card_key(title, material["source_url"])
            if material_key in batch_keys or card_key in self._seen_keys:
                continue
            if any(
                self._card_key(existing.title, existing.source_url) == card_key
                for existing in self._pool
            ):
                continue
            batch_keys.add(material_key)
            cards.append(
                TopicCard(
                    id=uuid.uuid4().hex[:16],
                    category=category,
                    title=title[:80],
                    facts=facts,
                    # 出典はGeminiの出力ではなく素材のものをそのまま使う。
                    source_name=material["source_name"],
                    source_url=material["source_url"],
                    hook=hook[:200],
                    question=question[:200],
                    expires_at=expires_at,
                    created_at=now,
                    published_at=published_at,
                )
            )
        return cards

    async def refresh(self, interests: str, knowledge: str, club: str) -> int:
        """素材を集めてGeminiにカード化させ、プールへ追加した件数を返す。

        失敗時・上限超過時は例外を投げず 0 を返す。
        """
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            try:
                return await self._refresh_locked(interests, knowledge, club)
            except Exception:
                log.exception("話題カードのrefreshに失敗しました")
                return 0

    async def _refresh_locked(self, interests: str, knowledge: str, club: str) -> int:
        now = self._now()
        today = datetime.fromtimestamp(now, JST).strftime("%Y-%m-%d")
        if self._gemini_day != today:
            self._gemini_day = today
            self._gemini_calls_today = 0

        daily_limit = int(_env_number("TOPIC_GEMINI_DAILY_LIMIT", 24))
        min_interval = _env_number("TOPIC_REFRESH_MINUTES", 30) * 60
        if self._gemini_calls_today >= daily_limit:
            log.info("話題カード: Geminiの1日上限（%s回）に達しています", daily_limit)
            return 0
        if (
            self._last_refresh_at is not None
            and now - self._last_refresh_at < min_interval
        ):
            log.info("話題カード: 最小間隔（%s分）内のためrefreshしません", min_interval / 60)
            return 0

        materials = await self._collect_materials(interests, knowledge, club, now)
        if not materials:
            return 0

        system, user = self._build_prompts(materials, now)
        # 呼び出し試行時点でカウントする（失敗しても枠を消費しうるため）。
        self._gemini_calls_today += 1
        self._last_refresh_at = now
        try:
            text = await self._call_gemini(system, user)
        except Exception as error:
            log.warning("話題カード: Gemini呼び出しに失敗しました (%s)", error)
            return 0

        cards = self._validate_cards(self._parse_cards_json(text), materials, now)
        self._pool.extend(cards)
        return len(cards)
