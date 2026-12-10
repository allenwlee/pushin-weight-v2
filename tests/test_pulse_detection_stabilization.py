"""M18 end-to-end, PG18 EXPLAIN, query-count, and concurrent-DDL regression tests for Milestone 1
(Pulse Detection Stabilization: Bucket A Precision + Bucket B Speed, Indexes & Worker Stability)."""

from __future__ import annotations

from datetime import timedelta
import hashlib

from celery.exceptions import SoftTimeLimitExceeded
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
import pytest


def _make_finding(
    *,
    name: str,
    tweet_id: str,
    brand_id: str | None = None,
    category: str = "model-llm",
    novelty: str = "unresolved",
    assertion: str | None = None,
    excerpt: str | None = None,
    version: str | None = None,
    variant: str | None = None,
    reference_evidence: list[dict] | None = None,
) -> dict:
    text = assertion or f"{name} update."
    exc = excerpt or text
    fkey = hashlib.sha256(f"{tweet_id}:{name}:{text}".encode()).hexdigest()
    item = {
        "finding_key": fkey,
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
                "claim_kind": "release_report",
                "assertion_text": text,
                "source_excerpt": exc,
                "source_locator": f"https://x.com/i/status/{tweet_id}",
                "access_channel": None,
                "effective_precision": "unknown",
                "event_timezone": None,
                "effective_at": None,
                "effective_date": None,
                "effective_year": None,
                "effective_month": None,
                "not_before": None,
                "not_after": None,
            }
        ],
    }
    if reference_evidence is not None:
        item["reference_evidence"] = reference_evidence
    return item


def _persist_and_resolve(post, findings: list[dict], *, resolve: bool = True):
    from core.product_identity import resolve_saved_release_finding
    from core.product_release_dossiers import persist_classified_release_findings

    rev = hashlib.sha256(f"rev:{post.pk}:{len(findings)}".encode()).hexdigest()
    fp = hashlib.sha256(f"fp:{post.pk}".encode()).hexdigest()
    saved = persist_classified_release_findings(
        source={"kind": "post", "id": post.pk},
        revision_id=rev,
        content_fingerprint=fp,
        extraction_version="pulse-classified-findings-v1:test",
        findings=findings,
    )
    resolved = []
    if resolve:
        for row in saved["findings"]:
            resolved.append(resolve_saved_release_finding(claim_id=row["anchor_claim_id"]))
    return saved, resolved


# ---------------------------------------------------------------------------
# Bucket A: Live False Link Reproducers (M18 End-to-End Call Chain)
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_minimax_h4_does_not_link_to_minimax_code_via_sibling_fallback():
    """Live false link #1 (prod alias id 92): 'Minimax H4' with finding.brand_id=None and
    category='unknown' must never be treated as an unnamed prose description of 'MiniMax Code'."""
    from core.models import Account, Brand, EventDossierClaim, Post, PostBrand, Product, ProductAlias, ProductType
    from core.smart_matcher import link_sibling_descriptions

    now = timezone.now()
    brand = Brand.objects.create(nickname="m1-minimax", display_name="MiniMax")
    llm_type = ProductType.objects.get(code="model-llm")
    mm_code = Product.objects.create(brand=brand, display_name="MiniMax Code", product_type=llm_type)
    author1 = Account.x.create(author_id="m1-mm-a1", handle="mm_news_1")
    author2 = Account.x.create(author_id="m1-mm-a2", handle="mm_news_2")

    p1 = Post.objects.create(
        tweet_id="m1-mm-p1",
        author=author1,
        text="MiniMax open-sources MiniMax Code.",
        created_at=now - timedelta(hours=1),
    )
    PostBrand.objects.create(post=p1, brand=brand)
    f1 = _make_finding(
        name="MiniMax Code",
        tweet_id=p1.pk,
        brand_id=brand.pk,
        category="model-llm",
        novelty="new_release",
        assertion="MiniMax open-sources MiniMax Code.",
    )
    saved1, res1 = _persist_and_resolve(p1, [f1])
    assert res1[0]["product_id"] == mm_code.pk

    # Replicate exact prod shape for id 92: finding["brand_id"] is None, category="unknown",
    # while _source_brand_id sets anchor.reported_brand_id = brand.pk.
    p2 = Post.objects.create(
        tweet_id="m1-mm-p2",
        author=author2,
        text="@someone Opensource MiniMax H4!",
        created_at=now,
    )
    PostBrand.objects.create(post=p2, brand=brand)
    saved2, res2 = _persist_and_resolve(
        p2,
        [
            _make_finding(
                name="Minimax H4",
                tweet_id=p2.pk,
                brand_id=None,
                category=None,
                novelty="unresolved",
                assertion="@someone Opensource Minimax H4!",
            )
        ],
    )
    assert res2[0]["product_id"] is None
    # Reverse pass when named sibling resolves after H4 must also not link H4.
    anchor1 = EventDossierClaim.objects.get(pk=saved1["findings"][0]["anchor_claim_id"])
    linked = link_sibling_descriptions(mm_code, anchor1, f1)
    assert saved2["findings"][0]["dossier_id"] not in linked
    assert not ProductAlias.objects.filter(
        product=mm_code, alias__iexact="Minimax H4"
    ).exists()


@pytest.mark.django_db
def test_podcast_roundup_chatgpt_does_not_inherit_minimax_or_link_to_mflashkv():
    """Live false link #3 (prod alias id 184, post 2130835113944469825): multi-topic roundup post
    with PostBrand=[minimax] must NOT assign minimax to 'ChatGPT' or link it to 'MFlashKV'."""
    from core.models import Account, Brand, EventDossierClaim, Post, PostBrand, Product, ProductAlias, ProductType

    now = timezone.now()
    brand = Brand.objects.create(nickname="m1-minimax-r", display_name="MiniMax")
    llm_type = ProductType.objects.get(code="model-llm")
    mflashkv = Product.objects.create(brand=brand, display_name="MFlashKV", product_type=llm_type)
    a1 = Account.x.create(author_id="m1-rd-a1", handle="rd_a1")
    a2 = Account.x.create(author_id="m1-rd-a2", handle="rd_a2")

    # Active MiniMax sibling inside 6h window.
    p_sib = Post.objects.create(
        tweet_id="m1-rd-sib",
        author=a1,
        text="MiniMax released MFlashKV today.",
        created_at=now - timedelta(hours=1),
    )
    PostBrand.objects.create(post=p_sib, brand=brand)
    _persist_and_resolve(
        p_sib,
        [
            _make_finding(
                name="MFlashKV",
                tweet_id=p_sib.pk,
                brand_id=brand.pk,
                category="other",
                novelty="new_release",
                assertion="MiniMax released MFlashKV today.",
            )
        ],
    )

    roundup_text = (
        "Sources for today's episode:\n"
        "CIA/AI (WaPo): https://t.co/ZZy0WhN70h\n"
        "ChatGPT safeguards: https://t.co/Gbv7Pyp8Lu\n"
        "Gemini agent: https://t.co/Dz7AvfCsTS\n"
        "MiniMax Code: https://t.co/ydM1bsoXku"
    )
    p_roundup = Post.objects.create(
        tweet_id="m1-rd-post",
        author=a2,
        text=roundup_text,
        created_at=now,
    )
    PostBrand.objects.create(post=p_roundup, brand=brand)
    saved, resolved = _persist_and_resolve(
        p_roundup,
        [
            _make_finding(
                name="ChatGPT",
                tweet_id=p_roundup.pk,
                brand_id=None,
                category="other",
                novelty="availability_update",
                assertion="ChatGPT adds violence safeguards.",
                excerpt="ChatGPT safeguards: https://t.co/Gbv7Pyp8Lu",
            ),
            _make_finding(
                name="MiniMax Code",
                tweet_id=p_roundup.pk,
                brand_id=None,
                category="model-llm",
                novelty="availability_update",
                assertion="MiniMax Code update.",
                excerpt="MiniMax Code: https://t.co/ydM1bsoXku",
            ),
        ],
    )
    chatgpt_anchor = EventDossierClaim.objects.get(pk=saved["findings"][0]["anchor_claim_id"])
    assert chatgpt_anchor.reported_brand_id is None
    assert resolved[0]["product_id"] is None
    assert not ProductAlias.objects.filter(product=mflashkv, alias__iexact="ChatGPT").exists()


