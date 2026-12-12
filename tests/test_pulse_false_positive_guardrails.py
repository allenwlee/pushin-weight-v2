"""PostgreSQL regression tests for Pulse's 3-outcome intake policy:
1. Block pure non-product junk (Layer 1 prompt + Layer 2 guardrails).
2. Exhaustive Smart-Matcher DB search & attachment for real post-launch/secondary evidence
   (same-company brands, canonical-over-mirror resolution, unbranded dossied products,
   pre-creation dossier lookup, and pulse-event-member-v1 merge markers).
3. Esoteric/uncataloged secondary mentions intentionally open a new EventDossier and
   surface on /pulse with a clear pending-details note (en & zh_Hans) until merged.
"""

import hashlib
from datetime import datetime, timedelta, timezone as dt_timezone
from unittest.mock import patch

import pytest

from core import models
from core.product_identity import (
    reconcile_product_release_events,
    resolve_saved_release_finding,
)
from core.product_release_dossiers import persist_classified_release_findings
from core.product_release_reviews import (
    non_release_intake_reason,
    record_intake_conclusion,
)
from core.pulse_readers import release_page
from core.smart_matcher import find_existing_release_dossier, identify_product
from core.targeted_extraction import _effective_prompt_version, _prompts
from monitor.pulse_views import _card

pytestmark = [pytest.mark.requires_postgres, pytest.mark.django_db(transaction=True)]


def _ensure_taxonomy():
    models.DataSource.objects.get_or_create(pk="x", defaults={"display_name": "X", "enabled": True})
    models.DataSource.objects.get_or_create(pk="hf", defaults={"display_name": "Hugging Face", "enabled": True})
    models.Brand.objects.get_or_create(
        nickname="_unattributed", defaults={"display_name": "Unattributed", "is_sentinel": True}
    )


def _make_finding(
    *,
    key,
    name,
    assertion_text,
    post_id,
    category="model-llm",
    novelty="new_release",
    brand_id=None,
    version=None,
    variant=None,
):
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
                "claim_kind": (
                    "availability"
                    if novelty == "availability_update"
                    else "release_report"
                    if novelty == "unresolved"
                    else "announcement"
                ),
                "assertion_text": assertion_text,
                "source_excerpt": assertion_text,
                "source_locator": f"https://x.com/user/status/{post_id}",
                "effective_precision": "unknown",
                "effective_date": None,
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
    return res["findings"][0]["dossier_id"], res["findings"][0]["anchor_claim_id"]


def _seed_brand_product(brand_nickname, display_name, *, company_nickname=None, repo_id=None, display_name_en=None):
    _ensure_taxonomy()
    brand = None
    if brand_nickname is not None:
        brand, _ = models.Brand.objects.get_or_create(
            nickname=brand_nickname,
            defaults={"display_name": display_name_en or brand_nickname.title(), "display_name_en": display_name_en or brand_nickname.title()},
        )
        if company_nickname:
            company, _ = models.Company.objects.get_or_create(nickname=company_nickname)
            models.BrandCompany.objects.get_or_create(brand=brand, company=company)
    product_type, _ = models.ProductType.objects.get_or_create(
        code="model-llm", defaults={"label": "Language model"}
    )
    product, _ = models.Product.objects.get_or_create(
        brand=brand,
        display_name=display_name,
        repo_id=repo_id,
        defaults={"product_type": product_type, "private": False, "disabled": False},
    )
    return brand, product


def test_layer1_prompt_blocks_only_pure_junk_and_preserves_secondary_evidence():
    _ensure_taxonomy()
    now = datetime(2026, 12, 9, 3, 0, tzinfo=dt_timezone.utc)
    post = models.Post.objects.create(
        tweet_id="fp-prompt-check-1",
        text="The UK AI Security Institute evaluated Kimi K3.1 Pro on three cyber ranges.",
        created_at=now,
        fetched_at=now,
    )
    system, _ = _prompts("model_release_extraction", post, pulse_release=True)
    assert "from one candidate post." in system
    assert "already-positive post" not in system
    assert "pure non-product junk" in system
    assert "Keep real secondary or post-launch evidence" in system
    assert "unresolved" in system
    assert _effective_prompt_version(
        "model_release_extraction", "model-release-extraction-v2", pulse_release=True
    ) == "model-release-extraction-v2"

    non_pulse_system, _ = _prompts("model_release_extraction", post, pulse_release=False)
    assert "from one already-positive post." in non_pulse_system


