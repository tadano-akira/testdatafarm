"""ジョブ登録・実行・期限削除のサービス層(仕様書第11・13・14節)。"""

from __future__ import annotations

import datetime as dt
import logging
import secrets
import shutil
import threading
import time
import uuid
from dataclasses import dataclass
from decimal import Decimal

from django.conf import settings
from django.core.mail import mail_admins
from django.db import connection, transaction
from django.db.models import F, Q, Sum
from django.utils import timezone

from generator import GENERATOR_VERSION, SCHEMA_VERSION
from generator.allocation import allocate_groups, density_warnings, hourly_counts_for
from generator.config import BAND_KINDS, MAX_AVG_REQUESTS_PER_HOUR, SPIKE_ERROR_RATIO, GenerationConfig, upgrade_config_dict
from generator.runner import GenerationAborted, RunOptions, estimate_row_bytes, run_generation

from . import storage
from .models import (
    ACTIVE_STATUSES,
    DeletionStatus,
    FileKind,
    GeneratedFile,
    GenerationJob,
    JobStatus,
    ServiceSetting,
)

logger = logging.getLogger("logsvc")


# ---------------------------------------------------------------------------
# 見積もり(生成前確認)
# ---------------------------------------------------------------------------


@dataclass
class Preview:
    config: GenerationConfig
    hourly: list[dict]
    groups: list[dict]
    requests_per_day: int
    total_requests: int
    row_bytes: Decimal
    csv_bytes: int
    reserve_bytes: int
    expected: dict
    warnings: list[str]
    errors: list[str]


def hourly_cap_messages(counts: list[int]) -> tuple[list[str], list[str]]:
    """10万件/時を各時間の上限とするかは設定で切り替える(仕様書第5.1節)。"""
    peak = max(counts)
    if peak <= MAX_AVG_REQUESTS_PER_HOUR:
        return [], []
    hours = ", ".join(f"{h:02d}時台" for h, c in enumerate(counts) if c > MAX_AVG_REQUESTS_PER_HOUR)
    msg = f"{hours}が1時間{MAX_AVG_REQUESTS_PER_HOUR:,}件を超えます(最大{peak:,}件)。"
    if settings.LOGSVC_STRICT_HOURLY_CAP:
        return [], [msg + "平均件数または時間帯の割合を修正してください。"]
    return [msg + "平均上限の範囲内のため生成できます。"], []


def build_preview(config: GenerationConfig) -> Preview:
    include_url = settings.LOGSVC_CSV_INCLUDE_URL
    counts = hourly_counts_for(config)
    groups = allocate_groups(config.requests_per_day, config.time_bands)
    label_by_hour = {}
    for g in groups:
        for h in g.hours:
            label_by_hour[h] = BAND_KINDS.get(g.label, "未指定")
    n_day = config.requests_per_day
    hourly = [
        {"hour": h, "label": label_by_hour[h], "count": c, "ratio": (c * 100 / n_day) if n_day else 0}
        for h, c in enumerate(counts)
    ]
    group_rows = [
        {
            "label": BAND_KINDS.get(g.label, "未指定"),
            "range": f"{g.start:02d}:00–{g.end:02d}:00" if g.start is not None else f"残り{len(g.hours)}時間",
            "percent": g.percent,
            "count": g.count,
            "per_hour": g.per_hour,
        }
        for g in groups
    ]
    row_bytes = estimate_row_bytes(config, include_url)
    header_bytes = 70
    csv_bytes = int(row_bytes * config.total_requests) + header_bytes * config.num_days
    reserve = int(csv_bytes * settings.LOGSVC_DISK_ESTIMATE_FACTOR) + 1024 * 1024

    e, s, r = config.error_rate, config.spike_rate, SPIKE_ERROR_RATIO
    total = Decimal(config.total_requests)
    expected = {
        "normal_errors": total * e,
        "spikes": total * (1 - e) * s,
        "spike_errors": total * (1 - e) * s * r,
        "final_error_rate_percent": (e + (1 - e) * s * r) * 100,
    }
    cap_warnings, cap_errors = hourly_cap_messages(counts)
    warnings = density_warnings(config) + cap_warnings
    if not any(st.code == 500 for st in config.error_statuses) and config.spike_rate > 0:
        warnings.append("エラーステータスの内訳に500がなくても、スパイクの一部は500として出力されます。")
    return Preview(
        config=config,
        hourly=hourly,
        groups=group_rows,
        requests_per_day=n_day,
        total_requests=config.total_requests,
        row_bytes=row_bytes,
        csv_bytes=csv_bytes,
        reserve_bytes=reserve,
        expected=expected,
        warnings=warnings,
        errors=cap_errors,
    )


