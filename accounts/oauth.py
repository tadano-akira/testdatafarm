"""Google OAuth(認可コードフロー)。kaikei-django の実装に合わせている。

- redirect URI は設定値に固定し、リクエストからは受け取らない。
- state で CSRF を防ぐ(呼び出し側がセッションに保存・照合する)。
- Google 側でメールアドレスの所有確認(email_verified)が取れない場合はログインさせない。
  文字列が一致するだけでは既存アカウントに統合しない。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .login_flow import find_user_by_email, get_or_create_verified_user, normalize_email_address
from .models import UserAuth

AUTH_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
USERINFO_ENDPOINT = "https://openidconnect.googleapis.com/v1/userinfo"
SCOPES = "openid email profile"
_HTTP_TIMEOUT = 10


class OAuthError(Exception):
    """トークン交換・userinfo 取得の失敗、またはログインを許可できないプロフィール。"""


def is_configured() -> bool:
    return bool(settings.GOOGLE_OAUTH_CLIENT_ID and settings.GOOGLE_OAUTH_CLIENT_SECRET)


def build_authorization_url(state: str) -> str:
    params = {
        "client_id": settings.GOOGLE_OAUTH_CLIENT_ID,
        "redirect_uri": settings.GOOGLE_OAUTH_REDIRECT_URI,
        "response_type": "code",
        "scope": SCOPES,
        "state": state,
        "access_type": "online",
        "prompt": "select_account",
    }
    return f"{AUTH_ENDPOINT}?{urllib.parse.urlencode(params)}"


def _post_form(url: str, data: dict) -> dict:
    req = urllib.request.Request(
        url,
        data=urllib.parse.urlencode(data).encode(),
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT) as resp:  # noqa: S310
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        raise OAuthError(f"token endpoint HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise OAuthError("token endpoint unreachable") from exc


def _get_json(url: str, bearer: str) -> dict:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {bearer}"})
    try:
        with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT) as resp:  # noqa: S310
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        raise OAuthError(f"userinfo HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise OAuthError("userinfo unreachable") from exc


def fetch_profile(code: str) -> dict:
    """認可コードを userinfo(sub / email / email_verified)へ交換する。"""
    token = _post_form(
        TOKEN_ENDPOINT,
        {
            "code": code,
            "client_id": settings.GOOGLE_OAUTH_CLIENT_ID,
            "client_secret": settings.GOOGLE_OAUTH_CLIENT_SECRET,
            "redirect_uri": settings.GOOGLE_OAUTH_REDIRECT_URI,
            "grant_type": "authorization_code",
        },
    )
    access_token = token.get("access_token")
    if not access_token:
        raise OAuthError("no access_token in token response")
    info = _get_json(USERINFO_ENDPOINT, access_token)
    if not info.get("sub") or not info.get("email"):
        raise OAuthError("incomplete userinfo")
    return {
        "sub": str(info["sub"]),
        "email": normalize_email_address(info["email"]),
        "email_verified": bool(info.get("email_verified")),
    }


@transaction.atomic
def resolve_user(profile: dict):
    """プロフィールからユーザーを特定・作成する。"""
    linked = UserAuth.objects.select_related("user").filter(google_sub=profile["sub"]).first()
    if linked is not None:
        return linked.user
    if not profile["email_verified"]:
        # 所有確認のないメールアドレスでは、既存アカウントへの統合も新規作成もしない
        raise OAuthError("google email not verified")
    existing = find_user_by_email(profile["email"])
    user = existing or get_or_create_verified_user(profile["email"])
    auth, _ = UserAuth.objects.get_or_create(user=user)
    if auth.google_sub and auth.google_sub != profile["sub"]:
        raise OAuthError("account already linked to another google identity")
    auth.google_sub = profile["sub"]
    if auth.email_verified_at is None:
        auth.email_verified_at = timezone.now()
    auth.save(update_fields=["google_sub", "email_verified_at"])
    return user
