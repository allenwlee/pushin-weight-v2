from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from core.models import Brand, Product

pytestmark = [pytest.mark.requires_postgres, pytest.mark.django_db]


def test_caller_supplied_anchor_is_not_a_reviewed_release():
    from core.chart_engine import ChartRequest, ReleaseAnchor, validate_request

    brand = Brand.objects.create(nickname="chart-lab")
    product = Product.objects.create(brand=brand, display_name="Model A")
    start = datetime(2026, 8, 1, tzinfo=UTC)
    request = ChartRequest(
        target=ReleaseAnchor(
            product_key=product.product_key, date=start.date(), source="caller"
        ),
        start=start,
        end=start + timedelta(days=1),
        cutoff=start + timedelta(days=2),
    )

    resolved = validate_request(request)

    assert resolved.target.product.pk == product.pk
    assert resolved.target.anchor_source == "caller"
    assert resolved.target.reviewed is False


def test_invalid_window_is_rejected_before_database_access():
    from core.chart_engine import ChartRequest, ReleaseAnchor, validate_request

    start = datetime(2026, 8, 1, tzinfo=UTC)
    request = ChartRequest(
        target=ReleaseAnchor(product_key="missing", date=start.date(), source="caller"),
        start=start,
        end=start,
        cutoff=start + timedelta(days=1),
    )

    with pytest.raises(ValueError, match="window"):
        validate_request(request)


def test_rejected_release_claim_cannot_be_presented_as_reviewed():
    from django.db import transaction
    from django.utils import timezone

    from core.chart_engine import ChartRequest, ReleaseAnchor, validate_request
    from core.event_dossiers import ClaimDecision, ProductReleaseInput, complete_review
    from tests.test_event_dossiers import claim, dossier

    product = Product.objects.create(display_name="Model B")
    event = dossier("chart-rejected-claim")
    evidence = claim(
        event,
        key="chart-rejected",
        effective_precision="day",
        effective_date=date(2026, 8, 1),
    )
    with transaction.atomic():
        review = complete_review(
            event.pk,
            expected_current_review_id=None,
            display_title="Model B",
            review_state="provisional",
            evidence_cutoff_at=timezone.now(),
            method_version="test-v1",
            actor="test",
            reason="review",
            claims=[ClaimDecision(evidence.pk, "rejected", "not a release")],
            product_release=ProductReleaseInput(
                observed_name="Model B", product_key=product.product_key
            ),
        )
    start = datetime(2026, 8, 1, tzinfo=UTC)
    request = ChartRequest(
        target=ReleaseAnchor(
            product.product_key, start.date(), "review", review.pk, evidence.pk
        ),
        start=start,
        end=start + timedelta(days=1),
        cutoff=start + timedelta(days=2),
    )

    with pytest.raises(ValueError, match="claim"):
        validate_request(request)


def test_accepted_release_claim_resolves_its_existing_review():
    from django.db import transaction
    from django.utils import timezone

    from core.chart_engine import ChartRequest, ReleaseAnchor, validate_request
    from core.event_dossiers import (
        ClaimDecision,
        ProductReleaseInput,
        add_claim,
        complete_review,
    )
    from tests.test_event_dossiers import claim, dossier

    product = Product.objects.create(display_name="Model C")
    event = dossier("chart-accepted-claim")
    anchor_date = date(2026, 8, 1)
    evidence = claim(
        event,
        key="chart-accepted",
        effective_precision="day",
        effective_date=anchor_date,
    )
    unrelated = add_claim(
        evidence.event_dossier_source_id,
        claim_kind="release_context",
        scope_key="context",
        assertion_text="Context",
        source_excerpt="Context",
        extraction_version="test-v1",
        effective_precision="day",
        effective_date=anchor_date,
    )
    with transaction.atomic():
        review = complete_review(
            event.pk,
            expected_current_review_id=None,
            display_title="Model C",
            review_state="provisional",
            evidence_cutoff_at=timezone.now(),
            method_version="test-v1",
            actor="test",
            reason="review",
            claims=[
                ClaimDecision(evidence.pk, "accepted", "source evidence"),
                ClaimDecision(unrelated.pk, "accepted", "context"),
            ],
            product_release=ProductReleaseInput(
                observed_name="Model C", product_key=product.product_key
            ),
        )
    start = datetime(2026, 8, 1, tzinfo=UTC)
    request = ChartRequest(
        target=ReleaseAnchor(
            product.product_key, anchor_date, "review", review.pk, evidence.pk
        ),
        start=start,
        end=start + timedelta(days=1),
        cutoff=timezone.now(),
    )

    result = validate_request(request)

    assert result.target.reviewed is True
    assert result.target.claim_id == evidence.pk

    historical_request = ChartRequest(
        target=request.target,
        start=request.start,
        end=request.end,
        cutoff=datetime(2026, 8, 3, tzinfo=UTC),
    )
    with pytest.raises(ValueError, match="cutoff"):
        validate_request(historical_request)

    from dataclasses import replace

    with pytest.raises(ValueError, match="claim"):
        validate_request(
            replace(request, target=replace(request.target, claim_id=unrelated.pk))
        )


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"start": datetime(2026, 8, 1)}, "timezone"),  # noqa: DTZ001
        ({"start": datetime(2026, 8, 1, tzinfo=timezone(timedelta(hours=9)))}, "UTC"),
        ({"history_mode": "guessed"}, "history mode"),
        ({"end": datetime(2028, 8, 1, tzinfo=UTC)}, "window"),
        ({"classifications": (("invented", "anything"),)}, "classification"),
        ({"classifications": (("sentiment", "invented"),)}, "classification"),
        ({"comparison_start": datetime(2026, 8, 1, tzinfo=UTC)}, "comparison"),
    ],
)
def test_invalid_request_shapes_are_rejected(override, message):
    from core.chart_engine import ChartRequest, ReleaseAnchor, validate_request

    start = datetime(2026, 8, 1, tzinfo=UTC)
    values = {
        "target": ReleaseAnchor("missing", start.date(), "caller"),
        "start": start,
        "end": start + timedelta(days=1),
        "cutoff": start + timedelta(days=2),
    }
    values.update(override)
    with pytest.raises(ValueError, match=message):
        validate_request(ChartRequest(**values))


