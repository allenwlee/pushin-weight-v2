"""End-to-end call-chain regression net for the 2026-12-12 Pulse upstream pipeline fix (U1-U6)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.db import transaction
from django.utils import timezone

from core.classified_product_releases import _release_date_supported, targeted_release_findings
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
    CollectionJob,
    CollectionObservation,
    CollectionRun,
    DataSource,
    EventDossier,
    EventDossierClaim,
    EventDossierSource,
    MeasurementSubject,
    Post,
    PostBrand,
    PostBrandProduct,
    PostEnrichmentState,
    Product,
    ProductAlias,
    ProductType,
    TargetedExtractionState,
)
from core.product_release_acquisition import _dispatch_if_enabled
from core.product_release_dossiers import persist_classified_release_findings
from core.pulse_admin_audit import pulse_audit_page
from core.pulse_readers import release_page
from core.smart_matcher import find_existing_release_dossier
from monitor.enrichment_queue import claim_enrichment_states
from x_monitor.config import EnrichmentConfig

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.requires_postgres]


def _make_finding(
    *,
    key: str,
    name: str | None,
    assertion_text: str,
    post_id: str,
    novelty: str = "new_release",
    category: str | None = "model-llm",
    brand_id: str | None = None,
    effective_precision: str = "unknown",
    effective_date: str | None = None,
) -> dict:
    return {
        "finding_key": key,
        "observed_name": name,
        "version": None,
        "variant": None,
        "novelty": novelty,
        "category": category,
        "brand_id": brand_id,
        "brand_candidate_id": None,
        "candidate_repo_id": None,
        "assertions": [
            {
                "claim_kind": "release_report",
                "assertion_text": assertion_text,
                "source_excerpt": assertion_text,
                "source_locator": f"post:{post_id}",
                "access_channel": None,
                "effective_precision": effective_precision,
                "effective_at": None,
                "effective_date": effective_date,
                "effective_year": None,
                "effective_month": None,
                "event_timezone": None,
                "not_before": None,
                "not_after": None,
            }
        ],
    }


def test_u1_enrichment_queue_prioritizes_live_post_created_at_over_newer_tes_backfill():
    """U1 call-chain: live Dec 12 post beats Nov 2026 backfill even when Nov TES was created later."""
    now = timezone.now().astimezone(UTC)
    old_post = Post.objects.create(
        tweet_id="u1_nov_backfill_1",
        text="Old Nov release",
        created_at=now - timedelta(days=20),
        fetched_at=now - timedelta(days=20),
    )
    live_post = Post.objects.create(
        tweet_id="u1_live_today_1",
        text="Live Dec 12 release",
        created_at=now - timedelta(hours=2),
        fetched_at=now - timedelta(hours=2),
    )

    for p in (old_post, live_post):
        PostEnrichmentState.objects.create(
            post=p,
            classification_status="succeeded",
            translation_status="succeeded",
        )
        # Age PostEnrichmentState past fresh_minutes so carryover/remainder path runs
        PostEnrichmentState.objects.filter(pk=p.pk).update(created_at=now - timedelta(hours=1))

    # Create live TES FIRST, then backfill TES LATER (so backfill TES.created_at is newer!)
    tes_live = TargetedExtractionState.objects.create(
        post=live_post,
        role="model_release_extraction",
        prompt_version="model-release-extraction-v2",
        status="pending",
        model="deepseek-ai/DeepSeek-V4-Flash-0731",
    )
    tes_old = TargetedExtractionState.objects.create(
        post=old_post,
        role="model_release_extraction",
        prompt_version="model-release-extraction-v2",
        status="pending",
        model="deepseek-ai/DeepSeek-V4-Flash-0731",
    )
    TargetedExtractionState.objects.filter(pk=tes_live.pk).update(
        created_at=now - timedelta(minutes=10), updated_at=now - timedelta(minutes=10)
    )
    TargetedExtractionState.objects.filter(pk=tes_old.pk).update(
        created_at=now - timedelta(minutes=2), updated_at=now - timedelta(minutes=2)
    )

    cfg = EnrichmentConfig(
        batch_size=1,
        fresh_batch_size=0,
        fresh_minutes=30,
        max_attempts=5,
    )
    claimed = claim_enrichment_states(
        cfg=cfg,
        run_id="u1-test-worker",
        now=now,
        fair_queue=True,
        include_targeted_release=True,
    )
    claimed_ids = [s.post_id for s in claimed.states]
    assert claimed_ids == [live_post.tweet_id], (
        f"Expected live post first despite older TES.created_at; got {claimed_ids}"
    )


def test_u1_pre_dossier_gate_blocks_unmatched_non_model_unresolved_and_unbranded_other_updates():
    """U1 call-chain: unmatched non-model unresolved, unnamed other, and unbranded other updates mint 0 dossiers."""
    now = timezone.now().astimezone(UTC)
    post = Post.objects.create(
        tweet_id="u1_gate_post_1",
        text="Daily open-source gems: caliper, infisical, and a random beta app.",
        created_at=now,
        fetched_at=now,
    )
    findings = [
        _make_finding(
            key="a" * 64,
            name="caliper",
            assertion_text="Daily open-source gems: caliper",
            post_id=post.pk,
            novelty="unresolved",
            category="other",
            brand_id=None,
        ),
        _make_finding(
            key="b" * 64,
            name="diagram-design",
            assertion_text="Try GitHub skill diagram-design",
            post_id=post.pk,
            novelty="availability_update",
            category="other",
            brand_id=None,
        ),
        _make_finding(
            key="c" * 64,
            name=None,
            assertion_text="You can play this now btw, very beta",
            post_id=post.pk,
            novelty="availability_update",
            category="other",
            brand_id=None,
        ),
    ]
    before = EventDossier.objects.count()
    res = persist_classified_release_findings(
        source={"kind": "post", "id": post.pk},
        revision_id="1" * 64,
        content_fingerprint="2" * 64,
        extraction_version="model-release-extraction-v2",
        findings=findings,
    )
    assert EventDossier.objects.count() == before
    assert res["outcome"] == "no_findings"
    assert res.get("dossiers_skipped_gate") == 3

    # Genuine new_release still mints a dossier cleanly
    p_real = Post.objects.create(
        tweet_id="u1_real_launch_1",
        text="InfiX Labs just released InfiX-V9 today!",
        created_at=now,
        fetched_at=now,
    )
    res_real = persist_classified_release_findings(
        source={"kind": "post", "id": p_real.pk},
        revision_id="3" * 64,
        content_fingerprint="4" * 64,
        extraction_version="model-release-extraction-v2",
        findings=[
            _make_finding(
                key="d" * 64,
                name="InfiX-V9",
                assertion_text="InfiX Labs just released InfiX-V9 today!",
                post_id=p_real.pk,
                novelty="new_release",
                category="model-llm",
            )
        ],
    )
    assert res_real["outcome"] == "saved"
    assert len(res_real["findings"]) == 1


def test_u2_merge_duplicate_products_preserves_frozen_triggers_and_mirrors():
    """U2 call-chain: merge_duplicate_products repoints mutable tables, disables frozen dup, keeps null-brand mirrors."""
    now = timezone.now().astimezone(UTC)
    brand, _ = Brand.objects.get_or_create(nickname="hunyuan_u2", defaults={"display_name": "Hunyuan U2"})
    pt, _ = ProductType.objects.get_or_create(code="model-llm")

    # Winner has repo_id; dup_frozen has frozen EventDossierClaim + PostBrandProduct + alias; dup_clean has no frozen refs
    winner = Product.objects.create(
        brand=brand,
        display_name="Hy4-Test",
        repo_id="tencent/Hy4-Test-U2",
        product_type=pt,
    )
    dup_frozen = Product.objects.create(
        brand=brand,
        display_name="Hy4 Test",  # punctuation variant -> same normalized name!
        repo_id=None,
        product_type=pt,
    )
    dup_clean = Product.objects.create(
        brand=brand,
        display_name="hy4-test",
        repo_id=None,
        product_type=pt,
    )
    # Two unbranded community mirrors with identical display_name -> MUST NOT be merged!
    mirror1 = Product.objects.create(brand=None, display_name="Mirror-GGUF-U2", repo_id="org1/Mirror-GGUF-U2")
    mirror2 = Product.objects.create(brand=None, display_name="Mirror-GGUF-U2", repo_id="org2/Mirror-GGUF-U2")

    post = Post.objects.create(tweet_id="u2_hy4_post", text="Hy4 Test launched", created_at=now, fetched_at=now)
    PostBrand.objects.create(post=post, brand=brand)
    PostBrandProduct.objects.create(
        post=post,
        brand=brand,
        product=dup_frozen,
        observed_name="Hy4 Test",
        source_evidence={"reason": "direct"},
        verification_policy_version="v1",
    )
    ProductAlias.objects.create(
        product=dup_frozen,
        alias="Hy4-Test-Alias",
        normalized_alias="hy4-test-alias",
        alias_kind="manual_alias",
        trust_status="confirmed",
        scoped_brand=brand,
        policy_version="v1",
    )
    dossier = create_dossier(event_kind="product_release", identity_key=identity_key("u2", "hy4-frozen"))
    src = attach_source(dossier.pk, post_id=post.pk)
    add_claim(
        src.pk,
        claim_kind="release_context",
        scope_key="pulse-self-identity-v1:u2",
        assertion_text="Hy4 Test",
        source_excerpt="Hy4 Test launched",
        extraction_version="u2-test-v1",
        reported_product_id=dup_frozen.pk,
        reported_brand_id=brand.nickname,
    )
    MeasurementSubject.objects.get_or_create(subject_kind="product", product=winner)
    MeasurementSubject.objects.get_or_create(subject_kind="product", product=dup_frozen)

    out_dry = StringIO()
    call_command("merge_duplicate_products", brand=brand.nickname, stdout=out_dry)
    dry_data = json.loads(out_dry.getvalue())
    assert dry_data["mode"] == "dry_run"
    assert dry_data["groups_found"] == 1
    assert dry_data["groups"][0]["winner_id"] == winner.pk

    out_apply = StringIO()
    call_command("merge_duplicate_products", "--apply", brand=brand.nickname, stdout=out_apply)
    apply_data = json.loads(out_apply.getvalue())
    assert apply_data["duplicates_processed"] == 2
    assert apply_data["duplicates_deleted"] == 1
    assert apply_data["duplicates_disabled"] == 1

    dup_frozen.refresh_from_db()
    assert dup_frozen.disabled is True
    assert not Product.objects.filter(pk=dup_clean.pk).exists()
    assert PostBrandProduct.objects.filter(post=post, brand=brand, product=winner).exists()
    assert not PostBrandProduct.objects.filter(post=post, brand=brand, product=dup_frozen).exists()
    assert ProductAlias.objects.filter(product=winner, normalized_alias="hy4-test-alias").exists()
    # Community mirrors untouched
    assert Product.objects.filter(pk__in=[mirror1.pk, mirror2.pk], disabled__isnull=True).count() == 2


def test_u3_smart_matcher_clock_skew_and_pass2a_exact_hash():
    """U3 call-chain: Dec 5 post processed on Dec 12 matches Dec 10 dossier despite >72h fetched skew."""
    dec5 = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
    dec12 = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)
    brand, _ = Brand.objects.get_or_create(nickname="qwen_u3", defaults={"display_name": "Qwen U3"})

    # Existing dossier from Dec 5 post fetched on Dec 10 (availability_update)
    p1 = Post.objects.create(
        tweet_id="u3_dec5_1",
        text="Qwen9-72B-U3 API now live on provider A",
        created_at=dec5,
        fetched_at=datetime(2026, 12, 10, 12, 0, tzinfo=UTC),
    )
    f1 = _make_finding(
        key="e" * 64,
        name="Qwen9-72B-U3",
        assertion_text="Qwen9-72B-U3 API now live on provider A",
        post_id=p1.pk,
        novelty="availability_update",
        category="model-llm",
        brand_id=brand.nickname,
    )
    res1 = persist_classified_release_findings(
        source={"kind": "post", "id": p1.pk},
        revision_id="5" * 64,
        content_fingerprint="6" * 64,
        extraction_version="model-release-extraction-v2",
        findings=[f1],
    )
    expected_did = res1["findings"][0]["dossier_id"]

    # Second post also created on Dec 5 (within 72h of p1.created_at), fetched on Dec 12!
    p2 = Post.objects.create(
        tweet_id="u3_dec5_2",
        text="Qwen9-72B-U3 API now live on provider B",
        created_at=dec5 + timedelta(hours=6),
        fetched_at=dec12,
    )
    f2 = _make_finding(
        key="f" * 64,
        name="Qwen9-72B-U3",
        assertion_text="Qwen9-72B-U3 API now live on provider B",
        post_id=p2.pk,
        novelty="availability_update",
        category="model-llm",
        brand_id=brand.nickname,
    )
    f2["version"] = "9"  # version set on one side only -> must not reject!
    matched = find_existing_release_dossier(f2, post=p2, brand_id=brand.nickname)
    assert str(matched) == expected_did


def test_u4_dispatch_if_enabled_coalesces_on_commit_calls(settings):
    """U4 call-chain: 25 calls to _dispatch_if_enabled for the same job in one atomic block fire 1 Celery task."""
    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    ds, _ = DataSource.objects.get_or_create(pk="hf", defaults={"display_name": "Hugging Face"})
    job = CollectionJob.objects.create(
        job_key="release-hf-search:u4-coalesce-test",
        source=ds,
        purpose="catalog",
        operation="hf_search",
        mode="manual",
        definition={"query": "u4-coalesce-test"},
        definition_sha256="a" * 64,
    )
    with patch("monitor.tasks.acquire_product_release.apply_async") as mock_apply:
        with transaction.atomic():
            for _ in range(25):
                _dispatch_if_enabled(job)
            assert mock_apply.call_count == 0
        assert mock_apply.call_count == 1
        assert mock_apply.call_args.kwargs["kwargs"] == {"job_id": str(job.pk)}


def test_u5_u6_relative_date_propagates_to_assertion_pulse_and_admin():
    """U5 + U6 call-chain: 'just released' & '今天正式发布' sync to pulse-assertion-v1, /pulse, and /admin."""
    launch_day = date(2026, 12, 12)
    post_dt = datetime(2026, 12, 12, 8, 30, tzinfo=UTC)
    assert _release_date_supported(
        "day", "2026-12-12", "Qwen team just released Qwen9-Ultra!", post_date=launch_day, novelty="new_release"
    ) is True
    assert _release_date_supported(
        "day", "2026-12-12", "阶跃星辰今天正式发布旗舰模型 Step 9", post_date=launch_day, novelty="new_release"
    ) is True
    assert _release_date_supported(
        "day", "2026-12-12", "Released Dec 12 with Apache 2.0 weights", post_date=launch_day, novelty="new_release"
    ) is True
    # Rumors/future teasers must stay unsupported
    assert _release_date_supported(
        "day", "2026-12-12", "Step 9 coming soon next week!", post_date=launch_day, novelty="new_release"
    ) is False

    # End-to-end persistence: extractor leaves precision='unknown' -> dossier writer recovers AND propagates to pulse-assertion-v1:!
    brand, _ = Brand.objects.get_or_create(nickname="stepfun_u5", defaults={"display_name": "StepFun U5"})
    post = Post.objects.create(
        tweet_id="u5_step9_post",
        text="StepFun just released Step-9-Pro!",
        created_at=post_dt,
        fetched_at=post_dt,
    )
    PostBrand.objects.create(post=post, brand=brand)
    finding = _make_finding(
        key="7" * 64,
        name="Step-9-Pro",
        assertion_text="StepFun just released Step-9-Pro!",
        post_id=post.pk,
        novelty="new_release",
        category="model-llm",
        brand_id=brand.nickname,
        effective_precision="unknown",
        effective_date=None,
    )
    res = persist_classified_release_findings(
        source={"kind": "post", "id": post.pk},
        revision_id="8" * 64,
        content_fingerprint="9" * 64,
        extraction_version="model-release-extraction-v2",
        findings=[finding],
    )
    did = res["findings"][0]["dossier_id"]
    assertion_claim = EventDossierClaim.objects.get(
        event_dossier_source__event_dossier_id=did,
        scope_key__startswith="pulse-assertion-v1:",
    )
    assert assertion_claim.effective_precision == "day"
    assert assertion_claim.effective_date == launch_day

    # Verify /admin audit reflects U6 columns: post_created_at, date_sync='synced', dupes_7d=1, health split
    audit = pulse_audit_page(query="Step-9-Pro")
    matched_rows = [r for r in audit["rows"] if r["id"] == did]
    assert len(matched_rows) == 1
    row = matched_rows[0]
    assert row["supported_date"] == launch_day
    assert row["date_sync"] == "synced"
    assert row["post_created_at"] == post_dt
    assert row["dupes_7d"] == 1
    assert "count_24h_live" in audit["health"]
    assert "dup_branded_products" in audit["health"]
    assert "unreviewed_48h_count" in audit["health"]
