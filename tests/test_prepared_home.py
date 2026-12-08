"""Prepared homepage parity through the public anonymous routes."""

import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from django.test import override_settings

from core.models import Post, PostBrand
from monitor import views
from tests.test_home_chart_materialization import NOW, _payload, _post, chart_context

pytestmark = [pytest.mark.django_db, pytest.mark.requires_postgres]


@pytest.fixture
def prepared(monkeypatch):
    records = {}

    def publish(kind):
        key, data, valid_until = views.build_prepared_home(kind, "en", NOW)
        records[key] = SimpleNamespace(
            cutoff=NOW, published_at=NOW,
            valid_until=valid_until or NOW + timedelta(minutes=30), data=data,
        )
        return records[key]

    def read_many(keys, now):
        return {
            key: records[key] for key in keys
            if key in records and now < records[key].valid_until
        }

    monkeypatch.setattr(views, "reader_store", lambda: SimpleNamespace(read_many=read_many))
    return publish


def _query(brand, **options):
    return {"locale": "en", "filters": json.dumps({"brands": [brand.pk], "window": 1}), **options}


def test_chart_and_feed_parity_and_poll_cutoff(chart_context, prepared, monkeypatch):
    client, brand = chart_context
    _post(brand, "prepare-1", NOW - timedelta(minutes=15))
    _post(brand, "prepare-2", NOW - timedelta(minutes=11))

    with override_settings(PREPARED_READER_HOME_ENABLED=False):
        expected = _payload(client.get("/chart.html", _query(brand), secure=True))
        expected_feed = client.get("/feed/", _query(brand), secure=True).json()
    prepared("home-chart")
    prepared("home-feed")

    live_chart = Mock(side_effect=AssertionError("prepared chart recomputed"))
    live_feed = Mock(side_effect=AssertionError("prepared feed reselected"))
    monkeypatch.setattr(views, "_build_home_chart_payload", live_chart)
    monkeypatch.setattr(views, "_feed_page_wire", live_feed)
    with override_settings(PREPARED_READER_HOME_ENABLED=True):
        response = client.get("/", {"locale": "en"}, secure=True)
        assert _payload(response)["series"] == expected["series"]
        assert [row["row_key"] for row in response.context["feed"]["rows"]] == [
            row["row_key"] for row in expected_feed["rows"]
        ]
        for minutes in (0, 5, 10):
            with patch.object(views, "_dashboard_now", return_value=NOW + timedelta(minutes=minutes)):
                actual = _payload(client.get("/chart.html", _query(brand), secure=True))
                feed = client.get("/feed/", _query(brand), secure=True).json()
            for key in ("series", "days", "computed_at", "fetched_at", "harvest_coverage", "pulse"):
                assert actual[key] == expected[key]
            assert [row["row_key"] for row in feed["rows"]] == [
                row["row_key"] for row in expected_feed["rows"]
            ]


