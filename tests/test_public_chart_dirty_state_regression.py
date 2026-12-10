"""Adversarial dirty-state, monotonic-window, and query-budget regression net.

Exercises real Django URL -> view -> template/JSON -> PostgreSQL 18 call chains
(M18) across homepage and Each chart windows after a 14-day-old historical post
edit, validating responses through the same `public_surface_canary` evaluator
used in production monitoring.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from django.db import connection
from django.test import Client, override_settings
from django.test.utils import CaptureQueriesContext

from core.classification_contract import CONTRACT_VERSION, TAXONOMY_VERSION
from core.models import (
    Brand,
    MaterializationState,
    Post,
    PostBrand,
    PostBrandClassificationState,
    PostBrandProductLabel,
    PostBrandSignal,
    PostTypeKey,
    ProductLabelKey,
    SentimentKey,
)
from core.materializations import refresh_materialization
from monitor.each_chart_facts import EACH_FACTS
from monitor.home_count_summary import refresh_home_counts
from monitor.home_sentiment_counts import HOME_CLASSIFICATION
from monitor.views import _clear_home_pulse_cache
from scripts.probes.public_surface_canary import (
    CANARY_CHECKS,
    HttpProbeResponse,
    evaluate_response,
)

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.requires_postgres]


def _canary_by_name(name: str):
    return next(check for check in CANARY_CHECKS if check.name == name)


def _client_get_as_probe(client: Client, path: str) -> tuple[HttpProbeResponse, int]:
    with CaptureQueriesContext(connection) as ctx:
        response = client.get(path)
    logical_queries = sum(
        1
        for query in ctx.captured_queries
        if not query["sql"].lstrip().startswith("SELECT set_config('statement_timeout'")
    )
    return (
        HttpProbeResponse(
            status=response.status_code,
            elapsed_ms=50,
            content_type=response.headers.get("Content-Type", ""),
            final_url=f"http://127.0.0.1{path}",
            body=response.content.decode("utf-8", "replace"),
        ),
        logical_queries,
    )


@pytest.fixture
def dirty_state_chart_env():
    now = datetime.now(UTC).replace(minute=30, second=0, microsecond=0)
    brand, _ = Brand.objects.update_or_create(
        nickname="llama",
        defaults={
            "display_name": "Llama",
            "display_name_en": "Llama",
            "display_name_zh_cn": "Llama",
            "accent_color": "#0089f4",
        },
    )
    for key in ("positive", "negative", "neutral", "mixed"):
        SentimentKey.objects.get_or_create(key=key)
    for key in (
        "releases_updates",
        "performance_comparisons",
        "results_evaluations",
        "events_opportunities",
    ):
        PostTypeKey.objects.get_or_create(key=key)
    ProductLabelKey.objects.get_or_create(key="product_request")

    # Seed posts across 1d, 7d, 30d, and 365d horizons.
    ages = (
        ("2h", timedelta(hours=2)),
        ("2d", timedelta(days=2)),
        ("14d", timedelta(days=14)),
        ("25d", timedelta(days=25)),
        ("180d", timedelta(days=180)),
    )
    posts: dict[str, Post] = {}
    for label, age in ages:
        post = Post.objects.create(
            tweet_id=f"dirty-net-{label}",
            created_at=now - age,
            text=f"Llama update {label}",
            lang="en",
            lang_detected="en",
        )
        PostBrand.objects.create(post=post, brand=brand)
        PostBrandSignal.objects.create(
            post=post,
            brand=brand,
            post_type_id="releases_updates",
            sentiment_id="positive",
        )
        PostBrandClassificationState.objects.create(
            post=post,
            brand=brand,
            contract_version=CONTRACT_VERSION,
            taxonomy_version=TAXONOMY_VERSION,
            prompt_version="dirty-net",
            model="fixture",
            input_context_fingerprint="a" * 64,
            outcome="classified",
            sentiment_id="positive",
        )
        PostBrandProductLabel.objects.create(
            post=post, brand=brand, product_label_id="product_request"
        )
        posts[label] = post

    # Refresh all materializations cleanly first.
    assert refresh_home_counts()["status"] == "refreshed"
    assert refresh_materialization(EACH_FACTS)["status"] == "refreshed"
    assert refresh_materialization(HOME_CLASSIFICATION)["status"] == "refreshed"

    # Adversarial condition: mutate the 14-day-old post after refresh (simulating
    # an enrichment backfill touching historical posts while cutoff is recent).
    PostBrandClassificationState.objects.filter(post=posts["14d"], brand=brand).update(
        sentiment_id="negative"
    )
    Post.objects.filter(pk=posts["14d"].pk).update(text="Llama update 14d (enriched)")

    _clear_home_pulse_cache()
    with (
        override_settings(
            OLLIJA_STAGING_MODE=False,
            PREPARED_READER_HOME_ENABLED=False,
            PREPARED_READER_EACH_ENABLED=False,
            STORAGES={
                "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
                "staticfiles": {
                    "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
                },
            },
        ),
        patch("monitor.views._tracked_home_brand_nicknames", return_value=(brand.pk,)),
        patch("monitor.views._dashboard_now", return_value=now),
    ):
        yield Client(HTTP_HOST="127.0.0.1"), brand, posts
    _clear_home_pulse_cache()


def test_historical_dirty_touch_tracks_bounded_dirty_post_ids_on_capable_datasets(
    dirty_state_chart_env,
):
    _, _, posts = dirty_state_chart_env
    edited_id = posts["14d"].tweet_id

    for key in (EACH_FACTS.dataset_key, HOME_CLASSIFICATION.dataset_key):
        state = MaterializationState.objects.get(pk=key)
        assert state.dirty_post_ids is not None, (
            f"{key} collapsed dirty_post_ids to NULL on a single 14-day-old edit"
        )
        assert edited_id in state.dirty_post_ids, (
            f"{key} failed to record edited historical post {edited_id} in dirty_post_ids"
        )


def test_home_chart_and_feed_survive_historical_dirty_touch_with_monotonic_totals_and_query_budget(
    dirty_state_chart_env,
):
    client, _, _ = dirty_state_chart_env
    json_totals: dict[int, int] = {}

    for window in (1, 7, 30, 365):
        html_check = _canary_by_name(f"home_chart_html_{window}d")
        probe_html, q_html = _client_get_as_probe(client, html_check.path)
        result_html = evaluate_response(html_check, probe_html)
        assert result_html.ok, f"{html_check.name} failed: {result_html.reason}"
        assert q_html <= 40, f"{html_check.name} ran {q_html} queries (budget <= 40)"

        json_check = _canary_by_name(f"home_chart_json_{window}d")
        probe_json, q_json = _client_get_as_probe(client, json_check.path)
        result_json = evaluate_response(json_check, probe_json)
        assert result_json.ok, f"{json_check.name} failed: {result_json.reason}"
        assert q_json <= 40, f"{json_check.name} ran {q_json} queries (budget <= 40)"

        payload = client.get(json_check.path).json()
        series_map = payload.get("series") or {}
        json_totals[window] = sum(
            v
            for values in series_map.values()
            for v in values
            if isinstance(v, (int, float))
        )

    # Metamorphic invariant: longer horizons must never contain fewer total posts
    # than shorter horizons on the same snapshot.
    assert json_totals[1] <= json_totals[7] <= json_totals[30] <= json_totals[365], (
        f"Non-monotonic homepage window totals: {json_totals}"
    )
    assert json_totals[365] >= 5, f"Expected all 5 seeded posts in 365d total, got {json_totals}"

    feed_check = _canary_by_name("home_feed_365d")
    probe_feed, q_feed = _client_get_as_probe(client, feed_check.path)
    result_feed = evaluate_response(feed_check, probe_feed)
    assert result_feed.ok, f"{feed_check.name} failed: {result_feed.reason}"
    assert q_feed <= 35, f"{feed_check.name} ran {q_feed} queries (budget <= 35)"


def test_each_chart_windows_and_sibling_tabs_survive_historical_dirty_touch(
    dirty_state_chart_env,
):
    client, _, _ = dirty_state_chart_env
    sentiment_totals: dict[int, int] = {}

    for check_name in (
        "each_chart_sentiment_7d",
        "each_chart_sentiment_30d",
        "each_chart_sentiment_365d",
        "each_chart_post_types_7d",
        "each_chart_product_labels_7d",
    ):
        check = _canary_by_name(check_name)
        probe, query_count = _client_get_as_probe(client, check.path)
        result = evaluate_response(check, probe)
        assert result.ok, f"{check.name} failed: {result.reason}"
        assert query_count <= 30, (
            f"{check.name} ran {query_count} logical queries (budget <= 30)"
        )

        if check_name.startswith("each_chart_sentiment_"):
            window = int(check_name.rsplit("_", 1)[1].rstrip("d"))
            payload = client.get(check.path).json()
            sentiment_totals[window] = sum(
                v for v in (payload.get("totals") or []) if isinstance(v, (int, float))
            )
            if window in (30, 365):
                negative_sum = sum(
                    v
                    for v in ((payload.get("series") or {}).get("negative") or [])
                    if isinstance(v, (int, float))
                )
                assert negative_sum >= 1, (
                    f"14-day-old dirty sentiment mutation missing from {check_name} series['negative']"
                )

    assert sentiment_totals[7] <= sentiment_totals[30] <= sentiment_totals[365], (
        f"Non-monotonic Each sentiment totals: {sentiment_totals}"
    )
    assert sentiment_totals[365] >= 5, (
        f"Expected >=5 posts in Each 365d sentiment total, got {sentiment_totals}"
    )
