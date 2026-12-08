import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from core.models import (
    TrendNarrativeRun,
    TrendNarrativeVisibleRun,
    TrendNarrativeWorkSlot,
)
from monitor import trend_narrative_tasks as tasks
from monitor.trend_narrative_constants import HOURLY_WORKFLOW
from monitor.trend_narrative_lifecycle import activate_trend_narrative_run
from monitor.trend_narrative_tasks import reconcile_hourly_finance_summary


@pytest.mark.requires_postgres
@pytest.mark.django_db
def test_hourly_reconciliation_owns_four_windows_with_one_frozen_cutoff(monkeypatch):
    from monitor import trend_narrative_coverage

    slot = datetime(2026, 12, 3, 16, tzinfo=UTC)
    observed_at = slot + timedelta(minutes=10)
    cutoff = slot - timedelta(minutes=5)
    tasks_enqueued = []
    reads = []
    monkeypatch.setenv("X_MONITOR_HOURLY_FINANCE_SUMMARY", "true")
    monkeypatch.setattr(tasks, "_load_config", lambda: SimpleNamespace(
        provider_calls_active=True, lease_seconds=120,
    ))

    def receipt(at):
        reads.append(at)
        return cutoff

    def enqueue(kind, **values):
        tasks_enqueued.append((kind, values))

    monkeypatch.setattr(trend_narrative_coverage, "latest_trend_facts_cutoff", receipt)
    assert reconcile_hourly_finance_summary(slot, now=observed_at, enqueue=enqueue)["scheduled"] == 4
    assert reconcile_hourly_finance_summary(slot, now=observed_at, enqueue=enqueue)["scheduled"] == 0
    assert reads == [observed_at, observed_at]
    assert [data["window_days"] for _, data in tasks_enqueued] == [1, 7, 30, 365]
    assert {data["facts_as_of"] for _, data in tasks_enqueued} == {cutoff.isoformat()}
    assert len({data["source_cycle_id"] for _, data in tasks_enqueued}) == 1
    assert TrendNarrativeWorkSlot.objects.count() == 4
    assert reconcile_hourly_finance_summary(slot, now=slot + timedelta(hours=1), enqueue=enqueue)["status"] == "expired"


@pytest.mark.requires_postgres
@pytest.mark.django_db
def test_equal_cutoff_publication_can_advance_by_hour_but_never_go_back():
    cutoff = datetime(2026, 12, 3, 16, tzinfo=UTC)
    runs = []
    for hour in (0, 1, 2):
        runs.append(TrendNarrativeRun.objects.create(
            window_days=7, source_cycle_id=f"fixture-hour:{hour}", workflow_key=HOURLY_WORKFLOW,
            interval=cutoff + timedelta(hours=hour), facts_as_of=cutoff,
            packet_schema_version=3, snapshot={},
        ))
    assert activate_trend_narrative_run(runs[0].pk, now=cutoff)
    assert activate_trend_narrative_run(runs[2].pk, now=cutoff + timedelta(hours=2))
    assert not activate_trend_narrative_run(runs[1].pk, now=cutoff + timedelta(hours=3))
    assert TrendNarrativeVisibleRun.objects.get(window_days=7).run_id == runs[2].pk


def test_hourly_cron_enqueues_without_running_provider(monkeypatch):
    from io import StringIO

    from django.core.management import call_command

    from monitor.management.commands import enqueue_finance_trend_summary as command

    slot = datetime(2026, 12, 3, 16, tzinfo=UTC)
    queued = []
    monkeypatch.setenv("X_MONITOR_HOURLY_FINANCE_SUMMARY", "true")
    monkeypatch.setattr(command.timezone, "now", lambda: slot + timedelta(minutes=10))
    monkeypatch.setattr(command, "_load_config", lambda: SimpleNamespace(enqueue_active=True))

    def enqueue(**kwargs):
        queued.append(kwargs)
        return SimpleNamespace(id="fixture")

    monkeypatch.setattr(command.refresh_hourly_finance_trend_summary, "apply_async", enqueue)
    call_command("enqueue_finance_trend_summary", stdout=StringIO())
    assert queued == [{"kwargs": {"slot": slot.isoformat()}, "queue": "trend-narratives", "expires": 3000}]