# ---------------------------------------------------------------------------
# ジョブ登録(利用枠・容量予約)
# ---------------------------------------------------------------------------


class SubmissionRejected(Exception):
    """利用枠到達・受付停止・容量不足などの登録拒否。reason で区別して表示する。"""

    def __init__(self, reason: str, message: str):
        self.reason = reason
        super().__init__(message)


def new_seed() -> int:
    return secrets.randbelow(2**32)


def _reserved_bytes_in_use(backend: storage.StorageBackend) -> int:
    """作業領域のディスクを使っている(使う予定の)容量。"""
    condition = Q(status__in=ACTIVE_STATUSES)
    if backend.uses_local_disk:
        condition |= Q(status__in=[JobStatus.COMPLETED, JobStatus.EXPIRED]) & ~Q(file_deletion_status=DeletionStatus.DELETED)
    return GenerationJob.objects.filter(condition).aggregate(total=Sum("reserved_bytes"))["total"] or 0


def create_job(user, config: GenerationConfig, *, submit_token: uuid.UUID, preset=None, seed: int | None = None) -> GenerationJob:
    preview = build_preview(config)
    if preview.errors:
        raise SubmissionRejected("invalid", " ".join(preview.errors))
    actual_seed = seed if seed is not None else (config.seed if config.seed is not None else new_seed())
    now = timezone.now()
    backend = storage.get_storage()
    try:
        storage.ensure_work_ready()
        backend.ensure_ready()
    except storage.StorageUnavailable:
        logger.exception("storage unavailable at job creation")
        raise SubmissionRejected("storage_unavailable", "現在、保存領域が利用できません。管理者に連絡してください。")

    ServiceSetting.load()
    with transaction.atomic():
        # 全体設定行をロックし、同時送信による利用枠・容量予約のすり抜けを防ぐ
        service = ServiceSetting.objects.select_for_update().get(pk=1)
        duplicate = GenerationJob.objects.filter(owner=user, submit_token=submit_token).first()
        if duplicate:
            return duplicate
        if not service.accepting_jobs:
            raise SubmissionRejected("suspended", service.suspend_message or "現在、新規の生成受付を停止しています。")

        active = GenerationJob.objects.filter(owner=user, status__in=ACTIVE_STATUSES).count()
        if active >= settings.LOGSVC_MAX_ACTIVE_JOBS_PER_USER:
            raise SubmissionRejected(
                "user_active_limit",
                f"待機中・実行中のジョブは1ユーザー{settings.LOGSVC_MAX_ACTIVE_JOBS_PER_USER}件までです。完了後に登録してください。",
            )
        used = (
            GenerationJob.objects.filter(owner=user, created_at__gte=now - dt.timedelta(hours=24), quota_released=False)
            .aggregate(total=Sum("planned_rows"))["total"]
            or 0
        )
        quota = settings.LOGSVC_USER_DAILY_ROW_QUOTA
        if used + config.total_requests > quota:
            raise SubmissionRejected(
                "user_row_quota",
                f"直近24時間の生成行数の上限({quota:,}行)を超えます。現在の使用量は{used:,}行です。",
            )
        queued = GenerationJob.objects.filter(status=JobStatus.QUEUED).count()
        if queued >= settings.LOGSVC_MAX_QUEUED_JOBS:
            raise SubmissionRejected("queue_full", "現在、待機中のジョブが上限に達しています。しばらくしてから登録してください。")
        available = storage.free_bytes() - _reserved_bytes_in_use(backend) - settings.LOGSVC_MIN_FREE_BYTES
        if preview.reserve_bytes > available:
            raise SubmissionRejected("disk_full", "サーバーの保存容量が不足しています。件数を減らすか、しばらくしてから登録してください。")

        job = GenerationJob.objects.create(
            owner=user,
            preset=preset,
            submit_token=submit_token,
            config_snapshot=config.to_dict(),
            seed=actual_seed,
            schema_version=SCHEMA_VERSION,
            generator_version=GENERATOR_VERSION,
            include_url=settings.LOGSVC_CSV_INCLUDE_URL,
            planned_rows=config.total_requests,
            reserved_bytes=preview.reserve_bytes,
            created_at=now,
        )
        job_id = job.id
        # トランザクション確定後にキューへ投入する
        transaction.on_commit(lambda: enqueue(job_id))
    logger.info("job created id=%s rows=%s", job.id, job.planned_rows)
    return job


