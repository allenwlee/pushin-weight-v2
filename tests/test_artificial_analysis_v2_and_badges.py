"""Regression net for Artificial Analysis v2 collector, ChartEngine wiring, and Pulse access-channel badges."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from urllib.parse import urlsplit

import pytest
from django.core.cache.backends.locmem import LocMemCache
from playwright.sync_api import sync_playwright

from core.artificial_analysis import (
    artificial_analysis_due,
    collect_artificial_analysis_snapshot,
)
from core.chart_engine import ChartRequest, ReleaseAnchor, build_single_brand_chart
from core.event_dossiers import add_claim, attach_source
from core.models import (
    Brand,
    CollectionObservation,
    MetricValue,
    Post,
    PostBrand,
    Product,
    ReleaseAccessChannel,
)
from tests.test_release_chart_handoff import confirmed

pytestmark = pytest.mark.requires_postgres


def _stub_aa_fetch(url: str, api_key: str):
    assert api_key == "test-aa-key"
    if "language/models/free?page=1" in url:
        return {
            "tier": "free",
            "pagination": {"page": 1, "page_size": 200, "total_pages": 2, "has_more": True},
            "data": [
                {
                    "id": "aa-river-1",
                    "name": "River (Max)",
                    "slug": "river",
                    "release_date": "2026-09-10",
                    "model_creator": {"name": "Qwen"},
                    "evaluations": {"artificial_analysis_intelligence_index": 47},
                    "pricing": {"price_1m_output_tokens": 3.1},
                    "performance_v3": {"mean_output_tokens_per_second": 100},
                }
            ],
        }
    if "language/models/free?page=2" in url:
        return {
            "tier": "free",
            "pagination": {"page": 2, "page_size": 200, "total_pages": 2, "has_more": False},
            "data": [
                {
                    "id": "aa-unmatched-1",
                    "name": "Unmatched Frontier Model",
                    "slug": "unmatched-frontier",
                    "release_date": "2026-09-10",
                    "model_creator": {"name": "OtherLab"},
                    "evaluations": {"artificial_analysis_intelligence_index": 52},
                    "pricing": {"price_1m_output_tokens": 10.0},
                    "performance_v3": {"mean_output_tokens_per_second": 60},
                }
            ],
        }
    if "media/text-to-video/models/free" in url:
        return {
            "tier": "free",
            "data": [
                {
                    "id": "aa-vid-1",
                    "name": "River",
                    "slug": "river-video",
                    "model_creator": {"name": "Qwen"},
                    "elo": 1142,
                    "ci_95": 14,
                }
            ],
        }
    return {"tier": "free", "data": []}


@pytest.mark.django_db(transaction=True)
def test_artificial_analysis_collector_idempotency_and_chart_engine():
    """Collector fetches /free endpoints, matches Products, is idempotent per day, and feeds ChartEngine."""
    assert collect_artificial_analysis_snapshot(api_key="") == {
        "status": "skipped",
        "reason": "missing_api_key",
    }

    product, _, _, _ = confirmed(date(2026, 9, 10))
    now = datetime(2026, 9, 12, 12, 0, tzinfo=UTC)
    assert artificial_analysis_due(now=now) is True

    first = collect_artificial_analysis_snapshot(
        api_key="test-aa-key",
        now=now,
        fetch_json=_stub_aa_fetch,
        include_media=True,
    )
    assert first["status"] == "success"
    assert first["requests"] == 8  # 2 LLM pages + 6 media endpoints
    assert first["observations_written"] == 3
    assert first["matched_products"] == 2
    assert artificial_analysis_due(now=now) is False
    assert artificial_analysis_due(now=now + timedelta(hours=5, minutes=59)) is False
    assert artificial_analysis_due(now=now + timedelta(hours=6, minutes=1)) is True

    obs_count = CollectionObservation.objects.filter(run__job__source_id="artificial_analysis").count()
    mv_count = MetricValue.objects.filter(observation__run__job__source_id="artificial_analysis").count()
    assert obs_count == 3
    assert mv_count == 8  # 3 + 3 LLM metrics + 2 video metrics

    # Second run on same UTC day must be idempotent (zero duplicate rows).
    collect_artificial_analysis_snapshot(
        api_key="test-aa-key",
        now=now + timedelta(hours=2),
        fetch_json=_stub_aa_fetch,
        include_media=True,
    )
    assert CollectionObservation.objects.filter(run__job__source_id="artificial_analysis").count() == obs_count
    assert MetricValue.objects.filter(observation__run__job__source_id="artificial_analysis").count() == mv_count

    # ChartEngine serves both intelligence_index and media_elo + attribution note.
    chart = build_single_brand_chart(
        ChartRequest(
            target=ReleaseAnchor(product_key=str(product.product_key), date=date(2026, 9, 10), source="user"),
            start=datetime(2026, 9, 1, tzinfo=UTC),
            end=datetime(2026, 9, 20, tzinfo=UTC),
            cutoff=datetime(2026, 9, 20, tzinfo=UTC),
        )
    )
    keys = {line["key"]: line for line in chart["lines"]}
    assert "artificial_analysis:intelligence_index" in keys
    assert "artificial_analysis:media_elo" in keys
    idx_pts = [p["raw"] for p in keys["artificial_analysis:intelligence_index"]["points"] if p["raw"] is not None]
    elo_pts = [p["raw"] for p in keys["artificial_analysis:media_elo"]["points"] if p["raw"] is not None]
    assert idx_pts == [47.0]
    assert elo_pts == [1142.0]
    assert keys["artificial_analysis:intelligence_index"]["label"] == "AI Ranking Lab* Intelligence Index"
    assert keys["artificial_analysis:media_elo"]["label"] == "AI Ranking Lab* Arena ELO"
    assert any("AI Ranking Lab*" in note for note in chart["notes"])
    assert all("Artificial Analysis" not in note for note in chart["notes"])


@pytest.fixture
def aav2_live_server(settings, request):
    settings.SECURE_SSL_REDIRECT = False
    return request.getfixturevalue("live_server")


@pytest.mark.django_db(transaction=True)
def test_pulse_access_channel_badges_and_aa_chip_logo_in_browser(
    aav2_live_server, settings, monkeypatch
):
    """Playwright verifies API/Hosted-app access badges on /pulse + /pulse/<id> and AA chip logo on live charts."""
    from monitor import single_brand_chart

    settings.SECURE_SSL_REDIRECT = False
    monkeypatch.setattr(single_brand_chart, "cache", LocMemCache("aav2-ui", {}))
    monkeypatch.setattr(single_brand_chart, "_CHART_BUILD_INTERVAL_SECONDS", 0)

    product, event, _, _ = confirmed(date(2026, 9, 10))
    qwen_brand, _ = Brand.objects.get_or_create(nickname="qwen", defaults={"display_name": "Qwen"})
    product.brand = qwen_brand
    product.save(update_fields=["brand"])

    # Attach API + Hosted app access channel claims to the dossier
    post = Post.objects.create(
        tweet_id="aav2-badge-post-1",
        created_at=datetime(2026, 9, 10, 12, 0, tzinfo=UTC),
        text="River is now available via API and Hosted Studio!",
    )
    PostBrand.objects.create(post=post, brand=qwen_brand)
    src = attach_source(event.pk, post_id=post.pk)
    ReleaseAccessChannel.objects.get_or_create(code="api")
    ReleaseAccessChannel.objects.get_or_create(code="hosted_app")
    add_claim(
        src.pk,
        claim_kind="availability",
        scope_key="aav2-test:api",
        assertion_text="Available via API",
        source_excerpt="River is now available via API!",
        extraction_version="aav2-test-v1",
        access_channel="api",
    )
    add_claim(
        src.pk,
        claim_kind="availability",
        scope_key="aav2-test:hosted",
        assertion_text="Available in Studio",
        source_excerpt="River is now available in Hosted Studio!",
        extraction_version="aav2-test-v1",
        access_channel="hosted_app",
    )

    # Seed 2 days of AA data so AA line appears on card & detail charts
    for day in (date(2026, 9, 10), date(2026, 9, 12)):
        collect_artificial_analysis_snapshot(
            api_key="test-aa-key",
            now=datetime.combine(day, datetime.min.time(), tzinfo=UTC) + timedelta(hours=12),
            fetch_json=_stub_aa_fetch,
            include_media=False,
        )

    with sync_playwright() as driver:
        browser = driver.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1360, "height": 900})
            errors = []
            page.on("pageerror", lambda err: errors.append(str(err)))
            page.route(
                "**/*",
                lambda route: route.continue_()
                if urlsplit(route.request.url).hostname == urlsplit(aav2_live_server.url).hostname
                else route.abort(),
            )

            resp = page.goto(f"{aav2_live_server.url}/pulse?locale=en", wait_until="networkidle")
            assert resp and resp.status == 200
            assert errors == []

            card = page.locator(f'article.pulse-card[data-pulse-event="{event.pk}"]')
            badges = card.locator("[data-access-channels] .access-pill").all_inner_texts()
            assert badges == ["API", "Hosted app"]

            # Embedded chart mounts with Artificial Analysis chip & AA SVG logo
            aa_chip = card.locator('.card-legend button[data-series="artificial_analysis:intelligence_index"]')
            aa_chip.wait_for(state="visible", timeout=10000)
            assert aa_chip.locator("svg.source-logo-svg").count() == 1

            # Open detail page and verify access badges + AA chip logo there too
            card.locator("a.card-header-link").click()
            page.wait_for_url(f"**/pulse/{event.pk}**")
            page.locator("#ce-content").wait_for(state="visible", timeout=10000)
            detail_badges = page.locator("[data-access-channels] .access-pill").all_inner_texts()
            assert detail_badges == ["API", "Hosted app"]
            page.locator("#ce-scale").select_option("")
            detail_aa = page.locator('#ce-legend button[data-series="artificial_analysis:intelligence_index"]')
            assert detail_aa.is_visible()
            assert detail_aa.locator("svg.source-logo-svg").count() == 1
            assert errors == []
        finally:
            browser.close()
