"""ユーザーの特定・作成とログイン確定。マジックリンクと Google OAuth で共通に使う。"""

from __future__ import annotations

from django.contrib.auth import get_user_model, login
from django.db import transaction
from django.utils import timezone

from .models import AuthLog, UserAuth

_BACKEND = "django.contrib.auth.backends.ModelBackend"


class LoginBlocked(Exception):
    """無効化されたアカウントのログインを拒否した。"""


def normalize_email_address(email: str) -> str:
    """突合用の正規化。前後空白除去と小文字化のみ。Gmail のドット除去などの過剰な同一視はしない。"""
    return (email or "").strip().lower()


def client_ip(request) -> str | None:
    """送信制限と認証ログに使う接続元IP。

    本番は Cloudflare → cloudflared → nginx → Django の経路しかない(ホストのポートを公開していない)。
    CF-Connecting-IP は Cloudflare が付与し、クライアントは偽装できないため最優先で使う。
    X-Forwarded-For の先頭はクライアントが任意に書けるので、最後の手段としてのみ使う。
    """
    for header in ("HTTP_CF_CONNECTING_IP", "HTTP_X_REAL_IP"):
        value = (request.META.get(header) or "").strip()
        if value:
            return value
    xff = request.META.get("HTTP_X_FORWARDED_FOR")
    if xff:
        return xff.split(",")[-1].strip()
    return request.META.get("REMOTE_ADDR")


def user_agent(request) -> str:
    return (request.META.get("HTTP_USER_AGENT") or "")[:400]


def find_user_by_email(email: str):
    User = get_user_model()
    return User.objects.filter(username=email).first() or User.objects.filter(email__iexact=email).first()


@transaction.atomic
def get_or_create_verified_user(email: str):
    """所有確認済みのメールアドレスでユーザーを取得・作成する(パスワードなし)。"""
    user = find_user_by_email(email)
    if user is None:
        User = get_user_model()
        user = User(username=email, email=email)
        user.set_unusable_password()
        user.save()
    auth, _ = UserAuth.objects.get_or_create(user=user)
    if auth.email_verified_at is None:
        auth.email_verified_at = timezone.now()
        auth.save(update_fields=["email_verified_at"])
    return user


def complete_login(request, user, *, method: str) -> None:
    """セッションを確立し、認証ログを残す。無効なアカウントなら LoginBlocked。"""
    ip = client_ip(request)
    if not user.is_active:
        AuthLog.objects.create(
            event="login_failure", user=user, email=user.email, method=method, request_ip=ip,
            user_agent=user_agent(request), detail="inactive",
        )
        raise LoginBlocked
    login(request, user, backend=_BACKEND)  # セッションキーは login() が再生成する
    AuthLog.objects.create(
        event="login_success", user=user, email=user.email, method=method, request_ip=ip, user_agent=user_agent(request)
    )
