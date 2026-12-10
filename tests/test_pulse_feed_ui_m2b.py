"""Milestone 2 Phase 2B regression net: big-brand chart speed & Pulse feed/detail UI."""

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from django.core.cache.backends.locmem import LocMemCache
from django.db import connection
from playwright.sync_api import sync_playwright

from core import chart_engine
from core.models import (
    Brand,
    Post,
    PostBrand,
    ProductAlias,
)
from tests.test_event_dossiers import dossier
from tests.test_geolocation_access import serving_login  # noqa: F401
from tests.test_release_chart_handoff import confirmed

pytestmark = pytest.mark.requires_postgres


@pytest.mark.django_db(transaction=True)
def test_brand_daily_post_counts_matches_live_posts_and_falls_back(monkeypatch):
    """Part A: home_brand_time_counts + live tail matches direct Post counts, and falls back when boundary is None."""
    from monitor.home_count_summary import refresh_home_counts

    brand = Brand.objects.create(nickname="m2b-speed-brand", display_name="SpeedBrand")
    day1 = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
    day2 = datetime(2026, 11, 11, 15, 30, tzinfo=UTC)
    day3 = datetime(2026, 11, 12, 9, 15, tzinfo=UTC)

    for idx, ts in enumerate([day1, day1 + timedelta(minutes=20), day2]):
        post = Post.objects.create(tweet_id=f"m2b-speed-{idx}", created_at=ts)
        PostBrand.objects.create(post=post, brand=brand)

    refresh_home_counts()

    # Add a live-tail post after the materialized view refresh.
    tail_post = Post.objects.create(tweet_id="m2b-speed-tail", created_at=day3)
    PostBrand.objects.create(post=tail_post, brand=brand)

    start = datetime(2026, 11, 10, 0, 0, tzinfo=UTC)
    end = datetime(2026, 11, 13, 0, 0, tzinfo=UTC)
    cutoff = datetime(2026, 11, 13, 0, 0, tzinfo=UTC)

    fast_counts = chart_engine._brand_daily_post_counts(brand.pk, start, end, cutoff)
    assert fast_counts == {
        "2026-11-10": 2,
        "2026-11-11": 1,
        "2026-11-12": 1,
    }

    # Verify fallback when home_counts_usable_boundary returns None gives identical result.
    monkeypatch.setattr("monitor.home_count_summary.home_counts_usable_boundary", lambda *a, **kw: None)
    fallback_counts = chart_engine._brand_daily_post_counts(brand.pk, start, end, cutoff)
    assert fallback_counts == fast_counts


@pytest.fixture
def m2b_live_server(settings, request):
    settings.SECURE_SSL_REDIRECT = False
    return request.getfixturevalue("live_server")


