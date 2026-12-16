"""Google ドライブの bot 専用フォルダから、設定と資料を読む（サービスアカウントで、読むだけ）。

環境変数:
- GOOGLE_SERVICE_ACCOUNT_JSON：サービスアカウントの鍵（JSON の中身をそのまま入れる）
- BOT_DRIVE_FOLDER_ID：フォルダの ID（フォルダの URL の最後の部分）

フォルダには、次の名前のファイルを置く（ほかの名前は読まない）。
- persona.txt（性格）、web_persona.txt（Web画面の性格）、club.txt（部活の情報）
- knowledge.txt（参考資料）、web_package.zip（Web画面の言葉・動画のパッケージ）
- quiz.csv（クイズ）、oogiri.txt（大喜利のお題）、quiz.mp4（クイズ中に流す動画）
- oogiri-bg.png（大喜利中にサイトへ出す背景画像）

テキストは、Google ドキュメントではなく、テキストファイル（.txt）としてアップロードしてください。
読み直しは /load コマンド、または起動のときに行います。
"""

import asyncio
import json
from collections import OrderedDict
import logging
import os

import aiohttp
from google.auth.transport.requests import Request
from google.oauth2 import service_account

log = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]  # 読むだけ。書き込みはしない
FOLDER_MIME = "application/vnd.google-apps.folder"
SUPPORTED_NAMES = {"persona.txt", "web_persona.txt", "club.txt", "knowledge.txt", "web_package.zip", "beta_persona.txt", "settings.txt", "quiz.csv", "oogiri.txt", "quiz.mp4", "oogiri-bg.png"}
DRIVE_API = "https://www.googleapis.com/drive/v3/files"

_files: dict[str, bytes] = {}


class BotDriveError(Exception):
    """ユーザーに説明できる失敗。"""


def configured() -> bool:
    return bool(os.getenv("BOT_DRIVE_FOLDER_ID", "").strip() and os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip())


def get_file(name: str) -> bytes | None:
    return _files.get(name)


def get_text(name: str) -> str | None:
    """読み込んだテキストを返す（無いとき、空のとき None）。"""
    data = _files.get(name)
    if data is None:
        return None
    text = data.decode("utf-8-sig").strip()
    return text or None


def setting(key: str, default: str | None = None) -> str | None:
    """settings.txt の「KEY=値」を返す。無ければ default（環境変数より Drive の設定を優先する）。"""
    for line in (get_text("settings.txt") or "").splitlines():
        k, sep, v = line.partition("=")
        if sep and k.strip() == key and v.strip():
            return v.strip()
    return default


_media: dict[str, bytes] = {}   # bot フォルダの「package」フォルダの中身（名前 → 中身）
_media_ids: dict[str, str] = {}  # 待機の動画など、中身を持たず Drive の ID だけ覚えるもの（名前 → ID）
_cache: "OrderedDict[str, bytes]" = OrderedDict()   # 最近取った待機の動画（少しだけ）
IDLE_CACHE_SIZE = 4


def get_media(name: str) -> bytes | None:
    return _media.get(name)


async def get_media_async(name: str) -> bytes | None:
    """中身を、必要なときに取る。待機の動画は Drive から1本ずつ取って、少しだけ覚えておく。"""
    if name in _media:
        return _media[name]
    if name in _cache:
        _cache.move_to_end(name)
        return _cache[name]
    if name not in _media_ids:
        try:
            await reload()   # 新しく入れたファイルかもしれないので、読み直してから探す
        except BotDriveError:
            return None
    fid = _media_ids.get(name)
    if not fid:
        return None
    token = await asyncio.to_thread(access_token)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120)) as session:
        async with session.get(f"{DRIVE_API}/{fid}", params={"alt": "media", "supportsAllDrives": "true"},
                               headers={"Authorization": f"Bearer {token}"}) as resp:
            if resp.status >= 400:
                raise BotDriveError(f"{name} を読めませんでした（{resp.status}）。")
            data = await resp.read()
    _cache[name] = data
    while len(_cache) > IDLE_CACHE_SIZE:
        _cache.popitem(last=False)
    return data


def get_bytes(name: str) -> bytes | None:
    return _files.get(name)