@pytest.mark.parametrize(
    "case_id,post_kwargs,offering,assertion,novelty,expected_phrase",
    [
        (
            "monthly-roundup-listicle",
            {
                "text": (
                    "4 open-weight AI models released this month that beat paying cloud rent:\n\n"
                    "1. Qwen4-35B-A3B (Apache 2.0) - 3.8B active multimodal model\n"
                    "2. Ai2 Molmo 3 (Apache 2.0) - 4B/8B vision model\n"
                    "3. MedGemma 2 - medical model\n"
                    "4. PaddleOCR-VL-1.8 - OCR model"
                )
            },
            "Qwen4-35B-A3B",
            "1. Qwen4-35B-A3B (Apache 2.0) - 3.8B active multimodal model",
            "new_release",
            "roundup listicle",
        ),
        (
            "chinese-regional-survey",
            {
                "text": (
                    "盘点中美之外，6 个国家/地区的代表性大模型：\n"
                    "法国 Mistral Large 4、新加坡 SEA-LION v5、韩国 K-EXAONE 2.5..."
                )
            },
            "Mistral Large 4",
            "法国 Mistral Large 4",
            "historical_release",
            "survey roundup",
        ),
        (
            "promo-roundup-yangmao",
            {
                "text": (
                    "🐑 12月9日早间羊毛汇总：\n"
                    "1. Qoder 领 MiniMax M4 免费额度\n"
                    "2. 某平台送 50 刀 API 券"
                )
            },
            "MiniMax M4",
            "1. Qoder 领 MiniMax M4 免费额度",
            "availability_update",
            "promotional roundup",
        ),
        (
            "a-share-stock-alert",
            {
                "text": (
                    "【A股盘后·12月8日】三大指数涨超1%，海光本月发深算四号GPU、MiniMax开源适配昇腾。"
                )
            },
            "MiniMax M4",
            "MiniMax开源适配昇腾",
            "availability_update",
            "stock-market or brokerage commentary",
        ),
        (
            "brokerage-star-alert",
            {"text": "利好·国产算力 ★5｜12-09 08:00 MiniMax M4 算力需求预期提升。"},
            "MiniMax M4",
            "MiniMax M4 算力需求预期提升",
            "unresolved",
            "stock-market or brokerage commentary",
        ),
        (
            "not-a-new-checkpoint-reply",
            {
                "text": (
                    "@tongqinai To clarify: MiniMax H3's base DiT is still a 15s window, "
                    "so this isn't a new base checkpoint from MiniMax."
                ),
                "in_reply_to_id": "999901",
            },
            "MiniMax H3",
            "this isn't a new base checkpoint from MiniMax",
            "new_release",
            "not a new model or checkpoint",
        ),
    ],
)
def test_outcome1_pure_junk_is_blocked_and_never_pollutes_existing_dossiers(
    case_id, post_kwargs, offering, assertion, novelty, expected_phrase
):
    brand, product = _seed_brand_product(f"b-{case_id[:16]}", offering)
    now = datetime(2026, 12, 9, 3, 10, tzinfo=dt_timezone.utc)

    # Seed a genuine existing EventDossier for this Product to confirm pure junk does NOT attach to it.
    launch_post = models.Post.objects.create(
        tweet_id=f"fp-launch-{case_id}",
        text=f"{offering} is officially released today.",
        created_at=now - timedelta(days=1),
        fetched_at=now - timedelta(days=1),
    )
    launch_f = _make_finding(
        key=f"k-launch-{case_id}",
        name=offering,
        assertion_text=f"{offering} is officially released today.",
        post_id=launch_post.pk,
        brand_id=brand.nickname,
    )
    launch_did, launch_anc = _persist_one(launch_post, launch_f, fp=hashlib.sha256(f"l-{case_id}".encode()).hexdigest())
    resolve_saved_release_finding(claim_id=launch_anc)

    junk_post = models.Post.objects.create(
        tweet_id=f"fp-{case_id}",
        created_at=now,
        fetched_at=now,
        **post_kwargs,
    )
    junk_f = _make_finding(
        key=f"k-{case_id}",
        name=offering,
        assertion_text=assertion,
        post_id=junk_post.pk,
        novelty=novelty,
        brand_id=brand.nickname,
    )
    # Exhaustive pre-creation search refuses to attach pure junk onto the genuine dossier.
    assert find_existing_release_dossier(junk_f, post=junk_post, brand_id=brand.nickname) is None

    # Layer 1.5 (U1 pre-creation gate): persist_classified_release_findings skips creating any
    # junk EventDossier at all, leaving launch_did untouched and EventDossier count unchanged.
    before_count = models.EventDossier.objects.count()
    gated_res = persist_classified_release_findings(
        source={"kind": "post", "id": junk_post.pk},
        revision_id=hashlib.sha256(f"gated-{case_id}".encode()).hexdigest(),
        content_fingerprint=hashlib.sha256(f"gated-{case_id}".encode()).hexdigest(),
        findings=[junk_f],
        extraction_version="pulse-classified-findings-v1:test",
    )
    assert gated_res["outcome"] == "no_findings"
    assert gated_res.get("dossiers_skipped_gate") == 1
    assert models.EventDossier.objects.count() == before_count
    assert models.EventDossier.objects.get(pk=launch_did).sources.count() == 1

    # Layer 2 defense-in-depth: even if a legacy junk dossier already existed before the
    # pre-creation gate, resolve_saved_release_finding still blocks it as non_release.
    with (
        patch("core.product_release_reviews.non_release_intake_reason", return_value=None),
        patch("core.smart_matcher.find_existing_release_dossier", return_value=None),
    ):
        junk_did, anchor_id = _persist_one(junk_post, junk_f, fp=hashlib.sha256(case_id.encode()).hexdigest())
    assert junk_did != launch_did
    claim = models.EventDossierClaim.objects.select_related("event_dossier_source__post").get(pk=anchor_id)
    reason = non_release_intake_reason(claim, junk_f, product=product)
    assert reason and expected_phrase in reason

    outcome = resolve_saved_release_finding(claim_id=anchor_id)
    assert outcome["status"] == "unresolved"
    dossier = models.EventDossier.objects.get(pk=junk_did)
    assert dossier.current_review_id is None
    decision = dossier.intake_decisions.order_by("-recorded_at", "-pk").first()
    assert decision is not None and decision.outcome == "non_release"
    assert decision.method_version == "pulse-non-release-guardrail-v1"
    assert record_intake_conclusion(dossier=dossier, anchor=claim, finding=junk_f, product=product) is None
    assert models.EventDossier.objects.get(pk=launch_did).sources.count() == 1


