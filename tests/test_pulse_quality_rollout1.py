"""Regression tests for Rollout 1 (Pulse quality, dedup, matching, AA polish, feed filter)."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime

import pytest
from django.core.management import call_command
from django.urls import reverse

from core.artificial_analysis import (
    backfill_unlinked_observations,
    collect_artificial_analysis_snapshot,
)
from core.benchmark_metric_identity import register_definitions
from core.collection_jobs import register_job, set_job_state
from core.collection_state import claim_job, fenced_run, finish_run
from core.models import (
    Brand,
    CollectionObservation,
    CollectionRun,
    EventDossier,
    Post,
    PostBrand,
    Product,
)
from core.product_release_dossiers import persist_classified_release_findings
from core.publisher_accounts import resolve_company_brand_alias
from core.pulse_readers import release_page
from core.smart_matcher import identify_product, strip_hosted_speed_suffix


pytestmark = pytest.mark.django_db


def _hex64(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def _make_post(tweet_id: str, text: str, brand: Brand | None = None) -> Post:
    post = Post.objects.create(
        tweet_id=tweet_id,
        text=text,
        created_at=datetime(2026, 12, 10, 12, 0, tzinfo=UTC),
        fetched_at=datetime(2026, 12, 10, 12, 5, tzinfo=UTC),
    )
    if brand is not None:
        PostBrand.objects.create(post=post, brand=brand)
    return post


def _finding(
    *,
    key: str,
    name: str,
    novelty: str = "new_release",
    brand_id: str | None = None,
    category: str = "model-llm",
    excerpt: str = "Announcing our new model today.",
) -> dict:
    return {
        "finding_key": _hex64(key),
        "observed_name": name,
        "version": None,
        "variant": None,
        "category": category,
        "novelty": novelty,
        "brand_id": brand_id,
        "brand_candidate_id": None,
        "candidate_repo_id": None,
        "assertions": [
            {
                "claim_kind": "release_report",
                "assertion_text": f"{name} released",
                "source_excerpt": excerpt,
                "source_locator": None,
                "access_channel": None,
                "effective_precision": "day",
                "event_timezone": None,
                "effective_at": None,
                "effective_date": "2026-12-10",
                "effective_year": None,
                "effective_month": None,
                "not_before": None,
                "not_after": None,
            }
        ],
    }


def test_dedup_new_release_attaches_to_existing_dossier():
    """Item #1: Repeated new_release posts for the same offering reuse one EventDossier."""
    brand, _ = Brand.objects.get_or_create(nickname="qwen", defaults={"display_name": "Qwen"})
    p1 = _make_post("9001001", "Qwen-SVG is officially released today!", brand)
    p2 = _make_post("9001002", "Checking out Qwen-SVG, just launched today!", brand)

    res1 = persist_classified_release_findings(
        source={"kind": "post", "id": p1.pk},
        revision_id=_hex64("rev-1"),
        content_fingerprint=_hex64("fp-1"),
        extraction_version="test-v1",
        findings=[_finding(key="k1", name="Qwen-SVG", brand_id="qwen", excerpt="Qwen-SVG is officially released today!")],
    )
    res2 = persist_classified_release_findings(
        source={"kind": "post", "id": p2.pk},
        revision_id=_hex64("rev-2"),
        content_fingerprint=_hex64("fp-2"),
        extraction_version="test-v1",
        findings=[_finding(key="k2", name="Qwen-SVG", brand_id="qwen", excerpt="Checking out Qwen-SVG, just launched today!")],
    )
    d1 = res1["findings"][0]["dossier_id"]
    d2 = res2["findings"][0]["dossier_id"]
    assert d1 == d2
    dossier = EventDossier.objects.get(pk=d1)
    assert dossier.sources.count() == 2