def test_reviewed_metric_mapping_is_resolved_for_the_selected_product():
    from core.benchmark_metric_identity import configure_collection
    from core.chart_engine import (
        ChartRequest,
        MetricSelection,
        ReleaseAnchor,
        validate_request,
    )
    from tests.test_benchmark_download_db_identity import setup_spec

    product, spec = setup_spec()
    contract = configure_collection(spec)
    mapping = contract.mappings.get(source_id="hf")
    start = datetime(2026, 8, 1, tzinfo=UTC)
    request = ChartRequest(
        target=ReleaseAnchor(product.product_key, start.date(), "caller"),
        start=start,
        end=start + timedelta(days=1),
        cutoff=start + timedelta(days=2),
        metrics=(
            MetricSelection(product.product_key, contract.pk, mapping.pk, "downloads"),
        ),
    )

    result = validate_request(request)

    assert result.metrics[0].mapping.pk == mapping.pk
    assert result.metrics[0].unavailable_reason is None

    other = Product.objects.create(display_name="Different product")
    mismatch = ChartRequest(
        target=ReleaseAnchor(other.product_key, start.date(), "caller"),
        start=request.start,
        end=request.end,
        cutoff=request.cutoff,
        metrics=request.metrics,
    )
    assert (
        validate_request(mismatch).metrics[0].unavailable_reason
        == "mapping_product_mismatch"
    )

    reviewer = mapping.reviewed_by
    mapping.reviewed_by = ""
    mapping.save(update_fields=["reviewed_by"])
    assert (
        validate_request(request).metrics[0].unavailable_reason == "mapping_unreviewed"
    )
    mapping.reviewed_by = reviewer
    mapping.save(update_fields=["reviewed_by"])

    source = mapping.source
    source.metadata["use_policy"]["internal_analysis"] = {"status": "prohibited"}
    source.save(update_fields=["metadata"])
    assert (
        validate_request(request).metrics[0].unavailable_reason
        == "source_use_not_permitted"
    )


def test_omitting_metric_selection_discovers_reviewed_product_metrics():
    from core.benchmark_metric_identity import configure_collection
    from core.chart_engine import ChartRequest, ReleaseAnchor, validate_request
    from tests.test_benchmark_download_db_identity import setup_spec

    product, spec = setup_spec()
    contract = configure_collection(spec)
    start = datetime(2026, 8, 1, tzinfo=UTC)
    request = ChartRequest(
        target=ReleaseAnchor(product.product_key, start.date(), "caller"),
        start=start,
        end=start + timedelta(days=1),
        cutoff=start + timedelta(days=2),
    )

    metrics = validate_request(request).metrics

    assert {item.selection.metric_key for item in metrics} == {
        "downloads",
        "downloads_all_time",
    }
    assert all(item.mapping.contract_id == contract.pk for item in metrics)


def test_comparing_two_releases_of_same_product_keeps_both_roles():
    from core.benchmark_metric_identity import configure_collection
    from core.chart_engine import ChartRequest, ReleaseAnchor, validate_request
    from tests.test_benchmark_download_db_identity import setup_spec

    product, spec = setup_spec()
    configure_collection(spec)
    start = datetime(2026, 8, 1, tzinfo=UTC)
    prior = start - timedelta(days=30)
    request = ChartRequest(
        target=ReleaseAnchor(product.product_key, start.date(), "caller"),
        start=start,
        end=start + timedelta(days=7),
        cutoff=start + timedelta(days=8),
        comparison=ReleaseAnchor(product.product_key, prior.date(), "caller"),
        comparison_start=prior,
        comparison_end=prior + timedelta(days=7),
    )
    roles = [metric.selection.release for metric in validate_request(request).metrics]
    assert roles.count("target") == roles.count("comparison") == 2


def test_brand_discussion_uses_exact_half_open_window_without_saving_snapshots():
    from django.utils import timezone

    from core.chart_engine import (
        ChartRequest,
        ReleaseAnchor,
        brand_discussion,
        validate_request,
    )
    from core.models import DiscussionWindowSnapshot, Post, PostBrand

    brand = Brand.objects.create(nickname="chart-bounds")
    product = Product.objects.create(brand=brand, display_name="Model D")
    start = datetime(2026, 8, 1, tzinfo=UTC)
    for minute in (0, 5, 15, 20):
        post = Post.objects.create(
            tweet_id=f"chart-bound-{minute}",
            created_at=start + timedelta(minutes=minute),
        )
        PostBrand.objects.create(post=post, brand=brand)
    request = ChartRequest(
        target=ReleaseAnchor(product.product_key, start.date(), "caller"),
        start=start + timedelta(minutes=5),
        end=start + timedelta(minutes=20),
        cutoff=timezone.now(),
        history_mode="hindsight",
    )
    before = DiscussionWindowSnapshot.objects.count()

    result = brand_discussion(validate_request(request))

    assert result["scope"] == "brand_discussion"
    assert result["post_count"] == 2
    assert result["classification"]["unclassified"] == 2
    assert DiscussionWindowSnapshot.objects.count() == before


def test_multiple_classification_filters_count_a_post_once():
    from django.utils import timezone

    from core.chart_engine import (
        ChartRequest,
        ReleaseAnchor,
        brand_discussion,
        validate_request,
    )
    from core.models import Post, PostBrand, PostBrandSignal
    from tests.test_classification_readers import current_state, seed_keys

    seed_keys()
    brand = Brand.objects.create(nickname="chart-filter")
    product = Product.objects.create(brand=brand, display_name="Model E")
    start = datetime(2026, 8, 1, tzinfo=UTC)
    post = Post.objects.create(tweet_id="chart-filtered", created_at=start)
    PostBrand.objects.create(post=post, brand=brand)
    current_state(post, brand, outcome="classified", sentiment_id="positive")
    PostBrandSignal.objects.create(
        post=post, brand=brand, post_type_id="other", sentiment_id="positive"
    )
    request = ChartRequest(
        target=ReleaseAnchor(product.product_key, start.date(), "caller"),
        start=start,
        end=start + timedelta(days=1),
        cutoff=timezone.now(),
        history_mode="hindsight",
        classifications=(("post_type", "other"), ("sentiment", "positive")),
    )

    result = brand_discussion(validate_request(request))

    assert result["post_count"] == 1
    assert result["classification"]["classified"] == 1


