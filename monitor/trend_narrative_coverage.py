"""Prove TrendNarrative collection coverage against frozen scheduled search targets."""

from collections import defaultdict
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, TypedDict

from django.db import connection
from django.db.models import Q

from core.models import HarvestBacklogWindow
from monitor.harvest_coverage import closed_five_minute_boundary
from x_monitor.config import load_config
from x_monitor.harvest_policy import load_policy
from x_monitor.query_plan import plan_calls
from x_monitor.specs_from_policy import (
    primary_keywords_from_policy,
    specs_from_policy,
    validate_derived_call_ids,
)

CoverageInterval = tuple[datetime, datetime]
Route = tuple[str, str]
_ALLOWANCE_ANCHOR = timedelta(days=30)
_MICROSECOND = timedelta(microseconds=1)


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


# The sole exclusion removed in de8176c5 withheld a reviewed, unrelated spam
# campaign. The historical scope still proves observed collection for the same
# brand routes. Leave every other query term, and the frozen target, untouched.
_HISTORICAL_SPAM_EXCLUSION = " -from:xxyweb3"

# There are few scheduled X jobs but millions of scopes from unrelated sources.
# Start with the matching targets and their owners, and read scoped receipts
# through the run index. The lateral boundaries preserve that path on PostgreSQL.
_RECEIPTS_SQL = """
WITH targets AS MATERIALIZED (
    SELECT target.id, target.job_id, known.route_id
    FROM unnest(%s::text[], %s::text[], %s::int[])
        AS known(target_key, query_text, route_id)
    JOIN search_queries query ON query.query_text = known.query_text
    JOIN collection_job_targets target
      ON target.search_query_id = query.id AND target.target_key = known.target_key
    JOIN collection_jobs job ON job.id = target.job_id
     WHERE target.target_kind = 'query'
       AND target.resolution_state = 'resolved'
       AND job.source_id = 'x'
       AND job.purpose = 'content'
       AND job.operation = 'x_cycle'
       AND job.mode = 'recurring'
), runs AS MATERIALIZED (
    SELECT run.id, run.job_id
    FROM (SELECT DISTINCT job_id FROM targets) owners
    CROSS JOIN LATERAL (
        SELECT id, job_id, status, completed_at, updated_at, lease_expires_at
        FROM collection_runs
        WHERE job_id = owners.job_id
          AND scheduled_slot_at <= %s
          AND status <> 'running'
        OFFSET 0
    ) run
    WHERE COALESCE(
        run.completed_at,
        (
            SELECT attempt.finished_at FROM collection_attempts attempt
            WHERE attempt.run_id = run.id AND attempt.finished_at IS NOT NULL
            ORDER BY attempt.ordinal DESC LIMIT 1
        ),
        CASE
            WHEN run.status = 'interrupted'
            THEN GREATEST(run.updated_at, run.lease_expires_at)
        END
    ) BETWEEN %s AND %s
), receipts AS (
    SELECT target.route_id, scope.requested_start_at AS lower_at,
           scope.requested_end_at AS upper_at
    FROM runs run
    CROSS JOIN LATERAL (
        SELECT job_target_id, requested_start_at, requested_end_at
        FROM collection_scope_runs scope
        WHERE scope.run_id = run.id
          AND scope.scope_kind = ANY(%s::text[])
          AND scope.enumeration_complete
          AND scope.coverage_state = 'complete'
          AND scope.execution_state = 'completed'
          AND scope.requested_start_at < scope.requested_end_at
          AND scope.requested_start_at < %s
          AND scope.requested_end_at > %s
          AND scope.requested_end_at <= %s
        OFFSET 0
    ) scope
    JOIN targets target ON target.id = scope.job_target_id AND target.job_id = run.job_id
)
"""


def _receipt_args(routes, *, start, end, observed_at, kinds):
    expanded = [
        (call_id, variant, index)
        for index, (call_id, query) in enumerate(routes)
        for variant in (query, query + _HISTORICAL_SPAM_EXCLUSION)
    ]
    call_ids, queries, identities = map(list, zip(*expanded, strict=True))
    return (
        call_ids, queries, identities, observed_at, start, observed_at,
        list(kinds), end, start, observed_at,
    )


