"""PostgreSQL unit and integration tests for core.product_aliases and review_product_alias (U3)."""

from __future__ import annotations

import io
import json
import uuid

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, transaction
from django.utils import timezone

from core.collection_capture import archive_document
from core.event_dossiers import add_claim
from core.identifier_namespaces import namespace_id
from core.models import (
    Account,
    Brand,
    BrandCompany,
    BrandDiscoveryCandidate,
    BrandDiscoveryCandidateToken,
    Company,
    DataSource,
    EventDossier,
    EventDossierSource,
    EventKind,
    MeasurementSubject,
    MetricCollectionContract,
    Post,
    PostBrand,
    PostBrandClassificationJudgment,
    Product,
    ProductAlias,
    ProductAliasEvidence,
    ProductType,
    ReleaseMaturity,
    SourceSubjectMapping,
    TaxonomyVersion,
)
from core.product_aliases import (
    is_admissible_runtime_alias,
    lookup_product_identifiers,
    normalize_name_alias,
    normalize_native_slug,
    product_aliases_for_product,
    record_manual_alias,
    record_mapping_alias,
    record_release_claim_alias,
    record_runtime_observed_alias,
    review_product_alias,
)
from core.product_release_pipeline import merge_dossiers, record_intake_decision

pytestmark = [pytest.mark.requires_postgres, pytest.mark.django_db(transaction=True)]


def _ensure_source(source_id: str) -> DataSource:
    source, _ = DataSource.objects.get_or_create(
        id=source_id,
        defaults={
            "name": source_id.upper(),
            "source_type": "model_adoption",
            "enabled": True,
            "adapter_key": source_id,
        },
    )
    return source


def _make_catalog_mapping(
    product: Product,
    *,
    source_id: str,
    subject_kind: str,
    scope_code: str,
    external_identifier: str,
    normalized_identifier: str,
    role: str = "dedicated_product",
    purpose: str = "catalog",
    identifier_metadata: dict | None = None,
) -> SourceSubjectMapping:
    source = _ensure_source(source_id)
    subject, _ = MeasurementSubject.objects.get_or_create(
        product=product,
        defaults={"subject_kind": "product"},
    )
    scope = namespace_id(source_id, subject_kind, scope_code)
    contract = None
    if purpose == "metric":
        taxonomy, _ = TaxonomyVersion.objects.get_or_create(
            version_hash="9" * 64,
            defaults={"snapshot": {}, "reviewed_by": "tester"},
        )
        contract = MetricCollectionContract.objects.create(
            taxonomy_version=taxonomy,
            contract_hash=uuid.uuid4().hex + uuid.uuid4().hex,
            catalog_hash="a" * 64,
            mapping_hash="b" * 64,
            methodology_hash="c" * 64,
            catalog_snapshot={},
            source_configuration={},
            methodology={},
            reviewed_by="tester",
        )
    return SourceSubjectMapping.objects.create(
        purpose=purpose,
        contract=contract,
        source=source,
        source_subject_kind=subject_kind,
        identifier_scope_id=scope,
        external_identifier=external_identifier,
        normalized_identifier=normalized_identifier,
        subject=subject,
        mapping_hash=uuid.uuid4().hex + uuid.uuid4().hex,
        evidence_url="https://example.org/evidence",
        identity_snapshot={"role": role},
        identifier_metadata={"role": role, **(identifier_metadata or {})},
        reviewed_by="tester",
    )


