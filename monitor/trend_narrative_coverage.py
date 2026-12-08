"""Measure TrendNarrative collection coverage from stored classified brand posts."""

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, TypedDict

from django.db import connection

from monitor.home_count_summary import home_counts_usable_boundary
from x_monitor.config import load_config

CoverageInterval = tuple[datetime, datetime]
_ALLOWANCE_ANCHOR = timedelta(days=30)
_MICROSECOND = timedelta(microseconds=1)
_BUCKET_SECONDS = 900
_BUCKET_DELTA = timedelta(seconds=_BUCKET_SECONDS)


class BrandWindowCoverage(TypedDict):
    state: Literal["sufficient", "partial", "insufficient"]
    reason: Literal["covered", "known_backlog", "partial_coverage", "mostly_missing"]
    known_backlog_overlap: bool
    covered_intervals: tuple[CoverageInterval, ...]
    missing_microseconds: int
    expected_microseconds: int
    allows_window_direction: bool


def missing_time_allowance(window: timedelta, *, long_window_bps: int = 100) -> timedelta:
    """Allow 5% through 30 days and 1% of the remaining elapsed time."""
    if window <= timedelta(0):
        raise ValueError("coverage window must be positive")
    if not 0 <= long_window_bps <= 500:
        raise ValueError("coverage taper must be between 0 and 500 basis points")
    anchor = min(window, _ALLOWANCE_ANCHOR)
    return anchor // 20 + (window - anchor) * long_window_bps // 10_000


def selected_coverage(facts: Mapping[str, Any] | None) -> Mapping[str, Any]:
    """Return selected-window coverage from either supported packet shape."""
    coverage = (facts or {}).get("coverage")
    if not isinstance(coverage, Mapping):
        return {}
    selected = coverage.get("selected")
    return selected if isinstance(selected, Mapping) else coverage


def selected_coverage_state(facts: Mapping[str, Any] | None) -> str:
    return str(selected_coverage(facts).get("state") or "")


