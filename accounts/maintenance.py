"""認証関連データの保存期間管理。プライバシーポリシーの保存期間と一致させる。"""

from __future__ import annotations

from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from .models import AuthLog, MagicLinkToken

# 送信回数の制限は直近1時間の発行記録で判定するため、それより十分長く残せばよい
MAGIC_LINK_RETENTION = timedelta(days=7)


def purge_auth_records(now=None) -> dict:
    now = now or timezone.now()
    logs, _ = AuthLog.objects.filter(created_at__lt=now - timedelta(days=settings.AUTH_LOG_RETENTION_DAYS)).delete()
    tokens, _ = MagicLinkToken.objects.filter(created_at__lt=now - MAGIC_LINK_RETENTION).delete()
    return {"auth_logs": logs, "magic_links": tokens}
