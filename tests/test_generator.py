"""生成コアのテスト(仕様書第16節 A01〜A11, A18)。"""

from __future__ import annotations

import csv
import datetime as dt
import hashlib
import io
import json
import zipfile
from decimal import Decimal

import pytest

from generator.allocation import allocate_groups, hourly_counts, hourly_counts_for
from generator.config import ConfigError, GenerationConfig, default_config_dict
from generator.runner import MANIFEST_NAME, RunOptions, run_generation
from generator.urls import parse_base_url, validate_relative_path


def make_config(**overrides) -> GenerationConfig:
    data = default_config_dict(dt.date(2026, 6, 1))
    data.update(overrides)
    return GenerationConfig.from_dict(data)


def error_keys(**overrides) -> set[str]:
    with pytest.raises(ConfigError) as info:
        make_config(**overrides)
    return {k for k, _ in info.value.errors}


def run(config, tmp_path, seed=1, **opts):
    options = RunOptions(workers=opts.pop("workers", 2), chunk_size=opts.pop("chunk_size", 500), **opts)
    return run_generation(config, seed, tmp_path, options)


def read_rows(path):
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


# ---- A01 入力境界 ----


@pytest.mark.parametrize("avg", [1, 100_000])
def test_avg_boundaries_valid(avg):
    assert make_config(avg_requests_per_hour=avg).avg_requests_per_hour == avg


@pytest.mark.parametrize("avg", [0, 100_001, -1, "abc", 1.5])
def test_avg_boundaries_invalid(avg):
    assert "avg_requests_per_hour" in error_keys(avg_requests_per_hour=avg)


@pytest.mark.parametrize("days,ok", [(1, True), (10, True), (0, False), (11, False)])
def test_num_days_boundaries(days, ok):
    if ok:
        assert make_config(num_days=days).num_days == days
    else:
        assert "num_days" in error_keys(num_days=days)


def test_start_date_formats():
    assert make_config(start_date="20260601").start_date == dt.date(2026, 6, 1)
    assert make_config(start_date="2026-06-01").start_date == dt.date(2026, 6, 1)
    assert "start_date" in error_keys(start_date="20260230")
    assert "start_date" in error_keys(start_date="99991231", num_days=10)


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-1", "100.1", "0.0000001"])
def test_rate_invalid(value):
    assert "error_rate_percent" in error_keys(error_rate_percent=value)


def test_rates_accept_six_decimals():
    cfg = make_config(error_rate_percent="0.000001", spike_rate_percent="100")
    assert cfg.error_rate == Decimal("0.00000001")


# ---- A02 最大総件数(配分のみ。実生成は slow) ----


def test_max_total_rows_allocation():
    cfg = make_config(avg_requests_per_hour=100_000, num_days=10)
    assert cfg.total_requests == 24_000_000
    assert sum(hourly_counts_for(cfg)) * cfg.num_days == 24_000_000


# ---- A03 配分例(第5.3節) ----

EXAMPLE_BANDS = [
    {"kind": "on_peak", "start": 12, "end": 13, "percent": "30"},
    {"kind": "on_peak", "start": 15, "end": 16, "percent": "20"},
    {"kind": "on_peak", "start": 18, "end": 19, "percent": "10"},
    {"kind": "off_peak", "start": 1, "end": 5, "percent": "10"},
]


def test_allocation_example():
    cfg = make_config(avg_requests_per_hour=10_000, time_bands=EXAMPLE_BANDS)
    groups = allocate_groups(cfg.requests_per_day, cfg.time_bands)
    by_start = {g.start: g.count for g in groups}
    assert by_start == {1: 24_000, 12: 72_000, 15: 48_000, 18: 24_000, None: 72_000}
    counts = hourly_counts_for(cfg)
    assert sum(counts) == 240_000
    assert counts[12] == 72_000 and counts[15] == 48_000 and counts[18] == 24_000
    assert counts[1:5] == [6_000] * 4
    unspecified = [h for h in range(24) if h not in (1, 2, 3, 4, 12, 15, 18)]
    values = [counts[h] for h in unspecified]
    assert values[:5] == [4_236] * 5 and values[5:] == [4_235] * 12