def _create_release_post_and_dossier(
    *,
    tweet_id: str,
    author: Account | None,
    brand: Brand,
    product: Product,
    text: str,
    observed_name: str,
    alternate_name: str | None = None,
    version: str | None = None,
    variant: str | None = None,
    identity_key_char: str = "1",
    is_retweet: bool = False,
    is_quote: bool = False,
    quoted_status: Post | None = None,
    conversation_id: str | None = None,
):
    from core.classified_product_releases import (
        _encoded,
        _output_manifest,
    )

    post = Post.objects.create(
        tweet_id=tweet_id,
        author=author,
        text=text,
        tweet_url=f"https://x.com/i/status/{tweet_id}",
        created_at=timezone.now(),
        is_retweet=is_retweet,
        is_quote=is_quote,
        quoted_status_id=quoted_status,
        conversation_id=conversation_id,
    )
    PostBrand.objects.get_or_create(post=post, brand=brand)

    import hashlib

    finding_key = hashlib.sha256(f"{tweet_id}:{observed_name}".encode()).hexdigest()
    finding = {
        "finding_key": finding_key,
        "observed_name": observed_name,
        "brand_id": brand.pk,
        "brand_candidate_id": None,
        "category": "model-llm",
        "novelty": "new_release",
        "version": version,
        "variant": variant,
        "candidate_repo_id": None,
        "issuer_evidence": None,
        "assertions": [
            {
                "claim_kind": "release_report",
                "assertion_text": observed_name,
                "source_excerpt": text,
                "source_locator": post.tweet_url,
            }
        ],
    }
    if alternate_name is not None:
        finding["alias_evidence"] = {
            "observed_name": alternate_name,
            "source_excerpt": text,
            "source_locator": post.tweet_url,
        }

    # Persist directly via archive + dossier + publication judgment so read_publication_findings resolves live
    fingerprint = hashlib.sha256(f"fp:{tweet_id}".encode()).hexdigest()
    revision_id = hashlib.sha256(
        _encoded({"post_id": post.pk, "fingerprint": fingerprint, "producer": "pulse-release-only-v1"}).encode()
    ).hexdigest()
    packet = {
        "schema": "pulse-release-intake-v1",
        "source": {"kind": "post", "id": post.pk},
        "revision_id": revision_id,
        "content_fingerprint": fingerprint,
        "extraction_version": "compressed8-pulse-content-v2",
        "finding": finding,
    }
    archive = archive_document(
        json.dumps(packet, sort_keys=True, separators=(",", ":")).encode(),
        encoding="selected-json-canonical-v1",
        capture_kind="product_release_intake",
    )
    dossier = EventDossier.objects.create(
        event_kind_reference=EventKind.objects.get(code="product_release"),
        identity_key=hashlib.sha256(f"dossier:{tweet_id}:{identity_key_char}".encode()).hexdigest(),
    )
    source = EventDossierSource.objects.create(event_dossier=dossier, post=post)
    maturity = ReleaseMaturity.objects.order_by("code").first()
    anchor = add_claim(
        source.pk,
        claim_kind="release_report",
        scope_key=f"pulse-finding-v1:{finding_key}",
        assertion_text=observed_name,
        source_excerpt=text,
        source_locator=post.tweet_url,
        extraction_version=f"pulse-classified-findings-v1:{revision_id}",
        source_archive_id=archive.pk,
        reported_brand_id=brand.pk,
        release_maturity_id=maturity.pk,
    )
    add_claim(
        source.pk,
        claim_kind="release_context",
        scope_key=f"pulse-self-identity-v1:{finding_key}",
        assertion_text="Test resolved identity",
        source_excerpt=text,
        source_locator=post.tweet_url,
        extraction_version="pulse-product-identity-v1",
        source_archive_id=archive.pk,
        reported_brand_id=brand.pk,
        reported_product_id=product.pk,
    )
    PostBrandClassificationJudgment.objects.create(
        post=post,
        brand=brand,
        stage="content",
        contract_version="pulse-release-only-v1",
        taxonomy_version="pulse-release-only-v1",
        prompt_version="compressed8-pulse-content-v2",
        selector_version="pulse-release-only-v1",
        provider_role="classifier-release",
        model="test-model",
        revision_id=revision_id,
        input_context_fingerprint=fingerprint,
        validation_state="release_only",
        canonical_judgment={},
        changes_json={
            "release_output": _output_manifest([finding]),
            "brand_ids": [brand.pk],
        },
    )
    return post, dossier, anchor, finding


def test_normalizers_and_unified_lookup_happy_path_and_read_only():
    assert normalize_name_alias("\u3000Qwen\u00a04_Pro  Éclair\t") == "qwen-4-pro-éclair"
    assert normalize_native_slug(" Org/My_Model\u3000") == "org/my_model"
    assert normalize_native_slug("Org/My_Model") != normalize_native_slug("Org/My-Model")

    brand = Brand.objects.create(nickname="qwen_srv", display_name="Qwen")
    active = Product.objects.create(brand=brand, display_name="Qwen 4 Pro", repo_id="Qwen/Qwen4_Pro")
    inactive = Product.objects.create(brand=brand, display_name="Qwen Private", private=True)

    gh_mapping = _make_catalog_mapping(
        active,
        source_id="github",
        subject_kind="repository",
        scope_code="repository_id",
        external_identifier="901234",
        normalized_identifier="901234",
        role="dedicated_product",
    )
    arena_mapping = _make_catalog_mapping(
        active,
        source_id="arena",
        subject_kind="model",
        scope_code="arena_model_name",
        external_identifier="qwen-4-pro-arena",
        normalized_identifier="qwen-4-pro-arena",
        role="dedicated_model",
    )
    record_mapping_alias(active, gh_mapping, "QwenLM/Qwen4-Pro")
    manual = record_manual_alias(
        active,
        "Q4P Curated",
        reviewed_by="allen",
        review_reason="curated shorthand",
    )

    # Read-only guarantee: lookup_product_identifiers executes zero INSERT/UPDATE/DELETE statements
    queries: list[str] = []

    def _capture(execute, sql_text, params, many, context):
        queries.append(sql_text.lstrip().upper())
        return execute(sql_text, params, many, context)

    with connection.execute_wrapper(_capture):
        assert [h.product_id for h in lookup_product_identifiers("qwen-4-pro")] == [active.pk]
        assert [h.product_id for h in lookup_product_identifiers("Qwen/Qwen4_Pro")] == [active.pk]
        assert lookup_product_identifiers("Qwen/Qwen4-Pro") == []
        # Bare numeric GitHub repository_id excluded; Arena non-slash slug matched
        assert lookup_product_identifiers("901234") == []
        assert [h.product_id for h in lookup_product_identifiers("qwen-4-pro-arena")] == [active.pk]
        # Provider-qualified lookup resolves GitHub numeric ID directly
        pq = lookup_product_identifiers("github:repository_id:901234")
        assert len(pq) == 1 and pq[0].product_id == active.pk and str(gh_mapping.pk) in pq[0].evidence
        # Provider slug alias includes catalog mapping pk in evidence
        gh_hits = lookup_product_identifiers("QwenLM/Qwen4-Pro")
        assert len(gh_hits) == 1 and gh_hits[0].product_id == active.pk
        assert str(gh_mapping.pk) in gh_hits[0].evidence
        # Manual alias resolves
        man_hits = lookup_product_identifiers("q4p-curated")
        assert len(man_hits) == 1 and man_hits[0].product_alias_id == manual.pk
        # Inactive product excluded by default, returned with include_inactive=True
        assert lookup_product_identifiers("Qwen Private") == []
        assert [h.product_id for h in lookup_product_identifiers("Qwen Private", include_inactive=True)] == [inactive.pk]

    assert not any(q.startswith(("INSERT", "UPDATE", "DELETE")) for q in queries)
    assert [a.pk for a in product_aliases_for_product(active.pk, alias_kinds=("manual_alias",))] == [manual.pk]
    assert arena_mapping.pk is not None


