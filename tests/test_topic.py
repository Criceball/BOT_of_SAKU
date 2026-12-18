"""話題提供機能（services/topic.py）のテスト。外部通信はモックで置き換える。"""

import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from services.topic import (
    CATEGORY_LABELS,
    CATEGORY_WEIGHTS,
    DEFAULT_INTERESTS,
    FEEDS,
    FRESHNESS_DAYS,
    TopicCard,
    TopicEngine,
    detect_topic_request,
    is_excluded_topic,
    is_heavy,
    is_inappropriate,
    parse_feed,
    parse_published,
)

JST = timezone(timedelta(hours=9))
BASE_NOW = datetime(2026, 12, 18, 12, 0, tzinfo=JST).timestamp()

RSS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
<title>4Gamer</title>
<item>
  <title>新作ゲームの発売日が発表</title>
  <link>https://www.4gamer.net/games/example/001/</link>
  <description>&lt;p&gt;新作ゲームの&lt;b&gt;発売日&lt;/b&gt;が発表された。&lt;/p&gt;</description>
  <pubDate>Fri, 18 Dec 2026 09:00:00 +0900</pubDate>
</item>
<item>
  <title>アップデートで新ステージ追加</title>
  <link>https://www.4gamer.net/games/example/002/</link>
  <description>""" + "あ" * 300 + """</description>
  <pubDate>Fri, 18 Dec 2026 10:00:00 +0900</pubDate>
</item>
</channel></rss>
"""

ATOM_XML = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
<title>Publickey</title>
<entry>
  <title>Pythonの新しい書き方</title>
  <link rel="self" href="https://www.publickey1.jp/atom.xml"/>
  <link rel="alternate" href="https://www.publickey1.jp/blog/example.html"/>
  <summary>Pythonの新機能についての記事。</summary>
  <published>2026-12-18T09:00:00+09:00</published>
</entry>
</feed>
"""

RDF_XML = """<?xml version="1.0" encoding="UTF-8"?>
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
         xmlns="http://purl.org/rss/1.0/"
         xmlns:dc="http://purl.org/dc/elements/1.1/">
<channel rdf:about="https://www.jaxa.jp/rss/press_j.rdf"><title>JAXA</title></channel>
<item rdf:about="https://www.jaxa.jp/press/example.html">
  <title>人工衛星の観測結果を公開</title>
  <link>https://www.jaxa.jp/press/example.html</link>
  <description>観測結果が公開された。</description>
  <dc:date>2026-12-18T09:00:00+09:00</dc:date>
</item>
</rdf:RDF>
"""


# Nature（RDF、dc:dateは日付のみ）とNPR（RSS2.0）の形を模したフィクスチャ。
NATURE_XML = """<?xml version="1.0" encoding="UTF-8"?>
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
         xmlns="http://purl.org/rss/1.0/"
         xmlns:dc="http://purl.org/dc/elements/1.1/">
<channel rdf:about="https://www.nature.com/nature.rss"><title>Nature</title></channel>
<item rdf:about="https://www.nature.com/articles/example-1">
  <title>Naked mole rats can breathe through their skin</title>
  <link>https://www.nature.com/articles/example-1</link>
  <description>Newborn mole rats absorb oxygen through their skin.</description>
  <dc:date>2026-12-17</dc:date>
</item>
<item rdf:about="https://www.nature.com/articles/example-2">
  <title>Gene-editing study retracted following death of child</title>
  <link>https://www.nature.com/articles/example-2</link>
  <description>The therapy was given to a girl who subsequently died.</description>
  <dc:date>2026-12-17</dc:date>
</item>
</rdf:RDF>
"""

NPR_XML = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
<title>NPR Topics: News</title>
<item>
  <title>City library opens a new makerspace for students</title>
  <link>https://www.npr.org/example/library</link>
  <description>A public library opened a makerspace with 3D printers.</description>
  <pubDate>Fri, 18 Dec 2026 01:00:00 -0500</pubDate>