def _query_routes() -> dict[str, frozenset[tuple[str, str]]]:
    """Resolve attribution only when a frozen query matches a rendered plan."""
    config = load_config(Path("config.yaml"))
    if not config.x_monitor_list_id:
        return {}
    policy = load_policy(Path("config") / "harvest_policy.yaml")
    enabled = set(config.enabled_models)
    specs = validate_derived_call_ids(
        specs_from_policy(policy, brand_nicknames=enabled), policy=policy
    )
    keywords = primary_keywords_from_policy(policy, brand_nicknames=enabled)
    calls = {
        call.call_id: call.query_string
        for call in plan_calls(
            config.x_monitor_list_id,
            specs,
            primary_keywords=keywords,
        )
    }
    routes = defaultdict(set)
    for spec in specs:
        brands = (
            set(spec.brands)
            | set(spec.wide_net_brands)
            | {component.split("/", 1)[0] for component in spec.component_names}
        )
        if spec.handles:
            handles = set(spec.handles)
            brands.update(
                brand for brand in enabled if handles.intersection(policy.brands[brand].handles)
            )
        for brand in brands & enabled:
            routes[brand].add((spec.call_id, calls[spec.call_id]))
    return {
        brand: frozenset(brand_routes | {("A", calls["A"])})
        for brand, brand_routes in routes.items()
    }


def latest_trend_facts_cutoff(observed_at: datetime) -> datetime | None:
    """Use the newest settled fan-in boundary, then verify each brand separately."""
    shared_routes = sorted({
        route for routes in _query_routes().values() for route in routes if route[0] == "A"
    })
    if not shared_routes:
        return None
    with connection.cursor() as cursor:
        cursor.execute(
            _RECEIPTS_SQL + """
            SELECT lower_at, upper_at FROM receipts
            ORDER BY upper_at DESC, lower_at LIMIT 96
            """,
            _receipt_args(
                shared_routes, start=observed_at - timedelta(days=1), end=observed_at,
                observed_at=observed_at, kinds=("x_query",),
            ),
        )
        windows = cursor.fetchall()
    for start, end in windows:
        boundary = closed_five_minute_boundary(end)
        if start <= boundary - timedelta(minutes=5):
            return boundary
    return None


def _received_intervals(
    routes: set[Route],
    *,
    start: datetime,
    end: datetime,
    observed_at: datetime,
) -> dict[Route, tuple[CoverageInterval, ...]]:
    """Union the settled intervals per exact target and clip to the window."""
    ordered = sorted(routes)
    if not ordered:
        return {}
    with connection.cursor() as cursor:
        cursor.execute(
            _RECEIPTS_SQL + """
            , route_coverage AS (
                SELECT route_id, range_agg(tstzrange(
                    GREATEST(lower_at, %s::timestamptz),
                    LEAST(upper_at, %s::timestamptz)
                )) AS spans
                FROM receipts GROUP BY route_id
            )
            SELECT route_id, lower(span), upper(span)
            FROM route_coverage CROSS JOIN LATERAL unnest(spans) AS intervals(span)
            ORDER BY route_id, lower(span)
            """,
            (*_receipt_args(ordered, start=start, end=end, observed_at=observed_at,
                            kinds=("x_query", "x_query_replay")), start, end),
        )
        spans = defaultdict(list)
        for index, lower_at, upper_at in cursor.fetchall():
            spans[ordered[index]].append((lower_at, upper_at))
        return {route: tuple(intervals) for route, intervals in spans.items()}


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


