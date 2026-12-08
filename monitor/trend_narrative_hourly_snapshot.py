"""Build scoped Finance inputs for the homepage roster."""

from datetime import datetime, timedelta
from decimal import Decimal
from functools import cache
from itertools import islice, pairwise
from statistics import median
from time import monotonic

from django.db import OperationalError, connection, transaction

from monitor.trend_narrative_candidates import (
    COMPACT_DOSSIER_SCHEMA_VERSION,
    SNAPSHOT_STATEMENT_TIMEOUT_MS,
    _attach_peak_evidence,
    _fetch_evidence_rows,
    _peak_category_facts,
    _prepare_evidence_pools,
    _source_brand_relevance,
    select_dossier_evidence,
)
from monitor.trend_narrative_coverage import covers_interval
from monitor.trend_narrative_facts import (
    FINANCE_FACT_VERSION,
    _WINDOW_SCHEDULES,
    TrendWindowSchedule,
    _iso_utc,
    _metadata_series_rows,
    build_finance_context,
    fetch_finance_observations,
)


def _focus_window(finance, observed, *, window_days):
    if finance["shape_status"]["state"] != "available":
        return None
    peak = next(f for f in finance["facts"] if f["metric"] == "peak_post_rate")
    scope = peak["fact_scope"]
    focus = {"start_at": scope["start_at"], "end_at": scope["end_at"], "fact_ids": [peak["fact_id"]]}
    fine = observed.get("fine", [])
    if window_days != 1 or len(fine) < 2:
        return focus
    values = [row["post_count"] for row in fine]
    # The latest segment may be the biggest move before the broader coarse bin
    # becomes the day high. Follow consecutive rises into that local crest.
    largest = max(range(1, len(fine)), key=lambda i: (values[i] - values[i - 1], i))
    if values[largest] <= values[largest - 1]:
        return focus
    first = last = largest
    while first > 1 and values[first - 1] > values[first - 2]:
        first -= 1
    while last + 1 < len(fine) and values[last + 1] > values[last]:
        last += 1
    peak_interval = fine[last]
    focus = {"start_at": fine[first]["start_at"], "end_at": peak_interval["end_at"],
             "fact_ids": [peak["fact_id"] + ":fine"]}
    finance["facts"].append({
        "fact_id": focus["fact_ids"][0], "family": "activity", "metric": "surge_peak_rate",
        "source_value": str(Decimal(values[last]) * 4), "unit": "posts_per_hour",
        "fact_scope": {**scope, "start_at": peak_interval["start_at"], "end_at": focus["end_at"],
                       "basis": "completed_15_minute_bucket"},
    })
    return focus