def test_resolve_company_brand_alias_and_repoint_command():
    """Item #2: Company names & Chinese aliases resolve to tracked brands; command repoints stranded products."""
    qwen, _ = Brand.objects.get_or_create(nickname="qwen", defaults={"display_name": "Qwen"})
    Brand.objects.get_or_create(nickname="hunyuan", defaults={"display_name": "Hunyuan"})
    shadow_ali, _ = Brand.objects.get_or_create(nickname="alibaba", defaults={"display_name": "Alibaba"})
    shadow_zh, _ = Brand.objects.get_or_create(nickname="publisher-c91b9628dfcb4787", defaults={"display_name": "阿里"})
    _make_post("9002001", "Qwen post", qwen)

    assert resolve_company_brand_alias("Alibaba") == "qwen"
    assert resolve_company_brand_alias("阿里") == "qwen"
    assert resolve_company_brand_alias("腾讯") == "hunyuan"

    prod1 = Product.objects.create(display_name="Qwen-SVG", brand=shadow_ali)
    prod2 = Product.objects.create(display_name="Qwen4-35B-A3B", brand=shadow_zh)

    call_command("repoint_pulse_quality")

    prod1.refresh_from_db()
    prod2.refresh_from_db()
    assert prod1.brand_id == "qwen"
    assert prod2.brand_id == "qwen"


def test_aa_creator_matching_refresh_counter_and_opencode_backfill():
    """Items #3, #4, #5: Creator->brand disambiguation, same-day refresh counter, and OpenCode backfill."""
    qwen, _ = Brand.objects.get_or_create(nickname="qwen", defaults={"display_name": "Qwen"})
    deepseek, _ = Brand.objects.get_or_create(nickname="deepseek", defaults={"display_name": "DeepSeek"})
    p_qwen = Product.objects.create(display_name="Qwen4-35B-A3B", brand=qwen)
    p_ds = Product.objects.create(display_name="DeepSeek-V4.1-Flash", brand=deepseek)

    def fake_fetch(url, api_key):
        if "/language/" in url:
            return {
                "data": [
                    {
                        "id": "aa-qwen4",
                        "slug": "qwen4-35b-a3b-instruct",
                        "name": "Qwen4 35B A3B (Non-reasoning)",
                        "model_creator": {"name": "Alibaba"},
                        "evaluations": {"artificial_analysis_intelligence_index": 72.4},
                        "pricing": {"price_1m_output_tokens": 0.4},
                        "performance_v3": {"mean_output_tokens_per_second": 95.0},
                    }
                ],
                "pagination": {"has_more": False},
            }
        return {"data": []}

    now = datetime(2026, 12, 11, 2, 0, tzinfo=UTC)
    r1 = collect_artificial_analysis_snapshot(api_key="test-key", now=now, fetch_json=fake_fetch, include_media=False)
    assert r1["observations_written"] == 1
    assert r1["matched_products"] == 1
    obs = CollectionObservation.objects.get(run__job__source_id="artificial_analysis")
    assert obs.product_id == p_qwen.pk

    # Second same-day sweep refreshes in place and must report non-zero success_count!
    r2 = collect_artificial_analysis_snapshot(
        api_key="test-key",
        now=datetime(2026, 12, 11, 8, 0, tzinfo=UTC),
        fetch_json=fake_fetch,
        include_media=False,
    )
    assert r2["observations_written"] == 0
    assert r2["observations_refreshed"] == 1
    latest_run = CollectionRun.objects.filter(job__source_id="artificial_analysis").order_by("-started_at").first()
    assert latest_run.success_count == 1

    # Item #5: Unlinked observation backfill (exact org/model match links; dated checkpoint does NOT falsely fold)
    oc_obs1 = CollectionObservation.objects.create(
        run=latest_run,
        product_id=None,
        source_identifier="deepseek/deepseek-v4.1-flash",
        source_subject_kind="model",
        observation_kind="publication_row",
        status="ok",
        observed_at=now,
        observation_key=_hex64("oc-test-1"),
    )
    oc_obs2 = CollectionObservation.objects.create(
        run=latest_run,
        product_id=None,
        source_identifier="deepseek/deepseek-v4.1-flash-0528",
        source_subject_kind="model",
        observation_kind="publication_row",
        status="ok",
        observed_at=now,
        observation_key=_hex64("oc-test-2"),
    )

    bf = backfill_unlinked_observations(source_ids=("artificial_analysis", "opencode"))
    assert bf["rows_updated"] == 1
    oc_obs1.refresh_from_db()
    oc_obs2.refresh_from_db()
    assert oc_obs1.product_id == p_ds.pk
    assert oc_obs2.product_id is None