def test_outcome2_non_release_evidence_attaches_to_existing_dossier_before_creation():
    """Real post-launch evidence (UK AISI eval on unbranded Product, Ling-3.2-flash spec recap
    with NULL brand, MiniMax M4 delayed weights, Claude Haiku 5.5 in Claude Code /model picker)
    exhaustively searches via Smart-Matcher and attaches to the existing EventDossier with
    ZERO duplicate EventDossiers created."""
    _ensure_taxonomy()
    now = datetime(2026, 12, 9, 4, 0, tzinfo=dt_timezone.utc)

    # Case A: Unbranded catalog Product (Kimi K3.1 Pro, brand_id=None) + third-party UK AISI eval (brand=None, unresolved)
    _, kimi_prod = _seed_brand_product(None, "Kimi K3.1 Pro")
    p_kimi_launch = models.Post.objects.create(
        tweet_id="att-kimi-launch",
        text="Moonshot released Kimi K3.1 Pro today.",
        created_at=now - timedelta(days=2),
        fetched_at=now - timedelta(days=2),
    )
    f_kimi_launch = _make_finding(
        key="k-kimi-launch", name="Kimi K3.1 Pro",
        assertion_text="Moonshot released Kimi K3.1 Pro today.", post_id=p_kimi_launch.pk,
    )
    kimi_did, kimi_anc = _persist_one(p_kimi_launch, f_kimi_launch, fp="1" * 64)
    # Bind the existing dossier to kimi_prod (matching prod where Kimi K3.1 Pro dossier references Product 3479).
    from core.event_dossiers import add_claim

    kimi_claim = models.EventDossierClaim.objects.get(pk=kimi_anc)
    add_claim(
        kimi_claim.event_dossier_source_id,
        claim_kind="release_context",
        scope_key="pulse-self-identity-v1:" + f_kimi_launch["finding_key"],
        assertion_text="Linked Kimi K3.1 Pro",
        source_excerpt=kimi_claim.source_excerpt,
        extraction_version="pulse-product-identity-v1",
        source_archive_id=kimi_claim.source_archive_id,
        reported_product_id=kimi_prod.pk,
    )
    record_intake_conclusion(
        dossier=models.EventDossier.objects.get(pk=kimi_did),
        anchor=kimi_claim, finding=f_kimi_launch, product=kimi_prod,
    )

    p_aisi = models.Post.objects.create(
        tweet_id="att-kimi-aisi",
        text="The UK's AI Security Institute says Moonshot's Kimi K3.1 Pro matches Claude Mythos 5 on three cyber ranges.",
        created_at=now,
        fetched_at=now,
    )
    f_aisi = _make_finding(
        key="k-kimi-aisi", name="Kimi K3.1 Pro",
        assertion_text="UK's AI Security Institute says Moonshot's Kimi K3.1 Pro matches Claude Mythos 5",
        post_id=p_aisi.pk, novelty="unresolved",
    )
    aisi_did, aisi_anc = _persist_one(p_aisi, f_aisi, fp="2" * 64)
    assert aisi_did == kimi_did, "UK AISI eval must attach directly to Kimi K3.1 Pro's existing EventDossier"
    assert models.EventDossier.objects.get(pk=kimi_did).sources.count() == 2
    res_aisi = resolve_saved_release_finding(claim_id=aisi_anc)
    assert res_aisi["product_id"] == kimi_prod.pk

    # Case B: Ling-3.2-flash (inclusionai) + third-party spec recap (brand_id=None, unresolved)
    inc_brand, ling_prod = _seed_brand_product(
        "inclusionai", "Ling-3.2-flash", company_nickname="inclusionai", repo_id="inclusionAI/Ling-3.2-flash"
    )
    p_ling_launch = models.Post.objects.create(
        tweet_id="att-ling-launch",
        text="InclusionAI released Ling-3.2-flash open weights.",
        created_at=now - timedelta(days=3),
        fetched_at=now - timedelta(days=3),
    )
    f_ling_launch = _make_finding(
        key="k-ling-launch", name="Ling-3.2-flash",
        assertion_text="InclusionAI released Ling-3.2-flash open weights.",
        post_id=p_ling_launch.pk, brand_id=inc_brand.nickname,
    )
    ling_did, ling_anc = _persist_one(p_ling_launch, f_ling_launch, fp="3" * 64)
    assert resolve_saved_release_finding(claim_id=ling_anc)["product_id"] == ling_prod.pk

    p_spec = models.Post.objects.create(
        tweet_id="att-ling-spec",
        text="Ant Group's Ling-3.2-flash packs:\n• 560B total parameters\n• 1M context window",
        created_at=now,
        fetched_at=now,
    )
    f_spec = _make_finding(
        key="k-ling-spec", name="Ling-3.2-flash",
        assertion_text="Ant Group's Ling-3.2-flash packs 560B total parameters",
        post_id=p_spec.pk, novelty="unresolved",
    )
    spec_did, spec_anc = _persist_one(p_spec, f_spec, fp="4" * 64)
    assert spec_did == ling_did, "Spec recap must attach directly to Ling-3.2-flash's existing EventDossier"
    assert models.EventDossier.objects.get(pk=ling_did).sources.count() == 2

    # Case C: MiniMax M4 delayed weights ("推迟开源权重", unresolved) attaches to existing MiniMax M4 dossier
    mm_brand, mm_prod = _seed_brand_product("minimax-att", "MiniMax M4", company_nickname="minimax-att", display_name_en="MiniMax")
    p_mm_launch = models.Post.objects.create(
        tweet_id="att-mm-launch",
        text="MiniMax released MiniMax M4 today.",
        created_at=now - timedelta(days=5),
        fetched_at=now - timedelta(days=5),
    )
    f_mm_launch = _make_finding(
        key="k-mm-launch", name="MiniMax M4",
        assertion_text="MiniMax released MiniMax M4 today.",
        post_id=p_mm_launch.pk, brand_id=mm_brand.nickname,
    )
    mm_did, mm_anc = _persist_one(p_mm_launch, f_mm_launch, fp="5" * 64)
    assert resolve_saved_release_finding(claim_id=mm_anc)["product_id"] == mm_prod.pk

    p_delay = models.Post.objects.create(
        tweet_id="att-mm-delay",
        text="MiniMax M4 推迟开源权重了，大家先等等吧。",
        created_at=now,
        fetched_at=now,
    )
    f_delay = _make_finding(
        key="k-mm-delay", name="MiniMax M4",
        assertion_text="MiniMax M4 推迟开源权重了",
        post_id=p_delay.pk, novelty="unresolved",
    )
    delay_did, _ = _persist_one(p_delay, f_delay, fp="6" * 64)
    assert delay_did == mm_did, "Delayed weights update must attach to MiniMax M4's existing EventDossier"
    assert models.EventDossier.objects.get(pk=mm_did).sources.count() == 2

    # Case D: Suffix + same-company match ("Haiku 5.5" in Anthropic Claude Code bullet -> Claude Haiku 5.5)
    claude_brand, haiku_prod = _seed_brand_product(
        "claude-att", "Claude Haiku 5.5", company_nickname="anthropic-att", display_name_en="Claude"
    )
    anth_brand, _ = models.Brand.objects.get_or_create(
        nickname="anthropic-att", defaults={"display_name": "Anthropic", "display_name_en": "Anthropic"}
    )
    models.BrandCompany.objects.get_or_create(
        brand=anth_brand, company=models.Company.objects.get(nickname="anthropic-att")
    )
    p_haiku_launch = models.Post.objects.create(
        tweet_id="att-haiku-launch",
        text="Anthropic launched Claude Haiku 5.5.",
        created_at=now - timedelta(days=4),
        fetched_at=now - timedelta(days=4),
    )
    f_haiku_launch = _make_finding(
        key="k-haiku-launch", name="Claude Haiku 5.5",
        assertion_text="Anthropic launched Claude Haiku 5.5.",
        post_id=p_haiku_launch.pk, brand_id=claude_brand.nickname,
    )
    haiku_did, haiku_anc = _persist_one(p_haiku_launch, f_haiku_launch, fp="7" * 64)
    assert resolve_saved_release_finding(claim_id=haiku_anc)["product_id"] == haiku_prod.pk

    p_picker = models.Post.objects.create(
        tweet_id="att-cc-picker",
        text="Anthropic:\n- Claude Code 2.1.339 adds Haiku 5.5 to the /model picker on Bedrock, Vertex and Foundry",
        created_at=now,
        fetched_at=now,
    )
    models.PostBrand.objects.create(post=p_picker, brand=anth_brand)
    f_picker = _make_finding(
        key="k-cc-haiku", name="Haiku 5.5",
        assertion_text="Claude Code 2.1.339 adds Haiku 5.5 to the /model picker",
        post_id=p_picker.pk, novelty="unresolved",
    )
    picker_did, _ = _persist_one(p_picker, f_picker, fp="8" * 64)
    assert picker_did == haiku_did, "Haiku 5.5 picker mention must attach to Claude Haiku 5.5's EventDossier"