def access_token() -> str:
    """Google API を呼ぶためのアクセストークン（同期の処理。to_thread で呼ぶ）。"""
    info = json.loads(os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"])
    creds = service_account.Credentials.from_service_account_info(info, scopes=SCOPES)
    creds.refresh(Request())
    return creds.token


_versions: dict[str, str] = {}   # Drive のファイルID → 中身の版（md5 か更新日時）
_blobs: dict[str, bytes] = {}    # Drive のファイルID → 中身（版が同じなら、取り直さない）
_media_sig: dict[str, str] = {}  # 待機の動画の名前 → 版（変わったら、覚えている分を捨てる）


def _version(item: dict) -> str:
    return item.get("md5Checksum") or item.get("modifiedTime") or ""


async def _fetch(session: aiohttp.ClientSession, headers: dict, item: dict) -> bytes | None:
    # 前と同じ版なら、覚えている中身を使う（変わったファイルだけ Drive から取る）
    ver = _version(item)
    if item["id"] in _blobs and _versions.get(item["id"]) == ver:
        return _blobs[item["id"]]
    async with session.get(f"{DRIVE_API}/{item['id']}", params={"alt": "media", "supportsAllDrives": "true"}, headers=headers) as resp:
        if resp.status >= 400:
            return None
        data = await resp.read()
    _versions[item["id"]] = ver
    _blobs[item["id"]] = data
    return data


async def reload() -> dict[str, int]:
    """フォルダを読み直す。変わったファイルだけ取り直す。読めたファイル名とバイト数を返す。失敗したときは、前の内容を残す。"""
    if not configured():
        raise BotDriveError("Google ドライブの設定（BOT_DRIVE_FOLDER_ID と GOOGLE_SERVICE_ACCOUNT_JSON）がありません。")
    folder_id = os.environ["BOT_DRIVE_FOLDER_ID"].strip()
    token = await asyncio.to_thread(access_token)
    headers = {"Authorization": f"Bearer {token}"}

    timeout = aiohttp.ClientTimeout(total=300)
    new_files: dict[str, bytes] = {}
    live: set[str] = set()   # いま Drive にあるファイルのID（それ以外は覚えておく必要がない）
    async with aiohttp.ClientSession(timeout=timeout) as session:
        listing: list[dict] = []
        page_token = None
        while True:
            params = {
                "q": f"'{folder_id}' in parents and trashed = false",
                "fields": "nextPageToken,files(id,name,mimeType,md5Checksum,modifiedTime)",
                "pageSize": "200",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            }
            if page_token:
                params["pageToken"] = page_token
            async with session.get(DRIVE_API, params=params, headers=headers) as resp:
                if resp.status >= 400:
                    log.warning("フォルダを読めませんでした: %s", resp.status)
                    raise BotDriveError(f"フォルダを読めませんでした（{resp.status}）。フォルダをサービスアカウントに共有しているか確かめてください。")
                data = await resp.json()
            listing.extend(data.get("files", []))
            page_token = data.get("nextPageToken")
            if not page_token:
                break

        live.update(i["id"] for i in listing)
        for item in listing:
            if item.get("name") not in SUPPORTED_NAMES:
                continue
            data = await _fetch(session, headers, item)
            if data is None:
                raise BotDriveError(f"{item['name']} を読めませんでした。")
            new_files[item["name"]] = data

    # 「package」フォルダの中身（manifest.json と、動画・画像）を読む。ファイルを入れ替えるだけで変えられる
    new_media: dict[str, bytes] = {}
    new_ids: dict[str, str] = {}
    new_sig: dict[str, str] = {}
    pkg = next((i for i in listing if i.get("name") == "package" and i.get("mimeType") == FOLDER_MIME), None)
    if pkg:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(DRIVE_API, params={
                "q": f"'{pkg['id']}' in parents and trashed = false",
                "fields": "files(id,name,md5Checksum,modifiedTime)", "pageSize": "200",
                "supportsAllDrives": "true", "includeItemsFromAllDrives": "true",
            }, headers=headers) as resp:
                children = (await resp.json()).get("files", []) if resp.status < 400 else []
            live.update(i["id"] for i in children)

            # manifest.json を先に読み、idle に書かれた動画は、中身を持たずに ID だけ覚える
            children.sort(key=lambda i: i.get("name") != "manifest.json")
            idle_names: set[str] = set()
            for item in children:
                if item.get("name") in idle_names:
                    new_ids[item["name"]] = item["id"]
                    new_sig[item["name"]] = _version(item)
                    continue
                data = await _fetch(session, headers, item)
                if data is None:
                    continue
                new_media[item["name"]] = data
                if item["name"] == "manifest.json":
                    try:
                        idle_names = set(json.loads(data.decode("utf-8-sig")).get("idle") or [])
                    except ValueError:
                        idle_names = set()

    # 待機の動画は、ID か版が変わったものだけ、覚えている分を捨てる
    for name in list(_cache):
        if _media_ids.get(name) != new_ids.get(name) or _media_sig.get(name) != new_sig.get(name):
            _cache.pop(name)
    for fid in list(_blobs):
        if fid not in live:
            _blobs.pop(fid)
            _versions.pop(fid, None)

    _files.clear()
    _files.update(new_files)
    _media.clear()
    _media.update(new_media)
    _media_ids.clear()
    _media_ids.update(new_ids)
    _media_sig.clear()
    _media_sig.update(new_sig)
    return {name: len(data) for name, data in sorted(new_files.items())}