def test_hosted_speed_tier_variant_maps_to_base_product_as_update():
    """Item #7: Hosted speed-tier suffix (Ultra Fast) matches base Product and normalizes to availability_update."""
    ds, _ = Brand.objects.get_or_create(nickname="deepseek", defaults={"display_name": "DeepSeek"})
    base_prod = Product.objects.create(display_name="DeepSeek-V4.1-Flash", brand=ds)

    assert strip_hosted_speed_suffix("DeepSeek V4.1 Flash Ultra Fast") == "DeepSeek V4.1 Flash"
    assert strip_hosted_speed_suffix("DeepSeek V4.1 Flash") is None
    assert strip_hosted_speed_suffix("GPT-4 Turbo") is None  # distinct model suffix preserved

    res = identify_product(
        "DeepSeek V4.1 Flash Ultra Fast",
        finding={"brand_id": "deepseek", "category": "model-llm", "novelty": "new_release", "candidate_repo_id": None},
    )
    assert res.status == "matched"
    assert res.product_id == base_prod.pk

    post = _make_post("9003001", "DeepSeek V4.1 Flash Ultra Fast is now live on OpenCode!", ds)
    persisted = persist_classified_release_findings(
        source={"kind": "post", "id": post.pk},
        revision_id=_hex64("rev-uf"),
        content_fingerprint=_hex64("fp-uf"),
        extraction_version="test-v1",
        findings=[
            _finding(
                key="k-uf",
                name="DeepSeek V4.1 Flash Ultra Fast",
                novelty="new_release",
                brand_id="deepseek",
                excerpt="DeepSeek V4.1 Flash Ultra Fast is now live on OpenCode!",
            )
        ],
    )
    page = release_page(kind="update")
    ids = [e["id"] for e in page["entries"]]
    assert persisted["findings"][0]["dossier_id"] in ids


def test_pulse_feed_filter_tabs_and_arl_asterisk(client):
    """Items #6 & #8: /pulse supports ?kind=all|new|update and renders AI Ranking Lab* labels."""
    ds, _ = Brand.objects.get_or_create(nickname="deepseek", defaults={"display_name": "DeepSeek"})
    p_new = _make_post("9004001", "DeepSeek V5 launched!", ds)
    p_upd = _make_post("9004002", "DeepSeek V4.1 now on OpenCode!", ds)

    r_new = persist_classified_release_findings(
        source={"kind": "post", "id": p_new.pk},
        revision_id=_hex64("rev-n1"),
        content_fingerprint=_hex64("fp-n1"),
        extraction_version="test-v1",
        findings=[_finding(key="kn1", name="DeepSeek V5", novelty="new_release", brand_id="deepseek", excerpt="DeepSeek V5 launched!")],
    )
    r_upd = persist_classified_release_findings(
        source={"kind": "post", "id": p_upd.pk},
        revision_id=_hex64("rev-u1"),
        content_fingerprint=_hex64("fp-u1"),
        extraction_version="test-v1",
        findings=[_finding(key="ku1", name="DeepSeek V4.1", novelty="availability_update", brand_id="deepseek", excerpt="DeepSeek V4.1 now on OpenCode!")],
    )

    d_new = r_new["findings"][0]["dossier_id"]
    d_upd = r_upd["findings"][0]["dossier_id"]
    all_ids = [e["id"] for e in release_page(kind="all")["entries"]]
    new_ids = [e["id"] for e in release_page(kind="new")["entries"]]
    upd_ids = [e["id"] for e in release_page(kind="update")["entries"]]

    assert d_new in all_ids
    assert d_upd in all_ids
    assert d_new in new_ids
    assert d_upd not in new_ids
    assert d_upd in upd_ids
    assert d_new not in upd_ids

    resp_all = client.get(reverse("pulse"), secure=True)
    assert resp_all.status_code == 200
    html = resp_all.content.decode()
    assert 'data-filter-kind="all"' in html
    assert 'data-filter-kind="new"' in html
    assert 'data-filter-kind="update"' in html

    resp_upd = client.get(reverse("pulse") + "?kind=update", secure=True)
    assert resp_upd.status_code == 200
    assert d_upd in resp_upd.content.decode()
    assert d_new not in resp_upd.content.decode()


