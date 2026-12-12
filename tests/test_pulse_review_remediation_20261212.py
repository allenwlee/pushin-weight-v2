"""Regression net for the 2026-12-12 Pulse, Card, ChartEngine, and Security review remediation (U1-U6)."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta

import pytest
from django.db import connection
from django.utils import timezone

from core.artificial_analysis import artificial_analysis_due, collect_artificial_analysis_snapshot
from core.chart_engine import ChartRequest, ReleaseAnchor, build_single_brand_chart
from core.event_dossiers import (
    ClaimDecision,
    ProductReleaseInput,
    add_claim,
    attach_source,
    complete_review,
    create_dossier,
    identity_key,
)
from core.models import (
    Brand,
    DataSource,
    EventClaimKind,
    EventDossier,
    EventDossierClaim,
    EventDossierReview,
    EventDossierSource,
    EventKind,
    Post,
    PostBrand,
    PostBrandProduct,
    Product,
    ProductAlias,
    ProductReleaseDetail,
)
from monitor.single_brand_chart import _can_refresh_chart, _public_products

pytestmark = pytest.mark.django_db


def test_undated_pulse_card_includes_brand_and_same_day_product_discussion():
    """Findings #1 and #6: undated Pulse cards run _single_brand_discussion and include same-day product mentions."""
    brand, _ = Brand.objects.get_or_create(nickname="qwen", defaults={"display_name": "Qwen"})
    product = Product.objects.create(display_name="Swift Qwen4-35B", brand=brand)
    dossier = create_dossier(
        event_kind="product_release",
        identity_key=identity_key("remed", "undated-qwen4"),
    )

    now = timezone.now().astimezone(UTC) + timedelta(minutes=5)
    yesterday = now - timedelta(days=1)
    p_yest = Post.objects.create(tweet_id="remed_yest_1", created_at=yesterday, fetched_at=yesterday, text="Qwen brand chatter")
    PostBrand.objects.create(post=p_yest, brand=brand)

    p_today = Post.objects.create(tweet_id="remed_today_1", created_at=now - timedelta(hours=1), fetched_at=now, text="Swift Qwen4-35B launched!")
    PostBrand.objects.create(post=p_today, brand=brand)
    PostBrandProduct.objects.create(
        post=p_today,
        brand=brand,
        product=product,
        observed_name="Swift Qwen4-35B",
        source_evidence={"reason": "direct"},
        verification_policy_version="v1",
    )
    src = attach_source(dossier.pk, post_id=p_today.pk)
    claim = add_claim(
        src.pk,
        claim_kind="availability",
        scope_key="pulse-self-identity-v1:1",
        assertion_text="Swift Qwen4-35B",
        source_excerpt="Swift Qwen4-35B launched!",
        extraction_version="pulse-test-v1",
        reported_product_id=product.pk,
    )
    review_cutoff = timezone.now().astimezone(UTC)
    complete_review(
        dossier.pk,
        expected_current_review_id=None,
        display_title="Swift Qwen4-35B",
        review_state="confirmed",
        evidence_cutoff_at=review_cutoff,
        method_version="remed-test-v1",
        actor="fixture",
        reason="Undated confirmed release",
        claims=[ClaimDecision(claim.pk, "accepted", "Matches product")],
        product_release=ProductReleaseInput(
            observed_name="Swift Qwen4-35B",
            product_key=product.product_key,
            disclosure_state="announced",
            availability_state="available",
        ),
    )

    from core.release_chart_handoff import resolve_pulse_chart_release

    qualified = resolve_pulse_chart_release(dossier.pk, cutoff=now)
    assert qualified.date is None
    anchor = ReleaseAnchor.from_qualified(qualified, pulse=True)
    req = ChartRequest(
        target=anchor,
        start=datetime.combine(now.date() - timedelta(days=14), time.min, tzinfo=UTC),
        end=datetime.combine(now.date() + timedelta(days=1), time.min, tzinfo=UTC),
        cutoff=now,
        history_mode="hindsight",
    )
    result = build_single_brand_chart(req, start_day=0, end_day=15)
    by_key = {line["key"]: line for line in result["lines"]}

    # Finding #1: undated card must NOT skip discussion:posts
    assert by_key["discussion:posts"]["status"] == "stored_only"
    assert any(pt["raw"] == 1 for pt in by_key["discussion:posts"]["points"])

    # Finding #6 (D1): same-day launch verified mention renders immediately before UTC midnight
    assert "discussion:product_posts" in by_key
    assert any(pt["date"] == "2026-12-12" and pt["raw"] == 1 for pt in by_key["discussion:product_posts"]["points"])


def test_public_products_excludes_private_disabled_and_sentinel():
    """Finding PE-1: _public_products() excludes private, disabled, and sentinel-brand Products."""
    ok_brand, _ = Brand.objects.get_or_create(nickname="public_ok", defaults={"display_name": "Public OK", "is_sentinel": False})
    sentinel, _ = Brand.objects.get_or_create(nickname="_sentinel_test", defaults={"display_name": "Sentinel", "is_sentinel": True})

    p_ok = Product.objects.create(display_name="Visible Model", brand=ok_brand, private=False, disabled=False)
    p_priv = Product.objects.create(display_name="Secret Model", brand=ok_brand, private=True, disabled=False)
    p_dis = Product.objects.create(display_name="Disabled Model", brand=ok_brand, private=False, disabled=True)
    p_sent = Product.objects.create(display_name="Sentinel Model", brand=sentinel, private=False, disabled=False)

    pks = set(_public_products().values_list("pk", flat=True))
    assert p_ok.pk in pks
    assert p_priv.pk not in pks
    assert p_dis.pk not in pks
    assert p_sent.pk not in pks


