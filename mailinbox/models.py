"""テスト用メール受信のモデル(仕様書 docs/Test_Mail_Service_Specification.md 第6節)。"""

from __future__ import annotations

from django.db import models


class InboundMailStatus(models.TextChoices):
    STORED = "stored", "保存済み(Mailpit未登録)"
    IMPORTED = "imported", "取り込み済み"
    FAILED = "failed", "取り込み失敗"


class InboundMail(models.Model):
    """R2 から取り込んだ受信メール1通。本文は HDD に元の形のまま保存し、DB には索引情報だけを持つ。"""

    receipt_id = models.CharField("受信ID", max_length=80, unique=True)  # Worker が採番
    r2_key = models.CharField("R2キー", max_length=300, unique=True)
    envelope_from = models.CharField("エンベロープ送信者", max_length=320, blank=True)
    envelope_to = models.CharField("エンベロープ宛先", max_length=320, db_index=True)
    received_at = models.DateTimeField("受信日時(Cloudflare)", db_index=True)
    size = models.PositiveIntegerField("サイズ(バイト)")
    sha256 = models.CharField(max_length=64)
    message_id = models.CharField("Message-ID", max_length=998, blank=True)
    subject = models.CharField("件名", max_length=998, blank=True)
    header_from = models.CharField("From", max_length=998, blank=True)
    raw_path = models.CharField("保存先(相対パス)", max_length=300)

    status = models.CharField(max_length=10, choices=InboundMailStatus.choices, default=InboundMailStatus.STORED)
    mailpit_id = models.CharField("Mailpit ID", max_length=40, blank=True)
    attempts = models.PositiveSmallIntegerField("取り込み試行回数", default=0)
    next_attempt_at = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=500, blank=True)
    r2_deleted = models.BooleanField("R2から削除済み", default=False)

    created_at = models.DateTimeField(auto_now_add=True)
    imported_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = verbose_name_plural = "受信メール"
        ordering = ["-received_at"]
        indexes = [models.Index(fields=["status", "next_attempt_at"])]

    def __str__(self) -> str:
        return f"{self.envelope_to} {self.subject[:40]}"