def enqueue(job_id: uuid.UUID) -> None:
    from .tasks import run_job

    try:
        GenerationJob.objects.filter(pk=job_id).update(enqueued_at=timezone.now(), enqueue_failed=False)
        run_job.delay(str(job_id))
    except Exception:
        logger.exception("enqueue failed id=%s", job_id)
        GenerationJob.objects.filter(pk=job_id).update(enqueue_failed=True)


def release_quota(job_id: uuid.UUID) -> None:
    """失敗時の利用枠解放。ジョブ単位で一度だけ行う。"""
    GenerationJob.objects.filter(pk=job_id, quota_released=False).update(quota_released=True)


def fail_job(job_id: uuid.UUID, message: str, attempt_id: uuid.UUID | None = None) -> bool:
    qs = GenerationJob.objects.filter(pk=job_id, status__in=ACTIVE_STATUSES)
    if attempt_id is not None:
        qs = qs.filter(attempt_id=attempt_id)
    updated = qs.update(status=JobStatus.FAILED, failed_at=timezone.now(), error_summary=message[:2000], reserved_bytes=0)
    if updated:
        release_quota(job_id)
        logger.warning("job failed id=%s reason=%s", job_id, message)
    return bool(updated)


# ---------------------------------------------------------------------------
# ジョブ実行(生成キュー専用ワーカーから呼ばれる)
# ---------------------------------------------------------------------------


class _Heartbeat(threading.Thread):
    def __init__(self, job_id, attempt_id, interval: int):
        super().__init__(daemon=True)
        self.job_id, self.attempt_id, self.interval = job_id, attempt_id, interval
        self.stop_event = threading.Event()

    def run(self) -> None:
        try:
            while not self.stop_event.wait(self.interval):
                try:
                    GenerationJob.objects.filter(pk=self.job_id, attempt_id=self.attempt_id).update(heartbeat_at=timezone.now())
                except Exception:
                    logger.exception("heartbeat update failed id=%s", self.job_id)
        finally:
            connection.close()

    def stop(self) -> None:
        self.stop_event.set()
        self.join(timeout=self.interval + 5)


class _Progress:
    def __init__(self, job_id, attempt_id, min_interval: float = 2.0):
        self.job_id, self.attempt_id, self.min_interval = job_id, attempt_id, min_interval
        self.last = 0.0

    def _qs(self):
        return GenerationJob.objects.filter(pk=self.job_id, attempt_id=self.attempt_id, status__in=ACTIVE_STATUSES)

    def __call__(self, phase: str, rows: int) -> None:
        now_mono = time.monotonic()
        if phase == "packaging":
            n = self._qs().update(status=JobStatus.PACKAGING, packaging_at=timezone.now(), generated_rows=rows, heartbeat_at=timezone.now())
        elif now_mono - self.last >= self.min_interval:
            n = self._qs().update(generated_rows=rows, heartbeat_at=timezone.now())
        else:
            return
        self.last = now_mono
        if n == 0:
            # 停滞検出等により別処理で失敗扱いにされた。以降の生成を止める。
            raise GenerationAborted("ジョブが実行中ではなくなったため中断しました。")


