"""生成条件のスキーマ定義と検証(仕様書第4〜7節)。

Webフォーム・保存条件・ジョブのスナップショットはすべて to_dict() の正規形で保持する。
検証はここに一本化し、フォーム側は ConfigError をフィールドへ割り当てるだけにする。
"""

from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from typing import Any

from . import SCHEMA_VERSION
from .urls import BaseUrl, parse_base_url, validate_relative_path

MAX_AVG_REQUESTS_PER_HOUR = 100_000
MAX_NUM_DAYS = 10
MAX_ENDPOINTS = 100
MAX_ERROR_STATUSES = 200
MAX_WEIGHT = Decimal("1000000")
MAX_SEED = 2**32 - 1
DECIMAL_STEP = Decimal("0.000001")  # 小数点以下6桁
HTTP_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")
BAND_KINDS = {"on_peak": "オンピーク", "off_peak": "オフピーク"}
MIN_DATE = dt.date(1970, 1, 1)

# スパイクの固定パラメーター(初版はユーザー指定不可。条件スナップショットには保存する)
SPIKE_ERROR_RATIO = Decimal("0.5")
SPIKE_RESPONSE_TIME_RANGE = (5000, 15000)
SERVER_ERROR_RESPONSE_TIME_RANGE = (500, 5000)
SUCCESS_LOGNORMAL = (2.9, 0.6)
CLIENT_ERROR_LOGNORMAL = (2.0, 0.5)

DEFAULT_ENDPOINTS = (
    ("GET", "user", "25"),
    ("GET", "products", "20"),
    ("GET", "products/{id}", "15"),
    ("GET", "orders", "10"),
    ("GET", "cart", "8"),
    ("POST", "login", "8"),
    ("POST", "logout", "2"),
    ("POST", "orders", "4"),
    ("POST", "cart/items", "4"),
    ("PUT", "user", "2"),
    ("PUT", "cart/items", "1"),
    ("DELETE", "cart/items", "1"),
)
DEFAULT_ERROR_STATUSES = ((400, "25"), (401, "25"), (403, "10"), (404, "20"), (500, "12"), (503, "8"))
DEFAULT_BASE_URL = "https://test.com/api/v1/"
DEFAULT_AVG_REQUESTS_PER_HOUR = 10_000
DEFAULT_NUM_DAYS = 3
DEFAULT_ERROR_RATE_PERCENT = "0.01"
DEFAULT_SPIKE_RATE_PERCENT = "0.005"


class ConfigError(ValueError):
    """検証エラー。errors は (フィールドパス, メッセージ) のリスト。

    フィールドパスの例: "avg_requests_per_hour", "endpoints", "endpoints.3.path"
    """

    def __init__(self, errors: list[tuple[str, str]]):
        self.errors = errors
        super().__init__("; ".join(f"{k}: {m}" for k, m in errors))

    def as_dict(self) -> dict[str, list[str]]:
        result: dict[str, list[str]] = {}
        for key, msg in self.errors:
            result.setdefault(key, []).append(msg)
        return result


@dataclass(frozen=True)
class TimeBand:
    kind: str
    start: int  # 0〜23時(含む)
    end: int  # 1〜24時(含まない)
    percent: Decimal

    @property
    def hours(self) -> range:
        return range(self.start, self.end)

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "start": self.start, "end": self.end, "percent": _dec_str(self.percent)}


@dataclass(frozen=True)
class Endpoint:
    method: str
    path: str
    weight: Decimal

    def to_dict(self) -> dict[str, Any]:
        return {"method": self.method, "path": self.path, "weight": _dec_str(self.weight)}


@dataclass(frozen=True)
class ErrorStatus:
    code: int
    weight: Decimal

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "weight": _dec_str(self.weight)}


