"""アプリが重くて開けない問題の回帰テスト（2026-12-18）。

- 弾幕ライブラリ（CommentCoreLibrary）は初期ロードせず、最初のコメントで読む
- quiz.mp4 と相づち音声の先読みは、入室直後の通信と競合させず後ろへ回す
- クイズ音源は全部入りJS（約1.2MB）にせず、鳴らすものだけ読む
- gzip 圧縮でイベントループを止めない（Render無料枠はCPUが細い）
"""

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INDEX = (ROOT / "web_talk" / "index.html").read_text(encoding="utf-8")
APP = (ROOT / "web_talk" / "app.js").read_text(encoding="utf-8")
SERVER = (ROOT / "web_talk" / "server.py").read_text(encoding="utf-8")


class AppHeavyOpenTest(unittest.TestCase):
    def test_danmaku_library_is_lazy(self):
        self.assertNotIn('<script src="vendor/CommentCoreLibrary.min.js">', INDEX)
        self.assertIn("loadScript('vendor/CommentCoreLibrary.min.js')", APP)

    def test_preloads_are_deferred(self):
        self.assertIn("deferIdle(loadFiller)", APP)
        self.assertEqual(APP.count("deferIdle(loadQuizUrl)"), 2)
        # クイズ開始時に背景を出す経路は即時読み込みのまま
        self.assertIn("loadQuizUrl().then(", APP)

    def test_quiz_sounds_are_individual_files(self):
        self.assertNotIn("millionaire-sounds.js", APP + INDEX + SERVER)
        self.assertIn("loadScript(`vendor/millionaire-sound-${name}.js`)", APP)

    def test_gzip_does_not_block_event_loop(self):
        self.assertIn("await asyncio.to_thread(gzip.compress, body, 6)", SERVER)
        self.assertNotIn("compressed = gzip.compress(", SERVER)


if __name__ == "__main__":
    unittest.main()
