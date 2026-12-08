"""Deterministic, provider-free facts for the V22 headline narrative.

The database chooses aggregate counts; application code applies the product's
ranking and threshold vocabulary.  This module deliberately has no config,
task, HTTP, or LLM dependency so the resulting packet remains reproducible.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import pairwise
from statistics import median
from typing import Any

from django.db import OperationalError, connection, transaction
from django.db.models import Count, Min, Q

from core.classification_contract import (
    CANONICAL_POST_TYPE_KEYS,
    CANONICAL_PRODUCT_LABEL_KEYS,
    COMPATIBLE_TAXONOMY_VERSIONS,
    CONTRACT_VERSION,
    NATIONALISM_KEYS,
    SENTIMENT_KEYS,
    taxonomy_crosswalk_rows,
)
from core.models import HarvestBacklogWindow, PostBrand

ALLOWED_TREND_WINDOWS = frozenset({1, 7, 30, 365})
FACT_PACKET_SCHEMA_VERSION = 1
ANALYTICAL_FACT_SCHEMA_VERSION = 2
MAX_DETAIL_CANDIDATES = 12
MAX_EPISODES_PER_CANDIDATE = 3
_RANK_FAMILY_KEYS = (
    "volume",
    "engagement",
    "post_type",
    "product_label",
    "sentiment",
    "nationalism",
)
_METADATA_FAMILY_KEYS = (
    "post_type",
    "product_label",
    "sentiment",
    "china_nationalism",
    "us_nationalism",
)
_POST_KINDS = ("source_post", "repost", "quote")
_EARLIEST_NOT_PROVIDED = object()


@dataclass(frozen=True, slots=True)
class TrendWindowSchedule:
    coarse_bucket_count: int
    coarse_bucket_seconds: int
    fine_bucket_count: int
    fine_bucket_seconds: int

    def as_packet(self) -> dict[str, dict[str, int]]:
        return {
            "coarse": {
                "bucket_count": self.coarse_bucket_count,
                "duration_seconds": self.coarse_bucket_seconds,
            },
            "fine": {
                "bucket_count": self.fine_bucket_count,
                "duration_seconds": self.fine_bucket_seconds,
            },
        }


@dataclass(frozen=True, slots=True)
class TrendCandidateKey:
    """Serializable identity for a full-window or exceptional-episode fact."""

    candidate_id: str
    brand_key: str
    kind: str
    start_at: datetime
    end_at: datetime

    def as_packet(self) -> dict[str, str]:
        return {
            "candidate_id": self.candidate_id,
            "brand_key": self.brand_key,
            "kind": self.kind,
            "start_at": _iso_utc(self.start_at),
            "end_at": _iso_utc(self.end_at),
        }


@dataclass(frozen=True, slots=True)
class TrendFactThresholds:
    """Product-owned defaults, injectable later from the runtime config SSOT."""

    min_posts: int = 20
    min_authors: int = 10
    contested_ratio: Decimal = Decimal("0.80")
    minimum_coverage: Decimal = Decimal("0.75")
    long_window_allowance_bps: int = 100
    surging_ratio: Decimal = Decimal("1.50")
    rising_ratio: Decimal = Decimal("1.15")
    steady_ratio: Decimal = Decimal("0.85")
    episode_peak_ratio: Decimal = Decimal("3.0")

    def __post_init__(self) -> None:
        if self.min_posts < 1 or self.min_authors < 1:
            raise ValueError("post and author floors must be positive")
        ratios = (
            self.contested_ratio,
            self.minimum_coverage,
            self.surging_ratio,
            self.rising_ratio,
            self.steady_ratio,
            self.episode_peak_ratio,
        )
        if any(not isinstance(value, Decimal) for value in ratios):
            raise TypeError("trend ratios must be Decimal values")
        if not Decimal(0) <= self.contested_ratio <= Decimal(1):
            raise ValueError("contested_ratio must be between zero and one")
        if not Decimal(0) <= self.minimum_coverage <= Decimal(1):
            raise ValueError("minimum_coverage must be between zero and one")
        if not (
            self.surging_ratio
            >= self.rising_ratio
            >= self.steady_ratio
            >= Decimal(0)
        ):
            raise ValueError("momentum ratios must be descending and nonnegative")
        if self.episode_peak_ratio < Decimal(1):
            raise ValueError("episode_peak_ratio must be at least one")


DEFAULT_TREND_THRESHOLDS = TrendFactThresholds()
FINANCE_FACT_VERSION = "activity-context-v1"
MATCHED_HISTORY_POLICY = "utc-weekly-offsets-8-min4-v1"

_WINDOW_SCHEDULES = {
    1: TrendWindowSchedule(8, 3 * 60 * 60, 96, 15 * 60),
    7: TrendWindowSchedule(7, 24 * 60 * 60, 168, 60 * 60),
    30: TrendWindowSchedule(10, 3 * 24 * 60 * 60, 30, 24 * 60 * 60),
    365: TrendWindowSchedule(12, 2_628_000, 365, 24 * 60 * 60),
}


def matched_history_summary(
    intervals: Sequence[Mapping[str, Any]], *, as_of: datetime, window_days: int,
    observed_count: int, regime: str | None,
    minimum_coverage: Decimal = DEFAULT_TREND_THRESHOLDS.minimum_coverage,
) -> dict[str, Any]:
    """Admit only distinct, completed, provenance-backed weekly matches.

    Stored post timestamps alone never attest collection completeness. The
    current DB adapter deliberately leaves coverage/regime unproven because
    current cursors and the latest config hash are not historical receipts.
    """
    summary = {"policy": MATCHED_HISTORY_POLICY, "timezone": "UTC",
               "state": "unavailable", "sample_size": 0}
    if window_days not in {1, 7}:
        return {**summary, "reason": "window_not_supported"}
    cutoff = _as_utc(as_of)
    duration = timedelta(days=window_days)
    expected_bounds = {(cutoff - duration - timedelta(weeks=w), cutoff - timedelta(weeks=w))
                       for w in range(1, 9)}
    eligible = {}
    for row in intervals[:8]:
        start, end = _parse_utc(str(row["start_at"])), _parse_utc(str(row["end_at"]))
        if ((start, end) not in expected_bounds or not row.get("coverage_proven")
                or not regime or row.get("regime") != regime
                or row.get("backlog_overlap")
                or Decimal(str(row.get("coverage") or 0)) < minimum_coverage):
            continue
        eligible[(start, end)] = int(row.get("post_count") or 0)
    summary["sample_size"] = len(eligible)
    if len(eligible) < 4:
        return {**summary, "reason": "insufficient_proven_comparable_intervals"}
    mean = Decimal(sum(eligible.values())) / Decimal(len(eligible))
    if mean <= 0:
        return {**summary, "reason": "zero_expected_activity"}
    return {
        **summary, "state": "available",
        "start_at": _iso_utc(min(start for start, _ in eligible)),
        "end_at": _iso_utc(max(end for _, end in eligible)),
        "expected_posts_per_hour": _decimal_string(mean / Decimal(24 * window_days)),
        "observed_expected_ratio": _decimal_string(Decimal(observed_count) / mean),
    }


def build_finance_context(
    brand_key: str, series: Sequence[Mapping[str, Any]], *, as_of: datetime,
    window_days: int, bucket_seconds: int, selected_coverage: Mapping[str, Any],
    thresholds: TrendFactThresholds = DEFAULT_TREND_THRESHOLDS,
    history: Sequence[Mapping[str, Any]] = (),
    participation: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Measure completed bucket rates, keeping overall and recent change apart."""
    cutoff = _as_utc(as_of)
    observed = int((participation or {}).get("post_count") or 0)
    context = {
        "version": FINANCE_FACT_VERSION,
        "historical_status": matched_history_summary(
            history, as_of=cutoff, window_days=window_days, observed_count=observed,
            regime=(participation or {}).get("regime"), minimum_coverage=thresholds.minimum_coverage,
        ),
        "shape_status": {"state": "unavailable", "reason": "insufficient_completed_buckets"},
        "facts": [], "phases": [], "history_intervals": list(history),
    }
    current_start = cutoff - timedelta(days=window_days)

    def add(metric, value, unit, start, end, *, basis="within_window", **extra):
        item = {
            "fact_id": f"f:{brand_key}:activity:{metric}", "family": "activity", "metric": metric,
            "source_value": _decimal_string(Decimal(value)), "unit": unit,
            "fact_scope": {"brand_key": brand_key, "start_at": _iso_utc(start),
                           "end_at": _iso_utc(end), "basis": basis,
                           "denominator": "observed_posts", "coverage": {"status": "observed_only"}},
            **extra,
        }
        context["facts"].append(item)
        return item["fact_id"]

    if participation and participation.get("status") == "available":
        for metric, unit in (("distinct_authors", "authors"), ("deduplicated_sources", "sources")):
            add(metric, int(participation.get(metric) or 0), unit, current_start, cutoff,
                basis="observed_participation_not_adoption")
    complete = []
    for row in series:
        start, end = _parse_utc(str(row["start_at"])), _parse_utc(str(row["end_at"]))
        duration = Decimal(str((end - start).total_seconds()))
        if start < current_start or end > cutoff or duration < bucket_seconds or row.get("complete") is False:
            continue
        count = int(row.get("post_count") or 0)
        complete.append((start, end, Decimal(count) * 3600 / duration, count))
    complete.sort(key=lambda row: row[0])
    if len(complete) < 2:
        return context
    if any(before[1] != after[0] for before, after in pairwise(complete)):
        context["shape_status"]["reason"] = "noncontiguous_buckets"
        return context
    if selected_coverage.get("known_backlog_overlap") or selected_coverage.get("state") != "sufficient":
        context["shape_status"]["reason"] = "collection_incomplete"
        return context
    context["shape_status"] = {"state": "available", "completed_bucket_count": len(complete)}
    rates = [row[2] for row in complete]
    start, end = complete[0][0], complete[-1][1]
    net = rates[-1] - rates[0]
    steps = [after - before for before, after in pairwise(rates)]
    movement = sum(abs(step) for step in steps)
    add("directional_efficiency", abs(net) / movement if movement else Decimal(0), "ratio", start, end)
    for metric, first, last, since in (
        ("overall_rate_change_pct", rates[0], rates[-1], start),
        ("recent_rate_change_pct", rates[-2], rates[-1], complete[-2][0]),
    ):
        if first > 0:
            change = (last - first) * 100 / first
            add(metric, change, "percent", since, end, basis="completed_bucket_rate_change",
                direction="increase" if change > 0 else "decrease" if change < 0 else "flat",
                current_value=_decimal_string(last), baseline_value=_decimal_string(first))
    peak_index = max(range(len(rates)), key=lambda index: (rates[index], -index))
    peak = rates[peak_index]
    peak_id = add("peak_post_rate", peak, "posts_per_hour", complete[peak_index][0], complete[peak_index][1])
    add("hours_since_peak", Decimal(str((end - complete[peak_index][1]).total_seconds())) / 3600,
        "hours", complete[peak_index][1], end)
    drop_id = None
    if peak:
        drop_id = add("drop_from_peak_pct", (peak - rates[-1]) * 100 / peak, "percent",
                      complete[peak_index][0], end, basis="peak_to_latest_completed_bucket")
    norm = context["historical_status"]
    if norm["state"] == "available":
        add("observed_expected_ratio", Decimal(norm["observed_expected_ratio"]), "ratio",
            current_start, cutoff, basis="matched_historical_expectation")
        expected_rate = Decimal(norm["expected_posts_per_hour"])
        add("recent_expected_ratio", rates[-1] / expected_rate, "ratio", complete[-1][0], end,
            basis="matched_historical_expectation")

    # Phase vocabulary is diagnostic and bounded; no historical-elevation
    # language is emitted without a proven matched expectation.
    def phase(kind, first, last, refs):
        return {"kind": kind, "start_at": _iso_utc(complete[first][0]),
                "end_at": _iso_utc(complete[last][1]), "fact_ids": refs,
                "provisional": last == len(complete) - 1}

    enough = sum(row[3] for row in complete) >= thresholds.min_posts
    middle = median(rates)
    bursts = [index for index in range(1, len(rates) - 1)
              if middle > 0 and rates[index] >= middle * Decimal("1.5")
              and rates[index] > rates[index - 1] and rates[index] > rates[index + 1]]
    # The observed window maximum may sit at an edge, where a fall on both
    # sides cannot yet be established. Keep it distinct from interior peaks.
    peaks = sorted(set(bursts) | {peak_index})
    if enough and bursts and len(peaks) >= 2:
        strongest = sorted(sorted(peaks, key=lambda index: (-rates[index], index))[:2])
        context["peak_windows"] = []
        for index in strongest:
            lower, upper, rate, _ = complete[index]
            fact_id = peak_id if index == peak_index else add(
                "secondary_peak_post_rate", rate, "posts_per_hour", lower, upper,
                basis="local_peak_at_least_1_5x_window_median_rate",
            )
            context["peak_windows"].append(phase("peak", index, index, [fact_id]))
    if enough and len(bursts) >= 2:
        burst_id = add("separated_peak_count", len(bursts), "peaks", start, end,
                       basis="local_peaks_at_least_1_5x_window_median_rate")
        context["phases"].append(phase("repeated_bursts", bursts[0], bursts[-1], [burst_id]))
    elif enough and peak_index > 0 and rates[0] > 0 and peak / rates[0] >= thresholds.episode_peak_ratio:
        context["phases"].append(phase("buildup", 0, peak_index - 1, [peak_id]))
        context["phases"].append(phase("spike", peak_index, peak_index, [peak_id]))
    if enough and peak_index < len(complete) - 1 and peak and rates[-1] / peak < thresholds.steady_ratio:
        after_peak = bursts[-1] + 1 if len(bursts) >= 2 else peak_index + 1
        context["phases"].append(phase("cooling", after_peak, len(complete) - 1, [peak_id, drop_id]))
    if enough and norm["state"] == "available":
        expected = Decimal(norm["expected_posts_per_hour"])
        if all(rate >= expected * thresholds.surging_ratio for rate in rates[-2:]):
            context["phases"] = [phase("sustained_elevated", len(rates) - 2, len(rates) - 1,
                                       [f"f:{brand_key}:activity:recent_expected_ratio"])]
        elif peak >= expected * thresholds.episode_peak_ratio and thresholds.steady_ratio <= rates[-1] / expected <= thresholds.rising_ratio:
            context["phases"] = context["phases"][:2] + [phase(
                "return_to_usual", len(rates) - 1, len(rates) - 1,
                [f"f:{brand_key}:activity:recent_expected_ratio", peak_id],
            )]
    return context


