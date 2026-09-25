"""データモデル(仕様書第12節)。ログの各行はDBへ保存しない。"""

from __future__ import annotations

import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone


class ServiceSetting(models.Model):
    """サービス全体の設定(シングルトン)。管理画面から受付停止できる。"""

    accepting_jobs = models.BooleanField("新規ジョブを受け付ける", default=True)
    suspend_message = models.CharField("受付停止時の表示文", max_length=200, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = verbose_name_plural = "サービス設定"

    def __str__(self) -> str:
        return "サービス設定"

    @classmethod
    def load(cls) -> "ServiceSetting":
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


class GenerationPreset(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="presets")
    name = models.CharField("条件名", max_length=100)
    schema_version = models.PositiveSmallIntegerField()
    config = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = verbose_name_plural = "保存条件"
        ordering = ["-updated_at"]
        indexes = [models.Index(fields=["owner", "updated_at"])]
        constraints = [models.UniqueConstraint(fields=["owner", "name"], name="uniq_preset_name_per_owner")]

    def __str__(self) -> str:
        return self.name


class JobStatus(models.TextChoices):
    QUEUED = "queued", "待機中"
    RUNNING = "running", "生成中"
    PACKAGING = "packaging", "圧縮中"
    COMPLETED = "completed", "完了"
    FAILED = "failed", "失敗"
    EXPIRED = "expired", "期限切れ"


ACTIVE_STATUSES = (JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.PACKAGING)


class DeletionStatus(models.TextChoices):
    NONE = "none", "対象外"
    PENDING = "pending", "削除待ち"
    DELETED = "deleted", "削除済み"
    FAILED = "failed", "削除失敗"


class GenerationJob(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="jobs")
    preset = models.ForeignKey(GenerationPreset, on_delete=models.SET_NULL, null=True, blank=True, related_name="jobs")
    submit_token = models.UUIDField(help_text="二重送信防止用トークン")

    config_snapshot = models.JSONField()
    seed = models.BigIntegerField()
    schema_version = models.PositiveSmallIntegerField()
    generator_version = models.CharField(max_length=20)
    include_url = models.BooleanField(default=True)

    status = models.CharField(max_length=12, choices=JobStatus.choices, default=JobStatus.QUEUED)
    planned_rows = models.BigIntegerField()
    generated_rows = models.BigIntegerField(default=0)
    reserved_bytes = models.BigIntegerField(default=0)
    quota_released = models.BooleanField(default=False)

    attempt_id = models.UUIDField(null=True, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    heartbeat_at = models.DateTimeField(null=True, blank=True)
    enqueued_at = models.DateTimeField(null=True, blank=True)
    enqueue_failed = models.BooleanField(default=False)

    created_at = models.DateTimeField(default=timezone.now)
    started_at = models.DateTimeField(null=True, blank=True)
    packaging_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    failed_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    expired_at = models.DateTimeField(null=True, blank=True)

    error_summary = models.TextField(blank=True)
    stats = models.JSONField(default=dict, blank=True)
    file_deletion_status = models.CharField(max_length=10, choices=DeletionStatus.choices, default=DeletionStatus.NONE)

    class Meta:
        verbose_name = verbose_name_plural = "生成ジョブ"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["owner", "created_at"]),
            models.Index(fields=["status", "expires_at"]),
        ]
        constraints = [
            models.UniqueConstraint(fields=["owner", "submit_token"], name="uniq_job_submit_token_per_owner"),
        ]

    def __str__(self) -> str:
        return f"{self.id} ({self.status})"

    @property
    def is_active(self) -> bool:
        return self.status in ACTIVE_STATUSES

    @property
    def progress_percent(self) -> int:
        if self.status in (JobStatus.COMPLETED, JobStatus.EXPIRED):
            return 100
        if not self.planned_rows:
            return 0
        return min(99, int(self.generated_rows * 100 / self.planned_rows))

    def is_downloadable(self, now=None) -> bool:
        now = now or timezone.now()
        return self.status == JobStatus.COMPLETED and self.expires_at is not None and now < self.expires_at


class FileKind(models.TextChoices):
    CSV = "csv", "日別CSV"
    ZIP = "zip", "全日分ZIP"
    MANIFEST = "manifest", "付属JSON"


class GeneratedFile(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    job = models.ForeignKey(GenerationJob, on_delete=models.CASCADE, related_name="files")
    kind = models.CharField(max_length=10, choices=FileKind.choices)
    target_date = models.DateField(null=True, blank=True)
    filename = models.CharField(max_length=100)
    storage_key = models.CharField(max_length=200, help_text="サーバーが生成する内部保存キー")
    size = models.BigIntegerField()
    sha256 = models.CharField(max_length=64)
    deletion_status = models.CharField(max_length=10, choices=DeletionStatus.choices, default=DeletionStatus.NONE)
    deleted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = verbose_name_plural = "生成ファイル"
        ordering = ["kind", "target_date"]
        indexes = [models.Index(fields=["job"])]

    def __str__(self) -> str:
        return self.filename
