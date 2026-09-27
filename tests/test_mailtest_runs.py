"""メールテストの実行台帳(段階3)のテスト。"""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import pytest
from django.urls import reverse
from django.utils import timezone

from mailinbox import ingest, mailpit, runs
from mailinbox.models import AccountStatus, InboundMail, RunStatus, TestAccount, TestRun
from tests.test_mailinbox import RAW, FakeStore
from tests.test_web import make_user

pytestmark = pytest.mark.django_db


@pytest.fixture
def mail_dir(tmp_path, settings):
    settings.MAIL_DATA_DIR = tmp_path / "mail"
    return settings.MAIL_DATA_DIR


@pytest.fixture
def injected(monkeypatch):
    calls = []

    def fake_inject(raw, *, envelope_from, envelope_to, receipt_id, tags=None):
        calls.append({"to": envelope_to, "tags": tags})
        return f"MP{len(calls)}"

    monkeypatch.setattr(mailpit, "inject", fake_inject)
    return calls


@pytest.fixture
def staff_client(client):
    user = make_user("admin@example.com")
    user.is_staff = True
    user.save()
    client.force_login(user)
    return client


# ---- アドレス生成 ----


def test_create_run_generates_unique_addresses():
    run = runs.create_run(count=1500, memo="初回")
    assert run.run_id.startswith("run") and run.status == RunStatus.DRAFT
    emails = list(run.accounts.values_list("email", flat=True))
    assert len(emails) == len(set(emails)) == 1500
    assert emails[0] == f"tdf-{run.run_id}-000001@mopeo.org" and emails[-1] == f"tdf-{run.run_id}-001500@mopeo.org"
    assert all(len(e.split("@")[0]) <= 64 for e in emails)  # ローカル部の上限
    assert set(run.accounts.values_list("status", flat=True)) == {AccountStatus.PENDING}


def test_run_ids_are_sequential_per_day():
    a, b = runs.create_run(count=1), runs.create_run(count=1)
    assert a.run_id[:-1] == b.run_id[:-1] and a.run_id[-1] == "a" and b.run_id[-1] == "b"


@pytest.mark.parametrize("count", [0, 10_001])
def test_count_limits(count):
    with pytest.raises(runs.RunError):
        runs.create_run(count=count)


# ---- 実行の操作 ----


def test_run_lifecycle():
    run = runs.create_run(count=3)
    runs.start_run(run)
    run.refresh_from_db()
    assert run.status == RunStatus.RUNNING and run.started_at
    assert set(run.accounts.values_list("status", flat=True)) == {AccountStatus.AWAITING_MAIL}
    with pytest.raises(runs.RunError):
        runs.start_run(run)  # 二重開始はできない
    runs.pause_run(run)
    runs.resume_run(run)
    runs.finish_run(run)
    run.refresh_from_db()
    assert run.status == RunStatus.FINISHED and run.finished_at
    with pytest.raises(runs.RunError):
        runs.resume_run(run)


# ---- 受信メールとの関連付け ----


def test_ingest_links_mail_to_account_and_tags_run(mail_dir, injected):
    run = runs.create_run(count=2)
    runs.start_run(run)
    store = FakeStore()
    store.add("m1", to=f"tdf-{run.run_id}-000002@mopeo.org")
    store.add("m2", to="tdf-someone-else-000001@mopeo.org")
    ingest.ingest_once(store)

    account = TestAccount.objects.get(run=run, seq=2)
    assert account.status == AccountStatus.MAIL_RECEIVED and account.mail_received_at
    assert InboundMail.objects.get(receipt_id="m1").account == account
    assert InboundMail.objects.get(receipt_id="m2").account is None  # どの実行にも属さない
    assert injected[0]["tags"] == [run.run_id] and injected[1]["tags"] == []
    assert TestAccount.objects.get(run=run, seq=1).status == AccountStatus.AWAITING_MAIL


def test_later_mail_does_not_roll_back_status(mail_dir, injected):
    run = runs.create_run(count=1)
    runs.start_run(run)
    account = run.accounts.get()
    TestAccount.objects.filter(pk=account.pk).update(status=AccountStatus.VERIFIED, verified_at=timezone.now())
    store = FakeStore()
    store.add("late", to=account.email)
    ingest.ingest_once(store)
    account.refresh_from_db()
    assert account.status == AccountStatus.VERIFIED and account.mail_received_at  # 初回受信時刻だけ記録


def test_timeouts_and_late_arrival(mail_dir, injected):
    run = runs.create_run(count=2, mail_timeout_minutes=30)
    runs.start_run(run)
    run.accounts.update(registered_at=timezone.now() - dt.timedelta(minutes=31))
    assert runs.mark_timeouts() == 2
    acc = run.accounts.get(seq=1)
    assert acc.status == AccountStatus.NEEDS_REVIEW and acc.last_error == runs.TIMEOUT_ERROR

    # 期限切れの後に届いたら受信済みに戻す
    store = FakeStore()
    store.add("late", to=acc.email)
    ingest.ingest_once(store)
    acc.refresh_from_db()
    assert acc.status == AccountStatus.MAIL_RECEIVED and acc.last_error == ""