def test_strict_past_brand_membership_does_not_claim_reconstructible_history():
    from core.chart_engine import (
        ChartRequest,
        ReleaseAnchor,
        brand_discussion,
        validate_request,
    )

    brand = Brand.objects.create(nickname="chart-history")
    product = Product.objects.create(brand=brand, display_name="Model F")
    start = datetime(2026, 8, 1, tzinfo=UTC)
    request = ChartRequest(
        target=ReleaseAnchor(product.product_key, start.date(), "caller"),
        start=start,
        end=start + timedelta(days=1),
        cutoff=start + timedelta(days=2),
    )

    result = brand_discussion(validate_request(request))

    assert result["status"] == "historical_membership_unavailable"
    assert result["post_count"] is None


def test_hindsight_cannot_include_posts_published_after_cutoff():
    from core.chart_engine import (
        ChartRequest,
        ReleaseAnchor,
        brand_discussion,
        validate_request,
    )
    from core.models import Post, PostBrand

    brand = Brand.objects.create(nickname="chart-cutoff")
    product = Product.objects.create(brand=brand, display_name="Model G")
    start = datetime(2026, 8, 1, tzinfo=UTC)
    for day in (0, 2):
        post = Post.objects.create(
            tweet_id=f"chart-cutoff-{day}", created_at=start + timedelta(days=day)
        )
        PostBrand.objects.create(post=post, brand=brand)
    request = ChartRequest(
        target=ReleaseAnchor(product.product_key, start.date(), "caller"),
        start=start,
        end=start + timedelta(days=4),
        cutoff=start + timedelta(days=1),
        history_mode="hindsight",
    )

    result = brand_discussion(validate_request(request))

    assert result["post_count"] == 1
    assert list(result["daily"]) == ["2026-08-01"]


def test_source_metric_preserves_historical_values_and_labels_hindsight():
    from core.benchmark_metric_series import metric_points
    from core.chart_engine import (
        ChartRequest,
        MetricSelection,
        ReleaseAnchor,
        metric_series,
        validate_request,
    )
    from tests.test_benchmark_release_response import response_contract, seed

    contract = response_contract()
    seed(contract)
    mapping = contract.mappings.get(source_id="hf")
    product_key = mapping.subject.product_id
    start = datetime(2026, 9, 10, tzinfo=UTC)
    request = ChartRequest(
        target=ReleaseAnchor(product_key, start.date(), "caller"),
        start=start,
        end=datetime(2026, 9, 20, tzinfo=UTC),
        cutoff=datetime(2026, 9, 21, tzinfo=UTC),
        history_mode="hindsight",
        metrics=(MetricSelection(product_key, contract.pk, mapping.pk, "downloads"),),
    )

    result = metric_series(validate_request(request), 0)

    assert result["source"] == "hf"
    assert result["history_mode"] == "hindsight"
    assert any(point["value"] is not None for point in result["points"])
    assert all(point["date"] < "2026-09-20" for point in result["points"])
    points = {point["date"]: point for point in result["points"]}
    assert points["2026-09-18"]["net_change"] == "-20"
    assert points["2026-09-19"]["coverage"] == "missing"
    assert points["2026-09-19"]["net_change"] is None
    line = contract.methodology["comparisons"]["response"]["lines"][1]
    expected, _, _ = metric_points(contract, line, sorted(points))
    assert {p["date"]: p["value"] for p in result["points"]} == {
        p["date"]: p["raw_value"] for p in expected
    }


def test_single_brand_reads_real_mapped_metrics_without_writing():
    from core.chart_engine import ChartRequest, ReleaseAnchor, build_single_brand_chart
    from core.models import MetricValue
    from tests.test_benchmark_release_response import response_contract, seed

    contract = response_contract()
    seed(contract)
    mapping = contract.mappings.get(source_id="hf")
    before = MetricValue.objects.count()
    request = ChartRequest(
        target=ReleaseAnchor(mapping.subject.product_id, date(2026, 9, 10), "fixture"),
        start=datetime(2026, 9, 10, tzinfo=UTC),
        end=datetime(2026, 9, 20, tzinfo=UTC),
        cutoff=datetime(2026, 9, 21, tzinfo=UTC),
        history_mode="hindsight",
    )
    result = build_single_brand_chart(request, start_day=0, end_day=10)
    hf = next(line for line in result["lines"] if line["key"] == "hf:downloads")
    assert hf["status"] == "available"
    assert hf["observed_dates"] > 0
    assert (
        next(point for point in hf["points"] if point["date"] == "2026-09-19")["raw"]
        is None
    )
    assert MetricValue.objects.count() == before


def test_partial_opencode_day_is_not_reported_as_complete():
    from core.benchmark_metric_store import persist_source
    from core.chart_engine import (
        ChartRequest,
        MetricSelection,
        ReleaseAnchor,
        metric_series,
        validate_request,
    )
    from tests.test_benchmark_opencode import configured, endpoint, read

    contract = configured()
    persist_source(contract, "opencode", "f" * 64, read(endpoint()))
    mapping = contract.mappings.get(source_id="opencode")
    product_key = mapping.subject.product_id
    start = datetime(2026, 10, 6, tzinfo=UTC)
    request = ChartRequest(
        target=ReleaseAnchor(product_key, start.date(), "caller"),
        start=start,
        end=datetime(2026, 10, 8, tzinfo=UTC),
        cutoff=datetime(2026, 10, 9, tzinfo=UTC),
        history_mode="hindsight",
        metrics=(MetricSelection(product_key, contract.pk, mapping.pk, "tokens"),),
    )

    points = {
        point["date"]: point
        for point in metric_series(validate_request(request), 0)["points"]
    }

    assert points["2026-10-06"]["value"] == "9007199254740993123"
    assert points["2026-10-07"]["value"] is None
    assert points["2026-10-07"]["coverage"] == "partial_source"


