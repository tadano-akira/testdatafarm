"""日別総件数の時間帯別整数配分(仕様書第5.4節)。

1. 指定区間と「未指定時間全体」をグループとし、N_day × 割合 を二段階の最大剰余法で整数化する。
2. 各グループの件数を所属時間へ均等配分し、余りは早い時間から1件ずつ配る。
どの日でも合計が必ず N_day になる。
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_FLOOR, Decimal

from .config import GenerationConfig, TimeBand


@dataclass(frozen=True)
class GroupAllocation:
    label: str  # "on_peak" / "off_peak" / "unspecified"
    start: int | None
    end: int | None
    hours: tuple[int, ...]
    percent: Decimal
    count: int

    @property
    def per_hour(self) -> Decimal:
        return Decimal(self.count) / len(self.hours) if self.hours else Decimal(0)


def allocate_groups(n_day: int, bands: tuple[TimeBand, ...]) -> list[GroupAllocation]:
    covered = set()
    for b in bands:
        covered.update(b.hours)
    unspecified = tuple(h for h in range(24) if h not in covered)

    groups: list[tuple[str, int | None, int | None, tuple[int, ...], Decimal]] = [
        (b.kind, b.start, b.end, tuple(b.hours), b.percent) for b in sorted(bands, key=lambda b: b.start)
    ]
    if unspecified:
        remaining = Decimal(100) - sum((b.percent for b in bands), Decimal(0))
        groups.append(("unspecified", None, None, unspecified, remaining))

    exact = [Decimal(n_day) * pct / Decimal(100) for *_, pct in groups]
    floors = [int(x.to_integral_value(rounding=ROUND_FLOOR)) for x in exact]
    remainder = n_day - sum(floors)
    # 小数部分の大きい順。同率は開始時刻順、未指定グループは最後。
    order = sorted(
        range(len(groups)),
        key=lambda i: (-(exact[i] - floors[i]), groups[i][0] == "unspecified", groups[i][1] or 0),
    )
    counts = list(floors)
    for i in order[:remainder]:
        counts[i] += 1

    return [
        GroupAllocation(label=g[0], start=g[1], end=g[2], hours=g[3], percent=g[4], count=c)
        for g, c in zip(groups, counts)
    ]


def hourly_counts(n_day: int, bands: tuple[TimeBand, ...]) -> list[int]:
    result = [0] * 24
    for group in allocate_groups(n_day, bands):
        if not group.hours:
            continue
        q, r = divmod(group.count, len(group.hours))
        for i, h in enumerate(sorted(group.hours)):
            result[h] = q + (1 if i < r else 0)
    assert sum(result) == n_day
    return result


def hourly_counts_for(config: GenerationConfig) -> list[int]:
    return hourly_counts(config.requests_per_day, config.time_bands)


def density_warnings(config: GenerationConfig) -> list[str]:
    """オンピークの密度が未指定時間より低い等、意図と逆に見える指定を注意表示する(入力自体は許容)。"""
    groups = allocate_groups(config.requests_per_day, config.time_bands)
    unspec = next((g for g in groups if g.label == "unspecified"), None)
    warnings: list[str] = []
    if unspec is None:
        return warnings
    base = unspec.per_hour
    for g in groups:
        if g.label == "on_peak" and g.per_hour < base:
            warnings.append(
                f"オンピーク {g.start:02d}:00–{g.end:02d}:00 の1時間あたり件数({g.per_hour:,.0f})が"
                f"未指定時間({base:,.0f})より少なくなっています。"
            )
        if g.label == "off_peak" and g.per_hour > base:
            warnings.append(
                f"オフピーク {g.start:02d}:00–{g.end:02d}:00 の1時間あたり件数({g.per_hour:,.0f})が"
                f"未指定時間({base:,.0f})より多くなっています。"
            )
    return warnings
