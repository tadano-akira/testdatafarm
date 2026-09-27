"""テスト用メール受信(R2 → HDD → Mailpit の取り込み)のテスト。"""

from __future__ import annotations

import socketserver
import threading
from pathlib import Path

import pytest
from django.urls import reverse

from logsvc.storage import StorageUnavailable
from mailinbox import ingest, mailpit
from mailinbox.models import InboundMail, InboundMailStatus
from mailinbox.r2 import FetchedObject, PendingObject
from tests.test_web import make_user

pytestmark = pytest.mark.django_db

RAW = (
    b"From: Service <noreply@example.com>\r\n"
    b"To: <tdf-run1-000001@mopeo.org>\r\n"
    b"Subject: =?UTF-8?B?44GU55m76Yyy44Gu56K66KqN?=\r\n"
    b"Message-ID: <abc@example.com>\r\n"
    b"\r\n"
    b"https://service.example.com/verify?token=secret\r\n"
)


class FakeStore:
    """R2 の代わり。キー→(本文, メタデータ)。"""

    def __init__(self):
        self.objects: dict[str, tuple[bytes, dict]] = {}
        self.deleted: list[str] = []
        self.fail_delete = False

    def add(self, receipt_id: str, to: str = "tdf-run1-000001@mopeo.org", body: bytes = RAW) -> str:
        key = f"inbox/2026-09-27/{receipt_id}.eml"
        self.objects[key] = (
            body,
            {"receipt_id": receipt_id, "envelope_from": "bounce@example.com", "envelope_to": to, "received_at": "2026-09-27T08:40:08.685Z"},
        )
        return key

    def list_pending(self, limit):
        for key in list(self.objects)[:limit]:
            yield PendingObject(key=key, size=len(self.objects[key][0]))

    def fetch(self, key):
        body, meta = self.objects[key]
        return FetchedObject(key=key, body=body, metadata=meta)

    def delete(self, key):
        if self.fail_delete:
            raise RuntimeError("r2 unavailable")
        self.objects.pop(key, None)
        self.deleted.append(key)


@pytest.fixture
def mail_dir(tmp_path, settings):
    settings.MAIL_DATA_DIR = tmp_path / "mail"
    return settings.MAIL_DATA_DIR


@pytest.fixture
def injected(monkeypatch):
    calls = []

    def fake_inject(raw, *, envelope_from, envelope_to, receipt_id, tags=None):
        calls.append({"raw": raw, "from": envelope_from, "to": envelope_to, "receipt": receipt_id})
        return f"MP{len(calls)}"

    monkeypatch.setattr(mailpit, "inject", fake_inject)
    return calls


def test_ingest_stores_imports_and_deletes(mail_dir, injected):
    store = FakeStore()
    key = store.add("r1")
    result = ingest.ingest_once(store)
    assert (result.imported, result.cleaned, result.errors) == (1, 1, [])

    mail = InboundMail.objects.get(receipt_id="r1")
    assert mail.status == InboundMailStatus.IMPORTED and mail.mailpit_id == "MP1" and mail.r2_deleted
    assert mail.envelope_to == "tdf-run1-000001@mopeo.org" and mail.envelope_from == "bounce@example.com"
    assert mail.subject == "ご登録の確認" and mail.message_id == "<abc@example.com>"
    assert (Path(mail_dir) / mail.raw_path).read_bytes() == RAW  # 元メールはそのまま保存
    assert mail.sha256 and mail.size == len(RAW)
    assert store.deleted == [key] and injected[0]["to"] == "tdf-run1-000001@mopeo.org"

    # 2回目は何もしない(二重登録しない)
    assert ingest.ingest_once(store).imported == 0
    assert InboundMail.objects.count() == 1 and len(injected) == 1


def test_mailpit_failure_is_retried_with_backoff(mail_dir, monkeypatch, settings):
    store = FakeStore()
    store.add("r2")

    def boom(*a, **k):
        raise mailpit.MailpitError("connection refused")

    monkeypatch.setattr(mailpit, "inject", boom)
    result = ingest.ingest_once(store)
    mail = InboundMail.objects.get(receipt_id="r2")
    assert result.failed == 1 and mail.status == InboundMailStatus.FAILED and mail.attempts == 1
    assert store.objects  # 失敗中は R2 から消さない

    # 待機時間中は再試行しない
    assert ingest.ingest_once(store).skipped == 1

    # 待機時間が過ぎたら再試行して成功する
    InboundMail.objects.update(next_attempt_at=None)
    monkeypatch.setattr(mailpit, "inject", lambda *a, **k: "MPX")
    assert ingest.ingest_once(store).imported == 1
    assert InboundMail.objects.get().status == InboundMailStatus.IMPORTED and not store.objects


