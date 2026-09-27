"""ログイン(メールマジックリンク・Google OAuth)のテスト。"""

from __future__ import annotations

import datetime as dt
import re
from urllib.parse import parse_qs, urlparse

import pytest
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from accounts import oauth
from accounts.models import AuthLog, MagicLinkToken, UserAuth
from tests.test_web import make_user

pytestmark = pytest.mark.django_db

User = get_user_model()


def request_link(client, email="new@example.com", **extra):
    return client.post(reverse("accounts:magic_link_request"), {"email": email}, **extra)


def link_token(message) -> str:
    url = re.search(r"https?://\S+", message.body).group(0)
    assert urlparse(url).path == reverse("accounts:magic_link")
    return parse_qs(urlparse(url).query)["token"][0]


def consume(client, token):
    return client.post(reverse("accounts:magic_link"), {"token": token})


# ---- マジックリンク ----


def test_login_page(client):
    resp = client.get(reverse("accounts:login"))
    assert resp.status_code == 200
    html = resp.content.decode()
    assert "ログインリンクを送信" in html
    assert "Googleでログイン" not in html  # 未設定なら表示しない


def test_magic_link_creates_user_and_logs_in(client, settings):
    settings.PUBLIC_BASE_URL = "https://farm.example.org"
    resp = request_link(client, " New@Example.com ")
    assert resp.status_code == 200 and "メールを確認してください" in resp.content.decode()
    assert len(mail.outbox) == 1 and mail.outbox[0].to == ["new@example.com"]
    assert mail.outbox[0].body.count("https://farm.example.org/auth/magic/?token=") == 1
    token = link_token(mail.outbox[0])
    assert not User.objects.filter(email="new@example.com").exists()  # 送信時点では作らない

    # GET ではトークンを消費しない(メールのリンク先読み対策)
    resp = client.get(reverse("accounts:magic_link"), {"token": token})
    assert resp.status_code == 200 and 'name="token"' in resp.content.decode()
    assert MagicLinkToken.objects.get().consumed_at is None

    resp = consume(client, token)
    assert resp.status_code == 302 and resp["Location"] == reverse("logsvc:mypage")
    user = User.objects.get(email="new@example.com")
    assert user.username == "new@example.com" and not user.has_usable_password()
    assert UserAuth.objects.get(user=user).email_verified_at is not None
    assert client.get(reverse("logsvc:mypage")).status_code == 200
    assert AuthLog.objects.filter(event="login_success", user=user, method="magic_link").exists()


def test_magic_link_is_single_use_and_expires(client):
    request_link(client)
    token = link_token(mail.outbox[0])
    assert consume(client, token).status_code == 302
    client.logout()
    resp = consume(client, token)
    assert resp.status_code == 400 and "無効" in resp.content.decode()

    MagicLinkToken.objects.all().delete()
    _, raw = MagicLinkToken.issue(email="late@example.com", request_ip=None)
    MagicLinkToken.objects.update(expires_at=timezone.now() - dt.timedelta(seconds=1))
    assert consume(client, raw).status_code == 400
    assert consume(client, "not-a-token").status_code == 400
    assert AuthLog.objects.filter(event="login_failure", method="magic_link").count() == 3


def test_existing_user_logs_in_with_same_account(client):
    user = make_user("owner@example.com")
    request_link(client, "OWNER@example.com")
    consume(client, link_token(mail.outbox[0]))
    assert User.objects.filter(email__iexact="owner@example.com").count() == 1
    assert client.get(reverse("logsvc:mypage")).wsgi_request.user == user


def test_same_response_regardless_of_account_or_rate_limit(client):
    make_user("known@example.com")
    known = request_link(client, "known@example.com").content.decode()
    unknown = request_link(client, "unknown@example.com").content.decode()
    limited = request_link(client, "known@example.com").content.decode()  # 1分以内の2回目
    strip = lambda html: re.sub(r"(known|unknown)@example.com|csrfmiddlewaretoken\" value=\"[^\"]+", "", html)  # noqa: E731
    assert strip(known) == strip(unknown) == strip(limited)
    assert len(mail.outbox) == 2  # 制限中の2回目は送らない


def test_rate_limit_per_ip(client):
    for i in range(22):
        request_link(client, f"user{i}@example.com", HTTP_CF_CONNECTING_IP="203.0.113.5")
    assert len(mail.outbox) == 20
    # クライアントが書ける X-Forwarded-For の先頭を変えても制限を回避できない
    request_link(client, "other@example.com", HTTP_CF_CONNECTING_IP="203.0.113.5", HTTP_X_FORWARDED_FOR="198.51.100.1")
    assert len(mail.outbox) == 20


def test_daily_email_limit(client, settings):
    settings.EMAIL_DAILY_LIMIT = 1
    request_link(client, "a@example.com")
    resp = request_link(client, "b@example.com")
    assert resp.status_code == 503 and len(mail.outbox) == 1


def test_invalid_email_rerenders_form(client):
    resp = request_link(client, "not-an-email")
    assert resp.status_code == 400 and len(mail.outbox) == 0


def test_next_is_kept_and_open_redirect_is_blocked(client):
    client.get(reverse("accounts:login"), {"next": "/presets/"})
    request_link(client, "a@example.com")
    assert consume(client, link_token(mail.outbox[0]))["Location"] == "/presets/"

    client.logout()
    client.get(reverse("accounts:login"), {"next": "https://evil.example.com/"})
    request_link(client, "b@example.com")
    assert consume(client, link_token(mail.outbox[1]))["Location"] == reverse("logsvc:mypage")


