"""Webアプリのテスト(仕様書第16節 A12〜A17, A19)。"""

from __future__ import annotations

import datetime as dt
import uuid

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.core import mail
from django.urls import reverse
from django.utils import timezone

from generator.config import GenerationConfig, default_config_dict
from logsvc import services, storage
from logsvc.models import DeletionStatus, FileKind, GenerationJob, GenerationPreset, JobStatus, ServiceSetting

pytestmark = pytest.mark.django_db


def make_user(email="user@example.com", verified=True):
    user = get_user_model().objects.create_user(username=email.split("@")[0], email=email, password="x-password-123")
    EmailAddress.objects.create(user=user, email=email, verified=verified, primary=True)
    return user


def small_config(**overrides) -> GenerationConfig:
    data = default_config_dict(dt.date(2026, 6, 1))
    data.update({"avg_requests_per_hour": 10, "num_days": 1})
    data.update(overrides)
    return GenerationConfig.from_dict(data)


def form_post(config: GenerationConfig | None = None, **extra) -> dict:
    """ConditionForms が受け取るPOSTデータを組み立てる。"""
    cfg = (config or small_config()).to_dict()
    data = {k: cfg[k] if cfg[k] is not None else "" for k in ("avg_requests_per_hour", "start_date", "num_days", "error_rate_percent", "spike_rate_percent", "base_url", "seed")}
    for key, prefix in (("time_bands", "bands"), ("endpoints", "endpoints"), ("error_statuses", "errors")):
        rows = cfg[key]
        data[f"{prefix}-TOTAL_FORMS"] = len(rows)
        data[f"{prefix}-INITIAL_FORMS"] = 0
        for i, row in enumerate(rows):
            for k, v in row.items():
                data[f"{prefix}-{i}-{k}"] = v
    data.update(extra)
    return data


@pytest.fixture
def user():
    return make_user()


@pytest.fixture
def client_user(client, user):
    client.force_login(user)
    return client


def run_job_now(job: GenerationJob) -> GenerationJob:
    assert services.execute_job(job.id) == "completed"
    job.refresh_from_db()
    return job


# ---- A12 認証 ----


def test_anonymous_redirected_to_login(client):
    resp = client.get(reverse("logsvc:mypage"))
    assert resp.status_code == 302 and "/accounts/login/" in resp["Location"]


def test_unverified_user_cannot_generate(client):
    user = make_user("unverified@example.com", verified=False)
    client.force_login(user)
    resp = client.post(reverse("logsvc:job_create"), form_post(submit_token=str(uuid.uuid4())))
    assert GenerationJob.objects.count() == 0
    assert resp.status_code == 200  # 確認メール送信の案内画面
    assert len(mail.outbox) == 1


def test_signup_requires_email_confirmation(client):
    resp = client.post(
        reverse("account_signup"),
        {"email": "new@example.com", "password1": "Very-secret-pass-1", "password2": "Very-secret-pass-1"},
    )
    assert resp.status_code == 302
    assert len(mail.outbox) == 1
    assert not EmailAddress.objects.get(email="new@example.com").verified
    resp = client.get(reverse("logsvc:mypage"))
    assert resp.status_code == 302  # 未確認のためログイン状態にならない


# ---- 条件入力・生成・ダウンロード ----


def test_preview_shows_counts(client_user):
    resp = client_user.post(reverse("logsvc:job_preview"), form_post())
    assert resp.status_code == 200
    assert resp.context["preview"].total_requests == 240
    assert "この条件で生成する" in resp.content.decode()


def test_invalid_input_rerenders_with_errors(client_user):
    data = form_post(avg_requests_per_hour="100001", **{"endpoints-0-path": "/abs"})
    resp = client_user.post(reverse("logsvc:job_preview"), data)
    assert resp.status_code == 400
    forms = resp.context["forms"]
    assert "avg_requests_per_hour" in forms.basic.errors
    assert "path" in forms.endpoints.forms[0].errors


def test_create_job_runs_and_downloads(client_user, django_capture_on_commit_callbacks):
    token = str(uuid.uuid4())
    with django_capture_on_commit_callbacks(execute=True):
        resp = client_user.post(reverse("logsvc:job_create"), form_post(submit_token=token))
    job = GenerationJob.objects.get()
    assert resp.status_code == 302 and str(job.id) in resp["Location"]
    job.refresh_from_db()
    assert job.status == JobStatus.COMPLETED, job.error_summary
    assert job.generated_rows == 240
    assert job.expires_at - job.completed_at == dt.timedelta(hours=24)
    kinds = sorted(f.kind for f in job.files.all())
    assert kinds == ["csv", "manifest", "zip"]

    csv_file = job.files.get(kind=FileKind.CSV)
    resp = client_user.get(reverse("logsvc:file_download", args=[csv_file.id]))
    assert resp.status_code == 200
    body = b"".join(resp.streaming_content).decode()
    assert body.startswith("timestamp,method,path,status_code,response_time_ms,url\n")
    assert body.count("\n") == 241

    # 二重送信は同じジョブにまとめる
    resp = client_user.post(reverse("logsvc:job_create"), form_post(submit_token=token))
    assert GenerationJob.objects.count() == 1