def test_attempt_limit_keeps_originals_and_can_be_reset(mail_dir, monkeypatch, settings):
    settings.MAIL_INGEST_MAX_ATTEMPTS = 2
    store = FakeStore()
    store.add("r3")
    monkeypatch.setattr(mailpit, "inject", lambda *a, **k: (_ for _ in ()).throw(mailpit.MailpitError("down")))
    for _ in range(3):
        ingest.ingest_once(store)
        InboundMail.objects.update(next_attempt_at=None)
    mail = InboundMail.objects.get()
    assert mail.attempts == 2 and store.objects and (Path(mail_dir) / mail.raw_path).exists()
    assert ingest.retry_failed() == 1 and InboundMail.objects.get().attempts == 0


def test_r2_delete_failure_is_cleaned_up_later(mail_dir, injected):
    store = FakeStore()
    store.add("r4")
    store.fail_delete = True
    ingest.ingest_once(store)
    assert not InboundMail.objects.get().r2_deleted and store.objects
    store.fail_delete = False
    result = ingest.ingest_once(store)
    assert result.cleaned == 1 and result.imported == 0 and len(injected) == 1  # Mailpit へは再投入しない
    assert InboundMail.objects.get().r2_deleted


def test_ingest_stops_when_hdd_marker_missing(mail_dir, tmp_path, settings, injected):
    settings.LOGSVC_STORAGE_MARKER_PATH = str(tmp_path / "missing-marker")
    store = FakeStore()
    store.add("r5")
    with pytest.raises(StorageUnavailable):
        ingest.ingest_once(store)
    assert not InboundMail.objects.exists() and not Path(mail_dir).exists()


def test_staff_check_for_mailpit(client):
    url = reverse("mailinbox:staff_check")
    assert client.get(url).status_code == 401
    client.force_login(make_user("plain@example.com"))
    assert client.get(url).status_code == 403
    staff = make_user("admin@example.com")
    staff.is_staff = True
    staff.save()
    client.force_login(staff)
    assert client.get(url).status_code == 204


# ---- Mailpit への SMTP 投入(実際に SMTP でやり取りする) ----


class _FakeMailpitHandler(socketserver.StreamRequestHandler):
    def handle(self):
        server = self.server
        self.wfile.write(b"220 fake mailpit\r\n")
        data_mode, lines = False, []
        while line := self.rfile.readline():
            if data_mode:
                if line == b".\r\n":
                    server.received.append(b"".join(lines))
                    self.wfile.write(b"250 2.0.0 Ok: queued as FAKE123abc\r\n")
                    data_mode, lines = False, []
                else:
                    lines.append(line)
                continue
            cmd = line.strip().upper()
            if cmd.startswith(b"EHLO"):
                self.wfile.write(b"250-fake\r\n250 8BITMIME\r\n")
            elif cmd.startswith(b"MAIL FROM"):
                server.envelope.append(line.strip())
                self.wfile.write(b"250 2.1.0 Ok\r\n")
            elif cmd.startswith(b"RCPT TO"):
                server.envelope.append(line.strip())
                self.wfile.write(b"250 2.1.5 Ok\r\n")
            elif cmd == b"DATA":
                data_mode = True
                self.wfile.write(b"354 go ahead\r\n")
            elif cmd == b"QUIT":
                self.wfile.write(b"221 bye\r\n")
                return
            else:
                self.wfile.write(b"250 Ok\r\n")


@pytest.fixture
def fake_mailpit(settings):
    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _FakeMailpitHandler)
    server.received, server.envelope = [], []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    settings.MAILPIT_SMTP_HOST, settings.MAILPIT_SMTP_PORT = server.server_address
    yield server
    server.shutdown()
    server.server_close()


def test_inject_returns_mailpit_id_and_adds_tracking_headers(fake_mailpit):
    mid = mailpit.inject(RAW, envelope_from="bounce@example.com", envelope_to="tdf-run1-000001@mopeo.org", receipt_id="r9", tags=["run1"])
    assert mid == "FAKE123abc"
    body = fake_mailpit.received[0]
    assert body.startswith(b"X-TDF-Receipt-Id: r9\r\nX-TDF-Envelope-To: tdf-run1-000001@mopeo.org\r\nX-Tags: run1\r\n")
    assert RAW.rstrip(b"\r\n") in body
    assert [e.upper() for e in fake_mailpit.envelope] == [b"MAIL FROM:<BOUNCE@EXAMPLE.COM>", b"RCPT TO:<TDF-RUN1-000001@MOPEO.ORG>"]


def test_inject_raises_when_unreachable(settings):
    settings.MAILPIT_SMTP_HOST, settings.MAILPIT_SMTP_PORT = "127.0.0.1", 1  # 接続できないポート
    with pytest.raises(mailpit.MailpitError):
        mailpit.inject(RAW, envelope_from="", envelope_to="tdf-x@mopeo.org", receipt_id="r10")