# ---- A04 配分端点 ----


def test_band_overlap_rejected():
    bands = [{"kind": "on_peak", "start": 10, "end": 13, "percent": "10"}, {"kind": "off_peak", "start": 12, "end": 14, "percent": "10"}]
    assert "time_bands" in error_keys(time_bands=bands)


def test_band_adjacent_ok():
    bands = [{"kind": "on_peak", "start": 10, "end": 12, "percent": "10"}, {"kind": "off_peak", "start": 12, "end": 14, "percent": "10"}]
    assert len(make_config(time_bands=bands).time_bands) == 2


def test_band_over_100_rejected():
    bands = [{"kind": "on_peak", "start": 0, "end": 1, "percent": "60"}, {"kind": "on_peak", "start": 1, "end": 2, "percent": "41"}]
    assert "time_bands" in error_keys(time_bands=bands)


def test_band_end_before_start_rejected():
    assert "time_bands.0.end" in error_keys(time_bands=[{"kind": "on_peak", "start": 22, "end": 2, "percent": "10"}])


def test_full_day_must_sum_100():
    bands = [{"kind": "on_peak", "start": 0, "end": 12, "percent": "50"}, {"kind": "off_peak", "start": 12, "end": 24, "percent": "40"}]
    assert "time_bands" in error_keys(time_bands=bands)
    bands[1]["percent"] = "50"
    counts = hourly_counts_for(make_config(time_bands=bands, avg_requests_per_hour=100))
    assert sum(counts) == 2400 and counts[0] == 100


def test_zero_percent_and_zero_remainder():
    cfg = make_config(avg_requests_per_hour=100, time_bands=[
        {"kind": "on_peak", "start": 9, "end": 10, "percent": "100"},
        {"kind": "off_peak", "start": 0, "end": 1, "percent": "0"},
    ])
    counts = hourly_counts_for(cfg)
    assert counts[9] == 2400 and sum(counts) == 2400 and counts[0] == 0


def test_no_bands_is_uniform():
    assert hourly_counts(2400, ()) == [100] * 24
    counts = hourly_counts(25, ())
    assert counts == [2] + [1] * 23


# ---- URL(第6節)・A10 ----


def test_base_url_normalization():
    base, errors = parse_base_url("HTTPS://Test.com/api/v1")
    assert not errors
    assert base.normalized == "https://test.com/api/v1/"
    assert base.build_path("products/{id}") == "/api/v1/products/{id}"
    assert base.build_url("products/{id}") == "https://test.com/api/v1/products/{id}"
    assert parse_base_url("https://test.com")[0].build_path("") == "/"


@pytest.mark.parametrize(
    "url",
    ["ftp://a.com/", "https:///x", "https://u:p@a.com/", "https://a.com/?q=1", "https://a.com/#f", "https://a.com/a/../b", "https://a.com/%2e%2e/", "https://a.com/ a"],
)
def test_base_url_invalid(url):
    assert parse_base_url(url)[1]


@pytest.mark.parametrize(
    "path",
    ["/abs", "http://evil.com/x", "//evil.com", "a/../b", "a/./b", "%2e%2e/x", "%252e%252e/x", "a?b=1", "a#f", "a\\b", "a%5cb", "a//b", "a b", "a%0ab", "テスト"],
)
def test_relative_path_invalid(path):
    assert validate_relative_path(path)


@pytest.mark.parametrize("path", ["", "user", "products/{id}", "cart/items/", "a-b_c.d~e", "%E3%83%86"])
def test_relative_path_valid(path):
    assert validate_relative_path(path) == []


def test_duplicate_endpoint_rejected():
    eps = [{"method": "GET", "path": "a", "weight": "1"}, {"method": "get", "path": "a", "weight": "2"}]
    assert "endpoints.1.path" in error_keys(endpoints=eps)


