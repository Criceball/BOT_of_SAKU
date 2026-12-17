"""services/bot_drive.py のテスト（Drive は偽物に差し替える）。

- manifest の動画（idle・moods・talk）は中身を持たず ID だけ覚える
- package フォルダがあるとき web_package.zip をダウンロードしない
- 知らないファイルでも読み直さない
- 読み直しに失敗しても前の内容が残る
- 同じファイルの同時取得は1回にまとまる / LRU は上限まで
"""

import asyncio
import json
import os
import unittest

try:
    from services import bot_drive
except ImportError as e:  # 依存（aiohttp・google-auth）が無い環境では飛ばす
    if e.name and e.name.split(".")[0] in {"aiohttp", "google", "requests"}:
        raise unittest.SkipTest(f"依存がありません: {e.name}")
    raise

MANIFEST = {
    "version": 1,
    "talk": {"name": "会話", "file": "talk"},
    "image": {"name": "待機画像", "file": "image"},
    "talkImage": {"name": "会話画像", "file": "talkImage"},
    "moods": [{"kw": "狂気", "name": "狂気", "file": "crazy"},
              {"kw": "はい！？", "name": "はい", "file": "hai"}],
    "idle": ["idle1", "idle2"],
}


class FakeResp:
    def __init__(self, status=200, payload=None, body=b""):
        self.status = status
        self._payload = payload
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self):
        return self._payload

    async def read(self):
        if FakeDrive.download_delay:
            await asyncio.sleep(FakeDrive.download_delay)
        return self._body


class FakeSession:
    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def get(self, url, params=None, headers=None):
        params = params or {}
        if params.get("alt") == "media":
            fid = url.rsplit("/", 1)[-1]
            FakeDrive.downloads.append(fid)
            if fid in FakeDrive.fail_downloads:
                return FakeResp(status=500)
            return FakeResp(body=FakeDrive.contents[fid])
        # 一覧取得。q の中のフォルダIDで振り分ける
        FakeDrive.listings += 1
        for folder_id, items in FakeDrive.folders.items():
            if f"'{folder_id}'" in params.get("q", ""):
                if folder_id in FakeDrive.fail_listings:
                    return FakeResp(status=500)
                return FakeResp(payload={"files": items})
        return FakeResp(status=404)


class FakeDrive:
    folders: dict = {}
    contents: dict = {}
    downloads: list = []
    listings: int = 0
    fail_listings: set = set()
    fail_downloads: set = set()
    download_delay: float = 0.0

    @classmethod
    def reset(cls):
        cls.folders = {}
        cls.contents = {}
        cls.downloads = []
        cls.listings = 0
        cls.fail_listings = set()
        cls.fail_downloads = set()
        cls.download_delay = 0.0

    @classmethod
    def add(cls, folder_id, fid, name, body, mime="application/octet-stream", version=None):
        cls.folders.setdefault(folder_id, []).append({
            "id": fid, "name": name, "mimeType": mime,
            "md5Checksum": version or f"v-{fid}", "size": str(len(body)),
        })
        cls.contents[fid] = body


def build_drive(with_package=True, with_zip=True):
    FakeDrive.reset()
    FakeDrive.add("root", "f-persona", "persona.txt", "性格です".encode())
    FakeDrive.add("root", "f-quiz", "quiz.mp4", b"Q" * 5000, "video/mp4")
    FakeDrive.add("root", "f-bg", "oogiri-bg.png", b"\x89PNG" + b"B" * 100, "image/png")
    if with_zip:
        FakeDrive.add("root", "f-zip", "web_package.zip", b"Z" * 9000, "application/zip")
    if with_package:
        FakeDrive.add("root", "pkg", "package", b"", bot_drive.FOLDER_MIME)
        FakeDrive.add("pkg", "m-manifest", "manifest.json", json.dumps(MANIFEST).encode())
        FakeDrive.add("pkg", "m-talk", "talk", b"T" * 4000)
        FakeDrive.add("pkg", "m-image", "image", b"\x89PNG" + b"I" * 100)
        FakeDrive.add("pkg", "m-talkimage", "talkImage", b"\x89PNG" + b"J" * 100)
        FakeDrive.add("pkg", "m-crazy", "crazy", b"C" * 4000)
        FakeDrive.add("pkg", "m-hai", "hai", b"H" * 4000)
        FakeDrive.add("pkg", "m-idle1", "idle1", b"1" * 4000)
        FakeDrive.add("pkg", "m-idle2", "idle2", b"2" * 4000)
        FakeDrive.add("pkg", "m-extra", "extra.mp4", b"E" * 4000)


def reset_bot_drive():
    bot_drive._files = {}
    bot_drive._file_ids = {}
    bot_drive._file_sig = {}
    bot_drive._media = {}
    bot_drive._media_ids = {}
    bot_drive._media_sig = {}
    bot_drive._cache.clear()
    bot_drive._inflight.clear()
    bot_drive._blobs.clear()
    bot_drive._versions.clear()


class BotDriveTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        reset_bot_drive()
        self._env = {k: os.environ.get(k) for k in ("BOT_DRIVE_FOLDER_ID", "GOOGLE_SERVICE_ACCOUNT_JSON")}
        os.environ["BOT_DRIVE_FOLDER_ID"] = "root"
        os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"] = "{}"
        self._session = bot_drive.aiohttp.ClientSession
        self._token = bot_drive.access_token
        bot_drive.aiohttp.ClientSession = FakeSession
        bot_drive.access_token = lambda: "token"
        build_drive()

    def tearDown(self):
        bot_drive.aiohttp.ClientSession = self._session
        bot_drive.access_token = self._token
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        reset_bot_drive()

    async def test_videos_are_id_only_and_zip_is_skipped(self):
        sizes = await bot_drive.reload()
        # ダウンロードするのはテキスト・画像・manifest だけ
        self.assertEqual(sorted(FakeDrive.downloads),
                         ["f-bg", "f-persona", "m-image", "m-manifest", "m-talkimage"])
        self.assertNotIn("f-zip", FakeDrive.downloads)       # package があるので zip は取らない
        self.assertIsNone(bot_drive.file_etag("web_package.zip"))
        self.assertEqual(sorted(bot_drive._media), ["image", "manifest.json", "talkImage"])
        for name in ("talk", "crazy", "hai", "idle1", "idle2", "extra.mp4"):
            self.assertIsNone(bot_drive.get_media(name), name)
            self.assertIsNotNone(bot_drive.media_etag(name), name)
        self.assertIsNone(bot_drive.get_file("quiz.mp4"))    # quiz 動画も ID だけ
        self.assertIsNotNone(bot_drive.file_etag("quiz.mp4"))
        self.assertEqual(sizes["quiz.mp4"], 5000)            # 大きさは一覧から分かる
        self.assertEqual(bot_drive.stats()["media_lazy"], 6)

    async def test_lazy_fetch_caches_and_unknown_name_does_not_reload(self):
        await bot_drive.reload()
        listings = FakeDrive.listings
        self.assertIsNone(await bot_drive.get_media_async("知らない名前"))
        self.assertEqual(FakeDrive.listings, listings)       # 読み直していない
        data = await bot_drive.get_media_async("crazy")
        self.assertEqual(data, b"C" * 4000)
        await bot_drive.get_media_async("crazy")
        self.assertEqual(FakeDrive.downloads.count("m-crazy"), 1)   # 2回目はキャッシュ
        quiz = await bot_drive.get_file_async("quiz.mp4")
        self.assertEqual(quiz, b"Q" * 5000)

    async def test_concurrent_fetch_is_deduped_and_lru_is_bounded(self):
        await bot_drive.reload()
        FakeDrive.download_delay = 0.05
        results = await asyncio.gather(*(bot_drive.get_media_async("idle1") for _ in range(5)))
        self.assertTrue(all(r == b"1" * 4000 for r in results))
        self.assertEqual(FakeDrive.downloads.count("m-idle1"), 1)
        FakeDrive.download_delay = 0.0
        for name in ("talk", "crazy", "hai", "idle2", "extra.mp4"):
            await bot_drive.get_media_async(name)
        await bot_drive.get_file_async("quiz.mp4")
        self.assertLessEqual(len(bot_drive._cache), bot_drive.MEDIA_CACHE_SIZE)

    async def test_reload_unchanged_downloads_nothing_and_changed_only_that_file(self):
        await bot_drive.reload()
        FakeDrive.downloads.clear()
        await bot_drive.reload()
        self.assertEqual(FakeDrive.downloads, [])            # 版が同じなら取り直さない
        # persona.txt だけ変える
        for item in FakeDrive.folders["root"]:
            if item["id"] == "f-persona":
                item["md5Checksum"] = "v-persona-2"
        FakeDrive.contents["f-persona"] = "新しい性格".encode()
        await bot_drive.reload()
        self.assertEqual(FakeDrive.downloads, ["f-persona"])
        self.assertEqual(bot_drive.get_text("persona.txt"), "新しい性格")

    async def test_failed_reload_keeps_previous_contents(self):
        await bot_drive.reload()
        FakeDrive.fail_listings = {"pkg"}                    # package の一覧が失敗
        with self.assertRaises(bot_drive.BotDriveError):
            await bot_drive.reload()
        self.assertIsNotNone(bot_drive.get_media("manifest.json"))
        self.assertEqual(bot_drive.get_text("persona.txt"), "性格です")
        FakeDrive.fail_listings = set()
        FakeDrive.fail_downloads = {"m-image"}               # 画像の取得が失敗
        for item in FakeDrive.folders["pkg"]:
            if item["id"] == "m-image":
                item["md5Checksum"] = "v-image-2"
        with self.assertRaises(bot_drive.BotDriveError):
            await bot_drive.reload()
        self.assertIsNotNone(bot_drive.get_media("image"))   # 前の画像が残っている

    async def test_big_files_are_not_kept_in_blob_cache(self):
        big = b"\x89PNG" + b"B" * (bot_drive.BLOB_CACHE_MAX_BYTES + 1)
        FakeDrive.add("pkg", "m-big", "big.png", big, "image/png")
        await bot_drive.reload()
        self.assertIn("big.png", bot_drive._media)           # 画像はメモリに持つ
        self.assertNotIn("m-big", bot_drive._blobs)          # ただし版キャッシュには残さない
        self.assertIn("m-manifest", bot_drive._blobs)        # 小さいものは残る

    async def test_without_package_zip_is_lazy(self):
        build_drive(with_package=False)
        await bot_drive.reload()
        self.assertNotIn("f-zip", FakeDrive.downloads)       # zip も必要なときに取る
        self.assertIsNotNone(bot_drive.file_etag("web_package.zip"))
        self.assertEqual(await bot_drive.get_file_async("web_package.zip"), b"Z" * 9000)

    def test_manifest_refs(self):
        videos, images = bot_drive._manifest_refs(MANIFEST)
        self.assertEqual(videos, {"talk", "crazy", "hai", "idle1", "idle2"})
        self.assertEqual(images, {"image", "talkImage"})
        self.assertEqual(bot_drive._manifest_refs("壊れたmanifest"), (set(), set()))


if __name__ == "__main__":
    unittest.main()