def test_source_correction_invalidates_chart_and_missing_feed_does_not_remove_chart(
    chart_context, prepared,
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    client, brand = chart_context
    post = _post(brand, "prepare-delete", NOW - timedelta(minutes=15))
    record = prepared("home-chart")
    with override_settings(PREPARED_READER_HOME_ENABLED=True):
        response = client.get("/", {"locale": "en"}, secure=True)
        assert _payload(response)["totals"][brand.pk] == 1
        assert response.context["feed"]["rows"][0]["row_key"] == f"p:{post.pk}"
        assert b"data-pw-chart-retry" not in response.content

        post.delete()
        with CaptureQueriesContext(connection) as queries:
            warm = client.get("/chart/", _query(brand), secure=True)
        assert _payload(warm)["totals"][brand.pk] == 1
        assert not any("materialization_state" in q["sql"] for q in queries)

        with patch.object(views, "_dashboard_now", return_value=record.valid_until):
            expired = client.get("/chart/", _query(brand), secure=True)
        assert _payload(expired)["totals"][brand.pk] == 0


def test_prepared_chart_rejects_single_bucket_payload(chart_context, prepared):
    client, brand = chart_context
    _post(brand, "single-bucket", NOW - timedelta(minutes=15))
    record = prepared("home-chart")
    record.data["chart"]["days"] = record.data["chart"]["days"][:1]
    record.data["chart"]["series"] = {k: v[:1] for k, v in record.data["chart"]["series"].items()}
    with override_settings(PREPARED_READER_HOME_ENABLED=True):
        payload = _payload(client.get("/chart/", _query(brand), secure=True))
    assert len(payload["days"]) >= 2
    assert payload["totals"][brand.pk] == 1


@pytest.mark.django_db(transaction=True)
def test_build_prepared_home_chart_succeeds_during_concurrent_source_tick(chart_context):
    from concurrent.futures import ThreadPoolExecutor

    from django.db import connections

    _, brand = chart_context
    _post(brand, "prep-concurrent-first", NOW - timedelta(minutes=15))
    original = views._build_home_pulse_payload
    ticked = False

    def write_from_another_connection():
        try:
            _post(brand, "prep-concurrent-second", NOW - timedelta(minutes=11))
        finally:
            connections.close_all()

    def pulse(*args, **options):
        nonlocal ticked
        result = original(*args, **options)
        if not ticked:
            ticked = True
            with ThreadPoolExecutor(max_workers=1) as writer:
                writer.submit(write_from_another_connection).result(timeout=3)
        return result

    with patch.object(views, "_build_home_pulse_payload", side_effect=pulse):
        _, data, _ = views.build_prepared_home("home-chart", "en", NOW)

    chart = data["chart"]
    pulse_count = next(
        row["current_count"] for row in chart["pulse"]["entries"] if row["nickname"] == brand.pk
    )
    assert chart["totals"][brand.pk] == pulse_count == 1



def test_chart_miss_reuses_bounded_fallback_until_a_source_change(chart_context, prepared):
    client, brand = chart_context
    _post(brand, "fallback-first", NOW - timedelta(minutes=12))
    with (
        override_settings(PREPARED_READER_HOME_ENABLED=True),
        patch.object(views, "_build_home_chart_payload", wraps=views._build_home_chart_payload) as build,
    ):
        for _ in range(3):
            assert _payload(client.get("/chart/", _query(brand), secure=True))["totals"][brand.pk] == 1
        build.assert_called_once()

        _post(brand, "fallback-second", NOW - timedelta(minutes=11))
        assert _payload(client.get("/chart/", _query(brand), secure=True))["totals"][brand.pk] == 2
        assert build.call_count == 2



def test_live_chart_completes_when_source_changes_during_a_miss(chart_context, prepared):
    client, brand = chart_context
    _post(brand, "live-race-first", NOW - timedelta(minutes=13))
    original = views._build_home_chart_payload
    builds = 0

    def build(*args, **options):
        nonlocal builds
        builds += 1
        result = original(*args, **options)
        if builds == 1:
            _post(brand, "live-race-second", NOW - timedelta(minutes=12))
        return result

    with (
        override_settings(PREPARED_READER_HOME_ENABLED=True),
        patch.object(views, "_build_home_chart_payload", side_effect=build),
    ):
        first = client.get("/chart/", _query(brand), secure=True)
        assert _payload(first)["totals"][brand.pk] == 1
        second = client.get("/chart/", _query(brand), secure=True)
        assert _payload(second)["totals"][brand.pk] == 2
    assert builds == 2



@pytest.mark.django_db(transaction=True)
def test_live_chart_and_pulse_share_a_snapshot_through_source_withdrawal(chart_context, prepared):
    from concurrent.futures import ThreadPoolExecutor

    from django.db import connections

    client, brand = chart_context
    post = _post(brand, "prepared-withdrawal-race", NOW - timedelta(minutes=15))
    original = views._build_home_pulse_payload
    withdrew = False

    def withdraw_from_another_connection():
        try:
            Post.objects.filter(pk=post.pk).delete()
        finally:
            connections.close_all()

    def pulse(*args, **options):
        nonlocal withdrew
        result = original(*args, **options)
        if not withdrew:
            withdrew = True
            with ThreadPoolExecutor(max_workers=1) as writer:
                writer.submit(withdraw_from_another_connection).result(timeout=3)
        return result

    with (
        override_settings(PREPARED_READER_HOME_ENABLED=True),
        patch.object(views, "_build_home_pulse_payload", side_effect=pulse),
    ):
        during = _payload(client.get("/chart/", _query(brand), secure=True))
        after = _payload(client.get("/chart/", _query(brand), secure=True))

    def pulse_count(payload):
        return next(row["current_count"] for row in payload["pulse"]["entries"] if row["nickname"] == brand.pk)

    assert during["totals"][brand.pk] == pulse_count(during) == 1
    assert after["totals"][brand.pk] == pulse_count(after) == 0


def test_malformed_prepared_chart_falls_back_to_live(chart_context, prepared):
    client, brand = chart_context
    _post(brand, "prepare-invalid-chart", NOW - timedelta(minutes=15))
    record = prepared("home-chart")
    record.data["chart"]["series"] = ["not a series map"]
    with override_settings(PREPARED_READER_HOME_ENABLED=True):
        assert _payload(client.get("/chart/", _query(brand), secure=True))["totals"][brand.pk] == 1


def test_prepared_feed_continuation_preserves_first_window(chart_context, prepared):
    client, brand = chart_context
    posts = [
        Post(tweet_id=f"prepared-{index:02d}", created_at=NOW - timedelta(minutes=index + 15))
        for index in range(views.FEED_DEFAULT_LIMIT)
    ]
    trailing = Post(tweet_id="prepared-edge", created_at=NOW - timedelta(days=1))
    Post.objects.bulk_create([*posts, trailing])
    PostBrand.objects.bulk_create([PostBrand(post=post, brand=brand) for post in [*posts, trailing]])
    prepared("home-feed")
    with override_settings(PREPARED_READER_HOME_ENABLED=True):
        first = client.get("/feed/", _query(brand), secure=True).json()
        assert first["has_more"]
        assert len(first["rows"]) == views.FEED_DEFAULT_LIMIT
        with patch.object(views, "_dashboard_now", return_value=NOW + timedelta(minutes=10)):
            more = client.get("/feed/", _query(brand, cursor=first["next_cursor"]), secure=True).json()
        assert [row["row_key"] for row in more["rows"]] == ["p:prepared-edge"]


@pytest.mark.parametrize("missing", ("chart", "feed"))
def test_one_home_component_timeout_leaves_other_visible(chart_context, prepared, monkeypatch, missing):
    client, brand = chart_context
    _post(brand, "prepare-independent", NOW - timedelta(minutes=15))
    prepared("home-feed" if missing == "chart" else "home-chart")
    builder = "_build_home_chart_payload" if missing == "chart" else "_feed_page_wire"

    def timed_out(*args, **kwargs):
        raise views.EachChartUnavailable("fixture timeout")

    monkeypatch.setattr(views, builder, timed_out)
    with override_settings(PREPARED_READER_HOME_ENABLED=True):
        response = client.get("/", {"locale": "en"}, secure=True)
        assert response.status_code == 200
        assert f'data-pw-{missing}-retry'.encode() in response.content
        if missing == "chart":
            assert len(response.context["feed"]["rows"]) == 1
            assert client.get("/chart.html", _query(brand), secure=True).status_code == 503
        else:
            assert _payload(response)["totals"][brand.pk] == 1
            assert client.get("/feed/", _query(brand), secure=True).status_code == 503


def test_prepared_chart_does_not_record_legacy_trend_demand(chart_context, prepared, monkeypatch):
    """Hourly Finance narratives replaced visitor demand shaping; neither prepare nor /chart/ writes demand."""
    from django.core.cache import cache
    from monitor import trend_narrative_demand
    from x_monitor import config

    _, brand = chart_context
    _post(brand, "prepare-demand", NOW - timedelta(minutes=15))
    live_config = config.load_config(views.settings.BASE_DIR / "config.yaml")
    enabled = live_config.headline_narrative.model_copy(update={"demand_shaping_enabled": True})
    change = live_config.model_copy(update={"headline_narrative": enabled})
    monkeypatch.setattr(config, "load_config", lambda path: change)
    demand = Mock()
    monkeypatch.setattr(trend_narrative_demand, "record_trend_narrative_demand", demand)
    cache.clear()
    prepared("home-chart")
    demand.assert_not_called()
    client, _ = chart_context
    with override_settings(PREPARED_READER_HOME_ENABLED=True):
        for _ in range(3):
            payload = _payload(client.get("/chart/", _query(brand), secure=True))
            assert payload["totals"][brand.pk] == 1
            assert "trend_narrative" in payload
        demand.assert_not_called()


def test_job_closure_stays_live_without_rebuilding_chart(chart_context, prepared, monkeypatch):
    from core.models import Brand, JobListing

    client, _ = chart_context
    brand = Brand.objects.create(nickname="qwen", display_name="Qwen")
    at = NOW - timedelta(minutes=20)
    job = JobListing.objects.create(
        brand=brand, hiring_organization="Qwen", source_key="qwen",
        source_name="Qwen", source_listing_id="prepare-job",
        canonical_url="https://talent.quark.cn/job/prepare-job",
        title="Opening from the official careers site",
        first_seen_at=at, last_seen_at=at, posted_at=at, status="open",
        listing_identity="a" * 64,
    )
    with (
        patch.object(views, "_tracked_home_brand_nicknames", return_value=("qwen",)),
        override_settings(PREPARED_READER_HOME_ENABLED=True),
    ):
        prepared("home-chart")
        prepared("home-feed")
        monkeypatch.setattr(views, "_build_home_chart_payload", Mock(side_effect=AssertionError("chart rebuilt")))
        response = client.get("/", {"locale": "en"}, secure=True)
        assert _payload(response)["totals"][brand.pk] == 1
        assert [row["title"] for row in response.context["feed"]["rows"]] == [job.title]
        job.status = "closed"
        job.save(update_fields=["status"])
        response = client.get("/", {"locale": "en"}, secure=True)
        assert _payload(response)["totals"][brand.pk] == 0
        assert response.context["feed"]["rows"] == []


@pytest.mark.django_db(transaction=True)
def test_browser_default_poll_preserves_legacy_policy(chart_context, prepared, live_server):
    from urllib.parse import parse_qs, urlsplit

    from playwright.sync_api import sync_playwright
    from core.models import PostUnsanctionedFlag
    from tests.ui_assurance.local_preview import PINNED_ASSETS, load_pinned_assets

    _, brand = chart_context
    unflagged = _post(brand, "prepared-browser-visible", NOW - timedelta(minutes=15))
    Post.objects.filter(pk=unflagged.pk).update(text="Prepared story is visible", lang_detected="en")
    flagged = _post(brand, "prepared-browser-legacy", NOW - timedelta(minutes=10))
    Post.objects.filter(pk=flagged.pk).update(text="Explicit legacy story is visible", lang_detected="en")
    PostUnsanctionedFlag.objects.create(post=flagged, flags='["spam"]', flag_set=["spam"])
    prepared("home-chart")
    prepared("home-feed")
    payloads = load_pinned_assets()
    served = {asset.source_url: payloads[asset.local_path] for asset in PINNED_ASSETS}
    origin = live_server.url

    def route(network):
        url = network.request.url
        if url in served:
            network.fulfill(content_type="application/javascript", body=served[url])
        elif url.startswith(origin + "/"):
            network.continue_(headers={**network.request.headers, "x-forwarded-proto": "https"})
        else:
            network.abort()

    def browser_polls(page):
        with (
            page.expect_response(lambda response: urlsplit(response.url).path == "/chart.html") as chart,
            page.expect_response(lambda response: urlsplit(response.url).path == "/feed/") as feed,
        ):
            page.clock.fast_forward(61_000)
        responses = (chart.value, feed.value)
        assert all(response.ok for response in responses)
        return [
            json.loads(parse_qs(urlsplit(response.url).query)["filters"][0])
            for response in responses
        ]

    with (
        override_settings(PREPARED_READER_HOME_ENABLED=True, SECURE_SSL_REDIRECT=False),
        sync_playwright() as playwright,
    ):
        browser = playwright.chromium.launch()
        context = browser.new_context(viewport={"width": 1440, "height": 900}, timezone_id="Asia/Tokyo")
        context.route("**/*", route)
        page = context.new_page()
        page.clock.install(time=NOW)
        assert page.goto(origin + "/?locale=en").ok
        page.wait_for_function("() => !!window.Chart?.getChart(document.querySelector('canvas.home-chart'))")
        actual = page.locator('[data-pw-feed-row][data-tweet-id="prepared-browser-visible"]')
        assert actual.is_visible(), page.locator('[data-pw-feed-body]').inner_text()
        assert page.locator('[data-pw-feed-row][data-tweet-id="prepared-browser-legacy"]').count() == 0
        automatic = browser_polls(page)
        assert all("unsanctioned" not in filters for filters in automatic)

        assert page.goto(origin + "/?locale=en&unsanctioned=any&untracked_brand_promotions=off").ok
        page.wait_for_function("() => !!window.Chart?.getChart(document.querySelector('canvas.home-chart'))")
        assert page.locator('[data-pw-feed-row][data-tweet-id="prepared-browser-legacy"]').is_visible()
        assert all(filters.get("unsanctioned") == "any" for filters in browser_polls(page))

        unavailable = views.EachChartUnavailable("simulated component deadline")
        original_chart = views._home_chart_component

        def delay_first_render(*args, **options):
            if "fallback_seconds" not in options:
                raise unavailable
            assert options["fallback_seconds"] == views._HOME_CHART_LIVE_MISS_SECONDS
            return original_chart(*args, **options)

        with (
            patch.object(views, "_home_chart_component", side_effect=delay_first_render),
            patch.object(views, "_home_feed_component", side_effect=unavailable),
            page.expect_response(lambda response: urlsplit(response.url).path == "/chart.html") as recovery,
        ):
            assert page.goto(origin + "/?locale=en").ok
            assert page.locator("[data-pw-feed-retry]").is_visible()
        assert recovery.value.ok
        page.wait_for_function("() => !!window.Chart?.getChart(document.querySelector('canvas.home-chart'))")
        page.locator("[data-pw-feed-retry]").click()
        actual.wait_for(state="visible")
        context.close()
        browser.close()


def test_hydrated_home_feed_sql_ceiling_overlay_revocation_and_overflow(chart_context, prepared):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from core.models import (
        Post,
        PostEnrichmentState,
        PostSynthesisArtifact,
        PostSynthesisText,
        SentimentKey,
    )

    def _add_synthesis(post, text, ordinal):
        artifact = PostSynthesisArtifact.objects.create(
            post=post,
            input_context_fingerprint=f"{ordinal:064x}",
            prompt_version="fixture-v1",
            model="fixture",
            provider_role="fixture",
            state=PostSynthesisArtifact.State.SUCCEEDED,
            is_current=True,
            started_at=NOW - timedelta(minutes=2),
            completed_at=NOW - timedelta(minutes=1),
        )
        PostSynthesisText.objects.bulk_create([
            PostSynthesisText(artifact=artifact, locale="en", text=text),
            PostSynthesisText(artifact=artifact, locale="zh-cn", text=text),
            PostSynthesisText(artifact=artifact, locale="ja", text=text),
        ])

    client, brand = chart_context
    for idx in range(22):
        post = _post(brand, f"hyd-{idx:02d}", NOW - timedelta(minutes=idx + 1))
        PostEnrichmentState.objects.create(
            post=post,
            translation_status="succeeded",
            classification_status="succeeded",
        )
        if idx > 0:
            _add_synthesis(post, f"Ready summary {idx}", idx)
    # Mark hyd-00 pending at publish time so we can test live overlay after publish.
    pending_post = Post.objects.get(pk="hyd-00")
    PostEnrichmentState.objects.filter(post=pending_post).update(translation_status="pending")

    record = prepared("home-feed")
    assert "rows" in record.data and len(record.data["rows"]) == 20
    assert all("signal_inspections_json" not in row for row in record.data["rows"])

    # 1. Complete hyd-00 synthesis AFTER publish and verify live overlay preserves fresh text without live fallback.
    PostEnrichmentState.objects.filter(post=pending_post).update(translation_status="succeeded")
    _add_synthesis(pending_post, "Freshly completed commentary", 999)
    with (
        override_settings(PREPARED_READER_HOME_ENABLED=True),
        patch.object(views, "_feed_page_wire", side_effect=AssertionError("hydrated hit fell back to live")),
    ):
        with CaptureQueriesContext(connection) as ctx:
            resp = client.get("/feed/", _query(brand), secure=True)
        assert resp.status_code == 200
        payload = resp.json()
        assert len(payload["rows"]) == 20
        assert payload["rows"][0]["tweet_id"] == "hyd-00"
        assert payload["rows"][0]["commentary_en"] == "Freshly completed commentary"
        assert payload["rows"][0]["synthesis_status"] == "ready"
        assert "signal_inspections_json" in payload["rows"][0]
        assert len(ctx) <= 25

    # 2. Re-publish now that all 20 rows are complete -> warm /feed/ runs strictly fewer queries
    #    and _restore_prepared_home_feed itself runs <= 2 SQL queries.
    warm_record = prepared("home-feed")
    with (
        override_settings(PREPARED_READER_HOME_ENABLED=True),
        patch.object(views, "_feed_page_wire", side_effect=AssertionError("warm hydrated hit fell back to live")),
    ):
        with CaptureQueriesContext(connection) as ctx_warm:
            resp_warm = client.get("/feed/", _query(brand), secure=True)
        assert resp_warm.status_code == 200
        assert len(resp_warm.json()["rows"]) == 20
        assert len(ctx_warm) < len(ctx)
        normalized = views._normalize_home_filters({"brands": [brand.nickname], "window": views.HOME_WINDOW_DEFAULT})
        with CaptureQueriesContext(connection) as ctx_restore:
            restored = views._restore_prepared_home_feed(warm_record, normalized, "en", NOW)
        assert restored is not None and len(restored[0]) == 20
        assert len(ctx_restore) <= 2

    # 3. Deleting a cached post triggers clean live fallback so removed row never appears.
    Post.objects.filter(pk="hyd-01").delete()
    with override_settings(PREPARED_READER_HOME_ENABLED=True):
        resp_after_del = client.get("/feed/", _query(brand), secure=True)
        assert resp_after_del.status_code == 200
        ids = [r["tweet_id"] for r in resp_after_del.json()["rows"]]
        assert "hyd-01" not in ids and len(ids) == 20

    # 4. 512 KiB overflow degrades cleanly to refs-only and still restores all 20 rows.
    Post.objects.filter(pk="hyd-00").update(text="X" * 600000)
    overflow_record = prepared("home-feed")
    assert "rows" not in overflow_record.data and len(overflow_record.data["refs"]) == 20
    with override_settings(PREPARED_READER_HOME_ENABLED=True):
        resp_overflow = client.get("/feed/", _query(brand), secure=True)
        assert resp_overflow.status_code == 200
        assert len(resp_overflow.json()["rows"]) == 20

    # 5. Static filter label cache clears via _clear_home_pulse_cache().
    views._clear_home_pulse_cache()
    entries_before = views._dashboard_filter_entries("en", ["positive"])
    assert any(e["key"] == "positive" for e in entries_before["sentiment_entries"])
    SentimentKey.objects.get_or_create(key="custom_u4_test")
    views._clear_home_pulse_cache()
    entries_after = views._dashboard_filter_entries("en", ["positive", "custom_u4_test"])
    assert any(e["key"] == "custom_u4_test" for e in entries_after["sentiment_entries"])