def closed_fifteen_minute_boundary(at: datetime) -> datetime:
    """Round an aware timestamp down to its closed 15-minute UTC bin."""
    if at.utcoffset() is None:
        raise ValueError("timestamp must be timezone-aware")
    utc = at.astimezone(UTC)
    return utc.replace(minute=(utc.minute // 15) * 15, second=0, microsecond=0)


def _enabled_brand_keys() -> set[str]:
    try:
        config = load_config(Path("config.yaml"))
    except OSError:
        return set()
    return set(config.enabled_models)


def latest_trend_facts_cutoff(observed_at: datetime) -> datetime | None:
    """Return the newest closed 15-minute boundary backed by stored classified posts."""
    if observed_at.utcoffset() is None:
        raise ValueError("observed_at must be timezone-aware")
    obs = observed_at.astimezone(UTC)
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT p.created_at
            FROM posts p
            WHERE p.created_at >= %s::timestamptz
              AND p.created_at <= %s::timestamptz
              AND p.fetched_at <= %s::timestamptz
              AND EXISTS (
                  SELECT 1
                  FROM posts_brands pb
                  JOIN brands b ON b.nickname = pb.brand_id
                  WHERE pb.post_id = p.tweet_id
                    AND NOT b.is_sentinel
              )
            ORDER BY p.created_at DESC
            LIMIT 1
            """,
            [obs - timedelta(days=1), obs, obs],
        )
        row = cursor.fetchone()
    if not row or row[0] is None:
        return None
    return closed_fifteen_minute_boundary(row[0])


def covers_interval(intervals: Iterable[CoverageInterval], start: datetime, end: datetime) -> bool:
    return any(lower <= start < end <= upper for lower, upper in intervals)


def _intersect(
    left: tuple[CoverageInterval, ...],
    right: tuple[CoverageInterval, ...],
) -> tuple[CoverageInterval, ...]:
    """Intersect two sorted, coalesced interval sequences."""
    result = []
    i = j = 0
    while i < len(left) and j < len(right):
        left_start, left_end = left[i]
        right_start, right_end = right[j]
        start, end = max(left_start, right_start), min(left_end, right_end)
        if start < end:
            result.append((start, end))
        if left_end <= right_end:
            i += 1
        if right_end <= left_end:
            j += 1
    return tuple(result)


def _coalesce_buckets(
    buckets: Iterable[datetime], *, start: datetime, end: datetime
) -> tuple[CoverageInterval, ...]:
    intervals: list[CoverageInterval] = []
    for bucket in sorted(set(buckets)):
        lower = max(start, bucket)
        upper = min(end, bucket + _BUCKET_DELTA)
        if lower >= upper:
            continue
        if intervals and intervals[-1][1] >= lower:
            intervals[-1] = (intervals[-1][0], max(intervals[-1][1], upper))
        else:
            intervals.append((lower, upper))
    return tuple(intervals)


def _site_active_buckets(
    cursor,
    collection_keys: list[str],
    *,
    start: datetime,
    end: datetime,
    observation_cutoff: datetime,
    boundary: datetime | None,
) -> list[datetime]:
    """Return distinct 15-minute buckets with at least one classified tracked-brand post."""
    if not collection_keys:
        return []
    first_bucket = closed_fifteen_minute_boundary(start)
    saved_start = first_bucket + _BUCKET_DELTA if first_bucket < start else start
    if boundary is not None and boundary > saved_start:
        saved_end = min(boundary, end)
        live_ranges: list[tuple[datetime, datetime]] = []
        if saved_start != start:
            live_ranges.append((start, min(saved_start, end)))
        tail_start = max(start, boundary)
        if tail_start < end:
            live_ranges.append((tail_start, end))
        sql_parts = [
            """
            SELECT DISTINCT h.bucket_start
            FROM home_brand_time_counts h
            WHERE h.brand_id = ANY(%s::varchar[] COLLATE case_insensitive)
              AND h.bucket_start >= %s::timestamptz
              AND h.bucket_start < %s::timestamptz
            """
        ]
        params: list[Any] = [collection_keys, saved_start, saved_end]
        if live_ranges:
            range_sql = " OR ".join(
                "(p.created_at >= %s::timestamptz AND p.created_at < %s::timestamptz)"
                for _ in live_ranges
            )
            sql_parts.append(
                f"""
                SELECT DISTINCT date_bin('15 minutes', p.created_at,
                                         TIMESTAMPTZ '2000-01-01 00:00:00+00') AS bucket_start
                FROM posts p
                CROSS JOIN LATERAL (
                    SELECT 1 FROM posts_brands pb
                    WHERE pb.post_id = p.tweet_id
                      AND pb.brand_id = ANY(%s::text[])
                    LIMIT 1
                ) matched
                WHERE ({range_sql})
                  AND p.fetched_at <= %s::timestamptz
                """
            )
            params.append(collection_keys)
            for lower, upper in live_ranges:
                params.extend([lower, upper])
            params.append(observation_cutoff)
        cursor.execute(" UNION ".join(sql_parts) + " ORDER BY 1", params)
        return [row[0] for row in cursor.fetchall()]

    cursor.execute(
        """
        SELECT DISTINCT date_bin('15 minutes', p.created_at,
                                 TIMESTAMPTZ '2000-01-01 00:00:00+00') AS bucket_start
        FROM posts p
        CROSS JOIN LATERAL (
            SELECT 1 FROM posts_brands pb
            WHERE pb.post_id = p.tweet_id
              AND pb.brand_id = ANY(%s::text[])
            LIMIT 1
        ) matched
        WHERE p.created_at >= %s::timestamptz
          AND p.created_at < %s::timestamptz
          AND p.fetched_at <= %s::timestamptz
        ORDER BY 1
        """,
        [collection_keys, start, end, observation_cutoff],
    )
    return [row[0] for row in cursor.fetchall()]


def _brand_earliest_buckets(
    cursor,
    keys: list[str],
    *,
    start: datetime,
    end: datetime,
    observation_cutoff: datetime,
    boundary: datetime | None,
) -> dict[str, datetime]:
    """Return each brand's earliest classified post 15-minute bucket before end."""
    if not keys:
        return {}
    earliest: dict[str, datetime] = {}
    mv_boundary = boundary or home_counts_usable_boundary(
        cursor,
        start=datetime(1970, 1, 1, tzinfo=UTC),
        end=end,
        observation_cutoff=observation_cutoff,
    )
    if mv_boundary is not None:
        mv_end = min(mv_boundary, end)
        cursor.execute(
            """
            SELECT h.brand_id::text, min(h.bucket_start)
            FROM home_brand_time_counts h
            WHERE h.brand_id = ANY(%s::varchar[] COLLATE case_insensitive)
              AND h.bucket_start < %s::timestamptz
            GROUP BY h.brand_id
            """,
            [keys, mv_end],
        )
        for brand_id, first_bucket in cursor.fetchall():
            if first_bucket is not None:
                earliest[str(brand_id)] = first_bucket
        remaining = [key for key in keys if key not in earliest]
        if not remaining or mv_end >= end:
            return earliest
        cursor.execute(
            """
            SELECT pb.brand_id::text,
                   date_bin('15 minutes', min(p.created_at),
                            TIMESTAMPTZ '2000-01-01 00:00:00+00')
            FROM posts p
            CROSS JOIN LATERAL (
                SELECT brand_id FROM posts_brands
                WHERE post_id = p.tweet_id AND brand_id = ANY(%s::text[])
                OFFSET 0
            ) pb
            WHERE p.created_at >= %s::timestamptz
              AND p.created_at < %s::timestamptz
              AND p.fetched_at <= %s::timestamptz
            GROUP BY pb.brand_id
            """,
            [remaining, mv_end, end, observation_cutoff],
        )
        for brand_id, first_bucket in cursor.fetchall():
            if first_bucket is not None:
                earliest[str(brand_id)] = first_bucket
        return earliest

    # Unpopulated-MV fallback: check whether each brand has any post before start
    # (bounded backwards lookup, never scanning all historical rows) before checking [start, end).
    cursor.execute(
        """
        WITH present AS (
            SELECT k.brand_id
            FROM unnest(%s::text[]) AS k(brand_id)
            WHERE EXISTS (
                SELECT 1 FROM posts_brands pb
                WHERE pb.brand_id = k.brand_id::varchar COLLATE case_insensitive
                LIMIT 1
            )
        )
        SELECT r.brand_id,
               COALESCE(
                   (
                       SELECT %s::timestamptz
                       FROM posts p
                       JOIN posts_brands pb ON pb.post_id = p.tweet_id
                       WHERE pb.brand_id = r.brand_id::varchar COLLATE case_insensitive
                         AND p.created_at < %s::timestamptz
                         AND p.fetched_at <= %s::timestamptz
                       ORDER BY p.created_at DESC
                       LIMIT 1
                   ),
                   (
                       SELECT date_bin('15 minutes', p.created_at,
                                       TIMESTAMPTZ '2000-01-01 00:00:00+00')
                       FROM posts p
                       JOIN posts_brands pb ON pb.post_id = p.tweet_id
                       WHERE pb.brand_id = r.brand_id::varchar COLLATE case_insensitive
                         AND p.created_at >= %s::timestamptz
                         AND p.created_at < %s::timestamptz
                         AND p.fetched_at <= %s::timestamptz
                       ORDER BY p.created_at ASC
                       LIMIT 1
                   )
               ) AS earliest_bucket
        FROM present r
        """,
        [keys, start, start, observation_cutoff, start, end, observation_cutoff],
    )
    return {
        str(brand_id): first_bucket
        for brand_id, first_bucket in cursor.fetchall()
        if first_bucket is not None
    }


def brand_window_coverage(
    brand_keys: Iterable[str],
    *,
    facts_as_of: datetime,
    observed_at: datetime,
    window_days: int,
    long_window_bps: int = 100,
) -> dict[str, BrandWindowCoverage]:
    """Measure window coverage from stored classified brand posts at 15-minute resolution.

    A 15-minute bucket counts as covered for a brand when tracked-brand collection
    produced classified posts in that bucket (as of observed_at) and the brand
    already had at least one classified post on or before that bucket.
    """
    keys = sorted(set(brand_keys))
    if not keys:
        return {}
    window = timedelta(days=window_days)
    allowance = missing_time_allowance(window, long_window_bps=long_window_bps)
    if facts_as_of.utcoffset() is None:
        raise ValueError("facts_as_of must be timezone-aware")
    if observed_at.utcoffset() is None:
        raise ValueError("observed_at must be timezone-aware")
    end = facts_as_of.astimezone(UTC)
    start = end - window
    observation_cutoff = observed_at.astimezone(UTC)
    collection_keys = sorted(set(keys) | _enabled_brand_keys())

    with connection.cursor() as cursor:
        boundary = home_counts_usable_boundary(
            cursor, start=start, end=end, observation_cutoff=observation_cutoff,
        )
        site_buckets = _site_active_buckets(
            cursor,
            collection_keys,
            start=start,
            end=end,
            observation_cutoff=observation_cutoff,
            boundary=boundary,
        )
        earliest_by_brand = _brand_earliest_buckets(
            cursor,
            keys,
            start=start,
            end=end,
            observation_cutoff=observation_cutoff,
            boundary=boundary,
        )

    site_intervals = _coalesce_buckets(site_buckets, start=start, end=end)
    results: dict[str, BrandWindowCoverage] = {}
    for brand in keys:
        earliest = earliest_by_brand.get(brand)
        if earliest is None or earliest >= end:
            intervals: tuple[CoverageInterval, ...] = ()
        elif earliest <= start:
            intervals = site_intervals
        else:
            intervals = _intersect(site_intervals, ((earliest, end),))
        missing = window - sum((upper - lower for lower, upper in intervals), timedelta(0))
        annual_opening_covered = window_days != 365 or bool(intervals and intervals[0][0] == start)
        if missing * 2 > window:
            state, reason = "insufficient", "mostly_missing"
        elif missing:
            state, reason = "partial", "partial_coverage"
        else:
            state, reason = "sufficient", "covered"
        results[brand] = {
            "state": state,
            "reason": reason,
            "known_backlog_overlap": False,
            "covered_intervals": intervals,
            "missing_microseconds": missing // _MICROSECOND,
            "expected_microseconds": window // _MICROSECOND,
            "allows_window_direction": annual_opening_covered and missing <= allowance,
        }
    return results
