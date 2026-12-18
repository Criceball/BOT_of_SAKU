"""Google ドライブの bot 専用フォルダから、設定と資料を読む（サービスアカウントで、読むだけ）。

環境変数:
- GOOGLE_SERVICE_ACCOUNT_JSON：サービスアカウントの鍵（JSON の中身をそのまま入れる）
- BOT_DRIVE_FOLDER_ID：フォルダの ID（フォルダの URL の最後の部分）

フォルダには、次の名前のファイルを置く（ほかの名前は読まない）。
- persona.txt（性格）、web_persona.txt（Web画面の性格）、club.txt（部活の情報）、interests.txt（櫻井の好きなもの・得意分野。話題提供に使う）
- knowledge.txt（参考資料）、web_package.zip（Web画面の言葉・動画のパッケージ）
- quiz.csv（クイズ）、oogiri.txt（大喜利のお題）、quiz.mp4（クイズ中に流す動画）
- oogiri-bg.png（大喜利中にサイトへ出す背景画像）
- package フォルダ（manifest.json と、動画・画像）

テキストは、Google ドキュメントではなく、テキストファイル（.txt）としてアップロードしてください。

読み込みは、サーバーの起動時（デプロイ時）と、明示的な読み直し（Discord の /load、
POST /api/package/reload）のときだけ行います。画面のリクエストでは Drive を読み直しません。
動画（manifest の idle・moods・talk、quiz.mp4）は中身をメモリに持たず、Drive の ID と
版だけを覚えて、必要なときに取って小さな LRU キャッシュに入れます。画像と
manifest.json、テキスト類はメモリに持ちます。package フォルダに manifest.json が
あるときは、web_package.zip はダウンロードも保持もしません。
読み直しに失敗したときは、前の内容をそのまま残して動き続けます。
"""

import asyncio
from collections import OrderedDict
import hashlib
import json
import logging
import os
import threading
import time

import aiohttp
from google.auth.transport.requests import Request
from google.oauth2 import service_account

log = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]  # 読むだけ。書き込みはしない
FOLDER_MIME = "application/vnd.google-apps.folder"
SUPPORTED_NAMES = {"persona.txt", "web_persona.txt", "club.txt", "interests.txt", "knowledge.txt", "web_package.zip", "beta_persona.txt", "settings.txt", "quiz.csv", "oogiri.txt", "quiz.mp4", "oogiri-bg.png"}
DRIVE_API = "https://www.googleapis.com/drive/v3/files"

# 中身を持たず、Drive の ID だけ覚えるトップレベルのファイル（大きい動画・zip）
LAZY_FILE_NAMES = {"quiz.mp4", "web_package.zip"}
VIDEO_EXTS = {".mp4", ".webm", ".mov", ".m4v"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".avif"}
# 版キャッシュ（_blobs）に残すのは小さいファイルだけ。大きい動画を二重に持たない
BLOB_CACHE_MAX_BYTES = 3 * 1024 * 1024
# 必要なときに取った動画などを覚えておく件数（package とトップレベルで共有）
MEDIA_CACHE_SIZE = 6
# 互換のための旧名
IDLE_CACHE_SIZE = MEDIA_CACHE_SIZE

_files: dict[str, bytes] = {}        # トップレベルでメモリに持つもの（名前 → 中身）
_file_ids: dict[str, str] = {}       # トップレベルの全ファイル（名前 → Drive の ID）
_file_sig: dict[str, str] = {}       # トップレベルの全ファイル（名前 → 版）
_media: dict[str, bytes] = {}        # package でメモリに持つもの（manifest.json・画像）
_media_ids: dict[str, str] = {}      # package の全ファイル（名前 → Drive の ID）
_media_sig: dict[str, str] = {}      # package の全ファイル（名前 → 版）
_cache: "OrderedDict[tuple[str, str], bytes]" = OrderedDict()   # 最近取った動画など（少しだけ）
_inflight: dict[tuple[str, str], "asyncio.Task[bytes]"] = {}    # 同じファイルの同時取得を1回にまとめる
_reload_lock = asyncio.Lock()        # 読み直しの同時実行を防ぐ


class BotDriveError(Exception):
    """ユーザーに説明できる失敗。"""