def test_24_hour_focus_uses_an_observed_multi_bucket_rise():
    from monitor.trend_narrative_hourly_snapshot import _focus_window

    end = datetime(2026, 12, 3, 16, tzinfo=UTC)
    start = end - timedelta(hours=2)
    counts = [4, 5, 7, 6, 6, 8, 19, 24]
    rows = [{
        "start_at": (start + timedelta(minutes=15 * i)).isoformat(),
        "end_at": (start + timedelta(minutes=15 * (i + 1))).isoformat(),
        "post_count": count,
    } for i, count in enumerate(counts)]
    peak = {
        "fact_id": "activity:peak", "metric": "peak_post_rate",
        "fact_scope": {"start_at": start.isoformat(), "end_at": end.isoformat()},
    }
    finance = {"shape_status": {"state": "available"}, "facts": [peak]}
    focus = _focus_window(finance, {"fine": rows}, window_days=1)
    assert focus["start_at"] == rows[5]["start_at"]
    assert focus["end_at"] == rows[7]["end_at"]
    assert finance["facts"][-1]["source_value"] == "96"


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
def test_short_annual_history_does_not_read_posts_or_admit_writes(monkeypatch):
    from monitor import trend_narrative_coverage, trend_narrative_hourly_snapshot, views

    cutoff = datetime(2026, 12, 3, 16, tzinfo=UTC)
    keys = [f"brand-{i}" for i in range(21)]
    monkeypatch.setattr(views, "_live_brand_projection", lambda **kwargs: [{"nickname": key} for key in keys])
    monkeypatch.setattr(trend_narrative_coverage, "brand_window_coverage", lambda keys, **kwargs: {
        key: {"state": "insufficient", "reason": "insufficient_history"} for key in keys
    })

    def unexpected(*args, **kwargs):
        pytest.fail("annual coverage must be checked before reading posts")

    monkeypatch.setattr(trend_narrative_hourly_snapshot, "fetch_finance_observations", unexpected)
    monkeypatch.setattr(trend_narrative_hourly_snapshot, "_fetch_evidence_rows", unexpected)
    before_snapshot = datetime.now(UTC)
    snapshot = trend_narrative_hourly_snapshot.build_hourly_snapshot(
        365, as_of=cutoff, observed_at=None,
        thresholds=tasks.TrendFactThresholds(), evidence_policy=tasks.EvidenceSelectionPolicy(),
    )
    assert before_snapshot <= datetime.fromisoformat(snapshot["observed_at"]) <= datetime.now(UTC)
    assert [d["brand_key"] for d in snapshot["dossiers"]] == keys
    assert {d["outcome"] for d in snapshot["dossiers"]} == {"data_quality_unavailable"}
    assert tasks.build_editor_batches(snapshot) == []


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("partial", [False, True])
def test_hourly_snapshot_uses_receipt_cutoff_and_reserves_editor_before_rank(monkeypatch, partial):
    from core.models import Brand, Post, PostBrand, TrendNarrativeProviderCall
    from monitor import trend_narrative_coverage, views
    from monitor.trend_narrative_generation import PerBrandProviderResponse

    slot = datetime(2026, 12, 3, 16, tzinfo=UTC)
    observed_at = slot + timedelta(minutes=20)
    cutoff = slot - timedelta(minutes=5)
    brand = Brand.objects.create(nickname="trend-test-brand", display_name_en="Trend Test Brand")
    arrivals = [
        Post(tweet_id="within-cutoff", text="Trend Test Brand has local inference",
             created_at=cutoff - timedelta(minutes=1)),
        Post(tweet_id="too-late", text="Trend Test Brand later backfill",
             created_at=cutoff - timedelta(minutes=2)),
    ]
    Post.objects.bulk_create(arrivals)
    PostBrand.objects.bulk_create([PostBrand(post=p, brand=brand) for p in arrivals])
    Post.objects.filter(pk=arrivals[0].pk).update(fetched_at=observed_at)
    Post.objects.filter(pk=arrivals[1].pk).update(fetched_at=observed_at + timedelta(minutes=1))
    coverage = {"state": "sufficient", "reason": "covered"}
    if partial:
        # Two complete consecutive three-hour buckets are observed. The
        # unfinished translation and unobserved half of the day are irrelevant.
        more = [Post(tweet_id=f"partial-{hours}-{index}", text=f"Trend Test Brand reports feature {index}",
                     created_at=cutoff - timedelta(hours=hours, minutes=index + 1))
                for hours, size in ((4, 12), (1, 28)) for index in range(size)]
        Post.objects.bulk_create(more)
        PostBrand.objects.bulk_create([PostBrand(post=post, brand=brand) for post in more])
        Post.objects.filter(pk__in=[post.pk for post in more]).update(fetched_at=observed_at)
        expected = 24 * 60 * 60 * 1_000_000
        coverage = {"state": "partial", "reason": "partial_coverage",
                    "covered_intervals": ((cutoff - timedelta(hours=12), cutoff),),
                    "missing_microseconds": expected // 2, "expected_microseconds": expected,
                    "allows_window_direction": False}
    monkeypatch.setattr(views, "_live_brand_projection", lambda **kwargs: [{"nickname": brand.pk}])
    monkeypatch.setattr(trend_narrative_coverage, "brand_window_coverage", lambda keys, **kwargs: {
        key: coverage for key in keys
    })
    monkeypatch.setenv("X_MONITOR_HOURLY_FINANCE_SUMMARY", "true")
    config = tasks._load_config().model_copy(update={
        "provider_calls_enabled": True, "activation_state": "owner_override",
    })
    monkeypatch.setattr(tasks, "_load_config", lambda: config)
    monkeypatch.setenv("ORIGINAL_CONTENT_STORAGE", "shared")
    monkeypatch.setattr(tasks.timezone, "now", lambda: observed_at)
    queued = []

    def enqueue(kind, **data):
        queued.append((kind, data))

    monkeypatch.setattr(tasks, "_enqueue_per_brand_stage", enqueue)

    def execute(request, config, *, telemetry_context):
        stage = telemetry_context["stage"]
        body = request["messages"][0]["content"]
        envelope = json.loads(body.split("request_envelope=", 1)[1]
                              if stage == "editor" else body.split("\n", 1)[1])
        result = {field: envelope[field] for field in ("packet_hash", "batch_key")}
        result[f"{stage}_response_schema_version"] = 3
        if stage == "editor":
            d = envelope["analysis_packet"]["dossiers"][0]
            focus = d["finance_context"]["focus_window"]
            headline = f"{focus['claim_start_en']}." if partial else f"Posting rose during {focus['period_pt']}."
            detail = "The comparison used adjacent periods." if partial else "One post was collected in the selected window."
            narrative = {"brand_key": brand.pk, "narrative_kind": "content_shift", "confidence": "medium",
                         "headline_proposition_ids": ["h"], "secondary_proposition_ids": ["s"],
                         "events": [], "propositions": []}
            for key, section, copy, ref in (("h", "headline", headline, focus["fact_ids"][0]),
                                             ("s", "secondary", detail, d["facts"][0]["fact_id"])):
                fact = next(row for row in d["facts"] if row["fact_id"] == ref)
                for locale in ("en", "zh_cn", "ja"):
                    narrative[f"{section}_{locale}"] = copy
                narrative["propositions"].append({
                    "proposition_id": key, "output_section": section, "claim_type": "quantity",
                    "claim_en": copy, "claim_zh_cn": copy, "claim_ja": copy,
                    "fact_ids": [ref], "evidence_ids": focus["evidence_ids"][:1] if key == "h" else [],
                    "measurements": [{field: fact[field] for field in ("fact_id", "value", "unit", "scope_ref")}],
                })
            result["brands"] = [narrative]
        else:
            result["decisions"] = [
                {"brand_key": brand.pk, "decision": "approve", "hold_code": None,
                 "narrative": envelope["review_bundles"][0]["draft"]},
            ]
        return PerBrandProviderResponse(raw_text=json.dumps(result), input_tokens=100,
                                       output_tokens=100, latency_ms=1)

    monkeypatch.setattr(tasks, "execute_per_brand_provider_request", execute)
    run = tasks.initialize_per_brand_snapshot(
        source_cycle_id=f"hourly-finance:{int(slot.timestamp())}", window_days=1, facts_as_of=cutoff,
        now=observed_at, enqueue=enqueue,
    )
    assert run.workflow_key == HOURLY_WORKFLOW
    assert run.interval == slot
    assert run.facts_as_of == cutoff
    assert run.brand_manifest == [brand.pk]
    dossier = run.snapshot["dossiers"][0]
    assert dossier["enrichment_coverage"]["total_post_count"] == (41 if partial else 1)
    if partial:
        assert dossier["finance_context"]["scope"] == "observed_intervals"
        assert dossier["collection_coverage"]["omit_secondary"] is True
    else:
        assert {source["post_id"] for source in dossier["evidence"]} == {arrivals[0].pk}
    assert arrivals[1].pk not in {source["post_id"] for source in dossier["evidence"]}
    call = TrendNarrativeProviderCall.objects.get(run=run)
    assert call.stage == "editor" and call.state == "reserved"
    assert call.request_packet["envelope"]["analysis_packet"]["finance_summary"]
    assert [kind for kind, _ in queued] == ["stage"]
    while queued:
        kind, data = queued.pop(0)
        if kind == "stage":
            assert tasks.execute_per_brand_stage(**data, now=observed_at)["status"] == "completed"
        else:
            assert kind == "finalize"
            assert tasks.finalize_per_brand_run(**data, now=observed_at)
    assert TrendNarrativeVisibleRun.objects.get(window_days=1).run_id == run.pk
    assert run.brand_narratives.get().status == "approved"
    assert list(run.provider_calls.order_by("pk").values_list("stage", flat=True)) == ["editor", "critic"]
    outcome = run.brand_narratives.get()
    if partial:
        assert outcome.provenance["collection_coverage"]["missing_microseconds"] == expected // 2
        assert outcome.localized_texts.filter(sources__isnull=False).exists()
    else:
        assert outcome.localized_texts.filter(sources__post=arrivals[0]).exists()

    # With the same data cutoff and no newly observed or enriched source, the next
    # hour saves another outcome without spending a second provider call.
    next_slot = slot + timedelta(hours=1)
    later = next_slot + timedelta(minutes=10)
    Post.objects.filter(pk=arrivals[1].pk).update(fetched_at=later + timedelta(minutes=1))
    later_run = tasks.initialize_per_brand_snapshot(
        source_cycle_id=f"hourly-finance:{int(next_slot.timestamp())}", window_days=1,
        facts_as_of=cutoff, now=later, enqueue=enqueue,
    )
    assert not later_run.provider_calls.exists()
    assert later_run.brand_narratives.get().provenance["reused_from_content_id"] == outcome.pk
    assert [kind for kind, _ in queued] == ["finalize"]
    assert later_run.brand_narratives.get().localized_texts.filter(sources__isnull=False).exists()