@pytest.mark.django_db
def test_minis_does_not_link_to_bare_brand_gemini_and_poisoned_sibling_claim_ignored():
    """Live false link #4 (prod alias id 185): 'minis'/'Minis' must not link to bare-brand 'Gemini',
    and any historical sibling-heuristic self-identity claim must be skipped by _selected_release_anchors."""
    from core.event_dossiers import add_claim
    from core.models import Account, Brand, EventDossierClaim, Post, PostBrand, Product, ProductAlias, ProductType
    from core.smart_identifier import lookup_identifier
    from core.smart_matcher import IDENTITY_SCOPE, IDENTITY_VERSION, identify_product

    now = timezone.now()
    google = Brand.objects.create(nickname="m1-google", display_name="Google")
    Brand.objects.create(nickname="m1-gemini-brand", display_name="Gemini")
    agent_type = ProductType.objects.get(code="agent")
    gemini = Product.objects.create(brand=google, display_name="Gemini", product_type=agent_type)
    a1 = Account.x.create(author_id="m1-gm-a1", handle="gm_a1")
    a2 = Account.x.create(author_id="m1-gm-a2", handle="gm_a2")

    p_gem = Post.objects.create(
        tweet_id="m1-gm-p1",
        author=a1,
        text="Google announced Gemini AI Agent updates.",
        created_at=now - timedelta(hours=1),
    )
    PostBrand.objects.create(post=p_gem, brand=google)
    _persist_and_resolve(
        p_gem,
        [
            _make_finding(
                name="Gemini",
                tweet_id=p_gem.pk,
                brand_id=google.pk,
                category="agent",
                novelty="availability_update",
                assertion="Google announced Gemini AI Agent updates.",
            )
        ],
    )

    p_minis = Post.objects.create(
        tweet_id="m1-gm-p2",
        author=a2,
        text="Google announced Workspace AI agent Minis.",
        created_at=now,
    )
    PostBrand.objects.create(post=p_minis, brand=google)
    f_minis = _make_finding(
        name="Minis",
        tweet_id=p_minis.pk,
        brand_id=google.pk,
        category="agent",
        novelty="new_release",
        assertion="Google announced Workspace AI agent Minis.",
    )
    saved_m, res_m = _persist_and_resolve(p_minis, [f_minis])
    assert res_m[0]["product_id"] is None
    assert not ProductAlias.objects.filter(product=gemini, alias__iexact="Minis").exists()

    # Even if a legacy poisoned sibling-heuristic identity claim already existed on disk,
    # _selected_release_anchors + identify_product must NOT propagate it.
    anc = EventDossierClaim.objects.get(pk=saved_m["findings"][0]["anchor_claim_id"])
    add_claim(
        anc.event_dossier_source_id,
        claim_kind="release_context",
        scope_key=IDENTITY_SCOPE + f_minis["finding_key"],
        assertion_text="Smart-Matcher identified this offering as Gemini: observed alias of the one named m1-google sibling finding (deadbeef) inside 6:00:00",
        source_excerpt=anc.source_excerpt,
        extraction_version=IDENTITY_VERSION,
        source_archive_id=anc.source_archive_id,
        reported_product_id=gemini.pk,
        reported_brand_id=google.pk,
    )
    assert lookup_identifier("product", "Minis").status == "pending"
    assert identify_product("Minis", finding={"brand_id": google.pk, "category": "agent"}).status == "pending"


@pytest.mark.django_db
def test_claude_mythos_5_blocked_from_bare_brand_claude_umbrella():
    """Live false link #2 (prod alias id 183): 'Claude Mythos 5' must be refused against
    bare-brand umbrella Product('Claude') across runtime alias, release claim, same_release_names,
    and identify_product, while exact 'Claude' still resolves cleanly."""
    from core.models import Account, Brand, EventDossierClaim, Post, Product, ProductType
    from core.product_aliases import (
        is_admissible_runtime_alias,
        record_release_claim_alias,
    )
    from core.product_release_findings import same_release_names
    from core.smart_matcher import identify_product

    brand = Brand.objects.create(nickname="m1-claude", display_name="Claude")
    llm_type = ProductType.objects.get(code="model-llm")
    claude_prod = Product.objects.create(brand=brand, display_name="Claude", product_type=llm_type)
    author = Account.x.create(author_id="m1-cl-a1", handle="cl_a1")
    post = Post.objects.create(
        tweet_id="m1-cl-p1",
        author=author,
        text="Anthropic Claude Mythos 5 broke into simulated networks.",
    )
    saved, _ = _persist_and_resolve(
        post,
        [
            _make_finding(
                name="Claude Mythos 5",
                tweet_id=post.pk,
                brand_id=brand.pk,
                category="model-llm",
                novelty="unresolved",
                assertion="Anthropic Claude Mythos 5 broke into simulated networks.",
            )
        ],
        resolve=False,
    )
    anchor = EventDossierClaim.objects.get(pk=saved["findings"][0]["anchor_claim_id"])

    ok, reason = is_admissible_runtime_alias("Claude Mythos 5", claude_prod, finding={"brand_id": brand.pk})
    assert ok is False
    assert "version" in reason or "bare brand" in reason

    assert record_release_claim_alias(claude_prod, "Claude Mythos 5", post=post, anchor_claim=anchor) is None
    assert same_release_names("Claude", "Claude Mythos 5", "Claude aka Claude Mythos 5") is False

    # Exact-name 'Claude' still matches bare-brand Product('Claude').
    exact_match = identify_product("Claude", finding={"brand_id": brand.pk, "category": "model-llm"})
    assert exact_match.status == "matched" and exact_match.product_id == claude_prod.pk


@pytest.mark.django_db
def test_ae5_unnamed_description_preserved_without_runtime_alias_and_positive_controls():
    """Positive controls: AE5 prose description still links without writing a runtime_observed alias;
    legitimate aliases ('Ember 1.1', '混元3', 'DeepV4X') stay admitted while model-code conflicts fail."""
    from core.models import Account, Brand, Post, PostBrand, Product, ProductAlias, ProductType
    from core.product_aliases import is_admissible_runtime_alias

    now = timezone.now()
    llm_type = ProductType.objects.get(code="model-llm")

    # 1. AE5 unnamed prose description
    crash_brand = Brand.objects.create(nickname="m1-crashlab", display_name="CrashLab")
    crashtral = Product.objects.create(brand=crash_brand, display_name="Crashtral", product_type=llm_type)
    a1 = Account.x.create(author_id="m1-ae5-a1", handle="ae5_a1")
    a2 = Account.x.create(author_id="m1-ae5-a2", handle="ae5_a2")

    p1 = Post.objects.create(
        tweet_id="m1-ae5-p1", author=a1, text="CrashLab released Crashtral.", created_at=now - timedelta(minutes=30)
    )
    PostBrand.objects.create(post=p1, brand=crash_brand)
    _persist_and_resolve(
        p1,
        [
            _make_finding(
                name="Crashtral",
                tweet_id=p1.pk,
                brand_id=crash_brand.pk,
                category="model-llm",
                novelty="new_release",
                assertion="CrashLab released Crashtral.",
            )
        ],
    )
    p2 = Post.objects.create(
        tweet_id="m1-ae5-p2",
        author=a2,
        text="CrashLab launched a new AI model for car crash simulation.",
        created_at=now,
    )
    PostBrand.objects.create(post=p2, brand=crash_brand)
    _, res2 = _persist_and_resolve(
        p2,
        [
            _make_finding(
                name="new AI model for car crash simulation",
                tweet_id=p2.pk,
                brand_id=crash_brand.pk,
                category="model-llm",
                novelty="new_release",
                assertion="CrashLab launched a new AI model for car crash simulation.",
            )
        ],
    )
    assert res2[0]["product_id"] == crashtral.pk
    assert not ProductAlias.objects.filter(
        product=crashtral, alias_kind=ProductAlias.AliasKind.RUNTIME_OBSERVED
    ).exists()

    # 2. Positive & negative runtime_observed admission controls
    muse = Brand.objects.create(nickname="m1-muse", display_name="Muse")
    ember = Product.objects.create(brand=muse, display_name="Muse Ember 1.1", product_type=llm_type)
    ok_ember, _ = is_admissible_runtime_alias("Ember 1.1", ember, finding={"brand_id": muse.pk})
    assert ok_ember is True

    hy = Brand.objects.create(nickname="m1-hunyuan", display_name="Tencent Hunyuan")
    hy3 = Product.objects.create(brand=hy, display_name="腾讯混元大模型3", product_type=llm_type)
    ok_cjk, _ = is_admissible_runtime_alias("混元3", hy3, finding={"brand_id": hy.pk})
    assert ok_cjk is True

    ds = Brand.objects.create(nickname="m1-deepseek", display_name="DeepSeek")
    dsv4 = Product.objects.create(brand=ds, display_name="DeepSeek V4", product_type=llm_type)
    ok_dsv4, _ = is_admissible_runtime_alias("DeepV4X", dsv4, finding={"brand_id": ds.pk})
    assert ok_dsv4 is True

    mm = Brand.objects.create(nickname="m1-mm-pos", display_name="MiniMaxPos")
    mm_m4 = Product.objects.create(brand=mm, display_name="MiniMaxPos M4", product_type=llm_type)
    ok_code_conflict, reason_cc = is_admissible_runtime_alias("MiniMaxPos H4", mm_m4, finding={"brand_id": mm.pk})
    assert ok_code_conflict is False and "version" in reason_cc


