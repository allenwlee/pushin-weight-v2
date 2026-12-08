"""End-to-end PostgreSQL call-chain regression tests for all five Goal 5C fresh-intake repairs."""

import hashlib
from datetime import date, datetime, timezone as dt_timezone

import pytest
from django.utils import timezone

from core import models
from core.product_identity import reconcile_product_release_events, resolve_saved_release_finding
from core.product_release_dossiers import persist_classified_release_findings
from core.product_release_reviews import issuer_company, qualified_product_name, record_intake_conclusion
from core.smart_matcher import follow_up_saved_finding

pytestmark = pytest.mark.django_db


def _ensure_taxonomy():
    models.DataSource.objects.get_or_create(pk="x", defaults={"display_name": "X", "enabled": True})
    models.DataSource.objects.get_or_create(pk="hf", defaults={"display_name": "Hugging Face", "enabled": True})
    models.Brand.objects.get_or_create(
        nickname="_unattributed", defaults={"display_name": "Unattributed", "is_sentinel": True}
    )


def _make_finding(*, key, name, assertion_text, post_id, category="model-other", novelty="new_release",
                  brand_id=None, version=None, variant=None, effective_precision="unknown", effective_date=None):
    return {
        "finding_key": hashlib.sha256(key.encode()).hexdigest(),
        "observed_name": name,
        "version": version,
        "variant": variant,
        "brand_id": brand_id,
        "brand_candidate_id": None,
        "candidate_repo_id": None,
        "category": category,
        "novelty": novelty,
        "assertions": [
            {
                "claim_kind": "availability" if novelty == "availability_update" else "announcement",
                "assertion_text": assertion_text,
                "source_excerpt": assertion_text,
                "source_locator": f"https://x.com/user/status/{post_id}",
                "effective_precision": effective_precision,
                "effective_date": effective_date,
                "effective_at": None,
                "effective_year": None,
                "effective_month": None,
                "event_timezone": None,
                "not_before": None,
                "not_after": None,
                "access_channel": None,
            }
        ],
    }


def _persist_one(post, finding, *, fp):
    res = persist_classified_release_findings(
        source={"kind": "post", "id": post.pk},
        revision_id=fp,
        content_fingerprint=fp,
        findings=[finding],
        extraction_version="pulse-classified-findings-v1:test",
    )
    return res["findings"][0]["anchor_claim_id"]


def test_fix1_nameless_sentence_listicle_and_casual_reply_never_write_provisional_cards():
    _ensure_taxonomy()
    now = datetime(2026, 12, 8, 10, 15, tzinfo=dt_timezone.utc)

    # 1. Empty observed_name must NOT fall back to full-sentence assertion_text
    p_sent = models.Post.objects.create(
        tweet_id="g5c-sentence-1",
        text="Strata 是个开源推理引擎，一键安装，英特尔、AMD、英伟达、苹果芯片全支持",
        created_at=now,
        fetched_at=now,
    )
    f_sent = _make_finding(
        key="k-sent-1",
        name=None,
        assertion_text="Strata 是个开源推理引擎，一键安装，英特尔、AMD、英伟达、苹果芯片全支持",
        post_id=p_sent.pk,
        category="other",
    )
    anc_sent = _persist_one(p_sent, f_sent, fp="a" * 64)
    resolve_saved_release_finding(claim_id=anc_sent)
    claim_sent = models.EventDossierClaim.objects.get(pk=anc_sent)
    assert qualified_product_name(f_sent, claim_sent, product=None) == ""
    assert claim_sent.event_dossier_source.event_dossier.current_review_id is None

    # 2. Numbered listicle with availability_update must NOT publish provisional cards
    list_text = (
        "5 UNCENSORED AI MODELS UNDER 12GB (18+)\n"
        "1. Gemma-4-E4B-Uncensored -> small chat\n"
        "2. Qwen3.5-9B-Uncensored -> 9B chat\n"
        "3. WAN2.2 Rapid AIO NSFW -> video"
    )
    p_list = models.Post.objects.create(tweet_id="g5c-list-1", text=list_text, created_at=now, fetched_at=now)
    f_list = _make_finding(
        key="k-list-1",
        name="Qwen3.5-9B-Uncensored",
        assertion_text="2. Qwen3.5-9B-Uncensored -> 9B chat",
        post_id=p_list.pk,
        category="model-llm",
        novelty="availability_update",
    )
    anc_list = _persist_one(p_list, f_list, fp="b" * 64)
    resolve_saved_release_finding(claim_id=anc_list)
    assert models.EventDossierClaim.objects.get(pk=anc_list).event_dossier_source.event_dossier.current_review_id is None

    # 3. Casual usage reply must NOT publish a provisional card
    p_reply = models.Post.objects.create(
        tweet_id="g5c-reply-1",
        text="@VitalikButerin Yeah, I used Qwen 3.8 flash hosted locally and it works fast.",
        in_reply_to_id="999999",
        created_at=now,
        fetched_at=now,
    )
    f_reply = _make_finding(
        key="k-reply-1",
        name="Qwen 3.8 flash",
        assertion_text="Yeah, I used Qwen 3.8 flash hosted locally",
        post_id=p_reply.pk,
        category="model-llm",
        novelty="availability_update",
    )
    anc_reply = _persist_one(p_reply, f_reply, fp="c" * 64)
    resolve_saved_release_finding(claim_id=anc_reply)
    assert models.EventDossierClaim.objects.get(pk=anc_reply).event_dossier_source.event_dossier.current_review_id is None


