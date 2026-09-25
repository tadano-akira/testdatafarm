"""ジョブ制御プロセス側の生成処理(仕様書第8節・第11.2〜11.4節)。

- 時間帯単位のタスクを ProcessPoolExecutor(max_workers=3) で並列生成する。
- 実行中+未結合のタスクは最大 workers 件に制限し、日付・時間順にストリーム連結する。
- 連結しながら日別CSVの SHA-256 と CRC32 を計算し、ZIP内容との一致確認に使う。
- 付属JSON(generation_manifest.json)と全日分ZIP(ZIP64対応)を作成する。

すべての成果物は呼び出し側が用意した非公開の作業ディレクトリ内に作る。
公開可能な場所への移動(確定)は呼び出し側の責務とする。
"""

from __future__ import annotations

import concurrent.futures as cf
import datetime as dt
import hashlib
import json
import multiprocessing
import os
import platform
import shutil
import sys
import time
import zipfile
import zlib
from collections import deque
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Callable

import numpy as np

from . import GENERATOR_VERSION, SCHEMA_VERSION, TIMEZONE_LABEL
from .allocation import hourly_counts_for
from .config import (
    CLIENT_ERROR_LOGNORMAL,
    SERVER_ERROR_RESPONSE_TIME_RANGE,
    SPIKE_ERROR_RATIO,
    SPIKE_RESPONSE_TIME_RANGE,
    SUCCESS_LOGNORMAL,
    GenerationConfig,
)
from .core import CSV_COLUMNS_BASE, HourResult, HourTask, RowSpec, csv_field, generate_hour_file

MANIFEST_NAME = "generation_manifest.json"
_THREAD_ENV_VARS = ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS")

ProgressCallback = Callable[[str, int], None]  # (phase, generated_rows)


class GenerationAborted(RuntimeError):
    """実行時間上限の到達など、生成を中断した場合の例外。"""


@dataclass(frozen=True)
class RunOptions:
    workers: int = 3
    chunk_size: int = 50_000
    include_url: bool = True
    zip_compresslevel: int = 6
    deadline: float | None = None  # time.monotonic() 基準の打ち切り時刻
    mp_start_method: str = "spawn"


@dataclass
class OutputFile:
    kind: str  # "csv" / "zip" / "manifest"
    filename: str
    size: int
    sha256: str
    target_date: dt.date | None = None


@dataclass
class GenerationResult:
    files: list[OutputFile]
    total_rows: int
    stats: dict
    manifest: dict = field(repr=False)


def csv_filename(date: dt.date) -> str:
    return f"access_log_{date.isoformat()}.csv"


def zip_filename(config: GenerationConfig) -> str:
    return f"access_logs_{config.start_date.isoformat()}_{config.num_days}d.zip"


def csv_columns(include_url: bool) -> list[str]:
    return list(CSV_COLUMNS_BASE) + (["url"] if include_url else [])


def build_row_spec(config: GenerationConfig, include_url: bool) -> RowSpec:
    base = config.base_url
    return RowSpec(
        endpoint_fields=tuple(f"{e.method},{csv_field(base.build_path(e.path))}" for e in config.endpoints),
        endpoint_suffixes=tuple(
            (f",{csv_field(base.build_url(e.path))}\n" if include_url else "\n") for e in config.endpoints
        ),
        endpoint_probs=tuple(float(e.weight) for e in config.endpoints),
        error_rate=float(config.error_rate),
        spike_rate=float(config.spike_rate),
        error_codes=tuple(s.code for s in config.error_statuses),
        error_probs=tuple(float(s.weight) for s in config.error_statuses),
        spike_error_ratio=float(SPIKE_ERROR_RATIO),
        spike_rt_range=SPIKE_RESPONSE_TIME_RANGE,
        server_error_rt_range=SERVER_ERROR_RESPONSE_TIME_RANGE,
        success_lognormal=SUCCESS_LOGNORMAL,
        client_error_lognormal=CLIENT_ERROR_LOGNORMAL,
    )


def environment_info() -> dict:
    return {
        "python": sys.version.split()[0],
        "numpy": np.__version__,
        "platform": platform.platform(),
    }


def _merge_into(dst, src_path: str, hasher, crc: int) -> tuple[int, int]:
    size = 0
    with open(src_path, "rb") as src:
        while True:
            block = src.read(1024 * 1024)
            if not block:
                break
            dst.write(block)
            hasher.update(block)
            crc = zlib.crc32(block, crc)
            size += len(block)
    return size, crc


def _kill_pool(executor: cf.ProcessPoolExecutor) -> None:
    """実行中の子プロセスも含めて停止する(shutdownだけでは実行中タスクは止まらない)。"""
    processes = list(getattr(executor, "_processes", {}).values())
    executor.shutdown(wait=False, cancel_futures=True)
    for proc in processes:
        if proc.is_alive():
            proc.terminate()
    for proc in processes:
        proc.join(timeout=10)


