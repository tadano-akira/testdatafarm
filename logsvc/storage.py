"""生成ファイルの保存領域(仕様書第10・13節)。

2種類の領域を扱う。
- 作業領域(LOGSVC_WORK_DIR): 生成中のCSV・ZIPを置くローカルディスク。常にローカル。
- 保存先(バックエンド): 完成ファイルの置き場。LOGSVC_STORAGE_BACKEND で切り替える。
  現在は LocalStorage(HDD等のローカルディスク)のみ。S3等を追加する場合は
  StorageBackend と同じメソッドを持つクラスを実装し、設定でクラスのパスを指定する。

保存キーはサーバーがUUIDから生成し("jobs/<job_id>/<filename>")、ユーザー入力をパスへ直接使わない。
キーはオブジェクトストレージのキーとしてもそのまま使える形式にしている。
"""

from __future__ import annotations

import os
import shutil
import uuid
from pathlib import Path
from typing import Iterator, Protocol

from django.conf import settings
from django.http import FileResponse, Http404, HttpResponse
from django.utils.module_loading import import_string

JOBS_PREFIX = "jobs"


class StorageUnavailable(RuntimeError):
    """保存領域が使えない(HDD未マウント等)。書き込みを始める前に検出する。"""


# ---------------------------------------------------------------------------
# 作業領域(ローカル)
# ---------------------------------------------------------------------------


def work_root() -> Path:
    return Path(settings.LOGSVC_WORK_DIR)


def attempt_dir(attempt_id: uuid.UUID) -> Path:
    return work_root() / str(attempt_id)


def check_marker() -> None:
    """HDDのマウント確認。

    マウントに失敗すると、マウントポイント(SSD上の空ディレクトリ)へ書き込んでしまう。
    HDD側に置いた目印ファイルが見えない場合は、書き込みを始めずに停止する。
    """
    marker = settings.LOGSVC_STORAGE_MARKER_PATH
    if marker and not Path(marker).is_file():
        raise StorageUnavailable(
            f"保存領域の目印ファイル {marker} が見つかりません。HDDがマウントされているか確認してください。"
        )


def ensure_work_ready() -> None:
    check_marker()
    root = work_root()
    root.mkdir(parents=True, exist_ok=True)
    if not os.access(root, os.W_OK):
        raise StorageUnavailable(f"作業領域 {root} に書き込めません。")


def free_bytes() -> int:
    """作業領域のあるファイルシステムの空き容量。生成時の容量判定に使う。"""
    root = work_root()
    root.mkdir(parents=True, exist_ok=True)
    return shutil.disk_usage(root).free


def job_prefix(job_id: uuid.UUID | str) -> str:
    return f"{JOBS_PREFIX}/{job_id}"


def job_key(job_id: uuid.UUID | str, filename: str) -> str:
    return f"{job_prefix(job_id)}/{filename}"


# ---------------------------------------------------------------------------
# 保存先バックエンド
# ---------------------------------------------------------------------------


class StorageBackend(Protocol):
    #: 完成ファイルが作業領域と同じローカルディスクを消費するか(容量予約の計算に使う)
    uses_local_disk: bool

    def ensure_ready(self) -> None:
        """書き込み可能か確認する。使えない場合は StorageUnavailable。"""

    def store(self, key: str, local_path: Path) -> None:
        """作業領域の完成ファイルを保存先へ確定させる。成功後、local_path は残っていなくてよい。"""

    def exists(self, key: str) -> bool: ...

    def delete(self, key: str) -> None:
        """冪等な削除。既に存在しないキーも成功として扱う。"""

    def delete_prefix(self, prefix: str) -> None:
        """プレフィックス配下をすべて削除する(冪等)。"""

    def iter_job_ids(self) -> Iterator[tuple[str, float]]:
        """保存先にあるジョブIDと最終更新時刻(epoch秒)。孤立ファイルの回収に使う。"""

    def download_response(self, key: str, filename: str, content_type: str) -> HttpResponse:
        """認可済みのダウンロード要求に対するレスポンス。"""


class LocalStorage:
    """ローカルディスク(個人サーバー では HDD)に保存する。

    作業領域と同じファイルシステムに置くと、確定処理がリネームだけで終わる。
    配信は nginx の内部転送(X-Accel-Redirect)を使い、未設定時はDjangoが直接返す。
    """

    uses_local_disk = True

    def __init__(self, root: Path | str | None = None, x_accel_prefix: str | None = None):
        self.root = Path(root if root is not None else settings.LOGSVC_DATA_DIR)
        self.x_accel_prefix = settings.LOGSVC_X_ACCEL_REDIRECT_PREFIX if x_accel_prefix is None else x_accel_prefix

    def path_for_key(self, key: str) -> Path:
        root = self.root.resolve()
        path = (root / key).resolve()
        if root not in path.parents:
            raise ValueError(f"保存キーが保存領域外を指しています: {key}")
        return path

    def ensure_ready(self) -> None:
        check_marker()
        self.root.mkdir(parents=True, exist_ok=True)
        if not os.access(self.root, os.W_OK):
            raise StorageUnavailable(f"保存領域 {self.root} に書き込めません。")

    def store(self, key: str, local_path: Path) -> None:
        dest = self.path_for_key(key)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(local_path), str(dest))  # 同一ファイルシステムならリネーム

    def exists(self, key: str) -> bool:
        return self.path_for_key(key).is_file()

    def delete(self, key: str) -> None:
        try:
            os.remove(self.path_for_key(key))
        except FileNotFoundError:
            pass

    def delete_prefix(self, prefix: str) -> None:
        path = self.path_for_key(prefix)
        if path.exists():
            shutil.rmtree(path)

    def iter_job_ids(self) -> Iterator[tuple[str, float]]:
        jobs_dir = self.root / JOBS_PREFIX
        if not jobs_dir.exists():
            return
        for d in jobs_dir.iterdir():
            if d.is_dir():
                yield d.name, d.stat().st_mtime

    def download_response(self, key: str, filename: str, content_type: str) -> HttpResponse:
        if self.x_accel_prefix:
            # 認可はDjangoで行い、大容量の転送はリバースプロキシの内部転送に任せる
            response = HttpResponse(content_type=content_type)
            response["X-Accel-Redirect"] = self.x_accel_prefix.rstrip("/") + "/" + key
            response["X-Accel-Buffering"] = "no"
            response["Content-Disposition"] = f'attachment; filename="{filename}"'
            return response
        path = self.path_for_key(key)
        if not path.is_file():
            raise Http404
        return FileResponse(open(path, "rb"), as_attachment=True, filename=filename, content_type=content_type)


def get_storage() -> StorageBackend:
    """設定に従って保存先バックエンドを返す。"""
    backend = settings.LOGSVC_STORAGE_BACKEND
    cls = LocalStorage if backend in ("", "local") else import_string(backend)
    return cls()