def test_record_mapping_alias_rejects_metric_purpose_and_deploy1_legacy_fallback():
    brand = Brand.objects.create(nickname="leg_brand", display_name="LegacyBrand")
    product = Product.objects.create(brand=brand, display_name="Legacy Model")
    metric_mapping = _make_catalog_mapping(
        product,
        source_id="openrouter",
        subject_kind="model",
        scope_code="rankings_permaslug",
        external_identifier="org/metric-model",
        normalized_identifier="org/metric-model",
        purpose="metric",
    )
    with pytest.raises(ValueError, match="purpose='catalog'"):
        record_mapping_alias(product, metric_mapping, "org/metric-alias")

    # Unbackfilled legacy mapping alias resolves when include_legacy_fallback=True
    legacy_mapping = _make_catalog_mapping(
        product,
        source_id="github",
        subject_kind="repository",
        scope_code="repository_id",
        external_identifier="555777",
        normalized_identifier="555777",
        identifier_metadata={"aliases": ["org/unbackfilled-slug"]},
    )
    hits_on = lookup_product_identifiers("org/unbackfilled-slug", include_legacy_fallback=True)
    assert len(hits_on) == 1 and hits_on[0].product_id == product.pk and str(legacy_mapping.pk) in hits_on[0].evidence
    hits_off = lookup_product_identifiers("org/unbackfilled-slug", include_legacy_fallback=False)
    assert hits_off == []