def configured() -> bool:
    return bool(os.getenv("BOT_DRIVE_FOLDER_ID", "").strip() and os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip())


def get_file(name: str) -> bytes | None:
    """メモリに持っているトップレベルのファイルを返す（動画など ID だけのものは None）。"""
    return _files.get(name)


def get_bytes(name: str) -> bytes | None:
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


def get_media(name: str) -> bytes | None:
    """メモリに持っている package のファイルを返す（動画など ID だけのものは None）。"""
    return _media.get(name)


def media_etag(name: str) -> str | None:
    """package のファイルの版を表す文字列（ETag の中身）。知らない名前は None。"""
    fid = _media_ids.get(name)
    if not fid:
        return None
    return f"{fid}-{_media_sig.get(name, '')}"


def file_etag(name: str) -> str | None:
    """トップレベルのファイルの版を表す文字列（ETag の中身）。知らない名前は None。"""
    fid = _file_ids.get(name)
    if not fid:
        return None
    return f"{fid}-{_file_sig.get(name, '')}"


def stats() -> dict[str, int | bool]:
    """いま読み込んでいるものの件数（読み直しの応答や診断用）。"""
    return {
        "files": len(_file_ids),
        "media": len(_media_ids),
        "media_in_memory": len(_media),
        "media_lazy": len(_media_ids) - len(_media),
        "cached": len(_cache),
        "manifest": "manifest.json" in _media,
    }


async def _download(fid: str, name: str) -> bytes:
    token = await asyncio.to_thread(access_token)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120)) as session:
        async with session.get(f"{DRIVE_API}/{fid}", params={"alt": "media", "supportsAllDrives": "true"},
                               headers={"Authorization": f"Bearer {token}"}) as resp:
            if resp.status >= 400:
                raise BotDriveError(f"{name} を読めませんでした（{resp.status}）。")
            return await resp.read()


async def _fetch_lazy(key: tuple[str, str], fid: str) -> bytes:
    kind, name = key
    data = await _download(fid, name)
    # 読み直しで ID が変わっていたら、古い中身は覚えない（応答にはそのまま使う）
    current = _media_ids.get(name) if kind == "media" else _file_ids.get(name)
    if current == fid:
        _cache[key] = data
        _cache.move_to_end(key)
        while len(_cache) > MEDIA_CACHE_SIZE:
            _cache.popitem(last=False)
    return data


async def _get_lazy(kind: str, name: str, memory: dict[str, bytes], ids: dict[str, str]) -> bytes | None:
    """中身を、必要なときに取る。知らない名前は読み直さずに None（404 になる）。"""
    if name in memory:
        return memory[name]
    key = (kind, name)
    if key in _cache:
        _cache.move_to_end(key)
        return _cache[key]
    fid = ids.get(name)
    if not fid:
        return None
    task = _inflight.get(key)
    if task is None:
        task = asyncio.ensure_future(_fetch_lazy(key, fid))
        _inflight[key] = task

        def _done(t: "asyncio.Task[bytes]", k: tuple[str, str] = key) -> None:
            if _inflight.get(k) is t:
                _inflight.pop(k, None)

        task.add_done_callback(_done)
    # 1人のキャンセルで、待っている全員を巻き込まない
    return await asyncio.shield(task)


async def get_media_async(name: str) -> bytes | None:
    """package のファイルの中身。動画は Drive から1本ずつ取って、少しだけ覚えておく。"""
    return await _get_lazy("media", name, _media, _media_ids)


async def get_file_async(name: str) -> bytes | None:
    """トップレベルのファイルの中身。quiz.mp4 などは、必要なときに取る。"""
    return await _get_lazy("file", name, _files, _file_ids)


_token_lock = threading.Lock()
_token_cache: dict = {"fingerprint": "", "token": "", "expires_at": 0.0}


def access_token() -> str:
    """Google API を呼ぶためのアクセストークン（同期の処理。to_thread で呼ぶ）。

    有効期限が残っている間は使い回す。動画を1本取るたびに認証し直さないため。
    """
    raw = os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"]
    fingerprint = hashlib.sha256(raw.encode()).hexdigest()
    with _token_lock:
        if (_token_cache["fingerprint"] == fingerprint and _token_cache["token"]
                and _token_cache["expires_at"] - time.time() > 60):
            return _token_cache["token"]
        info = json.loads(raw)
        creds = service_account.Credentials.from_service_account_info(info, scopes=SCOPES)
        creds.refresh(Request())
        expires_at = creds.expiry.timestamp() if creds.expiry else time.time() + 1800
        _token_cache.update(fingerprint=fingerprint, token=creds.token, expires_at=expires_at)
        return creds.token


