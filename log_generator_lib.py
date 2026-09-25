#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ダミーアクセスログ生成スクリプト

指定した日数分のアクセスログ(CSV)を「1日1ファイル」で出力します。

出力カラム:
    timestamp, method, path, status_code, response_time_ms

特徴:
    - 12:00-13:00 をピークタイムとした時間帯別アクセス数の重み付け
    - エラー率(4xx/5xx合計)は ERROR_RATE で指定(デフォルト 0.01%)
    - スパイク(異常値)は SPIKE_RATE で指定(デフォルト 0.005%)。
      ERROR_RATEとは別軸で、ごく低確率に「status=200のまま激重」または
      「500エラー化+激重」のレスポンスを混在させる
    - 1時間あたりの平均リクエスト数は AVG_REQUESTS_PER_HOUR で指定
    - numpy/pandas でベクトル化、かつ時間帯ごとに ProcessPoolExecutor で並列生成
    - 各ワーカーは担当時間分を CHUNK_SIZE 件ずつ生成して直接ファイルに書き込み、
      メインプロセスに大きなDataFrameを返さない(メモリ・プロセス間通信の節約)
    - 1時間1,000万件規模(1日2億件超)でも、メモリを使い切らずに生成できるよう設計
    - 並列ワーカー数は N_WORKERS で指定(Noneの場合は論理コア数を使用)
    - 出力ファイル内の行順は「時間帯ブロック単位」(0時台→1時台→...)だが、
      各時間帯ブロック内のtimestampは順不同(厳密な時刻昇順ではない)

必要なライブラリ:
    pip install numpy pandas