def test_runtime_observed_admission_gate_corroboration_observe_only_and_scoping():
    company = Company.objects.create(nickname="anthropic_srv")
    brand = Brand.objects.create(nickname="claude_srv", display_name="Claude")
    sibling_brand = Brand.objects.create(nickname="anthropic_brand_srv", display_name="Anthropic")
    other_brand = Brand.objects.create(nickname="other_srv", display_name="OtherCo")
    BrandCompany.objects.create(brand=brand, company=company)
    BrandCompany.objects.create(brand=sibling_brand, company=company)

    llm_type = ProductType.objects.get(code="model-llm")
    claude_haiku = Product.objects.create(brand=brand, display_name="Claude Haiku 5.5", product_type=llm_type)
    qwen_32b = Product.objects.create(brand=other_brand, display_name="Qwen 3 32B", product_type=llm_type)
    gemini_pro = Product.objects.create(brand=other_brand, display_name="Gemini 2.5 Pro", product_type=llm_type)
    cjk_product = Product.objects.create(brand=other_brand, display_name="腾讯混元大模型3", product_type=llm_type)

    # Seed a BrandDiscoveryCandidateToken to verify admission gate blocks it
    cand = BrandDiscoveryCandidate.objects.create(
        observed_name="DiscovTok",
        candidate_identity="discov-tok-srv",
        first_observed_at=timezone.now(),
        last_observed_at=timezone.now(),
    )
    BrandDiscoveryCandidateToken.objects.create(
        candidate=cand,
        form="DiscovTok",
        kind="spelling",
        script="Latin",
        first_observed_at=timezone.now(),
        last_observed_at=timezone.now(),
    )

    # Admission gate rejections (AE4 + A1 #1)
    rejected_examples = [
        ("M4", claude_haiku),
        ("H3", claude_haiku),
        ("Flash 2.0", claude_haiku),
        ("Pro 2.5", claude_haiku),
        ("Mini 4", claude_haiku),
        ("Coder 32B", qwen_32b),
        ("new AI model for car crash simulation", claude_haiku),
        ("Claude", claude_haiku),              # brand label
        ("anthropic_srv", claude_haiku),       # company label
        ("DiscovTok", claude_haiku),           # BrandDiscoveryCandidateToken
        ("Claude-Haiku_5.5", claude_haiku),    # self canonical duplicate
        ("Qwen 3 32B GGUF", qwen_32b),         # added quantization token
        ("Qwen 3 32B Mini", qwen_32b),         # altered variant token
        ("Gemini 2.5", gemini_pro),            # stripped tier token
        ("A" * 65, claude_haiku),              # > 64 chars runtime_observed limit
        ("A" * 260, claude_haiku),             # > 256 chars normalized limit
        ("Qwen 4 Pro", claude_haiku),          # competing product check below
    ]
    # Add competing confirmed product for "Qwen 4 Pro"
    Product.objects.create(brand=other_brand, display_name="Qwen 4 Pro", product_type=llm_type)

    for bad_name, prod in rejected_examples:
        ok, _ = is_admissible_runtime_alias(bad_name, prod)
        assert ok is False, f"Expected {bad_name!r} to be rejected for {prod.display_name!r}"

    # CJK 2-3 char product name accepted when otherwise eligible
    ok_cjk, reason_cjk = is_admissible_runtime_alias("混元3", cjk_product)
    assert ok_cjk is True, reason_cjk

    # Preview-resolved finding rejected
    ok_prev, _ = is_admissible_runtime_alias(
        "SecretCodename",
        claude_haiku,
        finding={"policy_version": "pulse-publisher-preview-v1"},
    )
    assert ok_prev is False

    # Outer transaction safety: calling with over-long string inside @transaction.atomic never aborts
    a1 = Account.x.create(author_id="rt-a1")
    a2 = Account.x.create(author_id="rt-a2")
    p1 = Post.objects.create(tweet_id="rt-p1", author=a1, text="Testing Haiku 5.5 today")
    with transaction.atomic():
        assert record_runtime_observed_alias(claude_haiku, "X" * 300, post=p1) is None
        assert Product.objects.filter(pk=claude_haiku.pk).exists()

    # AE3: independent-author corroboration with suffix brand scoping ("Haiku 5.5" -> scoped to claude_srv)
    row = record_runtime_observed_alias(claude_haiku, "Haiku 5.5", post=p1)
    assert row is not None
    assert row.trust_status == ProductAlias.TrustStatus.OBSERVED
    assert row.scoped_brand_id == brand.pk

    # Replay Post 1, NULL author, retweet by A2, unharvested quote by A2, same-thread reply by A2 -> still observed!
    p_null = Post.objects.create(tweet_id="rt-null", author=None, text="Haiku 5.5 review")
    p_rt = Post.objects.create(tweet_id="rt-rt", author=a2, is_retweet=True, text="RT Haiku 5.5")
    p_unharv_q = Post.objects.create(tweet_id="rt-uq", author=a2, is_quote=True, quoted_status_id=None, text="Haiku 5.5 quote")
    p_reply = Post.objects.create(tweet_id="rt-rep", author=a2, conversation_id=p1.pk, in_reply_to_id=p1.pk, text="Haiku 5.5 reply")
    for post_item in (p1, p_null, p_rt, p_unharv_q, p_reply):
        res = record_runtime_observed_alias(claude_haiku, "Haiku 5.5", post=post_item)
        assert res.trust_status == ProductAlias.TrustStatus.OBSERVED

    # Original post by second independent author A2 promotes observed -> corroborated!
    p5 = Post.objects.create(tweet_id="rt-p5", author=a2, text="We benchmarked Haiku 5.5")
    promoted = record_runtime_observed_alias(claude_haiku, "Haiku 5.5", post=p5)
    assert promoted.trust_status == ProductAlias.TrustStatus.CORROBORATED

    # Deploy 1 observe-only default (include_runtime_corroborated=False) hides corroborated runtime_observed
    assert lookup_product_identifiers("Haiku 5.5", brand_id=brand.pk) == []
    # Activating corroborated runtime lookup honors brand scoping (same brand & sibling company match; none/other fail)
    assert [
        h.product_id for h in lookup_product_identifiers("Haiku 5.5", brand_id=brand.pk, include_runtime_corroborated=True)
    ] == [claude_haiku.pk]
    assert [
        h.product_id for h in lookup_product_identifiers("Haiku 5.5", brand_id=sibling_brand.pk, include_runtime_corroborated=True)
    ] == [claude_haiku.pk]
    assert lookup_product_identifiers("Haiku 5.5", brand_id=None, include_runtime_corroborated=True) == []
    assert lookup_product_identifiers("Haiku 5.5", brand_id=other_brand.pk, include_runtime_corroborated=True) == []

    # Editing witness post text to "Source corrected." immediately drops corroborated lookup!
    p5.text = "Source corrected."
    p5.save(update_fields=["text"])
    assert lookup_product_identifiers("Haiku 5.5", brand_id=brand.pk, include_runtime_corroborated=True) == []

    # Restore p5 text, then reject via operator review -> terminal rejected cannot be revived
    p5.text = "We benchmarked Haiku 5.5"
    p5.save(update_fields=["text"])
    rejected = review_product_alias(promoted.pk, decision="reject", reviewed_by="allen", review_reason="too noisy")
    assert rejected.trust_status == ProductAlias.TrustStatus.REJECTED
    assert lookup_product_identifiers("Haiku 5.5", brand_id=brand.pk, include_runtime_corroborated=True, min_trust="observed") == []

    # Automated runtime or release_claim writes never revive a terminal rejected row
    a3 = Account.x.create(author_id="rt-a3")
    p6 = Post.objects.create(tweet_id="rt-p6", author=a3, text="Haiku 5.5 is live")
    after_retry = record_runtime_observed_alias(claude_haiku, "Haiku 5.5", post=p6)
    assert after_retry.trust_status == ProductAlias.TrustStatus.REJECTED