def test_inactive_user_cannot_log_in(client):
    user = make_user("blocked@example.com")
    user.is_active = False
    user.save()
    request_link(client, "blocked@example.com")
    resp = consume(client, link_token(mail.outbox[0]))
    assert resp.status_code == 403
    assert client.get(reverse("logsvc:mypage")).status_code == 302


def test_logout_requires_post(client):
    client.force_login(make_user())
    assert client.get(reverse("accounts:logout")).status_code == 405
    resp = client.post(reverse("accounts:logout"))
    assert resp.status_code == 302 and client.get(reverse("logsvc:mypage")).status_code == 302


# ---- Google OAuth ----


@pytest.fixture
def google(settings, monkeypatch):
    settings.GOOGLE_OAUTH_CLIENT_ID = "client-id"
    settings.GOOGLE_OAUTH_CLIENT_SECRET = "secret"
    settings.GOOGLE_OAUTH_REDIRECT_URI = "https://farm.example.org/auth/google/callback/"
    profile = {"sub": "google-123", "email": "g@example.com", "email_verified": True}
    monkeypatch.setattr(oauth, "fetch_profile", lambda code: dict(profile))
    return profile


def start_google(client) -> str:
    resp = client.get(reverse("accounts:google_start"))
    assert resp.status_code == 302
    query = parse_qs(urlparse(resp["Location"]).query)
    assert query["redirect_uri"] == ["https://farm.example.org/auth/google/callback/"]
    return query["state"][0]


def test_google_login_creates_user(client, google):
    assert "Googleでログイン" in client.get(reverse("accounts:login")).content.decode()
    state = start_google(client)
    resp = client.get(reverse("accounts:google_callback"), {"code": "abc", "state": state})
    assert resp.status_code == 302 and resp["Location"] == reverse("logsvc:mypage")
    auth = UserAuth.objects.get(google_sub="google-123")
    assert auth.user.email == "g@example.com" and auth.email_verified_at is not None


def test_google_links_existing_account_only_when_verified(client, google):
    user = make_user("g@example.com")
    google["email_verified"] = False
    state = start_google(client)
    resp = client.get(reverse("accounts:google_callback"), {"code": "abc", "state": state})
    assert resp.status_code == 400
    assert UserAuth.objects.get(user=user).google_sub is None

    google["email_verified"] = True
    state = start_google(client)
    client.get(reverse("accounts:google_callback"), {"code": "abc", "state": state})
    assert UserAuth.objects.get(user=user).google_sub == "google-123"
    assert User.objects.count() == 1


def test_google_rejects_unverified_new_email(client, google):
    google["email_verified"] = False
    state = start_google(client)
    assert client.get(reverse("accounts:google_callback"), {"code": "abc", "state": state}).status_code == 400
    assert not User.objects.exists()


def test_google_state_mismatch_and_denied(client, google):
    start_google(client)
    assert client.get(reverse("accounts:google_callback"), {"code": "abc", "state": "wrong"}).status_code == 400
    # state は1回で破棄される
    state = start_google(client)
    client.get(reverse("accounts:google_callback"), {"error": "access_denied", "state": state})
    assert client.get(reverse("accounts:google_callback"), {"code": "abc", "state": state}).status_code == 400
    assert not User.objects.exists()
    assert AuthLog.objects.filter(event="login_failure", method="google").count() == 3


def test_google_not_configured(client):
    assert client.get(reverse("accounts:google_start")).status_code == 503


# ---- 管理画面・コマンド ----


def test_admin_uses_same_login(client):
    resp = client.get("/admin/")
    assert resp.status_code == 302
    resp = client.get(resp["Location"])
    assert resp.status_code == 302 and resp["Location"].startswith(reverse("accounts:login"))

    client.force_login(make_user("plain@example.com"))
    assert client.get("/admin/login/").status_code == 403


def test_create_user_command(client):
    call_command("create_user", "Admin@Example.com", "--superuser")
    user = User.objects.get(username="admin@example.com")
    assert user.is_superuser and user.is_staff and not user.has_usable_password()
    request_link(client, "admin@example.com")
    consume(client, link_token(mail.outbox[0]))
    assert client.get("/admin/").status_code == 200


def test_auth_records_are_purged_after_retention(settings):
    from accounts.maintenance import purge_auth_records

    old = timezone.now() - dt.timedelta(days=91)
    AuthLog.objects.create(event="logout", email="old@example.com")
    AuthLog.objects.create(event="logout", email="new@example.com")
    AuthLog.objects.filter(email="old@example.com").update(created_at=old)
    MagicLinkToken.issue(email="old@example.com", request_ip=None)
    MagicLinkToken.issue(email="new@example.com", request_ip=None)
    MagicLinkToken.objects.filter(email="old@example.com").update(created_at=timezone.now() - dt.timedelta(days=8))
    assert purge_auth_records() == {"auth_logs": 1, "magic_links": 1}
    assert list(AuthLog.objects.values_list("email", flat=True)) == ["new@example.com"]
    assert list(MagicLinkToken.objects.values_list("email", flat=True)) == ["new@example.com"]
