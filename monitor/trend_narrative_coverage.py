"""Prove TrendNarrative collection coverage against frozen scheduled search targets."""

from collections import defaultdict
from collections.abc import Mapping
from datetime import datetime, timedelta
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


class BrandWindowCoverage(TypedDict):
    state: Literal["sufficient", "insufficient"]
    reason: Literal["covered", "known_backlog", "unresolved_collection_targets", "insufficient_history"]
    known_backlog_overlap: bool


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
        SELECT id, job_id, completed_at
        FROM collection_runs
        WHERE job_id = owners.job_id
          AND scheduled_slot_at <= %s
          AND status <> 'running'
        OFFSET 0
    ) run
    WHERE COALESCE(run.completed_at, (
        SELECT attempt.finished_at FROM collection_attempts attempt
        WHERE attempt.run_id = run.id AND attempt.finished_at IS NOT NULL
        ORDER BY attempt.ordinal DESC LIMIT 1
    )) BETWEEN %s AND %s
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


def _covered_routes(
    routes: set[tuple[str, str]],
    *,
    start: datetime,
    end: datetime,
    observed_at: datetime,
) -> set[tuple[str, str]]:
    """Return exact targets whose complete intervals cover the requested range."""
    ordered = sorted(routes)
    with connection.cursor() as cursor:
        cursor.execute(
            _RECEIPTS_SQL + """
            SELECT route_id FROM receipts GROUP BY route_id
            HAVING range_agg(tstzrange(lower_at, upper_at)) @> tstzrange(%s, %s)
            """,
            (*_receipt_args(ordered, start=start, end=end, observed_at=observed_at,
                            kinds=("x_query", "x_query_replay")), start, end),
        )
        return {ordered[index] for (index,) in cursor.fetchall()}


def brand_window_coverage(
    brand_keys,
    *,
    facts_as_of: datetime,
    observed_at: datetime,
    window_days: int,
) -> dict[str, BrandWindowCoverage]:
    """A brand is eligible only with demonstrable coverage of its whole window."""
    keys = set(brand_keys)
    if not keys:
        return {}
    start = facts_as_of - timedelta(days=window_days)
    required = _query_routes()
    call_brands = defaultdict(set)
    for brand in keys:
        for call_id, _ in required.get(brand, ()):
            call_brands[call_id].add(brand)
    rows = HarvestBacklogWindow.objects.filter(
        Q(brand_id__in=keys | {"", "*"}) | Q(call_id__in=call_brands, call_kind="brand_wide"),
        state__in=(
            HarvestBacklogWindow.State.PENDING,
            HarvestBacklogWindow.State.CLAIMED,
            HarvestBacklogWindow.State.QUARANTINED,
        ),
        remaining_since__lt=facts_as_of,
        remaining_until__gt=start,
    ).values_list("brand_id", "call_id", "call_kind").distinct()
    backlog = set()
    for brand, call_id, kind in rows:
        # Packed B/C calls use a cursor placeholder, even when the placeholder is
        # a real brand name. Only their intended call coverage shares the gap.
        if call_id == "A" or (kind == "account" and brand in {"", "*"}):
            backlog.update(keys)
        elif kind == "brand_wide":
            backlog.update(call_brands.get(call_id, ()))
        if brand in keys:
            backlog.add(brand)
    eligible_keys = keys - backlog
    routes = {route for brand in eligible_keys for route in required.get(brand, ())}
    covered = (
        _covered_routes(routes, start=start, end=facts_as_of, observed_at=observed_at)
        if routes else set()
    )
    results: dict[str, BrandWindowCoverage] = {}
    for brand in sorted(keys):
        known_backlog = brand not in eligible_keys
        brand_routes = required.get(brand)
        if known_backlog:
            reason = "known_backlog"
        elif not brand_routes:
            reason = "unresolved_collection_targets"
        elif not brand_routes <= covered:
            reason = "insufficient_history"
        else:
            reason = "covered"
        results[brand] = {
            "state": "sufficient" if reason == "covered" else "insufficient",
            "reason": reason,
            "known_backlog_overlap": known_backlog,
        }
    return results