def test_release_claim_survives_dossier_merge_and_drops_on_withdrawal_or_variant_mismatch():
    brand = Brand.objects.create(nickname="ds_merge", display_name="DeepSeek")
    product = Product.objects.create(brand=brand, display_name="DeepSeek V4")
    author = Account.x.create(author_id="ds-merge-author")

    post, src_dossier, anchor, _finding = _create_release_post_and_dossier(
        tweet_id="ds-merge-p1",
        author=author,
        brand=brand,
        product=product,
        text="DeepSeek V4 aka dsv4 is released today.",
        observed_name="dsv4",
        alternate_name="DeepSeek V4",
        variant=None,
    )
    saved = record_release_claim_alias(product, "dsv4", post=post, anchor_claim=anchor)
    assert saved is not None
    assert saved.alias_kind == ProductAlias.AliasKind.RELEASE_CLAIM
    assert saved.trust_status == ProductAlias.TrustStatus.CONFIRMED

    # Matches before merge, fails variant mismatch ("Preview")
    hits = lookup_product_identifiers("dsv4", brand_id=brand.pk, finding={"version": None, "variant": None})
    assert [h.product_id for h in hits] == [product.pk]
    assert lookup_product_identifiers("dsv4", brand_id=brand.pk, finding={"version": None, "variant": "Preview"}) == []

    # Merge proving dossier into a target dossier (copies claims with NEW UUID PKs!) -> alias still resolves!
    target_dossier = EventDossier.objects.create(
        event_kind_reference=EventKind.objects.get(code="product_release"),
        identity_key="7" * 64,
    )
    merge_dossiers(src_dossier.pk, target_dossier.pk, actor="tester", reason="consolidate")
    hits_after_merge = lookup_product_identifiers("dsv4", brand_id=brand.pk)
    assert [h.product_id for h in hits_after_merge] == [product.pk]

    # Editing source post text to "Source corrected." immediately drops release_claim resolution (AE2)
    post.text = "Source corrected."
    post.save(update_fields=["text"])
    assert lookup_product_identifiers("dsv4", brand_id=brand.pk) == []

    # Restore post text, then reject canonical dossier -> drops immediately
    post.text = "DeepSeek V4 aka dsv4 is released today."
    post.save(update_fields=["text"])
    assert [h.product_id for h in lookup_product_identifiers("dsv4", brand_id=brand.pk)] == [product.pk]
    target_claim = target_dossier.sources.first().claims.first()
    record_intake_decision(
        target_dossier.pk,
        claim_id=target_claim.pk,
        outcome="non_release",
        actor="tester",
        reason="withdrawn",
        method_version="test-v1",
    )
    assert lookup_product_identifiers("dsv4", brand_id=brand.pk) == []


def test_review_product_alias_management_command_preview_and_apply():
    brand = Brand.objects.create(nickname="cmd_brand", display_name="CmdBrand")
    product = Product.objects.create(brand=brand, display_name="CmdModel 1.0")

    # Dry-run add makes zero DB writes
    out = io.StringIO()
    call_command(
        "review_product_alias",
        "add",
        "--product-id",
        str(product.pk),
        "--alias",
        "CM1",
        "--reviewed-by",
        "allen",
        "--reason",
        "curated shorthand",
        stdout=out,
    )
    preview = json.loads(out.getvalue())
    assert preview["applied"] is False and preview["writes"] == 0
    assert ProductAlias.objects.filter(product=product).count() == 0

    # --apply creates confirmed manual_alias
    out = io.StringIO()
    call_command(
        "review_product_alias",
        "add",
        "--product-id",
        str(product.pk),
        "--alias",
        "CM1",
        "--reviewed-by",
        "allen",
        "--reason",
        "curated shorthand",
        "--apply",
        stdout=out,
    )
    added = json.loads(out.getvalue())
    assert added["applied"] is True
    alias_id = added["alias"]["id"]
    assert added["alias"]["trust_status"] == "confirmed"
    assert added["alias"]["alias_kind"] == "manual_alias"

    # list returns it
    out = io.StringIO()
    call_command("review_product_alias", "list", "--product-id", str(product.pk), stdout=out)
    listed = json.loads(out.getvalue())
    assert listed["count"] == 1 and listed["aliases"][0]["id"] == alias_id

    # Dry-run reject makes zero changes; --apply sets terminal rejected
    out = io.StringIO()
    call_command(
        "review_product_alias",
        "reject",
        "--alias-id",
        str(alias_id),
        "--reviewed-by",
        "allen",
        "--reason",
        "too ambiguous",
        stdout=out,
    )
    assert json.loads(out.getvalue())["applied"] is False
    assert ProductAlias.objects.get(pk=alias_id).trust_status == ProductAlias.TrustStatus.CONFIRMED

    out = io.StringIO()
    call_command(
        "review_product_alias",
        "reject",
        "--alias-id",
        str(alias_id),
        "--reviewed-by",
        "allen",
        "--reason",
        "too ambiguous",
        "--apply",
        stdout=out,
    )
    assert json.loads(out.getvalue())["alias"]["trust_status"] == "rejected"
    assert ProductAlias.objects.get(pk=alias_id).trust_status == ProductAlias.TrustStatus.REJECTED

    # Missing reviewer fails cleanly with CommandError
    with pytest.raises(CommandError):
        call_command("review_product_alias", "confirm", "--alias-id", str(alias_id), "--reason", "oops")


