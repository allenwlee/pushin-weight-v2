"""PostgreSQL MigrationExecutor rehearsal tests for 0253_backfill_product_aliases (U2)."""

from __future__ import annotations

import importlib
import json
import uuid

import pytest
from django.db import connection, transaction
from django.db.migrations.executor import MigrationExecutor

from core.collection_capture import archive_document
from core.event_dossiers import add_claim
from core.identifier_namespaces import namespace_id
from core.models import (
    Account,
    Brand,
    DataSource,
    EventDossier,
    EventDossierSource,
    EventKind,
    MeasurementSubject,
    Post,
    Product,
    ProductAlias,
    ProductAliasEvidence,
    SourceSubjectMapping,
)

migration_0253 = importlib.import_module("core.migrations.0253_backfill_product_aliases")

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


def _make_mapping(
    subject: MeasurementSubject,
    *,
    source_id: str,
    subject_kind: str,
    scope_code: str,
    external_identifier: str,
    normalized_identifier: str,
    role: str,
    aliases,
) -> SourceSubjectMapping:
    source = _ensure_source(source_id)
    scope = namespace_id(source_id, subject_kind, scope_code)
    meta = {"role": role}
    if aliases is not None:
        meta["aliases"] = aliases
    return SourceSubjectMapping.objects.create(
        purpose="catalog",
        source=source,
        source_subject_kind=subject_kind,
        identifier_scope_id=scope,
        external_identifier=external_identifier,
        normalized_identifier=normalized_identifier,
        subject=subject,
        mapping_hash=uuid.uuid4().hex + uuid.uuid4().hex,
        evidence_url="https://example.org/evidence",
        identity_snapshot={"role": role},
        identifier_metadata=meta,
        reviewed_by="tester",
    )


