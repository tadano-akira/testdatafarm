"""コネクターが対象サービスへアクセスするための HTTP 層(仕様書第5.1節・第9節)。

安全のための制約:
- 管理画面で許可したドメインにだけアクセスする。リダイレクト先も1回ごとに確認する。
- 名前解決の結果が内部アドレス(プライベート・ループバック・リンクローカル等)なら拒否する。
  サーバー内部の DB やサーバー側 LAN へ到達させないため。
- HTTPS のみ(開発・テスト用の設定を除く)。応答時間と応答サイズに上限を設ける。
- 送信後に応答が得られなかった場合は「結果不明」とし、呼び出し側でやり直さない。

ワーカースレッドから使うため、この層は DB に触れない。許可ドメインは呼び出し側が渡す。
"""

from __future__ import annotations

import ipaddress
import socket
from dataclasses import dataclass, field
from typing import Iterable, Protocol
from urllib.parse import urljoin, urlsplit

from django.conf import settings

MAX_REDIRECTS = 5
MAX_BODY_BYTES = 2 * 1024 * 1024


class TargetNotAllowed(Exception):
    """許可されていない宛先。"""


class HttpRetryable(Exception):
    """接続できなかった(要求は相手に届いていない)。再試行してよい。"""


class HttpUnknown(Exception):
    """要求を送った後に応答が得られなかった。相手側で処理されたか分からない。"""


@dataclass
class Response:
    status: int
    url: str
    headers: dict[str, str]  # キーは小文字
    text: str


AllowedDomains = list[tuple[str, bool]]  # (ドメイン, サブドメインも許可するか)


def host_allowed(host: str, allowed: AllowedDomains) -> bool:
    host = (host or "").lower().rstrip(".")
    for domain, include_sub in allowed:
        if host == domain or (include_sub and host.endswith("." + domain)):
            return True
    return False


def resolve_host(host: str) -> list[str]:
    return sorted({info[4][0] for info in socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)})


def check_url(url: str, allowed: AllowedDomains) -> None:
    parts = urlsplit(url)
    schemes = {"https", "http"} if settings.MAILTEST_ALLOW_HTTP else {"https"}
    if parts.scheme not in schemes:
        raise TargetNotAllowed(f"https 以外のURLにはアクセスしません: {parts.scheme}://{parts.hostname}")
    if parts.username or parts.password:
        raise TargetNotAllowed("ユーザー情報を含むURLにはアクセスしません")
    if not host_allowed(parts.hostname or "", allowed):
        raise TargetNotAllowed(f"許可されていないドメインです: {parts.hostname}")
    if settings.MAILTEST_CHECK_PUBLIC_IP:
        try:
            addresses = resolve_host(parts.hostname)
        except OSError as exc:
            raise HttpRetryable(f"名前解決に失敗しました: {parts.hostname}") from exc
        for addr in addresses:
            if not ipaddress.ip_address(addr).is_global:
                raise TargetNotAllowed(f"内部アドレスに解決されるためアクセスしません: {parts.hostname}")


def safe_label(url: str) -> str:
    """記録用の表示。クエリー(トークン等)は含めない。"""
    parts = urlsplit(url)
    return f"{parts.hostname}{parts.path}"[:200]


class Transport(Protocol):
    """1回分の HTTP 要求を送る(リダイレクトは追わない)。Cookie は Transport ごとに保持する。"""

    def send(self, method: str, url: str, *, data: dict | None, headers: dict[str, str]) -> Response: ...


class RequestsTransport:
    def __init__(self):
        import requests

        self._requests = requests
        self.session = requests.Session()
        self.session.headers["User-Agent"] = settings.MAILTEST_USER_AGENT
        self.session.trust_env = False  # 環境変数のプロキシ設定を使わない

    def send(self, method, url, *, data, headers):
        req = self._requests
        try:
            resp = self.session.request(
                method,
                url,
                data=data,
                headers=headers,
                allow_redirects=False,
                timeout=(10, settings.MAILTEST_HTTP_TIMEOUT),
                stream=True,
            )
        except (req.exceptions.ConnectTimeout, req.exceptions.SSLError, req.exceptions.InvalidURL) as exc:
            raise HttpRetryable(type(exc).__name__) from exc
        except req.exceptions.ReadTimeout as exc:
            raise HttpUnknown("応答待ちがタイムアウトしました") from exc
        except req.exceptions.ConnectionError as exc:
            # 接続段階か送信後かを区別できないため、結果不明として扱う
            raise HttpUnknown(f"接続エラー: {type(exc).__name__}") from exc
        try:
            body = resp.raw.read(MAX_BODY_BYTES + 1, decode_content=True)
        finally:
            resp.close()
        encoding = resp.encoding or resp.apparent_encoding or "utf-8"
        text = body[:MAX_BODY_BYTES].decode(encoding, errors="replace")
        return Response(status=resp.status_code, url=url, headers={k.lower(): v for k, v in resp.headers.items()}, text=text)


@dataclass
class HttpClient:
    """アカウント1件分のブラウザー相当。Cookie を保持し、リダイレクトを安全に追う。"""

    allowed: AllowedDomains
    transport: Transport = field(default_factory=RequestsTransport)

    def request(self, method: str, url: str, *, data: dict | None = None, referer: str | None = None) -> Response:
        headers = {"Referer": referer} if referer else {}
        for _ in range(MAX_REDIRECTS + 1):
            check_url(url, self.allowed)
            resp = self.transport.send(method, url, data=data, headers=headers)
            location = resp.headers.get("location")
            if resp.status in (301, 302, 303, 307, 308) and location:
                headers = {"Referer": url}
                url = urljoin(url, location)
                if resp.status in (301, 302, 303):
                    method, data = "GET", None
                continue
            return resp
        raise HttpUnknown("リダイレクトが多すぎます")

    def get(self, url: str, *, referer: str | None = None) -> Response:
        return self.request("GET", url, referer=referer)

    def post(self, url: str, data: dict, *, referer: str | None = None) -> Response:
        return self.request("POST", url, data=data, referer=referer)


def allowed_domains_from(rows: Iterable) -> AllowedDomains:
    return [(r.domain, r.include_subdomains) for r in rows]