def fetch_finance_observations(
    brand_keys: Sequence[str], *, window_days: int, as_of: datetime,
    observed_at: datetime | None = None,
    include_fine: bool = False,
    include_history: bool = True,
    include_participation: bool = True,
    timeout_ms: int = 10_000,
    verified_intervals: Mapping[str, Sequence[tuple[datetime, datetime]]] | None = None,
) -> dict[str, dict[str, Any]]:
    """One bounded aggregate read; never infer historical collection receipts.

    At most 100 brands × (12 current buckets + 8 history intervals) leave SQL.
    The savepoint allows this optional family to report resource_limited after
    a statement timeout without losing the surrounding read-only snapshot.
    """
    from monitor.home_count_summary import home_counts_usable_boundary
    from monitor.trend_narrative_coverage import covers_interval

    _validate_window(window_days)
    if (
        not isinstance(timeout_ms, int)
        or isinstance(timeout_ms, bool)
        or not (1_000 <= timeout_ms <= 60_000)
    ):
        raise ValueError("invalid_statement_timeout")
    keys = sorted(set(brand_keys))
    if len(keys) > 100:
        raise ValueError("finance_brand_cap_exceeded")
    if not keys:
        return {}
    cutoff = _as_utc(as_of)
    start = cutoff - timedelta(days=window_days)
    schedule = _WINDOW_SCHEDULES[window_days]
    bounds = [
        (start + timedelta(seconds=schedule.coarse_bucket_seconds * index),
         min(cutoff, start + timedelta(seconds=schedule.coarse_bucket_seconds * (index + 1))),
         "current") for index in range(schedule.coarse_bucket_count)
    ]
    has_fine = include_fine and (window_days == 1 or verified_intervals is not None)
    if has_fine:
        bounds += [
            (start + timedelta(seconds=schedule.fine_bucket_seconds * index),
             start + timedelta(seconds=schedule.fine_bucket_seconds * (index + 1)), "fine")
            for index in range(schedule.fine_bucket_count)
        ]
    has_history = include_history and verified_intervals is None and not observed_at and window_days in {1, 7}
    history_start_index = len(bounds) + 1
    if has_history:
        bounds += [(start - timedelta(weeks=week), cutoff - timedelta(weeks=week), "history")
                   for week in range(1, 9)]
    # No raw post text escapes this aggregation. Quotations sharing a parent
    # are one source; otherwise identical normalized source text is one source.
    with_breadth = verified_intervals is None and include_participation
    participation_index = len(bounds) + 1
    result = {key: {"status": "available", "series": [], "history": [], "participation": {}}
              for key in keys}
    # Current full-window breadth cannot be obtained by summing bucket-distinct
    # counts. Add that exact interval to the same query instead.
    if with_breadth:
        bounds.append((start, cutoff, "participation"))
    eligible = None
    observation_cutoff = _as_utc(observed_at) if observed_at else cutoff
    if verified_intervals is not None:
        eligible = {(key, index) for key in keys
                    for index, (lower, upper, _) in enumerate(bounds, start=1)
                    if covers_interval(verified_intervals[key], lower, upper)}
        if not eligible:
            return result
        brand_ids, bucket_ids = map(list, zip(*sorted(eligible), strict=True))
    mv_eligible = (
        not has_history
        and not with_breadth
        and start.timestamp() % 900 == 0
        and cutoff.timestamp() % 900 == 0
    )
    try:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SELECT current_setting('statement_timeout')")
            original_timeout = cursor.fetchone()[0]
            cursor.execute("SELECT set_config('statement_timeout', %s, true)", [str(timeout_ms)])
            boundary = (
                home_counts_usable_boundary(
                    cursor, start=start, end=cutoff, observation_cutoff=observation_cutoff,
                )
                if mv_eligible
                else None
            )
            if boundary is not None:
                # Every coarse/fine bucket duration across 1d/7d/30d/365d is an exact
                # multiple of 900s, so 15-minute aligned windows never straddle a bin.
                combined_cte = """
                    combined AS (
                        SELECT h.brand_id::text AS brand_id,
                               EXTRACT(EPOCH FROM h.bucket_start - %s::timestamptz) AS offset_seconds,
                               h.post_count::bigint AS n
                        FROM home_brand_time_counts h
                        WHERE h.brand_id = ANY(%s::varchar[] COLLATE case_insensitive)
                          AND h.bucket_start >= %s::timestamptz
                          AND h.bucket_start < %s::timestamptz
                        UNION ALL
                        SELECT pb.brand_id::text AS brand_id,
                               EXTRACT(EPOCH FROM pt.created_at - %s::timestamptz) AS offset_seconds,
                               1::bigint AS n
                        FROM posts pt
                        CROSS JOIN LATERAL (
                            SELECT brand_id FROM posts_brands
                            WHERE post_id = pt.tweet_id AND brand_id = ANY(%s::text[])
                            OFFSET 0
                        ) pb
                        WHERE pt.created_at >= %s::timestamptz
                          AND pt.created_at < %s::timestamptz
                          AND pt.fetched_at <= %s::timestamptz
                    )
                """
                mv_end = min(boundary, cutoff)
                args: list[Any] = [
                    start, keys, start, mv_end,
                    start, keys, mv_end, cutoff, observation_cutoff,
                ]
                if has_fine:
                    bucket_cte = """
                        bucketed AS (
                            SELECT c.brand_id, b.idx, c.n
                            FROM combined c
                            CROSS JOIN LATERAL (VALUES
                                (1 + floor(c.offset_seconds / %s)::bigint),
                                (%s + 1 + floor(c.offset_seconds / %s)::bigint)
                            ) AS b(idx)
                        )
                    """
                    args.extend([
                        schedule.coarse_bucket_seconds,
                        schedule.coarse_bucket_count,
                        schedule.fine_bucket_seconds,
                    ])
                else:
                    bucket_cte = """
                        bucketed AS (
                            SELECT c.brand_id,
                                   (1 + floor(c.offset_seconds / %s)::bigint) AS idx,
                                   c.n
                            FROM combined c
                        )
                    """
                    args.append(schedule.coarse_bucket_seconds)
                if verified_intervals is not None:
                    sql = f"""
                        WITH eligible AS (
                            SELECT * FROM unnest(%s::text[], %s::bigint[]) AS e(brand_id, idx)
                        ), {combined_cte}, {bucket_cte}
                        SELECT b.brand_id, b.idx, sum(b.n)::bigint, 0::bigint AS authors, 0::bigint AS sources
                        FROM bucketed b
                        JOIN eligible e ON e.brand_id = b.brand_id AND e.idx = b.idx
                        GROUP BY b.brand_id, b.idx
                        ORDER BY b.brand_id, b.idx
                    """
                    args = [brand_ids, bucket_ids, *args]
                else:
                    sql = f"""
                        WITH {combined_cte}, {bucket_cte}
                        SELECT b.brand_id, b.idx, sum(b.n)::bigint, 0::bigint AS authors, 0::bigint AS sources
                        FROM bucketed b
                        GROUP BY b.brand_id, b.idx
                        ORDER BY b.brand_id, b.idx
                    """
            elif verified_intervals is not None:
                # Compute each post's bucket index(es) before joining eligible on
                # (brand_id, idx) so PostgreSQL never reorders into a brand-only
                # Cartesian join against eligible buckets.
                if has_fine:
                    sql = """
                        WITH eligible AS (
                            SELECT * FROM unnest(%s::text[], %s::bigint[]) AS e(brand_id, idx)
                        ), bucketed AS (
                            SELECT pb.brand_id, b.idx
                            FROM posts p
                            JOIN posts_brands pb ON pb.post_id = p.tweet_id
                            CROSS JOIN LATERAL (VALUES
                                (1 + floor(EXTRACT(EPOCH FROM p.created_at - %s::timestamptz) / %s)::bigint),
                                (%s + 1 + floor(EXTRACT(EPOCH FROM p.created_at - %s::timestamptz) / %s)::bigint)
                            ) AS b(idx)
                            WHERE p.created_at >= %s::timestamptz AND p.created_at < %s::timestamptz
                              AND p.fetched_at <= %s::timestamptz AND pb.brand_id = ANY(%s::text[])
                        )
                        SELECT b.brand_id, b.idx, count(*)::bigint, 0 AS authors, 0 AS sources
                        FROM bucketed b
                        JOIN eligible e ON e.brand_id = b.brand_id AND e.idx = b.idx
                        GROUP BY b.brand_id, b.idx
                        ORDER BY b.brand_id, b.idx
                    """
                    args = [brand_ids, bucket_ids, start, schedule.coarse_bucket_seconds,
                            schedule.coarse_bucket_count, start, schedule.fine_bucket_seconds,
                            start, cutoff, observation_cutoff, keys]
                else:
                    sql = """
                        WITH eligible AS (
                            SELECT * FROM unnest(%s::text[], %s::bigint[]) AS e(brand_id, idx)
                        ), bucketed AS (
                            SELECT pb.brand_id,
                                   (1 + floor(EXTRACT(EPOCH FROM p.created_at - %s::timestamptz) / %s)::bigint) AS idx
                            FROM posts p
                            JOIN posts_brands pb ON pb.post_id = p.tweet_id
                            WHERE p.created_at >= %s::timestamptz AND p.created_at < %s::timestamptz
                              AND p.fetched_at <= %s::timestamptz AND pb.brand_id = ANY(%s::text[])
                        )
                        SELECT b.brand_id, b.idx, count(*)::bigint, 0 AS authors, 0 AS sources
                        FROM bucketed b
                        JOIN eligible e ON e.brand_id = b.brand_id AND e.idx = b.idx
                        GROUP BY b.brand_id, b.idx
                        ORDER BY b.brand_id, b.idx
                    """
                    args = [brand_ids, bucket_ids, start, schedule.coarse_bucket_seconds,
                            start, cutoff, observation_cutoff, keys]
            else:
                # Read [start, cutoff) once via created_at range index instead of
                # joining posts against a multi-interval bounds table (which can force
                # a full-table Seq Scan on posts).
                if with_breadth:
                    ctes = [
                        """current_posts AS MATERIALIZED (
                            SELECT pb.brand_id::text AS brand_id,
                                   EXTRACT(EPOCH FROM p.created_at - %s::timestamptz) AS offset_seconds,
                                   p.author_id,
                                   coalesce(
                                       p.quoted_status_id::text,
                                       nullif(md5(lower(regexp_replace(btrim(coalesce(p.text, '')), '\\s+', ' ', 'g'))), md5('')),
                                       p.tweet_id::text
                                   ) AS source_sig
                            FROM posts p
                            JOIN posts_brands pb ON pb.post_id = p.tweet_id
                            WHERE p.created_at >= %s::timestamptz AND p.created_at < %s::timestamptz
                              AND p.fetched_at <= %s::timestamptz AND pb.brand_id = ANY(%s::text[])
                        )"""
                    ]
                else:
                    ctes = [
                        """current_posts AS MATERIALIZED (
                            SELECT pb.brand_id::text AS brand_id,
                                   EXTRACT(EPOCH FROM p.created_at - %s::timestamptz) AS offset_seconds
                            FROM posts p
                            JOIN posts_brands pb ON pb.post_id = p.tweet_id
                            WHERE p.created_at >= %s::timestamptz AND p.created_at < %s::timestamptz
                              AND p.fetched_at <= %s::timestamptz AND pb.brand_id = ANY(%s::text[])
                        )"""
                    ]
                args = [start, start, cutoff, observation_cutoff, keys]
                if has_fine:
                    bucket_branch = """
                        SELECT c.brand_id, b.idx, count(*)::bigint AS cnt, 0::bigint AS authors, 0::bigint AS sources
                        FROM current_posts c
                        CROSS JOIN LATERAL (VALUES
                            (1 + floor(c.offset_seconds / %s)::bigint),
                            (%s + 1 + floor(c.offset_seconds / %s)::bigint)
                        ) AS b(idx)
                        GROUP BY c.brand_id, b.idx
                    """
                    bucket_args: list[Any] = [
                        schedule.coarse_bucket_seconds,
                        schedule.coarse_bucket_count,
                        schedule.fine_bucket_seconds,
                    ]
                else:
                    bucket_branch = """
                        SELECT c.brand_id, (1 + floor(c.offset_seconds / %s)::bigint) AS idx,
                               count(*)::bigint AS cnt, 0::bigint AS authors, 0::bigint AS sources
                        FROM current_posts c
                        GROUP BY c.brand_id, 2
                    """
                    bucket_args = [schedule.coarse_bucket_seconds]
                branches = [bucket_branch]
                branch_args: list[Any] = [*bucket_args]
                if with_breadth:
                    branches.append("""
                        SELECT c.brand_id, %s::bigint AS idx, count(*)::bigint AS cnt,
                               count(DISTINCT c.author_id)::bigint AS authors,
                               count(DISTINCT c.source_sig)::bigint AS sources
                        FROM current_posts c
                        GROUP BY c.brand_id
                    """)
                    branch_args.append(participation_index)
                if has_history:
                    ctes.append(
                        """history_bounds AS (
                            SELECT * FROM unnest(%s::timestamptz[], %s::timestamptz[], %s::bigint[]) AS h(start_at, end_at, idx)
                        )"""
                    )
                    hist_rows = bounds[history_start_index - 1 : history_start_index - 1 + 8]
                    args.extend([
                        [row[0] for row in hist_rows],
                        [row[1] for row in hist_rows],
                        list(range(history_start_index, history_start_index + len(hist_rows))),
                    ])
                    branches.append("""
                        SELECT h.brand_id, hb.idx, h.cnt, 0::bigint AS authors, 0::bigint AS sources
                        FROM history_bounds hb
                        CROSS JOIN LATERAL (
                            SELECT pb.brand_id::text AS brand_id, count(*)::bigint AS cnt
                            FROM posts p
                            JOIN posts_brands pb ON pb.post_id = p.tweet_id
                            WHERE p.created_at >= hb.start_at AND p.created_at < hb.end_at
                              AND p.fetched_at <= %s::timestamptz AND pb.brand_id = ANY(%s::text[])
                            GROUP BY pb.brand_id
                        ) h
                    """)
                    branch_args.extend([observation_cutoff, keys])
                sql = f"WITH {', '.join(ctes)} {' UNION ALL '.join(branches)} ORDER BY 1, 2"
                args.extend(branch_args)
            cursor.execute(sql, args)
            rows = cursor.fetchall()
            cursor.execute("SELECT set_config('statement_timeout', %s, true)", [original_timeout])
    except OperationalError as exc:
        if getattr(exc.__cause__, "sqlstate", None) != "57014":
            raise
        return {key: {"status": "resource_limited", "series": [], "history": [], "participation": {}}
                for key in keys}
    values = {(str(key), int(index)): (int(count), int(authors), int(sources))
              for key, index, count, authors, sources in rows}
    for key in keys:
        for index, (lower, upper, kind) in enumerate(bounds, start=1):
            if eligible is not None and (key, index) not in eligible:
                continue
            count, authors, sources = values.get((key, index), (0, 0, 0))
            row = {"start_at": _iso_utc(lower), "end_at": _iso_utc(upper), "post_count": count}
            if kind == "current":
                result[key]["series"].append(row)
            elif kind == "fine":
                result[key].setdefault("fine", []).append(row)
            elif kind == "history":
                # These are observed counts, not evidence of coverage or scope
                # stability. Neither CallState nor AppliedConfigSnapshot keeps
                # the interval history needed to promote them to a norm.
                result[key]["history"].append({**row, "coverage_proven": False,
                                              "reason": "historical_collection_provenance_unavailable"})
            else:
                result[key]["participation"] = {
                    "status": "available", "post_count": count,
                    "distinct_authors": authors, "deduplicated_sources": sources,
                }
        if verified_intervals is None and not with_breadth:
            result[key]["participation"] = {
                "status": "count_only",
                "post_count": sum(row["post_count"] for row in result[key]["series"]),
            }
    return result


