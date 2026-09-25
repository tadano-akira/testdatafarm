"""保存領域のテスト(HDD未マウント時の保護、保存先バックエンドの差し替え)。"""

from __future__ import annotations

import datetime as dt
import shutil
import uuid
from pathlib import Path

import pytest
from django.http import HttpResponseRedirect
from django.urls import reverse
from django.utils import timezone

from logsvc import services, storage
from logsvc.models import DeletionStatus, FileKind, GenerationJob, JobStatus
from tests.test_web import make_user, small_config

pytestmark = pytest.mark.django_db


# ---- HDD未マウント時の保護 ----


@pytest.fixture
def marker(tmp_path, settings):
    path = tmp_path / ".testdatafarm-storage"
    path.write_text("hdd")
    settings.LOGSVC_STORAGE_MARKER_PATH = str(path)
    return path


def test_job_rejected_when_marker_missing(marker):
    marker.unlink()
    with pytest.raises(services.SubmissionRejected) as info:
        services.create_job(make_user(), small_config(), submit_token=uuid.uuid4())
    assert info.value.reason == "storage_unavailable"


def test_worker_fails_without_writing_when_marker_missing(marker):
    job = services.create_job(make_user(), small_config(), submit_token=uuid.uuid4())
    marker.unlink()
    assert services.execute_job(job.id) == "failed"
    job.refresh_from_db()
    assert job.status == JobStatus.FAILED and "保存領域" in job.error_summary
    assert not storage.attempt_dir(job.attempt_id).exists()


def test_maintenance_skips_deletion_when_marker_missing(marker):
    job = services.create_job(make_user(), small_config(), submit_token=uuid.uuid4())
    services.execute_job(job.id)
    GenerationJob.objects.filter(pk=job.pk).update(expires_at=timezone.now() - dt.timedelta(seconds=1))
    marker.unlink()
    summary = services.run_maintenance()
    job.refresh_from_db()
    # 取得不可にはするが、削除済みとは記録しない
    assert job.status == JobStatus.EXPIRED and job.file_deletion_status == DeletionStatus.PENDING
    assert "storage_unavailable" in summary

    marker.write_text("hdd")  # 復旧後に削除される
    services.run_maintenance()
    job.refresh_from_db()
    assert job.file_deletion_status == DeletionStatus.DELETED


# ---- 保存先バックエンドの差し替え(外部ストレージを想定) ----


class FakeRemoteStorage:
    """S3等を模したバックエンド。ローカルディスクを消費せず、ダウンロードは署名付きURLへ転送する想定。"""

    uses_local_disk = False
    objects: dict[str, bytes] = {}

    def ensure_ready(self):
        pass

    def store(self, key, local_path: Path):
        self.objects[key] = Path(local_path).read_bytes()
        Path(local_path).unlink()

    def exists(self, key):
        return key in self.objects

    def delete(self, key):
        self.objects.pop(key, None)

    def delete_prefix(self, prefix):
        for key in [k for k in self.objects if k.startswith(prefix + "/")]:
            del self.objects[key]

    def iter_job_ids(self):
        ids = {k.split("/")[1] for k in self.objects}
        return iter([(i, 0.0) for i in ids])

    def download_response(self, key, filename, content_type):
        return HttpResponseRedirect(f"https://storage.example.com/{key}?signature=dummy")


def test_pluggable_backend_end_to_end(client, settings):
    settings.LOGSVC_STORAGE_BACKEND = "tests.test_storage.FakeRemoteStorage"
    FakeRemoteStorage.objects = {}
    user = make_user()
    client.force_login(user)
    job = services.create_job(user, small_config(), submit_token=uuid.uuid4())
    assert services.execute_job(job.id) == "completed"
    job.refresh_from_db()
    assert job.reserved_bytes == 0  # 完成ファイルはローカルディスクを消費しない
    keys = set(job.files.values_list("storage_key", flat=True))
    assert keys == set(FakeRemoteStorage.objects)
    assert not any(storage.work_root().iterdir())  # 作業領域は片付いている

    f = job.files.get(kind=FileKind.ZIP)
    resp = client.get(reverse("logsvc:file_download", args=[f.id]))
    assert resp.status_code == 302 and resp["Location"].startswith("https://storage.example.com/jobs/")

    GenerationJob.objects.filter(pk=job.pk).update(expires_at=timezone.now() - dt.timedelta(seconds=1))
    services.run_maintenance()
    assert FakeRemoteStorage.objects == {}


def test_local_storage_rejects_path_traversal(tmp_path):
    backend = storage.LocalStorage(root=tmp_path)
    with pytest.raises(ValueError):
        backend.path_for_key("../outside.csv")
