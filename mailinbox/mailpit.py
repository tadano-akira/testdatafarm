"""Mailpit への投入。内部ネットワークの SMTP で元メールをそのまま渡す。

Mailpit は SMTP の DATA 応答で、登録したメールの ID を返す("250 2.0.0 Ok: queued as <ID>")。
これを実行台帳に記録し、画面からの参照に使う。
"""

from __future__ import annotations

import json
import re
import smtplib
import urllib.error
import urllib.request

from django.conf import settings

_QUEUED_RE = re.compile(rb"queued as (\S+)")


class MailpitError(RuntimeError):
    pass


def _header_line(name: str, value: str) -> bytes:
    safe = re.sub(r"[\r\n]", " ", value)
    return f"{name}: {safe}\r\n".encode("utf-8")


def inject(raw: bytes, *, envelope_from: str, envelope_to: str, receipt_id: str, tags: list[str] | None = None) -> str:
    """元メールの先頭に追跡用ヘッダーを付けて Mailpit へ投入し、Mailpit のメール ID を返す。

    保存している元メール(HDD)は変更しない。追加するヘッダー:
    - X-TDF-Receipt-Id: 受信ID(台帳と Mailpit を対応付ける)
    - X-TDF-Envelope-To: 実際の宛先(To ヘッダーと異なる場合がある)
    - X-Tags: Mailpit のタグ(実行IDなど。絞り込みに使う)
    """
    extra = _header_line("X-TDF-Receipt-Id", receipt_id) + _header_line("X-TDF-Envelope-To", envelope_to)
    if tags:
        extra += _header_line("X-Tags", ",".join(tags))
    try:
        with smtplib.SMTP(settings.MAILPIT_SMTP_HOST, settings.MAILPIT_SMTP_PORT, timeout=30) as smtp:
            smtp.ehlo()
            code, resp = smtp.mail(envelope_from or "")
            if code != 250:
                raise MailpitError(f"MAIL FROM rejected: {code} {resp!r}")
            code, resp = smtp.rcpt(envelope_to)
            if code not in (250, 251):
                raise MailpitError(f"RCPT TO rejected: {code} {resp!r}")
            code, resp = smtp.data(extra + raw)
    except (OSError, smtplib.SMTPException) as exc:
        raise MailpitError(f"SMTP error: {exc}") from exc
    if code != 250:
        raise MailpitError(f"DATA rejected: {code} {resp!r}")
    match = _QUEUED_RE.search(resp)
    if not match:
        raise MailpitError(f"Mailpit ID not found in response: {resp!r}")
    return match.group(1).decode()


def delete_messages(ids: list[str]) -> None:
    """Mailpit からメールを削除する(API: DELETE /api/v1/messages)。"""
    for start in range(0, len(ids), 500):
        body = json.dumps({"IDs": ids[start : start + 500]}).encode()
        req = urllib.request.Request(
            f"{settings.MAILPIT_API_URL.rstrip('/')}/api/v1/messages",
            data=body,
            method="DELETE",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 (内部ネットワークのみ)
                resp.read()
        except (urllib.error.URLError, TimeoutError) as exc:
            raise MailpitError(f"Mailpit API error: {exc}") from exc


def search_url(run_id: str) -> str:
    """画面から、実行IDのタグで絞り込んだ Mailpit の一覧を開く URL。"""
    return f"/mailpit/search?q=tag%3A{run_id}"


def view_url(mailpit_id: str) -> str:
    return f"/mailpit/view/{mailpit_id}"
