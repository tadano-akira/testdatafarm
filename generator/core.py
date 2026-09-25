"""1時間分のログ行を生成して一時CSVへ書き込むワーカー処理(仕様書第7節・第11.3節)。

ProcessPoolExecutor の子プロセスから呼ばれる。DataFrameは返さず、
一時ファイルのパス・件数・集計値だけを返す。

現行スクリプトとの主な違い:
- 秒オフセットの個別抽選+ソートではなく、3,600秒への多項分布で時刻を割り当てる。
  時刻分布は同じだが、同じシードでも現行CSVとは一致しない。
- 固定サイズのチャンク単位で生成・追記し、1時間分の全行をメモリに保持しない。
- 応答時間はステータスの範囲(4xx/5xx)で分類するため、任意コードでも必ず初期化される。
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass

import numpy as np

# 乱数系列の用途番号。日・時刻・用途・チャンク番号から決定的に系列を分け、実行順に依存させない。
_PURPOSE_TIMESTAMP = 0
_PURPOSE_ROWS = 1

CSV_COLUMNS_BASE = ("timestamp", "method", "path", "status_code", "response_time_ms")


@dataclass(frozen=True)
class RowSpec:
    """全時間帯で共通の行生成パラメーター(子プロセスへ渡すため素のPython型のみ)。"""

    endpoint_fields: tuple[str, ...]  # "GET,/api/v1/user" (CSVエスケープ済み)
    endpoint_suffixes: tuple[str, ...]  # ",https://.../user\n" または "\n"
    endpoint_probs: tuple[float, ...]
    error_rate: float
    spike_rate: float
    error_codes: tuple[int, ...]
    error_probs: tuple[float, ...]
    spike_error_ratio: float
    spike_rt_range: tuple[int, int]
    server_error_rt_range: tuple[int, int]
    success_lognormal: tuple[float, float]
    client_error_lognormal: tuple[float, float]


@dataclass(frozen=True)
class HourTask:
    seed: int
    day_index: int
    hour: int
    date_str: str  # "YYYY-MM-DD"
    count: int
    chunk_size: int
    out_path: str
    spec: RowSpec


@dataclass
class HourResult:
    day_index: int
    hour: int
    out_path: str
    rows: int
    normal_errors: int
    spikes: int
    spike_errors: int
    status_counts: dict[int, int]
    endpoint_counts: list[int]


def csv_field(value: str) -> str:
    """CSV標準の引用処理を1フィールドに適用する。"""
    buf = io.StringIO()
    csv.writer(buf, lineterminator="").writerow([value])
    return buf.getvalue()


def _rng(seed: int, *key: int) -> np.random.Generator:
    return np.random.Generator(np.random.PCG64(np.random.SeedSequence(entropy=seed, spawn_key=key)))


def _normalize(weights) -> np.ndarray:
    arr = np.asarray(weights, dtype=float)
    return arr / arr.sum()


def generate_hour_file(task: HourTask) -> HourResult:
    spec = task.spec
    n_endpoints = len(spec.endpoint_fields)
    endpoint_probs = _normalize(spec.endpoint_probs)
    error_codes = np.asarray(spec.error_codes, dtype=np.int32)
    error_probs = _normalize(spec.error_probs)

    result = HourResult(
        day_index=task.day_index,
        hour=task.hour,
        out_path=task.out_path,
        rows=0,
        normal_errors=0,
        spikes=0,
        spike_errors=0,
        status_counts={},
        endpoint_counts=[0] * n_endpoints,
    )

    # その時間の各秒の件数を一様な多項分布で決め、秒の昇順に行を並べる。
    rng_ts = _rng(task.seed, task.day_index, task.hour, _PURPOSE_TIMESTAMP)
    per_second = rng_ts.multinomial(task.count, np.full(3600, 1 / 3600)) if task.count else np.zeros(3600, np.int64)
    cumulative = np.cumsum(per_second)
    prefix = f"{task.date_str} {task.hour:02d}:"
    ts_strings = [f"{prefix}{s // 60:02d}:{s % 60:02d}" for s in range(3600)]

    fields = spec.endpoint_fields
    suffixes = spec.endpoint_suffixes
    status_totals = np.zeros(600, dtype=np.int64)
    endpoint_totals = np.zeros(n_endpoints, dtype=np.int64)
    lo_spike, hi_spike = spec.spike_rt_range
    lo_5xx, hi_5xx = spec.server_error_rt_range

    with open(task.out_path, "w", encoding="utf-8", newline="") as out:
        for chunk_index, start in enumerate(range(0, task.count, task.chunk_size)):
            n = min(task.chunk_size, task.count - start)
            rng = _rng(task.seed, task.day_index, task.hour, _PURPOSE_ROWS, chunk_index)
            seconds = np.searchsorted(cumulative, np.arange(start, start + n), side="right")

            # method / path: エンドポイント定義から重み付きで選択
            ep_idx = rng.choice(n_endpoints, size=n, p=endpoint_probs)

            # 通常エラー: 全行を独立に抽選し、コードを重みで選択
            is_error = rng.random(n) < spec.error_rate
            status = np.full(n, 200, dtype=np.int32)
            n_err = int(is_error.sum())
            if n_err:
                status[is_error] = error_codes[rng.choice(len(error_codes), size=n_err, p=error_probs)]

            # スパイク: 通常エラーでない行が対象。一部を500へ変更する
            is_spike = (rng.random(n) < spec.spike_rate) & ~is_error
            n_spike = int(is_spike.sum())
            n_spike_err = 0
            if n_spike:
                spike_idx = np.flatnonzero(is_spike)
                to_500 = rng.random(n_spike) < spec.spike_error_ratio
                status[spike_idx[to_500]] = 500
                n_spike_err = int(to_500.sum())

            # 応答時間: 各行はちょうど1つの分類に属するため、未初期化の値は残らない
            response = np.zeros(n, dtype=np.int64)
            success = ~is_error & ~is_spike
            client_err = is_error & (status < 500)
            server_err = is_error & (status >= 500)
            k = int(success.sum())
            if k:
                vals = rng.lognormal(mean=spec.success_lognormal[0], sigma=spec.success_lognormal[1], size=k)
                response[success] = np.maximum(1, np.round(vals))
            k = int(client_err.sum())
            if k:
                vals = rng.lognormal(mean=spec.client_error_lognormal[0], sigma=spec.client_error_lognormal[1], size=k)
                response[client_err] = np.maximum(1, np.round(vals))
            k = int(server_err.sum())
            if k:
                response[server_err] = np.maximum(1, np.round(rng.uniform(lo_5xx, hi_5xx, size=k)))
            if n_spike:
                response[is_spike] = np.maximum(1, np.round(rng.uniform(lo_spike, hi_spike, size=n_spike)))

            out.write(
                "".join(
                    [
                        f"{ts_strings[s]},{fields[e]},{st},{rt}{suffixes[e]}"
                        for s, e, st, rt in zip(seconds.tolist(), ep_idx.tolist(), status.tolist(), response.tolist())
                    ]
                )
            )

            status_totals += np.bincount(status, minlength=600)[:600]
            endpoint_totals += np.bincount(ep_idx, minlength=n_endpoints)
            result.rows += n
            result.normal_errors += n_err
            result.spikes += n_spike
            result.spike_errors += n_spike_err

    result.status_counts = {int(code): int(c) for code, c in enumerate(status_totals) if c}
    result.endpoint_counts = [int(c) for c in endpoint_totals]
    return result