def test_all_zero_weights_rejected():
    assert "endpoints" in error_keys(endpoints=[{"method": "GET", "path": "a", "weight": "0"}])
    assert "error_statuses" in error_keys(error_statuses=[{"code": 500, "weight": "0"}])


@pytest.mark.parametrize("code", [399, 600, "abc"])
def test_error_code_range(code):
    assert "error_statuses.0.code" in error_keys(error_statuses=[{"code": code, "weight": "1"}])


def test_to_dict_roundtrip():
    cfg = make_config(time_bands=EXAMPLE_BANDS, seed=123)
    assert GenerationConfig.from_dict(json.loads(json.dumps(cfg.to_dict()))) == cfg


# ---- 生成(A05〜A11, A18) ----


def test_generated_rows_timestamps_and_urls(tmp_path):
    eps = [
        {"method": "GET", "path": "products/{id}", "weight": "3"},
        {"method": "POST", "path": "", "weight": "1"},
        {"method": "DELETE", "path": "never", "weight": "0"},
    ]
    cfg = make_config(avg_requests_per_hour=150, num_days=2, endpoints=eps, time_bands=[{"kind": "on_peak", "start": 23, "end": 24, "percent": "50"}])
    result = run(cfg, tmp_path)
    assert result.total_rows == 150 * 24 * 2
    for i, date in enumerate(cfg.dates):
        rows = read_rows(tmp_path / f"access_log_{date.isoformat()}.csv")
        assert len(rows) == 3600
        stamps = [r["timestamp"] for r in rows]
        assert stamps == sorted(stamps)
        assert stamps[0] >= f"{date.isoformat()} 00:00:00" and stamps[-1] <= f"{date.isoformat()} 23:59:59"
        assert sum(1 for s in stamps if s[11:13] == "23") == 1800
        pairs = {(r["method"], r["path"], r["url"]) for r in rows}
        assert pairs <= {
            ("GET", "/api/v1/products/{id}", "https://test.com/api/v1/products/{id}"),
            ("POST", "/api/v1/", "https://test.com/api/v1/"),
        }
        assert all(int(r["response_time_ms"]) >= 1 for r in rows)


def test_header_five_columns_when_url_disabled(tmp_path):
    run(make_config(avg_requests_per_hour=1, num_days=1), tmp_path, include_url=False)
    with open(tmp_path / "access_log_2026-06-01.csv", encoding="utf-8") as f:
        assert f.readline() == "timestamp,method,path,status_code,response_time_ms\n"
        assert f.readline().count(",") == 4


def test_zero_rates_all_200(tmp_path):
    r = run(make_config(avg_requests_per_hour=200, num_days=1, error_rate_percent="0", spike_rate_percent="0"), tmp_path)
    assert r.stats["status_counts"] == {"200": 4800} and r.stats["spikes"] == 0


def test_full_error_rate(tmp_path):
    r = run(make_config(avg_requests_per_hour=200, num_days=1, error_rate_percent="100", spike_rate_percent="100"), tmp_path)
    assert r.stats["normal_errors"] == 4800 and r.stats["spikes"] == 0
    assert "200" not in r.stats["status_counts"]


def test_full_spike_rate(tmp_path):
    r = run(make_config(avg_requests_per_hour=400, num_days=1, error_rate_percent="0", spike_rate_percent="100"), tmp_path)
    assert r.stats["spikes"] == 9600
    rows = read_rows(tmp_path / "access_log_2026-06-01.csv")
    assert all(5000 <= int(x["response_time_ms"]) <= 15000 for x in rows)
    share_500 = r.stats["status_counts"]["500"] / 9600
    assert 0.45 < share_500 < 0.55  # 期待値0.5、標準偏差約0.005


