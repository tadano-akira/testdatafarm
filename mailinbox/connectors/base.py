"""コネクターの共通部分。

コネクターは対象サービスごとの「登録」「認証メールの判定・URL抽出」「認証」を受け持つ。
新しい種類(追加入力あり、CAPTCHA回避手段あり等)は Connector を継承して registry に登録する。

ワーカースレッドから register / verify が呼ばれるため、これらの中では DB に触れない。
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from email import policy
from email.parser import BytesParser
from typing import ClassVar

from django import forms

from ..net import HttpClient, Response

OK, FAILED, RETRY, UNKNOWN = "ok", "failed", "retry", "unknown"
RETRYABLE_STATUSES = {408, 425, 429, 500, 502, 503, 504}


@dataclass(frozen=True)
class StepResult:
    outcome: str  # ok / failed / retry / unknown
    http_status: int | None = None
    detail: str = ""
    retry_after: float | None = None
    target_account_id: str = ""


def retry_after_seconds(resp: Response) -> float | None:
    value = resp.headers.get("retry-after", "")
    try:
        return max(0.0, min(3600.0, float(value)))
    except ValueError:
        return None


def page_hint(text: str, limit: int = 80) -> str:
    """失敗時の記録用に、相手の画面の見出し・文言を短く取り出す(原因の手がかりにする)。"""
    parts = []
    for tag in ("title", "h1", "h2"):
        m = re.search(rf"<{tag}[^>]*>(.*?)</{tag}>", text, flags=re.I | re.S)
        if m:
            value = html.unescape(re.sub(r"<[^>]+>|\s+", " ", m.group(1))).strip()
            if value and value not in parts:
                parts.append(value)
    if not parts:
        body = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", text, flags=re.I | re.S)
        parts.append(html.unescape(re.sub(r"<[^>]+>|\s+", " ", body)).strip())
    m = re.search(r"<p[^>]*>(.*?)</p>", text, flags=re.I | re.S)
    if m:
        value = html.unescape(re.sub(r"<[^>]+>|\s+", " ", m.group(1))).strip()
        if value and value not in parts:
            parts.append(value)
    return " / ".join(p for p in parts if p)[:limit]


def judge(resp: Response, success_text: str, step: str) -> StepResult:
    """HTTP 200 だけで成功としない。成功条件の文言が指定されていれば、その有無で判定する。"""
    hint = page_hint(resp.text)
    suffix = f"「{hint}」" if hint else ""
    if resp.status in RETRYABLE_STATUSES:
        return StepResult(RETRY, resp.status, f"{step}: 一時的なエラー(HTTP {resp.status}){suffix}", retry_after_seconds(resp))
    if resp.status >= 400:
        return StepResult(FAILED, resp.status, f"{step}: HTTP {resp.status}{suffix}")
    if success_text and success_text not in resp.text:
        return StepResult(FAILED, resp.status, f"{step}: 成功条件の文言が見つかりません{suffix}")
    return StepResult(OK, resp.status, f"{step}: 成功")


_URL_RE = re.compile(r"https?://[^\s<>\"'()]+")


def extract_urls(raw: bytes) -> list[str]:
    """メール本文(テキスト・HTML)に含まれる URL を出現順に返す。"""
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    urls: list[str] = []
    for part in msg.walk():
        if part.is_multipart() or part.get_content_maintype() != "text":
            continue
        try:
            body = part.get_content()
        except (LookupError, UnicodeDecodeError):
            body = part.get_payload(decode=True).decode("utf-8", errors="replace")
        if part.get_content_subtype() == "html":
            urls += [html.unescape(m) for m in re.findall(r"""href\s*=\s*["']([^"']+)["']""", body, flags=re.I)]
            body = html.unescape(re.sub(r"<[^>]+>", " ", body))
        urls += [u.rstrip(".,;:!?)]}>") for u in _URL_RE.findall(body)]
    seen, ordered = set(), []
    for u in urls:
        if u not in seen:
            seen.add(u)
            ordered.append(u)
    return ordered


class Connector:
    key: ClassVar[str]
    label: ClassVar[str]
    description: ClassVar[str] = ""
    config_form_class: ClassVar[type[forms.Form]]

    def __init__(self, config: dict):
        self.config = config

    # ---- 設定 ----
    def target_urls(self) -> list[str]:
        """アクセスする可能性のある URL(許可ドメインの確認に使う)。"""
        raise NotImplementedError

    def summary(self) -> list[tuple[str, str]]:
        """画面に表示する設定の要約(秘密情報を含めない)。"""
        return []

    # ---- メール ----
    def is_target_mail(self, *, envelope_from: str, header_from: str, subject: str) -> bool:
        raise NotImplementedError

    def find_verification_url(self, raw: bytes) -> str | None:
        raise NotImplementedError

    # ---- 対象サービスへのアクセス(ワーカースレッド) ----
    #: True なら、実行の作成時にアカウントごとの登録データ(profile)を生成する
    needs_profile: ClassVar[bool] = False

    def profile_spec(self, count: int, reference_date):
        """needs_profile のコネクターが、登録データの生成条件(testdata.users.UserSpec)を返す。"""
        raise NotImplementedError

    def register(self, account: dict, client: HttpClient) -> StepResult:
        """account = {"email": ..., "profile": {...}}"""
        raise NotImplementedError

    def verify(self, url: str, client: HttpClient) -> StepResult:
        raise NotImplementedError