def canonical_fact_json(packet: dict[str, Any]) -> str:
    """Return UTF-8-friendly canonical JSON for hashing and persistence."""
    return json.dumps(
        packet,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def aggregate_trend_family_facts(
    window_days: int,
    *,
    as_of: datetime,
    thresholds: TrendFactThresholds = DEFAULT_TREND_THRESHOLDS,
    earliest_at: datetime | None | object = _EARLIEST_NOT_PROVIDED,
) -> dict[str, Any]:
    """Return set-based rank inputs, metadata changes, and fine episodes.

    The caller owns the surrounding read transaction. Query count is fixed by
    family, not by brand cardinality, and only aggregate rows leave PostgreSQL.
    """
    _validate_window(window_days)
    as_of_utc = _as_utc(as_of)
    window = timedelta(days=window_days)
    window_start = as_of_utc - window
    prior_start = window_start - window
    if earliest_at is _EARLIEST_NOT_PROVIDED:
        earliest_at = earliest_trend_fact_at(as_of=as_of_utc)
    if earliest_at is not None and not isinstance(earliest_at, datetime):
        raise TypeError("earliest_at must be a datetime or None")
    if isinstance(earliest_at, datetime):
        earliest_at = _as_utc(earliest_at)

    selected_coverage = _interval_coverage(
        earliest_at=earliest_at,
        start_at=window_start,
        end_at=as_of_utc,
    )
    prior_coverage = _interval_coverage(
        earliest_at=earliest_at,
        start_at=prior_start,
        end_at=window_start,
    )
    unresolved_backlog_intervals = _unresolved_backlog_intervals(
        start_at=prior_start,
        end_at=as_of_utc,
    )
    selected_backlog_overlap = _intervals_overlap_range(
        unresolved_backlog_intervals,
        start_at=window_start,
        end_at=as_of_utc,
    )
    prior_backlog_overlap = _intervals_overlap_range(
        unresolved_backlog_intervals,
        start_at=prior_start,
        end_at=window_start,
    )
    comparison_allowed = (
        selected_coverage >= thresholds.minimum_coverage
        and prior_coverage >= thresholds.minimum_coverage
        and not selected_backlog_overlap
        and not prior_backlog_overlap
    )

    aggregate_rows = _aggregate_brand_rows(
        prior_start=prior_start,
        window_start=window_start,
        as_of=as_of_utc,
    )
    # The compact narrative contract is not a shortlist: every non-sentinel
    # brand has a full-window fact row, including true zero-post brands.
    all_brand_keys = [str(row["brand_key"]) for row in aggregate_rows]
    episode_rows = _aggregate_episode_rows(
        candidate_keys=all_brand_keys,
        window_start=window_start,
        as_of=as_of_utc,
        schedule=_WINDOW_SCHEDULES[window_days],
        thresholds=thresholds,
    )
    episodes_by_brand: dict[str, list[dict[str, Any]]] = {
        brand_key: [] for brand_key in all_brand_keys
    }
    for episode in episode_rows:
        episodes_by_brand[str(episode["brand_key"])].append(
            _episode_packet(
                episode,
                window_start=window_start,
                fine_bucket_seconds=_WINDOW_SCHEDULES[
                    window_days
                ].fine_bucket_seconds,
            )
        )

    taxonomy = _metadata_taxonomy()
    metadata_counts, metadata_coverage = _metadata_counts(
        candidate_keys=all_brand_keys,
        prior_start=prior_start,
        window_start=window_start,
        as_of=as_of_utc,
    )
    candidates: list[dict[str, Any]] = []
    scores: dict[str, dict[str, Decimal]] = {
        family: {} for family in _RANK_FAMILY_KEYS
    }
    for row in aggregate_rows:
        brand_key = str(row["brand_key"])
        candidate_id = f"{brand_key}:full_window"
        volume = _volume_fact(row, comparison_allowed=comparison_allowed)
        engagement = _engagement_fact(row, comparison_allowed=comparison_allowed)
        family_facts: dict[str, Any] = {
            "volume": volume,
            "engagement": engagement,
        }
        for family in _METADATA_FAMILY_KEYS:
            family_facts[family] = _metadata_family_fact(
                brand_key=brand_key,
                family=family,
                keys=taxonomy[family],
                counts=metadata_counts,
                coverage=metadata_coverage,
                selected_basis=int(row["selected_posts"] or 0),
                prior_basis=int(row["prior_posts"] or 0),
                comparison_allowed=comparison_allowed,
            )
        candidate = {
            "candidate_key": TrendCandidateKey(
                candidate_id=candidate_id,
                brand_key=brand_key,
                kind="full_window",
                start_at=window_start,
                end_at=as_of_utc,
            ).as_packet(),
            "display_name_en": str(row["display_name_en"] or brand_key),
            "display_name_zh_cn": str(
                row["display_name_zh_cn"] or row["display_name_en"] or brand_key
            ),
            "family_ranks": {},
            "family_facts": family_facts,
            "episodes": episodes_by_brand.get(brand_key, []),
        }
        candidates.append(candidate)
        scores["volume"][candidate_id] = Decimal(int(row["selected_posts"] or 0))
        if engagement["selected"]["eligible_count"]:
            scores["engagement"][candidate_id] = _ranking_score(
                engagement["selected"]["intensity"],
                engagement.get("intensity_change_pct"),
            )
        for family in ("post_type", "product_label", "sentiment"):
            family_score = _labels_ranking_score(
                family_facts[family]["labels"],
                comparison_allowed=comparison_allowed,
            )
            if family_score >= 0:
                scores[family][candidate_id] = family_score
        nationalism_score = max(
            _labels_ranking_score(
                family_facts["china_nationalism"]["labels"],
                comparison_allowed=comparison_allowed,
            ),
            _labels_ranking_score(
                family_facts["us_nationalism"]["labels"],
                comparison_allowed=comparison_allowed,
            ),
        )
        if nationalism_score >= 0:
            scores["nationalism"][candidate_id] = nationalism_score

    by_id = {row["candidate_key"]["candidate_id"]: row for row in candidates}
    family_rankings: dict[str, list[str]] = {}
    for family in _RANK_FAMILY_KEYS:
        ranked_ids = sorted(
            scores[family],
            key=lambda candidate_id: (
                -scores[family][candidate_id],
                by_id[candidate_id]["candidate_key"]["brand_key"].casefold(),
                by_id[candidate_id]["candidate_key"]["brand_key"],
            ),
        )
        family_rankings[family] = ranked_ids
        for rank, candidate_id in enumerate(ranked_ids, start=1):
            by_id[candidate_id]["family_ranks"][family] = rank

    candidates.sort(
        key=lambda row: (
            row["family_ranks"].get("volume", 1_000_000),
            row["candidate_key"]["brand_key"].casefold(),
            row["candidate_key"]["brand_key"],
        )
    )
    return {
        "schema_version": ANALYTICAL_FACT_SCHEMA_VERSION,
        "window_days": window_days,
        "as_of": _iso_utc(as_of_utc),
        "window_start": _iso_utc(window_start),
        "prior_start": _iso_utc(prior_start),
        "schedule": _WINDOW_SCHEDULES[window_days].as_packet(),
        "coverage": {
            "selected": {
                **_coverage_packet(
                    selected_coverage,
                    earliest_at,
                    minimum_coverage=thresholds.minimum_coverage,
                ),
                "known_backlog_overlap": selected_backlog_overlap,
            },
            "prior": {
                **_coverage_packet(
                    prior_coverage,
                    earliest_at,
                    minimum_coverage=thresholds.minimum_coverage,
                ),
                "known_backlog_overlap": prior_backlog_overlap,
            },
        },
        "unresolved_backlog_intervals": unresolved_backlog_intervals,
        "comparison_suppressed_reasons": (
            ["unresolved_harvest_backlog"]
            if selected_backlog_overlap or prior_backlog_overlap
            else []
        ),
        "comparison_allowed": comparison_allowed,
        "thresholds": _analytical_threshold_packet(thresholds),
        "family_rankings": family_rankings,
        "candidates": candidates,
    }


def fetch_trend_candidate_series(
    window_days: int,
    *,
    as_of: datetime,
    candidate_keys: Sequence[str | Mapping[str, Any]],
    earliest_at: datetime | None | object = _EARLIEST_NOT_PROVIDED,
    allow_unbounded: bool = False,
) -> dict[str, Any]:
    """Return complete zero-filled graph series for a candidate set.

    Provider-facing callers use the default bounded form.  The immutable U1
    snapshot explicitly opts into the all-brand form and retains those raw
    series privately; it never projects them across the provider boundary.
    """
    return _fetch_trend_candidate_series(
        window_days,
        as_of=as_of,
        candidate_keys=candidate_keys,
        earliest_at=earliest_at,
        enforce_candidate_limit=not allow_unbounded,
    )


def build_trend_fact_packet(
    window_days: int,
    *,
    as_of: datetime,
    thresholds: TrendFactThresholds = DEFAULT_TREND_THRESHOLDS,
    earliest_at: datetime | None | object = _EARLIEST_NOT_PROVIDED,
) -> dict[str, Any]:
    """Build one canonical market-wide fact packet using at most two queries.

    Query one finds the earliest committed, non-sentinel post-brand edge for
    corpus coverage. Query two returns one aggregate row per non-sentinel brand
    inside the selected half-open window. No post or signal rows are loaded.
    """
    _validate_window(window_days)
    as_of_utc = _as_utc(as_of)
    window_start = as_of_utc - timedelta(days=window_days)
    midpoint = window_start + (as_of_utc - window_start) / 2

    if earliest_at is _EARLIEST_NOT_PROVIDED:
        earliest_at = earliest_trend_fact_at(as_of=as_of_utc)
    if earliest_at is not None and not isinstance(earliest_at, datetime):
        raise TypeError("earliest_at must be a datetime or None")
    coverage_ratio = _coverage_ratio(
        earliest_at=earliest_at,
        window_start=window_start,
        as_of=as_of_utc,
    )
    coverage_limited = coverage_ratio < thresholds.minimum_coverage

    packet = _empty_packet(
        window_days=window_days,
        as_of=as_of_utc,
        window_start=window_start,
        midpoint=midpoint,
        earliest_at=earliest_at,
        coverage_ratio=coverage_ratio,
        coverage_limited=coverage_limited,
        thresholds=thresholds,
    )
    if earliest_at is None:
        return packet

    rows = list(
        PostBrand.objects.filter(
            brand__is_sentinel=False,
            post__created_at__gte=window_start,
            post__created_at__lt=as_of_utc,
        )
        .values(
            "brand_id",
            "brand__display_name",
            "brand__display_name_en",
            "brand__display_name_zh_cn",
        )
        .annotate(
            selected_posts=Count("post_id", distinct=True),
            selected_authors=Count("post__author_id", distinct=True),
            earlier_posts=Count(
                "post_id",
                filter=Q(
                    post__created_at__gte=window_start,
                    post__created_at__lt=midpoint,
                ),
                distinct=True,
            ),
            earlier_authors=Count(
                "post__author_id",
                filter=Q(
                    post__created_at__gte=window_start,
                    post__created_at__lt=midpoint,
                ),
                distinct=True,
            ),
            recent_posts=Count(
                "post_id",
                filter=Q(
                    post__created_at__gte=midpoint,
                    post__created_at__lt=as_of_utc,
                ),
                distinct=True,
            ),
            recent_authors=Count(
                "post__author_id",
                filter=Q(
                    post__created_at__gte=midpoint,
                    post__created_at__lt=as_of_utc,
                ),
                distinct=True,
            ),
        )
    )

    if coverage_limited:
        return _derive_coverage_limited(packet, rows, thresholds)
    return _derive_normal(packet, rows, thresholds)


def earliest_trend_fact_at(*, as_of: datetime) -> datetime | None:
    """Return the shared corpus coverage boundary for one harvest envelope."""
    as_of_utc = _as_utc(as_of)
    return PostBrand.objects.filter(
        brand__is_sentinel=False,
        post__created_at__lt=as_of_utc,
    ).aggregate(earliest_at=Min("post__created_at"))["earliest_at"]


def _fetch_trend_candidate_series(
    window_days: int,
    *,
    as_of: datetime,
    candidate_keys: Sequence[str | Mapping[str, Any]],
    earliest_at: datetime | None | object,
    enforce_candidate_limit: bool,
) -> dict[str, Any]:
    _validate_window(window_days)
    as_of_utc = _as_utc(as_of)
    normalized_keys = _normalize_candidate_keys(candidate_keys)
    if enforce_candidate_limit and len(normalized_keys) > MAX_DETAIL_CANDIDATES:
        raise ValueError(
            f"candidate_keys must contain at most {MAX_DETAIL_CANDIDATES} entries"
        )
    window_start = as_of_utc - timedelta(days=window_days)
    prior_start = window_start - timedelta(days=window_days)
    schedule = _WINDOW_SCHEDULES[window_days]
    if not normalized_keys:
        return {
            "schema_version": ANALYTICAL_FACT_SCHEMA_VERSION,
            "window_days": window_days,
            "as_of": _iso_utc(as_of_utc),
            "window_start": _iso_utc(window_start),
            "schedule": schedule.as_packet(),
            "coverage": {
                "selected": _coverage_packet(Decimal(0), None),
                "prior": _coverage_packet(Decimal(0), None),
            },
            "candidates": [],
        }

    earliest_is_explicit = earliest_at is not _EARLIEST_NOT_PROVIDED
    if earliest_at is not _EARLIEST_NOT_PROVIDED:
        if earliest_at is not None and not isinstance(earliest_at, datetime):
            raise TypeError("earliest_at must be a datetime or None")
        earliest_value = _as_utc(earliest_at) if earliest_at is not None else None
    else:
        earliest_value = None
    rows = _series_rows(
        candidate_keys=normalized_keys,
        window_start=window_start,
        as_of=as_of_utc,
        schedule=schedule,
        earliest_is_explicit=earliest_is_explicit,
        earliest_at=earliest_value,
    )
    metadata_rows = _metadata_series_rows(
        candidate_keys=normalized_keys,
        window_start=window_start,
        as_of=as_of_utc,
        schedule=schedule,
    )
    resolved_earliest = rows[0]["earliest_at"] if rows else earliest_value
    if isinstance(resolved_earliest, datetime):
        resolved_earliest = _as_utc(resolved_earliest)
    selected_coverage = _interval_coverage(
        earliest_at=resolved_earliest,
        start_at=window_start,
        end_at=as_of_utc,
    )
    prior_coverage = _interval_coverage(
        earliest_at=resolved_earliest,
        start_at=prior_start,
        end_at=window_start,
    )

    by_brand: dict[str, dict[str, Any]] = {
        key: {
            "coarse": [],
            "fine": [],
            "metadata": {
                family: {
                    "coverage_counts": [0] * schedule.coarse_bucket_count,
                    "labels": {},
                }
                for family in (*_METADATA_FAMILY_KEYS, "audience_topic", "geopolitics")
            },
        }
        for key in normalized_keys
    }
    for row in rows:
        resolution = str(row["resolution"])
        index = int(row["bucket_index"])
        seconds = (
            schedule.coarse_bucket_seconds
            if resolution == "coarse"
            else schedule.fine_bucket_seconds
        )
        start_at = window_start + timedelta(seconds=seconds * index)
        end_at = min(as_of_utc, start_at + timedelta(seconds=seconds))
        by_brand[str(row["brand_key"])][resolution].append(
            _series_bucket(row, index=index, start_at=start_at, end_at=end_at)
        )
    for row in metadata_rows:
        brand = by_brand[str(row["brand_key"])]["metadata"]
        family = str(row["family"])
        index = int(row["bucket_index"])
        if row["row_type"] == "coverage":
            brand[family]["coverage_counts"][index] = int(row["value"] or 0)
            continue
        label = str(row["label_key"])
        values = brand[family]["labels"].setdefault(
            label,
            [0] * schedule.coarse_bucket_count,
        )
        values[index] = int(row["value"] or 0)

    candidates = []
    for brand_key in normalized_keys:
        candidates.append(
            {
                "candidate_key": TrendCandidateKey(
                    candidate_id=f"{brand_key}:full_window",
                    brand_key=brand_key,
                    kind="full_window",
                    start_at=window_start,
                    end_at=as_of_utc,
                ).as_packet(),
                "coarse_series": by_brand[brand_key]["coarse"],
                "fine_series": by_brand[brand_key]["fine"],
                "metadata_series": by_brand[brand_key]["metadata"],
            }
        )
    return {
        "schema_version": ANALYTICAL_FACT_SCHEMA_VERSION,
        "window_days": window_days,
        "as_of": _iso_utc(as_of_utc),
        "window_start": _iso_utc(window_start),
        "schedule": schedule.as_packet(),
        "coverage": {
            "selected": _coverage_packet(selected_coverage, resolved_earliest),
            "prior": _coverage_packet(prior_coverage, resolved_earliest),
        },
        "candidates": candidates,
    }


def _normalize_candidate_keys(
    candidate_keys: Sequence[str | Mapping[str, Any]],
) -> list[str]:
    if isinstance(candidate_keys, (str, bytes)):
        raise TypeError("candidate_keys must be a sequence of candidate identities")
    normalized: list[str] = []
    seen: set[str] = set()
    for value in candidate_keys:
        if isinstance(value, str):
            key = value
        elif isinstance(value, Mapping):
            key = str(value.get("brand_key") or "")
        else:
            raise TypeError("candidate identity must be a brand key or mapping")
        if not key or key != key.strip():
            raise ValueError("candidate brand keys must be nonempty and trimmed")
        folded = key.casefold()
        if folded not in seen:
            seen.add(folded)
            normalized.append(key)
    return normalized


def _series_rows(
    *,
    candidate_keys: Sequence[str],
    window_start: datetime,
    as_of: datetime,
    schedule: TrendWindowSchedule,
    earliest_is_explicit: bool,
    earliest_at: datetime | None,
) -> list[dict[str, Any]]:
    sql = """
        WITH requested AS (
            SELECT brand_key, min(position)::integer AS position
            FROM unnest(%s::text[]) WITH ORDINALITY AS item(brand_key, position)
            GROUP BY brand_key
        ),
        schedule(resolution, bucket_count, bucket_seconds) AS (
            VALUES
                ('coarse', %s::integer, %s::integer),
                ('fine', %s::integer, %s::integer)
        ),
        earliest AS (
            SELECT CASE
                WHEN %s::boolean THEN %s::timestamptz
                ELSE min(p.created_at)
            END AS earliest_at
            FROM posts_brands pb
            JOIN posts p ON p.tweet_id = pb.post_id
            JOIN brands b ON b.nickname = pb.brand_id
            WHERE NOT b.is_sentinel AND p.created_at < %s::timestamptz
        ),
        base AS (
            SELECT
                r.brand_key,
                p.tweet_id,
                p.author_id,
                p.created_at,
                p.metrics_refreshed_at,
                (
                    p.metrics_refreshed_at IS NOT NULL
                    AND p.metrics_refreshed_at <= %s::timestamptz
                ) AS metrics_observed,
                coalesce(p.like_count, 0)::bigint AS likes,
                coalesce(p.retweet_count, 0)::bigint AS reposts,
                coalesce(p.quote_count, 0)::bigint AS quotes,
                coalesce(p.reply_count, 0)::bigint AS replies,
                CASE
                    WHEN coalesce(p.is_retweet, false) THEN 'repost'
                    WHEN coalesce(p.is_quote, false) THEN 'quote'
                    ELSE 'source_post'
                END AS post_kind
            FROM requested r
            JOIN posts_brands pb ON pb.brand_id::text = r.brand_key
            JOIN posts p ON p.tweet_id = pb.post_id
            WHERE p.created_at >= %s::timestamptz
              AND p.created_at < %s::timestamptz
        )
        SELECT
            r.position,
            r.brand_key,
            s.resolution,
            bucket.bucket_index,
            e.earliest_at,
            count(b.tweet_id)::integer AS post_count,
            count(DISTINCT b.author_id)::integer AS author_count,
            count(b.tweet_id) FILTER (
                WHERE b.metrics_observed
            )::integer AS eligible_count,
            count(b.tweet_id) FILTER (
                WHERE NOT b.metrics_observed
            )::integer AS missing_count,
            sum(b.likes) FILTER (WHERE b.metrics_observed) AS likes,
            sum(b.reposts) FILTER (WHERE b.metrics_observed) AS reposts,
            sum(b.quotes) FILTER (WHERE b.metrics_observed) AS quotes,
            sum(b.replies) FILTER (WHERE b.metrics_observed) AS replies,
            max(b.likes + b.reposts + b.quotes + b.replies) FILTER (
                WHERE b.metrics_observed
            ) AS top_interactions,
            min(b.metrics_refreshed_at) FILTER (
                WHERE b.metrics_observed
            ) AS earliest_refreshed_at,
            max(b.metrics_refreshed_at) FILTER (
                WHERE b.metrics_observed
            ) AS latest_refreshed_at,
            count(b.tweet_id) FILTER (
                WHERE b.post_kind = 'source_post'
                  AND b.metrics_observed
            )::integer AS source_post_eligible,
            count(b.tweet_id) FILTER (
                WHERE b.post_kind = 'source_post'
                  AND NOT b.metrics_observed
            )::integer AS source_post_missing,
            sum(b.likes) FILTER (WHERE b.post_kind = 'source_post' AND b.metrics_observed) AS source_post_likes,
            sum(b.reposts) FILTER (WHERE b.post_kind = 'source_post' AND b.metrics_observed) AS source_post_reposts,
            sum(b.quotes) FILTER (WHERE b.post_kind = 'source_post' AND b.metrics_observed) AS source_post_quotes,
            sum(b.replies) FILTER (WHERE b.post_kind = 'source_post' AND b.metrics_observed) AS source_post_replies,
            count(b.tweet_id) FILTER (
                WHERE b.post_kind = 'repost' AND b.metrics_observed
            )::integer AS repost_eligible,
            count(b.tweet_id) FILTER (
                WHERE b.post_kind = 'repost' AND NOT b.metrics_observed
            )::integer AS repost_missing,
            sum(b.likes) FILTER (WHERE b.post_kind = 'repost' AND b.metrics_observed) AS repost_likes,
            sum(b.reposts) FILTER (WHERE b.post_kind = 'repost' AND b.metrics_observed) AS repost_reposts,
            sum(b.quotes) FILTER (WHERE b.post_kind = 'repost' AND b.metrics_observed) AS repost_quotes,
            sum(b.replies) FILTER (WHERE b.post_kind = 'repost' AND b.metrics_observed) AS repost_replies,
            count(b.tweet_id) FILTER (
                WHERE b.post_kind = 'quote' AND b.metrics_observed
            )::integer AS quote_eligible,
            count(b.tweet_id) FILTER (
                WHERE b.post_kind = 'quote' AND NOT b.metrics_observed
            )::integer AS quote_missing,
            sum(b.likes) FILTER (WHERE b.post_kind = 'quote' AND b.metrics_observed) AS quote_likes,
            sum(b.reposts) FILTER (WHERE b.post_kind = 'quote' AND b.metrics_observed) AS quote_reposts,
            sum(b.quotes) FILTER (WHERE b.post_kind = 'quote' AND b.metrics_observed) AS quote_quotes,
            sum(b.replies) FILTER (WHERE b.post_kind = 'quote' AND b.metrics_observed) AS quote_replies
        FROM requested r
        CROSS JOIN schedule s
        CROSS JOIN LATERAL generate_series(
            0, s.bucket_count - 1
        ) AS bucket(bucket_index)
        CROSS JOIN earliest e
        LEFT JOIN base b
          ON b.brand_key = r.brand_key
         AND floor(
                extract(epoch FROM (b.created_at - %s::timestamptz))
                / s.bucket_seconds
             )::integer = bucket.bucket_index
        GROUP BY r.position, r.brand_key, s.resolution, bucket.bucket_index,
                 e.earliest_at
        ORDER BY r.position, s.resolution, bucket.bucket_index
    """
    params = [
        list(candidate_keys),
        schedule.coarse_bucket_count,
        schedule.coarse_bucket_seconds,
        schedule.fine_bucket_count,
        schedule.fine_bucket_seconds,
        earliest_is_explicit,
        earliest_at,
        as_of,
        as_of,
        window_start,
        as_of,
        window_start,
    ]
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        rows = _dict_rows(cursor)
    return rows


def _metadata_series_rows(
    *,
    candidate_keys: Sequence[str],
    window_start: datetime,
    as_of: datetime,
    schedule: TrendWindowSchedule,
    observed_at: datetime | None = None,
) -> list[dict[str, Any]]:
    post_type_crosswalk = taxonomy_crosswalk_rows("post_type")
    product_crosswalk = taxonomy_crosswalk_rows("product_label")
    sql = f"""
        WITH post_type_crosswalk AS (
            SELECT * FROM unnest(%s::text[], %s::text[])
                AS mapping(source_key, canonical_key)
        ),
        product_crosswalk AS (
            SELECT * FROM unnest(%s::text[], %s::text[])
                AS mapping(source_key, canonical_key)
        ),
        requested AS (
            SELECT brand_key, min(position)::integer AS position
            FROM unnest(%s::text[]) WITH ORDINALITY AS item(brand_key, position)
            GROUP BY brand_key
        ),
        base AS MATERIALIZED (
            SELECT
                r.position,
                r.brand_key,
                pb.brand_id,
                p.tweet_id,
                floor(
                    extract(epoch FROM (p.created_at - %s::timestamptz))
                    / %s::integer
                )::integer AS bucket_index
            FROM posts p
            CROSS JOIN LATERAL (
                SELECT brand_id
                FROM posts_brands
                WHERE post_id = p.tweet_id
                  AND brand_id = ANY(%s::varchar[] COLLATE case_insensitive)
                OFFSET 0
            ) pb
            JOIN requested r
              ON pb.brand_id = r.brand_key::varchar COLLATE case_insensitive
            WHERE p.created_at >= %s::timestamptz
              AND p.created_at < %s::timestamptz
              {"AND p.fetched_at <= %s::timestamptz" if observed_at else ""}
        ),
        all_states AS MATERIALIZED (
            SELECT b.*,
                   state.contract_version,
                   state.taxonomy_version,
                   state.outcome,
                   nullif(state.sentiment::text, '') AS sentiment,
                   nullif(state.china_nationalism::text, '') AS china_nationalism,
                   nullif(state.us_nationalism::text, '') AS us_nationalism
            FROM base b
            JOIN posts_brands_classification_states state
              ON state.post_id = b.tweet_id
             AND state.brand_id = b.brand_id
        ),
        current_states AS MATERIALIZED (
            SELECT position, brand_key, brand_id, tweet_id, bucket_index,
                   outcome, sentiment, china_nationalism, us_nationalism
            FROM all_states
            WHERE contract_version = %s
              AND taxonomy_version = ANY(%s::text[])
        ),
        current_scalar_labels AS (
            SELECT state.position, state.brand_key, state.tweet_id,
                   state.bucket_index, value.family, value.label_key
            FROM current_states state
            CROSS JOIN LATERAL (VALUES
                ('sentiment'::text, state.sentiment),
                ('china_nationalism'::text, state.china_nationalism),
                ('us_nationalism'::text, state.us_nationalism)
            ) AS value(family, label_key)
            WHERE value.label_key IS NOT NULL
        ),
        historical_sentiment_labels AS (
            SELECT b.position, b.brand_key, b.tweet_id, b.bucket_index,
                   'sentiment'::text AS family,
                   min(nullif(signal.sentiment::text, '')) AS label_key
            FROM base b
            JOIN posts_brands_signals signal
              ON signal.post_id = b.tweet_id
             AND signal.brand_id = b.brand_id
            LEFT JOIN all_states current
              ON current.tweet_id = b.tweet_id
             AND current.brand_id = b.brand_id
            WHERE current.tweet_id IS NULL
            GROUP BY b.position, b.brand_key, b.tweet_id, b.bucket_index
            HAVING count(DISTINCT nullif(signal.sentiment::text, '')) = 1
        ),
        historical_nationalism_values AS (
            SELECT b.position, b.brand_key, b.tweet_id, b.bucket_index,
                   CASE
                       WHEN count(DISTINCT nullif(
                                discourse.china_nationalism::text, ''
                            )) = 1
                       THEN min(nullif(discourse.china_nationalism::text, ''))
                   END AS china_nationalism,
                   CASE
                       WHEN count(DISTINCT nullif(
                                discourse.us_nationalism::text, ''
                            )) = 1
                       THEN min(nullif(discourse.us_nationalism::text, ''))
                   END AS us_nationalism
            FROM base b
            JOIN posts_brands_discourse discourse
              ON discourse.post_id = b.tweet_id
             AND discourse.brand_id = b.brand_id
            LEFT JOIN all_states current
              ON current.tweet_id = b.tweet_id
             AND current.brand_id = b.brand_id
            WHERE current.tweet_id IS NULL
            GROUP BY b.position, b.brand_key, b.tweet_id, b.bucket_index
        ),
        historical_nationalism_labels AS (
            SELECT value.position, value.brand_key, value.tweet_id,
                   value.bucket_index, label.family, label.label_key
            FROM historical_nationalism_values value
            CROSS JOIN LATERAL (VALUES
                ('china_nationalism'::text, value.china_nationalism),
                ('us_nationalism'::text, value.us_nationalism)
            ) AS label(family, label_key)
            WHERE label.label_key IS NOT NULL
        ),
        scalar_labels AS (
            SELECT * FROM current_scalar_labels
            UNION ALL
            SELECT * FROM historical_sentiment_labels
            UNION ALL
            SELECT * FROM historical_nationalism_labels
        ),
        metadata_edges AS MATERIALIZED (
            SELECT DISTINCT state.position, state.brand_key, state.tweet_id,
                            state.bucket_index, 'post_type'::text AS family,
                            mapping.canonical_key AS label_key
            FROM current_states state
            JOIN posts_brands_signals s
              ON s.post_id = state.tweet_id
             AND s.brand_id = state.brand_id
            JOIN post_type_crosswalk mapping
              ON mapping.source_key = s.post_type_key::text
            WHERE state.outcome = 'classified'
            UNION ALL
            SELECT DISTINCT state.position, state.brand_key, state.tweet_id,
                            state.bucket_index, 'product_label'::text,
                            mapping.canonical_key
            FROM current_states state
            JOIN posts_brands_product_labels product
             ON product.post_id = state.tweet_id
             AND product.brand_id = state.brand_id
            JOIN product_crosswalk mapping
              ON mapping.source_key = product.product_label_key::text
            WHERE state.outcome = 'classified'
            UNION ALL
            SELECT b.position, b.brand_key, b.tweet_id, b.bucket_index,
                   'audience_topic'::text, topic.key
            FROM base b
            JOIN posts_brands_audience_topics assignment
              ON assignment.post_id = b.tweet_id AND assignment.brand_id = b.brand_id
            JOIN audience_topic_concepts topic ON topic.id = assignment.concept_id
            UNION ALL
            SELECT b.position, b.brand_key, b.tweet_id, b.bucket_index,
                   'geopolitics'::text, assignment.geopolitical_mode_key
            FROM base b
            JOIN posts_brands_geopolitical_modes assignment
              ON assignment.post_id = b.tweet_id AND assignment.brand_id = b.brand_id
            UNION ALL
            SELECT DISTINCT scalar.position, scalar.brand_key, scalar.tweet_id,
                            scalar.bucket_index, scalar.family, scalar.label_key
            FROM scalar_labels scalar
        ),
        label_counts AS (
            SELECT position, brand_key, bucket_index, family, label_key,
                   count(DISTINCT tweet_id)::integer AS value
            FROM metadata_edges
            GROUP BY position, brand_key, bucket_index, family, label_key
        ),
        coverage_edges AS (
            SELECT position, brand_key, tweet_id, bucket_index, family
            FROM metadata_edges
            UNION
            SELECT state.position, state.brand_key, state.tweet_id,
                   state.bucket_index, family
            FROM current_states state
            CROSS JOIN (VALUES
                ('post_type'::text),
                ('product_label'::text)
            ) AS families(family)
            WHERE state.outcome = 'classified'
        ),
        coverage_counts AS (
            SELECT position, brand_key, bucket_index, family,
                   count(DISTINCT tweet_id)::integer AS value
            FROM coverage_edges
            GROUP BY position, brand_key, bucket_index, family
        )
        SELECT 'label'::text AS row_type, position, brand_key, bucket_index,
               family, label_key, value
        FROM label_counts
        UNION ALL
        SELECT 'coverage'::text, position, brand_key, bucket_index,
               family, NULL::text, value
        FROM coverage_counts
        ORDER BY position, brand_key, bucket_index, family, row_type, label_key
    """
    params = [
        [row[0] for row in post_type_crosswalk],
        [row[1] for row in post_type_crosswalk],
        [row[0] for row in product_crosswalk],
        [row[1] for row in product_crosswalk],
        list(candidate_keys),
        window_start,
        schedule.coarse_bucket_seconds,
        list(candidate_keys),
        window_start,
        as_of,
        *([observed_at] if observed_at else []),
        CONTRACT_VERSION,
        list(COMPATIBLE_TAXONOMY_VERSIONS),
    ]
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        rows = _dict_rows(cursor)
    return rows


def _series_bucket(
    row: Mapping[str, Any],
    *,
    index: int,
    start_at: datetime,
    end_at: datetime,
) -> dict[str, Any]:
    post_count = int(row["post_count"] or 0)
    eligible_count = int(row["eligible_count"] or 0)
    missing_count = int(row["missing_count"] or 0)
    totals = _interaction_totals(row, prefix="", eligible_count=eligible_count)
    interactions = totals["interactions"] if totals is not None else 0
    top_interactions = int(row["top_interactions"] or 0)
    by_post_kind = {
        kind: {
            "eligible_count": int(row[f"{kind}_eligible"] or 0),
            "missing_count": int(row[f"{kind}_missing"] or 0),
            "totals": _interaction_totals(
                row,
                prefix=f"{kind}_",
                eligible_count=int(row[f"{kind}_eligible"] or 0),
            ),
        }
        for kind in _POST_KINDS
    }
    return {
        "index": index,
        "start_at": _iso_utc(start_at),
        "end_at": _iso_utc(end_at),
        "post_count": post_count,
        "author_count": int(row["author_count"] or 0),
        "engagement": {
            "eligible_count": eligible_count,
            "missing_count": missing_count,
            "coverage_ratio": _decimal_string(
                _ratio(eligible_count, post_count)
            ),
            "totals": totals,
            "intensity": (
                _decimal_string(Decimal(interactions) / Decimal(eligible_count))
                if eligible_count
                else None
            ),
            "concentration": (
                _decimal_string(
                    Decimal(top_interactions) / Decimal(interactions)
                    if interactions
                    else Decimal(0)
                )
                if eligible_count
                else None
            ),
            "by_post_kind": by_post_kind,
            "timing": {
                "earliest_refreshed_at": _iso_utc(row["earliest_refreshed_at"]),
                "latest_refreshed_at": _iso_utc(row["latest_refreshed_at"]),
            },
        },
    }


def _interaction_totals(
    row: Mapping[str, Any],
    *,
    prefix: str,
    eligible_count: int,
) -> dict[str, int] | None:
    if not eligible_count:
        return None
    likes = int(row[f"{prefix}likes"] or 0)
    reposts = int(row[f"{prefix}reposts"] or 0)
    quotes = int(row[f"{prefix}quotes"] or 0)
    replies = int(row[f"{prefix}replies"] or 0)
    return {
        "likes": likes,
        "reposts": reposts,
        "quotes": quotes,
        "replies": replies,
        "interactions": likes + reposts + quotes + replies,
    }


def _dict_rows(cursor) -> list[dict[str, Any]]:
    names = [column.name for column in cursor.description]
    return [dict(zip(names, values, strict=True)) for values in cursor.fetchall()]


def _aggregate_episode_rows(
    *,
    candidate_keys: Sequence[str],
    window_start: datetime,
    as_of: datetime,
    schedule: TrendWindowSchedule,
    thresholds: TrendFactThresholds,
) -> list[dict[str, Any]]:
    """Detect supported fine-bucket episodes without returning every bucket."""
    if not candidate_keys:
        return []
    sql = """
        WITH requested AS (
            SELECT DISTINCT brand_key
            FROM unnest(%s::text[]) AS item(brand_key)
        ),
        observed AS (
            SELECT
                pb.brand_id::text AS brand_key,
                floor(
                    extract(epoch FROM (p.created_at - %s::timestamptz))
                    / %s::integer
                )::integer AS bucket_index,
                count(*)::integer AS post_count,
                count(DISTINCT p.author_id)::integer AS author_count
            FROM requested r
            JOIN posts_brands pb ON pb.brand_id::text = r.brand_key
            JOIN posts p ON p.tweet_id = pb.post_id
            WHERE p.created_at >= %s::timestamptz
              AND p.created_at < %s::timestamptz
            GROUP BY pb.brand_id, bucket_index
        ),
        buckets AS (
            SELECT
                r.brand_key,
                bucket.bucket_index,
                coalesce(o.post_count, 0)::integer AS post_count,
                coalesce(o.author_count, 0)::integer AS author_count
            FROM requested r
            CROSS JOIN generate_series(
                0, %s::integer - 1
            ) AS bucket(bucket_index)
            LEFT JOIN observed o
              ON o.brand_key = r.brand_key
             AND o.bucket_index = bucket.bucket_index
        ),
        baselines AS (
            SELECT
                brand_key,
                percentile_cont(0.5) WITHIN GROUP (
                    ORDER BY post_count
                )::numeric AS baseline_post_count
            FROM buckets
            GROUP BY brand_key
        ),
        qualifying AS (
            SELECT
                b.*,
                base.baseline_post_count,
                b.bucket_index - row_number() OVER (
                    PARTITION BY b.brand_key ORDER BY b.bucket_index
                )::integer AS episode_group
            FROM buckets b
            JOIN baselines base USING (brand_key)
            WHERE b.post_count >= %s::integer
              AND b.author_count >= %s::integer
              AND b.post_count::numeric
                    / greatest(base.baseline_post_count, 1::numeric)
                  >= %s::numeric
        ),
        grouped AS (
            SELECT
                brand_key,
                episode_group,
                min(bucket_index)::integer AS start_bucket_index,
                max(bucket_index)::integer AS end_bucket_index,
                sum(post_count)::integer AS post_count,
                max(baseline_post_count) AS baseline_post_count
            FROM qualifying
            GROUP BY brand_key, episode_group
        ),
        peaks AS (
            SELECT DISTINCT ON (q.brand_key, q.episode_group)
                q.brand_key,
                q.episode_group,
                q.post_count AS peak_post_count,
                q.author_count AS peak_author_count
            FROM qualifying q
            ORDER BY q.brand_key, q.episode_group,
                     q.post_count DESC, q.author_count DESC,
                     q.bucket_index ASC
        ),
        ranked AS (
            SELECT
                g.*,
                p.peak_post_count,
                p.peak_author_count,
                p.peak_post_count::numeric
                    / greatest(g.baseline_post_count, 1::numeric)
                    AS peak_to_baseline,
                row_number() OVER (
                    PARTITION BY g.brand_key
                    ORDER BY
                        p.peak_post_count::numeric
                            / greatest(g.baseline_post_count, 1::numeric) DESC,
                        g.post_count DESC,
                        g.start_bucket_index ASC
                ) AS episode_rank
            FROM grouped g
            JOIN peaks p USING (brand_key, episode_group)
        )
        SELECT
            brand_key,
            start_bucket_index,
            end_bucket_index,
            post_count,
            peak_post_count,
            peak_author_count,
            baseline_post_count,
            peak_to_baseline
        FROM ranked
        WHERE episode_rank <= %s::integer
        ORDER BY lower(brand_key), brand_key, episode_rank
    """
    params = [
        list(candidate_keys),
        window_start,
        schedule.fine_bucket_seconds,
        window_start,
        as_of,
        schedule.fine_bucket_count,
        thresholds.min_posts,
        thresholds.min_authors,
        thresholds.episode_peak_ratio,
        MAX_EPISODES_PER_CANDIDATE,
    ]
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        return _dict_rows(cursor)


def _episode_packet(
    row: Mapping[str, Any],
    *,
    window_start: datetime,
    fine_bucket_seconds: int,
) -> dict[str, Any]:
    brand_key = str(row["brand_key"])
    start_index = int(row["start_bucket_index"])
    end_index = int(row["end_bucket_index"])
    start_at = window_start + timedelta(seconds=fine_bucket_seconds * start_index)
    end_at = window_start + timedelta(seconds=fine_bucket_seconds * (end_index + 1))
    return {
        "episode_id": f"{brand_key}:{start_index}-{end_index}",
        "start_bucket_index": start_index,
        "end_bucket_index": end_index,
        "start_at": _iso_utc(start_at),
        "end_at": _iso_utc(end_at),
        "post_count": int(row["post_count"]),
        "peak_post_count": int(row["peak_post_count"]),
        "peak_author_count": int(row["peak_author_count"]),
        "baseline_post_count": _decimal_string(
            Decimal(row["baseline_post_count"])
        ),
        "peak_to_baseline": _decimal_string(Decimal(row["peak_to_baseline"])),
    }


def _aggregate_brand_rows(
    *, prior_start: datetime, window_start: datetime, as_of: datetime
) -> list[dict[str, Any]]:
    sql = """
        WITH windowed_posts AS (
            SELECT
                b.nickname::text AS brand_key,
                b.display_name,
                b.display_name_en,
                b.display_name_zh_cn,
                p.tweet_id,
                p.author_id,
                p.created_at >= %s::timestamptz AS is_selected,
                p.created_at >= %s::timestamptz AS is_newest_30m,
                (
                    (
                        nullif(btrim(p.text), '') IS NOT NULL
                        AND (
                            NOT coalesce(p.is_retweet, false)
                            OR p.text !~* '^\\s*RT\\s+@'
                        )
                    )
                    OR (
                        NOT coalesce(p.is_retweet, false)
                        AND nullif(btrim(p.quoted_text), '') IS NOT NULL
                    )
                ) AS has_usable_raw_text,
                p.metrics_refreshed_at <= %s::timestamptz AS metrics_observed,
                p.metrics_refreshed_at,
                pes.translation_status,
                pes.classification_status,
                coalesce(p.like_count, 0)::bigint AS likes,
                coalesce(p.retweet_count, 0)::bigint AS reposts,
                coalesce(p.quote_count, 0)::bigint AS quotes,
                coalesce(p.reply_count, 0)::bigint AS replies,
                (
                    coalesce(p.like_count, 0)
                    + coalesce(p.retweet_count, 0)
                    + coalesce(p.quote_count, 0)
                    + coalesce(p.reply_count, 0)
                )::bigint AS interactions
            FROM brands b
            LEFT JOIN posts_brands pb ON pb.brand_id = b.nickname
            LEFT JOIN posts p
              ON p.tweet_id = pb.post_id
             AND p.created_at >= %s::timestamptz
             AND p.created_at < %s::timestamptz
            LEFT JOIN post_enrichment_states pes ON pes.post_id = p.tweet_id
            WHERE NOT b.is_sentinel
        )
        SELECT
            brand_key,
            coalesce(display_name_en, display_name, brand_key)
                AS display_name_en,
            coalesce(display_name_zh_cn, display_name_en, display_name,
                     brand_key) AS display_name_zh_cn,
            count(tweet_id) FILTER (WHERE is_selected)::integer
                AS selected_posts,
            count(DISTINCT author_id) FILTER (WHERE is_selected)::integer
                AS selected_authors,
            count(tweet_id) FILTER (
                WHERE is_selected AND has_usable_raw_text
            )::integer AS selected_usable_raw,
            count(tweet_id) FILTER (
                WHERE is_selected AND translation_status = 'succeeded'
            )::integer AS selected_translated,
            count(tweet_id) FILTER (
                WHERE is_selected AND classification_status = 'succeeded'
            )::integer AS selected_classified,
            count(tweet_id) FILTER (
                WHERE is_selected
                  AND translation_status = 'succeeded'
                  AND classification_status = 'succeeded'
            )::integer AS selected_enriched,
            count(tweet_id) FILTER (
                WHERE is_selected AND is_newest_30m
            )::integer AS newest_30m_posts,
            count(tweet_id) FILTER (
                WHERE is_selected AND is_newest_30m
                  AND translation_status = 'succeeded'
            )::integer AS newest_30m_translated,
            count(tweet_id) FILTER (
                WHERE is_selected AND is_newest_30m
                  AND classification_status = 'succeeded'
            )::integer AS newest_30m_classified,
            count(tweet_id) FILTER (
                WHERE is_selected AND is_newest_30m
                  AND translation_status = 'succeeded'
                  AND classification_status = 'succeeded'
            )::integer AS newest_30m_enriched,
            count(tweet_id) FILTER (WHERE NOT is_selected)::integer
                AS prior_posts,
            count(DISTINCT author_id) FILTER (WHERE NOT is_selected)::integer
                AS prior_authors,
            count(tweet_id) FILTER (
                WHERE is_selected AND metrics_observed
            )::integer AS selected_metrics_eligible,
            count(tweet_id) FILTER (
                WHERE NOT is_selected AND metrics_observed
            )::integer AS prior_metrics_eligible,
            sum(likes) FILTER (WHERE is_selected AND metrics_observed)
                AS selected_likes,
            sum(reposts) FILTER (WHERE is_selected AND metrics_observed)
                AS selected_reposts,
            sum(quotes) FILTER (WHERE is_selected AND metrics_observed)
                AS selected_quotes,
            sum(replies) FILTER (WHERE is_selected AND metrics_observed)
                AS selected_replies,
            max(interactions) FILTER (WHERE is_selected AND metrics_observed)
                AS selected_top_interactions,
            min(metrics_refreshed_at) FILTER (
                WHERE is_selected AND metrics_observed
            ) AS selected_earliest_refreshed_at,
            max(metrics_refreshed_at) FILTER (
                WHERE is_selected AND metrics_observed
            ) AS selected_latest_refreshed_at,
            sum(likes) FILTER (WHERE NOT is_selected AND metrics_observed)
                AS prior_likes,
            sum(reposts) FILTER (WHERE NOT is_selected AND metrics_observed)
                AS prior_reposts,
            sum(quotes) FILTER (WHERE NOT is_selected AND metrics_observed)
                AS prior_quotes,
            sum(replies) FILTER (WHERE NOT is_selected AND metrics_observed)
                AS prior_replies,
            max(interactions) FILTER (
                WHERE NOT is_selected AND metrics_observed
            ) AS prior_top_interactions,
            min(metrics_refreshed_at) FILTER (
                WHERE NOT is_selected AND metrics_observed
            ) AS prior_earliest_refreshed_at,
            max(metrics_refreshed_at) FILTER (
                WHERE NOT is_selected AND metrics_observed
            ) AS prior_latest_refreshed_at
        FROM windowed_posts
        GROUP BY brand_key, display_name_en, display_name_zh_cn, display_name
        ORDER BY lower(brand_key), brand_key
    """
    params = [
        window_start,
        as_of - timedelta(minutes=30),
        as_of,
        prior_start,
        as_of,
    ]
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        return _dict_rows(cursor)


def _metadata_taxonomy() -> dict[str, list[str]]:
    return {
        "post_type": list(CANONICAL_POST_TYPE_KEYS),
        "sentiment": list(SENTIMENT_KEYS),
        "product_label": list(CANONICAL_PRODUCT_LABEL_KEYS),
        "china_nationalism": list(NATIONALISM_KEYS),
        "us_nationalism": list(NATIONALISM_KEYS),
    }


def _metadata_counts(
    *,
    candidate_keys: Sequence[str],
    prior_start: datetime,
    window_start: datetime,
    as_of: datetime,
) -> tuple[
    dict[tuple[str, str, str], tuple[int, int]],
    dict[tuple[str, str], tuple[int, int]],
]:
    if not candidate_keys:
        return {}, {}
    post_type_crosswalk = taxonomy_crosswalk_rows("post_type")
    product_crosswalk = taxonomy_crosswalk_rows("product_label")
    sql = """
        WITH post_type_crosswalk AS (
            SELECT * FROM unnest(%s::text[], %s::text[])
                AS mapping(source_key, canonical_key)
        ),
        product_crosswalk AS (
            SELECT * FROM unnest(%s::text[], %s::text[])
                AS mapping(source_key, canonical_key)
        ),
        requested AS (
            SELECT DISTINCT brand_key
            FROM unnest(%s::text[]) AS item(brand_key)
        ),
        edges AS (
            SELECT
                pb.post_id,
                pb.brand_id,
                CASE WHEN p.created_at >= %s::timestamptz
                     THEN 'selected' ELSE 'prior' END AS period
            FROM posts_brands pb
            JOIN posts p ON p.tweet_id = pb.post_id
            JOIN brands b ON b.nickname = pb.brand_id
            WHERE NOT b.is_sentinel
              AND p.created_at >= %s::timestamptz
              AND p.created_at < %s::timestamptz
        ),
        all_states AS (
            SELECT e.*, state.contract_version, state.taxonomy_version
            FROM edges e
            JOIN posts_brands_classification_states state
              ON state.post_id = e.post_id
             AND state.brand_id = e.brand_id
        ),
        current_states AS (
            SELECT e.*, state.outcome,
                   nullif(state.sentiment::text, '') AS sentiment,
                   nullif(state.china_nationalism::text, '') AS china_nationalism,
                   nullif(state.us_nationalism::text, '') AS us_nationalism
            FROM edges e
            JOIN posts_brands_classification_states state
              ON state.post_id = e.post_id
             AND state.brand_id = e.brand_id
             AND state.contract_version = %s
             AND state.taxonomy_version = ANY(%s::text[])
        ),
        current_scalar_labels AS (
            SELECT state.post_id, state.brand_id, state.period,
                   value.family, value.label_key
            FROM current_states state
            CROSS JOIN LATERAL (VALUES
                ('sentiment'::text, state.sentiment),
                ('china_nationalism'::text, state.china_nationalism),
                ('us_nationalism'::text, state.us_nationalism)
            ) AS value(family, label_key)
            WHERE value.label_key IS NOT NULL
        ),
        historical_sentiment_labels AS (
            SELECT e.post_id, e.brand_id, e.period,
                   'sentiment'::text AS family,
                   min(nullif(signal.sentiment::text, '')) AS label_key
            FROM edges e
            JOIN posts_brands_signals signal
              ON signal.post_id = e.post_id
             AND signal.brand_id = e.brand_id
            LEFT JOIN all_states current
              ON current.post_id = e.post_id
             AND current.brand_id = e.brand_id
            WHERE current.post_id IS NULL
            GROUP BY e.post_id, e.brand_id, e.period
            HAVING count(DISTINCT nullif(signal.sentiment::text, '')) = 1
        ),
        historical_nationalism_values AS (
            SELECT e.post_id, e.brand_id, e.period,
                   CASE
                       WHEN count(DISTINCT nullif(
                                discourse.china_nationalism::text, ''
                            )) = 1
                       THEN min(nullif(discourse.china_nationalism::text, ''))
                   END AS china_nationalism,
                   CASE
                       WHEN count(DISTINCT nullif(
                                discourse.us_nationalism::text, ''
                            )) = 1
                       THEN min(nullif(discourse.us_nationalism::text, ''))
                   END AS us_nationalism
            FROM edges e
            JOIN posts_brands_discourse discourse
              ON discourse.post_id = e.post_id
             AND discourse.brand_id = e.brand_id
            LEFT JOIN all_states current
              ON current.post_id = e.post_id
             AND current.brand_id = e.brand_id
            WHERE current.post_id IS NULL
            GROUP BY e.post_id, e.brand_id, e.period
        ),
        historical_nationalism_labels AS (
            SELECT value.post_id, value.brand_id, value.period,
                   label.family, label.label_key
            FROM historical_nationalism_values value
            CROSS JOIN LATERAL (VALUES
                ('china_nationalism'::text, value.china_nationalism),
                ('us_nationalism'::text, value.us_nationalism)
            ) AS label(family, label_key)
            WHERE label.label_key IS NOT NULL
        ),
        post_type_labels AS (
            SELECT DISTINCT
                e.post_id, e.brand_id, e.period,
                'post_type'::text AS family, mapping.canonical_key AS label_key
            FROM current_states e
            JOIN posts_brands_signals s
              ON s.post_id = e.post_id AND s.brand_id = e.brand_id
            JOIN post_type_crosswalk mapping
              ON mapping.source_key = s.post_type_key::text
            WHERE e.outcome = 'classified'
        ),
        product_labels AS (
            SELECT DISTINCT e.post_id, e.brand_id, e.period,
                   'product_label'::text AS family,
                   mapping.canonical_key AS label_key
            FROM current_states e
            JOIN posts_brands_product_labels product
             ON product.post_id = e.post_id
             AND product.brand_id = e.brand_id
            JOIN product_crosswalk mapping
              ON mapping.source_key = product.product_label_key::text
            WHERE e.outcome = 'classified'
        ),
        taxonomy_labels AS (
            SELECT * FROM post_type_labels
            UNION ALL
            SELECT * FROM product_labels
        ),
        scalar_labels AS (
            SELECT * FROM current_scalar_labels
            UNION ALL
            SELECT * FROM historical_sentiment_labels
            UNION ALL
            SELECT * FROM historical_nationalism_labels
        ),
        labels AS (
            SELECT * FROM taxonomy_labels
            UNION ALL
            SELECT * FROM scalar_labels
        ),
        scoped_labels AS (
            SELECT
                l.post_id,
                l.brand_id,
                l.period,
                l.family,
                l.label_key,
                l.brand_id::text AS scope_key
            FROM labels l
            JOIN requested r ON r.brand_key = l.brand_id::text
            UNION ALL
            SELECT DISTINCT
                post_id,
                NULL::text AS brand_id,
                period,
                family,
                label_key,
                '__market__'::text AS scope_key
            FROM labels
        ),
        label_counts AS (
            SELECT
                scope_key,
                family,
                label_key,
                count(*) FILTER (WHERE period = 'selected')::integer
                    AS selected_count,
                count(*) FILTER (WHERE period = 'prior')::integer
                    AS prior_count
            FROM scoped_labels
            GROUP BY scope_key, family, label_key
        ),
        candidate_taxonomy_family_edges AS (
            SELECT DISTINCT
                l.post_id,
                l.brand_id,
                l.period,
                families.family
            FROM current_states l
            JOIN requested r ON r.brand_key = l.brand_id::text
            CROSS JOIN (VALUES
                ('post_type'::text),
                ('product_label'::text)
            ) AS families(family)
            WHERE l.outcome = 'classified'
        ),
        scoped_family_edges AS (
            SELECT post_id, period, family, brand_id::text AS scope_key
            FROM candidate_taxonomy_family_edges
            UNION ALL
            SELECT DISTINCT
                post_id,
                period,
                family,
                '__market__'::text AS scope_key
            FROM candidate_taxonomy_family_edges
            UNION ALL
            SELECT DISTINCT
                scalar.post_id,
                scalar.period,
                scalar.family,
                scalar.brand_id::text AS scope_key
            FROM scalar_labels scalar
            JOIN requested r ON r.brand_key = scalar.brand_id::text
            UNION ALL
            SELECT DISTINCT
                post_id,
                period,
                family,
                '__market__'::text AS scope_key
            FROM scalar_labels
        ),
        coverage_counts AS (
            SELECT
                scope_key,
                family,
                count(*) FILTER (WHERE period = 'selected')::integer
                    AS selected_count,
                count(*) FILTER (WHERE period = 'prior')::integer
                    AS prior_count
            FROM scoped_family_edges
            GROUP BY scope_key, family
        )
        SELECT 'label' AS row_type, scope_key, family, label_key,
               selected_count, prior_count FROM label_counts
        UNION ALL
        SELECT 'coverage', scope_key, family, '__coverage__',
               selected_count, prior_count FROM coverage_counts
        ORDER BY row_type, scope_key, family, label_key
    """
    params: list[Any] = [
        [row[0] for row in post_type_crosswalk],
        [row[1] for row in post_type_crosswalk],
        [row[0] for row in product_crosswalk],
        [row[1] for row in product_crosswalk],
        list(candidate_keys), window_start, prior_start, as_of,
        CONTRACT_VERSION, list(COMPATIBLE_TAXONOMY_VERSIONS),
    ]
    counts: dict[tuple[str, str, str], tuple[int, int]] = {}
    coverage: dict[tuple[str, str], tuple[int, int]] = {}
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        for row in _dict_rows(cursor):
            pair = (
                int(row["selected_count"] or 0),
                int(row["prior_count"] or 0),
            )
            if row["row_type"] == "coverage":
                coverage[(str(row["scope_key"]), str(row["family"]))] = pair
            else:
                counts[
                    (
                        str(row["scope_key"]),
                        str(row["family"]),
                        str(row["label_key"]),
                    )
                ] = pair
    return counts, coverage


def _volume_fact(
    row: Mapping[str, Any], *, comparison_allowed: bool
) -> dict[str, Any]:
    selected = int(row["selected_posts"] or 0)
    prior = int(row["prior_posts"] or 0)
    change = _percent_change(selected, prior) if comparison_allowed else None
    return {
        "selected_count": selected,
        "selected_authors": int(row["selected_authors"] or 0),
        "selected_usable_raw_count": int(row["selected_usable_raw"] or 0),
        "selected_translation_succeeded_count": int(
            row["selected_translated"] or 0
        ),
        "selected_classification_succeeded_count": int(
            row["selected_classified"] or 0
        ),
        "selected_enriched_count": int(row["selected_enriched"] or 0),
        "newest_30m_count": int(row["newest_30m_posts"] or 0),
        "newest_30m_translation_succeeded_count": int(
            row["newest_30m_translated"] or 0
        ),
        "newest_30m_classification_succeeded_count": int(
            row["newest_30m_classified"] or 0
        ),
        "newest_30m_enriched_count": int(row["newest_30m_enriched"] or 0),
        "prior_count": prior,
        "prior_authors": int(row["prior_authors"] or 0),
        "change_pct": change,
        "comparison_state": (
            "unavailable"
            if not comparison_allowed
            else "new_or_low_base"
            if prior == 0
            else "available"
        ),
    }


def _engagement_fact(
    row: Mapping[str, Any], *, comparison_allowed: bool
) -> dict[str, Any]:
    selected = _period_engagement(row, prefix="selected")
    prior = _period_engagement(row, prefix="prior")
    change = None
    if (
        comparison_allowed
        and prior["intensity"] is not None
        and Decimal(prior["intensity"]) > 0
        and selected["intensity"] is not None
    ):
        change = _decimal_string(
            (Decimal(selected["intensity"]) / Decimal(prior["intensity"]) - 1)
            * 100
        )
    return {
        "selected": selected,
        "prior": prior,
        "intensity_change_pct": change,
    }


def _period_engagement(
    row: Mapping[str, Any], *, prefix: str
) -> dict[str, Any]:
    total_posts = int(row[f"{prefix}_posts"] or 0)
    eligible = int(row[f"{prefix}_metrics_eligible"] or 0)
    totals = _interaction_totals(
        row,
        prefix=f"{prefix}_",
        eligible_count=eligible,
    )
    interactions = totals["interactions"] if totals is not None else 0
    return {
        "eligible_count": eligible,
        "missing_count": total_posts - eligible,
        "coverage_ratio": _decimal_string(_ratio(eligible, total_posts)),
        "totals": totals,
        "intensity": (
            _decimal_string(Decimal(interactions) / Decimal(eligible))
            if eligible
            else None
        ),
        "concentration": (
            _decimal_string(
                Decimal(int(row[f"{prefix}_top_interactions"] or 0))
                / Decimal(interactions)
                if interactions
                else Decimal(0)
            )
            if eligible
            else None
        ),
        "timing": {
            "earliest_refreshed_at": _iso_utc(
                row[f"{prefix}_earliest_refreshed_at"]
            ),
            "latest_refreshed_at": _iso_utc(
                row[f"{prefix}_latest_refreshed_at"]
            ),
        },
    }


def _metadata_family_fact(
    *,
    brand_key: str,
    family: str,
    keys: Sequence[str],
    counts: Mapping[tuple[str, str, str], tuple[int, int]],
    coverage: Mapping[tuple[str, str], tuple[int, int]],
    selected_basis: int,
    prior_basis: int,
    comparison_allowed: bool,
) -> dict[str, Any]:
    selected_covered, prior_covered = coverage.get((brand_key, family), (0, 0))
    market_selected_covered, market_prior_covered = coverage.get(
        ("__market__", family), (0, 0)
    )
    labels = []
    for key in keys:
        selected, prior = counts.get((brand_key, family, key), (0, 0))
        market_selected, market_prior = counts.get(
            ("__market__", family, key), (0, 0)
        )
        selected_prevalence = _ratio(selected, selected_covered)
        prior_prevalence = _ratio(prior, prior_covered)
        market_selected_prevalence = _ratio(
            market_selected, market_selected_covered
        )
        market_prior_prevalence = _ratio(market_prior, market_prior_covered)
        brand_change = (
            (selected_prevalence - prior_prevalence) * 100
            if comparison_allowed
            else None
        )
        market_change = (
            (market_selected_prevalence - market_prior_prevalence) * 100
            if comparison_allowed
            else None
        )
        labels.append(
            {
                "key": key,
                "selected_basis_count": selected_covered,
                "prior_basis_count": prior_covered,
                "selected_count": selected,
                "prior_count": prior,
                "selected_prevalence": _decimal_string(selected_prevalence),
                "prior_prevalence": _decimal_string(prior_prevalence),
                "brand_change_pp": (
                    _decimal_string(brand_change) if brand_change is not None else None
                ),
                "market_change_pp": (
                    _decimal_string(market_change)
                    if market_change is not None
                    else None
                ),
                "market_relative_change_pp": (
                    _decimal_string(brand_change - market_change)
                    if brand_change is not None and market_change is not None
                    else None
                ),
            }
        )
    return {
        "selected_total_count": selected_basis,
        "prior_total_count": prior_basis,
        "selected_covered_count": selected_covered,
        "prior_covered_count": prior_covered,
        "selected_coverage_ratio": _decimal_string(
            _ratio(selected_covered, selected_basis)
        ),
        "prior_coverage_ratio": _decimal_string(_ratio(prior_covered, prior_basis)),
        "labels": labels,
    }


def _ranking_score(value: str | None, change: str | None) -> Decimal:
    if change is not None:
        return abs(Decimal(change))
    if value is not None:
        return Decimal(value)
    return Decimal(-1)


def _labels_ranking_score(
    labels: Sequence[Mapping[str, Any]], *, comparison_allowed: bool
) -> Decimal:
    if comparison_allowed:
        values = [
            abs(Decimal(str(label["brand_change_pp"])))
            for label in labels
            if label.get("brand_change_pp") is not None
        ]
    else:
        values = [
            Decimal(int(label["selected_count"] or 0))
            for label in labels
            if int(label["selected_count"] or 0) > 0
        ]
    return max(values, default=Decimal(-1))


def _percent_change(selected: int, prior: int) -> str | None:
    if prior <= 0:
        return None
    return _decimal_string((Decimal(selected) / Decimal(prior) - 1) * 100)


def _ratio(numerator: int, denominator: int) -> Decimal:
    if not denominator:
        return Decimal(0)
    return Decimal(numerator) / Decimal(denominator)


def _interval_coverage(
    *, earliest_at: datetime | None, start_at: datetime, end_at: datetime
) -> Decimal:
    return _coverage_ratio(
        earliest_at=earliest_at,
        window_start=start_at,
        as_of=end_at,
    )


def _unresolved_backlog_intervals(
    *,
    start_at: datetime,
    end_at: datetime,
) -> list[dict[str, Any]]:
    rows = HarvestBacklogWindow.objects.filter(
        state__in=[
            HarvestBacklogWindow.State.PENDING,
            HarvestBacklogWindow.State.CLAIMED,
            HarvestBacklogWindow.State.QUARANTINED,
        ],
        remaining_since__lt=end_at,
        remaining_until__gt=start_at,
    ).order_by("remaining_since", "remaining_until", "pk")
    merged: list[dict[str, Any]] = []
    for row in rows:
        interval_start = max(_as_utc(row.remaining_since), start_at)
        interval_end = min(_as_utc(row.remaining_until), end_at)
        if merged and interval_start <= merged[-1]["_end"]:
            current = merged[-1]
            current["_end"] = max(current["_end"], interval_end)
            current["backlog_window_ids"].append(row.pk)
            current["states"].add(str(row.state))
            current["reason_codes"].add(str(row.reason_code))
            continue
        merged.append(
            {
                "_start": interval_start,
                "_end": interval_end,
                "backlog_window_ids": [row.pk],
                "states": {str(row.state)},
                "reason_codes": {str(row.reason_code)},
            }
        )
    return [
        {
            "start_at": _iso_utc(interval["_start"]),
            "end_at": _iso_utc(interval["_end"]),
            "backlog_window_ids": sorted(interval["backlog_window_ids"]),
            "states": sorted(interval["states"]),
            "reason_codes": sorted(interval["reason_codes"]),
        }
        for interval in merged
    ]


def _intervals_overlap_range(
    intervals: Sequence[Mapping[str, Any]],
    *,
    start_at: datetime,
    end_at: datetime,
) -> bool:
    return any(
        _parse_utc(str(interval["start_at"])) < end_at
        and _parse_utc(str(interval["end_at"])) > start_at
        for interval in intervals
    )


def _coverage_packet(
    ratio: Decimal,
    earliest_at: datetime | None,
    *,
    minimum_coverage: Decimal = DEFAULT_TREND_THRESHOLDS.minimum_coverage,
) -> dict[str, Any]:
    return {
        "state": "sufficient" if ratio >= minimum_coverage else "limited",
        "ratio": _decimal_string(ratio),
        "earliest_at": _iso_utc(earliest_at),
    }


def _analytical_threshold_packet(
    thresholds: TrendFactThresholds,
) -> dict[str, Any]:
    return {
        "min_posts": thresholds.min_posts,
        "min_authors": thresholds.min_authors,
        "minimum_coverage": str(thresholds.minimum_coverage),
        "episode_peak_ratio": str(thresholds.episode_peak_ratio),
        "max_episodes_per_candidate": MAX_EPISODES_PER_CANDIDATE,
    }


def _validate_window(window_days: object) -> None:
    if (
        isinstance(window_days, bool)
        or not isinstance(window_days, int)
        or window_days not in ALLOWED_TREND_WINDOWS
    ):
        raise ValueError(
            f"window_days must be one of {sorted(ALLOWED_TREND_WINDOWS)}"
        )


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("as_of must be timezone-aware")
    return value.astimezone(UTC)


def _iso_utc(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _parse_utc(value: str) -> datetime:
    return _as_utc(datetime.fromisoformat(value))


def _timedelta_microseconds(value: timedelta) -> int:
    return (
        value.days * 86_400_000_000
        + value.seconds * 1_000_000
        + value.microseconds
    )


def _coverage_ratio(
    *,
    earliest_at: datetime | None,
    window_start: datetime,
    as_of: datetime,
) -> Decimal:
    if earliest_at is None:
        return Decimal(0)
    covered_start = max(_as_utc(earliest_at), window_start)
    covered = max(0, _timedelta_microseconds(as_of - covered_start))
    window = _timedelta_microseconds(as_of - window_start)
    return min(Decimal(1), Decimal(covered) / Decimal(window))


def _decimal_string(value: Decimal) -> str:
    return format(value.quantize(Decimal("0.000001")), "f")


def _threshold_packet(thresholds: TrendFactThresholds) -> dict[str, Any]:
    return {
        "min_posts": thresholds.min_posts,
        "min_authors": thresholds.min_authors,
        "contested_ratio": str(thresholds.contested_ratio),
        "minimum_coverage": str(thresholds.minimum_coverage),
        "momentum": {
            "surging": str(thresholds.surging_ratio),
            "rising": str(thresholds.rising_ratio),
            "steady": str(thresholds.steady_ratio),
        },
    }


def _empty_packet(
    *,
    window_days: int,
    as_of: datetime,
    window_start: datetime,
    midpoint: datetime,
    earliest_at: datetime | None,
    coverage_ratio: Decimal,
    coverage_limited: bool,
    thresholds: TrendFactThresholds,
) -> dict[str, Any]:
    return {
        "schema_version": FACT_PACKET_SCHEMA_VERSION,
        "window_days": window_days,
        "as_of": _iso_utc(as_of),
        "window_start": _iso_utc(window_start),
        "midpoint": _iso_utc(midpoint),
        "coverage": {
            "state": "limited" if coverage_limited else "sufficient",
            "ratio": _decimal_string(coverage_ratio),
            "earliest_at": _iso_utc(earliest_at),
        },
        "thresholds": _threshold_packet(thresholds),
        "narrative_type": "insufficient_data",
        "primary_brand": None,
        "secondary_brand": None,
        "earlier_leader": None,
        "momentum": None,
    }


def _canonical_key(row: dict[str, Any]) -> tuple[str, str]:
    key = str(row["brand_id"])
    return (key.casefold(), key)


def _ranked(
    rows: list[dict[str, Any]],
    *,
    count_field: str,
    author_field: str,
    thresholds: TrendFactThresholds,
) -> list[dict[str, Any]]:
    eligible = [
        row
        for row in rows
        if int(row[count_field] or 0) >= thresholds.min_posts
        and int(row[author_field] or 0) >= thresholds.min_authors
    ]
    return sorted(
        eligible,
        key=lambda row: (-int(row[count_field] or 0), *_canonical_key(row)),
    )


def _brand_snapshot(
    row: dict[str, Any],
    *,
    coverage_limited: bool,
) -> dict[str, Any]:
    key = str(row["brand_id"])
    display_name = row["brand__display_name"] or key
    snapshot: dict[str, Any] = {
        "key": key,
        "display_name_en": row["brand__display_name_en"] or display_name,
        "display_name_zh_hans": row["brand__display_name_zh_cn"]
        or display_name,
    }
    if coverage_limited:
        snapshot.update(
            selected_posts=int(row["selected_posts"] or 0),
            selected_authors=int(row["selected_authors"] or 0),
        )
    else:
        snapshot.update(
            recent_posts=int(row["recent_posts"] or 0),
            recent_authors=int(row["recent_authors"] or 0),
            earlier_posts=int(row["earlier_posts"] or 0),
            earlier_authors=int(row["earlier_authors"] or 0),
        )
    return snapshot


def _is_contested(
    leader: dict[str, Any],
    runner_up: dict[str, Any] | None,
    *,
    count_field: str,
    thresholds: TrendFactThresholds,
) -> bool:
    if runner_up is None:
        return False
    return (
        Decimal(int(runner_up[count_field] or 0))
        / Decimal(int(leader[count_field] or 0))
        >= thresholds.contested_ratio
    )


def _derive_coverage_limited(
    packet: dict[str, Any],
    rows: list[dict[str, Any]],
    thresholds: TrendFactThresholds,
) -> dict[str, Any]:
    selected = _ranked(
        rows,
        count_field="selected_posts",
        author_field="selected_authors",
        thresholds=thresholds,
    )
    if not selected:
        return packet
    packet["narrative_type"] = "coverage_limited"
    packet["primary_brand"] = _brand_snapshot(
        selected[0], coverage_limited=True
    )
    if _is_contested(
        selected[0],
        selected[1] if len(selected) > 1 else None,
        count_field="selected_posts",
        thresholds=thresholds,
    ):
        packet["secondary_brand"] = _brand_snapshot(
            selected[1], coverage_limited=True
        )
    return packet


def _momentum(
    *,
    recent_posts: int,
    earlier_posts: int,
    thresholds: TrendFactThresholds,
) -> str:
    if earlier_posts == 0:
        return "new"
    ratio = Decimal(recent_posts) / Decimal(earlier_posts)
    if ratio >= thresholds.surging_ratio:
        return "surging"
    if ratio >= thresholds.rising_ratio:
        return "rising"
    if ratio >= thresholds.steady_ratio:
        return "steady"
    return "cooling"


def _derive_normal(
    packet: dict[str, Any],
    rows: list[dict[str, Any]],
    thresholds: TrendFactThresholds,
) -> dict[str, Any]:
    recent = _ranked(
        rows,
        count_field="recent_posts",
        author_field="recent_authors",
        thresholds=thresholds,
    )
    if not recent:
        return packet

    earlier = _ranked(
        rows,
        count_field="earlier_posts",
        author_field="earlier_authors",
        thresholds=thresholds,
    )
    leader = recent[0]
    runner_up = recent[1] if len(recent) > 1 else None
    earlier_leader = earlier[0] if earlier else None
    contested = _is_contested(
        leader,
        runner_up,
        count_field="recent_posts",
        thresholds=thresholds,
    )

    if contested:
        narrative_type = "contested"
    elif earlier_leader is not None and (
        _canonical_key(earlier_leader) != _canonical_key(leader)
    ):
        narrative_type = "handoff"
    else:
        narrative_type = "leader"

    packet["narrative_type"] = narrative_type
    packet["primary_brand"] = _brand_snapshot(leader, coverage_limited=False)
    if contested and runner_up is not None:
        packet["secondary_brand"] = _brand_snapshot(
            runner_up, coverage_limited=False
        )
    if earlier_leader is not None:
        packet["earlier_leader"] = _brand_snapshot(
            earlier_leader, coverage_limited=False
        )
    packet["momentum"] = _momentum(
        recent_posts=int(leader["recent_posts"] or 0),
        earlier_posts=int(leader["earlier_posts"] or 0),
        thresholds=thresholds,
    )
    return packet
