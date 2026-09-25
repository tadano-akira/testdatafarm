"""1時間分のログ行を生成するワーカー処理(仕様書第7節・第11.3節)。

ProcessPoolExecutor の子プロセスから呼ばれる。処理は2段階。
1. measure_hour: その時間のCSVが何バイトになるかを、行の文字列を作らずに計算する。
2. write_hour: 日別CSVの担当位置(オフセット)へ直接書き込む。
乱数系列は決定的なので、2段階で同じ行が生成される。一時ファイルを経由しないため、
HDDへの書き込みは1回で済む。DataFrameは返さず、件数・集計値だけを返す。

現行スクリプトとの主な違い:
- 秒オフセットの個別抽選+ソートではなく、3,600秒への多項分布で時刻を割り当てる。
  時刻分布は同じだが、同じシードでも現行CSVとは一致しない。
- 固定サイズのチャンク単位で生成・書き込みし、1時間分の全行をメモリに保持しない。
- 応答時間はステータスの範囲(4xx/5xx)で分類するため、任意コードでも必ず初期化される。
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from typing import Iterator

import numpy as np

# 乱数系列の用途番号。日・時刻・用途・チャンク番号から決定的に系列を分け、実行順に依存させない。
_PURPOSE_TIMESTAMP = 0
_PURPOSE_ROWS = 1

CSV_COLUMNS_BASE = ("timestamp", "method", "path", "status_code", "response_time_ms")
_WRITE_BATCH_ROWS = 4096  # 1回に文字列化して書き込む行数(最大長URLでも約8MB)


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
    out_path: str  # 日別CSV
    spec: RowSpec
    offset: int = 0  # 日別CSV内の書き込み開始位置(バイト)
    expected_bytes: int | None = None  # measure_hour で求めたバイト数


@dataclass(frozen=True)
class HourSize:
    day_index: int
    hour: int
    bytes: int


@dataclass
class HourResult:
    day_index: int
    hour: int
    out_path: str
    bytes_written: int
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


@dataclass
class _Chunk:
    seconds: np.ndarray
    ep_idx: np.ndarray
    status: np.ndarray
    response: np.ndarray
    n_errors: int
    n_spikes: int
    n_spike_errors: int


def _timestamp_strings(task: HourTask) -> list[str]:
    prefix = f"{task.date_str} {task.hour:02d}:"
    return [f"{prefix}{s // 60:02d}:{s % 60:02d}" for s in range(3600)]


def _iter_chunks(task: HourTask) -> Iterator[_Chunk]:
    """その時間の行をチャンク単位で生成する。同じタスクなら常に同じ値を返す(決定的)。"""
    spec = task.spec
    n_endpoints = len(spec.endpoint_fields)
    endpoint_probs = _normalize(spec.endpoint_probs)
    error_codes = np.asarray(spec.error_codes, dtype=np.int32)
    error_probs = _normalize(spec.error_probs)
    lo_spike, hi_spike = spec.spike_rt_range
    lo_5xx, hi_5xx = spec.server_error_rt_range

    # その時間の各秒の件数を一様な多項分布で決め、秒の昇順に行を並べる。
    rng_ts = _rng(task.seed, task.day_index, task.hour, _PURPOSE_TIMESTAMP)
    per_second = rng_ts.multinomial(task.count, np.full(3600, 1 / 3600)) if task.count else np.zeros(3600, np.int64)
    cumulative = np.cumsum(per_second)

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

        yield _Chunk(seconds, ep_idx, status, response, n_err, n_spike, n_spike_err)


# 10, 100, ..., 10^18。整数の桁数を浮動小数点を使わずに求める。
_DIGIT_THRESHOLDS = np.array([10**k for k in range(1, 19)], dtype=np.int64)


def _digits(values: np.ndarray) -> np.ndarray:
    return 1 + np.searchsorted(_DIGIT_THRESHOLDS, values, side="right")


def measure_hour(task: HourTask) -> HourSize:
    """その時間のCSVのバイト数を、行の文字列を作らずに計算する。"""
    spec = task.spec
    field_len = np.array([len(f.encode("utf-8")) for f in spec.endpoint_fields], dtype=np.int64)
    suffix_len = np.array([len(f.encode("utf-8")) for f in spec.endpoint_suffixes], dtype=np.int64)
    ts_len = len(_timestamp_strings(task)[0].encode("utf-8"))
    total = 0
    for c in _iter_chunks(task):
        # 1行 = timestamp "," fields "," status "," response suffix(改行を含む)
        total += len(c.ep_idx) * (ts_len + 3)
        total += int(field_len[c.ep_idx].sum() + suffix_len[c.ep_idx].sum())
        total += int(_digits(c.status).sum() + _digits(c.response).sum())
    return HourSize(task.day_index, task.hour, total)


def write_hour(task: HourTask) -> HourResult:
    """日別CSVの task.offset から、その時間の行を直接書き込む。"""
    spec = task.spec
    n_endpoints = len(spec.endpoint_fields)
    fields = spec.endpoint_fields
    suffixes = spec.endpoint_suffixes
    ts_strings = _timestamp_strings(task)
    status_totals = np.zeros(600, dtype=np.int64)
    endpoint_totals = np.zeros(n_endpoints, dtype=np.int64)
    result = HourResult(
        day_index=task.day_index,
        hour=task.hour,
        out_path=task.out_path,
        bytes_written=0,
        rows=0,
        normal_errors=0,
        spikes=0,
        spike_errors=0,
        status_counts={},
        endpoint_counts=[0] * n_endpoints,
    )

    # 複数のプロセスが、同じ日別CSVの重ならない範囲へ同時に書き込む
    with open(task.out_path, "r+b") as out:
        out.seek(task.offset)
        for c in _iter_chunks(task):
            # 文字列の組み立て・エンコードは小分けにし、チャンク全体の文字列を同時に抱えない
            for i in range(0, len(c.ep_idx), _WRITE_BATCH_ROWS):
                batch = slice(i, i + _WRITE_BATCH_ROWS)
                data = "".join(
                    [
                        f"{ts_strings[s]},{fields[e]},{st},{rt}{suffixes[e]}"
                        for s, e, st, rt in zip(
                            c.seconds[batch].tolist(), c.ep_idx[batch].tolist(), c.status[batch].tolist(), c.response[batch].tolist()
                        )
                    ]
                ).encode("utf-8")
                out.write(data)
                result.bytes_written += len(data)

            status_totals += np.bincount(c.status, minlength=600)[:600]
            endpoint_totals += np.bincount(c.ep_idx, minlength=n_endpoints)
            result.rows += len(c.ep_idx)
            result.normal_errors += c.n_errors
            result.spikes += c.n_spikes
            result.spike_errors += c.n_spike_errors

    if task.expected_bytes is not None and result.bytes_written != task.expected_bytes:
        # 事前計算と一致しなければ、隣の時間の領域を壊しているおそれがある
        raise RuntimeError(
            f"書き込みバイト数が事前計算と一致しません: day={task.day_index} hour={task.hour} "
            f"expected={task.expected_bytes} actual={result.bytes_written}"
        )
    result.status_counts = {int(code): int(c) for code, c in enumerate(status_totals) if c}
    result.endpoint_counts = [int(c) for c in endpoint_totals]
    return result