def test_monotonic_promotion_canonical_precedence_conflicts_and_rejected_dossier_witness():
    brand = Brand.objects.create(nickname="mono_brand", display_name="MonoBrand")
    llm_type = ProductType.objects.get(code="model-llm")
    p1 = Product.objects.create(brand=brand, display_name="DeepSeek V4", product_type=llm_type)
    p2 = Product.objects.create(brand=brand, display_name="Competing Model", product_type=llm_type)
    a1 = Account.x.create(author_id="mono-a1")
    a2 = Account.x.create(author_id="mono-a2")

    # Witness on a rejected (non_release) canonical dossier does NOT count toward corroboration
    p_good = Post.objects.create(tweet_id="mono-good", author=a1, text="Testing DeepV4X today")
    p_bad, bad_dossier, bad_anchor, _ = _create_release_post_and_dossier(
        tweet_id="mono-bad",
        author=a2,
        brand=brand,
        product=p1,
        text="DeepV4X spam announcement",
        observed_name="DeepV4X",
    )
    record_intake_decision(
        bad_dossier.pk,
        claim_id=bad_anchor.pk,
        outcome="non_release",
        actor="tester",
        reason="rejected dossier",
        method_version="test-v1",
    )
    r1 = record_runtime_observed_alias(p1, "DeepV4X", post=p_good)
    r2 = record_runtime_observed_alias(p1, "DeepV4X", post=p_bad, anchor_claim=bad_anchor)
    assert r1.pk == r2.pk
    assert r2.trust_status == ProductAlias.TrustStatus.OBSERVED

    # Monotonic promotion in place: runtime_observed -> release_claim -> manual_alias, never downgrading
    post_rel, _d_rel, rel_anchor, _ = _create_release_post_and_dossier(
        tweet_id="mono-rel",
        author=a1,
        brand=brand,
        product=p1,
        text="DeepSeek V4 aka DeepV4X is live",
        observed_name="DeepV4X",
        alternate_name="DeepSeek V4",
    )
    promoted_rel = record_release_claim_alias(p1, "DeepV4X", post=post_rel, anchor_claim=rel_anchor)
    assert promoted_rel.pk == r1.pk
    assert promoted_rel.alias_kind == ProductAlias.AliasKind.RELEASE_CLAIM
    assert promoted_rel.trust_status == ProductAlias.TrustStatus.CONFIRMED

    # Subsequent runtime write never downgrades release_claim
    after_rt = record_runtime_observed_alias(p1, "DeepV4X", post=p_good)
    assert after_rt is not None and after_rt.pk == r1.pk
    assert after_rt.alias_kind == ProductAlias.AliasKind.RELEASE_CLAIM
    assert after_rt.trust_status == ProductAlias.TrustStatus.CONFIRMED

    # Manual alias promotes release_claim -> manual_alias; subsequent release_claim never downgrades manual_alias
    promoted_manual = record_manual_alias(p1, "DeepV4X", reviewed_by="allen", review_reason="pin canonical alias")
    assert promoted_manual.pk == r1.pk
    assert promoted_manual.alias_kind == ProductAlias.AliasKind.MANUAL_ALIAS
    after_rel = record_release_claim_alias(p1, "DeepV4X", post=post_rel, anchor_claim=rel_anchor)
    assert after_rel.pk == r1.pk and after_rel.alias_kind == ProductAlias.AliasKind.MANUAL_ALIAS

    # Canonical / confirmed hits take precedence over genuinely witnessed corroborated runtime_observed hits
    w_a1 = Account.x.create(author_id="canon-prec-a1")
    w_a2 = Account.x.create(author_id="canon-prec-a2")
    w_p1 = Post.objects.create(tweet_id="canon-prec-p1", author=w_a1, text="Testing DeepV4X weights")
    w_p2 = Post.objects.create(tweet_id="canon-prec-p2", author=w_a2, text="Benchmarks for DeepV4X")
    p2_corrob = ProductAlias.objects.create(
        product=p2,
        alias="DeepV4X",
        normalized_alias="deepv4x",
        alias_kind=ProductAlias.AliasKind.RUNTIME_OBSERVED,
        trust_status=ProductAlias.TrustStatus.CORROBORATED,
        policy_version="test-v1",
    )
    ProductAliasEvidence.objects.create(
        product_alias=p2_corrob, source_post=w_p1, author_account=w_a1, root_post_id=w_p1.tweet_id
    )
    ProductAliasEvidence.objects.create(
        product_alias=p2_corrob, source_post=w_p2, author_account=w_a2, root_post_id=w_p2.tweet_id
    )
    assert [
        h.product_id
        for h in lookup_product_identifiers(
            "DeepV4X",
            alias_kinds=("runtime_observed",),
            include_runtime_corroborated=True,
        )
    ] == [p2.pk]
    hits = lookup_product_identifiers("DeepV4X", include_runtime_corroborated=True)
    assert [h.product_id for h in hits] == [p1.pk]

    # Conflicting confirmed aliases on two distinct products return BOTH candidate IDs
    record_manual_alias(p1, "SharedAlias 9", reviewed_by="allen", review_reason="test conflict 1")
    record_manual_alias(p2, "SharedAlias 9", reviewed_by="allen", review_reason="test conflict 2")
    conflict_hits = lookup_product_identifiers("SharedAlias 9")
    assert {h.product_id for h in conflict_hits} == {p1.pk, p2.pk}


