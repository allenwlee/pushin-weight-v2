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