def test_paused_run_is_not_timed_out():
    run = runs.create_run(count=1, mail_timeout_minutes=1)
    runs.start_run(run)
    runs.pause_run(run)
    run.accounts.update(registered_at=timezone.now() - dt.timedelta(hours=1))
    assert runs.mark_timeouts() == 0


# ---- 出力 ----


def test_csv_and_address_list(mail_dir, injected):
    run = runs.create_run(count=2)
    runs.start_run(run)
    store = FakeStore()
    store.add("m1", to=f"tdf-{run.run_id}-000001@mopeo.org")
    ingest.ingest_once(store)
    body = "".join(runs.iter_csv(run))
    lines = body.strip().split("\n")
    assert lines[0].split(",") == runs.CSV_HEADER and len(lines) == 3
    assert "メール受信済み" in lines[1] and "メール待ち" in lines[2]
    assert "token" not in body and "https://" not in body  # 認証URL・トークンは出さない
    assert list(runs.iter_addresses(run)) == [f"tdf-{run.run_id}-000001@mopeo.org\n", f"tdf-{run.run_id}-000002@mopeo.org\n"]


# ---- 削除 ----


def test_delete_run_removes_mails_everywhere(mail_dir, injected, monkeypatch):
    deleted_ids = []
    monkeypatch.setattr(mailpit, "delete_messages", lambda ids: deleted_ids.extend(ids))
    run = runs.create_run(count=1)
    runs.start_run(run)
    store = FakeStore()
    store.add("m1", to=f"tdf-{run.run_id}-000001@mopeo.org")
    ingest.ingest_once(store)
    raw = Path(mail_dir) / InboundMail.objects.get().raw_path
    assert raw.exists()

    with pytest.raises(runs.RunError):
        runs.delete_run(run)  # 実行中は削除できない
    runs.finish_run(run)
    result = runs.delete_run(TestRun.objects.get(pk=run.pk))
    assert result == {"mails": 1, "files": 1, "mailpit": 1} and deleted_ids == ["MP1"]
    assert not raw.exists() and not TestRun.objects.exists() and not InboundMail.objects.exists()


def test_delete_stops_when_mailpit_fails(mail_dir, injected, monkeypatch):
    def boom(ids):
        raise mailpit.MailpitError("down")

    monkeypatch.setattr(mailpit, "delete_messages", boom)
    run = runs.create_run(count=1)
    runs.start_run(run)
    store = FakeStore()
    store.add("m1", to=f"tdf-{run.run_id}-000001@mopeo.org")
    ingest.ingest_once(store)
    runs.finish_run(run)
    with pytest.raises(mailpit.MailpitError):
        runs.delete_run(TestRun.objects.get(pk=run.pk))
    assert TestRun.objects.exists() and InboundMail.objects.exists()  # 台帳は残す


# ---- 画面 ----


def test_pages_are_staff_only(client):
    url = reverse("mailinbox:run_list")
    assert client.get(url).status_code == 302
    client.force_login(make_user("plain@example.com"))
    assert client.get(url).status_code == 302  # 管理者以外はログインへ


def test_run_pages_flow(staff_client):
    assert staff_client.get(reverse("mailinbox:run_list")).status_code == 200
    resp = staff_client.get(reverse("mailinbox:run_new"))
    assert resp.status_code == 200 and "@mopeo.org" in resp.content.decode()

    resp = staff_client.post(reverse("mailinbox:run_new"), {"count": 250, "mail_timeout_minutes": 60, "memo": "画面から", "mode": "receive_only"})
    run = TestRun.objects.get()
    assert resp.status_code == 302 and resp["Location"] == reverse("mailinbox:run_detail", args=[run.run_id])

    detail = staff_client.get(reverse("mailinbox:run_detail", args=[run.run_id]))
    html = detail.content.decode()
    assert detail.status_code == 200 and "tdf-" in html and "1 / 3ページ" in html

    staff_client.post(reverse("mailinbox:run_action", args=[run.run_id, "start"]))
    assert TestRun.objects.get().status == RunStatus.RUNNING
    filtered = staff_client.get(reverse("mailinbox:run_detail", args=[run.run_id]), {"status": "awaiting_mail"})
    assert filtered.status_code == 200

    csv_resp = staff_client.get(reverse("mailinbox:run_csv", args=[run.run_id]))
    assert csv_resp.status_code == 200 and b"".join(csv_resp.streaming_content).decode().count("\n") == 251
    txt = staff_client.get(reverse("mailinbox:run_addresses", args=[run.run_id]))
    assert b"".join(txt.streaming_content).decode().count("@mopeo.org") == 250

    assert staff_client.post(reverse("mailinbox:run_action", args=[run.run_id, "bogus"])).status_code == 404
    assert staff_client.post(reverse("mailinbox:run_action", args=[run.run_id, "delete"])).status_code == 302
    assert TestRun.objects.exists()  # 実行中は削除されない