def test_outcome2_same_company_brands_canonical_over_mirror_and_smart_matcher_merges():
    """Fixes the 3 live production merge defects:
    1. Same-company brands (ernie <-> baidu) match instead of failing product.brand_id != brand_id.
    2. Official branded Product (qwen / Qwen/Qwen4-35B-A3B) wins over same-company duplicate
       (alibaba) and unbranded community mirror (litert-community/Qwen4-35B-A3B).
    3. Smart-Matcher resolutions write pulse-event-member-v1: so reconcile_product_release_events
       collapses multiple posts into ONE canonical EventDossier (fixing the 54/58 Muse Ember bug).
    """
    _ensure_taxonomy()
    now = datetime(2026, 12, 9, 5, 0, tzinfo=dt_timezone.utc)

    # 1. Same-company brand match: ERNIE 5.5 Flash Preview on 'baidu', finding has brand 'ernie'
    baidu_brand, ernie_prod = _seed_brand_product("baidu-sm", "ERNIE 5.5 Flash Preview", company_nickname="baidu-co")
    ernie_brand, _ = models.Brand.objects.get_or_create(nickname="ernie-sm", defaults={"display_name": "ERNIE"})
    models.BrandCompany.objects.get_or_create(brand=ernie_brand, company=models.Company.objects.get(nickname="baidu-co"))

    p1 = models.Post.objects.create(tweet_id="sm-ernie-1", text="Baidu launched ERNIE 5.5 Flash Preview.", created_at=now - timedelta(hours=4), fetched_at=now - timedelta(hours=4))
    p2 = models.Post.objects.create(tweet_id="sm-ernie-2", text="oMLX 0.8.5 adds support for ERNIE 5.5 Flash Preview.", created_at=now, fetched_at=now)
    f1 = _make_finding(key="k-ernie-1", name="ERNIE 5.5 Flash Preview", assertion_text="Baidu launched ERNIE 5.5 Flash Preview.", post_id=p1.pk, brand_id=baidu_brand.nickname)
    f2 = _make_finding(key="k-ernie-2", name="ERNIE 5.5 Flash Preview", assertion_text="oMLX 0.8.5 adds support for ERNIE 5.5 Flash Preview.", post_id=p2.pk, brand_id=ernie_brand.nickname)
    d1, a1 = _persist_one(p1, f1, fp="a" * 64)
    d2, a2 = _persist_one(p2, f2, fp="b" * 64)
    # Pre-creation Smart-Matcher already attaches same-company p2 directly onto d1.
    assert d2 == d1
    o1 = resolve_saved_release_finding(claim_id=a1)
    o2 = resolve_saved_release_finding(claim_id=a2)
    assert o1["product_id"] == ernie_prod.pk
    assert o2["product_id"] == ernie_prod.pk
    # Smart-Matcher resolutions MUST write pulse-event-member-v1: so reconciliation merges
    # any concurrent/legacy duplicate dossier too!
    assert models.EventDossierClaim.objects.filter(
        event_dossier_source__event_dossier_id=d2, scope_key__startswith="pulse-event-member-v1:"
    ).exists()
    p3 = models.Post.objects.create(tweet_id="sm-ernie-3", text="ERNIE 5.5 Flash Preview concurrent report.", created_at=now + timedelta(minutes=1), fetched_at=now + timedelta(minutes=1))
    f3 = _make_finding(key="k-ernie-3", name="ERNIE 5.5 Flash Preview", assertion_text="ERNIE 5.5 Flash Preview concurrent report.", post_id=p3.pk, brand_id=ernie_brand.nickname)
    with patch("core.smart_matcher.find_existing_release_dossier", return_value=None):
        d3, a3 = _persist_one(p3, f3, fp="e" * 64)
    assert d3 != d1
    assert resolve_saved_release_finding(claim_id=a3)["product_id"] == ernie_prod.pk
    merged = reconcile_product_release_events(claim_id=a3, candidate_limit=20, claim_limit=50, max_merges=5, max_seconds=5)
    assert merged["status"] == "merged" and len(merged["merged_ids"]) == 1
    assert models.EventDossier.objects.filter(pk__in=[d1, d3], merged_into__isnull=True).count() == 1

    # 2. Canonical-over-mirror conflict resolution: Qwen4-35B-A3B (qwen+repo vs alibaba dup vs unbranded mirror)
    qwen_brand, canonical_qwen = _seed_brand_product(
        "qwen-sm", "Qwen4-35B-A3B", company_nickname="alibaba-co", repo_id="Qwen/Qwen4-35B-A3B"
    )
    _seed_brand_product("alibaba-sm", "Qwen4-35B-A3B", company_nickname="alibaba-co", repo_id=None)
    _seed_brand_product(None, "Qwen4-35B-A3B", repo_id="litert-community/Qwen4-35B-A3B")

    p_q1 = models.Post.objects.create(tweet_id="sm-qwen-1", text="Qwen released Qwen4-35B-A3B today.", created_at=now - timedelta(hours=3), fetched_at=now - timedelta(hours=3))
    p_q2 = models.Post.objects.create(tweet_id="sm-qwen-2", text="oMLX 0.8.5 official notes add Qwen4-35B-A3B support.", created_at=now, fetched_at=now)
    fq1 = _make_finding(key="k-qwen-1", name="Qwen4-35B-A3B", assertion_text="Qwen released Qwen4-35B-A3B today.", post_id=p_q1.pk, brand_id=qwen_brand.nickname)
    fq2 = _make_finding(key="k-qwen-2", name="Qwen4-35B-A3B", assertion_text="oMLX 0.8.5 official notes add Qwen4-35B-A3B support.", post_id=p_q2.pk)
    dq1, aq1 = _persist_one(p_q1, fq1, fp="c" * 64)
    dq2, aq2 = _persist_one(p_q2, fq2, fp="d" * 64)
    assert dq2 == dq1
    assert resolve_saved_release_finding(claim_id=aq1)["product_id"] == canonical_qwen.pk
    # Even with brand_id=None and 3 competing Product rows, Smart-Matcher resolves canonical Qwen4-35B-A3B!
    assert resolve_saved_release_finding(claim_id=aq2)["product_id"] == canonical_qwen.pk
    p_q3 = models.Post.objects.create(tweet_id="sm-qwen-3", text="Qwen4-35B-A3B concurrent mirror note.", created_at=now + timedelta(minutes=1), fetched_at=now + timedelta(minutes=1))
    fq3 = _make_finding(key="k-qwen-3", name="Qwen4-35B-A3B", assertion_text="Qwen4-35B-A3B concurrent mirror note.", post_id=p_q3.pk)
    with patch("core.smart_matcher.find_existing_release_dossier", return_value=None):
        dq3, aq3 = _persist_one(p_q3, fq3, fp="f" * 64)
    assert dq3 != dq1
    assert resolve_saved_release_finding(claim_id=aq3)["product_id"] == canonical_qwen.pk
    merged_q = reconcile_product_release_events(claim_id=aq3, candidate_limit=20, claim_limit=50, max_merges=5, max_seconds=5)
    assert merged_q["status"] == "merged"
    assert models.EventDossier.objects.filter(pk__in=[dq1, dq3], merged_into__isnull=True).count() == 1


