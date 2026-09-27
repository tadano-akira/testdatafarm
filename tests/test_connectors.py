"""コネクター(段階4)のテスト。サンプル対象サービスに対して登録〜認証完了まで通しで確認する。"""

from __future__ import annotations

from concurrent.futures import Future
from urllib.parse import urlsplit

import pytest
from django.core import mail
from django.test import Client
from django.urls import reverse

from mailinbox import ingest, mailpit, net, runs
from mailinbox.connectors.base import FAILED, OK, RETRY, extract_urls, judge
from mailinbox.models import AccountEvent, AccountStatus, AllowedTargetDomain, RunStatus, TestAccount
from mailinbox.net import HttpClient, HttpUnknown, Response, TargetNotAllowed
from mailinbox.runner import UNKNOWN_ON_RESTART, Runner
from sampletarget.models import SampleSignup
from tests.test_mailinbox import FakeStore
from tests.test_web import make_user

pytestmark = pytest.mark.django_db

BASE = "https://farm.example.org"


class InlineExecutor:
    """テスト用:ワーカースレッドを使わず、その場で実行する。"""

    def submit(self, fn, *args):
        fut = Future()
        try:
            fut.set_result(fn(*args))
        except Exception as exc:  # pragma: no cover
            fut.set_exception(exc)
        return fut

    def shutdown(self, wait=True):
        pass


class DjangoTransport:
    """テスト用:HTTP 要求を Django のテストクライアントへ渡す。Cookie はインスタンスごとに保持する。"""

    def __init__(self):
        self.client = Client(enforce_csrf_checks=True)

    def send(self, method, url, *, data, headers):
        parts = urlsplit(url)
        path = parts.path + (f"?{parts.query}" if parts.query else "")
        extra = {"HTTP_HOST": parts.hostname}
        if headers.get("Referer"):
            extra["HTTP_REFERER"] = headers["Referer"]
        if method == "POST":
            resp = self.client.post(path, data or {}, secure=True, **extra)
        else:
            resp = self.client.get(path, secure=True, **extra)
        return Response(resp.status_code, url, {k.lower(): v for k, v in resp.items()}, resp.content.decode())


class ScriptedTransport:
    """テスト用:決められた応答を順に返す。"""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def send(self, method, url, *, data, headers):
        self.calls.append((method, url))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


@pytest.fixture
def target(settings):
    settings.PUBLIC_BASE_URL = BASE
    settings.MAILTEST_CHECK_PUBLIC_IP = False
    settings.ALLOWED_HOSTS = ["farm.example.org", "testserver"]
    AllowedTargetDomain.objects.create(domain="farm.example.org")
    return {
        "signup_url": f"{BASE}/sample-target/signup/",
        "email_field": "",
        "register_success_text": "確認メールを送信しました",
        "sender_contains": settings.DEFAULT_FROM_EMAIL,
        "subject_contains": "ご登録の確認",
        "verify_url_prefix": f"{BASE}/sample-target/verify/",
        "verify_success_text": "登録が完了しました",
    }


@pytest.fixture
def mail_dir(tmp_path, settings):
    settings.MAIL_DATA_DIR = tmp_path / "mail"


@pytest.fixture
def no_mailpit(monkeypatch):
    monkeypatch.setattr(mailpit, "inject", lambda raw, **kw: "MP")


def deliver_outbox_to_ingest() -> None:
    """locmem に溜まった送信メールを、Cloudflare→R2 経由で届いたものとして取り込む。"""
    store = FakeStore()
    for i, m in enumerate(mail.outbox):
        key = store.add(f"out{i}-{m.to[0]}", to=m.to[0], body=m.message().as_bytes())
        store.objects[key][1]["envelope_from"] = "bounce@mail.example.net"
    mail.outbox.clear()
    ingest.ingest_once(store)


def make_runner(transport=DjangoTransport):
    return Runner(transport_factory=transport, executor=InlineExecutor())


# ---- 登録から認証完了まで(サンプル対象サービス) ----


def test_end_to_end_with_sample_target(target, mail_dir, no_mailpit):
    run = runs.create_run(
        count=3, connector="email_form", connector_config=target, register_rate=100, register_concurrency=3, verify_concurrency=3
    )
    runs.start_run(run)
    assert set(run.accounts.values_list("status", flat=True)) == {AccountStatus.PENDING}

    runner = make_runner()
    runner.tick()  # 登録を実行
    runner._collect(wait=True)
    assert set(run.accounts.values_list("status", flat=True)) == {AccountStatus.AWAITING_MAIL}
    assert SampleSignup.objects.count() == 3 and len(mail.outbox) == 3
    assert all(e.ok for e in AccountEvent.objects.filter(kind="register"))

    deliver_outbox_to_ingest()
    assert set(run.accounts.values_list("status", flat=True)) == {AccountStatus.MAIL_RECEIVED}

    runner.tick()  # 認証を実行
    runner._collect(wait=True)
    assert set(run.accounts.values_list("status", flat=True)) == {AccountStatus.VERIFIED}
    assert SampleSignup.objects.filter(verified_at__isnull=False).count() == 3
    # 記録には URL のクエリー(トークン)を含めない
    assert not any("token=" in e.detail for e in AccountEvent.objects.all())
    csv_text = "".join(runs.iter_csv(run))
    assert csv_text.count("認証完了") == 3 and "token" not in csv_text