def test_custom_error_codes_have_response_times(tmp_path):
    statuses = [{"code": 429, "weight": "1"}, {"code": 502, "weight": "1"}, {"code": 418, "weight": "1"}]
    run(make_config(avg_requests_per_hour=100, num_days=1, error_rate_percent="100", spike_rate_percent="0", error_statuses=statuses), tmp_path)
    rows = read_rows(tmp_path / "access_log_2026-06-01.csv")
    assert {r["status_code"] for r in rows} == {"429", "502", "418"}
    for r in rows:
        rt = int(r["response_time_ms"])
        if r["status_code"] == "502":
            assert 500 <= rt <= 5000
        else:
            assert 1 <= rt < 500


def test_error_rate_statistically_consistent(tmp_path):
    # A08: 期待値 2,400件、標準偏差約49件。5シグマ以内なら整合とみなす。
    r = run(make_config(avg_requests_per_hour=10_000, num_days=1, error_rate_percent="1", spike_rate_percent="0.5"), tmp_path, chunk_size=50_000)
    assert abs(r.stats["normal_errors"] - 2400) < 5 * 49
    expected_spikes = 240_000 * 0.99 * 0.005
    assert abs(r.stats["spikes"] - expected_spikes) < 5 * expected_spikes**0.5


def test_reproducible_regardless_of_worker_count(tmp_path):
    cfg = make_config(avg_requests_per_hour=300, num_days=2, error_rate_percent="5", spike_rate_percent="5")
    a = run(cfg, tmp_path / "a", seed=7, workers=1)
    b = run(cfg, tmp_path / "b", seed=7, workers=3)
    c = run(cfg, tmp_path / "c", seed=8, workers=2)
    sha = lambda res: [f.sha256 for f in res.files if f.kind == "csv"]  # noqa: E731
    assert sha(a) == sha(b)
    assert sha(a) != sha(c)


def test_zip_and_manifest_match_csv(tmp_path):
    cfg = make_config(avg_requests_per_hour=100, num_days=2)
    r = run(cfg, tmp_path, seed=99)
    zip_file = next(f for f in r.files if f.kind == "zip")
    csvs = {f.filename: f for f in r.files if f.kind == "csv"}
    with zipfile.ZipFile(tmp_path / zip_file.filename) as zf:
        assert set(zf.namelist()) == set(csvs) | {MANIFEST_NAME}
        for name, f in csvs.items():
            data = zf.read(name)
            assert data == (tmp_path / name).read_bytes()
            assert hashlib.sha256(data).hexdigest() == f.sha256
        manifest = json.loads(zf.read(MANIFEST_NAME))
    assert manifest["seed"] == 99 and manifest["synthetic"] is True
    assert {m["filename"]: m["sha256"] for m in manifest["files"]} == {n: f.sha256 for n, f in csvs.items()}
    assert sum(d["rows"] for d in manifest["statistics"]["daily"]) == 4800


def test_zero_count_hours_are_skipped(tmp_path):
    cfg = make_config(avg_requests_per_hour=1, num_days=1, time_bands=[{"kind": "on_peak", "start": 5, "end": 6, "percent": "100"}])
    r = run(cfg, tmp_path)
    rows = read_rows(tmp_path / "access_log_2026-06-01.csv")
    assert len(rows) == 24 and all(x["timestamp"][11:13] == "05" for x in rows)
    assert r.total_rows == 24


def test_csv_quoting_of_paths(tmp_path):
    eps = [{"method": "GET", "path": 'a,"b"', "weight": "1"}]
    run(make_config(avg_requests_per_hour=1, num_days=1, endpoints=eps), tmp_path)
    rows = read_rows(tmp_path / "access_log_2026-06-01.csv")
    assert rows[0]["path"] == '/api/v1/a,"b"'


@pytest.mark.slow
def test_max_rows_full_generation(tmp_path):
    cfg = make_config(avg_requests_per_hour=100_000, num_days=10, time_bands=[{"kind": "on_peak", "start": 12, "end": 13, "percent": "100"}])
    r = run(cfg, tmp_path, workers=3, chunk_size=50_000)
    assert r.total_rows == 24_000_000
