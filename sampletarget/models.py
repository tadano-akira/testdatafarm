"""動作確認用のサンプル対象サービス(メールアドレス登録+確認メール)。"""

from __future__ import annotations

from django.db import models


class SampleSignup(models.Model):
    email = models.CharField(max_length=320, unique=True)
    token_hash = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    mail_sent_at = models.DateTimeField(null=True, blank=True)
    verified_at = models.DateTimeField(null=True, blank=True)
    profile = models.JSONField("登録内容(追加入力あり版)", default=dict, blank=True)

    class Meta:
        verbose_name = verbose_name_plural = "サンプル対象サービスの登録"
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return self.email