def test_multi_company_brand_does_not_misresolve_and_repointed_shadow_brand_keeps_chart():
    """Multi-company BrandCompany guard (meituan != mimo) + repointed alibaba->qwen keeps chart & timeline."""
    from datetime import date

    from core.event_dossiers import add_claim
    from core.models import BrandCompany, Company
    from core.release_chart_handoff import resolve_pulse_chart_release

    qwen, _ = Brand.objects.get_or_create(nickname="qwen", defaults={"display_name": "Qwen"})
    shadow_ali, _ = Brand.objects.get_or_create(nickname="alibaba", defaults={"display_name": "Alibaba"})
    mimo, _ = Brand.objects.get_or_create(nickname="mimo", defaults={"display_name": "Xiaomi MiMo"})
    meituan_brand, _ = Brand.objects.get_or_create(nickname="meituan", defaults={"display_name": "Meituan"})
    co_meituan, _ = Company.objects.get_or_create(nickname="meituan")
    co_xiaomi, _ = Company.objects.get_or_create(nickname="xiaomi")
    BrandCompany.objects.get_or_create(brand=mimo, company=co_meituan)
    BrandCompany.objects.get_or_create(brand=mimo, company=co_xiaomi)
    _make_post("9005001", "Qwen post", qwen)
    _make_post("9005002", "MiMo post", mimo)

    # Dirty multi-company BrandCompany row must NOT map Meituan -> mimo!
    assert resolve_company_brand_alias("Meituan") is None
    longcat = Product.objects.create(display_name="LongCat-2.0", brand=meituan_brand)

    # Repointed Qwen-SVG product retains immutable alibaba claims yet stays chart- & timeline-qualified.
    qwen_svg = Product.objects.create(display_name="Qwen-SVG", brand=shadow_ali)
    post = _make_post("9005003", "Alibaba released Qwen-SVG on 2026-12-10!", qwen)
    fkey = _hex64("k-qwen-svg")
    res = persist_classified_release_findings(
        source={"kind": "post", "id": post.pk},
        revision_id=_hex64("rev-qwen-svg"),
        content_fingerprint=_hex64("fp-qwen-svg"),
        extraction_version="test-v1",
        findings=[_finding(key="k-qwen-svg", name="Qwen-SVG", brand_id="alibaba", excerpt="Alibaba released Qwen-SVG on 2026-12-10!")],
    )["findings"][0]
    ver_hash = _hex64("ver-qwen-svg")
    add_claim(
        res["source_id"],
        claim_kind="release_context",
        scope_key=f"pulse-self-identity-v1:{fkey}",
        assertion_text="Smart-Matcher identified Qwen-SVG",
        source_excerpt="Alibaba released Qwen-SVG on 2026-12-10!",
        extraction_version="pulse-product-identity-v1",
        source_archive_id=res["archive_id"],
        reported_product_id=qwen_svg.pk,
        reported_brand_id="alibaba",
    )
    add_claim(
        res["source_id"],
        claim_kind="release_context",
        scope_key=f"pulse-event-member-v1:{fkey}:{ver_hash}",
        assertion_text="P2 member",
        source_excerpt="Alibaba released Qwen-SVG on 2026-12-10!",
        extraction_version="pulse-event-identity-v1",
        source_archive_id=res["archive_id"],
        reported_product_id=qwen_svg.pk,
    )

    call_command("repoint_pulse_quality")
    qwen_svg.refresh_from_db()
    longcat.refresh_from_db()
    assert qwen_svg.brand_id == "qwen"
    assert longcat.brand_id == "meituan"

    handoff = resolve_pulse_chart_release(res["dossier_id"])
    assert handoff.brand_id == "qwen"
    assert handoff.date == date(2026, 12, 10)
    entry = next(e for e in release_page()["entries"] if e["id"] == res["dossier_id"])
    assert entry["brand"]["id"] == "qwen"
    assert entry["timeline_date"] == date(2026, 12, 10)


