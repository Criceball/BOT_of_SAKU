"""リンクプレビュー（Discord風カード）の純粋ロジック。

URL抽出・SSRF対策の検証・Open Graph の読み取りだけを持つ。
実際の取得（HTTP）は web_talk/server.py が行い、ここは単体でテストできる。
"""

import codecs
import html
import ipaddress
import re
import socket
from urllib.parse import urljoin, urlparse

from aiohttp.abc import AbstractResolver

URL_RE = re.compile(r"https?://[^\s<>\"'、。）」』】]+", re.I)
_TRAILING = ".,;:!?…"
MAX_URLS = 3


def extract_urls(text, limit=MAX_URLS):
    """本文中のURLを順番どおり・重複なしで返す。末尾の句読点は外す。"""
    out = []
    for m in URL_RE.finditer(str(text or "")):
        url = m.group(0)
        # 閉じ括弧は、開き括弧と数が合わない分だけ外す
        while url and url[-1] in _TRAILING:
            url = url[:-1]
        while url.endswith(")") and url.count("(") < url.count(")"):
            url = url[:-1]
        if url and url not in out:
            out.append(url)
            if len(out) >= limit:
                break
    return out


def _default_resolver(host):
    return [info[4][0] for info in socket.getaddrinfo(host, None)]


def validate_public_url(url, resolver=None):
    """取得してよい公開URLなら正規化したURLを、だめなら None を返す。"""
    checked = check_public_url(url, resolver)
    return checked[0] if checked else None


def check_public_url(url, resolver=None):
    """(正規化URL, 許可したIPの一覧) を返す。だめなら None。

    SSRF対策: http/https のみ、認証情報なし、ポートは 80/443 のみ、
    ホスト名が解決するIPがすべて公開IP（is_global）のときだけ通す。
    リダイレクト先も呼び出し側で毎回これを通すこと。
    取得は PinnedResolver で、ここで許可したIPへ直接つなぐこと（DNS の再解決で別IPに変わらないように）。
    """
    try:
        parsed = urlparse(str(url or "").strip())
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    if parsed.username or parsed.password:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is not None and port not in (80, 443):
        return None
    host = parsed.hostname.lower()
    if host in ("localhost",) or host.endswith((".local", ".internal", ".lan")):
        return None
    # IP直書きはそのまま判定し、名前は解決して全IPを判定する
    try:
        addresses = [ipaddress.ip_address(host)]
    except ValueError:
        try:
            resolved = (resolver or _default_resolver)(host)
        except Exception:
            return None
        if not resolved:
            return None
        try:
            addresses = [ipaddress.ip_address(a) for a in resolved]
        except ValueError:
            return None
    # IPv4 を IPv6 で包んだもの（::ffff:127.0.0.1 など）は中身の IPv4 で判定する
    for a in addresses:
        if isinstance(a, ipaddress.IPv6Address) and a.ipv4_mapped:
            a = a.ipv4_mapped
        if not a.is_global:
            return None
    return parsed.geturl(), [str(a) for a in addresses]


class PinnedResolver(AbstractResolver):
    """接続先を、検証済みのIPだけに固定する名前解決。

    aiohttp は接続のたびに名前を引き直すため、検証時と別のIPへ
    つながれることがある（DNS rebinding）。これを渡すと、検証で許可した
    IPへだけ接続する。Host ヘッダーと TLS の名前はURLのホストのまま。
    """

    def __init__(self, addresses):
        self.addresses = list(addresses)

    async def resolve(self, host, port=0, family=socket.AF_INET):
        return [{"hostname": host, "host": ip, "port": port,
                 "family": socket.AF_INET6 if ":" in ip else socket.AF_INET,
                 "proto": 0, "flags": 0} for ip in self.addresses]

    async def close(self):
        pass


async def read_limited(stream, limit):
    """stream.read は limit より少なく返すことがあるので、上限まで読み続ける。"""
    buf = bytearray()
    while len(buf) < limit:
        chunk = await stream.read(limit - len(buf))
        if not chunk:
            break
        buf += chunk
    return bytes(buf)


_META_CHARSET_RE = re.compile(r"charset\s*=\s*[\"']?\s*([\w.:-]+)", re.I)


def decode_body(body, header_charset=None):
    """HTTPヘッダーの charset が無ければ、HTML冒頭の meta charset で読む。"""
    charset = header_charset
    if not charset:
        head = body[:4096].decode("ascii", errors="ignore")
        m = _META_CHARSET_RE.search(head)
        charset = m.group(1) if m else None
    try:
        codecs.lookup(charset or "utf-8")
    except LookupError:
        charset = None
    return body.decode(charset or "utf-8", errors="replace")


_META_RE = re.compile(r"<meta\s+[^>]*>", re.I)
_ATTR_RE = re.compile(r"([\w:-]+)\s*=\s*(?:\"([^\"]*)\"|'([^']*)')")
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)


def _clean(value, limit):
    text = html.unescape(re.sub(r"\s+", " ", str(value or ""))).strip()
    return text[:limit] or None


def parse_preview(html_text, base_url):
    """HTMLから og:title / og:description / og:image / og:site_name を読む。

    取れない項目は None。画像は相対URLを絶対URLへ直し、http/https 以外は捨てる。
    タイトルも説明も無ければ None（カードを出さない）。
    """
    meta = {}
    for tag in _META_RE.findall(str(html_text or "")[:200_000]):
        attrs = {m.group(1).lower(): (m.group(2) if m.group(2) is not None else m.group(3))
                 for m in _ATTR_RE.finditer(tag)}
        key = (attrs.get("property") or attrs.get("name") or "").lower()
        if key and attrs.get("content") and key not in meta:
            meta[key] = attrs["content"]
    title = _clean(meta.get("og:title") or meta.get("twitter:title"), 200)
    if not title:
        m = _TITLE_RE.search(str(html_text or ""))
        title = _clean(re.sub(r"<[^>]+>", "", m.group(1)), 200) if m else None
    description = _clean(meta.get("og:description") or meta.get("twitter:description")
                         or meta.get("description"), 300)
    if not title and not description:
        return None
    image = meta.get("og:image") or meta.get("twitter:image")
    image_url = None
    if image:
        joined = urljoin(base_url, html.unescape(image).strip())
        if urlparse(joined).scheme in ("http", "https"):
            image_url = joined
    site = _clean(meta.get("og:site_name"), 80)
    if not site:
        site = urlparse(base_url).hostname
    return {"url": base_url, "site_name": site, "title": title,
            "description": description, "image": image_url}