def test_rate_limit_and_concurrency(target, mail_dir):
    run = runs.create_run(count=5, connector="email_form", connector_config=target, register_rate=1, register_concurrency=2)
    runs.start_run(run)
    runner = make_runner()
    runner.tick()
    runner._collect(wait=True)
    # 最初の1回は1件だけ(1件/秒の速度制御)
    assert run.accounts.exclude(status=AccountStatus.PENDING).count() == 1


def test_paused_run_starts_nothing(target):
    run = runs.create_run(count=2, connector="email_form", connector_config=target, register_rate=100)
    runs.start_run(run)
    runs.pause_run(run)
    make_runner().tick()
    assert set(run.accounts.values_list("status", flat=True)) == {AccountStatus.PENDING}


# ---- 失敗・再試行・結果不明 ----


def _one_account_run(target, **kw):
    run = runs.create_run(count=1, connector="email_form", connector_config=target, register_rate=100, **kw)
    runs.start_run(run)
    return run


SIGNUP_PAGE = Response(200, f"{BASE}/sample-target/signup/", {}, '<form method="post"><input type="email" name="email"></form>')


def test_temporary_error_is_retried_then_needs_review(target):
    run = _one_account_run(target, max_attempts=2)
    transport = ScriptedTransport(
        [SIGNUP_PAGE, Response(503, "x", {"retry-after": "0"}, "busy"), SIGNUP_PAGE, Response(429, "x", {}, "slow down")]
    )
    runner = make_runner(lambda: transport)
    runner.tick()
    acc = run.accounts.get()
    assert acc.status == AccountStatus.RETRY_WAIT and acc.next_attempt_at is not None
    runner.tick()  # retry-after 0 秒なのですぐ再試行、上限に達する
    acc.refresh_from_db()
    assert acc.status == AccountStatus.NEEDS_REVIEW and acc.attempts == 2 and "429" in acc.last_error


def test_unknown_result_is_not_retried(target):
    run = _one_account_run(target, max_attempts=5)
    transport = ScriptedTransport([SIGNUP_PAGE, HttpUnknown("応答待ちがタイムアウトしました")])
    make_runner(lambda: transport).tick()
    acc = run.accounts.get()
    assert acc.status == AccountStatus.NEEDS_REVIEW and acc.attempts == 1 and "結果不明" in acc.last_error


def test_redirect_to_other_domain_is_blocked(target):
    run = _one_account_run(target)
    transport = ScriptedTransport([Response(302, "x", {"location": "https://evil.example.com/steal"}, "")])
    make_runner(lambda: transport).tick()
    acc = run.accounts.get()
    assert acc.status == AccountStatus.NEEDS_REVIEW and "許可されていないドメイン" in acc.last_error
    assert transport.calls == [("GET", target["signup_url"])]  # 外部へは送っていない


def test_recover_marks_inflight_accounts(target):
    run = _one_account_run(target)
    TestAccount.objects.update(status=AccountStatus.REGISTERING)
    assert Runner(executor=InlineExecutor()).recover() == 1
    acc = run.accounts.get()
    assert acc.status == AccountStatus.NEEDS_REVIEW and acc.last_error == UNKNOWN_ON_RESTART


def test_register_response_after_mail_keeps_mail_received(target):
    from mailinbox.connectors.base import StepResult
    from mailinbox.runner import _Task

    run = _one_account_run(target)
    acc = run.accounts.get()
    TestAccount.objects.filter(pk=acc.pk).update(status=AccountStatus.MAIL_RECEIVED)
    runner = make_runner()
    runner._apply_register(_Task("register", acc.pk, run.pk, Future()), StepResult(OK))
    acc.refresh_from_db()
    assert acc.status == AccountStatus.MAIL_RECEIVED and acc.registered_at is not None


def test_non_target_mail_does_not_advance(target, mail_dir, no_mailpit):
    run = _one_account_run(target)
    TestAccount.objects.update(status=AccountStatus.AWAITING_MAIL)
    store = FakeStore()
    store.add("ad", to=run.accounts.get().email)  # 送信元・件名が認証メールと違う
    ingest.ingest_once(store)
    acc = run.accounts.get()
    assert acc.status == AccountStatus.AWAITING_MAIL and acc.mails.count() == 1


# ---- 許可制・安全装置 ----


def test_create_and_start_require_allowed_domain(target):
    bad = dict(target, signup_url="https://unknown.example.com/signup")
    with pytest.raises(runs.RunError):
        runs.create_run(count=1, connector="email_form", connector_config=bad)
    run = runs.create_run(count=1, connector="email_form", connector_config=target)
    AllowedTargetDomain.objects.all().delete()
    with pytest.raises(runs.RunError):
        runs.start_run(run)
    run.refresh_from_db()
    assert run.status == RunStatus.DRAFT