"""

import numpy as np
import pandas as pd
import os
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timedelta
from pathlib import Path

# ============================================================
# 設定(ここを編集してください)
# ============================================================
NUM_DAYS = 3                        # 生成する日数
START_DATE = datetime(2026, 6, 1)   # 開始日
AVG_REQUESTS_PER_HOUR = 10_000       # 1時間あたりの平均リクエスト数
ERROR_RATE = 0.0001                 # エラー率 0.01%(4xx + 5xx の合計割合)
SPIKE_RATE = 0.00005                # スパイク発生率 0.005%(ERROR_RATEとは別軸、ごく低確率の異常値)
OUTPUT_DIR = Path("./logs")         # 出力先ディレクトリ
RANDOM_SEED = 42                    # 乱数シード(Noneにすると毎回結果が変わる)
N_WORKERS = 8                       # 並列ワーカー数(物理コア数程度を推奨。8コア/16スレッドなら8〜12)
CHUNK_SIZE = 500_000                 # 1回に生成・書き込みする行数(メモリ使用量とのトレードオフ)

# 時間帯別の重み(0時〜23時)。12, 13時をピークにした一般的なWebアクセスの
# 日内パターンを想定。平均が1.0になるよう後で自動的に正規化されるので、
# 「比率」だけ合っていれば数値の大小はそのまま調整して構いません。
HOURLY_WEIGHTS = {
    0: 0.15, 1: 0.10, 2: 0.08, 3: 0.06, 4: 0.05, 5: 0.06,
    6: 0.10, 7: 0.25, 8: 0.55, 9: 0.85, 10: 1.05, 11: 1.25,
    12: 1.80, 13: 1.80, 14: 1.30, 15: 1.10, 16: 1.05, 17: 1.15,
    18: 1.30, 19: 1.20, 20: 1.00, 21: 0.80, 22: 0.55, 23: 0.30,
}

# エンドポイント定義: (method, path, 出現重み)
# method と path の組み合わせとして定義することで、
# 「DELETE /api/v1/login」のような不自然な組み合わせを避けています。
ENDPOINTS = [
    ("GET",    "/api/v1/user",          25),
    ("GET",    "/api/v1/products",      20),
    ("GET",    "/api/v1/products/{id}", 15),
    ("GET",    "/api/v1/orders",        10),
    ("GET",    "/api/v1/cart",           8),
    ("POST",   "/api/v1/login",          8),
    ("POST",   "/api/v1/logout",         2),
    ("POST",   "/api/v1/orders",         4),
    ("POST",   "/api/v1/cart/items",     4),
    ("PUT",    "/api/v1/user",           2),
    ("PUT",    "/api/v1/cart/items",     1),
    ("DELETE", "/api/v1/cart/items",     1),
]

# エラー発生時のステータスコード内訳(重み)
# 4xx = クライアントエラー(高速にレスポンスが返る想定)
# 5xx = サーバエラー(タイムアウトに近い、低速なレスポンスを想定)
ERROR_STATUS_WEIGHTS = [
    (400, 25),
    (401, 25),
    (403, 10),
    (404, 20),
    (500, 12),
    (503, 8),
]

# スパイク(異常値)の設定
# SPIKE_RATE で判定された行のうち、SPIKE_ERROR_RATIO の割合は
# 「500エラー化 + 激重レスポンス」、残りは「status=200のまま激重レスポンス」になる。
# 通常の5xx(500〜5000ms)よりもさらに極端な値域にして、明確な異常値として区別できるようにしている。
SPIKE_ERROR_RATIO = 0.5             # スパイクのうち障害的(500化)になる割合
SPIKE_RESPONSE_TIME_RANGE = (5000, 15000)  # スパイク時のレスポンスタイム範囲(ms)
# ============================================================


def build_hourly_weight_array():
    """0-23時の重み配列を作成し、平均が1.0になるよう正規化する"""
    weights = np.array([HOURLY_WEIGHTS[h] for h in range(24)], dtype=float)
    return weights / weights.mean()


def format_duration(seconds: float) -> str:
    """秒数を 'X分Y.Y秒' / 'Y.Y秒' の読みやすい文字列に整形する"""
    if seconds >= 60:
        minutes = int(seconds // 60)
        rem = seconds - minutes * 60
        return f"{minutes}分{rem:.1f}秒"
    return f"{seconds:.1f}秒"


def generate_hour_rows(hour_start: datetime, count: int, rng: np.random.Generator) -> pd.DataFrame:
    """指定した1時間分のログ行を、ベクトル化された処理で生成する。
    呼び出し側(generate_hour_to_file)が CHUNK_SIZE 単位で繰り返し呼ぶことを想定。
    """
    if count == 0:
        return pd.DataFrame(columns=["timestamp", "method", "path", "status_code", "response_time_ms"])

    # --- timestamp: 1時間(3600秒)内のランダムな秒オフセットを昇順に生成 ---
    offsets = rng.integers(0, 3600, size=count)
    offsets.sort()
    ts_series = pd.Timestamp(hour_start) + pd.to_timedelta(offsets, unit="s")
    timestamp_strs = ts_series.strftime("%Y-%m-%d %H:%M:%S")

    # --- method / path: エンドポイント定義から重み付きで選択 ---
    methods_arr_all = np.array([m for m, _, _ in ENDPOINTS])
    paths_arr_all = np.array([p for _, p, _ in ENDPOINTS])
    endpoint_weights = np.array([w for _, _, w in ENDPOINTS], dtype=float)
    endpoint_probs = endpoint_weights / endpoint_weights.sum()

    idx = rng.choice(len(ENDPOINTS), size=count, p=endpoint_probs)
    methods = methods_arr_all[idx]
    paths = paths_arr_all[idx]

    # --- status_code: ERROR_RATE に従ってエラー/成功を判定 ---
    status = np.full(count, 200, dtype=int)
    is_error = rng.random(count) < ERROR_RATE
    n_errors = int(is_error.sum())

    if n_errors > 0:
        error_codes_all = np.array([c for c, _ in ERROR_STATUS_WEIGHTS])
        error_weights = np.array([w for _, w in ERROR_STATUS_WEIGHTS], dtype=float)
        error_probs = error_weights / error_weights.sum()
        chosen_errors = error_codes_all[rng.choice(len(error_codes_all), size=n_errors, p=error_probs)]
        status[is_error] = chosen_errors

    # --- スパイク(異常値)判定: ERROR_RATEとは別軸、ごく低確率で発生 ---
    # 既にエラー(4xx/5xx)になっている行は対象外にして、カテゴリの重複を避ける
    is_spike = (rng.random(count) < SPIKE_RATE) & (status == 200)
    n_spikes = int(is_spike.sum())

    if n_spikes > 0:
        spike_is_error = rng.random(n_spikes) < SPIKE_ERROR_RATIO
        spike_idx = np.where(is_spike)[0]
        # スパイクのうち一定割合は500エラー化(障害的なスパイク)
        status[spike_idx[spike_is_error]] = 500
        # 残りはstatus=200を維持し、response_timeだけ異常に長くする

    # --- response_time_ms: ステータスの種類ごとに分布を変えて生成 ---
    response_time = np.empty(count, dtype=int)

    spike_mask = is_spike
    success_mask = (status == 200) & ~spike_mask
    client_err_mask = np.isin(status, [400, 401, 403, 404])
    server_err_mask = np.isin(status, [500, 503]) & ~spike_mask

    n_success = int(success_mask.sum())
    if n_success > 0:
        # 通常レスポンス: 対数正規分布(中央値 ~18ms 程度)
        vals = rng.lognormal(mean=2.9, sigma=0.6, size=n_success)
        response_time[success_mask] = np.maximum(1, np.round(vals)).astype(int)

    n_client = int(client_err_mask.sum())
    if n_client > 0:
        # クライアントエラー: 早期リターンが多く高速(中央値 ~7ms 程度)
        vals = rng.lognormal(mean=2.0, sigma=0.5, size=n_client)
        response_time[client_err_mask] = np.maximum(1, np.round(vals)).astype(int)

    n_server = int(server_err_mask.sum())
    if n_server > 0:
        # サーバエラー: タイムアウトに近い低速なレスポンス(500〜5000ms)
        vals = rng.uniform(500, 5000, size=n_server)
        response_time[server_err_mask] = np.round(vals).astype(int)

    n_spike = int(spike_mask.sum())
    if n_spike > 0:
        # スパイク: 通常の5xxよりさらに極端な値域(5000〜15000ms)
        lo, hi = SPIKE_RESPONSE_TIME_RANGE
        vals = rng.uniform(lo, hi, size=n_spike)
        response_time[spike_mask] = np.round(vals).astype(int)

    return pd.DataFrame({
        "timestamp": timestamp_strs,
        "method": methods,
        "path": paths,
        "status_code": status,
        "response_time_ms": response_time,
    })


def generate_hour_to_file(hour_start: datetime, count: int, seed: int, filepath: Path) -> int:
    """指定した1時間分のログ行を CHUNK_SIZE 件ずつ生成し、ファイルに直接追記する。
    (ProcessPoolExecutorのワーカーが結果をメインプロセスに返さず、自分でファイルに
    書き込むことで、プロセス間通信のオーバーヘッドとメインプロセス側のメモリ集約を避ける)
    """
    rng = np.random.default_rng(seed)
    remaining = count
    chunk_index = 0
    written = 0

    with open(filepath, "w", newline="", encoding="utf-8") as f:
        while remaining > 0:
            n = min(CHUNK_SIZE, remaining)
            df = generate_hour_rows(hour_start, n, rng)
            df.to_csv(f, header=(chunk_index == 0), index=False)
            remaining -= n
            written += n
            chunk_index += 1

    return written


def _hour_task(args):
    """ProcessPoolExecutorに渡すためのラッパー(top-levelである必要があるためここに定義)"""
    hour_start, count, seed, filepath = args
    return generate_hour_to_file(hour_start, count, seed, filepath)


def generate_day_log(date: datetime, day_index: int, output_dir: Path, executor: ProcessPoolExecutor) -> None:
    """1日分のログを、時間帯ごとに並列生成する。各ワーカーは自分の時間帯分を
    一時ファイルに直接書き込み、全時間帯完了後にバイト単位で結合して1ファイルにする。
    (行順は時刻順を保証しない。各時間帯のブロック単位での結合になる)
    """
    day_start_time = time.time()

    hourly_weights = build_hourly_weight_array()
    day_start = datetime(date.year, date.month, date.day)

    final_filename = output_dir / f"access_log_{date.strftime('%Y-%m-%d')}.csv"
    tmp_dir = output_dir / f".tmp_{date.strftime('%Y-%m-%d')}"
    tmp_dir.mkdir(parents=True, exist_ok=True)

    # 各時間帯のタスクを準備。seedは (day_index, hour) から決定的に算出するため、
    # 並列実行でも RANDOM_SEED を固定すれば常に同じ結果になる。
    tasks = []
    tmp_files = []
    for hour in range(24):
        count = int(round(AVG_REQUESTS_PER_HOUR * hourly_weights[hour]))
        base_seed = RANDOM_SEED if RANDOM_SEED is not None else 0
        seed = base_seed + day_index * 24 + hour
        tmp_file = tmp_dir / f"hour_{hour:02d}.csv"
        tmp_files.append(tmp_file)
        tasks.append((day_start + timedelta(hours=hour), count, seed, tmp_file))

    # 24時間分を並列実行。各ワーカーは自分の一時ファイルに直接書き込むので、
    # メインプロセスが受け取るのは件数(int)だけで済む。
    futures = {executor.submit(_hour_task, t): i for i, t in enumerate(tasks)}
    total_rows = 0
    for future in as_completed(futures):
        hour = futures[future]
        n_written = future.result()
        total_rows += n_written
        print(f"  {date.strftime('%Y-%m-%d')} {hour:02d}時台: {n_written:,}件 生成")

    # 一時ファイルをバイト単位で結合(ヘッダーは最初のファイルのみ残す)
    with open(final_filename, "wb") as out_f:
        for i, tmp_file in enumerate(tmp_files):
            with open(tmp_file, "rb") as in_f:
                if i == 0:
                    out_f.write(in_f.read())
                else:
                    # 2つ目以降はヘッダー行(1行目)をスキップして結合
                    first_line = in_f.readline()
                    out_f.write(in_f.read())
            tmp_file.unlink()
    tmp_dir.rmdir()

    day_elapsed = time.time() - day_start_time
    print(f"-> {final_filename} に合計 {total_rows:,} 件を書き出しました(所要時間: {format_duration(day_elapsed)})\n")


def main():
    overall_start = time.time()

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    n_workers = N_WORKERS or os.cpu_count()
    print(f"並列ワーカー数: {n_workers}\n")

    with ProcessPoolExecutor(max_workers=n_workers) as executor:
        for d in range(NUM_DAYS):
            date = START_DATE + timedelta(days=d)
            print(f"=== {date.strftime('%Y-%m-%d')} のログを生成中 ===")
            generate_day_log(date, d, OUTPUT_DIR, executor)

    overall_elapsed = time.time() - overall_start
    print(f"すべての生成が完了しました。(合計所要時間: {format_duration(overall_elapsed)})")


if __name__ == "__main__":
    main()