def test_partial_curve_keeps_two_observed_peaks_without_measuring_across_gap():
    from monitor.trend_narrative_facts import _WINDOW_SCHEDULES
    from monitor.trend_narrative_hourly_snapshot import _partial_finance

    cutoff = datetime(2026, 12, 4, tzinfo=UTC)
    start = cutoff - timedelta(days=30)
    series = []
    for i, count in enumerate([12, 65, 14, 600, 15, 110, 19, 15, 12, 25]):
        lower = start + timedelta(days=3 * i)
        series.append({"start_at": lower.isoformat(),
                       "end_at": (lower + timedelta(days=3)).isoformat(),
                       "post_count": count})
    coverage = {"covered_intervals": ((start, start + timedelta(days=9)),
                                      (start + timedelta(days=12), cutoff)),
                "allows_window_direction": False}
    finance, rows = _partial_finance('minimax', {"series": series}, coverage,
                                    _WINDOW_SCHEDULES[30], cutoff, tasks.TrendFactThresholds())
    assert sum(row["post_count"] for row in rows) == sum(row["post_count"] for row in series) - 600
    assert [peak["start_at"] for peak in finance["peak_windows"]] == [series[1]["start_at"], series[5]["start_at"]]
    assert all(f["metric"] not in {"peak_post_rate", "overall_rate_change_pct"} for f in finance["facts"])
    assert all(f["fact_scope"]["end_at"] <= series[3]["start_at"] or
               f["fact_scope"]["start_at"] >= series[3]["end_at"] for f in finance["facts"])


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
def test_partial_count_and_over_half_outcomes_are_saved_without_model_work(monkeypatch):
    from core.models import Brand, Post, PostBrand
    from monitor import trend_narrative_coverage, trend_narrative_hourly_snapshot, views

    cutoff = datetime(2026, 12, 4, tzinfo=UTC)
    expected = 24 * 60 * 60 * 1_000_000
    keys = ['covered-half', 'missing-majority']
    monkeypatch.setattr(views, '_live_brand_projection', lambda **kwargs: [{'nickname': key} for key in keys])
    monkeypatch.setattr(trend_narrative_coverage, 'brand_window_coverage', lambda keys, **kwargs: {
        'covered-half': {'state': 'partial', 'reason': 'partial_coverage', 'allows_window_direction': False,
                         'covered_intervals': ((cutoff - timedelta(hours=12), cutoff),),
                         'expected_microseconds': expected, 'missing_microseconds': expected // 2},
        'missing-majority': {'state': 'insufficient', 'reason': 'mostly_missing', 'covered_intervals': (),
                             'expected_microseconds': expected, 'missing_microseconds': expected // 2 + 1},
    })
    for key in keys:
        brand = Brand.objects.create(nickname=key)
        for ordinal, hours in enumerate((1, 19)):
            post = Post.objects.create(tweet_id=f'{key}-{ordinal}', text='Observed post',
                                       created_at=cutoff - timedelta(hours=hours, minutes=5))
            Post.objects.filter(pk=post.pk).update(fetched_at=cutoff)
            PostBrand.objects.create(brand=brand, post=post)
    snapshot = trend_narrative_hourly_snapshot.build_hourly_snapshot(
        1, as_of=cutoff, observed_at=cutoff, thresholds=tasks.TrendFactThresholds(),
        evidence_policy=tasks.EvidenceSelectionPolicy(),
    )
    assert tasks.build_editor_batches(snapshot) == []
    run = TrendNarrativeRun.objects.create(window_days=1, source_cycle_id='coverage-fallbacks',
        workflow_key=HOURLY_WORKFLOW, facts_as_of=cutoff, packet_schema_version=3, snapshot=snapshot)
    tasks._prepare_nonwriter_outcomes(run, now=cutoff)
    counted = run.brand_narratives.get(brand_key_snapshot='covered-half')
    mostly_missing = run.brand_narratives.get(brand_key_snapshot='missing-majority')
    assert counted.provenance['observed_count']['post_count'] == 1
    assert counted.provenance['collection_coverage']['missing_microseconds'] == expected // 2
    assert mostly_missing.error_code == 'mostly_missing'
    assert 'observed_count' not in mostly_missing.provenance
    assert not run.provider_calls.exists()


def test_partial_day_prefers_late_quarter_hour_move_to_older_coarse_shape():
    from monitor.trend_narrative_facts import _WINDOW_SCHEDULES
    from monitor.trend_narrative_hourly_snapshot import _partial_finance

    cutoff = datetime(2026, 12, 4, tzinfo=UTC)
    start = cutoff - timedelta(days=1)

    def bucket(lower, seconds, count):
        return {"start_at": lower.isoformat(), "end_at": (lower + timedelta(seconds=seconds)).isoformat(),
                "post_count": count}

    coarse = [bucket(start, 10800, 20), bucket(start + timedelta(hours=3), 10800, 60)]
    late = cutoff - timedelta(minutes=30)
    fine = [bucket(late, 900, 0), bucket(late + timedelta(minutes=15), 900, 35)]
    coverage = {"covered_intervals": ((start, start + timedelta(hours=6)), (late, cutoff)),
                "allows_window_direction": False}
    finance, _ = _partial_finance('minimax', {"series": coarse, "fine": fine}, coverage,
                                    _WINDOW_SCHEDULES[1], cutoff, tasks.TrendFactThresholds())
    assert finance["focus_window"]["start_at"] == late.isoformat()
    assert finance["focus_window"]["evidence_start_at"] == fine[-1]["start_at"]
    assert finance["facts"][0]["metric"] == "observed_rate_delta"
    assert finance["facts"][0]["source_value"] == "140.00"


def test_partial_late_surge_keeps_earlier_quarters_in_the_same_climb():
    from monitor.trend_narrative_facts import _WINDOW_SCHEDULES
    from monitor.trend_narrative_hourly_snapshot import _partial_finance

    cutoff = datetime(2026, 12, 4, tzinfo=UTC)
    start = cutoff - timedelta(hours=3)
    counts = [2, 25, 4, 5, 3, 8, 2, 4, 8, 16, 30, 50]
    fine = []
    for index, count in enumerate(counts):
        lower = start + timedelta(minutes=15 * index)
        fine.append({"start_at": lower.isoformat(), "end_at": (lower + timedelta(minutes=15)).isoformat(),
                     "post_count": count})
    coverage = {"covered_intervals": ((start, cutoff),), "allows_window_direction": False}
    finance, _ = _partial_finance('minimax', {"fine": fine}, coverage,
                                    _WINDOW_SCHEDULES[1], cutoff, tasks.TrendFactThresholds())
    focus = finance["focus_window"]
    assert focus["start_at"] == fine[6]["start_at"]
    assert focus["evidence_start_at"] == fine[7]["start_at"]
    assert focus["category_start_at"] == fine[-1]["start_at"]
    assert focus["end_at"] == cutoff.isoformat()


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
def test_hourly_deadline_suspend_preserves_mostly_missing_and_promotes_next_slot(monkeypatch):
    from core.models import Brand, BrandTrendNarrative
    from monitor import trend_narrative_coverage

    slot = datetime(2026, 12, 7, 11, tzinfo=UTC)
    next_slot = slot + timedelta(hours=1)
    cutoff = slot - timedelta(minutes=45)
    next_cutoff = next_slot - timedelta(minutes=15)
    expected = 24 * 60 * 60 * 1_000_000

    for key in ("missing-brand", "counted-brand", "done-brand", "pending-brand"):
        Brand.objects.create(nickname=key, display_name_en=key)

    snapshot = {
        "packet_schema_version": 3,
        "window_days": 1,
        "dossiers": [
            {
                "brand_key": "missing-brand",
                "display_name_en": "Missing Brand",
                "display_name_zh_cn": "Missing Brand",
                "outcome": "data_quality_unavailable",
                "outcome_reason": "mostly_missing",
                "evidence": [],
                "collection_coverage": {
                    "missing_microseconds": expected // 2 + 1,
                    "expected_microseconds": expected,
                    "omit_secondary": True,
                },
            },
            {
                "brand_key": "counted-brand",
                "display_name_en": "Counted Brand",
                "display_name_zh_cn": "Counted Brand",
                "outcome": "observed_count",
                "evidence": [],
                "collection_coverage": {
                    "missing_microseconds": expected // 2,
                    "expected_microseconds": expected,
                    "omit_secondary": True,
                },
                "observed_count": {
                    "post_count": 3,
                    "start_at": (cutoff - timedelta(hours=6)).isoformat(),
                    "end_at": cutoff.isoformat(),
                },
            },
            {
                "brand_key": "done-brand",
                "display_name_en": "Done Brand",
                "display_name_zh_cn": "Done Brand",
                "outcome": "narrative_eligible",
                "evidence": [],
            },
            {
                "brand_key": "pending-brand",
                "display_name_en": "Pending Brand",
                "display_name_zh_cn": "Pending Brand",
                "outcome": "narrative_eligible",
                "evidence": [],
            },
        ],
    }
    run = TrendNarrativeRun.objects.create(
        window_days=1,
        source_cycle_id=f"hourly-finance:{int(slot.timestamp())}",
        workflow_key=HOURLY_WORKFLOW,
        interval=slot,
        facts_as_of=cutoff,
        packet_schema_version=3,
        snapshot=snapshot,
        brand_manifest=["missing-brand", "counted-brand", "done-brand", "pending-brand"],
        internal_order=["missing-brand", "counted-brand", "done-brand", "pending-brand"],
        status=TrendNarrativeRun.Status.PREPARING,
    )
    tasks._prepare_nonwriter_outcomes(run, now=slot + timedelta(minutes=39))
    tasks._prepare_outcome(
        run,
        snapshot["dossiers"][2],
        status=BrandTrendNarrative.Status.HELD,
        now=slot + timedelta(minutes=52),
        error_code="output_contract_invalid",
    )
    TrendNarrativeWorkSlot.objects.create(
        window_days=1,
        active_source_cycle_id=run.source_cycle_id,
        active_facts_as_of=cutoff,
        active_run=run,
    )

    monkeypatch.setenv("X_MONITOR_HOURLY_FINANCE_SUMMARY", "true")
    config = tasks._load_config().model_copy(
        update={"provider_calls_enabled": True, "activation_state": "owner_override"}
    )
    monkeypatch.setattr(tasks, "_load_config", lambda: config)
    monkeypatch.setattr(trend_narrative_coverage, "latest_trend_facts_cutoff", lambda at: next_cutoff)

    queued = []
    res = reconcile_hourly_finance_summary(
        next_slot,
        now=next_slot + timedelta(minutes=10),
        enqueue=lambda kind, **kw: queued.append((kind, kw)),
    )
    assert res["status"] == "reconciled"
    run.refresh_from_db()
    assert run.status == TrendNarrativeRun.Status.TERMINAL
    outcomes = {row.brand_key_snapshot: row for row in run.brand_narratives.all()}
    assert outcomes["missing-brand"].error_code == "mostly_missing"
    assert outcomes["counted-brand"].error_code == "observed_count"
    assert outcomes["done-brand"].error_code == "output_contract_invalid"
    assert outcomes["pending-brand"].error_code == "hourly_deadline"
    assert ("finalize", {"run_id": run.pk}) in queued
    # Also all 3 other windows were scheduled in the same reconcile call.
    snapshot_windows = [kw["window_days"] for kind, kw in queued if kind == "snapshot"]
    assert snapshot_windows == [7, 30, 365]

    promoted = []
    assert tasks.finalize_per_brand_run(
        run.pk,
        now=next_slot + timedelta(minutes=10),
        enqueue=lambda kind, **kw: promoted.append((kind, kw)),
    )
    slot_row = TrendNarrativeWorkSlot.objects.get(window_days=1)
    assert slot_row.active_run_id is None
    assert slot_row.active_source_cycle_id == f"hourly-finance:{int(next_slot.timestamp())}"
    assert [kind for kind, _ in promoted] == ["snapshot"]


@pytest.mark.requires_postgres
@pytest.mark.django_db
def test_hourly_reconciliation_isolates_window_failure_from_other_windows(monkeypatch):
    from monitor import trend_narrative_coverage

    slot = datetime(2026, 12, 8, 2, tzinfo=UTC)
    observed_at = slot + timedelta(minutes=10)
    cutoff = slot - timedelta(minutes=15)
    monkeypatch.setenv("X_MONITOR_HOURLY_FINANCE_SUMMARY", "true")
    monkeypatch.setattr(
        tasks, "_load_config", lambda: SimpleNamespace(provider_calls_active=True, lease_seconds=120)
    )
    monkeypatch.setattr(trend_narrative_coverage, "latest_trend_facts_cutoff", lambda at: cutoff)
    original = tasks._coalesce_window_envelope

    def flaky(*, window_days, **kwargs):
        if window_days == 1:
            raise RuntimeError("boom on window 1")
        return original(window_days=window_days, **kwargs)

    monkeypatch.setattr(tasks, "_coalesce_window_envelope", flaky)
    queued = []
    res = reconcile_hourly_finance_summary(
        slot, now=observed_at, enqueue=lambda kind, **kw: queued.append((kind, kw))
    )
    assert res["scheduled"] == 3
    assert [kw["window_days"] for _, kw in queued] == [7, 30, 365]
    assert len(res["errors"]) == 1 and res["errors"][0]["window_days"] == 1


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
def test_run_hourly_finance_summary_publishes_without_celery_and_deduplicates_replays(monkeypatch):
    from io import StringIO

    from django.core.management import call_command

    from core.models import Brand, Post, PostBrand
    from monitor import trend_narrative_coverage, views
    from monitor.trend_narrative_generation import PerBrandProviderResponse

    slot = datetime(2026, 12, 8, 3, tzinfo=UTC)
    observed_at = slot + timedelta(minutes=10)
    cutoff = slot - timedelta(minutes=15)
    brand = Brand.objects.create(nickname="cron-brand", display_name_en="Cron Brand")
    post = Post.objects.create(
        tweet_id="cron-direct-1",
        text="Cron Brand ships a clean update.",
        created_at=cutoff - timedelta(minutes=5),
    )
    Post.objects.filter(pk=post.pk).update(fetched_at=observed_at)
    PostBrand.objects.create(post=post, brand=brand)

    monkeypatch.setattr(views, "_live_brand_projection", lambda **kwargs: [{"nickname": brand.pk}])
    monkeypatch.setattr(trend_narrative_coverage, "latest_trend_facts_cutoff", lambda at: cutoff)
    monkeypatch.setattr(
        trend_narrative_coverage,
        "brand_window_coverage",
        lambda keys, **kwargs: {
            key: (
                {"state": "sufficient", "reason": "covered"}
                if kwargs.get("window_days") == 1
                else {"state": "insufficient", "reason": "mostly_missing",
                      "expected_microseconds": 100, "missing_microseconds": 100}
            )
            for key in keys
        },
    )
    monkeypatch.setenv("X_MONITOR_HOURLY_FINANCE_SUMMARY", "true")
    monkeypatch.setenv("ORIGINAL_CONTENT_STORAGE", "shared")
    config = tasks._load_config().model_copy(
        update={
            "enqueue_enabled": True,
            "provider_calls_enabled": True,
            "activation_state": "owner_override",
        }
    )
    monkeypatch.setattr(tasks, "_load_config", lambda: config)
    monkeypatch.setattr(tasks, "_enqueue_per_brand_stage", lambda *a, **kw: pytest.fail("Celery must not be used"))

    provider_calls = []

    def execute(request, cfg, *, telemetry_context):
        provider_calls.append(telemetry_context["stage"])
        stage = telemetry_context["stage"]
        body = request["messages"][0]["content"]
        envelope = json.loads(
            body.split("request_envelope=", 1)[1] if stage == "editor" else body.split("\n", 1)[1]
        )
        result = {field: envelope[field] for field in ("packet_hash", "batch_key")}
        result[f"{stage}_response_schema_version"] = 3
        if stage == "editor":
            d = envelope["analysis_packet"]["dossiers"][0]
            focus = d["finance_context"]["focus_window"]
            headline = f"Posting rose during {focus['period_pt']}."
            detail = "One post was collected in the selected window."
            narrative = {
                "brand_key": brand.pk, "narrative_kind": "content_shift", "confidence": "medium",
                "headline_proposition_ids": ["h"], "secondary_proposition_ids": ["s"],
                "events": [], "propositions": [],
            }
            for key, section, copy, ref in (
                ("h", "headline", headline, focus["fact_ids"][0]),
                ("s", "secondary", detail, d["facts"][0]["fact_id"]),
            ):
                fact = next(row for row in d["facts"] if row["fact_id"] == ref)
                for locale in ("en", "zh_cn", "ja"):
                    narrative[f"{section}_{locale}"] = copy
                narrative["propositions"].append({
                    "proposition_id": key, "output_section": section, "claim_type": "quantity",
                    "claim_en": copy, "claim_zh_cn": copy, "claim_ja": copy,
                    "fact_ids": [ref], "evidence_ids": focus["evidence_ids"][:1] if key == "h" else [],
                    "measurements": [{field: fact[field] for field in ("fact_id", "value", "unit", "scope_ref")}],
                })
            result["brands"] = [narrative]
        else:
            result["decisions"] = [{
                "brand_key": brand.pk, "decision": "approve", "hold_code": None,
                "narrative": envelope["review_bundles"][0]["draft"],
            }]
        return PerBrandProviderResponse(
            raw_text=json.dumps(result), input_tokens=100, output_tokens=100, latency_ms=1
        )

    monkeypatch.setattr(tasks, "execute_per_brand_provider_request", execute)
    from monitor.management.commands import run_finance_trend_summary as cmd_mod

    monkeypatch.setattr(cmd_mod.timezone, "now", lambda: observed_at)
    monkeypatch.setattr(cmd_mod, "_load_config", lambda: config)
    out = StringIO()
    call_command("run_finance_trend_summary", stdout=out)
    payload = json.loads(out.getvalue())
    assert payload["status"] == "reconciled"
    assert payload["errors"] == []
    assert payload["finalized"] == 4
    assert provider_calls == ["editor", "critic"]
    assert TrendNarrativeVisibleRun.objects.count() == 4
    visible_1d = TrendNarrativeVisibleRun.objects.get(window_days=1)
    assert visible_1d.run.brand_narratives.get().status == "approved"

    # Duplicate / delayed dispatch for the exact same slot sends zero extra provider calls.
    out2 = StringIO()
    call_command("run_finance_trend_summary", stdout=out2)
    payload2 = json.loads(out2.getvalue())
    assert payload2["errors"] == []
    assert provider_calls == ["editor", "critic"]