def run_generation(
    config: GenerationConfig,
    seed: int,
    work_dir: Path,
    options: RunOptions = RunOptions(),
    progress: ProgressCallback | None = None,
) -> GenerationResult:
    work_dir = Path(work_dir)
    parts_dir = work_dir / "parts"
    parts_dir.mkdir(parents=True, exist_ok=True)
    progress = progress or (lambda phase, rows: None)

    counts = hourly_counts_for(config)
    spec = build_row_spec(config, options.include_url)
    dates = config.dates
    header = (",".join(csv_columns(options.include_url)) + "\n").encode("utf-8")

    tasks = [
        HourTask(
            seed=seed,
            day_index=d,
            hour=h,
            date_str=date.isoformat(),
            count=counts[h],
            chunk_size=options.chunk_size,
            out_path=str(parts_dir / f"d{d:02d}_h{h:02d}.part.csv"),
            spec=spec,
        )
        for d, date in enumerate(dates)
        for h in range(24)
        if counts[h] > 0
    ]

    for var in _THREAD_ENV_VARS:  # 子プロセスへ継承させる
        os.environ[var] = "1"

    files: list[OutputFile] = []
    crcs: dict[str, int] = {}
    daily_rows: list[dict] = []
    status_counts: dict[int, int] = {}
    endpoint_counts = [0] * len(config.endpoints)
    totals = {"rows": 0, "normal_errors": 0, "spikes": 0, "spike_errors": 0}

    progress("running", 0)
    ctx = multiprocessing.get_context(options.mp_start_method)
    executor = cf.ProcessPoolExecutor(max_workers=options.workers, mp_context=ctx)
    try:
        task_iter = iter(tasks)
        pending: deque[tuple[HourTask, cf.Future]] = deque()

        def fill() -> None:
            while len(pending) < options.workers:
                task = next(task_iter, None)
                if task is None:
                    return
                pending.append((task, executor.submit(generate_hour_file, task)))

        fill()
        for d, date in enumerate(dates):
            name = csv_filename(date)
            hasher = hashlib.sha256(header)
            crc = zlib.crc32(header)
            size = len(header)
            day_status: dict[int, int] = {}
            day_counts = {"rows": 0, "normal_errors": 0, "spikes": 0, "spike_errors": 0}
            with open(work_dir / name, "wb") as out:
                out.write(header)
                for h in range(24):
                    if counts[h] == 0:
                        continue
                    task, future = pending.popleft()
                    assert (task.day_index, task.hour) == (d, h)
                    timeout = None
                    if options.deadline is not None:
                        timeout = max(0.0, options.deadline - time.monotonic())
                    try:
                        res: HourResult = future.result(timeout=timeout)
                    except cf.TimeoutError as exc:
                        raise GenerationAborted("実行時間上限に達したため生成を中断しました。") from exc
                    if res.rows != task.count:
                        raise RuntimeError(f"件数不一致: day={d} hour={h} expected={task.count} actual={res.rows}")
                    written, crc = _merge_into(out, res.out_path, hasher, crc)
                    size += written
                    os.remove(res.out_path)

                    for key in day_counts:
                        day_counts[key] += getattr(res, key)
                    for code, c in res.status_counts.items():
                        day_status[code] = day_status.get(code, 0) + c
                    for i, c in enumerate(res.endpoint_counts):
                        endpoint_counts[i] += c
                    totals["rows"] += res.rows
                    fill()
                    progress("running", totals["rows"])

            for key in ("normal_errors", "spikes", "spike_errors"):
                totals[key] += day_counts[key]
            for code, c in day_status.items():
                status_counts[code] = status_counts.get(code, 0) + c
            crcs[name] = crc
            files.append(OutputFile("csv", name, size, hasher.hexdigest(), target_date=date))
            daily_rows.append(
                {
                    "date": date.isoformat(),
                    **day_counts,
                    "status_counts": {str(k): v for k, v in sorted(day_status.items())},
                }
            )
    except BaseException:
        _kill_pool(executor)
        raise
    else:
        executor.shutdown(wait=True)
    finally:
        shutil.rmtree(parts_dir, ignore_errors=True)

    progress("packaging", totals["rows"])
    stats = _build_stats(config, counts, totals, status_counts, endpoint_counts, daily_rows)
    manifest = _build_manifest(config, seed, options, stats, files)
    manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    (work_dir / MANIFEST_NAME).write_bytes(manifest_bytes)
    files.append(OutputFile("manifest", MANIFEST_NAME, len(manifest_bytes), hashlib.sha256(manifest_bytes).hexdigest()))

    zip_name = zip_filename(config)
    _write_zip(work_dir / zip_name, work_dir, [f for f in files if f.kind == "csv"], crcs, manifest_bytes, options)
    if options.deadline is not None and time.monotonic() > options.deadline:
        raise GenerationAborted("実行時間上限に達したため生成を中断しました。")
    files.append(OutputFile("zip", zip_name, (work_dir / zip_name).stat().st_size, _sha256_file(work_dir / zip_name)))

    return GenerationResult(files=files, total_rows=totals["rows"], stats=stats, manifest=manifest)