def execute_job(job_id: str | uuid.UUID) -> str:
    attempt_id = uuid.uuid4()
    now = timezone.now()
    claimed = GenerationJob.objects.filter(pk=job_id, status=JobStatus.QUEUED).update(
        status=JobStatus.RUNNING,
        attempt_id=attempt_id,
        attempts=F("attempts") + 1,
        started_at=now,
        heartbeat_at=now,
        generated_rows=0,
    )
    if not claimed:
        # 重複配送・既に処理済み。同じジョブを二重実行しない。
        logger.info("job not claimable id=%s", job_id)
        return "skipped"

    job = GenerationJob.objects.get(pk=job_id)
    backend = storage.get_storage()
    try:
        # HDD未マウント時などに、SSD上のマウントポイントへ書き込み始めないよう先に確認する
        storage.ensure_work_ready()
        backend.ensure_ready()
    except storage.StorageUnavailable as exc:
        logger.error("storage unavailable id=%s: %s", job.id, exc)
        fail_job(job.id, f"保存領域が利用できないため生成できませんでした。{exc}", attempt_id=attempt_id)
        return "failed"
    work_dir = storage.attempt_dir(attempt_id)
    work_dir.mkdir(parents=True, exist_ok=True)
    heartbeat = _Heartbeat(job.id, attempt_id, settings.LOGSVC_HEARTBEAT_INTERVAL)
    heartbeat.start()
    finalized = False
    try:
        config = GenerationConfig.from_dict(upgrade_config_dict(job.config_snapshot))
        options = RunOptions(
            workers=settings.LOGSVC_GENERATOR_WORKERS,
            chunk_size=settings.LOGSVC_CHUNK_SIZE,
            include_url=job.include_url,
            zip_compresslevel=settings.LOGSVC_ZIP_COMPRESSLEVEL,
            deadline=time.monotonic() + settings.LOGSVC_MAX_RUNTIME_SECONDS,
        )
        result = run_generation(config, job.seed, work_dir, options, progress=_Progress(job.id, attempt_id))
        if result.total_rows != job.planned_rows:
            raise RuntimeError(f"生成件数が予定と一致しません(予定{job.planned_rows:,}、実際{result.total_rows:,})。")

        with transaction.atomic():
            locked = GenerationJob.objects.select_for_update().get(pk=job.id)
            if locked.attempt_id != attempt_id or locked.status != JobStatus.PACKAGING:
                raise GenerationAborted("ジョブが実行中ではなくなったため中断しました。")
            # 完成ファイルを保存先へ確定させた後で completed に更新する
            keys = {}
            finalized = True  # 途中で失敗した場合も保存先を掃除する
            for f in result.files:
                keys[f.filename] = storage.job_key(job.id, f.filename)
                backend.store(keys[f.filename], work_dir / f.filename)
            GeneratedFile.objects.bulk_create(
                [
                    GeneratedFile(
                        job=locked,
                        kind=f.kind,
                        target_date=f.target_date,
                        filename=f.filename,
                        storage_key=keys[f.filename],
                        size=f.size,
                        sha256=f.sha256,
                    )
                    for f in result.files
                ]
            )
            completed_at = timezone.now()
            locked.status = JobStatus.COMPLETED
            locked.completed_at = completed_at
            locked.expires_at = completed_at + dt.timedelta(hours=settings.LOGSVC_RETENTION_HOURS)
            locked.generated_rows = result.total_rows
            locked.stats = result.stats
            locked.reserved_bytes = sum(f.size for f in result.files) if backend.uses_local_disk else 0
            locked.save()
        logger.info("job completed id=%s rows=%s", job.id, result.total_rows)
        return "completed"
    except Exception as exc:
        logger.exception("job error id=%s", job.id)
        message = str(exc) if isinstance(exc, GenerationAborted) else f"{type(exc).__name__}: {exc}"
        fail_job(job.id, message, attempt_id=attempt_id)
        if finalized or GenerationJob.objects.filter(pk=job.id, status=JobStatus.FAILED).exists():
            _safe_delete_job_files(job.id)
        return "failed"
    finally:
        heartbeat.stop()
        shutil.rmtree(work_dir, ignore_errors=True)