def _partial_finance(key, observed, coverage, schedule, cutoff, thresholds):
    """Derive only adjacent moves and independently supported local peaks."""
    intervals = coverage["covered_intervals"]
    context = {"version": FINANCE_FACT_VERSION, "scope": "observed_intervals", "facts": [],
               "shape_status": {"state": "unavailable", "reason": "insufficient_completed_buckets"}}
    scope = {"brand_key": key, "denominator": "observed_posts", "coverage": {"status": "complete"}}

    def fact(metric, value, unit, lower, upper, basis, **fields):
        fact_id = f"f:{key}:activity:{metric}"
        context["facts"].append({
            "fact_id": fact_id, "family": "activity", "metric": metric,
            "source_value": str(value), "unit": unit, **fields,
            "fact_scope": {**scope, "start_at": lower, "end_at": upper, "basis": basis},
        })
        return fact_id

    at = cache(datetime.fromisoformat)

    @cache
    def rate_between(lower, upper, count):
        return Decimal(count) * 3600 / ((at(upper) - at(lower)) // timedelta(seconds=1))

    def rate(row):
        return rate_between(row["start_at"], row["end_at"], row["post_count"])

    def adjacent(left, right):
        return (left["end_at"] == right["start_at"] and
                at(left["end_at"]) - at(left["start_at"]) == at(right["end_at"]) - at(right["start_at"]))

    def observed_buckets(name):
        return [row for row in observed.get(name, []) if covers_interval(
            intervals, at(row["start_at"]), at(row["end_at"]))]

    series = []
    moves = []
    peaks = []
    stable_rows = []
    stable_pairs = []
    grains = ("fine", "series") if schedule == _WINDOW_SCHEDULES[1] else ("series", "fine")
    for name in grains:
        rows = observed_buckets(name)
        if not rows:
            continue
        rates = [rate(row) for row in rows]
        center = median(rates)
        pairs = [(left, right, abs(rate(right) - rate(left))) for left, right in pairwise(rows)
                 if adjacent(left, right) and left["post_count"] + right["post_count"] >= thresholds.min_posts]
        moves = [(left, right, delta) for left, right, delta in pairs
                 if (rate(right) > rate(left) and rate(right) >= rate(left) * thresholds.rising_ratio)
                 or rate(right) <= rate(left) * thresholds.steady_ratio]
        if pairs and not moves:
            stable_pairs, stable_rows = pairs, rows
        peaks = [row for left, row, right in zip(rows, rows[1:], rows[2:])
                 if adjacent(left, row) and adjacent(row, right)
                 and sum(bucket["post_count"] for bucket in (left, row, right)) >= thresholds.min_posts
                 and center > 0 and rate(row) >= center * Decimal("1.5")
                 and rate(row) > max(rate(left), rate(right))]
        series = rows
        if moves or peaks:
            break
    steady = not moves and not peaks
    if steady:
        if not stable_pairs:
            return context, series
        moves, series = stable_pairs, stable_rows

    day_window = schedule == _WINDOW_SCHEDULES[1]
    late_surge = next((move for move in moves if day_window and move[1] == series[-1]
                       and rate(move[1]) > rate(move[0])
                       and all(rate(move[1]) > rate(peak) for peak in peaks)), None)
    context["shape_status"] = {"state": "available", "completed_bucket_count": len(series)}
    if peaks and (len(peaks) > 1 or late_surge is None):
        strongest = sorted(peaks, key=lambda row: (-rate(row), row["start_at"]))[:2]
        windows = []
        for i, peak in enumerate(strongest):
            lower, upper = peak["start_at"], peak["end_at"]
            peak_id = fact("observed_peak_post_rate" if i == 0 else "secondary_peak_post_rate",
                           rate(peak).quantize(Decimal("0.01")), "posts_per_hour", lower, upper,
                           "observed_local_peak")
            windows.append({"start_at": lower, "end_at": upper, "fact_ids": [peak_id]})
        if len(windows) == 2:
            context["peak_windows"] = sorted(windows, key=lambda row: row["start_at"])
        else:
            context["focus_window"] = windows[0]
    else:
        left, right, _ = late_surge or (moves[-1] if steady else max(
            moves, key=lambda move: (move[2], rate(move[1]) > rate(move[0]), move[1]["end_at"]),
        ))
        first_rise_at = right["start_at"]
        if day_window and not steady and rate(right) > rate(left):
            first = series.index(left)
            last = series.index(right)
            while first > 0 and adjacent(series[first - 1], series[first]) and rate(series[first - 1]) < rate(series[first]):
                first -= 1
            while last + 1 < len(series) and adjacent(series[last], series[last + 1]) and rate(series[last]) < rate(series[last + 1]):
                last += 1
            left, right = series[first], series[last]
            first_rise_at = series[first + 1]["start_at"]
        baseline, current = rate(left), rate(right)
        lower, upper = left["start_at"], right["end_at"]
        delta = current - baseline
        if baseline:
            metric, value, unit = "observed_rate_change_pct", (delta * 100 / baseline), "percent"
        else:
            metric, value, unit = "observed_rate_delta", delta, "posts_per_hour"
        move_id = fact(metric, value.quantize(Decimal("0.01")), unit, lower, upper, "contiguous_observed_rate_change",
                       baseline_value=str(baseline), current_value=str(current),
                       direction="flat" if steady else ("increase" if current > baseline else "decrease"))
        context["focus_window"] = {"start_at": lower, "end_at": upper, "fact_ids": [move_id],
                                   "evidence_start_at": first_rise_at,
                                   "category_start_at": right["start_at"]}

    # Distinct, observed endpoint comparisons can support a direction without
    # inventing a path between the points. Keep their two intervals explicit.
    if coverage["allows_window_direction"] and len(series) >= 3:
        first, last = series[0], series[-1]
        width = datetime.fromisoformat(first["end_at"]) - datetime.fromisoformat(first["start_at"])
        window = schedule.coarse_bucket_count * timedelta(seconds=schedule.coarse_bucket_seconds)
        left, right = rate(first), rate(last)
        third = max(1, len(series) // 3)
        early = median(map(rate, series[:third]))
        late = median(map(rate, series[-third:]))
        if (datetime.fromisoformat(first["start_at"]) <= cutoff - window + width
                and datetime.fromisoformat(last["end_at"]) >= cutoff - width
                and first["post_count"] + last["post_count"] >= thresholds.min_posts
                and ((left < right and early < late) or (left > right and early > late))):
            endpoint_id = fact("observed_endpoint_rate_delta", (right - left).quantize(Decimal("0.01")),
                               "posts_per_hour", last["start_at"], last["end_at"], "compared_observed_endpoints")
            context["facts"][-1]["fact_scope"].update(baseline_start_at=first["start_at"],
                                                       baseline_end_at=first["end_at"])
            context["endpoint_direction_fact_id"] = endpoint_id
    return context, series


def _category_inputs(key, *, bounds, observed_at, coarse_series, verified_intervals=None):
    lower, upper = (datetime.fromisoformat(bounds[name]) for name in ("start_at", "end_at"))
    duration = upper - lower
    before = lower - duration
    if ((verified_intervals is not None and not covers_interval(verified_intervals, before, upper))
            or before < datetime.fromisoformat(coarse_series[0]["start_at"])):
        return None
    schedule = TrendWindowSchedule(2, int(duration.total_seconds()), 2, int(duration.total_seconds()))
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_setting('statement_timeout')")
            previous_timeout = cursor.fetchone()[0]
            cursor.execute("SELECT set_config('statement_timeout', '8000', true)")
        rows = _metadata_series_rows(candidate_keys=[key], window_start=before, as_of=upper,
                                     observed_at=observed_at, schedule=schedule)
        with connection.cursor() as cursor:
            cursor.execute("SELECT set_config('statement_timeout', %s, true)", [previous_timeout])
    series = [
        {"start_at": _iso_utc(start), "end_at": _iso_utc(end),
         "post_count": sum(row["post_count"] for row in coarse_series
                           if _iso_utc(start) <= row["start_at"] and row["end_at"] <= _iso_utc(end))}
        for start, end in ((before, lower), (lower, upper))
    ]
    metadata = {}
    for row in rows:
        family = metadata.setdefault(row["family"], {"coverage_counts": [0, 0], "labels": {}})
        values = (family["coverage_counts"] if row["row_type"] == "coverage"
                  else family["labels"].setdefault(row["label_key"], [0, 0]))
        values[row["bucket_index"]] = row["value"]
    return {"coarse_series": series, "metadata_series": metadata}


def build_hourly_snapshot(window_days, *, as_of, observed_at, thresholds, evidence_policy):
    from monitor.trend_narrative_coverage import brand_window_coverage
    from monitor.views import _live_brand_projection

    start = as_of - timedelta(days=window_days)
    schedule = _WINDOW_SCHEDULES[window_days]
    snapshot = {
        "packet_schema_version": COMPACT_DOSSIER_SCHEMA_VERSION,
        "window_days": window_days,
        "as_of": _iso_utc(as_of),
        "observed_at": _iso_utc(observed_at),
        "baseline_context": {"kind": "within_window", "historic_norm_wording_allowed": False},
        "dossiers": [],
    }
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        cursor.execute("SELECT set_config('statement_timeout', %s, true), statement_timestamp()",
                       [str(SNAPSHOT_STATEMENT_TIMEOUT_MS)])
        if observed_at is None:
            observed_at = cursor.fetchone()[1]
            snapshot["observed_at"] = _iso_utc(observed_at)
        roster = _live_brand_projection(tracked_only=True)
        keys = [row["nickname"] for row in roster]
        coverages = brand_window_coverage(
            keys, facts_as_of=as_of, observed_at=observed_at, window_days=window_days,
            long_window_bps=thresholds.long_window_allowance_bps,
        )
        observations = {}
        batch_size = 21
        for state in ("sufficient", "partial"):
            eligible = iter(key for key in keys if coverages[key]["state"] == state)
            while group := list(islice(eligible, batch_size)):
                coverage_options = {}
                if state == "partial":
                    coverage_options["verified_intervals"] = {
                        key: coverages[key]["covered_intervals"] for key in group
                    }
                observations.update(fetch_finance_observations(
                    group, window_days=window_days, as_of=as_of, observed_at=observed_at,
                    include_fine=True, include_history=False, include_participation=False,
                    timeout_ms=25_000, **coverage_options,
                ))
        partial_series = {}
        for brand in roster:
            key = brand["nickname"]
            name = brand.get("display_name") or key
            coverage = coverages[key]
            observed = observations.get(key, {})
            partial = coverage["state"] == "partial"
            if partial:
                finance, covered_rows = _partial_finance(key, observed, coverage, schedule, as_of, thresholds)
                partial_series[key] = covered_rows
                count = sum(row["post_count"] for row in covered_rows)
            else:
                finance = build_finance_context(
                    key, observed.get("series", []), as_of=as_of, window_days=window_days,
                    bucket_seconds=schedule.coarse_bucket_seconds, selected_coverage=coverage,
                    thresholds=thresholds, participation=observed.get("participation"),
                )
                if not finance.get("peak_windows"):
                    finance["focus_window"] = _focus_window(finance, observed, window_days=window_days)
                count = observed.get("participation", {}).get("post_count", 0)
            reason = coverage.get("reason", "")
            outcome = "data_quality_unavailable"
            persisted = {field: coverage[field] for field in ("missing_microseconds", "expected_microseconds")
                         if field in coverage}
            if partial and persisted:
                persisted["omit_secondary"] = True
            counted = None
            if observed.get("status") == "resource_limited":
                reason = "resource_limited"
            elif observed.get("status") == "available":
                if not partial:
                    outcome = "narrative_eligible" if count else "no_content"
                elif finance["shape_status"]["state"] == "available":
                    outcome = "narrative_eligible"
                elif covered_rows:
                    outcome = "observed_count"
                    counted = max(covered_rows, key=lambda row: (row["post_count"], row["end_at"]))
            scope = {"brand_key": key, "start_at": _iso_utc(start), "end_at": _iso_utc(as_of)}
            snapshot["dossiers"].append({
                "brand_key": key, "display_name_en": brand.get("display_name_en") or name,
                "display_name_zh_cn": brand.get("display_name_zh_cn") or name,
                "outcome": outcome, "outcome_reason": reason,
                "finance_context": finance, "evidence": [],
                "source_row_provenance": {**scope, "candidate_id": key},
                "collection_coverage": persisted,
                **({"observed_count": counted} if counted is not None else {}),
                "comparison_status": {"allowed": False, "selected_coverage": {
                    field: value for field, value in coverage.items() if field != "covered_intervals"
                }},
                "enrichment_coverage": {"total_post_count": count},
                "facts": [{
                    "fact_id": f"f:{key}:volume:post_count", "family": "volume",
                    "metric": "post_count", "label_key": "observed_posts",
                    "source_value": str(count), "unit": "posts",
                    "fact_scope": {**scope, "basis": "selected_window", "denominator": "observed_posts",
                                   "coverage": {"status": "observed_only"}},
                }] if observed.get("status") == "available" and not partial else [],
            })
        aliases = {d["brand_key"]: (d["brand_key"], d["display_name_en"], d["display_name_zh_cn"])
                   for d in snapshot["dossiers"]}
        _attach_peak_evidence(snapshot, as_of=as_of, observed_at=observed_at,
                              policy=evidence_policy, brand_aliases=aliases)
        category_deadline = monotonic() + 45.0
        for dossier in snapshot["dossiers"]:
            if dossier["outcome"] != "narrative_eligible":
                continue
            key = dossier["brand_key"]
            finance = dossier["finance_context"]
            if not finance.get("peak_windows") and not finance.get("focus_window"):
                rows = _fetch_evidence_rows([dossier["source_row_provenance"]], as_of=as_of,
                                            observed_at=observed_at, rank_limit=4)
                pools = _prepare_evidence_pools(rows, policy=evidence_policy)
                selected, _ = select_dossier_evidence(window_days, pools.get(key, []))
                for source in selected[:4]:
                    source["brand_relevance"] = _source_brand_relevance(source, key, aliases)
                    dossier["evidence"].append(source)
            if monotonic() >= category_deadline:
                continue
            peak_facts = {f["fact_id"] for f in finance["facts"]
                          if f["metric"] in {"peak_post_rate", "observed_peak_post_rate"}}
            peaks = finance.get("peak_windows", [])
            if not peaks and finance.get("focus_window"):
                peaks = [finance["focus_window"]]
            for peak in sorted(peaks, key=lambda window: not peak_facts.intersection(window["fact_ids"])):
                category_scope = {**peak, "start_at": peak.get("category_start_at", peak["start_at"])}
                try:
                    detail = _category_inputs(
                        key, bounds=category_scope, observed_at=observed_at,
                        verified_intervals=coverages[key].get("covered_intervals"),
                        coarse_series=(partial_series.get(key) or observations[key].get("fine")
                                       or observations[key]["series"]),
                    )
                except OperationalError as exc:
                    if getattr(exc.__cause__, "sqlstate", None) != "57014":
                        raise
                    continue
                if not detail:
                    continue
                if finance.get("scope") == "observed_intervals":
                    detail["minimum_coverage"] = thresholds.minimum_coverage
                categories = _peak_category_facts(key, finance, detail, peak=category_scope)
                if categories:
                    dossier["facts"].extend(categories)
                    if "omit_secondary" in dossier["collection_coverage"]:
                        dossier["collection_coverage"]["omit_secondary"] = False
                    break
    return snapshot