@pytest.mark.django_db(transaction=True)
def test_pulse_feed_cards_live_cursors_logos_and_detail_route(
    m2b_live_server, settings, monkeypatch
):
    """Part B: 3-col grid, tracked brand logo right of name, blinking live cursor, datasource chip logos, hidden secondary Arena stats, zero fetch on pending cards, and /pulse/<uuid> detail."""
    from monitor import single_brand_chart

    live_server = m2b_live_server
    settings.SECURE_SSL_REDIRECT = False
    monkeypatch.setattr(single_brand_chart, "cache", LocMemCache("m2b-pulse-ui", {}))
    monkeypatch.setattr(single_brand_chart, "_CHART_BUILD_INTERVAL_SECONDS", 0)

    # Create a tracked brand (qwen has monitor/static/brand-logos/qwen.svg)
    product, event, _, _ = confirmed(date(2026, 9, 10))
    qwen_brand, _ = Brand.objects.get_or_create(
        nickname="qwen", defaults={"display_name": "Qwen"}
    )
    product.brand = qwen_brand
    product.save(update_fields=["brand"])

    # Confirmed alias for detail page badge verification
    ProductAlias.objects.create(
        product=product,
        alias="River-9B-Instruct",
        normalized_alias="river-9b-instruct",
        alias_kind=ProductAlias.AliasKind.MANUAL_ALIAS,
        trust_status=ProductAlias.TrustStatus.CONFIRMED,
        policy_version="test-v1",
    )

    # Add brand posts for the confirmed product
    for day_offset in range(-7, 8):
        post = Post.objects.create(
            tweet_id=f"m2b-card-post-{day_offset}",
            created_at=datetime(2026, 9, 10, 12, 0, tzinfo=UTC) + timedelta(days=day_offset),
        )
        PostBrand.objects.create(post=post, brand=qwen_brand)

    pending = dossier("m2b-pending-card")

    with sync_playwright() as driver:
        browser = driver.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1360, "height": 900})
            errors = []
            chart_requests = []
            page.on("pageerror", lambda err: errors.append(str(err)))
            page.on(
                "request",
                lambda req: chart_requests.append(req.url)
                if "/general/chart/?" in req.url
                else None,
            )

            def local_only(route):
                if urlsplit(route.request.url).hostname != urlsplit(live_server.url).hostname:
                    route.abort()
                else:
                    route.continue_()

            page.route("**/*", local_only)

            resp = page.goto(f"{live_server.url}/pulse?locale=en", wait_until="networkidle")
            assert resp and resp.status == 200
            assert errors == []

            # 3-column grid on desktop
            assert page.locator("#pulse-grid.pulse-grid").is_visible()
            grid_cols = page.locator("#pulse-grid").evaluate(
                "el => getComputedStyle(el).gridTemplateColumns.split(' ').length"
            )
            assert grid_cols == 3

            # Confirmed card: tracked brand logo sits to the right of the product name and loads cleanly
            card = page.locator(f'article.pulse-card[data-pulse-event="{event.pk}"]')
            assert card.is_visible()
            title_box = card.locator("h2.card-title").bounding_box()
            logo = card.locator("img.card-brand-logo")
            assert logo.is_visible()
            assert logo.evaluate("img => img.complete && img.naturalWidth > 0")
            logo_box = logo.bounding_box()
            assert title_box and logo_box and logo_box["x"] >= title_box["x"]

            # Embedded card chart mounts with blinking live cursor plugin + datasource logos in Chips-below legend
            card.locator(".card-legend button").first.wait_for(state="visible", timeout=10000)
            plugin_enabled = card.locator("canvas").evaluate(
                "c => Boolean(window.Chart && Chart.getChart(c) && Chart.getChart(c).isPluginEnabled('pulseLiveCursor'))"
            )
            assert plugin_enabled is True
            assert card.locator(".card-legend button svg.source-logo-svg").count() >= 1

            # Secondary Arena stats must be hidden on compact feed cards
            legend_keys = card.locator(".card-legend button").evaluate_all(
                "els => els.map(e => e.dataset.series)"
            )
            assert "arena:rating_lower" not in legend_keys
            assert "arena:rating_upper" not in legend_keys
            assert "arena:variance" not in legend_keys

            # Pending card renders balanced placeholder and fires ZERO /general/chart/ requests
            pending_card = page.locator(f'article.pulse-card[data-pulse-event="{pending.pk}"]')
            assert pending_card.is_visible()
            assert pending_card.locator(".card-chart-pending").is_visible()
            assert all(str(pending.pk) not in url for url in chart_requests)

            # Click into dedicated /pulse/<uuid:dossier_id> detail page
            card.locator("a.card-header-link").click()
            page.wait_for_url(f"**/pulse/{event.pk}**")
            page.locator("#ce-content").wait_for(state="visible", timeout=10000)
            assert errors == []

            # Detail view shows brand logo right of h1, confirmed alias pill, blinking cursor, and datasource chip logos
            detail_logo = page.locator("img.detail-brand-logo")
            assert detail_logo.is_visible()
            assert detail_logo.evaluate("img => img.complete && img.naturalWidth > 0")
            alias_texts = page.locator("[data-pulse-aliases] .alias-pill").all_inner_texts()
            assert alias_texts == ["River-9B-Instruct"]
            assert "{" not in page.locator("[data-pulse-aliases]").inner_text()
            assert page.evaluate(
                "() => Boolean(Chart.getChart('ce-chart') && Chart.getChart('ce-chart').isPluginEnabled('pulseLiveCursor'))"
            )
            # Switch to percentage scale so #ce-legend is visible and verify datasource SVG logos
            page.locator("#ce-scale").select_option("")
            assert page.locator("#ce-legend button svg.source-logo-svg").count() >= 1
        finally:
            browser.close()


def test_pulse_frontend_source_hygiene():
    """No agent meta-notes or planning labels leak into shipped Pulse templates or static assets."""
    root = Path(__file__).resolve().parent.parent
    checked = [
        root / "monitor/templates/monitor/pulse.html",
        root / "monitor/templates/monitor/pulse_detail.html",
        root / "monitor/static/pulse.css",
        root / "monitor/static/monitor/pulse-feed-charts.js",
        root / "monitor/static/monitor/single-brand-chart.js",
    ]
    forbidden = ("proto-bar", "Variant A", "Variant B", "Phase 2B", "Milestone 2", "TODO:")
    for path in checked:
        text = path.read_text(encoding="utf-8")
        for token in forbidden:
            assert token not in text, f"Forbidden meta token {token!r} found in {path}"