def _backlog_intervals(
    keys: set[str], required: Mapping[str, frozenset[Route]], *,
    start: datetime, end: datetime, observed_at: datetime,
) -> dict[str, list[CoverageInterval]]:
    call_brands = defaultdict(set)
    for brand, routes in required.items():
        for call_id, _ in routes:
            call_brands[call_id].add(brand)
    relevant_calls = {call_id for brand in keys for call_id, _ in required.get(brand, ())}
    rows = HarvestBacklogWindow.objects.filter(
        Q(brand_id__in=keys | {"", "*"}) | Q(call_id__in=relevant_calls),
        state__in=(
            HarvestBacklogWindow.State.PENDING,
            HarvestBacklogWindow.State.CLAIMED,
            HarvestBacklogWindow.State.QUARANTINED,
        ),
        first_seen_at__lte=observed_at,
        remaining_since__lt=end,
        remaining_until__gt=start,
    ).values_list("brand_id", "call_id", "call_kind", "remaining_since", "remaining_until").distinct()
    backlog = defaultdict(list)
    for brand, call_id, kind, lower_at, upper_at in rows:
        # The brand on a packed cursor is a placeholder. Route attribution
        # decides which brands a packed or fan-in backlog actually affects.
        if call_id == "A" or kind == "brand_wide":
            affected = call_brands.get(call_id, set()) & keys
        elif kind == "account" and brand in {"", "*"}:
            affected = call_brands.get("A", set()) & keys
        else:
            affected = {brand} & keys
        gap = (max(start, lower_at), min(end, upper_at))
        for key in affected:
            backlog[key].append(gap)
    return backlog


def _without_backlog(
    intervals: tuple[CoverageInterval, ...],
    backlog: list[CoverageInterval],
    *,
    start: datetime,
    end: datetime,
) -> tuple[CoverageInterval, ...]:
    if not backlog:
        return intervals
    permitted = []
    cursor = start
    for lower_at, upper_at in sorted(backlog):
        if cursor < lower_at:
            permitted.append((cursor, lower_at))
        cursor = max(cursor, upper_at)
    if cursor < end:
        permitted.append((cursor, end))
    return _intersect(intervals, tuple(permitted))


def brand_window_coverage(
    brand_keys: Iterable[str],
    *,
    facts_as_of: datetime,
    observed_at: datetime,
    window_days: int,
    long_window_bps: int = 100,
) -> dict[str, BrandWindowCoverage]:
    """Count only the times when every required brand route was observed."""
    keys = set(brand_keys)
    if not keys:
        return {}
    window = timedelta(days=window_days)
    allowance = missing_time_allowance(window, long_window_bps=long_window_bps)
    if facts_as_of.utcoffset() is None:
        raise ValueError("facts_as_of must be timezone-aware")
    end = facts_as_of.astimezone(UTC)
    start = end - window
    required = _query_routes()
    received = _received_intervals(
        {route for brand in keys for route in required.get(brand, ())},
        start=start, end=end, observed_at=observed_at,
    )
    backlog = _backlog_intervals(keys, required, start=start, end=end, observed_at=observed_at)
    results: dict[str, BrandWindowCoverage] = {}
    for brand in sorted(keys):
        brand_routes = required.get(brand, ())
        intervals = ((start, end),) if brand_routes else ()
        for route in sorted(brand_routes):
            intervals = _intersect(intervals, received.get(route, ()))
        gaps = backlog.get(brand, [])
        intervals = _without_backlog(intervals, gaps, start=start, end=end)
        missing = window - sum((upper - lower for lower, upper in intervals), timedelta(0))
        annual_opening_covered = window_days != 365 or bool(intervals and intervals[0][0] == start)
        if missing * 2 > window:
            state, reason = "insufficient", "mostly_missing"
        elif missing:
            state, reason = "partial", "known_backlog" if gaps else "partial_coverage"
        else:
            state, reason = "sufficient", "covered"
        results[brand] = {
            "state": state,
            "reason": reason,
            "known_backlog_overlap": bool(gaps),
            "covered_intervals": intervals,
            "missing_microseconds": missing // _MICROSECOND,
            "expected_microseconds": window // _MICROSECOND,
            "allows_window_direction": annual_opening_covered and missing <= allowance,
        }
    return results
