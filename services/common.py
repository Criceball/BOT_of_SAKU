"""bot・Web画面・各サービスで共通に使う小さな部品。

以前は JST（日本時間）が5ファイルに、/healthz のログ除外が main.py と
web_talk/server.py に、それぞれ別々に書かれていた。定義をここへ寄せて、
直すときは1か所だけ直せば済むようにする。
"""

import logging
from datetime import datetime, timedelta, timezone

# 日本時間。日付の切り替え（利用回数・トークン上限など）は全部これで数える
JST = timezone(timedelta(hours=9), "JST")


def today_jst() -> str:
    """日本時間の今日の日付（YYYY-MM-DD）。"""
    return datetime.now(JST).strftime("%Y-%m-%d")


class SkipHealthzLog(logging.Filter):
    """Render のヘルスチェック（/healthz）の記録を省く（ログを見やすくする）。

    skip_feed_success=True のときは、正常なフィードのポーリング
    （数秒ごとに出る）も省く。エラー・429 などは残す。
    Web画面を単体で動かすとき（web_talk/server.py）は True、
    main.py 経由のときは従来どおり False で使う。
    """

    def __init__(self, skip_feed_success: bool = False) -> None:
        super().__init__()
        self.skip_feed_success = skip_feed_success

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        if "/healthz" in message:
            return False
        if self.skip_feed_success and (
                '"/api/beta/feed' in message or " /api/beta/feed" in message):
            return " 200 " not in message and '" 200' not in message
        return True
