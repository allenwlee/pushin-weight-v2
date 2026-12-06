"""Build scoped Finance inputs for the homepage roster."""

from datetime import datetime, timedelta
from decimal import Decimal
from itertools import islice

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
from monitor.trend_narrative_facts import (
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


def _category_inputs(key, *, bounds, observed_at, coarse_series):
    lower, upper = (datetime.fromisoformat(bounds[name]) for name in ("start_at", "end_at"))
    duration = upper - lower
    before = lower - duration
    if before < datetime.fromisoformat(coarse_series[0]["start_at"]):
        return None
    schedule = TrendWindowSchedule(2, int(duration.total_seconds()), 2, int(duration.total_seconds()))
    with transaction.atomic():
        rows = _metadata_series_rows(candidate_keys=[key], window_start=before, as_of=upper,
                                     observed_at=observed_at, schedule=schedule)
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
        cursor.execute("SELECT set_config('statement_timeout', %s, true)",
                       [str(SNAPSHOT_STATEMENT_TIMEOUT_MS)])
        roster = _live_brand_projection(tracked_only=True)
        keys = [row["nickname"] for row in roster]
        coverages = brand_window_coverage(keys, facts_as_of=as_of,
                                          observed_at=observed_at, window_days=window_days)
        eligible = iter(key for key in keys if coverages[key]["state"] == "sufficient")
        observations = {}
        while group := list(islice(eligible, 4)):
            observations.update(fetch_finance_observations(
                group, window_days=window_days, as_of=as_of, observed_at=observed_at, include_fine=True,
            ))
        for brand in roster:
            key = brand["nickname"]
            name = brand.get("display_name") or key
            coverage = coverages[key]
            observed = observations.get(key, {})
            finance = build_finance_context(
                key, observed.get("series", []), as_of=as_of, window_days=window_days,
                bucket_seconds=schedule.coarse_bucket_seconds, selected_coverage=coverage,
                thresholds=thresholds, participation=observed.get("participation"),
            )
            if not finance.get("peak_windows"):
                finance["focus_window"] = _focus_window(finance, observed, window_days=window_days)
            count = observed.get("participation", {}).get("post_count", 0)
            reason = coverage.get("reason", "")
            if observed.get("status") == "resource_limited":
                reason = "resource_limited"
            outcome = "data_quality_unavailable"
            if observed.get("status") == "available":
                outcome = "narrative_eligible" if count else "no_content"
            scope = {"brand_key": key, "start_at": _iso_utc(start), "end_at": _iso_utc(as_of)}
            snapshot["dossiers"].append({
                "brand_key": key, "display_name_en": brand.get("display_name_en") or name,
                "display_name_zh_cn": brand.get("display_name_zh_cn") or name,
                "outcome": outcome, "outcome_reason": reason,
                "finance_context": finance, "evidence": [],
                "source_row_provenance": {**scope, "candidate_id": key},
                "comparison_status": {"allowed": False, "selected_coverage": coverage},
                "enrichment_coverage": {"total_post_count": count},
                "facts": [{
                    "fact_id": f"f:{key}:volume:post_count", "family": "volume",
                    "metric": "post_count", "label_key": "observed_posts",
                    "source_value": str(count), "unit": "posts",
                    "fact_scope": {**scope, "basis": "selected_window", "denominator": "observed_posts",
                                   "coverage": {"status": "observed_only"}},
                }] if observed.get("status") == "available" else [],
            })
        aliases = {d["brand_key"]: (d["brand_key"], d["display_name_en"], d["display_name_zh_cn"])
                   for d in snapshot["dossiers"]}
        _attach_peak_evidence(snapshot, as_of=as_of, observed_at=observed_at,
                              policy=evidence_policy, brand_aliases=aliases)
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
            peak_facts = {f["fact_id"] for f in finance["facts"] if f["metric"] == "peak_post_rate"}
            max_peak = next((p for p in finance.get("peak_windows", [])
                             if peak_facts.intersection(p["fact_ids"])), finance.get("focus_window"))
            if max_peak:
                try:
                    detail = _category_inputs(key, bounds=max_peak, observed_at=observed_at,
                                              coarse_series=(observations[key].get("fine")
                                                             or observations[key]["series"]))
                except OperationalError as exc:
                    if getattr(exc.__cause__, "sqlstate", None) != "57014":
                        raise
                else:
                    if detail:
                        dossier["facts"].extend(_peak_category_facts(key, finance, detail))
    return snapshot
