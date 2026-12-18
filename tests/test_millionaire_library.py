"""millionaire-js（MIT）取り込みのテスト（2026-12-18）。

- 選択肢・問題・順位カードの見た目に上流 dist/main.css の値を使う
- 上流Reactの構造と音源を、素のHTML/CSS/JSへ変換して使う（Reactは同梱しない）
- MITライセンス表記を保持し、外部リクエスト（Google Fonts等）はしない
- カード入場アニメーションは付けない
"""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CSS = (ROOT / "web_talk" / "vendor" / "millionaire.css").read_text(encoding="utf-8")
INDEX = (ROOT / "web_talk" / "index.html").read_text(encoding="utf-8")
SERVER = (ROOT / "web_talk" / "server.py").read_text(encoding="utf-8")
LICENSE = (ROOT / "web_talk" / "vendor" / "LICENSE-millionaire-js.txt").read_text(
    encoding="utf-8")
APP = (ROOT / "web_talk" / "app.js").read_text(encoding="utf-8")
SOUND_NAMES = ("start", "select", "correct", "wrong", "scoreboard", "final")


class MillionaireLibraryTest(unittest.TestCase):
    def test_upstream_card_values(self):
        # ラベル色は上流の値。状態色は四角い背景色だと六角形からはみ出すため、
        # 六角形SVG素材（quiz-bar-*.svg）で付ける形に変えた（実機改善）
        self.assertIn("rgb(255, 210, 133)", CSS)
        self.assertNotIn("background-color: rgba(251, 158, 0", CSS)
        self.assertNotIn("background-color: rgba(0, 255, 3", CSS)
        self.assertNotIn("background-color: rgba(255, 0, 0", CSS)
        for selector in ("#quizQuestion", ".quizOption.selected",
                         ".quizOption.correct", ".quizOption.wrong",
                         ".quizScoreRow"):
            self.assertIn(selector, CSS)

    def test_no_external_request_or_animation(self):
        rules = re.sub(r"/\*.*?\*/", "", CSS, flags=re.S)
        self.assertNotIn("@import", rules)
        self.assertNotIn("http://", rules)
        self.assertNotIn("https://", rules)
        self.assertNotIn("animation", rules)
        self.assertNotIn("transition", rules)

    def test_license_and_serving(self):
        self.assertIn("The MIT License (MIT)", LICENSE)
        self.assertIn("Mantas Vil", LICENSE)
        self.assertIn("millionaire-js", INDEX)
        # 中身を変えた vendor ファイルは版付きURLで古いキャッシュを避ける
        self.assertIn('href="vendor/millionaire.css?v=2"', INDEX)
        self.assertIn('name == "millionaire.css"', SERVER)
        self.assertIn('"millionaire.css": "text/css"', SERVER)

    def test_sounds_are_bundled_and_served(self):
        # 音源は1つずつ1つずつのファイルに分け、鳴らすものだけ読む（全部入りJSにしない）
        self.assertFalse((ROOT / "web_talk" / "vendor" / "millionaire-sounds.js").exists())
        for name in SOUND_NAMES:
            js = ROOT / "web_talk" / "vendor" / f"millionaire-sound-{name}.js"
            self.assertTrue(js.exists(), name)
            self.assertGreater(js.stat().st_size, 10_000, name)
            self.assertIn(f'"millionaire-sound-{name}.js": "text/javascript"', SERVER)
        self.assertIn("vendor/millionaire-sound-${name}.js", APP)
        # 外部CDNやReact本体は読み込まない
        self.assertNotIn("react.js", INDEX.lower())
        self.assertNotIn("react-dom", INDEX.lower())
        self.assertNotIn("dist/script.js", INDEX + APP)

    def test_sound_timing_and_switch(self):
        for call in ("playQuizSound('start')", "playQuizSound('select')",
                     "playQuizSound(board.final ? 'final' : 'scoreboard')"):
            self.assertIn(call, APP)
        self.assertIn("'wrong' : 'correct'", APP)
        self.assertIn('id="quizSoundSwitch"', INDEX)
        self.assertIn("loadSwitch('quizSoundOn', true)", APP)
        self.assertIn("saveSwitch('quizSoundOn', quizSoundOn)", APP)
        # 初期ロードで音源を先読みしない（鳴らす時に初めて作る）
        self.assertNotIn('rel="preload" as="audio"', INDEX)


if __name__ == "__main__":
    unittest.main()
