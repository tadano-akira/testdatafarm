"""ログイン画面・マジックリンク・Google OAuth・ログアウト。"""

from __future__ import annotations

import logging
import secrets
from datetime import timedelta
from urllib.parse import urlencode

from django import forms
from django.conf import settings
from django.contrib.auth import logout
from django.core.mail import send_mail
from django.shortcuts import redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from . import oauth
from .login_flow import (
    LoginBlocked,
    client_ip,
    complete_login,
    get_or_create_verified_user,
    normalize_email_address,
    user_agent,
)
from .models import AuthLog, MagicLinkToken, hash_token

logger = logging.getLogger("accounts")

# 送信制限(kaikei-django と同じ値)。超過しても応答は変えず、アカウントの存在や制限状態を推測させない。
PER_EMAIL_MINUTE = 1
PER_EMAIL_HOUR = 5
PER_IP_HOUR = 20

_NEXT_SESSION_KEY = "login_next"
_STATE_SESSION_KEY = "oauth_state"

ERROR_MESSAGES = {
    "invalid_link": "リンクが無効か、有効期限が切れています。もう一度ログインリンクを送信してください。",
    "denied": "Googleでのログインがキャンセルされました。",
    "invalid_request": "ログイン処理を確認できませんでした。もう一度お試しください。",
    "oauth_error": "Googleでログインできませんでした。Googleアカウントのメールアドレスが確認済みか確認してください。",
    "not_configured": "Googleログインは現在利用できません。メールでログインしてください。",
    "account_unavailable": "このアカウントは現在ご利用いただけません。",
}


class EmailForm(forms.Form):
    email = forms.EmailField(label="メールアドレス", max_length=254, widget=forms.EmailInput(attrs={"autocomplete": "email", "class": "wide"}))