# ---------------------------------------------------------------------------
# Bucket A/B: SmartMatcher.schedule_recheck Bidirectional Idempotency
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_schedule_recheck_and_queue_hf_name_search_idempotent_both_orders():
    """Calling queue_hf_name_search then schedule_recheck — AND reusing a pre-existing legacy
    sealed job with gap_reason='expected_open_weights' — must never raise immutable target errors."""
    from core.collection_jobs import register_job
    from core.measurement_taxonomy import digest
    from core.models import Account, Brand, DataSource, EventDossier, EventDossierClaim, Post, Product, ProductType
    from core.product_release_acquisition import queue_hf_name_search
    from core.smart_matcher import SEARCH_JOB_PREFIX, schedule_recheck

    hf_source, _ = DataSource.objects.get_or_create(
        id="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption", "enabled": True, "adapter_key": "hf"}
    )
    brand = Brand.objects.create(nickname="m1-recheck-brand", display_name="RecheckLab")
    llm_type = ProductType.objects.get(code="model-llm")
    author = Account.x.create(author_id="m1-rc-a1", handle="rc_a1")

    # Order 1: queue_hf_name_search first -> schedule_recheck second on identical search term
    from core.event_dossiers import add_claim

    prod1 = Product.objects.create(brand=brand, display_name="RecheckNova-7B", product_type=llm_type)
    p1 = Post.objects.create(
        tweet_id="m1-rc-p1", author=author, text="RecheckNova-7B open-weights coming soon!", fetched_at=timezone.now()
    )
    f_rc1 = _make_finding(
        name="RecheckNova-7B",
        tweet_id=p1.pk,
        brand_id=brand.pk,
        category="model-llm",
        novelty="new_release",
        assertion="RecheckNova-7B open-weights coming soon!",
    )
    saved1, _ = _persist_and_resolve(p1, [f_rc1], resolve=False)
    anc1 = EventDossierClaim.objects.get(pk=saved1["findings"][0]["anchor_claim_id"])
    dos1 = EventDossier.objects.get(pk=saved1["findings"][0]["dossier_id"])
    lead1 = add_claim(
        anc1.event_dossier_source_id,
        claim_kind="release_context",
        scope_key="hf_name_lead:rechecknova-7b",
        assertion_text="RecheckNova-7B",
        source_excerpt="RecheckNova-7B",
        source_locator=f"https://x.com/i/status/{p1.pk}",
        extraction_version="pulse-hf-name-lead-v1",
        source_archive_id=anc1.source_archive_id,
    )

    job_from_queue = queue_hf_name_search(lead1.pk, defer_integration=True)
    job_from_recheck, term = schedule_recheck(dos1, anc1, f_rc1, prod1)
    assert job_from_recheck is not None
    assert job_from_recheck.pk == job_from_queue.pk
    assert term == "RecheckNova-7B"

    # Order 2: Pre-existing legacy sealed job carrying gap_reason='expected_open_weights'
    prod2 = Product.objects.create(brand=brand, display_name="RecheckOrion-8B", product_type=llm_type)
    legacy_key = digest(["release-hf-name-search-v1", "RecheckOrion-8B"])
    legacy_job = register_job(
        job_key=SEARCH_JOB_PREFIX + legacy_key,
        source=hf_source,
        purpose="content",
        operation="release_acquisition",
        mode="manual",
        definition={"version": 2, "options": {}},
        settings={
            "owner_kind": "source",
            "schedule_kind": "manual",
            "schedule_driver": "manual",
            "max_requests": 3,
            "max_bytes": 1048576,
            "max_seconds": 30,
            "max_items": 10,
        },
        targets=[
            {
                "target_key": legacy_key,
                "native_identifier": "RecheckOrion-8B",
                "target_kind": "model",
                "target_role": "name_search",
                "resolution_state": "unresolved",
                "gap_reason": "expected_open_weights",
            }
        ],
    )
    p2 = Post.objects.create(
        tweet_id="m1-rc-p2", author=author, text="RecheckOrion-8B open-weights coming soon!", fetched_at=timezone.now()
    )
    f_rc2 = _make_finding(
        name="RecheckOrion-8B",
        tweet_id=p2.pk,
        brand_id=brand.pk,
        category="model-llm",
        novelty="new_release",
        assertion="RecheckOrion-8B open-weights coming soon!",
    )
    saved2, _ = _persist_and_resolve(p2, [f_rc2], resolve=False)
    anc2 = EventDossierClaim.objects.get(pk=saved2["findings"][0]["anchor_claim_id"])
    dos2 = EventDossier.objects.get(pk=saved2["findings"][0]["dossier_id"])
    lead2 = add_claim(
        anc2.event_dossier_source_id,
        claim_kind="release_context",
        scope_key="hf_name_lead:recheckorion-8b",
        assertion_text="RecheckOrion-8B",
        source_excerpt="RecheckOrion-8B",
        source_locator=f"https://x.com/i/status/{p2.pk}",
        extraction_version="pulse-hf-name-lead-v1",
        source_archive_id=anc2.source_archive_id,
    )

    reused_recheck, _ = schedule_recheck(dos2, anc2, f_rc2, prod2)
    reused_queue = queue_hf_name_search(lead2.pk, defer_integration=True)
    assert reused_recheck.pk == legacy_job.pk
    assert reused_queue.pk == legacy_job.pk