def test_outcome3_esoteric_secondary_mention_creates_pending_ed_renders_note_and_merges_when_launch_arrives(client):
    """When exhaustive Smart-Matcher search finds NO existing Product or EventDossier for an
    esoteric model mentioned in a non-release post:
    1. It intentionally creates a new EventDossier and appears on /pulse.
    2. /pulse renders the clear pending-details note in both en and zh_Hans.
    3. A second secondary mention attaches directly to that uncataloged EventDossier (Pass 2).
    4. When the official release post arrives later, it merges cleanly with the earlier ED.
    """
    _ensure_taxonomy()
    now = datetime(2026, 12, 9, 6, 0, tzinfo=dt_timezone.utc)

    # 1. Esoteric model spotted via a day-late secondary mention (no catalog Product, no existing ED)
    p_eso = models.Post.objects.create(
        tweet_id="eso-mention-1",
        text="Tried DeepSpark-7B-Zero on local math benchmarks — surprisingly strong reasoning.",
        created_at=now - timedelta(hours=2),
        fetched_at=now - timedelta(hours=2),
    )
    f_eso = _make_finding(
        key="k-eso-1",
        name="DeepSpark-7B-Zero",
        assertion_text="Tried DeepSpark-7B-Zero on local math benchmarks — surprisingly strong reasoning.",
        post_id=p_eso.pk,
        novelty="unresolved",
    )
    eso_did, eso_anc = _persist_one(p_eso, f_eso, fp="e" * 64)
    resolve_saved_release_finding(claim_id=eso_anc)

    dossier = models.EventDossier.objects.get(pk=eso_did)
    assert dossier.current_review_id is not None
    assert not dossier.intake_decisions.filter(outcome="non_release").exists()

    # 2. Verify /pulse card data + real rendered HTML in BOTH en and zh_Hans!
    from django.utils import translation

    entries = {row["id"]: row for row in release_page()["entries"]}
    assert str(eso_did) in entries
    with translation.override("en"):
        card = _card(entries[str(eso_did)])
    assert "official release date and launch details are pending" in card["pending_release_note"]

    resp_en = client.get("/pulse?lang=en", secure=True)
    assert resp_en.status_code == 200
    body_en = resp_en.content.decode("utf-8")
    assert "DeepSpark-7B-Zero" in body_en
    assert "Spotted from secondary evidence — official release date and launch details are pending and will be updated." in body_en

    resp_zh = client.get("/pulse?lang=zh-cn", secure=True)
    assert resp_zh.status_code == 200
    body_zh = resp_zh.content.decode("utf-8")
    assert "DeepSpark-7B-Zero" in body_zh
    assert "通过后续线索发现——正式发布日期和发布详情待补充，找到原始发布后将自动更新。" in body_zh

    # 3. A second secondary mention of the still-uncataloged esoteric model attaches directly via Pass 2!
    p_eso2 = models.Post.objects.create(
        tweet_id="eso-mention-2",
        text="Another benchmark report on DeepSpark-7B-Zero shows 89% on MATH-500.",
        created_at=now - timedelta(hours=1),
        fetched_at=now - timedelta(hours=1),
    )
    f_eso2 = _make_finding(
        key="k-eso-2",
        name="DeepSpark-7B-Zero",
        assertion_text="Another benchmark report on DeepSpark-7B-Zero shows 89% on MATH-500.",
        post_id=p_eso2.pk,
        novelty="unresolved",
    )
    eso2_did, _ = _persist_one(p_eso2, f_eso2, fp="f" * 64)
    assert eso2_did == eso_did, "Second mention of uncataloged esoteric model must attach to existing ED"
    assert models.EventDossier.objects.get(pk=eso_did).sources.count() == 2

    # 4. Later, the official launch post arrives -> attaches directly onto the earlier esoteric ED
    #    without minting a duplicate, AND if a concurrent launch dossier were created separately,
    #    reconcile_product_release_events collapses them into ONE canonical dossier.
    p_launch = models.Post.objects.create(
        tweet_id="eso-launch-official",
        text="DeepSpark Labs officially released DeepSpark-7B-Zero open weights today!",
        created_at=now,
        fetched_at=now,
    )
    f_launch = _make_finding(
        key="k-eso-launch",
        name="DeepSpark-7B-Zero",
        assertion_text="DeepSpark Labs officially released DeepSpark-7B-Zero open weights today!",
        post_id=p_launch.pk,
        novelty="new_release",
    )
    launch_did, launch_anc = _persist_one(p_launch, f_launch, fp="9" * 64)
    assert launch_did == eso_did, "Official launch post attaches directly onto earlier pending ED"
    assert models.EventDossier.objects.get(pk=eso_did).sources.count() == 3

    # Also verify P2 reconciliation merges if a concurrent launch dossier arrived separately.
    p_launch2 = models.Post.objects.create(
        tweet_id="eso-launch-concurrent",
        text="DeepSpark-7B-Zero open weights now live on Hugging Face!",
        created_at=now + timedelta(minutes=2),
        fetched_at=now + timedelta(minutes=2),
    )
    f_launch2 = _make_finding(
        key="k-eso-launch-2",
        name="DeepSpark-7B-Zero",
        assertion_text="DeepSpark-7B-Zero open weights now live on Hugging Face!",
        post_id=p_launch2.pk,
        novelty="new_release",
    )
    with patch("core.smart_matcher.find_existing_release_dossier", return_value=None):
        launch2_did, launch2_anc = _persist_one(p_launch2, f_launch2, fp="8" * 64)
    assert launch2_did != eso_did
    resolve_saved_release_finding(claim_id=launch2_anc)
    merged = reconcile_product_release_events(
        claim_id=launch2_anc, candidate_limit=20, claim_limit=50, max_merges=5, max_seconds=5
    )
    assert merged["status"] == "merged"
    assert models.EventDossier.objects.filter(pk__in=[eso_did, launch2_did], merged_into__isnull=True).count() == 1