def _safe_delete_job_files(job_id) -> None:
    try:
        storage.get_storage().delete_prefix(storage.job_prefix(job_id))
    except Exception:
        logger.exception("failed to remove job files id=%s", job_id)


# ---------------------------------------------------------------------------
# 定期処理: 期限切れ・削除・停滞検出・取りこぼし回収(1分間隔)
# ---------------------------------------------------------------------------


def expire_jobs(now=None) -> int:
    now = now or timezone.now()
    ids = list(GenerationJob.objects.filter(status=JobStatus.COMPLETED, expires_at__lte=now).values_list("id", flat=True))
    if not ids:
        return 0
    n = GenerationJob.objects.filter(id__in=ids, status=JobStatus.COMPLETED).update(
        status=JobStatus.EXPIRED, expired_at=now, file_deletion_status=DeletionStatus.PENDING
    )
    GeneratedFile.objects.filter(job_id__in=ids).exclude(deletion_status=DeletionStatus.DELETED).update(
        deletion_status=DeletionStatus.PENDING
    )
    return n


def delete_expired_files(now=None) -> tuple[int, int]:
    now = now or timezone.now()
    backend = storage.get_storage()
    deleted = failed = 0
    newly_failed: list[str] = []
    jobs = GenerationJob.objects.filter(
        status=JobStatus.EXPIRED, file_deletion_status__in=[DeletionStatus.PENDING, DeletionStatus.FAILED]
    )
    for job in jobs:
        ok = True
        for f in job.files.exclude(deletion_status=DeletionStatus.DELETED):
            try:
                backend.delete(f.storage_key)
            except Exception:
                logger.exception("file delete failed id=%s key=%s", f.id, f.storage_key)
                if f.deletion_status != DeletionStatus.FAILED:
                    newly_failed.append(f.storage_key)
                f.deletion_status = DeletionStatus.FAILED
                ok = False
            else:
                f.deletion_status = DeletionStatus.DELETED
                f.deleted_at = now
            f.save(update_fields=["deletion_status", "deleted_at"])
        try:
            backend.delete_prefix(storage.job_prefix(job.id))
        except Exception:
            logger.exception("job files delete failed id=%s", job.id)
            ok = False
        job.file_deletion_status = DeletionStatus.DELETED if ok else DeletionStatus.FAILED
        if ok:
            job.reserved_bytes = 0
            deleted += 1
        else:
            failed += 1
        job.save(update_fields=["file_deletion_status", "reserved_bytes"])
    if newly_failed:
        mail_admins(f"[{settings.SERVICE_NAME}] 期限切れファイルの削除失敗", "\n".join(newly_failed), fail_silently=True)
    return deleted, failed


def _broker_queue_length() -> int | None:
    from config.celery import app

    try:
        with app.connection_for_read() as conn:
            try:
                return conn.default_channel.queue_declare(queue="generate", passive=True).message_count
            except Exception as exc:  # キューが空のとき Redis ではキー自体が存在しない
                if "NOT_FOUND" in str(exc) or "no queue" in str(exc).lower():
                    return 0
                raise
    except Exception:
        logger.warning("broker queue length unavailable", exc_info=True)
        return None