@pytest.mark.parametrize(
    "migration_rehearsal_schema",
    [("core", "0252_product_aliases_schema")],
    indirect=True,
)
def test_backfill_0253_copies_provider_and_release_aliases_idempotently(migration_rehearsal_schema):
    from core.shared_vocabulary import seed_shared_vocabulary

    seed_shared_vocabulary(catalogues=("event_kinds", "event_claim_kinds", "release_maturities"))
    brand = Brand.objects.create(nickname="deepseek_bf", display_name="DeepSeek")
    p_gh_ded = Product.objects.create(brand=brand, display_name="DS Dedicated")
    p_gh_fam = Product.objects.create(brand=brand, display_name="DS Family")
    p_gh_rec = Product.objects.create(brand=brand, display_name="DS Recipe")
    p_or = Product.objects.create(brand=brand, display_name="DS OpenRouter")
    p_rel = Product.objects.create(brand=brand, display_name="DeepSeek V4")
    p_hf = Product.objects.create(brand=brand, display_name="HF Model", repo_id="deepseek-ai/DS-V4")
    non_product_account = Account.x.create(author_id="non-prod-account-bf")

    sub_ded = MeasurementSubject.objects.create(subject_kind="product", product=p_gh_ded)
    sub_fam = MeasurementSubject.objects.create(subject_kind="product", product=p_gh_fam)
    sub_rec = MeasurementSubject.objects.create(subject_kind="product", product=p_gh_rec)
    sub_or = MeasurementSubject.objects.create(subject_kind="product", product=p_or)
    sub_hf = MeasurementSubject.objects.create(subject_kind="product", product=p_hf)
    sub_acct = MeasurementSubject.objects.create(subject_kind="account", account=non_product_account)

    # GitHub mappings across dedicated_model, family_repository, and recipe roles
    m_ded = _make_mapping(
        sub_ded,
        source_id="github",
        subject_kind="repository",
        scope_code="repository_id",
        external_identifier="1001",
        normalized_identifier="1001",
        role="dedicated_model",
        aliases=["deepseek-ai/DS-Dedicated", "  deepseek-ai/ds-dedicated ", "", "   ", 42],
    )
    m_fam = _make_mapping(
        sub_fam,
        source_id="github",
        subject_kind="repository",
        scope_code="repository_id",
        external_identifier="1002",
        normalized_identifier="1002",
        role="family_repository",
        aliases=["deepseek-ai/DS-Family"],
    )
    m_rec = _make_mapping(
        sub_rec,
        source_id="github",
        subject_kind="repository",
        scope_code="repository_id",
        external_identifier="1003",
        normalized_identifier="1003",
        role="recipe",
        aliases=["deepseek-ai/DS-Recipe"],
    )

    # OpenRouter: sibling mapping already carries "deepseek/ds-dated-0324" as normalized_identifier
    _make_mapping(
        sub_or,
        source_id="openrouter",
        subject_kind="model",
        scope_code="rankings_permaslug",
        external_identifier="deepseek/ds-dated-0324",
        normalized_identifier="deepseek/ds-dated-0324",
        role="dedicated_model",
        aliases=[],
    )
    m_or = _make_mapping(
        sub_or,
        source_id="openrouter",
        subject_kind="model",
        scope_code="rankings_permaslug",
        external_identifier="deepseek/ds-main",
        normalized_identifier="deepseek/ds-main",
        role="dedicated_model",
        aliases=[
            "deepseek/ds-main",          # self-duplicate -> skip
            "deepseek/ds-dated-0324",    # sibling mapping duplicate -> skip
            "deepseek/ds-legacy-slug",   # true alias -> backfill
        ],
    )

    # HF mapping: alias matching product.repo_id skipped, redirected slug kept
    m_hf = _make_mapping(
        sub_hf,
        source_id="hf",
        subject_kind="repository",
        scope_code="model",
        external_identifier="deepseek-ai/DS-V4",
        normalized_identifier="deepseek-ai/ds-v4",
        role="dedicated_model",
        aliases=["deepseek-ai/DS-V4", "deepseek-ai/DS-V4-Old"],
    )

    # Non-product account subject + malformed non-array aliases must be skipped safely
    _make_mapping(
        sub_acct,
        source_id="github",
        subject_kind="account",
        scope_code="account_id",
        external_identifier="999",
        normalized_identifier="999",
        role="dedicated_product",
        aliases=["org/non-product"],
    )
    _make_mapping(
        sub_ded,
        source_id="openrouter",
        subject_kind="model",
        scope_code="rankings_permaslug",
        external_identifier="deepseek/bad-json-shape",
        normalized_identifier="deepseek/bad-json-shape",
        role="dedicated_model",
        aliases="not-a-list",
    )

    # Historical pulse-release-alias-v1 claim where assertion_text duplicates display_name
    # ("DeepSeek V4") while the anchor packet's observed_name carries the short alias ("dsv4")
    author = Account.x.create(author_id="bf-author-1")
    post = Post.objects.create(
        tweet_id="bf-post-1",
        author=author,
        text="DeepSeek V4 (dsv4) is live today.",
        tweet_url="https://x.com/i/status/bf-post-1",
    )
    finding_key = "a" * 64
    packet_bytes = json.dumps(
        {
            "schema": "pulse-release-intake-v1",
            "source": {"kind": "post", "id": post.pk},
            "revision_id": "b" * 64,
            "content_fingerprint": "c" * 64,
            "extraction_version": "compressed8-pulse-content-v2",
            "finding": {
                "finding_key": finding_key,
                "observed_name": "dsv4",
                "alias_evidence": {
                    "observed_name": "DeepSeek V4",
                    "source_excerpt": "DeepSeek V4 (dsv4) is live today.",
                    "source_locator": post.tweet_url,
                },
            },
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    archive = archive_document(
        packet_bytes,
        encoding="selected-json-canonical-v1",
        capture_kind="product_release_intake",
    )
    dossier = EventDossier.objects.create(
        event_kind_reference=EventKind.objects.get(code="product_release"),
        identity_key="1" * 64,
    )
    dossier_source = EventDossierSource.objects.create(event_dossier=dossier, post=post)
    from core.models import ReleaseMaturity

    ga_maturity = ReleaseMaturity.objects.order_by("code").first()
    anchor_claim = add_claim(
        dossier_source.pk,
        claim_kind="release_report",
        scope_key=f"pulse-finding-v1:{finding_key}",
        assertion_text="dsv4",
        source_excerpt="DeepSeek V4 (dsv4) is live today.",
        source_locator=post.tweet_url,
        extraction_version=f"pulse-classified-findings-v1:{'b' * 64}",
        source_archive_id=archive.pk,
        reported_brand_id=brand.pk,
        release_maturity_id=ga_maturity.pk,
    )
    add_claim(
        dossier_source.pk,
        claim_kind="release_context",
        scope_key=f"pulse-release-alias-v1:{finding_key}",
        assertion_text="DeepSeek V4",
        source_excerpt="DeepSeek V4 (dsv4) is live today.",
        source_locator=post.tweet_url,
        extraction_version="pulse-release-alias-v1",
        source_archive_id=archive.pk,
        reported_product_id=p_rel.pk,
        reported_brand_id=brand.pk,
    )
    # Orphan claim with reported_product_id=None must create zero stub products
    add_claim(
        dossier_source.pk,
        claim_kind="release_context",
        scope_key="pulse-release-alias-v1:" + "f" * 64,
        assertion_text="Ghost Model",
        source_excerpt="Ghost Model",
        source_locator=post.tweet_url,
        extraction_version="pulse-release-alias-v1",
        reported_product_id=None,
    )

    product_count_before = Product.objects.count()

    with transaction.atomic():
        first = migration_0253.backfill_product_aliases_db(connection)

    assert first == {
        "provider_slug_inserted": 5,
        "release_claim_inserted": 1,
        "evidence_inserted": 1,
    }
    assert Product.objects.count() == product_count_before

    # Verify exact provider_slug rows (including family_repository and recipe roles)
    provider_rows = {
        (row.product_id, row.source_subject_mapping_id, row.normalized_alias): row
        for row in ProductAlias.objects.filter(alias_kind=ProductAlias.AliasKind.PROVIDER_SLUG)
    }
    assert set(provider_rows) == {
        (p_gh_ded.pk, m_ded.pk, "deepseek-ai/ds-dedicated"),
        (p_gh_fam.pk, m_fam.pk, "deepseek-ai/ds-family"),
        (p_gh_rec.pk, m_rec.pk, "deepseek-ai/ds-recipe"),
        (p_or.pk, m_or.pk, "deepseek/ds-legacy-slug"),
        (p_hf.pk, m_hf.pk, "deepseek-ai/ds-v4-old"),
    }
    assert all(r.trust_status == ProductAlias.TrustStatus.CONFIRMED for r in provider_rows.values())

    # Verify release_claim stored ONLY "dsv4" (not duplicate "DeepSeek V4") with anchor provenance
    rel_aliases = list(ProductAlias.objects.filter(alias_kind=ProductAlias.AliasKind.RELEASE_CLAIM))
    assert len(rel_aliases) == 1
    assert rel_aliases[0].product_id == p_rel.pk
    assert rel_aliases[0].alias == "dsv4"
    assert rel_aliases[0].normalized_alias == "dsv4"
    assert rel_aliases[0].trust_status == ProductAlias.TrustStatus.CONFIRMED

    ev = ProductAliasEvidence.objects.get(product_alias=rel_aliases[0])
    assert ev.source_post_id == post.pk
    assert ev.source_claim_id == anchor_claim.pk
    assert ev.author_account_id == author.pk
    assert ev.root_post_id == post.pk

    # Legacy pockets stay untouched during Deploy 1
    m_or.refresh_from_db()
    assert "aliases" in m_or.identifier_metadata

    # Re-running backfill is a 0-row no-op
    with transaction.atomic():
        second = migration_0253.backfill_product_aliases_db(connection)
    assert second == {
        "provider_slug_inserted": 0,
        "release_claim_inserted": 0,
        "evidence_inserted": 0,
    }

    # Delta backfill re-run promotes runtime_observed -> release_claim/confirmed and never touches rejected rows
    ProductAlias.objects.filter(product=p_rel, normalized_alias="dsv4").update(
        alias_kind=ProductAlias.AliasKind.RUNTIME_OBSERVED,
        trust_status=ProductAlias.TrustStatus.OBSERVED,
    )
    ProductAliasEvidence.objects.filter(product_alias__product=p_rel, product_alias__normalized_alias="dsv4").delete()
    with transaction.atomic():
        migration_0253.backfill_product_aliases_db(connection)
    promoted = ProductAlias.objects.get(product=p_rel, normalized_alias="dsv4")
    assert promoted.alias_kind == ProductAlias.AliasKind.RELEASE_CLAIM
    assert promoted.trust_status == ProductAlias.TrustStatus.CONFIRMED
    assert ProductAliasEvidence.objects.filter(product_alias=promoted).exists()

    # Terminally rejected row stays untouched and gets zero new evidence on delta backfill
    ProductAlias.objects.filter(pk=promoted.pk).update(trust_status=ProductAlias.TrustStatus.REJECTED)
    ProductAliasEvidence.objects.filter(product_alias=promoted).delete()
    with transaction.atomic():
        migration_0253.backfill_product_aliases_db(connection)
    promoted.refresh_from_db()
    assert promoted.trust_status == ProductAlias.TrustStatus.REJECTED
    assert not ProductAliasEvidence.objects.filter(product_alias=promoted).exists()


@pytest.mark.parametrize(
    "migration_rehearsal_schema",
    [("core", "0252_product_aliases_schema")],
    indirect=True,
)
def test_migration_0253_executes_and_reverses_via_migration_executor(migration_rehearsal_schema):
    executor = MigrationExecutor(connection)
    state_0252 = executor.loader.project_state([("core", "0252_product_aliases_schema")]).apps
    ProductModel = state_0252.get_model("core", "Product")
    DataSourceModel = state_0252.get_model("core", "DataSource")
    SubjectModel = state_0252.get_model("core", "MeasurementSubject")
    NamespaceModel = state_0252.get_model("core", "SourceIdentifierNamespace")
    MappingModel = state_0252.get_model("core", "SourceSubjectMapping")

    source, _ = DataSourceModel.objects.get_or_create(
        id="github",
        defaults={"name": "GitHub", "source_type": "model_adoption", "enabled": True, "adapter_key": "github"},
    )
    ns, _ = NamespaceModel.objects.get_or_create(
        data_source=source,
        subject_kind="repository",
        code="repository_id",
    )
    product = ProductModel.objects.create(display_name="Rehearsal Model")
    subject = SubjectModel.objects.create(subject_kind="product", product=product)
    MappingModel.objects.create(
        purpose="catalog",
        source=source,
        source_subject_kind="repository",
        identifier_scope=ns,
        external_identifier="424242",
        normalized_identifier="424242",
        subject=subject,
        mapping_hash="a" * 64,
        evidence_url="https://github.com/org/rehearsal",
        identity_snapshot={"role": "dedicated_model"},
        identifier_metadata={"role": "dedicated_model", "aliases": ["org/rehearsal"]},
        reviewed_by="tester",
    )

    executor = MigrationExecutor(connection)
    executor.migrate([("core", "0253_backfill_product_aliases")])

    with connection.cursor() as cursor:
        cursor.execute("SELECT normalized_alias, alias_kind, trust_status FROM product_aliases")
        assert cursor.fetchall() == [("org/rehearsal", "provider_slug", "confirmed")]

    # Reversing 0253 succeeds cleanly as a no-op
    executor = MigrationExecutor(connection)
    executor.migrate([("core", "0252_product_aliases_schema")])
