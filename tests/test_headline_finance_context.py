"""Finance-style descriptions must be based on observed, scoped measurements."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from monitor import trend_narrative_facts as facts

AS_OF = datetime(2026, 9, 24, tzinfo=UTC)


def series(counts, *, hours=1):
    start = AS_OF - timedelta(hours=len(counts) * hours)
    return [{"start_at": (start + timedelta(hours=i * hours)).isoformat(),
             "end_at": (start + timedelta(hours=(i + 1) * hours)).isoformat(),
             "post_count": count} for i, count in enumerate(counts)]


def context(rows, **kwargs):
    return facts.build_finance_context(
        "alpha", rows, as_of=AS_OF, window_days=1, bucket_seconds=3600,
        selected_coverage={"state": "sufficient", "known_backlog_overlap": False},
        thresholds=facts.DEFAULT_TREND_THRESHOLDS, **kwargs,
    )


def values(packet):
    return {row["metric"]: row["source_value"] for row in packet["facts"]}


def test_spike_then_cooling_differs_from_steady_rise_with_same_endpoints():
    spike = context(series([10, 20, 80, 40, 15]))
    rise = context(series([10, 11, 12, 13, 15]))
    s, r = values(spike), values(rise)
    assert Decimal(s["overall_rate_change_pct"]) == Decimal(r["overall_rate_change_pct"]) == 50
    assert Decimal(s["recent_rate_change_pct"]) < 0 < Decimal(r["recent_rate_change_pct"])
    assert Decimal(s["directional_efficiency"]) < Decimal(r["directional_efficiency"]) == 1
    assert Decimal(s["drop_from_peak_pct"]) == Decimal("81.25")
    assert spike["phases"][-1]["kind"] == "cooling"
    assert spike["phases"][-1]["provisional"] is True
    assert len(spike["phases"]) <= 3
    assert spike["historical_status"]["state"] == "unavailable"


def test_flat_zero_incomplete_and_future_buckets_do_not_create_a_decline():
    flat = values(context(series([0, 0, 0])))
    assert "overall_rate_change_pct" not in flat
    assert Decimal(flat["directional_efficiency"]) == 0
    rows = series([20, 20, 20])
    rows[-1]["end_at"] = (AS_OF - timedelta(minutes=30)).isoformat()
    rows[-1]["post_count"] = 2
    rows.append({"start_at": AS_OF.isoformat(), "end_at": (AS_OF + timedelta(hours=1)).isoformat(),
                 "post_count": 0})
    result = values(context(rows))
    assert Decimal(result["recent_rate_change_pct"]) == 0
    assert Decimal(result["drop_from_peak_pct"]) == 0


def test_missing_buckets_are_not_zero_and_counts_use_duration_adjusted_rates():
    rows = series([20, 40, 60])
    rows[1]["end_at"] = rows[2]["end_at"]
    rows.pop()
    packet = values(context(rows))
    assert Decimal(packet["overall_rate_change_pct"]) == 0  # 20/hour vs 40/2 hours
    gappy = series([10, 20, 30])
    gappy.pop(1)
    assert context(gappy)["shape_status"]["reason"] == "noncontiguous_buckets"


def test_matching_history_needs_provenance_and_does_not_treat_seasonality_as_burst():
    history = []
    for week in range(1, 9):
        end = AS_OF - timedelta(weeks=week)
        history.append({"start_at": (end - timedelta(days=1)).isoformat(), "end_at": end.isoformat(),
                        "post_count": 240, "coverage": "1", "regime": "same",
                        "coverage_proven": True, "backlog_overlap": False})
    eligible = facts.matched_history_summary(
        history, as_of=AS_OF, window_days=1, observed_count=240, regime="same"
    )
    assert eligible["state"] == "available" and eligible["sample_size"] == 8
    assert Decimal(eligible["observed_expected_ratio"]) == 1
    for row in history:
        row["coverage_proven"] = False
    rejected = facts.matched_history_summary(
        history, as_of=AS_OF, window_days=1, observed_count=240, regime="same"
    )
    assert rejected["state"] == "unavailable"
    assert "observed_expected_ratio" not in rejected


def test_history_does_not_accept_wrong_regime_future_or_zero_expected():
    end = AS_OF - timedelta(weeks=1)
    row = {"start_at": (end - timedelta(days=1)).isoformat(), "end_at": end.isoformat(),
           "post_count": 0, "coverage": "1", "regime": "other", "coverage_proven": True}
    packet = facts.matched_history_summary(
        [row] * 8, as_of=AS_OF, window_days=1, observed_count=2, regime="same"
    )
    assert packet["state"] == "unavailable" and packet["sample_size"] == 0


@pytest.mark.requires_postgres
@pytest.mark.django_db
def test_observed_breadth_is_exact_across_buckets_and_excludes_later_fetches():
    from core.models import Account, Brand, Post, PostBrand

    brand = Brand.objects.create(nickname="finance_alpha")
    author = Account.objects.create(author_id="finance_author")
    for index in range(5):
        post = Post.objects.create(
            tweet_id=f"finance-{index}", author=author, text="same repeated source",
            created_at=AS_OF - timedelta(hours=2 + index * 3),
        )
        PostBrand.objects.create(post=post, brand=brand)
        Post.objects.filter(pk=post.pk).update(
            fetched_at=AS_OF + timedelta(days=1) if index == 4 else AS_OF - timedelta(hours=1)
        )
    observed = facts.fetch_finance_observations([brand.pk], window_days=1, as_of=AS_OF)[brand.pk]
    assert observed["participation"] == {
        "status": "available", "post_count": 4, "distinct_authors": 1, "deduplicated_sources": 1,
    }
    assert sum(row["post_count"] for row in observed["series"]) == 4
    assert len(observed["history"]) == 8
    assert all(row["coverage_proven"] is False for row in observed["history"])
    assert "same repeated source" not in str(observed)


def test_projected_finance_keeps_permitted_within_window_change_but_not_history_counts():
    from monitor.trend_narrative_packet import project_dossier

    finance = context(series([10, 20, 80, 40, 15]))
    finance["history_intervals"] = [{"post_count": 123456789}]
    projected = project_dossier({
        "brand_key": "alpha", "comparison_status": {"allowed": False}, "finance_context": finance,
    })
    assert "123456789" not in str(projected)
    overall = next(row for row in projected["facts"] if row["metric"] == "overall_rate_change_pct")
    assert Decimal(overall["value"]) == 50
    assert projected["scopes"][overall["scope_ref"]]["basis"] == "completed_bucket_rate_change"
    assert "shape_summary" not in projected


def test_finance_policy_and_material_change_invalidate_demand_identity():
    from monitor.trend_narrative_demand import (
        material_input_fingerprint,
        target_identity,
    )
    from x_monitor.config import HeadlineNarrativeConfig

    config = HeadlineNarrativeConfig()
    first = {"brand_key": "alpha", "finance_context": context(series([10, 20, 80, 40, 15]))}
    second = {"brand_key": "alpha", "finance_context": context(series([10, 11, 12, 13, 15]))}
    assert material_input_fingerprint(first, config=config) != material_input_fingerprint(second, config=config)
    assert "activity-context-v1" in target_identity(config)[0]


def test_repeated_bursts_do_not_get_mislabeled_as_one_continuous_buildup():
    packet = context(series([10, 40, 10, 50, 10]))
    assert packet["phases"][0]["kind"] == "repeated_bursts"
    assert len(packet["phases"]) <= 3
    assert all(row["kind"] not in {"return_to_usual", "sustained_elevated"} for row in packet["phases"])


def test_november_local_peak_is_kept_alongside_the_december_window_maximum():
    counts = [2712, 3666, 7219, 4655, 4980, 3914, 3072, 4904, 4587, 9729]
    rows = series(counts, hours=72)
    packet = facts.build_finance_context(
        "minimax", rows, as_of=AS_OF, window_days=30, bucket_seconds=72 * 3600,
        selected_coverage={"state": "sufficient", "known_backlog_overlap": False},
    )

    earlier, latest = packet["peak_windows"]
    assert earlier["start_at"] == rows[2]["start_at"].replace("+00:00", "Z")
    assert earlier["end_at"] == rows[2]["end_at"].replace("+00:00", "Z")
    assert earlier["fact_ids"] == ["f:minimax:activity:secondary_peak_post_rate"]
    assert latest["start_at"] == rows[-1]["start_at"].replace("+00:00", "Z")
    assert latest["provisional"]


def test_snapshot_requests_sources_from_each_peak(monkeypatch):
    from monitor import trend_narrative_candidates as candidates
    from monitor.trend_narrative_packet import project_dossier

    rows = series([20, 46, 30, 30, 70])
    finance = context(rows)
    dossier = {
        "brand_key": "alpha", "outcome": "narrative_eligible", "evidence": [],
        "finance_context": finance, "evidence_allocation": {},
        "source_row_provenance": {"candidate_id": "alpha:window"},
    }
    requests = []

    def fetch(bounds, **kwargs):
        requests.extend(bounds)
        return []

    def pools(*args, **kwargs):
        return {
            row["candidate_id"]: [{
                "post_id": str(i), "evidence_id": f"e_{i}",
                "excerpt": f"Source from peak {i}", "created_at": row["start_at"],
            }]
            for i, row in enumerate(requests)
        }

    monkeypatch.setattr(candidates, "_fetch_evidence_rows", fetch)
    monkeypatch.setattr(candidates, "_prepare_evidence_pools", pools)
    candidates._attach_peak_evidence(
        {"window_days": 1, "dossiers": [dossier]}, as_of=AS_OF,
        policy=candidates.DEFAULT_EVIDENCE_SELECTION_POLICY, brand_aliases={},
    )

    assert [(r["start_at"], r["end_at"]) for r in requests] == [
        (peak["start_at"], peak["end_at"]) for peak in finance["peak_windows"]
    ]
    projected = project_dossier(dossier)
    assert [peak["evidence_ids"] for peak in projected["finance_context"]["peak_windows"]] == [
        ["e_0"], ["e_1"],
    ]


def test_peak_category_counts_require_coverage_and_choose_a_scoped_change():
    from monitor.trend_narrative_candidates import _peak_category_facts
    from monitor.trend_narrative_packet import project_dossier

    rows = series([20, 46, 30, 30, 70])
    for row in rows:
        for field in ("start_at", "end_at"):
            row[field] = row[field].replace("+00:00", "Z")
    finance = context(rows)
    counts = _peak_category_facts("alpha", finance, {
        "coarse_series": rows,
        "metadata_series": {
            "post_type": {"coverage_counts": [0, 0, 0, 20, 60],
                          "labels": {"releases_updates": [0, 0, 0, 2, 45], "other": [0, 0, 0, 5, 6]}},
            "sentiment": {"coverage_counts": [0, 0, 0, 0, 60], "labels": {"positive": [0, 0, 0, 0, 40]}},
        },
    })
    assert [row["source_value"] for row in counts] == ["2", "45"]
    assert [row["fact_scope"]["coverage"]["covered_post_count"] for row in counts] == [20, 60]
    projected = project_dossier({"brand_key": "alpha", "facts": counts, "finance_context": finance})
    assert "release/update posts rose from 2 to 45" in projected["finance_context"]["category_comparison"]["text_en"]


def test_peak_recap_requires_separate_ordered_sources_dates_and_measured_categories():
    from copy import deepcopy
    from monitor.trend_narrative_generation import HeadlineGenerationError, _validate_peak_recap

    announcement = {"evidence_id": "official", "posted_pt": "Dec 3 at 7:15 AM PST", "handle": "@Alpha"}
    peaks = [
        {"claim_start_en": "Posting peaked Nov 10–13", "fact_ids": ["f1"], "evidence_ids": ["early"]},
        {"claim_start_en": "Volume hit its high Dec 1–4. On Dec 3 at 7:15 AM PST, @Alpha",
         "fact_ids": ["f2"], "evidence_ids": ["official"], "announcement": announcement},
    ]
    dossier = {"finance_context": {"peak_windows": peaks, "category_comparison": {
        "fact_ids": ["before", "after"], "text_en": "Benchmark posts rose from 2 to 8."}}}
    one, two = peaks[0]["claim_start_en"] + " as posts compared image models.", peaks[1]["claim_start_en"] + " announced a model."
    def claim(key, section, text, facts, sources):
        return dict(proposition_id=key, output_section=section, claim_en=text, fact_ids=facts, evidence_ids=sources)
    secondary = dossier["finance_context"]["category_comparison"]["text_en"]
    narrative = {
        "propositions": [claim("a", "headline", one, ["f1"], ["early"]), claim("b", "headline", two, ["f2"], ["official"]),
                         claim("c", "secondary", secondary, ["before", "after"], [])],
        "headline_proposition_ids": ["a", "b"], "secondary_proposition_ids": ["c"],
        "headline_en": one + " " + two, "secondary_en": secondary,
    }
    _validate_peak_recap(narrative, dossier)
    for key, value in (("fact_ids", []), ("evidence_ids", ["official"]), ("claim_en", "Posts discussed models.")):
        broken = deepcopy(narrative)
        broken["propositions"][0][key] = value
        with pytest.raises(HeadlineGenerationError, match="peak_scope_invalid"):
            _validate_peak_recap(broken, dossier)
    for key, value in (("headline_proposition_ids", ["b", "a"]), ("headline_en", "Topic-only headline"),
                       ("secondary_en", "Categories changed.")):
        with pytest.raises(HeadlineGenerationError, match="peak_"):
            _validate_peak_recap({**narrative, key: value}, dossier)


@pytest.mark.requires_postgres
@pytest.mark.django_db
@pytest.mark.parametrize("window_days", (1, 7, 30))
def test_scoped_counts_keep_half_open_buckets_and_brand_coverage(window_days):
    from core.models import Account, Brand, Post, PostBrand

    first = Brand.objects.create(nickname="scope-first")
    second = Brand.objects.create(nickname="scope-second")
    author = Account.objects.create(author_id="scope-author")
    schedule = facts._WINDOW_SCHEDULES[window_days]
    start = AS_OF - timedelta(days=window_days)
    coarse = timedelta(seconds=schedule.coarse_bucket_seconds)
    fine = timedelta(seconds=schedule.fine_bucket_seconds)
    for index, (posted, fetched) in enumerate((
        (start - timedelta(microseconds=1), AS_OF),
        (start, AS_OF),
        (start + fine - timedelta(microseconds=1), AS_OF),
        (start + fine, AS_OF),
        (start + coarse, AS_OF),
        (start + coarse + fine, AS_OF + timedelta(seconds=1)),
        (AS_OF, AS_OF),
    )):
        post = Post.objects.create(tweet_id=f"scope-post-{index}", author=author, created_at=posted)
        Post.objects.filter(pk=post.pk).update(fetched_at=fetched)
        PostBrand.objects.bulk_create([PostBrand(post=post, brand=brand) for brand in (first, second)])

    observed = facts.fetch_finance_observations(
        [first.pk, second.pk], window_days=window_days, as_of=AS_OF, include_fine=True,
        verified_intervals={
            first.pk: ((start, start + coarse),),
            second.pk: ((start + coarse, start + 2 * coarse),),
        },
    )
    assert [row["post_count"] for row in observed[first.pk]["series"]] == [3]
    assert [row["post_count"] for row in observed[second.pk]["series"]] == [1]
    assert [row["post_count"] for row in observed[first.pk]["fine"][:2]] == [2, 1]
    assert [row["post_count"] for row in observed[second.pk]["fine"][:2]] == [1, 0]
    assert all(not item["participation"] for item in observed.values())

    coarse_only = facts.fetch_finance_observations(
        [first.pk, second.pk], window_days=window_days, as_of=AS_OF, include_fine=False,
        verified_intervals={
            first.pk: ((start, start + coarse),),
            second.pk: ((start + coarse, start + 2 * coarse),),
        },
    )
    assert [row["post_count"] for row in coarse_only[first.pk]["series"]] == [3]
    assert [row["post_count"] for row in coarse_only[second.pk]["series"]] == [1]
    assert "fine" not in coarse_only[first.pk]
    assert "fine" not in coarse_only[second.pk]


@pytest.mark.requires_postgres
@pytest.mark.django_db
def test_fetch_finance_observations_supports_no_history_and_validates_timeout():
    from core.models import Account, Brand, Post, PostBrand

    brand = Brand.objects.create(nickname="finance_nohist")
    author = Account.objects.create(author_id="finance_nohist_author")
    post = Post.objects.create(
        tweet_id="finance-nohist-1", author=author, text="signal post",
        created_at=AS_OF - timedelta(hours=1),
    )
    PostBrand.objects.create(post=post, brand=brand)
    Post.objects.filter(pk=post.pk).update(fetched_at=AS_OF - timedelta(minutes=30))

    observed = facts.fetch_finance_observations(
        [brand.pk], window_days=1, as_of=AS_OF, include_fine=True,
        include_history=False, timeout_ms=25_000,
    )[brand.pk]
    assert observed["status"] == "available"
    assert observed["history"] == []
    assert sum(row["post_count"] for row in observed["series"]) == 1
    assert sum(row["post_count"] for row in observed["fine"]) == 1
    assert observed["participation"]["post_count"] == 1

    with pytest.raises(ValueError, match="invalid_statement_timeout"):
        facts.fetch_finance_observations([brand.pk], window_days=1, as_of=AS_OF, timeout_ms=500)
    with pytest.raises(ValueError, match="invalid_statement_timeout"):
        facts.fetch_finance_observations([brand.pk], window_days=1, as_of=AS_OF, timeout_ms=True)


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("window_days", (1, 7, 30))
def test_fetch_finance_observations_mv_fast_path_matches_raw_posts(window_days):
    from core.models import Account, Brand, Post, PostBrand
    from monitor.home_count_summary import refresh_home_counts

    as_of = datetime(2026, 12, 8, 6, 0, tzinfo=UTC)
    observed = as_of + timedelta(minutes=10)
    start = as_of - timedelta(days=window_days)
    brand = Brand.objects.create(nickname=f"mv_fin_{window_days}")
    author = Account.objects.create(author_id=f"mv_fin_author_{window_days}")

    # Mix historical closed-day posts (baked into MV), live-tail posts (today),
    # and one post fetched AFTER observed_at (must be excluded in both paths).
    timestamps = [
        (start + timedelta(minutes=5), as_of),
        (start + timedelta(hours=3, minutes=20), as_of),
        (as_of - timedelta(hours=7, minutes=10), as_of),  # previous day
        (as_of - timedelta(hours=2, minutes=5), as_of),   # today's live tail
        (as_of - timedelta(minutes=10), as_of),           # today's live tail
        (start + timedelta(hours=1), observed + timedelta(minutes=5)),  # future fetch
    ]
    for idx, (posted, fetched) in enumerate(timestamps):
        post = Post.objects.create(
            tweet_id=f"mvfin-{window_days}-{idx}", author=author, text="signal", created_at=posted
        )
        Post.objects.filter(pk=post.pk).update(fetched_at=fetched)
        PostBrand.objects.create(post=post, brand=brand)

    raw_full = facts.fetch_finance_observations(
        [brand.pk], window_days=window_days, as_of=as_of, observed_at=observed,
        include_fine=True, include_history=False, include_participation=False,
    )[brand.pk]
    partial_intervals = {brand.pk: ((start, as_of - timedelta(hours=3)),)}
    raw_partial = facts.fetch_finance_observations(
        [brand.pk], window_days=window_days, as_of=as_of, observed_at=observed,
        include_fine=True, include_history=False, include_participation=False,
        verified_intervals=partial_intervals,
    )[brand.pk]

    refresh_home_counts()

    mv_full = facts.fetch_finance_observations(
        [brand.pk], window_days=window_days, as_of=as_of, observed_at=observed,
        include_fine=True, include_history=False, include_participation=False,
    )[brand.pk]
    mv_partial = facts.fetch_finance_observations(
        [brand.pk], window_days=window_days, as_of=as_of, observed_at=observed,
        include_fine=True, include_history=False, include_participation=False,
        verified_intervals=partial_intervals,
    )[brand.pk]

    assert mv_full == raw_full
    assert mv_partial == raw_partial
    assert mv_full["participation"] == {"status": "count_only", "post_count": 5}
    ctx = facts.build_finance_context(
        brand.pk, mv_full["series"], as_of=as_of, window_days=window_days,
        bucket_seconds=facts._WINDOW_SCHEDULES[window_days].coarse_bucket_seconds,
        selected_coverage={"state": "sufficient", "known_backlog_overlap": False},
        participation=mv_full["participation"],
    )
    assert all(f["metric"] not in {"distinct_authors", "deduplicated_sources"} for f in ctx["facts"])
