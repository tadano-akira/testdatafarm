"""テスト用メール受信のモデル(仕様書 docs/Test_Mail_Service_Specification.md 第6節)。"""

from __future__ import annotations

from django.conf import settings
from django.db import models


class RunStatus(models.TextChoices):
    DRAFT = "draft", "準備中"
    RUNNING = "running", "実行中"
    PAUSED = "paused", "停止中"
    FINISHED = "finished", "終了"


class RunMode(models.TextChoices):
    RECEIVE_ONLY = "receive_only", "受信のみ(登録は手作業・別ツール)"
    CONNECTOR = "connector", "コネクター(登録・認証を自動実行)"


class AllowedTargetDomain(models.Model):
    """コネクターがアクセスしてよいドメイン(仕様書第5.1節)。管理画面で登録する。"""

    domain = models.CharField("ドメイン", max_length=253, unique=True, help_text="例: service.example.com")
    include_subdomains = models.BooleanField("サブドメインも許可", default=False)
    note = models.CharField("メモ", max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = verbose_name_plural = "許可ドメイン(メールテスト)"
        ordering = ["domain"]

    def __str__(self) -> str:
        return self.domain + (" (サブドメイン含む)" if self.include_subdomains else "")

    def save(self, *args, **kwargs):
        self.domain = self.domain.strip().lower().rstrip(".")
        super().save(*args, **kwargs)


class TestRun(models.Model):
    """テストの実行1回分。アドレスの一括生成と、アカウントごとの進捗の単位。"""

    __test__ = False  # pytest にテストクラスと誤認させない

    run_id = models.CharField("実行ID", max_length=24, unique=True)  # アドレスに含める(tdf-<run_id>-000001@...)
    memo = models.CharField("メモ", max_length=200, blank=True)
    mode = models.CharField("動作モード", max_length=20, choices=RunMode.choices, default=RunMode.RECEIVE_ONLY)
    status = models.CharField(max_length=10, choices=RunStatus.choices, default=RunStatus.DRAFT)
    account_count = models.PositiveIntegerField("件数")
    address_domain = models.CharField(max_length=253)
    mail_timeout_minutes = models.PositiveIntegerField("メール待ちの期限(分)", default=60)

    # コネクター(mode=connector のとき)
    connector = models.CharField("コネクター", max_length=40, blank=True)
    connector_config = models.JSONField("コネクター設定", default=dict, blank=True)
    register_rate = models.FloatField("登録速度(件/秒)", default=1.0)
    register_concurrency = models.PositiveSmallIntegerField("登録の同時実行数", default=2)
    verify_concurrency = models.PositiveSmallIntegerField("認証の同時実行数", default=2)
    max_attempts = models.PositiveSmallIntegerField("一時的な失敗の再試行上限", default=3)

    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    paused_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = verbose_name_plural = "メールテストの実行"
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return self.run_id


class AccountStatus(models.TextChoices):
    """仕様書第5.3節の状態。"""

    PENDING = "pending", "登録待ち"
    REGISTERING = "registering", "登録処理中"
    AWAITING_MAIL = "awaiting_mail", "メール待ち"
    MAIL_RECEIVED = "mail_received", "メール受信済み"
    VERIFYING = "verifying", "認証処理中"
    VERIFIED = "verified", "認証完了"
    RETRY_WAIT = "retry_wait", "再試行待ち"
    NEEDS_REVIEW = "needs_review", "要確認"


class TestAccount(models.Model):
    __test__ = False
    run = models.ForeignKey(TestRun, on_delete=models.CASCADE, related_name="accounts")
    seq = models.PositiveIntegerField("連番")
    email = models.CharField("メールアドレス", max_length=320, unique=True)
    target_account_id = models.CharField("対象側ID", max_length=200, blank=True)
    # 追加入力ありのコネクターで登録に使う架空データ(testdata.users で生成)
    profile = models.JSONField("登録データ", default=dict, blank=True)
    status = models.CharField(max_length=16, choices=AccountStatus.choices, default=AccountStatus.PENDING)
    registered_at = models.DateTimeField("登録日時", null=True, blank=True)
    mail_received_at = models.DateTimeField("初回メール受信日時", null=True, blank=True)
    verified_at = models.DateTimeField("認証完了日時", null=True, blank=True)
    attempts = models.PositiveSmallIntegerField("登録の試行回数", default=0)
    verify_attempts = models.PositiveSmallIntegerField("認証の試行回数", default=0)
    next_attempt_at = models.DateTimeField("次回の試行日時", null=True, blank=True)
    last_error = models.CharField("最終エラー", max_length=500, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = verbose_name_plural = "メールテストのアカウント"
        ordering = ["run", "seq"]
        constraints = [models.UniqueConstraint(fields=["run", "seq"], name="uniq_account_seq_per_run")]
        indexes = [models.Index(fields=["run", "status"])]

    def __str__(self) -> str:
        return self.email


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
    account = models.ForeignKey(TestAccount, null=True, blank=True, on_delete=models.SET_NULL, related_name="mails")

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


class AccountEvent(models.Model):
    """アカウントごとの処理記録(登録・認証の試行)。URL全文やトークンは記録しない(仕様書第5.2節)。"""

    KIND_CHOICES = [("register", "登録"), ("verify", "認証"), ("system", "システム")]

    account = models.ForeignKey(TestAccount, on_delete=models.CASCADE, related_name="events")
    created_at = models.DateTimeField(auto_now_add=True)
    kind = models.CharField(max_length=10, choices=KIND_CHOICES)
    ok = models.BooleanField(null=True)  # None は結果不明
    http_status = models.PositiveSmallIntegerField(null=True, blank=True)
    detail = models.CharField(max_length=300, blank=True)

    class Meta:
        verbose_name = verbose_name_plural = "メールテストの処理記録"
        ordering = ["created_at"]
        indexes = [models.Index(fields=["account", "created_at"])]

    def __str__(self) -> str:
        return f"{self.account} {self.kind} {self.ok}"
