"""非公開ファイル領域(仕様書第10・13節)。

保存先キーはサーバーがUUIDから生成し、ユーザー入力をパスへ直接使わない。
将来オブジェクトストレージへ切り替える場合は、このモジュールの関数を差し替える。
"""

from __future__ import annotations

import os
import shutil
import uuid
from pathlib import Path

from django.conf import settings


def data_root() -> Path:
    return Path(settings.LOGSVC_DATA_DIR)


def work_root() -> Path:
    return Path(settings.LOGSVC_WORK_DIR)


def attempt_dir(attempt_id: uuid.UUID) -> Path:
    return work_root() / str(attempt_id)


def job_prefix(job_id: uuid.UUID) -> str:
    return f"jobs/{job_id}"


def path_for_key(key: str) -> Path:
    root = data_root().resolve()
    path = (root / key).resolve()
    if root not in path.parents:
        raise ValueError(f"保存キーが保存領域外を指しています: {key}")
    return path


def finalize(work_dir: Path, job_id: uuid.UUID, filenames: list[str]) -> dict[str, str]:
    """作業ディレクトリの完成ファイルを保存領域へ確定させ、ファイル名→保存キーを返す。"""
    prefix = job_prefix(job_id)
    dest_dir = path_for_key(prefix)
    dest_dir.mkdir(parents=True, exist_ok=True)
    keys = {}
    for name in filenames:
        key = f"{prefix}/{name}"
        shutil.move(str(work_dir / name), str(path_for_key(key)))
        keys[name] = key
    return keys


def delete_key(key: str) -> None:
    """冪等な削除。既に存在しないファイルも成功として扱う。"""
    try:
        os.remove(path_for_key(key))
    except FileNotFoundError:
        pass


def delete_job_dir(job_id: uuid.UUID) -> None:
    path = path_for_key(job_prefix(job_id))
    if path.exists():
        shutil.rmtree(path)


def free_bytes() -> int:
    root = data_root()
    root.mkdir(parents=True, exist_ok=True)
    return shutil.disk_usage(root).free