def test_merge_dossiers_skips_historical_pulse_release_alias_v1_claims():
    from core.models import EventDossierClaim

    brand = Brand.objects.create(nickname="skip_merge", display_name="SkipMerge")
    product = Product.objects.create(brand=brand, display_name="SkipModel 1")
    author = Account.x.create(author_id="skip-merge-author")
    post, src_dossier, anchor, _ = _create_release_post_and_dossier(
        tweet_id="skip-merge-p1",
        author=author,
        brand=brand,
        product=product,
        text="SkipModel 1 aka SM1 is live.",
        observed_name="SM1",
        alternate_name="SkipModel 1",
    )
    add_claim(
        anchor.event_dossier_source_id,
        claim_kind="release_context",
        scope_key="pulse-release-alias-v1:" + anchor.scope_key.removeprefix("pulse-finding-v1:"),
        assertion_text="SkipModel 1",
        source_excerpt=post.text,
        source_locator=post.tweet_url,
        extraction_version="pulse-release-alias-v1",
        source_archive_id=anchor.source_archive_id,
        reported_product_id=product.pk,
        reported_brand_id=brand.pk,
    )
    target = EventDossier.objects.create(
        event_kind_reference=EventKind.objects.get(code="product_release"),
        identity_key="8" * 64,
    )
    merge_dossiers(src_dossier.pk, target.pk, actor="tester", reason="skip retired alias")
    assert not EventDossierClaim.objects.filter(
        event_dossier_source__event_dossier=target,
        extraction_version="pulse-release-alias-v1",
    ).exists()
    assert EventDossierClaim.objects.filter(
        event_dossier_source__event_dossier=target,
        scope_key=anchor.scope_key,
    ).exists()