def test_opencode_uses_source_revision_order_not_import_order():
    from core.benchmark_metric_store import persist_source
    from core.chart_engine import (
        ChartRequest,
        MetricSelection,
        ReleaseAnchor,
        metric_series,
        validate_request,
    )
    from tests.test_benchmark_opencode import configured, endpoint, read

    contract = configured()
    for key, tokens, stamp in [
        ("4", 40, "12:00:00"),
        ("5", 40, "12:30:00"),
        ("6", 10, "12:15:00"),
    ]:
        persist_source(
            contract,
            "opencode",
            key * 64,
            read(endpoint(tokens=tokens, updated=f"2026-10-07T{stamp}Z")),
        )
    mapping = contract.mappings.get(source_id="opencode")
    product_key = mapping.subject.product_id
    start = datetime(2026, 10, 6, tzinfo=UTC)
    request = ChartRequest(
        target=ReleaseAnchor(product_key, start.date(), "caller"),
        start=start,
        end=datetime(2026, 10, 8, tzinfo=UTC),
        cutoff=datetime(2026, 10, 9, tzinfo=UTC),
        history_mode="hindsight",
        metrics=(MetricSelection(product_key, contract.pk, mapping.pk, "tokens"),),
    )

    points = {
        point["date"]: point
        for point in metric_series(validate_request(request), 0)["points"]
    }

    assert points["2026-10-06"]["value"] == "40"


def test_openrouter_does_not_replace_newer_source_revision_with_later_import():
    from core.benchmark_metric_store import persist_source
    from core.chart_engine import (
        ChartRequest,
        MetricSelection,
        ReleaseAnchor,
        metric_series,
        validate_request,
    )
    from tests.test_benchmark_download_persistence import provider_contract

    contract = provider_contract("openrouter", ["total_tokens"])
    for key, tokens, as_of in [
        ("1", "40", "2026-10-07T12:00:00Z"),
        ("2", "10", "2026-10-06T12:00:00Z"),
    ]:
        persist_source(
            contract,
            "openrouter",
            key * 64,
            {
                "status": "ok",
                "meta": {"version": "v1"},
                "as_of": as_of,
                "rows": [
                    {
                        "date": "2026-10-05",
                        "model_permaslug": "lab/model",
                        "total_tokens": tokens,
                    }
                ],
            },
        )
    mapping = contract.mappings.get(source_id="openrouter")
    product_key = mapping.subject.product_id
    start = datetime(2026, 10, 5, tzinfo=UTC)
    request = ChartRequest(
        target=ReleaseAnchor(product_key, start.date(), "caller"),
        start=start,
        end=start + timedelta(days=1),
        cutoff=start + timedelta(days=5),
        history_mode="hindsight",
        metrics=(
            MetricSelection(product_key, contract.pk, mapping.pk, "total_tokens"),
        ),
    )

    assert metric_series(validate_request(request), 0)["points"][0]["value"] == "40"


@pytest.mark.parametrize(
    ("source", "key", "day", "expected"),
    [
        ("openrouter", "total_tokens", "2026-09-18", "40"),
        ("arena", "rating", "2026-09-18", 1390.0),
    ],
)
def test_supported_provider_series_keep_their_own_units_and_values(
    source, key, day, expected
):
    from core.chart_engine import (
        ChartRequest,
        MetricSelection,
        ReleaseAnchor,
        metric_series,
        validate_request,
    )
    from tests.test_benchmark_release_response import response_contract, seed

    contract = response_contract()
    seed(contract)
    mapping = contract.mappings.get(source_id=source)
    product_key = mapping.subject.product_id
    start = datetime(2026, 9, 10, tzinfo=UTC)
    request = ChartRequest(
        target=ReleaseAnchor(product_key, start.date(), "caller"),
        start=start,
        end=datetime(2026, 9, 20, tzinfo=UTC),
        cutoff=datetime(2026, 9, 21, tzinfo=UTC),
        history_mode="hindsight",
        metrics=(MetricSelection(product_key, contract.pk, mapping.pk, key),),
    )

    result = metric_series(validate_request(request), 0)
    point = next(point for point in result["points"] if point["date"] == day)

    assert point["value"] == expected
    assert point["unit"]


def test_github_product_repository_metric_is_not_confused_with_account_metrics():
    from core.chart_engine import (
        ChartRequest,
        MetricSelection,
        ReleaseAnchor,
        metric_series,
        validate_request,
    )
    from core.models import DataSource, TimeZone
    from core.source_metric_projection import configure_source_statistics
    from tests.test_benchmark_use_policy import decision
    from tests.test_source_metric_projection import configured, evidence, project

    TimeZone.objects.get_or_create(pk="UTC")
    _, raw, product, spec = configured("github", product_type="model-llm", mapped=True)
    source = DataSource.objects.get(pk="github")
    source.metadata["use_policy"]["internal_analysis"] = decision()
    source.save(update_fields=["metadata"])
    contract = configure_source_statistics(spec)
    project(contract, "github", [evidence("github", raw)])
    mapping = contract.mappings.get(source_id="github", subject__subject_kind="product")
    start = datetime(2026, 10, 12, tzinfo=UTC)
    request = ChartRequest(
        target=ReleaseAnchor(product.product_key, start.date(), "caller"),
        start=start,
        end=start + timedelta(days=1),
        cutoff=start + timedelta(days=2),
        history_mode="hindsight",
        metrics=(
            MetricSelection(product.product_key, contract.pk, mapping.pk, "stars"),
        ),
    )

    result = metric_series(validate_request(request), 0)

    assert result["points"][0]["value"] == "3"
    assert result["points"][0]["unit"] == "stars"