def test_anonymous_cannot_refresh_chart(rf):
    """Finding #21: anonymous ?refresh=1 requests cannot bypass/evict chart cache."""
    from django.contrib.auth.models import AnonymousUser

    req = rf.get("/general/chart/?refresh=1")
    req.user = AnonymousUser()
    assert _can_refresh_chart(req) is False


def test_aa_partial_media_failure_does_not_lock_out_retry():
    """Finding #16 and #22: media_errors records status='partial' so artificial_analysis_due() stays True."""
    now = datetime(2026, 12, 12, 6, 0, tzinfo=UTC)

    def fake_fetch(url, api_key):
        if "/language/models/free" in url:
            return {
                "data": [
                    {
                        "id": "aa-1",
                        "slug": "test-llm-v1",
                        "name": "Test LLM v1",
                        "model_creator": {"name": "Qwen"},
                        "evaluations": {"artificial_analysis_intelligence_index": 72.5},
                    }
                ],
                "pagination": {"has_more": False},
            }
        raise RuntimeError("media board timeout")

    res = collect_artificial_analysis_snapshot(
        api_key="test-key",
        now=now,
        fetch_json=fake_fetch,
        include_media=True,
    )
    assert res["status"] == "partial"
    assert len(res["media_errors"]) > 0
    assert artificial_analysis_due(now=now + timedelta(minutes=10)) is True

    # Respect DataSource.enabled = False
    DataSource.objects.filter(pk="artificial_analysis").update(enabled=False)
    skipped = collect_artificial_analysis_snapshot(
        api_key="test-key",
        now=now + timedelta(minutes=15),
        fetch_json=fake_fetch,
    )
    assert skipped["status"] == "skipped"
    assert skipped["reason"] == "source_disabled"
    assert DataSource.objects.get(pk="artificial_analysis").enabled is False


def test_repoint_pulse_quality_migrates_post_brand_product_and_aliases():
    """Finding #19: repoint_pulse_quality migrates PostBrandProduct.brand_id and ProductAlias.scoped_brand_id."""
    from io import StringIO
    from django.core.management import call_command

    qwen, _ = Brand.objects.get_or_create(nickname="qwen", defaults={"display_name": "Qwen"})
    shadow, _ = Brand.objects.get_or_create(nickname="alibaba", defaults={"display_name": "Alibaba"})
    p_qwen = Post.objects.create(tweet_id="repoint_qwen_1", created_at=timezone.now(), fetched_at=timezone.now(), text="Qwen post")
    PostBrand.objects.create(post=p_qwen, brand=qwen)

    prod = Product.objects.create(display_name="Qwen-SVG-Test", brand=shadow)
    PostBrandProduct.objects.create(
        post=p_qwen,
        brand=shadow,
        product=prod,
        observed_name="Qwen-SVG-Test",
        source_evidence={"reason": "direct"},
        verification_policy_version="v1",
    )
    alias = ProductAlias.objects.create(
        product=prod,
        alias="QwenSVGTest",
        normalized_alias="qwensvgtest",
        scoped_brand_id="alibaba",
        alias_kind="manual_alias",
        trust_status="confirmed",
        policy_version="v1",
    )

    out = StringIO()
    call_command("repoint_pulse_quality", stdout=out)
    prod.refresh_from_db()
    alias.refresh_from_db()
    assert prod.brand_id == "qwen"
    assert alias.scoped_brand_id == "qwen"
    assert PostBrandProduct.objects.filter(post=p_qwen, brand_id="qwen", product=prod).exists()
    assert not PostBrandProduct.objects.filter(post=p_qwen, brand_id="alibaba", product=prod).exists()


def test_smart_matcher_pass2b_blocks_unbranded_bare_token_collision():
    """Finding #23: unrelated unbranded bare tokens like 'M4' must not merge within 72h."""
    from core.smart_matcher import find_existing_release_dossier

    kind, _ = EventKind.objects.get_or_create(code="product_release", defaults={"label": "Product release"})
    claim_kind, _ = EventClaimKind.objects.get_or_create(code="release_report", defaults={"label": "Release report"})
    now = timezone.now()
    p1 = Post.objects.create(tweet_id="bare_m4_1", created_at=now, fetched_at=now, text="M4 launched")
    d1 = create_dossier(
        event_kind="product_release",
        identity_key=identity_key("remed", "bare-m4-1"),
    )
    s1 = attach_source(d1.pk, post_id=p1.pk)
    add_claim(
        s1.pk,
        claim_kind="release_context",
        scope_key="pulse-name-v1:1",
        assertion_text="M4",
        source_excerpt="M4 launched",
        extraction_version="pulse-test-v1",
    )

    p2 = Post.objects.create(tweet_id="bare_m4_2", created_at=now + timedelta(hours=1), fetched_at=now, text="Apple M4 chip")
    found = find_existing_release_dossier(
        {"name": "M4", "novelty": "new_release", "category": "model"},
        brand_id=None,
        post=p2,
    )
    assert found is None


def test_migration_0259_indexes_present_on_pg():
    """Finding #4, #18, #27: verify all 6 concurrent partial indexes from 0259 exist on PostgreSQL."""
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL only")
    expected = {
        "idx_edc_pulse_identity_rec_src",
        "idx_edc_dated_claims_rec_src",
        "idx_edc_pulse_novelty_src_rec",
        "idx_ed_unmerged_created_id_desc",
        "idx_ed_unmerged_first_seen_at",
        "idx_obs_product_observed_at",
    }
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT indexname FROM pg_indexes WHERE schemaname = 'public' AND indexname = ANY(%s)",
            [list(expected)],
        )
        present = {row[0] for row in cursor.fetchall()}
    assert expected.issubset(present), f"Missing 0259 indexes: {expected - present}"