def test_dedup_category_other_with_deep_history_and_bare_name_waves():
    """Verify category='other' catalog Products (>25 stale history) and 72h bare-name waves deduplicate cleanly."""
    from datetime import timedelta

    from core.event_dossiers import add_claim, attach_source, create_dossier, identity_key

    mm, _ = Brand.objects.get_or_create(nickname="minimax", defaults={"display_name": "MiniMax"})
    apple, _ = Brand.objects.get_or_create(nickname="apple-test", defaults={"display_name": "AppleTest"})
    mflash = Product.objects.create(display_name="MFlashKV", brand=mm)

    # Seed 28 older incompatible availability_update dossiers for MFlashKV (exceeding the [:25] slice).
    old_ts = datetime(2026, 8, 1, 12, 0, tzinfo=UTC)
    stale_ids = set()
    for i in range(28):
        p = Post.objects.create(
            tweet_id=f"90060{i:02d}",
            text=f"Old MFlashKV update {i}",
            created_at=old_ts + timedelta(days=i * 4),
        )
        Post.objects.filter(pk=p.pk).update(fetched_at=old_ts + timedelta(days=i * 4))
        p.refresh_from_db()
        res_old = persist_classified_release_findings(
            source={"kind": "post", "id": p.pk},
            revision_id=_hex64(f"rev-stale-{i}"),
            content_fingerprint=_hex64(f"fp-stale-{i}"),
            extraction_version="test-v1",
            findings=[
                _finding(
                    key=f"stale-{i}",
                    name="MFlashKV",
                    novelty="availability_update",
                    category="other",
                    brand_id="minimax",
                    excerpt=p.text,
                )
            ],
        )["findings"][0]
        stale_ids.add(res_old["dossier_id"])
        add_claim(
            res_old["source_id"],
            claim_kind="release_context",
            scope_key=f"pulse-self-identity-v1:{_hex64(f'stale-{i}')}",
            assertion_text="Old identity",
            source_excerpt=p.text,
            extraction_version="pulse-product-identity-v1",
            source_archive_id=res_old["archive_id"],
            reported_product_id=mflash.pk,
            reported_brand_id="minimax",
        )
    assert len(stale_ids) == 28

    # Two new category='other' findings with finding.brand_id=None (resolved via PostBrand -> minimax)
    # must collapse onto one single fresh dossier (not any of the 28 stale incompatible ones)!
    p1 = _make_post("9006101", "MiniMax open-sourced MFlashKV today!", mm)
    p2 = _make_post("9006102", "Checking out MiniMax MFlashKV benchmarks!", mm)
    r1 = persist_classified_release_findings(
        source={"kind": "post", "id": p1.pk},
        revision_id=_hex64("rev-mf1"),
        content_fingerprint=_hex64("fp-mf1"),
        extraction_version="test-v1",
        findings=[_finding(key="k-mf1", name="MFlashKV", category="other", brand_id=None, excerpt="MiniMax open-sourced MFlashKV today!")],
    )
    assert r1["findings"][0]["dossier_id"] not in stale_ids
    # Attach product identity on r1 (simulating P2 resolution before p2 arrives)
    add_claim(
        r1["findings"][0]["source_id"],
        claim_kind="release_context",
        scope_key=f"pulse-self-identity-v1:{_hex64('k-mf1')}",
        assertion_text="Smart-Matcher MFlashKV",
        source_excerpt="MiniMax open-sourced MFlashKV today!",
        extraction_version="pulse-product-identity-v1",
        source_archive_id=r1["findings"][0]["archive_id"],
        reported_product_id=mflash.pk,
        reported_brand_id="minimax",
    )
    r2 = persist_classified_release_findings(
        source={"kind": "post", "id": p2.pk},
        revision_id=_hex64("rev-mf2"),
        content_fingerprint=_hex64("fp-mf2"),
        extraction_version="test-v1",
        findings=[_finding(key="k-mf2", name="MFlashKV", category="other", brand_id=None, excerpt="Checking out MiniMax MFlashKV benchmarks!")],
    )
    assert r2["findings"][0]["dossier_id"] == r1["findings"][0]["dossier_id"]

    # Bare name wave ("Muse") collapses within 72h via Pass 2b and does NOT merge into a >72h dossier!
    pm_old = Post.objects.create(
        tweet_id="9006200",
        text="Muse mentioned weeks ago!",
        created_at=datetime(2026, 11, 20, 12, 0, tzinfo=UTC),
    )
    Post.objects.filter(pk=pm_old.pk).update(fetched_at=datetime(2026, 11, 20, 12, 5, tzinfo=UTC))
    pm_old.refresh_from_db()
    rm_old = persist_classified_release_findings(
        source={"kind": "post", "id": pm_old.pk},
        revision_id=_hex64("rev-muse0"),
        content_fingerprint=_hex64("fp-muse0"),
        extraction_version="test-v1",
        findings=[_finding(key="k-muse0", name="Muse", brand_id=None, excerpt="Muse mentioned weeks ago!")],
    )
    pm1 = _make_post("9006201", "Muse is launching today!", None)
    pm2 = _make_post("9006202", "Everyone is talking about Muse!", None)
    rm1 = persist_classified_release_findings(
        source={"kind": "post", "id": pm1.pk},
        revision_id=_hex64("rev-muse1"),
        content_fingerprint=_hex64("fp-muse1"),
        extraction_version="test-v1",
        findings=[_finding(key="k-muse1", name="Muse", brand_id=None, excerpt="Muse is launching today!")],
    )
    rm2 = persist_classified_release_findings(
        source={"kind": "post", "id": pm2.pk},
        revision_id=_hex64("rev-muse2"),
        content_fingerprint=_hex64("fp-muse2"),
        extraction_version="test-v1",
        findings=[_finding(key="k-muse2", name="Muse", brand_id=None, excerpt="Everyone is talking about Muse!")],
    )
    assert rm1["findings"][0]["dossier_id"] != rm_old["findings"][0]["dossier_id"]
    assert rm1["findings"][0]["dossier_id"] == rm2["findings"][0]["dossier_id"]

    # Unbranded M4 collapses with unbranded M4, NOT with MiniMax M4 or AppleTest M4, and NOT across >72h!
    # Also verify branded M4 STILL collapses after a provisional intake review (product_key=None)!
    from core.event_dossiers import ClaimDecision, ProductReleaseInput, complete_review
    from django.utils import timezone as dj_tz

    p_m4_a = _make_post("9006301", "M4 just dropped!", None)
    p_m4_b = _make_post("9006302", "Testing M4 right now!", None)
    p_m4_mm = _make_post("9006303", "MiniMax M4 just dropped!", mm)
    p_m4_mm2 = _make_post("9006306", "MiniMax M4 speed test!", mm)
    p_m4_ap = _make_post("9006304", "AppleTest M4 just dropped!", apple)
    p_m4_old = Post.objects.create(
        tweet_id="9006305",
        text="M4 dropped last week!",
        created_at=datetime(2026, 12, 1, 12, 0, tzinfo=UTC),
    )
    Post.objects.filter(pk=p_m4_old.pk).update(fetched_at=datetime(2026, 12, 1, 12, 5, tzinfo=UTC))
    p_m4_old.refresh_from_db()

    d_m4_a = persist_classified_release_findings(
        source={"kind": "post", "id": p_m4_a.pk},
        revision_id=_hex64("rev-m4a"),
        content_fingerprint=_hex64("fp-m4a"),
        extraction_version="test-v1",
        findings=[_finding(key="k-m4a", name="M4", brand_id=None, excerpt="M4 just dropped!")],
    )["findings"][0]["dossier_id"]
    d_m4_b = persist_classified_release_findings(
        source={"kind": "post", "id": p_m4_b.pk},
        revision_id=_hex64("rev-m4b"),
        content_fingerprint=_hex64("fp-m4b"),
        extraction_version="test-v1",
        findings=[_finding(key="k-m4b", name="M4", brand_id=None, excerpt="Testing M4 right now!")],
    )["findings"][0]["dossier_id"]
    res_m4_mm = persist_classified_release_findings(
        source={"kind": "post", "id": p_m4_mm.pk},
        revision_id=_hex64("rev-m4mm"),
        content_fingerprint=_hex64("fp-m4mm"),
        extraction_version="test-v1",
        findings=[_finding(key="k-m4mm", name="M4", brand_id="minimax", excerpt="MiniMax M4 just dropped!")],
    )["findings"][0]
    d_m4_mm = res_m4_mm["dossier_id"]
    # Simulate machine provisional intake review (product_key=None) before the second branded post arrives.
    complete_review(
        d_m4_mm,
        expected_current_review_id=None,
        display_title="M4",
        review_state="provisional",
        evidence_cutoff_at=dj_tz.now(),
        method_version="pulse-intake-review-v1",
        actor="pulse-intake-review-v1",
        reason="Machine provisional intake review",
        claims=[ClaimDecision(res_m4_mm["anchor_claim_id"], "accepted", "Provisional")],
        product_release=ProductReleaseInput(observed_name="M4", product_key=None),
    )
    d_m4_mm2 = persist_classified_release_findings(
        source={"kind": "post", "id": p_m4_mm2.pk},
        revision_id=_hex64("rev-m4mm2"),
        content_fingerprint=_hex64("fp-m4mm2"),
        extraction_version="test-v1",
        findings=[_finding(key="k-m4mm2", name="M4", brand_id="minimax", excerpt="MiniMax M4 speed test!")],
    )["findings"][0]["dossier_id"]
    d_m4_ap = persist_classified_release_findings(
        source={"kind": "post", "id": p_m4_ap.pk},
        revision_id=_hex64("rev-m4ap"),
        content_fingerprint=_hex64("fp-m4ap"),
        extraction_version="test-v1",
        findings=[_finding(key="k-m4ap", name="M4", brand_id="apple-test", excerpt="AppleTest M4 just dropped!")],
    )["findings"][0]["dossier_id"]
    d_m4_old = persist_classified_release_findings(
        source={"kind": "post", "id": p_m4_old.pk},
        revision_id=_hex64("rev-m4old"),
        content_fingerprint=_hex64("fp-m4old"),
        extraction_version="test-v1",
        findings=[_finding(key="k-m4old", name="M4", brand_id=None, excerpt="M4 dropped last week!")],
    )["findings"][0]["dossier_id"]

    assert d_m4_a == d_m4_b
    assert d_m4_mm == d_m4_mm2
    assert len({d_m4_a, d_m4_mm, d_m4_ap, d_m4_old}) == 4

    # Generic short lowercase prose descriptions must NEVER collapse in Pass 2b.
    p_prose1 = _make_post("9006401", "Company unveiled a new AI model today", None)
    p_prose2 = _make_post("9006402", "Another startup teased a new AI model", None)
    d_prose1 = persist_classified_release_findings(
        source={"kind": "post", "id": p_prose1.pk},
        revision_id=_hex64("rev-pr1"),
        content_fingerprint=_hex64("fp-pr1"),
        extraction_version="test-v1",
        findings=[_finding(key="k-pr1", name="new AI model", brand_id=None, excerpt=p_prose1.text)],
    )["findings"][0]["dossier_id"]
    d_prose2 = persist_classified_release_findings(
        source={"kind": "post", "id": p_prose2.pk},
        revision_id=_hex64("rev-pr2"),
        content_fingerprint=_hex64("fp-pr2"),
        extraction_version="test-v1",
        findings=[_finding(key="k-pr2", name="new AI model", brand_id=None, excerpt=p_prose2.text)],
    )["findings"][0]["dossier_id"]
    assert d_prose1 != d_prose2
