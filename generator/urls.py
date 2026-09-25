"""base URL と相対パスの検証・結合(仕様書第6節)。

一般的なURL結合(urljoin)は相対パスによって base のパスを上書きすることがあるため使わない。
base のパスを末尾 "/" に正規化し、その配下へ相対パスを文字列として連結する。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

MAX_URL_LENGTH = 512
MAX_PATH_LENGTH = 512

_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*:")
# ASCII印字可能文字(空白を除く)。日本語等は%エンコードして入力してもらう。
_PRINTABLE_ASCII_RE = re.compile(r"^[\x21-\x7e]*$")


@dataclass(frozen=True)
class BaseUrl:
    normalized: str  # 例: https://test.com/api/v1/
    origin: str  # 例: https://test.com
    path: str  # 例: /api/v1/  (必ず "/" で始まり "/" で終わる)

    def build_path(self, relative_path: str) -> str:
        return self.path + relative_path

    def build_url(self, relative_path: str) -> str:
        return self.origin + self.path + relative_path


def _has_dot_segment(path: str) -> bool:
    return any(seg in (".", "..") for seg in path.split("/"))


def _decoded_variants(value: str) -> list[str]:
    """%エンコードを多重に解いた文字列も検査対象にする(最大3段)。"""
    variants = [value]
    current = value
    for _ in range(3):
        decoded = unquote(current)
        if decoded == current:
            break
        variants.append(decoded)
        current = decoded
    return variants


def parse_base_url(value: str) -> tuple[BaseUrl | None, list[str]]:
    errors: list[str] = []
    if not isinstance(value, str) or not value:
        return None, ["base URLを入力してください。"]
    if len(value) > MAX_URL_LENGTH:
        errors.append(f"base URLは{MAX_URL_LENGTH}文字以内で入力してください。")
    if not _PRINTABLE_ASCII_RE.match(value):
        errors.append("base URLに空白・制御文字・非ASCII文字は使えません。日本語等は%エンコードしてください。")
    if "\\" in value:
        errors.append("base URLにバックスラッシュは使えません。")
    if "?" in value or "#" in value:
        errors.append("base URLにクエリー(?)やフラグメント(#)は含められません。")
    if errors:
        return None, errors

    try:
        parts = urlsplit(value)
        port = parts.port  # 不正なポートは ValueError
    except ValueError:
        return None, ["base URLの形式が不正です。"]

    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        errors.append("base URLは http:// または https:// で始めてください。")
    if not parts.hostname:
        errors.append("base URLにホスト名が必要です。")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        errors.append("base URLにユーザー情報(user:pass@)は含められません。")

    path = parts.path or "/"
    for variant in _decoded_variants(path):
        if _has_dot_segment(variant):
            errors.append("base URLのパスに . や .. のセグメントは使えません。")
            break
        if "\\" in variant or any(ord(c) < 0x20 or ord(c) == 0x7F for c in variant):
            errors.append("base URLのパスに禁止文字がエンコードされています。")
            break
    if "//" in path:
        errors.append("base URLのパスに空のセグメント(//)は使えません。")
    if errors:
        return None, errors

    if not path.endswith("/"):
        path += "/"
    host = parts.hostname or ""
    if ":" in host:  # IPv6
        host = f"[{host}]"
    netloc = host + (f":{port}" if port is not None else "")
    origin = f"{scheme}://{netloc}"
    normalized = origin + path
    if len(normalized) > MAX_URL_LENGTH:
        return None, [f"正規化後のbase URLが{MAX_URL_LENGTH}文字を超えます。"]
    return BaseUrl(normalized=normalized, origin=origin, path=path), []


def validate_relative_path(value: str) -> list[str]:
    """エンドポイントの相対パスを検証する。空文字は base URL そのものとして許容する。"""
    if not isinstance(value, str):
        return ["相対パスは文字列で入力してください。"]
    if value == "":
        return []
    errors: list[str] = []
    if len(value) > MAX_PATH_LENGTH:
        errors.append(f"相対パスは{MAX_PATH_LENGTH}文字以内で入力してください。")
    if value.startswith("/"):
        errors.append("相対パスの先頭に / は付けないでください。")
    if not _PRINTABLE_ASCII_RE.match(value):
        errors.append("相対パスに空白・制御文字・非ASCII文字は使えません。日本語等は%エンコードしてください。")
    if _SCHEME_RE.match(value) or "//" in value:
        errors.append("相対パスにスキーム・ホスト・空のセグメント(//)は含められません。")
    for variant in _decoded_variants(value):
        if "\\" in variant:
            errors.append("相対パスにバックスラッシュは使えません。")
            break
        if "?" in variant or "#" in variant:
            errors.append("相対パスにクエリー(?)やフラグメント(#)は含められません。")
            break
        if any(ord(c) < 0x20 or ord(c) == 0x7F for c in variant):
            errors.append("相対パスに制御文字は使えません。")
            break
        if _has_dot_segment(variant):
            errors.append("相対パスに . や .. のセグメントは使えません。")
            break
    return errors
