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
    Account,
    AccountProfileSnapshot,
    Brand,
    DataSource,
    MaterializationState,
    OfficialCompanyScan,
    Post,
    PostBrand,
    PostBrandClassificationState,
    PostBrandProductLabel,
    PostBrandSignal,
    PostTypeKey,
    PostUnsanctionedFlag,
    PostUntrackedBrandPromotion,
    ProductLabelKey,
    SentimentKey,
)
from core.materializations import refresh_materialization
from monitor.each_chart_facts import EACH_FACTS
from monitor.home_count_summary import HOME_COUNTS, read_home_counts, refresh_home_counts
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
    utc_midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    today_created_at = max(now - timedelta(hours=2), utc_midnight + timedelta(minutes=10))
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
    created_by_label = (
        ("2h", today_created_at),
        ("2d", now - timedelta(days=2)),
        ("14d", now - timedelta(days=14)),
        ("25d", now - timedelta(days=25)),
        ("180d", now - timedelta(days=180)),
    )
    posts: dict[str, Post] = {}
    for label, created_at in created_by_label:
        post = Post.objects.create(
            tweet_id=f"dirty-net-{label}",
            created_at=created_at,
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
    # an enrichment backfill touching historical posts while cutoff is recent),
    # including a child-table write that invalidates home.brand_time_counts.v1.
    PostBrandClassificationState.objects.filter(post=posts["14d"], brand=brand).update(
        sentiment_id="negative"
    )
    PostUntrackedBrandPromotion.objects.create(post=posts["14d"])
    Post.objects.filter(pk=posts["14d"].pk).update(text="Llama update 14d (enriched)")

    _clear_home_pulse_cache()
    with (
        override_settings(
            OLLIJA_STAGING_MODE=False,
            SECURE_SSL_REDIRECT=False,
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

    for key in (HOME_COUNTS.dataset_key, EACH_FACTS.dataset_key, HOME_CLASSIFICATION.dataset_key):
        state = MaterializationState.objects.get(pk=key)
        assert state.dirty_post_ids is not None, (
            f"{key} collapsed dirty_post_ids to NULL on a single 14-day-old edit"
        )
        assert edited_id in state.dirty_post_ids, (
            f"{key} failed to record edited historical post {edited_id} in dirty_post_ids"
        )

    # Touching today's post (>= UTC midnight) must NOT consume historical dirty_post_ids slots.
    before_ids = list(MaterializationState.objects.get(pk=HOME_COUNTS.dataset_key).dirty_post_ids)
    PostUnsanctionedFlag.objects.create(post=posts["2h"])
    after_ids = list(MaterializationState.objects.get(pk=HOME_COUNTS.dataset_key).dirty_post_ids)
    assert after_ids == before_ids


def test_home_counts_dirty_bucket_overlay_matches_exact_counts_for_flags_and_deletes(
    dirty_state_chart_env,
):
    _, brand, posts = dirty_state_chart_env
    now = datetime.now(UTC).replace(minute=30, second=0, microsecond=0)
    utc_midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    today_created_at = max(now - timedelta(hours=2), utc_midnight + timedelta(minutes=10))
    start = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=364)

    # Also add an unsanctioned flag on the 25d post and verify both flags + all-posts parity.
    PostUnsanctionedFlag.objects.create(post=posts["25d"])
    state = MaterializationState.objects.get(pk=HOME_COUNTS.dataset_key)
    assert set(state.dirty_post_ids) == {posts["14d"].tweet_id, posts["25d"].tweet_id}

    for promo in (None, True, False):
        for legacy in (None, True, False):
            # Exact count from bounded dirty-bucket overlay
            saved = read_home_counts(
                start=start,
                end=now,
                brand_ids=[brand.pk],
                timezone_name="Asia/Tokyo",
                promotion_flag=promo,
                legacy_flag=legacy,
            )
            assert saved is not None
            overlay_total = sum(row["count"] for row in saved)

            # Compare against clean-refresh exact baseline (fresh refresh clears dirty_post_ids)
            expected = 0
            for key, post in posts.items():
                has_promo = key == "14d"
                has_legacy = key == "25d"
                if promo is not None and has_promo != promo:
                    continue
                if legacy is not None and has_legacy != legacy:
                    continue
                expected += 1
            assert overlay_total == expected, (
                f"dirty-bucket overlay mismatch for promo={promo} legacy={legacy}: "
                f"got {overlay_total}, expected {expected}"
            )

    # Rare historical post deletion safely falls back by clearing dirty_post_ids to NULL.
    Post.objects.filter(pk=posts["180d"].pk).delete()
    state.refresh_from_db()
    assert state.dirty_post_ids is None


def test_official_company_observations_use_row_value_keyset_and_valid_indexes():
    from core.official_company_discovery import _observations

    # Verify all 3 concurrent composite indexes from 0257 are valid, ready, and live.
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT c.relname, i.indisvalid, i.indisready, i.indislive
            FROM pg_class c
            JOIN pg_index i ON i.indexrelid = c.oid
            WHERE c.relname IN (
                'idx_profile_snap_obs_id',
                'idx_posts_fetched_at_tweet_id',
                'idx_accounts_src_last_seen_key'
            )
            ORDER BY c.relname
            """
        )
        rows = cursor.fetchall()
    assert rows == [
        ("idx_accounts_src_last_seen_key", True, True, True),
        ("idx_posts_fetched_at_tweet_id", True, True, True),
        ("idx_profile_snap_obs_id", True, True, True),
    ]

    DataSource.objects.get_or_create(id="x", defaults={"name": "X"})
    t0 = datetime(2026, 11, 5, 22, 0, tzinfo=UTC)
    a1 = Account.objects.create(
        data_source_id="x",
        external_identifier="9001",
        normalized_identifier="9001",
        author_id="9001",
        handle="keyset_a1",
        normalized_handle="keyset_a1",
    )
    a2 = Account.objects.create(
        data_source_id="x",
        external_identifier="9002",
        normalized_identifier="9002",
        author_id="9002",
        handle="keyset_a2",
        normalized_handle="keyset_a2",
    )
    s1 = AccountProfileSnapshot.objects.create(
        account=a1,
        profile_hash="h1",
        first_observed_at=t0,
        last_observed_at=t0,
        handle="keyset_a1",
    )
    s2 = AccountProfileSnapshot.objects.create(
        account=a2,
        profile_hash="h2",
        first_observed_at=t0,
        last_observed_at=t0,
        handle="keyset_a2",
    )
    OfficialCompanyScan.objects.update_or_create(
        key="profile-observations",
        defaults={"cursor": f'{{"at": "{t0.isoformat()}", "pk": "{s1.pk}"}}'},
    )

    with (
        CaptureQueriesContext(connection) as ctx,
        patch(
            "core.official_company_discovery.enqueue_filtered_accounts",
            side_effect=lambda accounts, deadline=None: list(accounts),
        ),
    ):
        processed = _observations(
            "profile-observations",
            AccountProfileSnapshot,
            "last_observed_at",
            limit=25,
            account_field="account",
        )

    assert processed == 1
    snap_queries = [
        q["sql"]
        for q in ctx.captured_queries
        if '"account_profile_snapshots"' in q["sql"] and "SELECT" in q["sql"]
    ]
    assert snap_queries, "expected keyset SELECT on account_profile_snapshots"
    assert '> (' in snap_queries[0], f"expected row-value keyset predicate, got: {snap_queries[0]}"
    assert " OR " not in snap_queries[0], f"OR predicate regressed into BitmapOr: {snap_queries[0]}"
    scan = OfficialCompanyScan.objects.get(key="profile-observations")
    assert str(s2.pk) in scan.cursor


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
    # than shorter horizons on the same snapshot. The 14d post received an
    # untracked-brand-promotion flag after refresh, which default homepage charts
    # exclude, so 365d reflects the dirty mutation immediately (4 non-promo posts).
    assert json_totals[1] <= json_totals[7] <= json_totals[30] <= json_totals[365], (
        f"Non-monotonic homepage window totals: {json_totals}"
    )
    assert json_totals[365] == 4, (
        f"Expected 4 non-promotion posts in default 365d chart after 14d promo flag, got {json_totals}"
    )

    feed_check = _canary_by_name("home_feed_365d")
    probe_feed, q_feed = _client_get_as_probe(client, feed_check.path)
    result_feed = evaluate_response(feed_check, probe_feed)
    assert result_feed.ok, f"{feed_check.name} failed: {result_feed.reason}"
    assert q_feed <= 35, f"{feed_check.name} ran {q_feed} queries (budget <= 35)"


def test_each_chart_windows_and_sibling_tabs_survive_historical_dirty_touch(
    dirty_state_chart_env, settings
):
    from django.contrib.auth import get_user_model
    from scripts.probes.public_surface_canary import CanaryCheck

    client, _, _ = dirty_state_chart_env
    settings.OWNER_ALLOWED_EMAILS = frozenset({"allen@quantma.com"})
    owner = get_user_model().objects.create_user(
        username="each_owner_probe", email="allen@quantma.com", password="pw"
    )
    client.force_login(owner)
    sentiment_totals: dict[int, int] = {}

    each_checks = (
        CanaryCheck(
            name="each_chart_sentiment_7d",
            route_name="dashboard_each_chart",
            path="/dashboard/each/chart/?brand=llama&tab=sentiment&window=7&locale=en&tz=Asia%2FTokyo",
            kind="json",
            max_ms=12000,
            required_json_keys=("brand", "days", "entries", "granularity"),
            forbidden_json_keys=("error",),
        ),
        CanaryCheck(
            name="each_chart_sentiment_30d",
            route_name="dashboard_each_chart",
            path="/dashboard/each/chart/?brand=llama&tab=sentiment&window=30&locale=en&tz=Asia%2FTokyo",
            kind="json",
            max_ms=12000,
            required_json_keys=("brand", "days", "entries", "granularity"),
            forbidden_json_keys=("error",),
        ),
        CanaryCheck(
            name="each_chart_sentiment_365d",
            route_name="dashboard_each_chart",
            path="/dashboard/each/chart/?brand=llama&tab=sentiment&window=365&locale=en&tz=Asia%2FTokyo",
            kind="json",
            max_ms=12000,
            required_json_keys=("brand", "days", "entries", "granularity"),
            forbidden_json_keys=("error",),
        ),
        CanaryCheck(
            name="each_chart_post_types_7d",
            route_name="dashboard_each_chart",
            path="/dashboard/each/chart/?brand=llama&tab=post_types&window=7&locale=en&tz=Asia%2FTokyo",
            kind="json",
            max_ms=12000,
            required_json_keys=("brand", "days", "entries", "granularity"),
            forbidden_json_keys=("error",),
        ),
        CanaryCheck(
            name="each_chart_product_labels_7d",
            route_name="dashboard_each_chart",
            path="/dashboard/each/chart/?brand=llama&tab=product_labels&window=7&locale=en&tz=Asia%2FTokyo",
            kind="json",
            max_ms=12000,
            required_json_keys=("brand", "days", "entries", "granularity"),
            forbidden_json_keys=("error",),
        ),
    )

    for check in each_checks:
        check_name = check.name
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


def test_each_sentiment_covering_index_and_autovacuum_tuning(dirty_state_chart_env):
    """Verify migration 0258 covering index enables Index Only Scan and sets autovacuum."""
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT i.indisvalid, i.indisready, i.indislive, pg_get_indexdef(c.oid)
            FROM pg_class c
            JOIN pg_index i ON i.indexrelid = c.oid
            WHERE c.relname = 'each_brand_post_facts_sentiment_cover'
            """
        )
        row = cursor.fetchone()
        assert row is not None, "each_brand_post_facts_sentiment_cover index missing"
        assert row[:3] == (True, True, True), f"covering index not valid/ready/live: {row[:3]}"
        indexdef = row[3]
        for col in (
            "brand_id",
            "created_at",
            "post_id",
            "state_present",
            "state_brand_id",
            "state_contract_version",
            "state_taxonomy_version",
            "state_outcome",
            "state_sentiment",
            "legacy_sentiment_brand_ids",
            "legacy_sentiment_values",
        ):
            assert col in indexdef, f"Column {col!r} missing from covering index: {indexdef}"

        cursor.execute(
            """
            SELECT relname, reloptions
            FROM pg_class
            WHERE relname IN ('posts', 'each_brand_post_facts')
            ORDER BY relname
            """
        )
        options_by_rel = {name: set(opts or ()) for name, opts in cursor.fetchall()}
        assert "autovacuum_vacuum_scale_factor=0.01" in options_by_rel["posts"]
        assert "autovacuum_vacuum_threshold=2000" in options_by_rel["posts"]
        assert "autovacuum_vacuum_scale_factor=0.02" in options_by_rel["each_brand_post_facts"]

        # Verify the planner satisfies the saved-prefix sentiment scan via Index Only Scan
        # once visibility map + stats are populated (matching production after vacuum).
        from django.db import transaction

        cursor.execute("VACUUM ANALYZE each_brand_post_facts")
        with transaction.atomic():
            cursor.execute("SET LOCAL enable_seqscan = off")
            cursor.execute("SET LOCAL enable_bitmapscan = off")
            cursor.execute(
                """
                EXPLAIN
                SELECT created_at, state_present, state_brand_id,
                       state_contract_version, state_taxonomy_version,
                       state_outcome, state_sentiment,
                       legacy_sentiment_brand_ids, legacy_sentiment_values
                FROM each_brand_post_facts
                WHERE brand_id = 'llama'
                  AND created_at >= now() - interval '365 days'
                  AND created_at < now()
                  AND NOT (post_id COLLATE "C" = ANY(ARRAY['0']::text[] COLLATE "C"))
                """
            )
            plan = "\n".join(r[0] for r in cursor.fetchall())
        assert "Index Only Scan" in plan, f"Expected Index Only Scan in plan:\n{plan}"
        assert "each_brand_post_facts_sentiment_cover" in plan, (
            f"Expected covering index in plan:\n{plan}"
        )