</item>
</channel></rss>
"""


class Clock:
    def __init__(self, now=BASE_NOW):
        self.now = now

    def __call__(self):
        return self.now


def make_card(card_id="c1", category="game", expires_at=BASE_NOW + 3600):
    return TopicCard(
        id=card_id,
        category=category,
        title=f"タイトル{card_id}",
        facts="事実です。",
        source_name="4Gamer",
        source_url="https://www.4gamer.net/games/example/001/",
        hook="切り口です。",
        question="君はどう思う？",
        expires_at=expires_at,
        created_at=BASE_NOW,
    )


class ParseFeedTest(unittest.TestCase):
    def test_rss2(self):
        items = parse_feed(RSS_XML, "4Gamer", "game")
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["title"], "新作ゲームの発売日が発表")
        self.assertEqual(items[0]["link"], "https://www.4gamer.net/games/example/001/")
        # HTMLタグが除去されている
        self.assertEqual(items[0]["summary"], "新作ゲームの 発売日 が発表された。")
        self.assertIn("2026", items[0]["published"])
        # summaryは200字以内
        self.assertLessEqual(len(items[1]["summary"]), 200)

    def test_atom(self):
        items = parse_feed(ATOM_XML, "Publickey", "it")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["title"], "Pythonの新しい書き方")
        # rel=self ではなく alternate のリンクを選ぶ
        self.assertEqual(items[0]["link"], "https://www.publickey1.jp/blog/example.html")
        self.assertEqual(items[0]["summary"], "Pythonの新機能についての記事。")
        self.assertEqual(items[0]["published"], "2026-12-18T09:00:00+09:00")

    def test_rdf(self):
        items = parse_feed(RDF_XML, "JAXA", "science")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["title"], "人工衛星の観測結果を公開")
        self.assertEqual(items[0]["link"], "https://www.jaxa.jp/press/example.html")
        self.assertEqual(items[0]["published"], "2026-12-18T09:00:00+09:00")

    def test_broken_xml(self):
        self.assertEqual(parse_feed("<rss><channel><item>", "x", "it"), [])
        self.assertEqual(parse_feed("", "x", "it"), [])
        self.assertEqual(parse_feed("これはXMLではない", "x", "it"), [])


class DetectTopicRequestTest(unittest.TestCase):
    def test_plain_requests(self):
        for text in ("話題ちょうだい", "話題振って", "何か話して", "ニュース教えて",
                     "!話題", "話題を変えたい", "話題ある？", "雑談しよう",
                     "面白い話して", "今日のニュースは？"):
            with self.subTest(text=text):
                requested, category = detect_topic_request(text)
                self.assertTrue(requested)
                self.assertIsNone(category)

    def test_category_requests(self):
        cases = {
            "ITの話題": "it",
            "ゲームの話して": "game",
            "科学について話そう": "science",
            "数学の話題ある？": "math",
            "部活の話題ちょうだい": "club",
            "コンピューター班の話題ちょうだい": "club",
            "AIの話題教えて": "it",
            "受験の話題ちょうだい": "exam",
            "歴史の話して": "history",
            "今日は何の日？": "history",
            "一般ニュースの話題ちょうだい": "news",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(detect_topic_request(text), (True, expected))

    def test_no_false_positive(self):
        for text in ("昨日のゲーム楽しかった", "ゲームの話してた", "話題のゲーム知ってる？",
                     "ニュース見た？", "ゲームの話を昨日した", "今日は寒いね", ""):
            with self.subTest(text=text):
                self.assertEqual(detect_topic_request(text), (False, None))


class HeavyAndWeightsTest(unittest.TestCase):
    def test_is_heavy(self):
        for text in ("大きな事故で負傷者が出た", "容疑者が逮捕された", "戦争が続いている",
                     "SNSで炎上している", "災害で避難指示が出た", "両国の対立が深まった"):
            with self.subTest(text=text):
                self.assertTrue(is_heavy(text))
        for text in ("新しいゲームが発売された", "Pythonの新機能", "桜が咲き始めた", ""):
            with self.subTest(text=text):
                self.assertFalse(is_heavy(text))

    def test_category_weights(self):
        self.assertEqual(set(CATEGORY_WEIGHTS), set(CATEGORY_LABELS))
        self.assertGreater(CATEGORY_WEIGHTS["it"], CATEGORY_WEIGHTS["science"])
        self.assertGreater(CATEGORY_WEIGHTS["game"], CATEGORY_WEIGHTS["science"])
        self.assertGreater(CATEGORY_WEIGHTS["science"], CATEGORY_WEIGHTS["politics"])
        self.assertGreater(CATEGORY_WEIGHTS["science"], CATEGORY_WEIGHTS["sports"])
        self.assertTrue(90 <= sum(CATEGORY_WEIGHTS.values()) <= 110)

    def test_feeds_and_interests(self):
        names = {feed["name"] for feed in FEEDS}
        self.assertTrue(
            {"4Gamer", "Publickey", "JAXA", "国立天文台暦計算室", "Zenn",
             "Nature", "NPR"} <= names
        )
        for feed in FEEDS:
            self.assertIn(feed["category"], CATEGORY_WEIGHTS)
            self.assertNotIn("itmedia", feed["url"])
            self.assertNotIn("nhk", feed["url"])
            self.assertNotIn("bbc", feed["url"])
            self.assertNotIn("asahi", feed["url"])
            self.assertNotIn("jiji", feed["url"])
        by_name = {feed["name"]: feed for feed in FEEDS}
        self.assertEqual(by_name["Nature"]["category"], "science")
        self.assertIn("nature.com", by_name["Nature"]["url"])
        self.assertEqual(by_name["NPR"]["category"], "news")
        # 一般ニュースはIT・ゲームより控えめ、政治・スポーツはさらに控えめ
        self.assertLess(CATEGORY_WEIGHTS["news"], CATEGORY_WEIGHTS["it"])
        self.assertLess(CATEGORY_WEIGHTS["politics"], CATEGORY_WEIGHTS["news"])
        self.assertLess(CATEGORY_WEIGHTS["sports"], CATEGORY_WEIGHTS["news"])
        self.assertIn("Python", DEFAULT_INTERESTS)
        self.assertIn("深志学術ネットワーク", DEFAULT_INTERESTS)

    def test_is_inappropriate(self):
        for text in (
            "お酒とハプニングの麻雀ゲームが登場",  # 実フィードで見つかった型
            "成人向けゲームの新作", "地ビール祭りが開催", "カジノを舞台にした作品",
            "パチンコ新台が発表", "水着姿のキャラクター", "競馬の予想特集",
            "A new beer festival opens", "Casino gambling update",
            "Erotic art exhibition",
        ):
            with self.subTest(text=text):
                self.assertTrue(is_inappropriate(text))
                self.assertTrue(is_excluded_topic(text))
        for text in (
            "新しいゲームが発売された", "酒井選手が活躍した", "Pythonの新機能",
            "Warm ocean currents shift", "Adult stem cells act young again",
            "The science of selection",
        ):
            with self.subTest(text=text):
                self.assertFalse(is_inappropriate(text))

    def test_english_heavy(self):
        for text in (
            "Gene-editing study retracted following death of child",
            "Scientists vow to protect academic freedom after far-right win",
            "Three people killed in an attack",
        ):
            with self.subTest(text=text):
                self.assertTrue(is_heavy(text))
        self.assertFalse(is_heavy("Warm ocean currents shift"))


class PublishedDateTest(unittest.TestCase):
    def test_parse_formats(self):
        # RFC 2822（RSS2.0）
        self.assertEqual(
            parse_published("Fri, 18 Dec 2026 09:00:00 +0900"),
            datetime(2026, 12, 18, 9, 0, tzinfo=JST).timestamp(),
        )
        # ISO 8601（Atom/RDF）
        self.assertEqual(
            parse_published("2026-12-18T09:00:00+09:00"),
            datetime(2026, 12, 18, 9, 0, tzinfo=JST).timestamp(),
        )
        self.assertEqual(
            parse_published("2026-12-18T00:00:00Z"),
            datetime(2026, 12, 18, 9, 0, tzinfo=JST).timestamp(),
        )
        # 日付のみ（Natureのdc:date）は日本時間の正午
        self.assertEqual(
            parse_published("2026-12-17"),
            datetime(2026, 12, 17, 12, 0, tzinfo=JST).timestamp(),
        )
        for bad in ("", "不明", "2026/13/40", None):
            with self.subTest(bad=bad):
                self.assertIsNone(parse_published(bad))

    def test_new_feed_fixtures_parse(self):
        nature = parse_feed(NATURE_XML, "Nature", "science")
        self.assertEqual(len(nature), 2)
        self.assertEqual(nature[0]["published"], "2026-12-17")
        self.assertEqual(
            nature[0]["link"], "https://www.nature.com/articles/example-1"
        )
        npr = parse_feed(NPR_XML, "NPR", "news")
        self.assertEqual(len(npr), 1)
        self.assertEqual(
            parse_published(npr[0]["published"]),
            datetime(2026, 12, 18, 15, 0, tzinfo=JST).timestamp(),
        )

    def test_freshness_days_shape(self):
        # ニュース系は短め、科学系は長め、季節はさらに長め
        self.assertLess(FRESHNESS_DAYS["news"], FRESHNESS_DAYS["it"])
        self.assertLess(FRESHNESS_DAYS["it"], FRESHNESS_DAYS["science"])
        self.assertLess(FRESHNESS_DAYS["science"], FRESHNESS_DAYS["season"])


class TopicCardTest(unittest.TestCase):
    def test_source_line(self):
        card = make_card()
        self.assertEqual(
            card.source_line(),
            "出典: 4Gamer https://www.4gamer.net/games/example/001/",
        )
        card.source_url = ""
        self.assertEqual(card.source_line(), "")

    def test_prompt_block(self):
        block = make_card().prompt_block()
        self.assertIn("事実です。", block)          # 事実
        self.assertIn("切り口です。", block)        # 切り口
        self.assertIn("君はどう思う？", block)      # 質問
        self.assertIn("4Gamer", block)              # 出典名
        self.assertIn("カードにない事実を足さない", block)
        self.assertIn("見た・行った・読んだとは言わない", block)
        self.assertIn("最初はニュースっぽく事実を伝え、そのあと感想や質問", block)
        # URLはGroqに書かせない（システムが source_line を添える）
        self.assertNotIn("https://", block)


class TakeTest(unittest.TestCase):
    def make_engine(self, clock=None):
        return TopicEngine(now=clock or Clock())

    def test_take_does_not_repeat(self):
        engine = self.make_engine()
        engine._pool.extend([make_card("c1"), make_card("c2")])
        first = engine.take()
        second = engine.take()
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertNotEqual(first.id, second.id)
        self.assertIsNone(engine.take())
        self.assertEqual(engine.pool_size(), 0)

    def test_take_category(self):
        engine = self.make_engine()
        engine._pool.extend([make_card("c1", "game"), make_card("c2", "math")])
        self.assertIsNone(engine.take("science"))
        self.assertEqual(engine.pool_size(), 2)  # 無いカテゴリでは消費しない
        card = engine.take("math")
        self.assertEqual(card.category, "math")
        self.assertIsNone(engine.take("math"))

    def test_take_expired(self):
        clock = Clock()
        engine = self.make_engine(clock)
        engine._pool.append(make_card("c1", expires_at=BASE_NOW + 3600))
        clock.now = BASE_NOW + 3601
        self.assertIsNone(engine.take())
        self.assertEqual(engine.pool_size(), 0)


class RefreshTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        env = patch.dict(
            os.environ,
            {"TOPIC_REFRESH_MINUTES": "0", "TOPIC_GEMINI_DAILY_LIMIT": "24"},
        )
        env.start()
        self.addCleanup(env.stop)
        self.clock = Clock()
        self.gemini_calls = []

    def make_fetch(self, mapping):
        async def fetch(url):
            for key, value in mapping.items():
                if key in url:
                    return value
            return None

        return fetch

    def make_gemini(self, payload):
        async def gemini(system, user, max_output_tokens=0, thinking_budget=0, temperature=0.0):
            self.gemini_calls.append((system, user))
            text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
            return text, 100, False

        return gemini

    async def test_refresh_builds_cards_and_validates(self):
        payload = [
            {  # 有効。出典はGeminiの偽URLではなく素材のものになる
                "source_index": 1, "category": "game", "title": "新作ゲーム発表",
                "facts": "新作ゲームの発売日が発表された。", "hook": "楽しみですね〜",
                "question": "君はどの機種で遊ぶ？",
                "source_name": "偽の出典", "source_url": "https://example.invalid/fake",
            },
            {  # 重い話題は捨てる
                "source_index": 2, "category": "game", "title": "事故の話",
                "facts": "大きな事故で負傷者が出た。", "hook": "", "question": "",
            },
            {  # 無効カテゴリは捨てる
                "source_index": 2, "category": "gossip", "title": "噂話",
                "facts": "何かあったらしい。", "hook": "", "question": "",
            },
            {  # 有効（2枚目）
                "source_index": 2, "category": "game", "title": "新ステージ追加",
                "facts": "アップデートで新ステージが追加される。", "hook": "いけるね！",
                "question": "どのステージが好き？",
            },
            {  # 無効な素材番号は捨てる
                "source_index": 999, "category": "it", "title": "存在しない素材",
                "facts": "事実。", "hook": "", "question": "",
            },
            {  # factsが空なら捨てる
                "source_index": 1, "category": "game", "title": "空っぽ",
                "facts": "", "hook": "", "question": "",
            },
            {  # 同じ素材の重複は捨てる
                "source_index": 1, "category": "game", "title": "新作ゲーム発表その2",
                "facts": "新作ゲームの発売日が発表された。", "hook": "", "question": "",
            },
        ]
        engine = TopicEngine(
            gemini_generate=self.make_gemini(payload),
            fetch=self.make_fetch({"4gamer": RSS_XML}),
            now=self.clock,
        )
        added = await engine.refresh(DEFAULT_INTERESTS, "知識メモです。", "部活メモです。")
        self.assertEqual(added, 2)
        self.assertEqual(engine.pool_size(), 2)

        cards = [engine.take("game"), engine.take("game")]
        self.assertEqual({c.title for c in cards}, {"新作ゲーム発表", "新ステージ追加"})
        card = next(c for c in cards if c.title == "新作ゲーム発表")
        self.assertEqual(card.source_name, "4Gamer")
        self.assertEqual(card.source_url, "https://www.4gamer.net/games/example/001/")
        # ニュース系は48時間で期限切れ
        self.assertEqual(card.expires_at, BASE_NOW + 48 * 3600)

        # Geminiへの指示に安全側の約束が入っている
        system, user = self.gemini_calls[0]
        self.assertIn("重い話題はカードにしない", system)
        self.assertIn("政治は事実のみ", system)
        self.assertIn("怪しい日付", system)
        self.assertIn("高校2〜3年生", system)
        self.assertIn("[1]", user)
        self.assertIn("https://www.4gamer.net/games/example/001/", user)

    async def test_refresh_filters_stale_and_inappropriate(self):
        # 基準時刻は2026-12-18 12:00 JST。ITの鮮度上限は3日。
        mixed_xml = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>mixed</title>
<item><title>古いIT記事</title><link>https://example.invalid/old</link>
<description>12月10日の記事。</description>
<pubDate>Thu, 10 Dec 2026 09:00:00 +0900</pubDate></item>
<item><title>公開日不明のIT記事</title><link>https://example.invalid/nodate</link>
<description>日付が読めない記事。</description>
<pubDate>不明</pubDate></item>
<item><title>未来すぎるIT記事</title><link>https://example.invalid/future</link>
<description>12月25日の記事。</description>
<pubDate>Fri, 25 Dec 2026 09:00:00 +0900</pubDate></item>
<item><title>お酒と麻雀のゲーム</title><link>https://example.invalid/sake</link>
<description>部活向けでない見出し。</description>
<pubDate>Fri, 18 Dec 2026 09:00:00 +0900</pubDate></item>
<item><title>新しいIT記事</title><link>https://example.invalid/new</link>
<description>12月17日の記事。</description>
<pubDate>Thu, 17 Dec 2026 09:00:00 +0900</pubDate></item>
</channel></rss>
"""
        payload = [{
            "source_index": 1, "category": "it", "title": "新しいIT記事",
            "facts": "12月17日に新しいIT記事が公開された。",
            "hook": "気になりますね〜", "question": "君はどう思う？",
        }]
        engine = TopicEngine(
            gemini_generate=self.make_gemini(payload),
            fetch=self.make_fetch({"publickey1": mixed_xml}),
            now=self.clock,
        )
        self.assertEqual(await engine.refresh("", "", ""), 1)
        system, user = self.gemini_calls[0]
        # 古い・日付不明・未来・部活向けでない記事は素材に入っていない
        for excluded in ("古いIT記事", "公開日不明", "未来すぎる", "お酒と麻雀"):
            self.assertNotIn(excluded, user)
        # 公開日がGeminiへ渡っている
        self.assertIn("公開日: 2026年12月17日", user)
        self.assertIn("成人向け寄り・お酒・ギャンブル寄り", system)
        card = engine.take("it")
        self.assertEqual(
            card.published_at,
            datetime(2026, 12, 17, 9, 0, tzinfo=JST).timestamp(),
        )
        # 期限は公開日＋3日（12月20日9時）と作成＋48時間（12月20日12時）の早い方
        self.assertEqual(
            card.expires_at,
            datetime(2026, 12, 20, 9, 0, tzinfo=JST).timestamp(),
        )
        # 会話側にも公開日が渡る
        self.assertIn("公開日: 2026年12月17日", card.prompt_block())
        self.assertIn("今日の出来事のように言わない", card.prompt_block())

    async def test_refresh_nature_and_npr_cards(self):
        # 素材順: Nature（重い1件は除外）→ NPR → 季節
        payload = [
            {
                "source_index": 1, "category": "science",
                "title": "ハダカデバネズミは皮膚でも呼吸する",
                "facts": "12月17日のNatureの記事で、新生児のハダカデバネズミが"
                         "皮膚から酸素を取り込むことが紹介された。",
                "hook": "不思議ですね〜", "question": "君は知ってた？",
            },
            {
                "source_index": 2, "category": "news",
                "title": "図書館に学生向け工作スペース",
                "facts": "公共図書館に3Dプリンターのある工作スペースが開かれた。",
                "hook": "いいですね〜", "question": "何を作ってみたい？",
            },
        ]
        engine = TopicEngine(
            gemini_generate=self.make_gemini(payload),
            fetch=self.make_fetch({"nature.com": NATURE_XML, "npr.org": NPR_XML}),
            now=self.clock,
        )
        self.assertEqual(await engine.refresh("", "", ""), 2)
        system, user = self.gemini_calls[0]
        # 英語素材は日本語で書く指示と公開日が渡っている
        self.assertIn("英語の素材", system)
        self.assertIn("公開日: 2026年12月17日", user)
        # deathの記事は素材段階で除外されている
        self.assertNotIn("death of child", user)

        science = engine.take("science")
        self.assertEqual(science.source_name, "Nature")
        self.assertEqual(
            science.source_url, "https://www.nature.com/articles/example-1"
        )
        self.assertEqual(
            science.published_at,
            datetime(2026, 12, 17, 12, 0, tzinfo=JST).timestamp(),
        )
        news = engine.take("news")
        self.assertEqual(news.source_name, "NPR")
        self.assertEqual(news.source_line(),
                         "出典: NPR https://www.npr.org/example/library")

    async def test_refresh_validation_rejects_inappropriate_card(self):
        # 素材は無害でも、カード本文が部活向けでなければ捨てる
        payload = [{
            "source_index": 1, "category": "game", "title": "新作ゲーム発表",
            "facts": "お酒を飲みながら遊ぶゲームが発表された。",
            "hook": "", "question": "",
        }]
        engine = TopicEngine(
            gemini_generate=self.make_gemini(payload),
            fetch=self.make_fetch({"4gamer": RSS_XML}),
            now=self.clock,
        )
        self.assertEqual(await engine.refresh("", "", ""), 0)

    async def test_refresh_gemini_failure_returns_zero(self):
        async def broken_gemini(system, user, **kwargs):
            raise RuntimeError("gemini down")

        engine = TopicEngine(
            gemini_generate=broken_gemini,
            fetch=self.make_fetch({}),
            now=self.clock,
        )
        self.assertEqual(await engine.refresh("", "", ""), 0)
        self.assertEqual(engine.pool_size(), 0)
        self.assertIsNone(await engine.get_card(None, "", "", ""))

    async def test_refresh_invalid_json_returns_zero(self):
        engine = TopicEngine(
            gemini_generate=self.make_gemini("JSONではない返答"),
            fetch=self.make_fetch({}),
            now=self.clock,
        )
        self.assertEqual(await engine.refresh("", "", ""), 0)

    async def test_refresh_fetch_failure_still_uses_season_material(self):
        async def broken_fetch(url):
            raise OSError("network down")

        payload = [{
            "source_index": 1, "category": "season", "title": "12月の季節",
            "facts": "12月は冬至の頃で、年末に向かう時期です。",
            "hook": "寒くなりましたね〜", "question": "冬の楽しみは何？",
        }]
        engine = TopicEngine(
            gemini_generate=self.make_gemini(payload),
            fetch=broken_fetch,
            now=self.clock,
        )
        self.assertEqual(await engine.refresh("", "", ""), 1)
        card = engine.take("season")
        self.assertEqual(card.source_url, "")
        self.assertEqual(card.source_line(), "")
        # 季節系は7日
        self.assertEqual(card.expires_at, BASE_NOW + 7 * 24 * 3600)

    async def test_refresh_onthisday_material(self):
        onthisday = json.dumps({
            "events": [
                {"year": 1900, "text": "大きな事故があった。", "pages": []},
                {
                    "year": 1969,
                    "text": "ある探査機が打ち上げられた。",
                    "pages": [{
                        "content_urls": {
                            "desktop": {"page": "https://ja.wikipedia.org/wiki/Example"}
                        }
                    }],
                },
            ]
        }, ensure_ascii=False)
        payload = [{
            # 素材は [1]=季節, [2]=今日は何の日（重い1件は除外済み）
            "source_index": 2, "category": "history", "title": "1969年の今日",
            "facts": "1969年の今日、ある探査機が打ち上げられた。",
            "hook": "歴史ですね〜", "question": "宇宙に興味ある？",
        }]
        engine = TopicEngine(
            gemini_generate=self.make_gemini(payload),
            fetch=self.make_fetch({"wikipedia": onthisday}),
            now=self.clock,
        )
        self.assertEqual(await engine.refresh("", "", ""), 1)
        card = engine.take("history")
        self.assertEqual(card.source_name, "Wikipedia（今日は何の日）")
        self.assertEqual(card.source_url, "https://ja.wikipedia.org/wiki/Example")
        # 重いイベントは素材に入っていない
        self.assertNotIn("大きな事故", self.gemini_calls[0][1])

    async def test_daily_limit(self):
        payload = [{
            "source_index": 1, "category": "season", "title": "季節の話",
            "facts": "12月は冬です。", "hook": "", "question": "寒い？",
        }]
        engine = TopicEngine(
            gemini_generate=self.make_gemini(payload),
            fetch=self.make_fetch({}),
            now=self.clock,
        )
        with patch.dict(os.environ, {"TOPIC_GEMINI_DAILY_LIMIT": "1"}):
            self.assertEqual(await engine.refresh("", "", ""), 1)
            self.assertEqual(await engine.refresh("", "", ""), 0)
        self.assertEqual(len(self.gemini_calls), 1)

    async def test_min_interval(self):
        payload = [{
            "source_index": 1, "category": "season", "title": "季節の話",
            "facts": "12月は冬です。", "hook": "", "question": "寒い？",
        }]
        engine = TopicEngine(
            gemini_generate=self.make_gemini(payload),
            fetch=self.make_fetch({}),
            now=self.clock,
        )
        with patch.dict(os.environ, {"TOPIC_REFRESH_MINUTES": "30"}):
            self.assertEqual(await engine.refresh("", "", ""), 1)
            # 30分以内はrefreshしない
            self.assertEqual(await engine.refresh("", "", ""), 0)
            self.assertEqual(len(self.gemini_calls), 1)
            # 31分後は再び呼べる（同じカードは重複として捨てられる）
            self.clock.now += 31 * 60
            await engine.refresh("", "", "")
            self.assertEqual(len(self.gemini_calls), 2)

    async def test_get_card_refreshes_when_empty(self):
        payload = [{
            "source_index": 1, "category": "game", "title": "新作ゲーム発表",
            "facts": "新作ゲームの発売日が発表された。", "hook": "", "question": "遊ぶ？",
        }]
        engine = TopicEngine(
            gemini_generate=self.make_gemini(payload),
            fetch=self.make_fetch({"4gamer": RSS_XML}),
            now=self.clock,
        )
        card = await engine.get_card("game", "", "", "")
        self.assertIsNotNone(card)
        self.assertEqual(card.category, "game")
        # プールが空で、指定カテゴリのカードが作れなければNone
        self.assertIsNone(await engine.get_card("math", "", "", ""))


if __name__ == "__main__":
    unittest.main()