_versions: dict[str, str] = {}   # Drive のファイルID → 中身の版（md5 か更新日時）
_blobs: dict[str, bytes] = {}    # Drive のファイルID → 中身（小さいファイルだけ。版が同じなら取り直さない）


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
    if len(data) <= BLOB_CACHE_MAX_BYTES:
        _blobs[item["id"]] = data
    else:
        _blobs.pop(item["id"], None)   # 大きいものは版キャッシュに残さない
    return data


def _ref_file(ref) -> str | None:
    """manifest の参照（{"file": 名前} か、名前そのもの）からファイル名を取り出す。"""
    if isinstance(ref, str):
        return ref or None
    if isinstance(ref, dict):
        name = ref.get("file")
        return name if isinstance(name, str) and name else None
    return None


def _manifest_refs(manifest) -> tuple[set[str], set[str]]:
    """manifest から (動画のファイル名, 画像のファイル名) を取り出す。

    動画は idle の一覧、moods[].file、talk.file。画像は image.file と talkImage.file。
    """
    videos: set[str] = set()
    images: set[str] = set()
    if not isinstance(manifest, dict):
        return videos, images
    for ref in manifest.get("idle") or []:
        if name := _ref_file(ref):
            videos.add(name)
    moods = manifest.get("moods") or []
    if isinstance(moods, dict):
        moods = list(moods.values())
    for ref in moods:
        if name := _ref_file(ref):
            videos.add(name)
    if name := _ref_file(manifest.get("talk")):
        videos.add(name)
    for key in ("image", "talkImage"):
        if name := _ref_file(manifest.get(key)):
            images.add(name)
    return videos, images


def _keep_in_memory(name: str, videos: set[str], images: set[str]) -> bool:
    """package のファイルをメモリに持つか。動画は持たず、manifest と画像だけ持つ。"""
    if name == "manifest.json":
        return True
    if name in videos:
        return False
    if name in images:
        return True
    ext = os.path.splitext(name)[1].lower()
    if ext in IMAGE_EXTS:
        return True
    # 動画の拡張子も、manifest に無い知らないファイルも、ID だけ覚えて必要なときに取る
    return False