def test_fix1_third_party_host_is_never_attributed_as_brand_or_issuer():
    _ensure_taxonomy()
    now = datetime(2026, 12, 8, 10, 20, tzinfo=dt_timezone.utc)
    renoise_co, _ = models.Company.objects.get_or_create(nickname="renoise")
    renoise_brand, _ = models.Brand.objects.get_or_create(nickname="renoise", defaults={"display_name": "Renoise"})
    models.BrandCompany.objects.get_or_create(brand=renoise_brand, company=renoise_co)

    p = models.Post.objects.create(
        tweet_id="g5c-happywan-host",
        text="前几天刷屏的盲测榜首 Black Falcon，今天正式定名 HappyWan 上线 Renoise 了。",
        created_at=now,
        fetched_at=now,
    )
    models.PostBrand.objects.create(post=p, brand=renoise_brand)
    f = _make_finding(
        key="k-hw-host",
        name="HappyWan",
        assertion_text="今天正式定名 HappyWan 上线 Renoise 了",
        post_id=p.pk,
        category="model-other",
    )
    anc = _persist_one(p, f, fp="d" * 64)
    claim = models.EventDossierClaim.objects.get(pk=anc)
    assert claim.reported_brand_id is None
    assert issuer_company(None, f, anchor=claim) is None


def test_fix2_same_name_dossiers_merge_while_distinct_categories_stay_separate():
    _ensure_taxonomy()
    now = datetime(2026, 12, 8, 10, 25, tzinfo=dt_timezone.utc)
    a1 = models.Account.objects.create(data_source_id="x", external_identifier="u1", normalized_handle="u1")
    a2 = models.Account.objects.create(data_source_id="x", external_identifier="u2", normalized_handle="u2")
    a3 = models.Account.objects.create(data_source_id="x", external_identifier="u3", normalized_handle="u3")

    p1 = models.Post.objects.create(
        tweet_id="g5c-strata-m1", author=a1,
        text="At NeurIPS, NVIDIA presented STRATA, an open climate model.", created_at=now, fetched_at=now,
    )
    p2 = models.Post.objects.create(
        tweet_id="g5c-strata-m2", author=a2,
        text="NVIDIA published STRATA weights and code for global weather simulation.", created_at=now, fetched_at=now,
    )
    p_sw = models.Post.objects.create(
        tweet_id="g5c-strata-sw", author=a3,
        text="Strata is a local inference engine on GitHub.", created_at=now, fetched_at=now,
    )
    anc1 = _persist_one(p1, _make_finding(key="k-st1", name="STRATA", assertion_text="NVIDIA presented STRATA climate model.", post_id=p1.pk, category="model-other"), fp="1" * 64)
    anc2 = _persist_one(p2, _make_finding(key="k-st2", name="STRATA", assertion_text="NVIDIA published STRATA weights and code.", post_id=p2.pk, category="model-other"), fp="2" * 64)
    anc_sw = _persist_one(p_sw, _make_finding(key="k-stsw", name="Strata", assertion_text="Strata local inference engine released.", post_id=p_sw.pk, category="harness"), fp="3" * 64)

    resolve_saved_release_finding(claim_id=anc1)
    resolve_saved_release_finding(claim_id=anc2)
    resolve_saved_release_finding(claim_id=anc_sw)

    rec = reconcile_product_release_events(claim_id=anc2, candidate_limit=20, claim_limit=50, max_merges=5, max_seconds=5)
    assert rec["status"] == "merged"
    d1 = models.EventDossierClaim.objects.get(pk=anc1).event_dossier_source.event_dossier
    d2 = models.EventDossierClaim.objects.get(pk=anc2).event_dossier_source.event_dossier
    d_sw = models.EventDossierClaim.objects.get(pk=anc_sw).event_dossier_source.event_dossier
    d1.refresh_from_db()
    d2.refresh_from_db()
    d_sw.refresh_from_db()
    assert (d2.merged_into_id == d1.pk) or (d1.merged_into_id == d2.pk)
    assert d_sw.merged_into_id is None