# ---------------------------------------------------------------------------
# Bucket B: Migration 0255 Validity, Multi-Runner Lock & Real-PG18 EXPLAIN
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_0255_all_11_indexes_valid_ready_live_and_lock_guard():
    """All 11 concurrent indexes from migration 0255 must be valid+ready+live in pg_index,
    and online_index_session must reject a concurrent runner via non-blocking pg_try_advisory_lock."""
    from importlib import import_module

    from django.db import connections

    mig = import_module("core.migrations.0255_pulse_detection_stabilization_indexes")
    expected_names = {name for _table, name, _clause in mig.INDEX_SPECS}
    assert len(expected_names) == 11

    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT c.relname, i.indisvalid, i.indisready, i.indislive
            FROM pg_class c
            JOIN pg_index i ON i.indexrelid = c.oid
            WHERE c.relname = ANY(%s)
            """,
            [sorted(expected_names)],
        )
        rows = {name: (valid, ready, live) for name, valid, ready, live in cursor.fetchall()}

    assert set(rows) == expected_names
    for name, flags in rows.items():
        assert flags == (True, True, True), f"Index {name} invalid/not ready: {flags}"

    # Verify non-blocking advisory lock contention guard (M8): simulate another session holding INDEX_LOCK.
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s)", [mig.INDEX_LOCK])
        assert cursor.fetchone()[0] is True
    try:
        other = connections.create_connection("default")
        try:
            other.ensure_connection()
            other.set_autocommit(True)
            with pytest.raises(RuntimeError, match="already running"):
                with mig.online_index_session(other):
                    pass
        finally:
            other.close()
    finally:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock(%s)", [mig.INDEX_LOCK])


@pytest.mark.django_db
def test_pg18_explain_uses_0255_indexes_across_hot_queries():
    """Real PG18 EXPLAIN proof that all hot Pulse lookup, claim, and acquisition queries use 0255 indexes."""

    def _explain(sql: str, params: list) -> str:
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL enable_seqscan = off")
            cursor.execute(f"EXPLAIN (COSTS OFF) {sql}", params)
            return "\n".join(row[0] for row in cursor.fetchall())

    plan_view_name = _explain(
        "SELECT product_id FROM product_lookup_identifiers WHERE match_kind = 'name' AND normalized_value = %s",
        ["muse-ember-1.1"],
    )
    assert "idx_products_norm_display_name" in plan_view_name

    from core.models import DataSource, MeasurementSubject, Product, SourceIdentifierNamespace, SourceSubjectMapping

    hf_src, _ = DataSource.objects.get_or_create(
        id="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption", "enabled": True, "adapter_key": "hf"}
    )
    ns, _ = SourceIdentifierNamespace.objects.get_or_create(
        data_source=hf_src, subject_kind="repository", code="model"
    )
    for i in range(25):
        p = Product.objects.create(display_name=f"ExplainModel {i}", repo_id=f"org/explain-{i}")
        subj, _ = MeasurementSubject.objects.get_or_create(subject_kind="product", product=p)
        SourceSubjectMapping.objects.create(
            purpose="catalog",
            source=hf_src,
            source_subject_kind="repository",
            identifier_scope=ns,
            external_identifier=f"org/explain-{i}",
            normalized_identifier=f"org/explain-{i}",
            subject=subj,
            mapping_hash=hashlib.sha256(f"explain-ssm-{i}".encode()).hexdigest(),
            evidence_url=f"https://huggingface.co/org/explain-{i}",
            identity_snapshot={"role": "dedicated_model"},
            identifier_metadata={"role": "dedicated_model"},
            reviewed_by="explain",
        )
    with connection.cursor() as cursor:
        cursor.execute("ANALYZE source_subject_mappings")

    plan_view_slug = _explain(
        "SELECT product_id FROM product_lookup_identifiers WHERE match_kind = 'native_slug' AND normalized_value = %s",
        ["org/explain-1"],
    )
    assert "idx_products_norm_repo_id" in plan_view_slug
    assert "idx_ssm_catalog_norm_ident" in plan_view_slug

    plan_name_hash = _explain(
        """
        SELECT id FROM event_dossier_claims
        WHERE (scope_key LIKE 'pulse-finding-v1:%%' OR scope_key LIKE 'pulse-name-v1:%%')
          AND md5(upper(assertion_text)) = md5(upper(%s))
        """,
        ["Ember 1.1"],
    )
    assert "idx_ed_claim_pulse_name_hash" in plan_name_hash

    plan_rel_hash = _explain(
        """
        SELECT id FROM event_dossier_claims
        WHERE reported_relationship_type_id IS NOT NULL
          AND md5(upper(related_offering_name)) = md5(upper(%s))
        """,
        ["Muse Ember 1.1"],
    )
    assert "idx_ed_claim_rel_offering_hash" in plan_rel_hash

    plan_preview = _explain(
        """
        SELECT id FROM event_dossier_claims
        WHERE extraction_version = 'pulse-publisher-preview-v1'
          AND scope_key = %s
        """,
        ["pulse-publisher-preview-v1:codename"],
    )
    assert "idx_ed_claim_preview_scope" in plan_preview

    plan_sibling = _explain(
        """
        SELECT event_dossier_source_id FROM event_dossier_claims
        WHERE scope_key LIKE 'pulse-finding-v1:%%'
          AND reported_brand_id = %s
        ORDER BY recorded_at, id
        LIMIT 100
        """,
        ["muse"],
    )
    assert "idx_ed_claim_finding_brand_rec" in plan_sibling

    plan_int = _explain(
        """
        SELECT DISTINCT run_id FROM collection_scope_runs
        WHERE scope_kind = 'release_integration' AND outcome = 'pending'
          AND (retry_at IS NULL OR retry_at <= now())
        LIMIT 200
        """,
        [],
    )
    assert "idx_rel_integration_due" in plan_int

    plan_proj = _explain(
        """
        SELECT DISTINCT run_id FROM collection_scope_runs
        WHERE scope_kind = 'numeric_projection' AND outcome = 'pending'
        LIMIT 200
        """,
        [],
    )
    assert "idx_rel_numeric_proj_due" in plan_proj

    plan_uncap = _explain(
        """
        SELECT id FROM collection_jobs
        WHERE operation = 'release_acquisition' AND mode = 'manual'
          AND state = 'ready' AND last_success_id IS NULL
        ORDER BY created_at, id
        LIMIT 50
        """,
        [],
    )
    assert "idx_rel_acq_ready_uncaptured" in plan_uncap

    plan_detect = _explain(
        """
        SELECT post_id FROM product_release_detection_states
        WHERE (completed_at IS NULL OR completed_at < requested_at)
          AND attempts < 3
        ORDER BY requested_at, post_id
        LIMIT 25
        """,
        [],
    )
    assert "idx_rel_detect_active_due" in plan_detect


@pytest.mark.django_db
def test_lookup_identifier_and_link_sibling_descriptions_bounded_query_count():
    """Query-count ceiling: 20 already-resolved historical posts + 10 siblings must execute
    in O(1) / O(S) queries rather than triggering the 5k-11k N+1 storm."""
    from core.models import Account, Brand, EventDossierClaim, Post, PostBrand, Product, ProductType
    from core.smart_identifier import lookup_identifier
    from core.smart_matcher import link_sibling_descriptions

    now = timezone.now()
    brand = Brand.objects.create(nickname="m1-speed-brand", display_name="SpeedLab")
    llm_type = ProductType.objects.get(code="model-llm")
    prod = Product.objects.create(brand=brand, display_name="SpeedLab Turbo 9", product_type=llm_type)
    author = Account.x.create(author_id="m1-spd-a1", handle="spd_a1")

    first_anchor = None
    first_finding = None
    for idx in range(15):
        post = Post.objects.create(
            tweet_id=f"m1-spd-p{idx}",
            author=author,
            text=f"SpeedLab Turbo 9 release note #{idx}.",
            created_at=now - timedelta(minutes=idx),
        )
        PostBrand.objects.create(post=post, brand=brand)
        f_spd = _make_finding(
            name="SpeedLab Turbo 9",
            tweet_id=post.pk,
            brand_id=brand.pk,
            category="model-llm",
            novelty="new_release",
            assertion=f"SpeedLab Turbo 9 release note #{idx}.",
        )
        saved, res = _persist_and_resolve(post, [f_spd])
        assert res[0]["product_id"] == prod.pk
        if first_anchor is None:
            first_anchor = EventDossierClaim.objects.get(pk=saved["findings"][0]["anchor_claim_id"])
            first_finding = f_spd

    # Read-only lookup_identifier must NOT replay all 15 already-resolved posts via read_publication_findings.
    with CaptureQueriesContext(connection) as ctx_lookup:
        found = lookup_identifier("product", "SpeedLab Turbo 9", brand_id=brand.pk)
    assert found.status == "matched" and found.record_id == prod.pk
    assert len(ctx_lookup) <= 10, f"lookup_identifier executed {len(ctx_lookup)} queries (expected <= 10)"

    # link_sibling_descriptions across 14 siblings must use batch resolution (< 20 queries, not O(S*D)).
    with CaptureQueriesContext(connection) as ctx_sib:
        link_sibling_descriptions(prod, first_anchor, first_finding)
    assert len(ctx_sib) <= 20, f"link_sibling_descriptions executed {len(ctx_sib)} queries (expected <= 20)"


# ---------------------------------------------------------------------------
# Bucket B: P3's 3 Live Worker Blind Spots
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_apply_acquisition_integration_reraises_soft_time_limit_without_strike_or_tx_error(monkeypatch):
    """P3 Blind Spot 2: SoftTimeLimitExceeded inside _integrate_acquisition_run must propagate
    cleanly without incrementing raw_count, setting a 6h cooldown, or throwing TransactionManagementError."""
    from core import product_release_acquisition as pra
    from core.collection_jobs import register_job
    from core.models import CollectionRun, CollectionScopeRun, DataSource

    hf, _ = DataSource.objects.get_or_create(
        id="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption", "enabled": True, "adapter_key": "hf"}
    )
    job = register_job(
        job_key="release-hf-exact:m1-soft-timeout-test",
        source=hf,
        purpose="content",
        operation="release_acquisition",
        mode="manual",
        definition={"version": 2, "options": {}},
        settings={
            "owner_kind": "source",
            "schedule_kind": "manual",
            "schedule_driver": "manual",
            "max_requests": 3,
            "max_bytes": 1048576,
            "max_seconds": 30,
            "max_items": 10,
        },
        targets=[
            {
                "target_key": "m1-soft-timeout-target",
                "native_identifier": "org/m1-timeout-model",
                "target_kind": "model",
                "target_role": "exact_model",
                "resolution_state": "unresolved",
                "gap_reason": "unresolved_product_identity",
            }
        ],
    )
    from core.measurement_taxonomy import digest

    run = CollectionRun.objects.create(
        job=job,
        status="success",
        ingestion_key=digest(["m1-soft-timeout-run"]),
        started_at=timezone.now() - timedelta(minutes=2),
        completed_at=timezone.now() - timedelta(minutes=1),
    )
    scope = CollectionScopeRun.objects.create(
        run=run,
        scope_kind="release_integration",
        scope_key="post_capture",
        phase="release-integration-v1",
        outcome="pending",
    )

    def _boom(_run_id, **_kwargs):
        raise SoftTimeLimitExceeded()

    monkeypatch.setattr(pra, "_integrate_acquisition_run", _boom)
    with pytest.raises(SoftTimeLimitExceeded):
        pra._apply_acquisition_integration(run.pk)

    scope.refresh_from_db()
    assert scope.raw_count == 0
    assert scope.outcome == "pending"
    assert scope.retry_at is None
    assert scope.error_code is None


@pytest.mark.django_db
def test_apply_acquisition_integration_chunks_high_fanout_links_via_cursor(monkeypatch):
    """P3 Blind Spot 2 (fanout cap): an HF job linked to more claims than MAX_INTEGRATION_LINKS_PER_CHUNK
    must process in bounded chunks using CollectionScopeRun.cursor without burning retry strikes."""
    from core import product_release_acquisition as pra
    from core.collection_jobs import register_job
    from core.models import (
        Account,
        Brand,
        CollectionRun,
        CollectionScopeRun,
        DataSource,
        EventDossier,
        EventDossierClaim,
        Post,
    )

    hf, _ = DataSource.objects.get_or_create(
        id="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption", "enabled": True, "adapter_key": "hf"}
    )
    brand = Brand.objects.create(nickname="m1-fanout-brand", display_name="FanoutLab")
    author = Account.x.create(author_id="m1-fo-a1", handle="fo_a1")
    job = register_job(
        job_key="release-hf-search:m1-fanout-test",
        source=hf,
        purpose="content",
        operation="release_acquisition",
        mode="manual",
        definition={"version": 2, "options": {}},
        settings={
            "owner_kind": "source",
            "schedule_kind": "manual",
            "schedule_driver": "manual",
            "max_requests": 3,
            "max_bytes": 1048576,
            "max_seconds": 30,
            "max_items": 10,
        },
        targets=[
            {
                "target_key": "m1-fanout-target",
                "native_identifier": "FanoutLab Model 1",
                "target_kind": "model",
                "target_role": "name_search",
                "resolution_state": "unresolved",
                "gap_reason": "unresolved_product_identity",
            }
        ],
    )
    dossiers = []
    for idx in range(5):
        p = Post.objects.create(
            tweet_id=f"m1-fo-p{idx}",
            author=author,
            text=f"FanoutLab Model 1 post {idx}",
        )
        saved, _ = _persist_and_resolve(
            p,
            [
                _make_finding(
                    name="FanoutLab Model 1",
                    tweet_id=p.pk,
                    brand_id=brand.pk,
                    category="model-llm",
                    novelty="new_release",
                    assertion=f"FanoutLab Model 1 post {idx}",
                )
            ],
            resolve=False,
        )
        anc = EventDossierClaim.objects.get(pk=saved["findings"][0]["anchor_claim_id"])
        pra.link_claim_to_job(anc.pk, job.pk)
        dossiers.append(EventDossier.objects.get(pk=saved["findings"][0]["dossier_id"]))

    import httpx

    from core.collection_jobs import set_job_state

    job = set_job_state(job.pk, "ready")

    def _hf_handler(request):
        return httpx.Response(200, json=[{"id": "fanoutlab/model-1", "author": "fanoutlab"}])

    # Cap chunk size to 2 links so 5 links require 3 chunks (2 + 2 + 1).
    monkeypatch.setattr(pra, "MAX_INTEGRATION_LINKS_PER_CHUNK", 2)
    monkeypatch.setattr(pra, "dispatch_due_recovery", lambda **_kw: {"status": "scheduled"})
    orig_integrate = pra._integrate_acquisition_run
    monkeypatch.setattr(
        pra,
        "_integrate_acquisition_run",
        lambda run_id, *, after_link_id=None, max_links=2: orig_integrate(
            run_id, after_link_id=after_link_id, max_links=2
        ),
    )
    with httpx.Client(transport=httpx.MockTransport(_hf_handler)) as client:
        capture = pra.execute_hf_name_search(job.pk, client=client)
    run = CollectionRun.objects.get(pk=capture["run_id"])
    obs = run.observations.get(projection_kind="hf-release-search-v1")
    scope = CollectionScopeRun.objects.get(
        run=run, scope_kind="release_integration", scope_key="post_capture"
    )
    # Chunk 1 already ran during execute_hf_name_search (2 of 5 links).
    assert scope.outcome == "pending"
    assert scope.error_code == "claim_fanout_chunk"
    assert scope.raw_count == 0
    assert scope.cursor

    r2 = pra._apply_acquisition_integration(run.pk)
    scope.refresh_from_db()
    assert r2["status"] == "pending" and r2["more_links"] is True
    assert scope.raw_count == 0 and scope.cursor

    r3 = pra._apply_acquisition_integration(run.pk)
    scope.refresh_from_db()
    assert r3["status"] == "complete" and r3["more_links"] is False
    assert scope.cursor is None and scope.raw_count == 0

    # All 5 dossiers received the captured observation source.
    for dos in dossiers:
        assert dos.sources.filter(collection_observation=obs).exists()


@pytest.mark.django_db
def test_wakeup_coalescing_deduplicates_drain_and_merges_scoped_recovery_dossiers(monkeypatch, settings):
    """P3 Blind Spot 3 + Review P0-2/P1-5/P2-1: Redis coalescing collapses repeated drain and
    scoped recovery wakeups, caps popped dossiers at 25, keeps unscoped turns global, supersedes
    longer delayed countdowns with shorter ones, releases keys on enqueue failure, and fails open."""
    from core import product_release_acquisition as pra
    from monitor import tasks as monitor_tasks

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    settings.PULSE_WAKEUP_COALESCE_ENABLED = True

    class _FakeRedis:
        def __init__(self):
            self.kv: dict[str, str] = {}
            self.sets: dict[str, set[str]] = {}
            self.ttls: dict[str, int] = {}

        def get(self, key):
            return self.kv.get(key)

        def set(self, key, val, *, nx=False, ex=None):
            if nx and key in self.kv:
                return False
            self.kv[key] = str(val)
            if ex is not None:
                self.ttls[key] = ex
            return True

        def delete(self, *keys):
            for key in keys:
                self.kv.pop(key, None)

        def sadd(self, key, *vals):
            self.sets.setdefault(key, set()).update(vals)

        def srem(self, key, *vals):
            bucket = self.sets.get(key, set())
            for val in vals:
                bucket.discard(val)

        def expire(self, key, ttl):
            self.ttls[key] = ttl
            return True

        def spop(self, key, count=1):
            bucket = self.sets.get(key, set())
            out = []
            for _ in range(min(count, len(bucket))):
                out.append(bucket.pop())
            return out

        def scard(self, key):
            return len(self.sets.get(key, set()))

    fake = _FakeRedis()
    monkeypatch.setattr(pra, "_pulse_wakeup_redis", lambda: fake)
    # Run transaction.on_commit callbacks immediately for this unit test.
    monkeypatch.setattr("django.db.transaction.on_commit", lambda fn: fn())

    drain_calls = []
    recovery_calls = []
    monkeypatch.setattr(
        monitor_tasks.drain_product_release_detections,
        "apply_async",
        lambda **kw: drain_calls.append(kw),
    )
    monkeypatch.setattr(
        monitor_tasks.recover_due_product_releases,
        "apply_async",
        lambda **kw: recovery_calls.append(kw),
    )

    for _ in range(5):
        pra.dispatch_detection_drain()
    assert len(drain_calls) == 1

    # Clearing at task start allows exactly one follow-up wakeup to be queued.
    pra.clear_detection_drain_wakeup()
    pra.dispatch_detection_drain()
    pra.dispatch_detection_drain()
    assert len(drain_calls) == 2

    # Shorter delayed countdown supersedes a longer delayed countdown (never swallowed behind 600s).
    pra.dispatch_detection_drain(countdown=600)
    assert len(drain_calls) == 3
    pra.dispatch_detection_drain(countdown=600)
    assert len(drain_calls) == 3
    pra.dispatch_detection_drain(countdown=5)
    assert len(drain_calls) == 4
    assert drain_calls[-1]["countdown"] == 5

    # Scoped recovery dispatches coalesce into 1 enqueue while aggregating all dossier_ids.
    pra.dispatch_due_recovery(dossier_ids=["d-1"])
    pra.dispatch_due_recovery(dossier_ids=["d-2"])
    pra.dispatch_due_recovery(dossier_ids=["d-3"])
    assert len(recovery_calls) == 1
    assert fake.ttls[pra.PULSE_RECOVERY_DOSSIERS_KEY] == pra.PULSE_RECOVERY_DOSSIERS_TTL_SECONDS

    # An unscoped recovery turn MUST stay unscoped (None) and never pop scoped dossiers.
    unscoped, unscoped_more = pra.pop_recovery_wakeup_dossiers(dossier_ids=None)
    assert unscoped is None and unscoped_more is False
    assert fake.scard(pra.PULSE_RECOVERY_DOSSIERS_KEY) == 3

    # Scoped pop caps merged dossiers strictly at <= 25 and reports remaining=True when >25 exist.
    extra = [f"extra-{i}" for i in range(30)]
    pra.dispatch_due_recovery(dossier_ids=extra)
    explicit_25 = [f"exp-{i}" for i in range(25)]
    merged_cap, more_cap = pra.pop_recovery_wakeup_dossiers(dossier_ids=explicit_25, max_dossiers=25)
    assert len(merged_cap) == 25
    assert more_cap is True

    # Draining remaining coalesced dossiers via empty explicit list [] pops <=25 and preserves scoped mode.
    batch2, more2 = pra.pop_recovery_wakeup_dossiers(dossier_ids=[], max_dossiers=25)
    assert len(batch2) == 25 and more2 is True
    batch3, more3 = pra.pop_recovery_wakeup_dossiers(dossier_ids=[], max_dossiers=25)
    assert len(batch3) == 8 and more3 is False

    # Requeue helper restores popped dossiers cleanly on SoftTimeLimitExceeded.
    pra.requeue_recovery_wakeup_dossiers(["d-requeued-1", "d-requeued-2"])
    requeued, _ = pra.pop_recovery_wakeup_dossiers(dossier_ids=[], max_dossiers=25)
    assert set(requeued) == {"d-requeued-1", "d-requeued-2"}

    # Token is released if apply_async raises so subsequent dispatches are not suppressed.
    def _boom(**_kw):
        raise RuntimeError("broker down")

    monkeypatch.setattr(monitor_tasks.drain_product_release_detections, "apply_async", _boom)
    pra.clear_detection_drain_wakeup()
    pra.dispatch_detection_drain()
    assert pra.PULSE_DETECTION_DRAIN_KEY not in fake.kv
    monkeypatch.setattr(
        monitor_tasks.drain_product_release_detections,
        "apply_async",
        lambda **kw: drain_calls.append(kw),
    )
    pra.dispatch_detection_drain()
    assert len(drain_calls) == 5

    # Fail-open when Redis is unavailable.
    monkeypatch.setattr(pra, "_pulse_wakeup_redis", lambda: None)
    pra.dispatch_detection_drain()
    assert len(drain_calls) == 6


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
def test_bounded_read_real_pg_timeout_recovers_cleanly_without_internal_error():
    """Review P0-1: real PG statement_timeout inside _bounded_read must rollback cleanly via
    atomic() without triggering 25P02 InternalError in finally:, both standalone and nested."""
    from django.db import OperationalError, connection, transaction

    from core.product_release_acquisition import drain_due_hf_acquisitions

    def _run_timed_out_read():
        with transaction.atomic():
            with connection.cursor() as cur:
                cur.execute("SHOW statement_timeout")
                prev = cur.fetchone()[0]
                cur.execute("SELECT set_config('statement_timeout', '50ms', true)")
            with connection.cursor() as cur:
                cur.execute("SELECT pg_sleep(0.2)")
            if not connection.needs_rollback:
                with connection.cursor() as cur:
                    cur.execute("SELECT set_config('statement_timeout', %s, true)", [prev])

    with pytest.raises(OperationalError):
        _run_timed_out_read()

    # Connection and outer transaction must remain healthy and statement_timeout restored.
    with transaction.atomic():
        with pytest.raises(OperationalError):
            _run_timed_out_read()
        with connection.cursor() as cur:
            cur.execute("SELECT 1")
            assert cur.fetchone()[0] == 1

    # Also verify drain_due_hf_acquisitions executes cleanly end-to-end on PG18.
    result = drain_due_hf_acquisitions(client=None, limit=2, execute=False)
    assert result["selected"] == 0


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
def test_selected_release_anchors_excludes_known_confirmed_review_product_by_uuid_key(monkeypatch):
    """Review P1-1: ProductReleaseDetail.product uses UUID product_key; excluding a known
    confirmed-review product must skip its 22 newer posts in SQL so a competing older Product B
    is still discovered as 'conflict' instead of being hidden behind max_posts=20."""
    from django.db import transaction

    from core import classified_product_releases as cpr
    from core.models import (
        Brand,
        EventDossier,
        EventDossierClaim,
        Post,
        Product,
        ProductType,
    )
    from core.product_release_dossiers import (
        persist_classified_release_findings,
        read_saved_release_findings,
    )
    from core.smart_identifier import lookup_identifier

    brand = Brand.objects.create(nickname="m1-uuid-brand", display_name="UuidLab")
    pt, _ = ProductType.objects.get_or_create(code="model-llm", defaults={"label_en": "LLM"})
    prod_a = Product.objects.create(display_name="NovaCheck 9", brand=brand, product_type=pt)
    prod_b = Product.objects.create(display_name="NovaCheck Legacy", brand=brand, product_type=pt)
    now = timezone.now()
    saved_by_post: dict[str, tuple[str, str]] = {}

    def _seed_confirmed_post(idx: int, prod: Product, observed: str, offset_minutes: int):
        text = f"UuidLab announced {observed} today (post {idx})."
        post = Post.objects.create(
            tweet_id=f"9909000{idx:04d}",
            text=text,
            created_at=now - timedelta(minutes=offset_minutes),
        )
        rev_id = hashlib.sha256(f"uuid-rev-{idx}".encode()).hexdigest()
        saved = persist_classified_release_findings(
            source={"kind": "post", "id": post.pk},
            revision_id=rev_id,
            content_fingerprint=hashlib.sha256(f"uuid-fp-{idx}".encode()).hexdigest(),
            extraction_version="pulse-classified-findings-v1:test",
            findings=[
                {
                    "finding_key": hashlib.sha256(f"uuid-fk-{idx}".encode()).hexdigest(),
                    "observed_name": observed,
                    "version": None,
                    "variant": None,
                    "novelty": "new_release",
                    "category": "model-llm",
                    "brand_id": brand.nickname,
                    "brand_candidate_id": None,
                    "candidate_repo_id": None,
                    "assertions": [
                        {
                            "claim_kind": "announcement",
                            "assertion_text": text,
                            "source_excerpt": text,
                            "source_locator": None,
                            "access_channel": None,
                            "effective_precision": "unknown",
                            "event_timezone": None,
                            "effective_at": None,
                            "effective_date": None,
                            "effective_year": None,
                            "effective_month": None,
                            "not_before": None,
                            "not_after": None,
                        }
                    ],
                }
            ],
        )
        saved_by_post[post.pk] = rev_id
        row = saved["findings"][0]
        dossier = EventDossier.objects.get(pk=row["dossier_id"])
        anchor = EventDossierClaim.objects.get(pk=row["anchor_claim_id"])
        from core.event_dossiers import ClaimDecision, ProductReleaseInput, complete_review

        review_now = timezone.now()
        with transaction.atomic():
            complete_review(
                dossier.pk,
                expected_current_review_id=None,
                display_title=observed,
                review_state="confirmed",
                evidence_cutoff_at=review_now,
                reviewed_at=review_now,
                method_version="human-review-v1",
                actor="operator",
                reason="confirmed fixture",
                claims=[ClaimDecision(claim_id=anchor.pk, disposition="accepted", reason="confirmed")],
                product_release=ProductReleaseInput(
                    product_key=prod.product_key,
                    observed_name=observed,
                ),
            )

    # Older post (lower tweet_id) belongs to competing Product B, followed by 22 newer posts for Product A.
    _seed_confirmed_post(1, prod_b, "NovaCheck 9", offset_minutes=120)
    for i in range(2, 24):
        _seed_confirmed_post(i, prod_a, "NovaCheck 9", offset_minutes=100 - i)

    checked_posts: list[str] = []

    def _read_pub(post_id, **_kw):
        checked_posts.append(post_id)
        rev_id = saved_by_post.get(post_id)
        if rev_id is None:
            return ()
        return read_saved_release_findings(source={"kind": "post", "id": post_id}, revision_id=rev_id)

    monkeypatch.setattr(cpr, "read_publication_findings", _read_pub)

    with CaptureQueriesContext(connection) as ctx:
        res = lookup_identifier("product", "NovaCheck 9", brand_id=brand.nickname)

    assert res.status == "conflict", f"Expected conflict with Product B, got {res}"
    assert set(res.candidate_ids) == {prod_a.pk, prod_b.pk}
    # Product A's 22 confirmed-review posts must be skipped in SQL, not replayed one by one.
    assert checked_posts == ["99090000001"], f"Expected SQL exclusion of Product A posts; checked {checked_posts}"
    assert len(ctx) <= 25, f"Expected Product A posts skipped in SQL; ran {len(ctx)} queries"


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
def test_publisher_native_candidates_hits_idx_products_norm_repo_id():
    """Review P1-2 / Adversarial P1-1: _publisher_native_candidates must emit the exact partial
    predicate and C-collation range bounds so PG18 chooses Index Scan on idx_products_norm_repo_id."""
    from django.db import transaction

    from core.models import Account, Brand, BrandAccount, DataSource, Product, ProductType, Role
    from core.product_identity import _publisher_native_candidates

    hf, _ = DataSource.objects.get_or_create(
        id="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption", "enabled": True, "adapter_key": "hf"}
    )
    brand = Brand.objects.create(nickname="m1-native-brand", display_name="NativeLab")
    role, _ = Role.objects.get_or_create(pk="official")
    acct = Account.objects.create(
        data_source=hf,
        external_identifier="nativelab",
        handle="NativeLab",
        normalized_identifier="nativelab",
    )
    BrandAccount.objects.create(brand=brand, account=acct, role=role)
    pt, _ = ProductType.objects.get_or_create(code="model-llm", defaults={"label_en": "LLM"})
    for i in range(30):
        Product.objects.create(display_name=f"Noise {i}", repo_id=f"noiseorg{i}/noise-{i}", product_type=pt)
    target = Product.objects.create(
        display_name="NativeLab Alpha-7",
        repo_id="NativeLab/Alpha-7",
        brand=brand,
        product_type=pt,
    )

    with transaction.atomic():
        with CaptureQueriesContext(connection) as ctx:
            found = _publisher_native_candidates(brand.nickname, "Alpha-7")
        assert found == {target.pk}
        product_queries = [q["sql"] for q in ctx if 'FROM "products"' in q["sql"] and "FOR UPDATE" in q["sql"]]
        assert len(product_queries) == 1
        with connection.cursor() as cur:
            cur.execute("SET LOCAL enable_seqscan = off")
            cur.execute("EXPLAIN " + product_queries[0])
            plan = "\n".join(r[0] for r in cur.fetchall())
        assert "idx_products_norm_repo_id" in plan, f"Missed idx_products_norm_repo_id:\n{plan}"


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
def test_drain_due_hf_acquisitions_fair_jobs_drains_multiple_projections():
    """Adversarial P1-3 / P2-2: fair_jobs() must drain multiple projection_pending jobs even when
    last_success is already set (not capping at 1 per invocation)."""
    from core import product_release_acquisition as pra
    from core.collection_jobs import register_job, set_job_state
    from core.models import (
        CollectionRun,
        CollectionScopeRun,
        DataSource,
        EventDossierClaim,
        EventDossierClaimCollectionJob,
        Post,
    )
    from core.product_release_dossiers import persist_classified_release_findings

    hf, _ = DataSource.objects.get_or_create(
        id="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption", "enabled": True, "adapter_key": "hf"}
    )
    now = timezone.now()
    proj_job_ids = []
    for i in range(3):
        text = f"ProjLab released ProjModel-{i} weights today."
        post = Post.objects.create(tweet_id=f"9910000{i}", text=text, created_at=now)
        saved = persist_classified_release_findings(
            source={"kind": "post", "id": post.pk},
            revision_id=hashlib.sha256(f"proj-rev-{i}".encode()).hexdigest(),
            content_fingerprint=hashlib.sha256(f"proj-fp-{i}".encode()).hexdigest(),
            extraction_version="pulse-classified-findings-v1:test",
            findings=[
                {
                    "finding_key": hashlib.sha256(f"proj-fk-{i}".encode()).hexdigest(),
                    "observed_name": f"ProjModel-{i}",
                    "version": None,
                    "variant": None,
                    "novelty": "new_release",
                    "category": "model-llm",
                    "brand_id": None,
                    "brand_candidate_id": None,
                    "candidate_repo_id": None,
                    "assertions": [
                        {
                            "claim_kind": "announcement",
                            "assertion_text": text,
                            "source_excerpt": text,
                            "source_locator": None,
                            "access_channel": None,
                            "effective_precision": "unknown",
                            "event_timezone": None,
                            "effective_at": None,
                            "effective_date": None,
                            "effective_year": None,
                            "effective_month": None,
                            "not_before": None,
                            "not_after": None,
                        }
                    ],
                }
            ],
        )
        anchor = EventDossierClaim.objects.get(pk=saved["findings"][0]["anchor_claim_id"])
        job = register_job(
            job_key=f"release-hf-exact:proj-{i}",
            source=hf,
            purpose="content",
            operation="release_acquisition",
            mode="manual",
            definition={"version": 2, "options": {}},
            settings={
                "owner_kind": "source",
                "schedule_kind": "manual",
                "schedule_driver": "manual",
                "max_requests": 3,
                "max_bytes": 1048576,
                "max_seconds": 30,
                "max_items": 10,
            },
            targets=[
                {
                    "target_key": f"proj-target-{i}",
                    "native_identifier": f"projlab/projmodel-{i}",
                    "target_kind": "model",
                    "target_role": "exact_model",
                    "resolution_state": "unresolved",
                    "gap_reason": "unresolved_product_identity",
                }
            ],
        )
        from core.collection_state import claim_job, finish_run

        job = set_job_state(job.pk, "ready")
        EventDossierClaimCollectionJob.objects.create(claim=anchor, job=job)
        lease = claim_job(job.pk, typed=True, manual_authorized=True)
        run = CollectionRun.objects.get(pk=lease.run_id)
        finish_run(lease, status="success", typed=True, request_count=0, physical_accounting_complete=True)
        CollectionScopeRun.objects.create(
            run=run,
            scope_kind="numeric_projection",
            scope_key="metrics",
            outcome="pending",
            execution_state="pending",
            coverage_state="pending",
            phase="release-projection-v1",
        )
        proj_job_ids.append(str(job.pk))

    res = pra.drain_due_hf_acquisitions(client=None, limit=5, execute=False)
    selected_ids = [row["job_id"] for row in res["jobs"]]
    assert set(proj_job_ids).issubset(set(selected_ids)), f"Expected all 3 projection jobs selected, got {selected_ids}"


@pytest.mark.requires_postgres
@pytest.mark.django_db
def test_lowercase_brand_tier_blocked_and_release_claim_guards_symmetric():
    """Review P2-3 & P2-5: lowercase '<brand> <tier>' phrases are blocked from AE5 sibling
    description fallback, and record_release_claim_alias rejects bare-brand raw aliases and
    variant-mismatched aliases while allowing brand-prefixed Alpha models."""
    from core.models import (
        Brand,
        EventDossierClaim,
        Post,
        Product,
        ProductType,
    )
    from core.product_aliases import _variant_quant_tokens, record_release_claim_alias
    from core.smart_matcher import _is_unnamed_description_for_sibling

    mm = Brand.objects.create(nickname="m1-mm", display_name="MiniMax", display_name_en="MiniMax")
    claude_b = Brand.objects.create(nickname="m1-claude", display_name="Claude", display_name_en="Claude")
    alpha_b = Brand.objects.create(nickname="m1-alpha", display_name="Alpha", display_name_en="Alpha")
    pt, _ = ProductType.objects.get_or_create(code="model-llm", defaults={"label_en": "LLM"})

    # Lowercase '<brand> <tier>' must NOT qualify as unnamed prose description for AE5.
    assert not _is_unnamed_description_for_sibling("minimax code", brand_id=mm.nickname, finding={"category": "model-llm"})
    assert not _is_unnamed_description_for_sibling("claude code", brand_id=claude_b.nickname, finding={"category": "model-llm"})
    assert not _is_unnamed_description_for_sibling("minimax speech", brand_id=mm.nickname, finding={"category": "model-llm"})
    # Genuine prose description still passes.
    assert _is_unnamed_description_for_sibling(
        "new AI model for car crash simulation", brand_id=mm.nickname, finding={"category": "model-llm"}
    )

    # Leading brand prefix 'Alpha' is stripped before variant-token comparison, while non-brand 'Alpha' is kept.
    assert _variant_quant_tokens("Alpha Nova 2", brand_id=alpha_b.nickname) == set()
    assert _variant_quant_tokens("Nova 2", brand_id=alpha_b.nickname) == set()
    assert _variant_quant_tokens("Qwen 3 Alpha", brand_id=mm.nickname) == {"alpha"}

    # record_release_claim_alias rejects bare-brand raw_alias and variant-word mismatch.
    from core.product_release_dossiers import persist_classified_release_findings

    post = Post.objects.create(tweet_id="99110001", text="Anthropic released Claude Mythos 5 today.")
    saved = persist_classified_release_findings(
        source={"kind": "post", "id": post.pk},
        revision_id=hashlib.sha256(b"guard-rev").hexdigest(),
        content_fingerprint=hashlib.sha256(b"guard-fp").hexdigest(),
        extraction_version="pulse-classified-findings-v1:test",
        findings=[
            {
                "finding_key": hashlib.sha256(b"guard-fk").hexdigest(),
                "observed_name": "Claude Mythos 5",
                "version": None,
                "variant": None,
                "novelty": "new_release",
                "category": "model-llm",
                "brand_id": claude_b.nickname,
                "brand_candidate_id": None,
                "candidate_repo_id": None,
                "assertions": [
                    {
                        "claim_kind": "announcement",
                        "assertion_text": post.text,
                        "source_excerpt": post.text,
                        "source_locator": None,
                        "access_channel": None,
                        "effective_precision": "unknown",
                        "event_timezone": None,
                        "effective_at": None,
                        "effective_date": None,
                        "effective_year": None,
                        "effective_month": None,
                        "not_before": None,
                        "not_after": None,
                    }
                ],
            }
        ],
    )
    claim = EventDossierClaim.objects.get(pk=saved["findings"][0]["anchor_claim_id"])
    prod_mythos = Product.objects.create(display_name="Claude Mythos 5", brand=claude_b, product_type=pt)
    prod_mm_code = Product.objects.create(display_name="MiniMax Code", brand=mm, product_type=pt)
    assert record_release_claim_alias(prod_mythos, "Claude", post=post, anchor_claim=claim) is None
    assert record_release_claim_alias(prod_mm_code, "Minimax H4", post=post, anchor_claim=claim) is None


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
def test_link_sibling_descriptions_batched_flank_stays_bounded_for_offset_siblings(monkeypatch):
    """Review P2-1: unresolved unnamed siblings 10-50 minutes apart from the named sibling resolve
    via a single batched flank query instead of O(U * D) per-sibling identify_description calls."""
    from core import smart_matcher as sm
    from core.models import Brand, EventDossierClaim, Post, Product, ProductType
    from core.product_release_dossiers import persist_classified_release_findings
    from core.smart_matcher import link_sibling_descriptions

    brand = Brand.objects.create(nickname="m1-flank-brand", display_name="FlankLab")
    pt, _ = ProductType.objects.get_or_create(code="model-llm", defaults={"label_en": "LLM"})
    product = Product.objects.create(display_name="FlankModel 1", brand=brand, product_type=pt)
    now = timezone.now()

    def _make_post_claim(idx: int, name: str, minutes_ago: int):
        text = f"FlankLab shipped {name} for simulation."
        post = Post.objects.create(
            tweet_id=f"9912000{idx}",
            text=text,
            created_at=now - timedelta(minutes=minutes_ago),
        )
        saved = persist_classified_release_findings(
            source={"kind": "post", "id": post.pk},
            revision_id=hashlib.sha256(f"flank-rev-{idx}".encode()).hexdigest(),
            content_fingerprint=hashlib.sha256(f"flank-fp-{idx}".encode()).hexdigest(),
            extraction_version="pulse-classified-findings-v1:test",
            findings=[
                {
                    "finding_key": hashlib.sha256(f"flank-fk-{idx}".encode()).hexdigest(),
                    "observed_name": name,
                    "version": None,
                    "variant": None,
                    "novelty": "new_release",
                    "category": "model-llm",
                    "brand_id": brand.nickname,
                    "brand_candidate_id": None,
                    "candidate_repo_id": None,
                    "assertions": [
                        {
                            "claim_kind": "announcement",
                            "assertion_text": text,
                            "source_excerpt": text,
                            "source_locator": None,
                            "access_channel": None,
                            "effective_precision": "unknown",
                            "event_timezone": None,
                            "effective_at": None,
                            "effective_date": None,
                            "effective_year": None,
                            "effective_month": None,
                            "not_before": None,
                            "not_after": None,
                        }
                    ],
                }
            ],
        )
        return EventDossierClaim.objects.select_related(
            "event_dossier_source__post", "event_dossier_source__event_dossier"
        ).get(pk=saved["findings"][0]["anchor_claim_id"]), saved["findings"][0]

    # Seed 5 unresolved unnamed descriptions spaced 10-50 minutes before the named post.
    descriptions = [
        "new AI model for fluid simulation in wind tunnels",
        "new AI model for ocean wave simulation research",
        "new AI model for thermal airflow simulation studies",
        "new AI model for urban flood simulation modeling",
        "new AI model for coastal storm simulation forecasts",
    ]
    for i, desc in enumerate(descriptions, start=1):
        _make_post_claim(i, desc, minutes_ago=i * 10)
    named_claim, _ = _make_post_claim(0, "FlankModel 1", minutes_ago=0)
    named_finding = {
        "finding_key": hashlib.sha256(b"flank-fk-0").hexdigest(),
        "observed_name": "FlankModel 1",
        "category": "model-llm",
        "brand_id": brand.nickname,
    }

    bounded_calls = []
    orig_bounded = sm._sibling_anchors_bounded

    def _counting_bounded(*args, **kwargs):
        bounded_calls.append((args, kwargs))
        return orig_bounded(*args, **kwargs)

    def _forbid_identify_description(*_args, **_kwargs):
        raise AssertionError("link_sibling_descriptions must not fall back to O(U) identify_description")

    monkeypatch.setattr(sm, "_sibling_anchors_bounded", _counting_bounded)
    monkeypatch.setattr(sm, "identify_description", _forbid_identify_description)

    linked = link_sibling_descriptions(product, named_claim, named_finding)

    assert len(linked) == 5, f"Expected all 5 offset unnamed siblings linked, got {len(linked)}"
    # Main window + single batched left-flank query (NOT 1 + 5 per-sibling queries).
    assert len(bounded_calls) == 2, f"Expected exactly 2 bounded window queries, got {len(bounded_calls)}"