def reconcile_jobs(now=None) -> dict:
    now = now or timezone.now()
    result = {"stale_failed": 0, "requeued": 0}
    cutoff = now - dt.timedelta(seconds=settings.LOGSVC_HEARTBEAT_TIMEOUT)
    stale = GenerationJob.objects.filter(status__in=[JobStatus.RUNNING, JobStatus.PACKAGING], heartbeat_at__lt=cutoff)
    for job in stale:
        if fail_job(job.id, "生成ワーカーの停止を検出しました(ハートビート途絶)。", attempt_id=job.attempt_id):
            result["stale_failed"] += 1
            if job.attempt_id:
                shutil.rmtree(storage.attempt_dir(job.attempt_id), ignore_errors=True)
            _safe_delete_job_files(job.id)

    for job in GenerationJob.objects.filter(status=JobStatus.QUEUED, enqueue_failed=True):
        enqueue(job.id)
        result["requeued"] += 1

    # Redis消失などでキューが空になり、待機ジョブが取り残された場合の回収
    queued = GenerationJob.objects.filter(
        status=JobStatus.QUEUED, enqueue_failed=False, enqueued_at__lt=now - dt.timedelta(minutes=2)
    )
    running = GenerationJob.objects.filter(status__in=[JobStatus.RUNNING, JobStatus.PACKAGING]).exists()
    if queued.exists() and not running and _broker_queue_length() == 0:
        for job in queued.order_by("created_at"):
            enqueue(job.id)
            result["requeued"] += 1
    return result


def sweep_orphans(now=None) -> int:
    """実行中でない試行の一時ディレクトリ、DB上で完了していないジョブの保存ディレクトリを回収する。"""
    now = now or timezone.now()
    grace = settings.LOGSVC_ORPHAN_GRACE_SECONDS
    removed = 0
    active_attempts = {
        str(a)
        for a in GenerationJob.objects.filter(status__in=[JobStatus.RUNNING, JobStatus.PACKAGING]).values_list("attempt_id", flat=True)
    }
    work = storage.work_root()
    if work.exists():
        for d in work.iterdir():
            if d.name in active_attempts or now.timestamp() - d.stat().st_mtime < grace:
                continue
            shutil.rmtree(d, ignore_errors=True)
            removed += 1
    keep = {
        str(i)
        for i in GenerationJob.objects.filter(
            Q(status__in=[JobStatus.COMPLETED, JobStatus.PACKAGING])
            | Q(status=JobStatus.EXPIRED) & ~Q(file_deletion_status=DeletionStatus.DELETED)
        ).values_list("id", flat=True)
    }
    backend = storage.get_storage()
    for job_id, mtime in list(backend.iter_job_ids()):
        if job_id in keep or now.timestamp() - mtime < grace:
            continue
        _safe_delete_job_files(job_id)
        removed += 1
    return removed


def purge_history(now=None) -> int:
    now = now or timezone.now()
    cutoff = now - dt.timedelta(days=settings.LOGSVC_JOB_HISTORY_DAYS)
    qs = GenerationJob.objects.filter(
        created_at__lt=cutoff, status__in=[JobStatus.FAILED, JobStatus.EXPIRED]
    ).filter(file_deletion_status__in=[DeletionStatus.NONE, DeletionStatus.DELETED])
    count, _ = qs.delete()
    return count


def run_maintenance(now=None) -> dict:
    now = now or timezone.now()
    summary = {"reconcile": reconcile_jobs(now), "expired": expire_jobs(now)}
    try:
        storage.check_marker()
        storage.get_storage().ensure_ready()
    except storage.StorageUnavailable as exc:
        # HDD未マウント時に削除を進めると「見つからない=削除済み」と誤記録し、実ファイルが残る。
        # 取得不可(期限切れ)への更新だけ行い、物理削除・孤立ファイル回収は保存領域の復旧後に行う。
        logger.error("storage unavailable, skip file deletion: %s", exc)
        summary["storage_unavailable"] = str(exc)
        return summary
    summary["deleted"], summary["delete_failed"] = delete_expired_files(now)
    summary["orphans"] = sweep_orphans(now)
    summary["purged"] = purge_history(now)
    return summary
