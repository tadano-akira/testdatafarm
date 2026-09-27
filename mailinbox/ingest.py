"""R2 → HDD → Mailpit の取り込み(仕様書第4.2節・第9節)。

1通ごとの流れ:
1. R2 の inbox/ を一覧し、未処理のオブジェクトを取得する。
2. 元メールを HDD に保存し、台帳(InboundMail)に登録する。
3. Mailpit へ投入し、Mailpit のメール ID を記録する。
4. 取り込みに成功したら R2 のオブジェクトを削除する。

途中で止まっても、再実行で続きから処理する。台帳は受信ID・R2キーで一意なので二重登録しない。
Mailpit への投入に失敗した場合は、間隔を空けて再試行する。上限に達したら「取り込み失敗」のまま残し、
R2 と HDD の元メールは消さない。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import logging
import os
from dataclasses import dataclass, field
from email import policy
from email.parser import BytesParser
from pathlib import Path

from django.conf import settings
from django.db import IntegrityError
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from logsvc import storage as logsvc_storage

from . import mailpit, runs
from .models import InboundMail, InboundMailStatus
from .r2 import InboxStore

logger = logging.getLogger("mailinbox")


@dataclass
class IngestResult:
    imported: int = 0
    failed: int = 0
    skipped: int = 0
    cleaned: int = 0
    errors: list[str] = field(default_factory=list)


def mail_root() -> Path:
    return Path(settings.MAIL_DATA_DIR)


def raw_path_for(rel: str) -> Path:
    root = mail_root().resolve()
    path = (root / rel).resolve()
    if root not in path.parents:
        raise ValueError(f"保存先がメール領域の外を指しています: {rel}")
    return path


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _headers(raw: bytes) -> dict[str, str]:
    try:
        msg = BytesParser(policy=policy.default).parsebytes(raw, headersonly=True)
        return {name: str(msg.get(name, "") or "")[:998] for name in ("Subject", "Message-ID", "From")}
    except Exception:  # 壊れたヘッダーでも取り込みは続ける
        logger.warning("header parse failed", exc_info=True)
        return {"Subject": "", "Message-ID": "", "From": ""}


def _backoff(attempts: int) -> dt.timedelta:
    return dt.timedelta(seconds=min(3600, 30 * 2 ** max(0, attempts - 1)))


def _register(store: InboxStore, key: str) -> InboundMail:
    """R2 から取得して HDD に保存し、台帳に登録する。"""
    obj = store.fetch(key)
    meta = obj.metadata
    receipt_id = meta.get("receipt_id") or Path(key).stem
    received_at = parse_datetime(meta.get("received_at", "")) or timezone.now()
    rel = f"raw/{received_at:%Y-%m-%d}/{receipt_id}.eml"
    _write_atomic(raw_path_for(rel), obj.body)
    headers = _headers(obj.body)
    try:
        return InboundMail.objects.create(
            receipt_id=receipt_id,
            r2_key=key,
            envelope_from=meta.get("envelope_from", "")[:320],
            envelope_to=(meta.get("envelope_to", "") or "").lower()[:320],
            received_at=received_at,
            size=len(obj.body),
            sha256=hashlib.sha256(obj.body).hexdigest(),
            message_id=headers["Message-ID"],
            subject=headers["Subject"],
            header_from=headers["From"],
            raw_path=rel,
        )
    except IntegrityError:
        # 別の取り込み処理が先に登録した
        return InboundMail.objects.get(r2_key=key)


def _link(mail: InboundMail) -> None:
    """宛先のアカウントに関連付ける。関連付けの失敗で取り込みは止めない。"""
    try:
        runs.link_mail(mail)
    except Exception:
        logger.exception("link to test account failed receipt=%s", mail.receipt_id)


def _import(mail: InboundMail, store: InboxStore, result: IngestResult) -> None:
    raw = raw_path_for(mail.raw_path).read_bytes()
    tags = [mail.account.run.run_id] if mail.account_id else []
    try:
        mailpit_id = mailpit.inject(
            raw, envelope_from=mail.envelope_from, envelope_to=mail.envelope_to, receipt_id=mail.receipt_id, tags=tags
        )
    except mailpit.MailpitError as exc:
        mail.attempts += 1
        mail.status = InboundMailStatus.FAILED
        mail.last_error = str(exc)[:500]
        mail.next_attempt_at = timezone.now() + _backoff(mail.attempts)
        mail.save(update_fields=["attempts", "status", "last_error", "next_attempt_at"])
        result.failed += 1
        result.errors.append(f"{mail.receipt_id}: {exc}")
        logger.warning("mailpit import failed receipt=%s attempts=%s: %s", mail.receipt_id, mail.attempts, exc)
        return
    mail.status = InboundMailStatus.IMPORTED
    mail.mailpit_id = mailpit_id
    mail.imported_at = timezone.now()
    mail.last_error = ""
    mail.save(update_fields=["status", "mailpit_id", "imported_at", "last_error"])
    result.imported += 1
    _delete_from_r2(mail, store, result)


def _delete_from_r2(mail: InboundMail, store: InboxStore, result: IngestResult) -> None:
    try:
        store.delete(mail.r2_key)
    except Exception as exc:  # 次回の一覧で再度削除する
        logger.warning("r2 delete failed key=%s: %s", mail.r2_key, exc)
        return
    InboundMail.objects.filter(pk=mail.pk).update(r2_deleted=True)
    result.cleaned += 1


def ingest_once(store: InboxStore, *, limit: int | None = None) -> IngestResult:
    # HDD が外れているときは書き込みを始めない(SSD 上のマウントポイントへ書かないため)
    logsvc_storage.check_marker()
    limit = limit or settings.MAIL_INGEST_BATCH
    now = timezone.now()
    result = IngestResult()

    for pending in store.list_pending(limit):
        mail = InboundMail.objects.filter(r2_key=pending.key).first()
        if mail is None:
            try:
                mail = _register(store, pending.key)
            except Exception as exc:
                result.errors.append(f"{pending.key}: {exc}")
                logger.exception("register failed key=%s", pending.key)
                continue
            _link(mail)
            mail = InboundMail.objects.select_related("account__run").get(pk=mail.pk)
        if mail.status == InboundMailStatus.IMPORTED:
            # 取り込み後の R2 削除だけが失敗していた
            _delete_from_r2(mail, store, result)
            continue
        if mail.status == InboundMailStatus.FAILED and (
            mail.attempts >= settings.MAIL_INGEST_MAX_ATTEMPTS or (mail.next_attempt_at and mail.next_attempt_at > now)
        ):
            result.skipped += 1
            continue
        _import(mail, store, result)
    return result


def retry_failed(receipt_ids: list[str] | None = None) -> int:
    """上限に達した取り込み失敗を、再試行の対象に戻す(管理者の操作用)。"""
    qs = InboundMail.objects.filter(status=InboundMailStatus.FAILED)
    if receipt_ids:
        qs = qs.filter(receipt_id__in=receipt_ids)
    return qs.update(attempts=0, next_attempt_at=None)