def test_review_fixes_terminal_rejection_legacy_fallback_preview_and_slash_names():
    from core.product_identity import source_alias_products

    # 1. Terminal rejected rows cannot be revived by review_product_alias(confirm), record_manual_alias, or CLI
    brand = Brand.objects.create(nickname="revfix_b", display_name="RevFix")
    prod = Product.objects.create(brand=brand, display_name="RevFix 1")
    alias_row = record_manual_alias(prod, "RFOne", reviewed_by="allen", review_reason="seed")
    review_product_alias(alias_row.pk, decision="reject", reviewed_by="allen", review_reason="bad alias")
    with pytest.raises(ValueError, match="terminally rejected"):
        review_product_alias(alias_row.pk, decision="confirm", reviewed_by="allen", review_reason="try revive")
    with pytest.raises(ValueError, match="terminally rejected"):
        record_manual_alias(prod, "RFOne", reviewed_by="allen", review_reason="try revive via add")
    with pytest.raises(CommandError, match="terminally rejected"):
        call_command(
            "review_product_alias",
            "add",
            "--product-id",
            str(prod.pk),
            "--alias",
            "RFOne",
            "--reviewed-by",
            "allen",
            "--reason",
            "dry-run check",
            stdout=io.StringIO(),
        )
    with pytest.raises(CommandError, match="terminally rejected"):
        call_command(
            "review_product_alias",
            "confirm",
            "--alias-id",
            str(alias_row.pk),
            "--reviewed-by",
            "allen",
            "--reason",
            "dry-run confirm check",
            stdout=io.StringIO(),
        )
    # Dry-run add also validates duplicate display_name and slash rejection before --apply
    with pytest.raises(CommandError, match="display_name"):
        call_command(
            "review_product_alias",
            "add",
            "--product-id",
            str(prod.pk),
            "--alias",
            "RevFix 1",
            "--reviewed-by",
            "allen",
            "--reason",
            "dup check",
            stdout=io.StringIO(),
        )
    with pytest.raises(CommandError, match="'/'"):
        call_command(
            "review_product_alias",
            "add",
            "--product-id",
            str(prod.pk),
            "--alias",
            "org/slash-manual",
            "--reviewed-by",
            "allen",
            "--reason",
            "slash check",
            stdout=io.StringIO(),
        )

    # 2. Deploy 1 legacy fallback never resurrects terminally rejected provider_slug or release_claim aliases
    mapping = _make_catalog_mapping(
        prod,
        source_id="github",
        subject_kind="repository",
        scope_code="repository_id",
        external_identifier="909090",
        normalized_identifier="909090",
        role="dedicated_model",
        identifier_metadata={"role": "dedicated_model", "aliases": ["revorg/rev-legacy"]},
    )
    backfilled_slug = record_mapping_alias(prod, mapping, "revorg/rev-legacy")
    assert [h.product_id for h in lookup_product_identifiers("revorg/rev-legacy")] == [prod.pk]
    review_product_alias(backfilled_slug.pk, decision="reject", reviewed_by="allen", review_reason="revoke slug")
    assert lookup_product_identifiers("revorg/rev-legacy", include_legacy_fallback=True) == []

    # 3. Unbackfilled legacy pulse-release-alias-v1 fallback works, enforces variant/withdrawal, and respects rejection
    author = Account.x.create(author_id="leg-rel-author")
    post_leg, _dossier_leg, anchor_leg, finding_leg = _create_release_post_and_dossier(
        tweet_id="leg-rel-p1",
        author=author,
        brand=brand,
        product=prod,
        text="RevFix 1 aka LegacyReleaseName is live.",
        observed_name="RevFix 1",
        alternate_name="LegacyReleaseName",
    )
    add_claim(
        anchor_leg.event_dossier_source_id,
        claim_kind="release_context",
        scope_key="pulse-release-alias-v1:" + anchor_leg.scope_key.removeprefix("pulse-finding-v1:"),
        assertion_text="LegacyReleaseName",
        source_excerpt=post_leg.text,
        source_locator=post_leg.tweet_url,
        extraction_version="pulse-release-alias-v1",
        source_archive_id=anchor_leg.source_archive_id,
        reported_product_id=prod.pk,
        reported_brand_id=brand.pk,
    )
    assert lookup_product_identifiers("LegacyReleaseName", include_legacy_fallback=False) == []
    leg_hits = lookup_product_identifiers("LegacyReleaseName", include_legacy_fallback=True)
    assert [h.product_id for h in leg_hits] == [prod.pk] and leg_hits[0].entry_source == "legacy_release_alias"
    # Variant mismatch blocks legacy fallback when strict_finding is supplied
    assert (
        lookup_product_identifiers(
            "LegacyReleaseName",
            strict_owner_brand_id=brand.pk,
            strict_finding={**finding_leg, "variant": "Pro"},
            include_legacy_fallback=True,
        )
        == []
    )
    # Terminal rejection blocks legacy_release_alias resurrection
    rej_rel = ProductAlias.objects.create(
        product=prod,
        alias="LegacyReleaseName",
        normalized_alias="legacyreleasename",
        alias_kind=ProductAlias.AliasKind.RELEASE_CLAIM,
        trust_status=ProductAlias.TrustStatus.REJECTED,
        policy_version="test-v1",
        reviewed_by="allen",
        review_reason="revoked",
    )
    assert rej_rel.pk is not None
    assert lookup_product_identifiers("LegacyReleaseName", include_legacy_fallback=True) == []

    # 4. Slash-containing display_name resolves under match_mode='auto' without breaking slug exactness
    slash_prod = Product.objects.create(brand=brand, display_name="Llama 3/3.1")
    assert [h.product_id for h in lookup_product_identifiers("Llama 3/3.1")] == [slash_prod.pk]

    # 5. Sibling-brand suffix runtime alias scopes to product.brand_id
    comp = Company.objects.create(nickname="sib_co")
    b_parent = Brand.objects.create(nickname="sib_parent", display_name_en="SibParent")
    b_line = Brand.objects.create(nickname="sib_line", display_name_en="SibLine")
    BrandCompany.objects.create(brand=b_parent, company=comp)
    BrandCompany.objects.create(brand=b_line, company=comp)
    sib_prod = Product.objects.create(brand=b_parent, display_name="SibLine Nova 9")
    sib_post = Post.objects.create(tweet_id="sib-p1", author=author, text="SibLine Nova 9 (Nova 9) launched")
    sib_alias = record_runtime_observed_alias(sib_prod, "Nova 9", post=sib_post)
    assert sib_alias is not None and sib_alias.scoped_brand_id == b_parent.pk

    # 6. Real DB-persisted pulse-publisher-preview-v1 codename is rejected by is_admissible_runtime_alias
    add_claim(
        anchor_leg.event_dossier_source_id,
        claim_kind="release_context",
        scope_key="pulse-publisher-preview-v1:stealthfox",
        assertion_text="StealthFox",
        source_excerpt="Previously previewed as StealthFox.",
        source_locator=post_leg.tweet_url,
        extraction_version="pulse-publisher-preview-v1",
        reported_product_id=prod.pk,
        reported_brand_id=brand.pk,
    )
    ok_prev, reason_prev = is_admissible_runtime_alias("StealthFox", prod)
    assert ok_prev is False and reason_prev == "preview codename"

    # 7. Promoted manual_alias stays visible to source_alias_products() for same owner, not other brands
    promoted_m = record_manual_alias(prod, "PinnedAlias 7", reviewed_by="allen", review_reason="pin")
    assert promoted_m.pk is not None
    assert prod.pk in source_alias_products("PinnedAlias 7", owner=brand.pk)
    assert prod.pk not in source_alias_products("PinnedAlias 7", owner=b_parent.pk)