def _write_zip(path: Path, work_dir: Path, csv_files: list[OutputFile], crcs: dict[str, int], manifest: bytes, options: RunOptions) -> None:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True, compresslevel=options.zip_compresslevel) as zf:
        for f in csv_files:
            zf.write(work_dir / f.filename, arcname=f.filename)
        zf.writestr(MANIFEST_NAME, manifest)
    # 日別CSVとZIP内のエントリが一致することをCRC32・サイズで確認する
    with zipfile.ZipFile(path) as zf:
        for f in csv_files:
            info = zf.getinfo(f.filename)
            if info.CRC != crcs[f.filename] or info.file_size != f.size:
                raise RuntimeError(f"ZIP内容の検証に失敗しました: {f.filename}")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _ratio(n: int, d: int) -> float:
    return n / d if d else 0.0


def _build_stats(config, counts, totals, status_counts, endpoint_counts, daily_rows) -> dict:
    rows = totals["rows"]
    final_errors = sum(c for code, c in status_counts.items() if code >= 400)
    e = config.error_rate
    s = config.spike_rate
    r = SPIKE_ERROR_RATIO
    return {
        "total_rows": rows,
        "hourly_counts_per_day": counts,
        "daily": daily_rows,
        "status_counts": {str(k): v for k, v in sorted(status_counts.items())},
        "endpoint_counts": [
            {"method": ep.method, "path": ep.path, "count": c} for ep, c in zip(config.endpoints, endpoint_counts)
        ],
        "normal_errors": totals["normal_errors"],
        "spikes": totals["spikes"],
        "spike_errors": totals["spike_errors"],
        "final_errors": final_errors,
        "observed_rates": {
            "normal_error": _ratio(totals["normal_errors"], rows),
            "spike": _ratio(totals["spikes"], rows),
            "spike_error": _ratio(totals["spike_errors"], rows),
            "final_error": _ratio(final_errors, rows),
        },
        "expected_rates": {
            "normal_error": float(e),
            "spike": float((1 - e) * s),
            "spike_error": float((1 - e) * s * r),
            "final_error": float(e + (1 - e) * s * r),
        },
    }


def _build_manifest(config: GenerationConfig, seed: int, options: RunOptions, stats: dict, files: list[OutputFile]) -> dict:
    return {
        "notice": "本ファイル群は架空のアクセスログです。実際の外部アクセスを観測したログではありません。",
        "synthetic": True,
        "config_schema_version": SCHEMA_VERSION,
        "generator_version": GENERATOR_VERSION,
        "generated_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "timezone": TIMEZONE_LABEL,
        "config": config.to_dict(),
        "fixed_parameters": config.fixed_parameters(),
        "seed": seed,
        "chunk_rule": {"chunk_size": options.chunk_size, "timestamp_allocation": "multinomial_per_second"},
        "environment": environment_info(),
        "csv_format": {
            "encoding": "UTF-8 (BOMなし)",
            "delimiter": ",",
            "line_terminator": "LF",
            "header": True,
            "columns": csv_columns(options.include_url),
        },
        "statistics": stats,
        "files": [
            {
                "filename": f.filename,
                "date": f.target_date.isoformat() if f.target_date else None,
                "size_bytes": f.size,
                "sha256": f.sha256,
                "rows": next((d["rows"] for d in stats["daily"] if f.target_date and d["date"] == f.target_date.isoformat()), None),
            }
            for f in files
            if f.kind == "csv"
        ],
    }


def estimate_row_bytes(config: GenerationConfig, include_url: bool) -> Decimal:
    """1行あたりの平均バイト数を安全側(応答時間5桁)に見積もる。"""
    total_w = sum((e.weight for e in config.endpoints), Decimal(0))
    avg = Decimal(0)
    for e in config.endpoints:
        if e.weight == 0:
            continue
        line = 19 + 1 + len(e.method) + 1 + len(csv_field(config.base_url.build_path(e.path)).encode()) + 1 + 3 + 1 + 5 + 1
        if include_url:
            line += 1 + len(csv_field(config.base_url.build_url(e.path)).encode())
        avg += Decimal(line) * e.weight / total_w
    return avg