def test_fix3_corroborated_and_repo_releases_resolve_product_and_duplicate_issuer_aliases():
    _ensure_taxonomy()
    now = datetime(2026, 12, 8, 10, 30, tzinfo=dt_timezone.utc)
    # Duplicate-alias company entries like production inclusion_ai + inclusionai
    co1, _ = models.Company.objects.get_or_create(nickname="inclusion_ai")
    co2, _ = models.Company.objects.get_or_create(nickname="inclusionai")
    inc_brand, _ = models.Brand.objects.get_or_create(nickname="inclusionai", defaults={"display_name": "InclusionAI"})
    models.BrandCompany.objects.get_or_create(brand=inc_brand, company=co1)
    models.BrandCompany.objects.get_or_create(brand=inc_brand, company=co2)

    # HF URL resolves brand from HF owner and duplicate issuer alias collapses cleanly (R8 keeps HF repo on exact path)
    p_ling = models.Post.objects.create(
        tweet_id="g5c-ling-hf",
        text="蚂蚁百灵开源了 Ling-3.2-flash：MIT 许可，权重在 Hugging Face。",
        entities={"urls": [{"expanded_url": "https://huggingface.co/inclusionAI/Ling-3.2-flash"}]},
        created_at=now,
        fetched_at=now,
    )
    f_ling = _make_finding(
        key="k-ling-1",
        name="Ling-3.2-flash",
        assertion_text="蚂蚁百灵开源了 Ling-3.2-flash：MIT 许可",
        post_id=p_ling.pk,
        category="model-llm",
    )
    anc_ling = _persist_one(p_ling, f_ling, fp="4" * 64)
    claim_ling = models.EventDossierClaim.objects.get(pk=anc_ling)
    assert claim_ling.reported_brand_id == "inclusionai"
    resolve_saved_release_finding(claim_id=anc_ling)
    detail = models.ProductReleaseDetail.objects.get(
        review_id=claim_ling.event_dossier_source.event_dossier.current_review_id
    )
    assert detail.release_issuer_company_id == "inclusionai"

    # Primary GitHub repo creates canonical Product; hardware (other) must NOT create a MeasurementSubject
    p_hw = models.Post.objects.create(
        tweet_id="g5c-pinky-gh",
        text="Pinky is an open-source phone-control MCP agent.",
        entities={"urls": [{"expanded_url": "https://github.com/DIYgod/pinky"}]},
        created_at=now,
        fetched_at=now,
    )
    f_hw = _make_finding(
        key="k-pinky-1",
        name="Pinky",
        assertion_text="Pinky open-source phone-control MCP agent released.",
        post_id=p_hw.pk,
        category="other",
    )
    anc_hw = _persist_one(p_hw, f_hw, fp="5" * 64)
    hw_out = resolve_saved_release_finding(claim_id=anc_hw)
    assert hw_out["product_id"] is not None
    assert not models.MeasurementSubject.objects.filter(product__pk=hw_out["product_id"]).exists()