def test_x_accel_redirect(client_user, user, settings):
    settings.LOGSVC_X_ACCEL_REDIRECT_PREFIX = "/protected-files/"
    job = run_job_now(services.create_job(user, small_config(), submit_token=uuid.uuid4()))
    f = job.files.get(kind=FileKind.ZIP)
    resp = client_user.get(reverse("logsvc:file_download", args=[f.id]))
    assert resp["X-Accel-Redirect"] == f"/protected-files/{f.storage_key}"


# ---- A13 所有者 ----


def test_other_users_resources_are_404(client, user):
    job = run_job_now(services.create_job(user, small_config(), submit_token=uuid.uuid4()))
    preset = GenerationPreset.objects.create(owner=user, name="p", schema_version=1, config=small_config().to_dict())
    other = make_user("other@example.com")
    client.force_login(other)
    f = job.files.first()
    assert client.get(reverse("logsvc:job_detail", args=[job.id])).status_code == 404
    assert client.get(reverse("logsvc:job_status", args=[job.id])).status_code == 404
    assert client.get(reverse("logsvc:file_download", args=[f.id])).status_code == 404
    assert client.post(reverse("logsvc:job_regenerate", args=[job.id])).status_code == 404
    assert client.get(reverse("logsvc:preset_edit", args=[preset.id])).status_code == 404
    assert client.post(reverse("logsvc:preset_delete", args=[preset.id])).status_code == 404
    assert client.get(reverse("logsvc:job_new") + f"?preset={preset.id}").status_code == 404
    assert client.get(reverse("logsvc:job_new") + f"?from_job={job.id}").status_code == 404
    assert GenerationPreset.objects.filter(pk=preset.id).exists()


# ---- A14 保存条件 ----


def test_preset_save_edit_does_not_change_job(client_user, user):
    resp = client_user.post(reverse("logsvc:preset_list"), form_post(preset_name="毎日テスト"))
    assert resp.status_code == 302
    preset = GenerationPreset.objects.get(owner=user, name="毎日テスト")
    job = services.create_job(user, GenerationConfig.from_dict(preset.config), submit_token=uuid.uuid4(), preset=preset)
    snapshot = dict(job.config_snapshot)

    resp = client_user.post(reverse("logsvc:preset_edit", args=[preset.id]), form_post(small_config(avg_requests_per_hour=99), preset_name="毎日テスト"))
    assert resp.status_code == 302
    preset.refresh_from_db()
    assert preset.config["avg_requests_per_hour"] == 99
    job.refresh_from_db()
    assert job.config_snapshot == snapshot

    client_user.post(reverse("logsvc:preset_duplicate", args=[preset.id]))
    assert GenerationPreset.objects.filter(owner=user).count() == 2
    client_user.post(reverse("logsvc:preset_delete", args=[preset.id]))
    job.refresh_from_db()
    assert job.preset is None and job.config_snapshot == snapshot

    resp = client_user.get(reverse("logsvc:job_new") + f"?from_job={job.id}")
    assert resp.status_code == 200


def test_preset_name_required_and_unique(client_user):
    resp = client_user.post(reverse("logsvc:preset_list"), form_post(preset_name=""))
    assert resp.status_code == 400
    client_user.post(reverse("logsvc:preset_list"), form_post(preset_name="a"))
    resp = client_user.post(reverse("logsvc:preset_list"), form_post(preset_name="a"))
    assert resp.status_code == 400 and GenerationPreset.objects.count() == 1


# ---- A15 期限 ----


def test_expiry_blocks_download_and_deletes_files(client_user, user):
    job = run_job_now(services.create_job(user, small_config(), submit_token=uuid.uuid4()))
    f = job.files.get(kind=FileKind.ZIP)
    path = storage.get_storage().path_for_key(f.storage_key)
    assert path.exists()

    # 削除処理が動く前でも、期限を過ぎたら取得不可
    GenerationJob.objects.filter(pk=job.pk).update(expires_at=timezone.now() - dt.timedelta(seconds=1))
    assert client_user.get(reverse("logsvc:file_download", args=[f.id])).status_code == 410

    summary = services.run_maintenance()
    assert summary["expired"] == 1 and summary["deleted"] == 1
    job.refresh_from_db()
    assert job.status == JobStatus.EXPIRED and job.file_deletion_status == DeletionStatus.DELETED
    assert not path.exists()
    assert client_user.get(reverse("logsvc:file_download", args=[f.id])).status_code == 410
    # 条件は残り、再生成できる
    assert job.config_snapshot["avg_requests_per_hour"] == 10


def test_regenerate_same_seed_reproduces(client_user, user, django_capture_on_commit_callbacks):
    job = run_job_now(services.create_job(user, small_config(), submit_token=uuid.uuid4()))
    with django_capture_on_commit_callbacks(execute=True):
        client_user.post(reverse("logsvc:job_regenerate", args=[job.id]), {"mode": "same_seed", "submit_token": str(uuid.uuid4())})
    new_job = GenerationJob.objects.exclude(pk=job.pk).get()
    assert new_job.seed == job.seed and new_job.status == JobStatus.COMPLETED
    sha = lambda j: sorted(f.sha256 for f in j.files.filter(kind=FileKind.CSV))  # noqa: E731
    assert sha(new_job) == sha(job)


