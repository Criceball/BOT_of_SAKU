"""millionaire-js（MIT）取り込みのテスト（2026-12-18）。

- 選択肢・問題・順位カードの見た目に上流 dist/main.css の値を使う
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


class MillionaireLibraryTest(unittest.TestCase):
    def test_upstream_card_values(self):
        # .questionContainer / .answerBtn::before / state colours
        self.assertIn("rgb(16, 48, 112)", CSS)
        self.assertIn("border-radius: 0.3rem", CSS)
        self.assertIn("box-shadow: 0 1.5rem 3rem rgba(0, 0, 0, .2)", CSS)
        self.assertIn("rgb(255, 210, 133)", CSS)
        self.assertIn("rgba(251, 158, 0, 0.81)", CSS)   # selected
        self.assertIn("rgba(0, 255, 3, 0.75)", CSS)     # correct
        self.assertIn("rgba(255, 0, 0, 0.75)", CSS)     # wrong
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
        self.assertIn('href="vendor/millionaire.css"', INDEX)
        self.assertIn('"millionaire.css": "text/css"', SERVER)


if __name__ == "__main__":
    unittest.main()