def test_fix4_effective_dates_extracted_conservatively_on_cjk_relative_and_multi_date_posts():
    _ensure_taxonomy()
    dec8 = datetime(2026, 12, 8, 10, 40, tzinfo=dt_timezone.utc)

    # CJK month-day: 12月7日 -> 2026-12-07
    p1 = models.Post.objects.create(
        tweet_id="g5c-date-cjk", text="12月7日，Meta宣布在欧盟推出个人AI智能体Muse。", created_at=dec8, fetched_at=dec8,
    )
    anc1 = _persist_one(p1, _make_finding(key="k-d1", name="Muse", assertion_text="12月7日，Meta宣布在欧盟推出个人AI智能体Muse。", post_id=p1.pk, category="agent"), fp="6" * 64)
    c1 = models.EventDossierClaim.objects.get(pk=anc1)
    assert c1.effective_precision == "day" and c1.effective_date == date(2026, 12, 7)

    # Relative yesterday: Depuis hier -> 2026-12-07
    p2 = models.Post.objects.create(
        tweet_id="g5c-date-fr", text="Depuis hier, Meta ouvre Muse dans toute l'UE.", created_at=dec8, fetched_at=dec8,
    )
    anc2 = _persist_one(p2, _make_finding(key="k-d2", name="Muse", assertion_text="Depuis hier, Meta ouvre Muse dans toute l'UE.", post_id=p2.pk, category="agent"), fp="7" * 64)
    c2 = models.EventDossierClaim.objects.get(pk=anc2)
    assert c2.effective_precision == "day" and c2.effective_date == date(2026, 12, 7)

    # Multi-date recap -> stays unknown (no guessing!)
    p3 = models.Post.objects.create(
        tweet_id="g5c-date-multi", text="NeDOは12月4日に論文、12月6日に簡易版コードが公開され、12月8日にHN入り。", created_at=dec8, fetched_at=dec8,
    )
    anc3 = _persist_one(p3, _make_finding(key="k-d3", name="NeDO", assertion_text="NeDOは12月4日に論文、12月6日に簡易版コードが公開され、12月8日にHN入り。", post_id=p3.pk, category="model-other"), fp="8" * 64)
    c3 = models.EventDossierClaim.objects.get(pk=anc3)
    assert c3.effective_precision == "unknown" and c3.effective_date is None


def test_fix5_open_weight_model_schedules_delayed_hf_recheck_job():
    _ensure_taxonomy()
    now = datetime(2026, 12, 8, 10, 45, tzinfo=dt_timezone.utc)
    nv_co, _ = models.Company.objects.get_or_create(nickname="nvidia")
    nv_brand, _ = models.Brand.objects.get_or_create(nickname="nvidia", defaults={"display_name": "NVIDIA"})
    nemo_brand, _ = models.Brand.objects.get_or_create(nickname="nemo_megatron", defaults={"display_name": "NVIDIA NeMo"})
    models.BrandCompany.objects.get_or_create(brand=nv_brand, company=nv_co)
    models.BrandCompany.objects.get_or_create(brand=nemo_brand, company=nv_co)
    models.Product.objects.create(
        display_name="Nemotron-Prior", brand=nemo_brand, repo_id="nvidia/Nemotron-Prior",
    )

    a1 = models.Account.objects.create(data_source_id="x", external_identifier="nva1", normalized_handle="nva1")
    a2 = models.Account.objects.create(data_source_id="x", external_identifier="nva2", normalized_handle="nva2")
    p1 = models.Post.objects.create(
        tweet_id="g5c-nc-1", author=a1,
        text="NVIDIA published open models at NeurIPS including Nemotron-Cascade on Hugging Face.",
        created_at=now, fetched_at=now,
    )
    p2 = models.Post.objects.create(
        tweet_id="g5c-nc-2", author=a2,
        text="NVIDIA's 14B Nemotron-Cascade open-weights reasoning model is now out.",
        created_at=now, fetched_at=now,
    )
    anc1 = _persist_one(p1, _make_finding(key="k-nc1", name="Nemotron-Cascade", assertion_text="NVIDIA published Nemotron-Cascade on Hugging Face.", post_id=p1.pk, category="model-llm"), fp="9" * 64)
    anc2 = _persist_one(p2, _make_finding(key="k-nc2", name="Nemotron-Cascade", assertion_text="NVIDIA's 14B Nemotron-Cascade open-weights reasoning model is out.", post_id=p2.pk, category="model-llm"), fp="e" * 64)
    out2 = resolve_saved_release_finding(claim_id=anc2)
    assert out2["product_id"] is not None
    gaps, job = follow_up_saved_finding(anc2, out2["product_id"])
    assert gaps["repository"][0] == "fillable"
    assert job is not None and job.job_key.startswith("release-hf-search:")
    assert models.EventDossierClaimCollectionJob.objects.filter(claim_id=anc2, job=job).exists()