def test_internal_chart_returns_same_values_and_svg_without_writes(tmp_path):
    from core.chart_engine import ChartRequest, ReleaseAnchor, build_chart
    from core.models import Post, PostBrand

    brand = Brand.objects.create(nickname="chart-end-to-end")
    product = Product.objects.create(brand=brand, display_name="Chart model")
    start = datetime(2026, 8, 1, tzinfo=UTC)
    for day in range(8):
        post = Post.objects.create(
            tweet_id=f"chart-output-{day}",
            created_at=start + timedelta(days=day, hours=1),
        )
        PostBrand.objects.create(post=post, brand=brand)
    request = ChartRequest(
        target=ReleaseAnchor(product.product_key, start.date(), "test"),
        start=start,
        end=start + timedelta(days=8),
        cutoff=start + timedelta(days=9),
        history_mode="hindsight",
    )
    before = Post.objects.count()
    result = build_chart(request, start_day=0, end_day=7)
    assert result["discussion"]["target"]["post_count"] == 8
    assert result["lines"][0]["points"][0]["value"] == 0
    assert "Chart model (target, 2026-08-01) brand discussion" in result["svg"]
    (tmp_path / "chart.svg").write_text(result["svg"])
    assert Post.objects.count() == before


def test_internal_forecast_requires_permission_and_produces_separate_dotted_line(
    monkeypatch,
):
    from types import SimpleNamespace
    from uuid import uuid4

    import core.benchmark_forecast_inputs as forecast_reader
    import core.chart_engine as engine

    target_id, prior_id = uuid4(), uuid4()
    target_product = SimpleNamespace(product_key=target_id, display_name="New")
    prior_product = SimpleNamespace(product_key=prior_id, display_name="Old")
    target_date, prior_date = date(2026, 9, 10), date(2026, 8, 1)
    target = engine.ResolvedRelease(target_product, target_date, "test", False)
    prior = engine.ResolvedRelease(prior_product, prior_date, "test", False)
    start = datetime(2026, 9, 10, tzinfo=UTC)
    request = engine.ChartRequest(
        target=engine.ReleaseAnchor(target_id, target_date, "test"),
        start=start,
        end=start + timedelta(days=10),
        cutoff=start + timedelta(days=3),
        comparison=engine.ReleaseAnchor(prior_id, prior_date, "test"),
        comparison_start=datetime(2026, 8, 1, tzinfo=UTC),
        comparison_end=datetime(2026, 8, 11, tzinfo=UTC),
        history_mode="hindsight",
        comparable_collection_accounting=True,
    )
    mapping = SimpleNamespace(
        pk=uuid4(),
        source_id="openrouter",
        contract=SimpleNamespace(
            source_configuration={
                "openrouter": {"definitions": [{"metric_key": "total_tokens"}]}
            }
        ),
    )
    metrics = tuple(
        engine.ResolvedMetric(
            engine.MetricSelection(pid, uuid4(), uuid4(), "total_tokens", role), mapping
        )
        for pid, role in ((target_id, "target"), (prior_id, "comparison"))
    )
    resolved = engine.ResolvedRequest(request, target, prior, metrics)
    monkeypatch.setattr(engine, "validate_request", lambda _: resolved)
    monkeypatch.setattr(engine, "enforce_use", lambda *args: None)
    monkeypatch.setattr(forecast_reader, "forecast_inputs", lambda *args, **kwargs: {})
    monkeypatch.setattr(
        engine,
        "brand_discussion",
        lambda _, comparison=False: {
            "status": "stored_only",
            "daily": {
                (prior_date if comparison else target_date).isoformat(): 10,
                **{
                    (
                        (prior_date if comparison else target_date) + timedelta(days=i)
                    ).isoformat(): 10
                    for i in range(1, 10)
                },
            },
            "warning": "Coverage may be incomplete",
        },
    )
    monkeypatch.setattr(
        engine,
        "metric_series",
        lambda _, i: {
            "points": [
                {
                    "date": (
                        (target_date if i == 0 else prior_date) + timedelta(days=d)
                    ).isoformat(),
                    "value": "20",
                }
                for d in range(10)
            ]
        },
    )
    result = engine.build_chart(request, end_day=9)
    assert result["preview"][0]["ratio"] == 1
    assert result["preview"][0]["calibration_dates"]["comparison"] == [
        "2026-08-01",
        "2026-08-02",
        "2026-08-03",
    ]
    assert "inflate" in result["svg"]
    assert any(line.get("forecast") for line in result["lines"])
    assert "stroke-dasharray" in result["svg"]

    def deny(*args, **kwargs):
        raise engine.UseNotPermitted("forecast not approved")

    monkeypatch.setattr(engine, "enforce_use", deny)
    denied = engine.build_chart(request, end_day=9)
    assert denied["preview"][0]["status"] == "unavailable"
    assert not any(line.get("forecast") for line in denied["lines"])

    monkeypatch.setattr(engine, "enforce_use", lambda *args: None)
    monkeypatch.setattr(forecast_reader, "forecast_inputs", deny)
    denied_dataset = engine.build_chart(request, end_day=9)
    assert denied_dataset["preview"][0]["status"] == "unavailable"

    from dataclasses import replace

    monkeypatch.setattr(forecast_reader, "forecast_inputs", lambda *args, **kwargs: {})
    incompatible_mapping = SimpleNamespace(
        pk=uuid4(),
        source_id="openrouter",
        contract=SimpleNamespace(
            source_configuration={
                "openrouter": {
                    "definitions": [{"metric_key": "total_tokens", "unit": "different"}]
                }
            }
        ),
    )
    incompatible = replace(
        resolved,
        metrics=(metrics[0], replace(metrics[1], mapping=incompatible_mapping)),
    )
    monkeypatch.setattr(engine, "validate_request", lambda _: incompatible)
    assert not any(
        line.get("forecast") for line in engine.build_chart(request, end_day=9)["lines"]
    )