@dataclass(frozen=True)
class GenerationConfig:
    avg_requests_per_hour: int
    start_date: dt.date
    num_days: int
    error_rate_percent: Decimal
    spike_rate_percent: Decimal
    base_url: BaseUrl
    time_bands: tuple[TimeBand, ...]
    endpoints: tuple[Endpoint, ...]
    error_statuses: tuple[ErrorStatus, ...]
    seed: int | None = None
    schema_version: int = field(default=SCHEMA_VERSION)

    # ---- 派生値 ----
    @property
    def requests_per_day(self) -> int:
        return self.avg_requests_per_hour * 24

    @property
    def total_requests(self) -> int:
        return self.avg_requests_per_hour * 24 * self.num_days

    @property
    def error_rate(self) -> Decimal:
        return self.error_rate_percent / 100

    @property
    def spike_rate(self) -> Decimal:
        return self.spike_rate_percent / 100

    @property
    def dates(self) -> list[dt.date]:
        return [self.start_date + dt.timedelta(days=i) for i in range(self.num_days)]

    def with_seed(self, seed: int | None) -> "GenerationConfig":
        return replace(self, seed=seed)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "avg_requests_per_hour": self.avg_requests_per_hour,
            "start_date": self.start_date.isoformat(),
            "num_days": self.num_days,
            "error_rate_percent": _dec_str(self.error_rate_percent),
            "spike_rate_percent": _dec_str(self.spike_rate_percent),
            "base_url": self.base_url.normalized,
            "time_bands": [b.to_dict() for b in self.time_bands],
            "endpoints": [e.to_dict() for e in self.endpoints],
            "error_statuses": [s.to_dict() for s in self.error_statuses],
            "seed": self.seed,
        }

    def fixed_parameters(self) -> dict[str, Any]:
        """初版では固定値のパラメーター。再現性のためスナップショット・manifestに記録する。"""
        return {
            "spike_error_ratio": _dec_str(SPIKE_ERROR_RATIO),
            "spike_response_time_ms": list(SPIKE_RESPONSE_TIME_RANGE),
            "server_error_response_time_ms": list(SERVER_ERROR_RESPONSE_TIME_RANGE),
            "success_lognormal": {"mean": SUCCESS_LOGNORMAL[0], "sigma": SUCCESS_LOGNORMAL[1]},
            "client_error_lognormal": {"mean": CLIENT_ERROR_LOGNORMAL[0], "sigma": CLIENT_ERROR_LOGNORMAL[1]},
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "GenerationConfig":
        return _Parser(data).parse()


def default_config_dict(today: dt.date) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "avg_requests_per_hour": DEFAULT_AVG_REQUESTS_PER_HOUR,
        "start_date": today.isoformat(),
        "num_days": DEFAULT_NUM_DAYS,
        "error_rate_percent": DEFAULT_ERROR_RATE_PERCENT,
        "spike_rate_percent": DEFAULT_SPIKE_RATE_PERCENT,
        "base_url": DEFAULT_BASE_URL,
        "time_bands": [],
        "endpoints": [{"method": m, "path": p, "weight": w} for m, p, w in DEFAULT_ENDPOINTS],
        "error_statuses": [{"code": c, "weight": w} for c, w in DEFAULT_ERROR_STATUSES],
        "seed": None,
    }


def upgrade_config_dict(data: dict[str, Any]) -> dict[str, Any]:
    """旧スキーマの設定を現行スキーマへ明示的に変換する。現時点ではv1のみ。"""
    version = data.get("schema_version", SCHEMA_VERSION)
    if version != SCHEMA_VERSION:
        raise ConfigError([("schema_version", f"未対応の設定スキーマ版です: {version}")])
    return data


# ---------------------------------------------------------------------------
# 内部実装
# ---------------------------------------------------------------------------