def _safe_next(request, value: str | None) -> str | None:
    if value and url_has_allowed_host_and_scheme(value, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return value
    return None


def _redirect_after_login(request):
    return redirect(_safe_next(request, request.session.pop(_NEXT_SESSION_KEY, None)) or settings.LOGIN_REDIRECT_URL)


def _error(request, reason: str, status: int = 400):
    return render(request, "accounts/error.html", {"message": ERROR_MESSAGES.get(reason, ERROR_MESSAGES["invalid_request"])}, status=status)


# ---------------------------------------------------------------------------
# ログイン画面・マジックリンク
# ---------------------------------------------------------------------------


@require_GET
def login_page(request):
    if request.user.is_authenticated:
        return redirect(settings.LOGIN_REDIRECT_URL)
    if next_url := _safe_next(request, request.GET.get("next")):
        request.session[_NEXT_SESSION_KEY] = next_url
    return render(request, "accounts/login.html", {"form": EmailForm(), "google_enabled": oauth.is_configured()})


def _rate_limited(email: str, ip: str | None) -> bool:
    now = timezone.now()
    by_email = MagicLinkToken.objects.filter(email=email)
    if by_email.filter(created_at__gte=now - timedelta(minutes=1)).count() >= PER_EMAIL_MINUTE:
        return True
    if by_email.filter(created_at__gte=now - timedelta(hours=1)).count() >= PER_EMAIL_HOUR:
        return True
    if ip and MagicLinkToken.objects.filter(request_ip=ip, created_at__gte=now - timedelta(hours=1)).count() >= PER_IP_HOUR:
        return True
    return False


def _daily_limit_reached() -> bool:
    """メール送信サービスの1日あたりの上限(Brevo 無料枠など)を超えないようにする。"""
    sent = AuthLog.objects.filter(event="magic_link_sent", created_at__gte=timezone.now() - timedelta(days=1)).count()
    if sent >= settings.EMAIL_DAILY_WARN:
        logger.warning("magic link emails in last 24h: %s (limit %s)", sent, settings.EMAIL_DAILY_LIMIT)
    return sent >= settings.EMAIL_DAILY_LIMIT


@require_POST
def magic_link_request(request):
    form = EmailForm(request.POST)
    if not form.is_valid():
        return render(request, "accounts/login.html", {"form": form, "google_enabled": oauth.is_configured()}, status=400)
    email = normalize_email_address(form.cleaned_data["email"])
    ip = client_ip(request)

    if _daily_limit_reached():
        return render(request, "accounts/error.html", {"message": "現在ログインメールを送信できません。時間をおいてお試しください。"}, status=503)

    if not _rate_limited(email, ip):
        _, raw = MagicLinkToken.issue(email=email, request_ip=ip)
        link = f"{settings.PUBLIC_BASE_URL.rstrip('/')}{reverse('accounts:magic_link')}?token={raw}"
        context = {"link": link, "ttl": settings.MAGIC_LINK_TTL_MINUTES, "service_name": settings.SERVICE_NAME}
        try:
            send_mail(
                subject=f"[{settings.SERVICE_NAME}] ログインリンク",
                message=render_to_string("accounts/email/magic_link.txt", context),
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[email],
            )
        except Exception:
            logger.exception("failed to send magic link email")
        else:
            AuthLog.objects.create(event="magic_link_sent", email=email, method="magic_link", request_ip=ip, user_agent=user_agent(request))
    # 登録済みかどうか・制限中かどうかにかかわらず、同じ画面を返す
    return render(request, "accounts/magic_link_sent.html", {"email": email, "ttl": settings.MAGIC_LINK_TTL_MINUTES})


@require_http_methods(["GET", "POST"])
def magic_link(request):
    """GET はトークンを消費しない(メールのリンク先読みで失効させないため)。画面のスクリプトが POST して消費する。"""
    if request.method == "GET":
        token = request.GET.get("token", "")
        if not token:
            return _error(request, "invalid_link")
        return render(request, "accounts/magic_link.html", {"token": token})

    raw = request.POST.get("token", "")
    ip = client_ip(request)
    token = MagicLinkToken.objects.filter(token_hash=hash_token(raw)).first() if raw else None
    if token is None or not token.is_valid:
        AuthLog.objects.create(
            event="login_failure", method="magic_link", request_ip=ip, user_agent=user_agent(request), detail="invalid or expired token"
        )
        return _error(request, "invalid_link")
    # 使用済みにしてから処理する(同時に2回送られても1回しか通さない)
    if not MagicLinkToken.objects.filter(pk=token.pk, consumed_at__isnull=True).update(consumed_at=timezone.now()):
        return _error(request, "invalid_link")

    user = get_or_create_verified_user(token.email)
    try:
        complete_login(request, user, method="magic_link")
    except LoginBlocked:
        return _error(request, "account_unavailable", status=403)
    return _redirect_after_login(request)


# ---------------------------------------------------------------------------
# Google OAuth
# ---------------------------------------------------------------------------


@require_GET
def google_start(request):
    if not oauth.is_configured():
        return _error(request, "not_configured", status=503)
    state = secrets.token_urlsafe(24)
    request.session[_STATE_SESSION_KEY] = state
    return redirect(oauth.build_authorization_url(state))


@require_GET
def google_callback(request):
    ip = client_ip(request)
    expected_state = request.session.pop(_STATE_SESSION_KEY, None)

    def fail(detail: str, reason: str):
        AuthLog.objects.create(event="login_failure", method="google", request_ip=ip, user_agent=user_agent(request), detail=detail[:200])
        return _error(request, reason)

    if request.GET.get("error"):
        return fail(request.GET["error"], "denied")
    code, state = request.GET.get("code"), request.GET.get("state")
    if not code or not state or not expected_state or not secrets.compare_digest(state, expected_state):
        return fail("state mismatch or missing code", "invalid_request")
    try:
        user = oauth.resolve_user(oauth.fetch_profile(code))
    except oauth.OAuthError as exc:
        return fail(str(exc), "oauth_error")
    try:
        complete_login(request, user, method="google")
    except LoginBlocked:
        return _error(request, "account_unavailable", status=403)
    return _redirect_after_login(request)


# ---------------------------------------------------------------------------
# ログアウト・管理画面
# ---------------------------------------------------------------------------


@require_POST
def logout_view(request):
    if request.user.is_authenticated:
        AuthLog.objects.create(event="logout", user=request.user, email=request.user.email, request_ip=client_ip(request))
    logout(request)
    return redirect(settings.LOGOUT_REDIRECT_URL)


def admin_login(request, extra_context=None):
    """管理画面のログインも同じ方式に統一する(パスワードログインを使わない)。"""
    if request.user.is_authenticated and not request.user.is_staff:
        return render(request, "accounts/error.html", {"message": "管理画面を利用する権限がありません。"}, status=403)
    url = reverse("accounts:login")
    if next_url := _safe_next(request, request.GET.get("next")):
        url += "?" + urlencode({"next": next_url})
    return redirect(url)
