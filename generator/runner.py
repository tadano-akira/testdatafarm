"""ジョブ制御プロセス側の生成処理(仕様書第8節・第11.2〜11.4節)。

- 時間帯単位のタスクを ProcessPoolExecutor(max_workers=3) で並列に処理する。処理は3段階。
  1. サイズ計算: 各時間のCSVのバイト数を求め、日別CSV内の書き込み位置を決める。
  2. 書き込み: 日別CSVを確保し、各ワーカーが担当位置へ直接書き込む(HDDへの書き込みは1回)。
  3. 圧縮: 日別CSVを1回だけ読み、ZIPへの書き込みと SHA-256・CRC32 の計算を同時に行う。
- 同時に実行するタスクは最大 workers 件に制限する。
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
import sys
import time
import zipfile
import zlib
from dataclasses import dataclass, field, replace
from decimal import Decimal
from pathlib import Path
from typing import Callable, Iterable, Iterator, TypeVar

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
from .core import CSV_COLUMNS_BASE, HourResult, HourTask, RowSpec, csv_field, measure_hour, write_hour

MANIFEST_NAME = "generation_manifest.json"
_THREAD_ENV_VARS = ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS")

ProgressCallback = Callable[[str, int], None]  # (phase, generated_rows)
_READ_BLOCK = 8 * 1024 * 1024  # HDDの順次読み込みに向く大きめのブロック
_T = TypeVar("_T")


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


def _kill_pool(executor: cf.ProcessPoolExecutor) -> None:
    """実行中の子プロセスも含めて停止する(shutdownだけでは実行中タスクは止まらない)。"""
    processes = list(getattr(executor, "_processes", {}).values())
    executor.shutdown(wait=False, cancel_futures=True)
    for proc in processes:
        if proc.is_alive():
            proc.terminate()
    for proc in processes:
        proc.join(timeout=10)


def _timeout(options: RunOptions) -> float | None:
    if options.deadline is None:
        return None
    return max(0.0, options.deadline - time.monotonic())


def _check_deadline(options: RunOptions) -> None:
    if options.deadline is not None and time.monotonic() > options.deadline:
        raise GenerationAborted("実行時間上限に達したため生成を中断しました。")


def _run_bounded(executor: cf.ProcessPoolExecutor, fn: Callable[[HourTask], _T], tasks: Iterable[HourTask], options: RunOptions) -> Iterator[_T]:
    """同時実行を workers 件に抑えてタスクを流し、完了した順に結果を返す。"""
    task_iter = iter(tasks)
    pending: set[cf.Future] = set()
    while True:
        while len(pending) < options.workers:
            task = next(task_iter, None)
            if task is None:
                break
            pending.add(executor.submit(fn, task))
        if not pending:
            return
        done, pending = cf.wait(pending, timeout=_timeout(options), return_when=cf.FIRST_COMPLETED)
        if not done:
            raise GenerationAborted("実行時間上限に達したため生成を中断しました。")
        for future in done:
            yield future.result()


def _preallocate(path: Path, size: int) -> None:
    """日別CSVの領域を先に確保する。容量不足を書き込み前に検出し、HDD上の断片化も減らす。"""
    with open(path, "r+b") as f:
        if hasattr(os, "posix_fallocate"):
            try:
                os.posix_fallocate(f.fileno(), 0, size)
                return
            except OSError as exc:
                if exc.errno == 28:  # ENOSPC
                    raise
        f.truncate(size)


def run_generation(
    config: GenerationConfig,
    seed: int,
    work_dir: Path,
    options: RunOptions = RunOptions(),
    progress: ProgressCallback | None = None,
) -> GenerationResult:
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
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
            out_path=str(work_dir / csv_filename(date)),
            spec=spec,
        )
        for d, date in enumerate(dates)
        for h in range(24)
        if counts[h] > 0
    ]

    for var in _THREAD_ENV_VARS:  # 子プロセスへ継承させる
        os.environ[var] = "1"

    progress("running", 0)
    ctx = multiprocessing.get_context(options.mp_start_method)
    executor = cf.ProcessPoolExecutor(max_workers=options.workers, mp_context=ctx)
    try:
        # 1. サイズ計算: 各時間のバイト数から、日別CSV内の書き込み位置を決める
        sizes: dict[tuple[int, int], int] = {}
        for size in _run_bounded(executor, measure_hour, tasks, options):
            sizes[(size.day_index, size.hour)] = size.bytes
        day_sizes = [len(header)] * len(dates)
        placed: list[HourTask] = []
        for task in tasks:  # tasks は日付・時間の昇順
            key = (task.day_index, task.hour)
            placed.append(replace(task, offset=day_sizes[task.day_index], expected_bytes=sizes[key]))
            day_sizes[task.day_index] += sizes[key]
        for d, date in enumerate(dates):
            path = work_dir / csv_filename(date)
            with open(path, "wb") as f:
                f.write(header)
            _preallocate(path, day_sizes[d])

        # 2. 書き込み: 各ワーカーが日別CSVの担当位置へ直接書き込む
        results: list[HourResult] = []
        rows_done = 0
        for res in _run_bounded(executor, write_hour, placed, options):
            expected_rows = counts[res.hour]
            if res.rows != expected_rows:
                raise RuntimeError(f"件数不一致: day={res.day_index} hour={res.hour} expected={expected_rows} actual={res.rows}")
            results.append(res)
            rows_done += res.rows
            progress("running", rows_done)
    except BaseException:
        _kill_pool(executor)
        raise
    else:
        executor.shutdown(wait=True)

    for d, date in enumerate(dates):
        actual = (work_dir / csv_filename(date)).stat().st_size
        if actual != day_sizes[d]:
            raise RuntimeError(f"日別CSVのサイズが一致しません: {csv_filename(date)} expected={day_sizes[d]} actual={actual}")

    totals, status_counts, endpoint_counts, daily_rows = _aggregate(config, dates, results)

    # 3. 圧縮: 日別CSVを1回だけ読み、ZIPへの書き込みとハッシュ計算を同時に行う
    progress("packaging", totals["rows"])
    stats = _build_stats(config, counts, totals, status_counts, endpoint_counts, daily_rows)
    zip_name = zip_filename(config)
    files: list[OutputFile] = []
    with zipfile.ZipFile(
        work_dir / zip_name, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True, compresslevel=options.zip_compresslevel
    ) as zf:
        for d, date in enumerate(dates):
            name = csv_filename(date)
            sha256 = _zip_csv(zf, work_dir / name, name, day_sizes[d])
            files.append(OutputFile("csv", name, day_sizes[d], sha256, target_date=date))
            _check_deadline(options)
        manifest = _build_manifest(config, seed, options, stats, files)
        manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        zf.writestr(MANIFEST_NAME, manifest_bytes)
    (work_dir / MANIFEST_NAME).write_bytes(manifest_bytes)
    files.append(OutputFile("manifest", MANIFEST_NAME, len(manifest_bytes), hashlib.sha256(manifest_bytes).hexdigest()))
    _check_deadline(options)
    files.append(OutputFile("zip", zip_name, (work_dir / zip_name).stat().st_size, _sha256_file(work_dir / zip_name)))

    return GenerationResult(files=files, total_rows=totals["rows"], stats=stats, manifest=manifest)


def _aggregate(config: GenerationConfig, dates: list[dt.date], results: list[HourResult]):
    totals = {"rows": 0, "normal_errors": 0, "spikes": 0, "spike_errors": 0}
    status_counts: dict[int, int] = {}
    endpoint_counts = [0] * len(config.endpoints)
    per_day = [{"rows": 0, "normal_errors": 0, "spikes": 0, "spike_errors": 0, "status": {}} for _ in dates]
    for res in results:
        day = per_day[res.day_index]
        for key in totals:
            totals[key] += getattr(res, key)
            day[key] += getattr(res, key)
        for code, c in res.status_counts.items():
            status_counts[code] = status_counts.get(code, 0) + c
            day["status"][code] = day["status"].get(code, 0) + c
        for i, c in enumerate(res.endpoint_counts):
            endpoint_counts[i] += c
    daily_rows = [
        {
            "date": date.isoformat(),
            "rows": day["rows"],
            "normal_errors": day["normal_errors"],
            "spikes": day["spikes"],
            "spike_errors": day["spike_errors"],
            "status_counts": {str(k): v for k, v in sorted(day["status"].items())},
        }
        for date, day in zip(dates, per_day)
    ]
    return totals, status_counts, endpoint_counts, daily_rows


def _zip_csv(zf: zipfile.ZipFile, path: Path, arcname: str, size: int) -> str:
    """CSVを1回読みながらZIPへ書き込み、SHA-256を返す。ZIP内のCRC・サイズとも照合する。"""
    hasher = hashlib.sha256()
    crc = 0
    with open(path, "rb") as src, zf.open(arcname, "w", force_zip64=size >= zipfile.ZIP64_LIMIT) as dst:
        while block := src.read(_READ_BLOCK):
            hasher.update(block)
            crc = zlib.crc32(block, crc)
            dst.write(block)
    info = zf.getinfo(arcname)
    if info.CRC != crc or info.file_size != size:
        raise RuntimeError(f"ZIP内容の検証に失敗しました: {arcname}")
    return hasher.hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while block := f.read(_READ_BLOCK):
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