def _dec_str(value: Decimal) -> str:
    """Decimalを指数表記なしの正規形文字列にする(末尾の0は除去)。"""
    text = format(value.normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def parse_date(value: Any) -> dt.date:
    """YYYYMMDD または YYYY-MM-DD を受け付ける。"""
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    if not isinstance(value, str):
        raise ValueError
    text = value.strip()
    if len(text) == 8 and text.isdigit():
        return dt.date(int(text[:4]), int(text[4:6]), int(text[6:]))
    return dt.date.fromisoformat(text)


class _Parser:
    def __init__(self, data: dict[str, Any]):
        self.data = data if isinstance(data, dict) else {}
        self.errors: list[tuple[str, str]] = []

    def err(self, key: str, msg: str) -> None:
        self.errors.append((key, msg))

    # ---- 型変換ヘルパー ----
    def _int(self, key: str, value: Any, lo: int, hi: int, label: str) -> int | None:
        if isinstance(value, bool) or value is None or value == "":
            self.err(key, f"{label}を入力してください。")
            return None
        try:
            if isinstance(value, float):
                if not math.isfinite(value) or not value.is_integer():
                    raise ValueError
                number = int(value)
            elif isinstance(value, str):
                number = int(value.strip().replace(",", ""))
            else:
                number = int(value)
        except (TypeError, ValueError):
            self.err(key, f"{label}は整数で入力してください。")
            return None
        if not lo <= number <= hi:
            self.err(key, f"{label}は{lo:,}〜{hi:,}の範囲で入力してください。")
            return None
        return number

    def _decimal(self, key: str, value: Any, lo: Decimal, hi: Decimal, label: str) -> Decimal | None:
        if isinstance(value, bool) or value is None or value == "":
            self.err(key, f"{label}を入力してください。")
            return None
        try:
            number = Decimal(str(value).strip())
        except (InvalidOperation, ValueError):
            self.err(key, f"{label}は数値で入力してください。")
            return None
        if not number.is_finite():
            self.err(key, f"{label}に NaN や無限大は使えません。")
            return None
        if not lo <= number <= hi:
            self.err(key, f"{label}は{_dec_str(lo)}〜{_dec_str(hi)}の範囲で入力してください。")
            return None
        if number != number.quantize(DECIMAL_STEP):
            self.err(key, f"{label}は小数点以下6桁までで入力してください。")
            return None
        return number + Decimal(0)  # -0 を 0 に正規化

    # ---- 本体 ----
    def parse(self) -> GenerationConfig:
        d = self.data
        if d.get("schema_version", SCHEMA_VERSION) != SCHEMA_VERSION:
            raise ConfigError([("schema_version", "未対応の設定スキーマ版です。")])

        avg = self._int("avg_requests_per_hour", d.get("avg_requests_per_hour"), 1, MAX_AVG_REQUESTS_PER_HOUR, "平均リクエスト数")
        num_days = self._int("num_days", d.get("num_days"), 1, MAX_NUM_DAYS, "生成日数")

        start_date = None
        raw_date = d.get("start_date")
        if raw_date in (None, ""):
            self.err("start_date", "開始日を入力してください。")
        else:
            try:
                start_date = parse_date(raw_date)
            except (TypeError, ValueError):
                self.err("start_date", "開始日は実在する日付を YYYYMMDD または YYYY-MM-DD で入力してください。")
        if start_date is not None:
            if start_date < MIN_DATE:
                self.err("start_date", f"開始日は{MIN_DATE.isoformat()}以降を指定してください。")
                start_date = None
            elif num_days is not None:
                try:
                    start_date + dt.timedelta(days=num_days)
                except OverflowError:
                    self.err("start_date", "終了日が有効な日付の範囲を超えます。")
                    start_date = None

        error_pct = self._decimal("error_rate_percent", d.get("error_rate_percent"), Decimal(0), Decimal(100), "通常エラー率")
        spike_pct = self._decimal("spike_rate_percent", d.get("spike_rate_percent"), Decimal(0), Decimal(100), "スパイク発生率")

        base_url, url_errors = parse_base_url(d.get("base_url"))
        for msg in url_errors:
            self.err("base_url", msg)

        bands = self._parse_bands(d.get("time_bands") or [])
        endpoints = self._parse_endpoints(d.get("endpoints"))
        statuses = self._parse_error_statuses(d.get("error_statuses"))

        seed = None
        if d.get("seed") not in (None, ""):
            seed = self._int("seed", d.get("seed"), 0, MAX_SEED, "乱数シード")

        if self.errors:
            raise ConfigError(self.errors)
        return GenerationConfig(
            avg_requests_per_hour=avg,
            start_date=start_date,
            num_days=num_days,
            error_rate_percent=error_pct,
            spike_rate_percent=spike_pct,
            base_url=base_url,
            time_bands=bands,
            endpoints=endpoints,
            error_statuses=statuses,
            seed=seed,
        )

    def _parse_bands(self, raw: Any) -> tuple[TimeBand, ...]:
        if not isinstance(raw, list):
            self.err("time_bands", "時間帯の形式が不正です。")
            return ()
        if len(raw) > 24:
            self.err("time_bands", "時間帯は24件以内で指定してください。")
            return ()
        bands: list[TimeBand] = []
        ok = True
        for i, item in enumerate(raw):
            item = item if isinstance(item, dict) else {}
            key = f"time_bands.{i}"
            kind = item.get("kind")
            if kind not in BAND_KINDS:
                self.err(f"{key}.kind", "区分はオンピークかオフピークを選択してください。")
                ok = False
            start = self._int(f"{key}.start", item.get("start"), 0, 23, "開始時刻")
            end = self._int(f"{key}.end", item.get("end"), 1, 24, "終了時刻")
            pct = self._decimal(f"{key}.percent", item.get("percent"), Decimal(0), Decimal(100), "割合")
            if start is not None and end is not None and end <= start:
                self.err(f"{key}.end", "終了時刻は開始時刻より後にしてください。日付をまたぐ場合は2区間に分けてください。")
                ok = False
            if None in (start, end, pct) or not ok:
                ok = False
                continue
            bands.append(TimeBand(kind=kind, start=start, end=end, percent=pct))
        if not ok:
            return ()

        bands.sort(key=lambda b: b.start)
        covered = [False] * 24
        for b in bands:
            for h in b.hours:
                if covered[h]:
                    self.err("time_bands", f"時間帯が重複しています({h:02d}:00台)。オン/オフをまたいでも重複はできません。")
                    return ()
                covered[h] = True
        total = sum((b.percent for b in bands), Decimal(0))
        if total > 100:
            self.err("time_bands", f"時間帯の割合の合計が100%を超えています(合計{_dec_str(total)}%)。")
            return ()
        if bands and all(covered) and total != 100:
            self.err("time_bands", f"24時間すべてを指定した場合は割合の合計を100%にしてください(合計{_dec_str(total)}%)。")
            return ()
        return tuple(bands)

    def _parse_weight(self, key: str, value: Any) -> Decimal | None:
        return self._decimal(key, value, Decimal(0), MAX_WEIGHT, "重み")

    def _parse_endpoints(self, raw: Any) -> tuple[Endpoint, ...]:
        if not isinstance(raw, list) or not raw:
            self.err("endpoints", "エンドポイントを1件以上指定してください。")
            return ()
        if len(raw) > MAX_ENDPOINTS:
            self.err("endpoints", f"エンドポイントは{MAX_ENDPOINTS}件以内で指定してください。")
            return ()
        result: list[Endpoint] = []
        seen: set[tuple[str, str]] = set()
        for i, item in enumerate(raw):
            item = item if isinstance(item, dict) else {}
            key = f"endpoints.{i}"
            method = str(item.get("method") or "").upper()
            path = item.get("path")
            path = "" if path is None else path
            weight = self._parse_weight(f"{key}.weight", item.get("weight"))
            valid = True
            if method not in HTTP_METHODS:
                self.err(f"{key}.method", "HTTPメソッドを選択してください。")
                valid = False
            for msg in validate_relative_path(path):
                self.err(f"{key}.path", msg)
                valid = False
            if valid and (method, path) in seen:
                self.err(f"{key}.path", f"メソッドと相対パスの組が重複しています({method} {path or '(空)'})。")
                valid = False
            if valid and weight is not None:
                seen.add((method, path))
                result.append(Endpoint(method=method, path=path, weight=weight))
        if result and len(result) == len(raw) and not any(e.weight > 0 for e in result):
            self.err("endpoints", "少なくとも1件のエンドポイントに正の重みを指定してください。")
        return tuple(result)

    def _parse_error_statuses(self, raw: Any) -> tuple[ErrorStatus, ...]:
        if not isinstance(raw, list) or not raw:
            self.err("error_statuses", "エラーステータスを1件以上指定してください。")
            return ()
        if len(raw) > MAX_ERROR_STATUSES:
            self.err("error_statuses", f"エラーステータスは{MAX_ERROR_STATUSES}件以内で指定してください。")
            return ()
        result: list[ErrorStatus] = []
        seen: set[int] = set()
        for i, item in enumerate(raw):
            item = item if isinstance(item, dict) else {}
            key = f"error_statuses.{i}"
            code = self._int(f"{key}.code", item.get("code"), 400, 599, "ステータスコード")
            weight = self._parse_weight(f"{key}.weight", item.get("weight"))
            if code is not None and code in seen:
                self.err(f"{key}.code", f"ステータスコード{code}が重複しています。")
                continue
            if code is not None and weight is not None:
                seen.add(code)
                result.append(ErrorStatus(code=code, weight=weight))
        if result and len(result) == len(raw) and not any(s.weight > 0 for s in result):
            self.err("error_statuses", "少なくとも1件のエラーステータスに正の重みを指定してください。")
        return tuple(result)