def test_stored_release_pair_drives_numbers_and_forecast_without_writes(tmp_path):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from core.chart_engine import (
        ChartRequest,
        MetricSelection,
        ReleaseAnchor,
        build_chart,
    )
    from core.models import Post
    from tests.test_benchmark_release_response import response_contract, seed

    contract = response_contract()
    seed(contract, missing_hf_days=())
    mapping = contract.mappings.get(source_id="hf")
    product = mapping.subject.product
    target = datetime(2026, 9, 15, tzinfo=UTC)
    prior = datetime(2026, 9, 10, tzinfo=UTC)
    request = ChartRequest(
        target=ReleaseAnchor(product.product_key, target.date(), "fixture"),
        start=target,
        end=target + timedelta(days=3),
        cutoff=target + timedelta(days=3),
        comparison=ReleaseAnchor(product.product_key, prior.date(), "fixture"),
        comparison_start=prior,
        comparison_end=prior + timedelta(days=9),
        metrics=tuple(
            MetricSelection(
                product.product_key, contract.pk, mapping.pk, "downloads", role
            )
            for role in ("target", "comparison")
        ),
        history_mode="hindsight",
        comparable_collection_accounting=True,
    )
    before = Post.objects.count()
    with CaptureQueriesContext(connection) as queries:
        result = build_chart(request, start_day=0, end_day=8)
    assert result["discussion"]["target"]["post_count"] == 30
    assert result["preview"][0]["status"] == "available"
    assert result["preview"][0]["ratio"] == 1
    assert result["preview"][0]["points"][3]["value"] == 10
    assert any(line.get("forecast") for line in result["lines"])
    cropped = build_chart(request, start_day=0, end_day=5)
    assert cropped["preview"] == result["preview"]
    assert "None brand discussion" not in result["svg"]
    assert "lab/Model (comparison, 2026-09-10)" in result["svg"]
    (tmp_path / "comparison.svg").write_text(result["svg"])
    assert Post.objects.count() == before
    assert not any(
        query["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
        for query in queries
    )


def test_large_discussion_window_is_rejected_before_loading_posts(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    import core.chart_engine as engine
    from core.models import Post

    query = MagicMock()
    query.values.return_value.__getitem__.return_value.count.return_value = 100001
    monkeypatch.setattr(Post.objects, "filter", lambda **kwargs: query)
    start = datetime(2026, 8, 1, tzinfo=UTC)
    request = engine.ChartRequest(
        target=engine.ReleaseAnchor("unused", start.date(), "fixture"),
        start=start,
        end=start + timedelta(days=1),
        cutoff=start + timedelta(days=2),
        history_mode="hindsight",
    )
    release = engine.ResolvedRelease(
        SimpleNamespace(brand_id="large"), start.date(), "fixture", False
    )
    result = engine.brand_discussion(engine.ResolvedRequest(request, release, None, ()))
    assert result["status"] == "window_too_large"
    assert result["post_count"] is None


def test_conflicting_values_from_same_revision_are_not_silently_selected(monkeypatch):
    from types import SimpleNamespace
    from uuid import uuid4

    import core.benchmark_forecast_inputs as reader
    from core.chart_engine import (
        ChartRequest,
        MetricSelection,
        ReleaseAnchor,
        ResolvedMetric,
        ResolvedRelease,
        ResolvedRequest,
        metric_series,
    )

    product = SimpleNamespace(product_key=uuid4())
    start = datetime(2026, 9, 10, tzinfo=UTC)
    mapping = SimpleNamespace(pk=uuid4(), source_id="openrouter", contract=object())
    selection = MetricSelection(
        product.product_key, uuid4(), mapping.pk, "total_tokens"
    )
    release = ResolvedRelease(product, start.date(), "test", False)
    request = ChartRequest(
        target=ReleaseAnchor(product.product_key, start.date(), "test"),
        start=start,
        end=start + timedelta(days=1),
        cutoff=start + timedelta(days=2),
        history_mode="hindsight",
    )
    sample = {
        "metric": "total_tokens",
        "source_metadata": {},
        "period_label_date": "2026-09-10",
        "as_of_date": None,
        "as_of_at": None,
        "dimensions": {},
        "provider_as_of": "2026-09-11T00:00:00Z",
        "import_completed_at": "2026-09-12T00:00:00Z",
        "run_id": "run",
        "value_id": "one",
        "value": "10",
        "unit": "tokens",
    }
    conflicting = {**sample, "value_id": "two", "value": "12"}
    monkeypatch.setattr(
        reader,
        "forecast_inputs",
        lambda *args, **kwargs: {"values": [sample, conflicting]},
    )
    result = metric_series(
        ResolvedRequest(request, release, None, (ResolvedMetric(selection, mapping),)),
        0,
    )
    assert result["points"][0]["coverage"] == "ambiguous_observations"
    assert result["points"][0]["value"] is None


def test_collection_accounting_declaration_must_be_boolean():
    from core.chart_engine import ChartRequest, ReleaseAnchor, validate_request

    start = datetime(2026, 8, 1, tzinfo=UTC)
    request = ChartRequest(
        target=ReleaseAnchor("unused", start.date(), "test"),
        start=start,
        end=start + timedelta(days=1),
        cutoff=start + timedelta(days=1),
        comparable_collection_accounting="yes",
    )
    with pytest.raises(TypeError, match="boolean"):
        validate_request(request)


def test_hf_live_snapshot_uses_its_first_observation_date_when_no_archive_date(
    monkeypatch,
):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from uuid import uuid4

    import core.benchmark_forecast_inputs as reader
    from core.chart_engine import (
        ChartRequest,
        MetricSelection,
        ReleaseAnchor,
        ResolvedMetric,
        ResolvedRelease,
        ResolvedRequest,
        metric_series,
    )
    from core.models import CollectionRun

    product = SimpleNamespace(product_key=uuid4())
    start = datetime(2026, 9, 10, tzinfo=UTC)
    mapping = SimpleNamespace(pk=uuid4(), source_id="hf", contract=object())
    selection = MetricSelection(product.product_key, uuid4(), mapping.pk, "downloads")
    release = ResolvedRelease(product, start.date(), "test", False)
    request = ChartRequest(
        target=ReleaseAnchor(product.product_key, start.date(), "test"),
        start=start,
        end=start + timedelta(days=1),
        cutoff=start + timedelta(days=2),
        history_mode="hindsight",
    )
    sample = {
        "metric": "downloads",
        "source_metadata": {},
        "period_label_date": None,
        "as_of_date": None,
        "as_of_at": None,
        "first_local_observed_at": "2026-09-10T12:00:00+00:00",
        "dimensions": {},
        "provider_as_of": None,
        "import_completed_at": "2026-09-10T12:01:00+00:00",
        "run_id": "run",
        "value_id": "one",
        "observation_id": "observation",
        "value": "10",
        "unit": "downloads",
        "window_mode": "rolling",
        "measurement_kind": "flow",
    }
    monkeypatch.setattr(
        reader, "forecast_inputs", lambda *args, **kwargs: {"values": [sample]}
    )
    query = MagicMock()
    query.values_list.return_value = []
    monkeypatch.setattr(CollectionRun.objects, "filter", lambda **kwargs: query)
    result = metric_series(
        ResolvedRequest(request, release, None, (ResolvedMetric(selection, mapping),)),
        0,
    )
    assert result["points"][0]["value"] == "10"


@pytest.fixture
def chart_live_server(settings, request):
    settings.SECURE_SSL_REDIRECT = False
    return request.getfixturevalue("live_server")


@pytest.mark.django_db(transaction=True)
def test_public_release_refresh_reads_import_and_separates_mapped_and_legacy_boards(
    monkeypatch,
    chart_live_server,
    tmp_path,
):
    import json
    import socket
    from urllib.parse import urlsplit

    from django.core.cache.backends.locmem import LocMemCache
    from django.test import RequestFactory

    from core.benchmark_metric_store import persist_source
    from core.event_dossiers import ProductReleaseInput
    from core.measurement_taxonomy import digest
    from core.models import CollectionObservation
    from monitor import single_brand_chart
    from tests.test_benchmark_release_response import response_contract, seed
    from tests.test_event_dossiers import claim, dossier, review

    contract = response_contract()
    mapping = contract.mappings.get(source_id="arena")
    product = mapping.subject.product
    event = dossier("real-chart-fixture")
    day = date(2026, 9, 10)
    evidence = claim(event, effective_precision="day", effective_date=day)
    current = review(
        event,
        evidence,
        review_state="confirmed",
        product_release=ProductReleaseInput(
            observed_name=product.repo_id,
            product_key=product.product_key,
            disclosure_state="announced",
            availability_state="available",
        ),
    )
    monkeypatch.setattr(single_brand_chart, "cache", LocMemCache("u5-integration", {}))
    monkeypatch.setattr(single_brand_chart, "_CHART_BUILD_INTERVAL_SECONDS", 0)

    external_requests = []
    connect = socket.socket.connect

    def connect_locally(sock, address):
        if isinstance(address, tuple) and address[0] not in {"localhost", "127.0.0.1", "::1"}:
            external_requests.append(address[0])
            raise AssertionError("Chart reads contacted an external service")
        return connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", connect_locally)
    factory = RequestFactory()

    def read(**params):
        from types import SimpleNamespace

        req = factory.get("/general/chart/", {"release": str(event.pk), **params})
        if params.get("refresh") == "1":
            req.user = SimpleNamespace(is_authenticated=True, is_staff=True)
        response = single_brand_chart.chart(req)
        assert response.status_code == 200, response.content
        result = json.loads(response.content)
        assert result["product"]["anchor_source"] == "dossier-reviewed"
        assert result["product"]["dossier_id"] == str(event.pk)
        assert result["product"]["claim_id"] == str(evidence.pk)
        assert result["product"]["review_id"] == str(current.pk)
        return result["lines"]

    empty = read()
    assert not any(
        line["observed_dates"] for line in empty if line["source"] == "arena"
    )
    seed(contract)
    # Imported observations from the September 12/17 publications predate this
    # Product's metric crosswalk. Their retained typed fields identify the board.
    # One archive collected both publication dates under a later snapshot day.
    CollectionObservation.objects.filter(
        run__job__source_id__in=("arena", "openrouter"), mapping__isnull=False,
    ).update(archive_snapshot_date=date(2026, 9, 23))
    rows = [
        {
            "model_name": "lab/model",
            "leaderboard_publish_date": f"2026-09-{n:02d}",
            "category": "overall",
            "rating": 1300,
            "rank": rank,
        }
        for n, rank in ((12, 8), (17, 6))
    ]
    persist_source(
        contract,
        "arena",
        digest("fixture-legacy-board"),
        {
            "status": "ok",
            "config": "text",
            "coverage": "publication_window",
            "rows": rows,
        },
        source_metadata={"publication_dates": ["2026-09-12", "2026-09-17"]},
    )
    assert (
        CollectionObservation.objects.filter(
            run__ingestion_key=digest("fixture-legacy-board"),
            values__source_metric__metric_key="rank",
        ).update(
            mapping=None,
            product=product,
            config_key="text_style_control",
            archive_snapshot_date=date(2026, 9, 23),
        )
        == 2
    )
    lines = read()
    assert lines != empty
    assert read(refresh="1") == lines
    ranks = {
        r["arena_scope"]["config"]: r
        for r in lines
        if r["source"] == "arena" and r["metric"] == "rank"
    }
    assert ranks.keys() == {"text", "text_style_control"}
    assert ranks["text"]["key"] == "arena:rank"
    assert ranks["text"]["default_visible"] is True
    assert ranks["text_style_control"]["key"] != "arena:rank"
    assert ranks["text_style_control"]["default_visible"] is False
    for board, first, last, baseline in (
        ("text", 11, 18, "1"),
        ("text_style_control", 12, 17, "8"),
    ):
        series = ranks[board]
        points = {p["date"]: p for p in series["points"]}
        assert series["reference"]["mean"] == baseline
        assert points[f"2026-09-{first - 1:02d}"]["percent"] is None
        assert points["2026-09-15"]["source_date"] == f"2026-09-{first:02d}"
        assert points[f"2026-09-{last + 1:02d}"]["percent"] is None
        assert series["observed_dates"] == 2
    assert read() == lines

    from playwright.sync_api import sync_playwright

    default_product = Product.objects.create(
        brand=product.brand,
        repo_id="deepseek-ai/DeepSeek-V4-Pro-0813",
        display_name="0813 fixture",
    )
    with sync_playwright() as driver:
        browser = driver.chromium.launch(headless=True)
        page = browser.new_page(
            viewport={"width": 1380, "height": 1000}, timezone_id="Asia/Tokyo"
        )

        def local_page_request(route):
            if (
                urlsplit(route.request.url).hostname
                != urlsplit(chart_live_server.url).hostname
            ):
                external_requests.append(route.request.url)
                route.abort()
            else:
                route.continue_()

        page.route("**/*", local_page_request)
        with page.expect_response(
            lambda res: "/general/chart/?" in res.url and res.status == 200
        ) as chart_response:
            page.goto(
                f"{chart_live_server.url}/general/?release={event.pk}&lang=en",
                wait_until="networkidle",
            )
        (tmp_path / "dossier-reviewed-two-boards.json").write_text(
            json.dumps(chart_response.value.json(), indent=2)
        )
        page.locator("#ce-content:not([hidden])").wait_for(timeout=15000)
        assert "dossier review" in page.locator("#ce-loaded").text_content()
        buttons = page.locator("#ce-legend button")
        assert buttons.locator("text=text_style_control").count() > 0
        style_toggle = page.locator(
            '#ce-legend button[data-series^="arena:rank:text_style_control"]'
        )
        assert style_toggle.get_attribute("aria-pressed") == "false"
        style_toggle.click()
        page.locator("#ce-sources").evaluate("(el) => el.parentElement.open = true")
        page.locator("#ce-chart").evaluate("el => el.scrollIntoView({block: 'center'})")
        page.locator("#ce-chart").screenshot(
            path=tmp_path / "dossier-reviewed-two-boards.png"
        )
        assert style_toggle.get_attribute("aria-pressed") == "true"
        # The default 0813 path remains accessible when another Product is open.
        page.goto(f"{chart_live_server.url}/general/?lang=en", wait_until="networkidle")
        page.locator("#ce-content:not([hidden])").wait_for(timeout=15000)
        assert "Confirmed example date" in page.locator("#ce-loaded").text_content()
        assert page.locator("#ce-product").input_value() == str(
            default_product.product_key
        )
        page.locator("#ce-chart").evaluate("el => el.scrollIntoView({block: 'center'})")
        page.locator("#ce-chart").screenshot(path=tmp_path / "0813-default.png")
        browser.close()

    # These historical rows never recorded a separate reasoning setting. An
    # explicit reasoning variant can still read its directly mapped snapshots.
    mapping.identifier_metadata = {
        "release_endpoint": {
            "source_fields": {"reasoning": "high", "board": "Text Arena"}
        }
    }
    mapping.save(update_fields=["identifier_metadata"])
    reasoning = {
        r["arena_scope"]["config"]: r
        for r in read(refresh="1")
        if r["source"] == "arena" and r["metric"] == "rank"
    }
    assert reasoning["text"]["observed_dates"] == 2
    assert reasoning["text"]["arena_scope"]["reasoning"] == "high"
    assert reasoning["text"]["arena_scope"]["board"] == "Text Arena"
    assert reasoning["text_style_control"]["observed_dates"] == 0
    old_points = {p["date"]: p for p in reasoning["text_style_control"]["points"]}
    assert old_points["2026-09-12"]["coverage"] == "ambiguous_variant"
    assert external_requests == []


def test_selected_release_counts_only_posts_with_an_exact_product_association():
    from django.utils import timezone as dj_timezone

    from core.chart_engine import ChartRequest, ReleaseAnchor, build_single_brand_chart
    from core.measurement_attribution import record_attribution
    from core.measurement_taxonomy import configure_taxonomy, subject_id
    from core.models import Post, PostBrand, PostBrandProduct
    from core.release_chart_handoff import resolve_release
    from tests.test_release_chart_handoff import confirmed

    day = date(2026, 9, 18)
    published = datetime.combine(day, datetime.min.time(), UTC)
    from tests.product_factory import product_type_fields
    brand = Brand.objects.create(nickname="verified-mentions")
    model = Product.objects.create(brand=brand, display_name="River", **product_type_fields(Product, "model-llm"))
    product, event, _, _ = confirmed(day, product=model)
    sibling = Product.objects.create(brand=product.brand, display_name="River II")
    version = configure_taxonomy({"reviewed_by": "fixture",
                                  "subjects": [{"kind": "product", "key": str(product.product_key)}],
                                  "affiliations": []})
    for key in ("both", "mention", "sibling", "brand"):
        post = Post.objects.create(tweet_id=key, text="River launch", created_at=published)
        PostBrand.objects.create(post=post, brand=product.brand)
        if key in {"both", "sibling"}:
            target = product if key == "both" else sibling
            PostBrandProduct.objects.create(post=post, brand=product.brand, product=target, observed_name=target.display_name,
                                           source_evidence={"source": "fixture"}, verification_policy_version="test")
        if key in {"both", "mention"}:
            record_attribution(version, post, subject_id("product", product.product_key), observed_name="River",
                               policy_version="fixture", evidence={"reviewed_by": "fixture","span_start": 0,"span_end": 5})
    request = ChartRequest(target=ReleaseAnchor.from_qualified(resolve_release(event.pk)), start=published-timedelta(days=1),
                           end=published+timedelta(days=1), cutoff=dj_timezone.now(), history_mode="hindsight")
    lines = {line["key"]: line for line in build_single_brand_chart(request)["lines"]}
    def by_day(key):
        return {point["day"]: point["raw"] for point in lines[key]["points"]}

    assert by_day("discussion:posts")[0] == 4
    assert by_day("discussion:product_posts")[0] == 2
    assert by_day("discussion:product_posts")[-1] is None