# ---- A16 障害 ----


def test_duplicate_delivery_does_not_rerun(user):
    job = run_job_now(services.create_job(user, small_config(), submit_token=uuid.uuid4()))
    assert services.execute_job(job.id) == "skipped"
    assert job.files.count() == 3


def test_stale_heartbeat_marks_failed_and_releases_quota(user):
    job = services.create_job(user, small_config(), submit_token=uuid.uuid4())
    GenerationJob.objects.filter(pk=job.pk).update(
        status=JobStatus.RUNNING, attempt_id=uuid.uuid4(), heartbeat_at=timezone.now() - dt.timedelta(hours=1)
    )
    services.reconcile_jobs()
    job.refresh_from_db()
    assert job.status == JobStatus.FAILED and job.quota_released and job.reserved_bytes == 0


def test_generation_failure_publishes_nothing(user, monkeypatch):
    job = services.create_job(user, small_config(), submit_token=uuid.uuid4())

    def boom(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(services, "run_generation", boom)
    assert services.execute_job(job.id) == "failed"
    job.refresh_from_db()
    assert job.status == JobStatus.FAILED and job.files.count() == 0 and job.quota_released
    assert not storage.get_storage().path_for_key(storage.job_prefix(job.id)).exists()


# ---- A19 利用枠 ----


def test_user_active_limit(user):
    services.create_job(user, small_config(), submit_token=uuid.uuid4())
    with pytest.raises(services.SubmissionRejected) as info:
        services.create_job(user, small_config(), submit_token=uuid.uuid4())
    assert info.value.reason == "user_active_limit"


def test_daily_row_quota_and_release_once(user, settings):
    settings.LOGSVC_USER_DAILY_ROW_QUOTA = 300
    job = services.create_job(user, small_config(), submit_token=uuid.uuid4())  # 240行
    services.fail_job(job.id, "test")
    services.fail_job(job.id, "test")  # 二重解放しない
    job = services.create_job(user, small_config(), submit_token=uuid.uuid4())
    run_job_now(job)
    with pytest.raises(services.SubmissionRejected) as info:
        services.create_job(user, small_config(), submit_token=uuid.uuid4())
    assert info.value.reason == "user_row_quota"


def test_service_suspended(user):
    ServiceSetting.objects.update_or_create(pk=1, defaults={"accepting_jobs": False, "suspend_message": "メンテナンス中"})
    with pytest.raises(services.SubmissionRejected) as info:
        services.create_job(user, small_config(), submit_token=uuid.uuid4())
    assert info.value.reason == "suspended"


def test_disk_capacity_reservation(user, settings, monkeypatch):
    monkeypatch.setattr(storage, "free_bytes", lambda: 10_000)
    with pytest.raises(services.SubmissionRejected) as info:
        services.create_job(user, small_config(), submit_token=uuid.uuid4())
    assert info.value.reason == "disk_full"


def test_strict_hourly_cap(user, settings):
    settings.LOGSVC_STRICT_HOURLY_CAP = True
    cfg = small_config(avg_requests_per_hour=100_000, time_bands=[{"kind": "on_peak", "start": 12, "end": 13, "percent": "10"}])
    preview = services.build_preview(cfg)
    assert preview.errors
    with pytest.raises(services.SubmissionRejected):
        services.create_job(user, cfg, submit_token=uuid.uuid4())


def test_purge_old_history(user):
    job = services.create_job(user, small_config(), submit_token=uuid.uuid4())
    services.fail_job(job.id, "x")
    GenerationJob.objects.filter(pk=job.pk).update(created_at=timezone.now() - dt.timedelta(days=91))
    services.run_maintenance()
    assert not GenerationJob.objects.filter(pk=job.pk).exists()


# ---- 新規登録の停止・確認済みユーザー作成 ----


def test_signup_closed(client, settings):
    settings.ACCOUNT_SIGNUP_OPEN = False
    resp = client.post(reverse("account_signup"), {"email": "x@example.com", "password1": "Very-secret-pass-1", "password2": "Very-secret-pass-1"})
    assert not get_user_model().objects.filter(email="x@example.com").exists()
    assert "新規登録" not in client.get(reverse("account_login")).content.decode().split("<main>")[0]


def test_create_verified_user_command(client, monkeypatch):
    from django.core.management import call_command

    monkeypatch.setattr("getpass.getpass", lambda prompt="": "Very-secret-pass-1")
    call_command("create_verified_user", "Admin@Example.com", "--superuser")
    user = get_user_model().objects.get(email="admin@example.com")
    assert user.is_superuser and EmailAddress.objects.get(user=user).verified
    assert client.login(username="admin@example.com", password="Very-secret-pass-1")
    assert client.get(reverse("logsvc:mypage")).status_code == 200