def test_check_url_rules(settings, monkeypatch):
    allowed = [("service.example.com", False), ("example.net", True)]
    settings.MAILTEST_CHECK_PUBLIC_IP = True
    monkeypatch.setattr(net, "resolve_host", lambda host: ["93.184.216.34"])
    net.check_url("https://service.example.com/a", allowed)
    net.check_url("https://a.b.example.net/a", allowed)
    for bad in ("http://service.example.com/", "https://other.example.com/", "https://sub.service.example.com/", "https://u:p@service.example.com/"):
        with pytest.raises(TargetNotAllowed):
            net.check_url(bad, allowed)
    for private in ("10.0.0.5", "127.0.0.1", "192.168.1.10", "169.254.1.1", "172.23.0.3"):
        monkeypatch.setattr(net, "resolve_host", lambda host, ip=private: [ip])
        with pytest.raises(TargetNotAllowed):
            net.check_url("https://service.example.com/", allowed)


def test_judge_rules():
    assert judge(Response(429, "u", {"retry-after": "12"}, ""), "", "x").retry_after == 12
    assert judge(Response(503, "u", {}, ""), "", "x").outcome == RETRY
    assert judge(Response(404, "u", {}, ""), "", "x").outcome == FAILED
    assert judge(Response(200, "u", {}, "エラーが発生しました"), "完了しました", "x").outcome == FAILED
    assert judge(Response(200, "u", {}, "登録が完了しました"), "完了しました", "x").outcome == OK


def test_extract_urls_from_text_and_html():
    raw = (
        b"From: a@example.com\r\nTo: b@mopeo.org\r\nSubject: s\r\nMIME-Version: 1.0\r\n"
        b'Content-Type: multipart/alternative; boundary="X"\r\n\r\n'
        b"--X\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nprivacy https://svc.example.com/privacy.\r\n"
        b"--X\r\nContent-Type: text/html; charset=utf-8\r\n\r\n"
        b'<a href="https://svc.example.com/verify?token=abc&amp;u=1">verify</a>\r\n--X--\r\n'
    )
    urls = extract_urls(raw)
    assert urls == ["https://svc.example.com/privacy", "https://svc.example.com/verify?token=abc&u=1"]


# ---- サンプル対象サービス ----


def test_sample_target_rejects_other_addresses_and_limits(client, settings):
    url = reverse("sampletarget:signup")
    assert client.get(url).status_code == 200
    assert client.post(url, {"email": "someone@gmail.com"}).status_code == 400
    assert client.post(url, {"email": "user@mopeo.org"}).status_code == 400  # tdf- 以外
    assert len(mail.outbox) == 0
    settings.SAMPLE_TARGET_DAILY_LIMIT = 1
    assert client.post(url, {"email": "tdf-x-000001@mopeo.org"}).status_code == 200
    assert client.post(url, {"email": "tdf-x-000002@mopeo.org"}).status_code == 429
    assert len(mail.outbox) == 1


def test_sample_target_verify_once(client, settings):
    settings.PUBLIC_BASE_URL = BASE
    client.post(reverse("sampletarget:signup"), {"email": "tdf-x-000001@mopeo.org"})
    verify_url = next(u for u in extract_urls(mail.outbox[0].message().as_bytes()) if "/verify/" in u)
    path = urlsplit(verify_url).path + "?" + urlsplit(verify_url).query
    assert "登録が完了しました" in client.get(path).content.decode()
    assert client.get(path).status_code == 400


# ---- 画面 ----


def test_run_new_with_connector(client, target):
    admin = make_user("admin@example.com")
    admin.is_staff = True
    admin.save()
    client.force_login(admin)
    data = {"count": 2, "mail_timeout_minutes": 30, "memo": "", "mode": "connector", "connector": "email_form",
            "register_rate": 0.5, "register_concurrency": 1, "verify_concurrency": 1, "max_attempts": 2}
    data.update({f"email_form-{k}": v for k, v in target.items()})
    resp = client.post(reverse("mailinbox:run_new"), data)
    assert resp.status_code == 302, resp.content.decode()[:500]
    run = runs.TestRun.objects.get()
    assert run.connector == "email_form" and run.connector_config["signup_url"] == target["signup_url"] and run.register_rate == 0.5
    html = client.get(reverse("mailinbox:run_detail", args=[run.run_id])).content.decode()
    assert "メールアドレスのみのフォーム" in html
    assert client.get(reverse("mailinbox:account_detail", args=[run.run_id, 1])).status_code == 200

    data["email_form-signup_url"] = "https://not-allowed.example.com/signup"
    resp = client.post(reverse("mailinbox:run_new"), data)
    assert resp.status_code == 200 and "許可ドメインに登録されていない" in resp.content.decode()
