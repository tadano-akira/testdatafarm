#!/usr/bin/env python
"""指定サーバーでの稼働検証用ベンチマーク(仕様書第15.2節)。

Django・DB・キューを使わず、生成コアだけを最大条件で実行し、処理時間・ピークメモリ・出力容量を測定する。

例:
    python scripts/benchmark.py --out /mnt/hdd/testdatafarm/bench                 # 均等配分、最大24,000,000行
    python scripts/benchmark.py --out /mnt/hdd/testdatafarm/bench --pattern peak  # 12時台に100%集中
    python scripts/benchmark.py --out /mnt/hdd/testdatafarm/bench --long-url      # 最大長URL
"""

from __future__ import annotations

import argparse
import datetime as dt
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from generator.config import GenerationConfig, default_config_dict  # noqa: E402
from generator.runner import RunOptions, run_generation  # noqa: E402


def peak_rss_mb() -> dict[str, float] | None:
    try:
        import resource
    except ImportError:  # Windows
        return None
    # Linux の ru_maxrss はKB単位。子プロセスは「最大の1プロセス」の値。
    return {
        "control_process_mb": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024,
        "largest_child_mb": resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / 1024,
    }


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--out", required=True, type=Path, help="出力先(HDD上の検証用ディレクトリ)")
    p.add_argument("--avg", type=int, default=100_000)
    p.add_argument("--days", type=int, default=10)
    p.add_argument("--pattern", choices=["uniform", "peak"], default="uniform")
    p.add_argument("--long-url", action="store_true", help="base URL・相対パスを最大長に近づける")
    p.add_argument("--workers", type=int, default=3)
    p.add_argument("--chunk-size", type=int, default=50_000)
    p.add_argument("--zip-level", type=int, default=6)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--no-url", action="store_true", help="url列なし(5列)で出力する")
    p.add_argument("--keep", action="store_true", help="出力を削除せずに残す")
    args = p.parse_args()

    data = default_config_dict(dt.date(2026, 6, 1))
    data.update(avg_requests_per_hour=args.avg, num_days=args.days)
    if args.pattern == "peak":
        data["time_bands"] = [{"kind": "on_peak", "start": 12, "end": 13, "percent": "100"}]
    if args.long_url:
        base = "https://example.com/" + "b" * 480 + "/"
        data["base_url"] = base
        data["endpoints"] = [{"method": "GET", "path": "p" * 500, "weight": "1"}]
    config = GenerationConfig.from_dict(data)

    work = args.out / f"bench_{int(time.time())}"
    work.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    phases: dict[str, float] = {}

    def progress(phase: str, rows: int) -> None:
        phases.setdefault(phase, time.monotonic() - started)

    try:
        result = run_generation(
            config,
            args.seed,
            work,
            RunOptions(workers=args.workers, chunk_size=args.chunk_size, include_url=not args.no_url, zip_compresslevel=args.zip_level),
            progress=progress,
        )
        elapsed = time.monotonic() - started
        csv_bytes = sum(f.size for f in result.files if f.kind == "csv")
        zip_bytes = sum(f.size for f in result.files if f.kind == "zip")
        print(f"rows            : {result.total_rows:,}")
        print(f"elapsed         : {elapsed:,.1f} s (CSV生成 {phases.get('packaging', elapsed):,.1f} s)")
        print(f"rows/sec        : {result.total_rows / elapsed:,.0f}")
        print(f"csv total       : {csv_bytes / 1e9:,.2f} GB")
        print(f"zip             : {zip_bytes / 1e9:,.2f} GB")
        print(f"bytes/row       : {csv_bytes / max(1, result.total_rows):,.1f}")
        mem = peak_rss_mb()
        if mem:
            print(f"peak rss        : control {mem['control_process_mb']:,.0f} MB / largest child {mem['largest_child_mb']:,.0f} MB")
    finally:
        if not args.keep:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
