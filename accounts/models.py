"""認証関連モデル。方式は kaikei-django と同じ(Google OAuth とメールマジックリンク、パスワードなし)。"""

from __future__ import annotations

import hashlib
import secrets
from datetime import timedelta

from django.conf import settings
from django.db import models
from django.utils import timezone


def hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


class UserAuth(models.Model):
    """ユーザーごとの認証情報。

    - ユーザー名(username)には正規化したメールアドレスを入れる。
    - 同じメールアドレスの統合は、所有確認が取れた場合(マジックリンク通過、Googleの email_verified)だけ行う。
    """

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, primary_key=True, related_name="auth")
    email_verified_at = models.DateTimeField("メール確認済み日時", null=True, blank=True)
    google_sub = models.CharField("Google プロバイダ識別子", max_length=255, null=True, blank=True, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = verbose_name_plural = "認証情報"

    def __str__(self) -> str:
        return str(self.user)


class MagicLinkToken(models.Model):
    """ログイン用マジックリンク。有効期限つき、使い切り。平文トークンはメールにだけ含める。"""

    token_hash = models.CharField(max_length=64, unique=True, editable=False)
    email = models.EmailField(max_length=254)  # ログイン時点ではユーザーが存在しない場合がある
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    consumed_at = models.DateTimeField(null=True, blank=True)
    request_ip = models.GenericIPAddressField(null=True, blank=True)

    class Meta:
        verbose_name = verbose_name_plural = "マジックリンク"
        indexes = [models.Index(fields=["email", "created_at"]), models.Index(fields=["request_ip", "created_at"])]

    def __str__(self) -> str:
        return f"MagicLink<{self.email}>"

    @classmethod
    def issue(cls, *, email: str, request_ip: str | None) -> tuple["MagicLinkToken", str]:
        """(レコード, 平文トークン) を返す。平文はここでしか手に入らない。"""
        raw = secrets.token_urlsafe(32)
        obj = cls.objects.create(
            token_hash=hash_token(raw),
            email=email,
            expires_at=timezone.now() + timedelta(minutes=settings.MAGIC_LINK_TTL_MINUTES),
            request_ip=request_ip,
        )
        return obj, raw

    @property
    def is_valid(self) -> bool:
        return self.consumed_at is None and timezone.now() < self.expires_at


class AuthLog(models.Model):
    """ログイン成功・失敗などの記録。"""

    EVENT_CHOICES = [
        ("login_success", "ログイン成功"),
        ("login_failure", "ログイン失敗"),
        ("magic_link_sent", "マジックリンク送信"),
        ("logout", "ログアウト"),
    ]

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    event = models.CharField(max_length=32, choices=EVENT_CHOICES)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="auth_logs")
    email = models.EmailField(max_length=254, blank=True)
    method = models.CharField(max_length=20, blank=True)  # google / magic_link
    request_ip = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=400, blank=True)
    detail = models.CharField(max_length=200, blank=True)

    class Meta:
        verbose_name = verbose_name_plural = "認証ログ"
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["event", "created_at"])]

    def __str__(self) -> str:
        return f"{self.get_event_display()} {self.email}"