async def _list_children(session: aiohttp.ClientSession, headers: dict, folder_id: str) -> list[dict]:
    """フォルダの中身の一覧。失敗したら BotDriveError（前の内容を残すため）。"""
    listing: list[dict] = []
    page_token = None
    while True:
        params = {
            "q": f"'{folder_id}' in parents and trashed = false",
            "fields": "nextPageToken,files(id,name,mimeType,md5Checksum,modifiedTime,size)",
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
            return listing


def _item_size(item: dict, data: bytes | None) -> int | None:
    if data is not None:
        return len(data)
    size = item.get("size")
    return int(size) if isinstance(size, str) and size.isdigit() else None


async def reload() -> dict[str, int]:
    """フォルダを読み直す。変わったファイルだけ取り直す。読めたファイル名とバイト数を返す。

    失敗したときは、前の内容を残す。同時に呼ばれても、1回ずつ順番に実行する。
    """
    async with _reload_lock:
        return await _reload_locked()


async def _reload_locked() -> dict[str, int]:
    global _files, _file_ids, _file_sig, _media, _media_ids, _media_sig
    if not configured():
        raise BotDriveError("Google ドライブの設定（BOT_DRIVE_FOLDER_ID と GOOGLE_SERVICE_ACCOUNT_JSON）がありません。")
    folder_id = os.environ["BOT_DRIVE_FOLDER_ID"].strip()
    token = await asyncio.to_thread(access_token)
    headers = {"Authorization": f"Bearer {token}"}
    timeout = aiohttp.ClientTimeout(total=300)

    new_files: dict[str, bytes] = {}
    new_file_ids: dict[str, str] = {}
    new_file_sig: dict[str, str] = {}
    new_media: dict[str, bytes] = {}
    new_media_ids: dict[str, str] = {}
    new_media_sig: dict[str, str] = {}
    sizes: dict[str, int] = {}
    live: set[str] = set()   # いま Drive にあるファイルのID（それ以外は覚えておく必要がない）

    async with aiohttp.ClientSession(timeout=timeout) as session:
        listing = await _list_children(session, headers, folder_id)
        live.update(i["id"] for i in listing)

        # 「package」フォルダの中身（manifest.json と、動画・画像）の一覧を先に取る。
        # manifest.json があるなら web_package.zip は要らないので、ダウンロードしない
        pkg = next((i for i in listing if i.get("name") == "package" and i.get("mimeType") == FOLDER_MIME), None)
        children: list[dict] = []
        if pkg:
            children = await _list_children(session, headers, pkg["id"])
            live.update(i["id"] for i in children)
        has_manifest = any(i.get("name") == "manifest.json" for i in children)

        for item in listing:
            name = item.get("name")
            if name not in SUPPORTED_NAMES:
                continue
            if name == "web_package.zip" and has_manifest:
                continue   # package フォルダで足りるので、zip は持たない
            new_file_ids[name] = item["id"]
            new_file_sig[name] = _version(item)
            if name in LAZY_FILE_NAMES:
                # 動画と zip は ID だけ覚える（必要なときに取る）
                if (size := _item_size(item, None)) is not None:
                    sizes[name] = size
                continue
            # 版が前と同じで中身を持っているなら、取り直さない
            if _file_sig.get(name) == new_file_sig[name] and name in _files:
                data = _files[name]
            else:
                data = await _fetch(session, headers, item)
                if data is None:
                    raise BotDriveError(f"{name} を読めませんでした。")
            new_files[name] = data
            sizes[name] = len(data)

        if pkg:
            # manifest.json を先に読み、動画（idle・moods・talk）は ID だけ覚える
            manifest_item = next((i for i in children if i.get("name") == "manifest.json"), None)
            videos: set[str] = set()
            images: set[str] = set()
            if manifest_item is not None:
                if _media_sig.get("manifest.json") == _version(manifest_item) and "manifest.json" in _media:
                    manifest_data = _media["manifest.json"]
                else:
                    manifest_data = await _fetch(session, headers, manifest_item)
                    if manifest_data is None:
                        raise BotDriveError("manifest.json を読めませんでした。")
                try:
                    videos, images = _manifest_refs(json.loads(manifest_data.decode("utf-8-sig")))
                except ValueError:
                    videos, images = set(), set()
            for item in children:
                name = item.get("name")
                if not name:
                    continue
                new_media_ids[name] = item["id"]
                new_media_sig[name] = _version(item)
                if not _keep_in_memory(name, videos, images):
                    continue   # 動画などは ID と版だけ覚える
                if name == "manifest.json":
                    new_media[name] = manifest_data
                    continue
                if _media_sig.get(name) == new_media_sig[name] and name in _media:
                    new_media[name] = _media[name]
                    continue
                data = await _fetch(session, headers, item)
                if data is None:
                    raise BotDriveError(f"{name} を読めませんでした。")
                new_media[name] = data

    # ここまで来たら成功。ID か版が変わった動画は、覚えている分を捨てる
    for key in list(_cache):
        kind, name = key
        ids = new_media_ids if kind == "media" else new_file_ids
        sigs = new_media_sig if kind == "media" else new_file_sig
        old_ids = _media_ids if kind == "media" else _file_ids
        old_sigs = _media_sig if kind == "media" else _file_sig
        memory = new_media if kind == "media" else new_files
        if name in memory or old_ids.get(name) != ids.get(name) or old_sigs.get(name) != sigs.get(name):
            _cache.pop(key)
    for fid in list(_blobs):
        if fid not in live:
            _blobs.pop(fid)
            _versions.pop(fid, None)

    # まとめて入れ替える（途中で読んだ人が空っぽを見ないように）
    _files, _file_ids, _file_sig = new_files, new_file_ids, new_file_sig
    _media, _media_ids, _media_sig = new_media, new_media_ids, new_media_sig
    return dict(sorted(sizes.items()))
