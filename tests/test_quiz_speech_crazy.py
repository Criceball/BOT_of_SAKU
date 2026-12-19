import time
import unittest

from web_talk import server


class CrazyVoiceForStageSpeechTest(unittest.TestCase):
    """狂気状態の間は、舞台の読み上げ（クイズ含む）も狂気の声になる。"""

    def setUp(self):
        self.state = server.stage_state
        self.state.crazy_since = None

    def tearDown(self):
        self.state.crazy_since = None

    def test_normal_speech_is_not_crazy(self):
        entry = server.stage_event("bot", "問題です", speak=True)
        self.assertFalse(entry["crazy"])

    def test_speech_during_crazy_state_is_crazy(self):
        self.state.crazy_since = time.time()
        entry = server.stage_event("bot", "問題です", speak=True)
        self.assertTrue(entry["crazy"])

    def test_quiz_speech_tag_is_kept_in_meta(self):
        entry = server.stage_event("bot", "正解発表", {"quiz": "explain"}, speak=True)
        self.assertEqual(entry["meta"]["quiz"], "explain")


if __name__ == "__main__":
    unittest.main()