def test_outcome2_real_prod_catalog_collisions_curated_over_publisher_stub_and_model_prefix_brand():
    """Pins the exact 3 real production catalog collision shapes discovered in Dataset Test 1:
    1. Parent brand without self-referential BrandCompany row ('alibaba' vs 'qwen' -> company 'alibaba').
    2. Curated brand ('google') vs auto-generated provisional stub ('publisher-<hex>').
    3. Company-owned brand ('llama' -> 'meta') vs unlinked model-prefix brand ('muse' on 'Muse Ember 1.1').
    """
    _ensure_taxonomy()
    now = datetime(2026, 12, 9, 7, 0, tzinfo=dt_timezone.utc)

    # 1. Parent brand 'alibaba-p' without self-row vs 'qwen-p' -> company 'alibaba-p'
    qwen_b, qwen_p = _seed_brand_product("qwen-p", "Qwen4-35B-A3B", company_nickname="alibaba-p", repo_id="Qwen/Qwen4-35B-A3B")
    models.Brand.objects.get_or_create(nickname="alibaba-p", defaults={"display_name": "Alibaba"})
    pt_llm = models.ProductType.objects.get(code="model-llm")
    models.Product.objects.create(brand_id="alibaba-p", display_name="Qwen4-35B-A3B", product_type=pt_llm)
    p_q = models.Post.objects.create(tweet_id="col-qwen", text="Qwen released Qwen4-35B-A3B.", created_at=now, fetched_at=now)
    _, a_q = _persist_one(p_q, _make_finding(key="k-col-q", name="Qwen4-35B-A3B", assertion_text="Qwen released Qwen4-35B-A3B.", post_id=p_q.pk, brand_id=qwen_b.nickname), fp="1" * 64)
    assert resolve_saved_release_finding(claim_id=a_q)["product_id"] == qwen_p.pk
    res_q = identify_product("Qwen4-35B-A3B", finding={"observed_name": "Qwen4-35B-A3B", "category": "model-llm", "novelty": "unresolved"})
    assert res_q.status == "matched" and res_q.product_id == qwen_p.pk

    # 2. Curated brand 'google-p' vs provisional stub 'publisher-deadbeef12345678'
    pt_other, _ = models.ProductType.objects.get_or_create(code="model-other", defaults={"label": "Other model"})
    goog_b, _ = models.Brand.objects.get_or_create(nickname="google-p", defaults={"display_name": "Google"})
    stub_b, _ = models.Brand.objects.get_or_create(nickname="publisher-deadbeef12345678", defaults={"display_name": "Google"})
    goog_p = models.Product.objects.create(brand=goog_b, display_name="Nano Banana 3", product_type=pt_other)
    models.Product.objects.create(brand=stub_b, display_name="Nano Banana 3", product_type=pt_other)
    p_n = models.Post.objects.create(tweet_id="col-nano", text="Google launched Nano Banana 3.", created_at=now, fetched_at=now)
    _, a_n = _persist_one(p_n, _make_finding(key="k-col-n", name="Nano Banana 3", assertion_text="Google launched Nano Banana 3.", post_id=p_n.pk, brand_id=goog_b.nickname, category="model-other"), fp="2" * 64)
    assert resolve_saved_release_finding(claim_id=a_n)["product_id"] == goog_p.pk
    res_n = identify_product("Nano Banana 3", finding={"observed_name": "Nano Banana 3", "category": "model-other", "novelty": "unresolved"})
    assert res_n.status == "matched" and res_n.product_id == goog_p.pk

    # 3. Company-owned 'llama-p' (-> 'meta-p') vs unlinked model-prefix brand 'muse' on 'Muse Ember 1.1'
    llama_b, ember_p = _seed_brand_product("llama-p", "Muse Ember 1.1", company_nickname="meta-p")
    muse_b, _ = models.Brand.objects.get_or_create(nickname="muse", defaults={"display_name": "Muse"})
    models.Product.objects.create(brand=muse_b, display_name="Muse Ember 1.1", product_type=pt_llm)
    p_e = models.Post.objects.create(tweet_id="col-ember", text="Meta released Muse Ember 1.1.", created_at=now, fetched_at=now)
    _, a_e = _persist_one(p_e, _make_finding(key="k-col-e", name="Muse Ember 1.1", assertion_text="Meta released Muse Ember 1.1.", post_id=p_e.pk, brand_id=llama_b.nickname), fp="3" * 64)
    assert resolve_saved_release_finding(claim_id=a_e)["product_id"] == ember_p.pk
    res_e = identify_product("Muse Ember 1.1", finding={"observed_name": "Muse Ember 1.1", "category": "model-llm", "novelty": "unresolved"})
    assert res_e.status == "matched" and res_e.product_id == ember_p.pk

    # 4. Bare token ('M4') without finding.brand_id resolves via sole non-sentinel PostBrand ('minimax-b')
    mm_b, mm_p = _seed_brand_product("minimax-b", "MiniMax M4", display_name_en="MiniMax")
    p_m4 = models.Post.objects.create(
        tweet_id="col-m4-postbrand",
        text="Qoder上MiniMax M4免费5天，今天凌晨1点刚开，大家快去薅羊毛！",
        created_at=now,
        fetched_at=now,
    )
    models.PostBrand.objects.create(post=p_m4, brand=mm_b)
    # Single-model freebie mentioning casual '薅羊毛' is NOT blocked as a multi-vendor spam roundup.
    f_m4 = _make_finding(key="k-col-m4", name="M4", assertion_text="Qoder上MiniMax M4免费5天", post_id=p_m4.pk, novelty="availability_update")
    _, a_m4 = _persist_one(p_m4, f_m4, fp="4" * 64)
    assert resolve_saved_release_finding(claim_id=a_m4)["product_id"] == mm_p.pk
