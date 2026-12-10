"""PostgreSQL rehearsal and negative enforcement tests for Deploy 2 clamp-down (0254 / U6)."""

from __future__ import annotations

import importlib
import json
import secrets
import uuid
from unittest.mock import patch

import psycopg
import pytest
from django.db import IntegrityError, connection, connections, transaction
from django.db.migrations.executor import MigrationExecutor
from psycopg import sql

from core.collection_capture import archive_document
from core.event_dossiers import add_claim
from core.geolocation_access import apply_serving_grants
from core.identifier_namespaces import namespace_id
from core.models import (
    Account,
    Brand,
    DataSource,
    EventDossier,
    EventDossierClaim,
    EventDossierSource,
    EventKind,
    MeasurementSubject,
    MetricCollectionContract,
    Post,
    Product,
    ProductAlias,
    ReleaseMaturity,
    SourceSubjectMapping,
    TaxonomyVersion,
)
from core.shared_vocabulary import seed_shared_vocabulary

migration_0254 = importlib.import_module("core.migrations.0254_clamp_legacy_product_alias_pockets")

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
    subject: MeasurementSubject,
    *,
    source_id: str,
    subject_kind: str,
    scope_code: str,
    external_identifier: str,
    normalized_identifier: str,
    identifier_metadata: dict,
    purpose: str = "catalog",
    contract: MetricCollectionContract | None = None,
) -> SourceSubjectMapping:
    source = _ensure_source(source_id)
    scope = namespace_id(source_id, subject_kind, scope_code)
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
        identity_snapshot={"role": identifier_metadata.get("role", "dedicated_model")},
        identifier_metadata=identifier_metadata,
        reviewed_by="tester",
    )


def _pgcode_of(exc: BaseException) -> str | None:
    cur: BaseException | None = exc
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        code = getattr(cur, "sqlstate", None) or getattr(cur, "pgcode", None)
        if code:
            return code
        cur = getattr(cur, "__cause__", None) or getattr(cur, "__context__", None)
    return None


@pytest.mark.parametrize(
    "migration_rehearsal_schema",
    [("core", "0252_product_aliases_schema")],
    indirect=True,
)
def test_migration_0254_rehearsal_forward_reverse_and_retry_idempotency(migration_rehearsal_schema):
    seed_shared_vocabulary(catalogues=("event_kinds", "event_claim_kinds", "release_maturities"))
    brand = Brand.objects.create(nickname="clamp_brand", display_name="ClampBrand")
    p_init = Product.objects.create(brand=brand, display_name="Clamp Init 1")
    p_strag = Product.objects.create(brand=brand, display_name="Clamp Straggler 2")
    p_rel = Product.objects.create(brand=brand, display_name="Clamp Release 3")
    acct = Account.x.create(author_id="clamp-acct-1")

    sub_init = MeasurementSubject.objects.create(subject_kind="product", product=p_init)
    sub_strag = MeasurementSubject.objects.create(subject_kind="product", product=p_strag)
    sub_acct = MeasurementSubject.objects.create(subject_kind="account", account=acct)

    m_init = _make_catalog_mapping(
        sub_init,
        source_id="github",
        subject_kind="repository",
        scope_code="repository_id",
        external_identifier="7001",
        normalized_identifier="7001",
        identifier_metadata={"role": "dedicated_model", "aliases": ["clamporg/init-repo"]},
    )
    m_empty = _make_catalog_mapping(
        sub_init,
        source_id="openrouter",
        subject_kind="model",
        scope_code="rankings_permaslug",
        external_identifier="clamporg/empty-aliases",
        normalized_identifier="clamporg/empty-aliases",
        identifier_metadata={"role": "dedicated_model", "aliases": []},
    )
    m_acct = _make_catalog_mapping(
        sub_acct,
        source_id="github",
        subject_kind="account",
        scope_code="account_id",
        external_identifier="7999",
        normalized_identifier="7999",
        identifier_metadata={"role": "publisher_account", "aliases": []},
    )

    # 1. Migrate 0252 -> 0253
    MigrationExecutor(connection).migrate([("core", "0253_backfill_product_aliases")])
    assert ProductAlias.objects.filter(normalized_alias="clamporg/init-repo").count() == 1

    # 2. Simulate Deploy 1 rolling-overlap stragglers arriving AFTER 0253
    m_strag = _make_catalog_mapping(
        sub_strag,
        source_id="github",
        subject_kind="repository",
        scope_code="repository_id",
        external_identifier="7002",
        normalized_identifier="7002",
        identifier_metadata={"role": "dedicated_model", "aliases": ["clamporg/straggler-repo"]},
    )
    post = Post.objects.create(
        tweet_id="clamp-strag-post",
        author=acct,
        text="Clamp Release 3 (CR3) launched today.",
        tweet_url="https://x.com/i/status/clamp-strag-post",
    )
    finding_key = "d" * 64
    packet_bytes = json.dumps(
        {
            "schema": "pulse-release-intake-v1",
            "source": {"kind": "post", "id": post.pk},
            "revision_id": "e" * 64,
            "content_fingerprint": "f" * 64,
            "extraction_version": "compressed8-pulse-content-v2",
            "finding": {
                "finding_key": finding_key,
                "observed_name": "CR3",
                "alias_evidence": {
                    "observed_name": "Clamp Release 3",
                    "source_excerpt": post.text,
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
        identity_key="2" * 64,
    )
    dossier_source = EventDossierSource.objects.create(event_dossier=dossier, post=post)
    maturity = ReleaseMaturity.objects.order_by("code").first()
    anchor = add_claim(
        dossier_source.pk,
        claim_kind="release_report",
        scope_key=f"pulse-finding-v1:{finding_key}",
        assertion_text="CR3",
        source_excerpt=post.text,
        source_locator=post.tweet_url,
        extraction_version=f"pulse-classified-findings-v1:{'e' * 64}",
        source_archive_id=archive.pk,
        reported_brand_id=brand.pk,
        release_maturity_id=maturity.pk,
    )
    add_claim(
        dossier_source.pk,
        claim_kind="release_context",
        scope_key=f"pulse-release-alias-v1:{finding_key}",
        assertion_text="Clamp Release 3",
        source_excerpt=post.text,
        source_locator=post.tweet_url,
        extraction_version="pulse-release-alias-v1",
        source_archive_id=archive.pk,
        reported_product_id=p_rel.pk,
        reported_brand_id=brand.pk,
    )

    # 3. Migrate 0253 -> 0254 (forward clamp-down)
    MigrationExecutor(connection).migrate([("core", "0254_clamp_legacy_product_alias_pockets")])

    # Both Deploy 1 overlap stragglers were delta-backfilled with 0254 policy version
    strag_slug = ProductAlias.objects.get(product=p_strag, normalized_alias="clamporg/straggler-repo")
    assert strag_slug.alias_kind == ProductAlias.AliasKind.PROVIDER_SLUG
    assert strag_slug.trust_status == ProductAlias.TrustStatus.CONFIRMED
    assert strag_slug.policy_version == migration_0254.CLAMP_BACKFILL_POLICY_VERSION

    strag_rel = ProductAlias.objects.get(product=p_rel, normalized_alias="cr3")
    assert strag_rel.alias_kind == ProductAlias.AliasKind.RELEASE_CLAIM
    assert strag_rel.trust_status == ProductAlias.TrustStatus.CONFIRMED
    assert strag_rel.policy_version == migration_0254.CLAMP_BACKFILL_POLICY_VERSION
    assert strag_rel.evidence_rows.filter(source_post=post, source_claim=anchor).exists()

    # All 'aliases' keys stripped (both non-empty and empty []), other keys preserved
    for mapping in (m_init, m_empty, m_acct, m_strag):
        mapping.refresh_from_db()
        assert "aliases" not in mapping.identifier_metadata
        assert "role" in mapping.identifier_metadata

    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT count(*) FROM source_subject_mappings WHERE identifier_metadata ? 'aliases'"
        )
        assert cursor.fetchone()[0] == 0

        cursor.execute(
            """
            SELECT convalidated
            FROM pg_constraint
            WHERE conrelid = 'source_subject_mappings'::regclass
              AND conname = 'ck_mapping_no_legacy_aliases'
            """
        )
        assert cursor.fetchone() == (True,)

        cursor.execute(
            """
            SELECT t.tgenabled, p.prosecdef
            FROM pg_trigger t
            JOIN pg_proc p ON p.oid = t.tgfoid
            WHERE t.tgrelid = 'event_dossier_claims'::regclass
              AND t.tgname = 'pw_retire_pulse_release_alias_v1'
              AND NOT t.tgisinternal
            """
        )
        assert cursor.fetchone() == ("O", False)

    # 4. Reverse 0254 -> 0253 cleanly drops trigger, function, and constraint
    MigrationExecutor(connection).migrate([("core", "0253_backfill_product_aliases")])
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT count(*)
            FROM pg_constraint
            WHERE conrelid = 'source_subject_mappings'::regclass
              AND conname = 'ck_mapping_no_legacy_aliases'
            """
        )
        assert cursor.fetchone()[0] == 0
        cursor.execute(
            """
            SELECT count(*)
            FROM pg_trigger
            WHERE tgrelid = 'event_dossier_claims'::regclass
              AND tgname = 'pw_retire_pulse_release_alias_v1'
              AND NOT tgisinternal
            """
        )
        assert cursor.fetchone()[0] == 0
        cursor.execute(
            """
            SELECT count(*)
            FROM pg_proc p
            JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname = current_schema()
              AND p.proname = 'pw_retire_pulse_release_alias_v1'
            """
        )
        assert cursor.fetchone()[0] == 0

    # 5. Simulate partial mid-migration failure (AddCheckIfMissing NOT VALID + trigger installed,
    #    but 0254 not recorded in django_migrations) and verify full retry idempotency
    executor = MigrationExecutor(connection)
    state_0253 = executor.loader.project_state([("core", "0253_backfill_product_aliases")])
    state_0254 = executor.loader.project_state([("core", "0254_clamp_legacy_product_alias_pockets")])
    add_check_op = next(
        op for op in migration_0254.Migration.operations
        if isinstance(op, migration_0254.AddCheckIfMissing)
    )
    with connection.schema_editor(atomic=False) as schema_editor:
        with transaction.atomic():
            migration_0254._delta_backfill_and_strip_legacy_aliases(state_0253.apps, schema_editor)
        add_check_op.database_forwards("core", schema_editor, state_0253, state_0254)
        with transaction.atomic():
            migration_0254._install_retire_release_alias_trigger(state_0254.apps, schema_editor)

    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT convalidated
            FROM pg_constraint
            WHERE conrelid = 'source_subject_mappings'::regclass
              AND conname = 'ck_mapping_no_legacy_aliases'
            """
        )
        assert cursor.fetchone() == (False,)

    MigrationExecutor(connection).migrate([("core", "0254_clamp_legacy_product_alias_pockets")])
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT convalidated
            FROM pg_constraint
            WHERE conrelid = 'source_subject_mappings'::regclass
              AND conname = 'ck_mapping_no_legacy_aliases'
            """
        )
        assert cursor.fetchone() == (True,)


@pytest.mark.parametrize(
    "migration_rehearsal_schema",
    [("core", "0253_backfill_product_aliases")],
    indirect=True,
)
def test_migration_0254_aborts_loudly_if_metric_mapping_carries_aliases(migration_rehearsal_schema):
    brand = Brand.objects.create(nickname="metric_abort_b", display_name="MetricAbort")
    product = Product.objects.create(brand=brand, display_name="MetricAbort Model")
    subject = MeasurementSubject.objects.create(subject_kind="product", product=product)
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
    bad_mapping = _make_catalog_mapping(
        subject,
        source_id="openrouter",
        subject_kind="model",
        scope_code="rankings_permaslug",
        external_identifier="org/metric-bad",
        normalized_identifier="org/metric-bad",
        identifier_metadata={"aliases": ["org/metric-legacy"]},
        purpose="metric",
        contract=contract,
    )

    with pytest.raises(RuntimeError, match="purpose='metric'"):
        MigrationExecutor(connection).migrate([("core", "0254_clamp_legacy_product_alias_pockets")])

    bad_mapping.refresh_from_db()
    assert bad_mapping.identifier_metadata == {"aliases": ["org/metric-legacy"]}

    # Remove the metric mapping and seed a non-product catalog mapping with non-empty aliases -> must abort loudly
    bad_mapping.delete()
    acct = Account.x.create(author_id="nonprod-abort-acct")
    acct_subject = MeasurementSubject.objects.create(subject_kind="account", account=acct)
    bad_nonprod = _make_catalog_mapping(
        acct_subject,
        source_id="github",
        subject_kind="account",
        scope_code="account_id",
        external_identifier="778899",
        normalized_identifier="778899",
        identifier_metadata={"aliases": ["org/nonprod-should-not-vanish"]},
    )
    with pytest.raises(RuntimeError, match="non-product"):
        MigrationExecutor(connection).migrate([("core", "0254_clamp_legacy_product_alias_pockets")])

    bad_nonprod.refresh_from_db()
    assert bad_nonprod.identifier_metadata == {"aliases": ["org/nonprod-should-not-vanish"]}


def test_postgresql_clampdown_blocks_legacy_writes_orm_and_raw_sql():
    brand = Brand.objects.create(nickname="neg_clamp_b", display_name="NegClamp")
    product = Product.objects.create(brand=brand, display_name="NegClamp Model")
    subject = MeasurementSubject.objects.create(subject_kind="product", product=product)
    source = _ensure_source("github")
    scope = namespace_id("github", "repository", "repository_id")

    # 1. ORM create with non-empty or empty 'aliases' key fails with ERRCODE 23514
    for bad_meta in ({"role": "dedicated_model", "aliases": ["org/repo"]}, {"aliases": []}):
        with pytest.raises(IntegrityError) as exc_info, transaction.atomic():
            SourceSubjectMapping.objects.create(
                purpose="catalog",
                source=source,
                source_subject_kind="repository",
                identifier_scope_id=scope,
                external_identifier="88001",
                normalized_identifier="88001",
                subject=subject,
                mapping_hash=uuid.uuid4().hex + uuid.uuid4().hex,
                evidence_url="https://github.com/org/repo",
                identity_snapshot={"role": "dedicated_model"},
                identifier_metadata=bad_meta,
                reviewed_by="tester",
            )
        assert _pgcode_of(exc_info.value) == "23514"

    # 2. Valid mapping succeeds, then raw SQL UPDATE injecting 'aliases' fails with ERRCODE 23514
    good_mapping = _make_catalog_mapping(
        subject,
        source_id="github",
        subject_kind="repository",
        scope_code="repository_id",
        external_identifier="88002",
        normalized_identifier="88002",
        identifier_metadata={"role": "dedicated_model"},
    )
    with pytest.raises(IntegrityError) as exc_info, transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(
            "UPDATE source_subject_mappings SET identifier_metadata = %s::jsonb WHERE id = %s",
            [json.dumps({"role": "dedicated_model", "aliases": ["org/sneak"]}), good_mapping.pk],
        )
    assert _pgcode_of(exc_info.value) == "23514"

    # 3. ORM and raw SQL writes of EventDossierClaim(extraction_version='pulse-release-alias-v1') fail (23514)
    author = Account.x.create(author_id="neg-clamp-author")
    post = Post.objects.create(
        tweet_id="neg-clamp-post",
        author=author,
        text="NegClamp Model launched.",
        tweet_url="https://x.com/i/status/neg-clamp-post",
    )
    dossier = EventDossier.objects.create(
        event_kind_reference=EventKind.objects.get(code="product_release"),
        identity_key="3" * 64,
    )
    dossier_source = EventDossierSource.objects.create(event_dossier=dossier, post=post)

    # add_claim() translates PostgreSQL ERRCODE 23514 IntegrityError into ValueError
    with pytest.raises(ValueError, match="Invalid dossier claim") as exc_info, transaction.atomic():
        add_claim(
            dossier_source.pk,
            claim_kind="release_context",
            scope_key="pulse-release-alias-v1:" + "a" * 64,
            assertion_text="NegClamp Alias",
            source_excerpt=post.text,
            source_locator=post.tweet_url,
            extraction_version="pulse-release-alias-v1",
            reported_product_id=product.pk,
            reported_brand_id=brand.pk,
        )
    assert isinstance(exc_info.value.__cause__, IntegrityError)
    assert _pgcode_of(exc_info.value) == "23514"

    # Valid claim succeeds; direct ORM create and raw SQL INSERT (including case/whitespace/scope_key
    # variants) fail with ERRCODE 23514 (note ed_frozen already blocks UPDATE on event_dossier_claims).
    good_claim = add_claim(
        dossier_source.pk,
        claim_kind="release_context",
        scope_key="pulse-context-v1:" + "b" * 64,
        assertion_text="Normal context",
        source_excerpt=post.text,
        source_locator=post.tweet_url,
        extraction_version="pulse-context-v1",
        reported_product_id=product.pk,
        reported_brand_id=brand.pk,
    )
    with pytest.raises(IntegrityError) as exc_info, transaction.atomic():
        EventDossierClaim.objects.create(
            event_dossier_source=dossier_source,
            claim_kind_reference_id=good_claim.claim_kind_reference_id,
            scope_key="pulse-release-alias-v1:" + "d" * 64,
            claim_hash="d" * 64,
            source_hash="e" * 64,
            assertion_text="ORM Direct Alias",
            source_excerpt=post.text,
            source_locator=post.tweet_url,
            extraction_version="pulse-release-alias-v1",
            reported_product=product,
            reported_brand=brand,
        )
    assert _pgcode_of(exc_info.value) == "23514"
    assert "pulse-release-alias-v1 is retired" in str(exc_info.value)

    with pytest.raises(IntegrityError) as exc_info, transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO event_dossier_claims (
                id, event_dossier_source_id, claim_kind_id, scope_key,
                claim_hash, source_hash, effective_precision,
                assertion_text, source_excerpt, source_locator,
                extraction_version, recorded_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, 'unknown', %s, %s, %s, %s, NOW())
            """,
            [
                uuid.uuid4(),
                dossier_source.pk,
                good_claim.claim_kind_reference_id,
                "pulse-release-alias-v1:" + "c" * 64,
                "c" * 64,
                "f" * 64,
                "Raw SQL Alias",
                post.text,
                post.tweet_url,
                "pulse-release-alias-v1",
            ],
        )
    assert _pgcode_of(exc_info.value) == "23514"
    assert "pulse-release-alias-v1 is retired" in str(exc_info.value)

    # Case, whitespace, and scope_key prefix bypass variants are all rejected with ERRCODE 23514
    for bad_version, bad_scope in (
        ("PULSE-RELEASE-ALIAS-V1", "pulse-context-v1:" + "1" * 64),
        (" pulse-release-alias-v1 ", "pulse-context-v1:" + "2" * 64),
        ("pulse-context-v1", "pulse-release-alias-v1:" + "3" * 64),
        ("pulse-context-v1", " PULSE-RELEASE-ALIAS-V1:" + "4" * 64),
    ):
        with pytest.raises(IntegrityError) as exc_info, transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO event_dossier_claims (
                    id, event_dossier_source_id, claim_kind_id, scope_key,
                    claim_hash, source_hash, effective_precision,
                    assertion_text, source_excerpt, source_locator,
                    extraction_version, recorded_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, 'unknown', %s, %s, %s, %s, NOW())
                """,
                [
                    uuid.uuid4(),
                    dossier_source.pk,
                    good_claim.claim_kind_reference_id,
                    bad_scope,
                    uuid.uuid4().hex + uuid.uuid4().hex,
                    "f" * 64,
                    "Bypass Attempt",
                    post.text,
                    post.tweet_url,
                    bad_version,
                ],
            )
        assert _pgcode_of(exc_info.value) == "23514"
        assert "pulse-release-alias-v1 is retired" in str(exc_info.value)

    assert EventDossierClaim.objects.filter(extraction_version="pulse-release-alias-v1").count() == 0


def test_serving_grants_and_zero_security_definer_after_0254():
    from scripts.render_migrate import verify_serving_schema

    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT p.proname
            FROM pg_proc p
            JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname = 'public'
              AND p.prosecdef IS TRUE
            """
        )
        assert cursor.fetchall() == []

    role = "pw_clamp_srv_" + uuid.uuid4().hex[:14]
    password = secrets.token_urlsafe(32)
    with connection.cursor() as cursor:
        cursor.execute(
            sql.SQL(
                "CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS PASSWORD {}"
            ).format(sql.Identifier(role), sql.Literal(password))
        )
    try:
        with transaction.atomic():
            report = apply_serving_grants(connection, role)
        assert report["role"] == role
        params = {
            k: v
            for k, v in connection.get_connection_params().items()
            if k not in {"user", "password"}
        }
        with psycopg.connect(**params, user=role, password=password, autocommit=True) as serving:
            serving.execute("SET TIME ZONE 'UTC'")
            with patch.object(connections["default"], "connection", serving):
                verify_serving_schema(connections["default"], wait_seconds=0)
    finally:
        with connection.cursor() as cursor:
            cursor.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
            cursor.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


def test_m18_end_to_end_clamped_production_call_chains(tmp_path, settings):
    """M18: exercise real production entry points end-to-end against a 0254-clamped DB."""

    from django.utils import timezone

    from core.account_identity import upsert_account
    from core.collection_identity import review_github_mapping
    from core.models import (
        BrandAccount,
        BrandCompany,
        Company,
        CompanyAccount,
        PostBrand,
        PostBrandClassificationJudgment,
        PostEnrichmentState,
        ProductType,
        Role,
        SentimentKey,
    )
    from core.product_release_acquisition import publisher_model_candidates_for_hf
    from core.product_release_detection_queue import drain_posts
    from core.product_release_pipeline import merge_dossiers
    from core.release_provider_identity import bind_hf_model, validated_hf_model_payload
    from core.smart_identifier import smartidentifier
    from core.smart_matcher import find_existing_release_dossier
    from monitor import pulse_control
    from monitor.pulse_processing import process_saved_findings

    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    settings.PULSE_CONTROL_R2_BUCKET = ""
    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = False
    pulse_control.initialize(directory=tmp_path, state="running", actor="fixture", reason="m18-clamp")

    _ensure_source("hf")
    _ensure_source("github")
    company = Company.objects.create(nickname="m18_clamp_co")
    brand = Brand.objects.create(nickname="m18_clamp_b", display_name="M18Clamp", display_name_en="M18Clamp")
    BrandCompany.objects.create(brand=brand, company=company)
    llm_type = ProductType.objects.get(code="model-llm")
    SentimentKey.objects.get_or_create(key="positive")
    official_role, _ = Role.objects.get_or_create(key="official")

    # Official X publisher account + official HF account + official GitHub account
    x_pub = Account.x.create(author_id="m18-x-pub", handle="m18official")
    BrandAccount.objects.create(brand=brand, account=x_pub, role=official_role)
    CompanyAccount.objects.create(
        company=company,
        account=x_pub,
        role=official_role,
        ownership_confirmed=True,
    )
    hf_pub = upsert_account(source="hf", external_identifier="m18org", handle="m18org")
    CompanyAccount.objects.create(
        company=company,
        account=hf_pub,
        role=official_role,
        ownership_confirmed=True,
    )
    gh_pub = upsert_account(source="github", external_identifier="777111", handle="m18org")
    CompanyAccount.objects.create(
        company=company,
        account=gh_pub,
        role=official_role,
        ownership_confirmed=True,
    )

    product = Product.objects.create(
        brand=brand,
        display_name="M18Clamp Alpha 1",
        product_type=llm_type,
        hf_type="model",
    )
    subject = MeasurementSubject.objects.create(subject_kind="product", product=product)

    # 1. bind_hf_model() with redirected old HF slug writes ProductAlias(provider_slug), zero legacy metadata
    hf_payload = validated_hf_model_payload(
        "m18org/M18Clamp-Alpha-1",
        json.dumps(
            {
                "id": "m18org/M18Clamp-Alpha-1",
                "_id": "6ae06c0a47bfb08eb1bba8c7",
                "private": False,
                "createdAt": "2026-10-27T09:16:58Z",
                "downloads": 500,
            }
        ).encode(),
    )
    assert bind_hf_model(
        product,
        hf_payload,
        "https://huggingface.co/m18org/M18Clamp-Alpha-1",
        cited_repo="m18org/M18Clamp-Old-1",
    )
    product.refresh_from_db()
    assert product.repo_id == "m18org/M18Clamp-Alpha-1"
    hf_mapping = SourceSubjectMapping.objects.get(
        purpose="catalog", source_id="hf", subject__product=product
    )
    assert "aliases" not in hf_mapping.identifier_metadata
    assert ProductAlias.objects.filter(
        product=product,
        source_subject_mapping=hf_mapping,
        normalized_alias="m18org/m18clamp-old-1",
        alias_kind=ProductAlias.AliasKind.PROVIDER_SLUG,
        trust_status=ProductAlias.TrustStatus.CONFIRMED,
    ).exists()

    # 2. review_github_mapping() with rename writes ProductAlias(provider_slug) and rejects retired 'aliases'
    gh_repo = {
        "id": 919191,
        "full_name": "m18org/m18clamp-v1",
        "private": False,
        "owner": {"id": 777111, "login": "m18org"},
    }
    gh_mapping = review_github_mapping(
        subject=subject,
        repo=gh_repo,
        role="dedicated_model",
        evidence_url="https://github.com/m18org/m18clamp-v1",
        reviewed_by="tester",
    )
    gh_renamed = {**gh_repo, "full_name": "m18org/m18clamp-renamed"}
    gh_mapping = review_github_mapping(
        subject=subject,
        repo=gh_renamed,
        role="dedicated_model",
        evidence_url="https://github.com/m18org/m18clamp-renamed",
        reviewed_by="tester",
    )
    assert "aliases" not in gh_mapping.identifier_metadata
    assert set(
        ProductAlias.objects.filter(
            product=product,
            source_subject_mapping=gh_mapping,
            alias_kind=ProductAlias.AliasKind.PROVIDER_SLUG,
        ).values_list("normalized_alias", flat=True)
    ) == {"m18org/m18clamp-v1", "m18org/m18clamp-renamed"}

    with pytest.raises(ValueError, match="product_aliases"):
        review_github_mapping(
            subject=subject,
            repo=gh_renamed,
            role="dedicated_model",
            evidence_url="https://github.com/m18org/m18clamp-renamed",
            reviewed_by="tester",
            identifier_metadata={"aliases": ["m18org/forbidden"]},
        )

    # 3. process_saved_findings() -> drain_posts() -> resolve_saved_release_finding() / follow_up / reconcile
    import hashlib

    from core.classified_product_releases import _encoded, _output_manifest
    from core.product_release_detection_queue import enqueue_saved_post

    content_prompt_version = "compressed8-pulse-content-v2"

    post_text = "We released M18Clamp Alpha 1 aka M18A1 open weights today."
    post = Post.objects.create(
        tweet_id="m18-clamp-post-1",
        author=x_pub,
        text=post_text,
        tweet_url="https://x.com/m18official/status/m18-clamp-post-1",
        created_at=timezone.now(),
    )
    PostBrand.objects.get_or_create(post=post, brand=brand)
    finding_key = hashlib.sha256(f"{post.pk}:M18Clamp Alpha 1".encode()).hexdigest()
    finding = {
        "finding_key": finding_key,
        "observed_name": "M18Clamp Alpha 1",
        "brand_id": brand.pk,
        "brand_candidate_id": None,
        "category": "model-llm",
        "novelty": "new_release",
        "version": None,
        "variant": None,
        "candidate_repo_id": None,
        "issuer_evidence": {
            "relation": "source_author",
            "source_excerpt": post_text,
            "source_locator": post.tweet_url,
        },
        "alias_evidence": {
            "observed_name": "M18A1",
            "source_excerpt": post_text,
            "source_locator": post.tweet_url,
        },
        "assertions": [
            {
                "claim_kind": "release_report",
                "assertion_text": post_text,
                "source_excerpt": post_text,
                "source_locator": post.tweet_url,
            }
        ],
    }
    fingerprint = hashlib.sha256(f"fp:{post.pk}".encode()).hexdigest()
    revision_id = hashlib.sha256(
        _encoded({"post_id": post.pk, "fingerprint": fingerprint, "producer": "pulse-release-only-v1"}).encode()
    ).hexdigest()
    packet = {
        "schema": "pulse-release-intake-v1",
        "source": {"kind": "post", "id": post.pk},
        "revision_id": revision_id,
        "content_fingerprint": fingerprint,
        "extraction_version": content_prompt_version,
        "finding": finding,
    }
    archive = archive_document(
        json.dumps(packet, sort_keys=True, separators=(",", ":")).encode(),
        encoding="selected-json-canonical-v1",
        capture_kind="product_release_intake",
    )
    dossier = EventDossier.objects.create(
        event_kind_reference=EventKind.objects.get(code="product_release"),
        identity_key=hashlib.sha256(f"dossier:{post.pk}".encode()).hexdigest(),
    )
    dossier_source = EventDossierSource.objects.create(event_dossier=dossier, post=post)
    maturity = ReleaseMaturity.objects.order_by("code").first()
    anchor_claim = add_claim(
        dossier_source.pk,
        claim_kind="release_report",
        scope_key=f"pulse-finding-v1:{finding_key}",
        assertion_text="M18Clamp Alpha 1",
        source_excerpt=post_text,
        source_locator=post.tweet_url,
        extraction_version=f"pulse-classified-findings-v1:{revision_id}",
        source_archive_id=archive.pk,
        reported_brand_id=brand.pk,
        release_maturity_id=maturity.pk,
    )
    PostBrandClassificationJudgment.objects.create(
        post=post,
        brand=brand,
        stage="content",
        contract_version="pulse-release-only-v1",
        taxonomy_version="pulse-release-only-v1",
        prompt_version=content_prompt_version,
        selector_version="pulse-release-only-v1",
        provider_role="classifier-release",
        model="fixture-model",
        revision_id=revision_id,
        input_context_fingerprint=fingerprint,
        validation_state="release_only",
        canonical_judgment={},
        changes_json={
            "release_output": _output_manifest([finding]),
            "brand_ids": [brand.pk],
        },
    )
    PostEnrichmentState.objects.create(post=post)
    with transaction.atomic():
        enqueue_saved_post(post.pk, evidence_ready=True)

    pf_result = process_saved_findings(limit=5, max_seconds=10)
    assert pf_result["status"] == "running"
    assert pf_result["failed"] == 0
    assert pf_result["processed"] == 1

    # Also exercise drain_posts() and direct replay of resolve_saved_release_finding() on already-linked post
    from core.product_identity import resolve_saved_release_finding

    drain_result = drain_posts(limit=5, max_seconds=10, post_ids=[post.pk])
    assert drain_result["failed"] == 0
    replayed = resolve_saved_release_finding(claim_id=anchor_claim.pk)
    assert replayed["product_id"] == product.pk

    # Release alias persisted to product_aliases, zero pulse-release-alias-v1 rows in event_dossier_claims
    assert ProductAlias.objects.filter(
        product=product,
        normalized_alias="m18a1",
        alias_kind=ProductAlias.AliasKind.RELEASE_CLAIM,
        trust_status=ProductAlias.TrustStatus.CONFIRMED,
    ).exists()
    assert not EventDossierClaim.objects.filter(extraction_version="pulse-release-alias-v1").exists()

    # Second official post naming ONLY the alias "M18A1" exercises the inlined alias_ids lookup
    # in resolve_saved_release_finding() end-to-end on the clamped DB
    post_alias_only = Post.objects.create(
        tweet_id="m18-clamp-post-alias-only",
        author=x_pub,
        text="We released M18A1 open weights today.",
        tweet_url="https://x.com/m18official/status/m18-clamp-post-alias-only",
        created_at=timezone.now(),
    )
    PostBrand.objects.get_or_create(post=post_alias_only, brand=brand)
    fk2 = hashlib.sha256(f"{post_alias_only.pk}:M18A1".encode()).hexdigest()
    finding2 = {
        "finding_key": fk2,
        "observed_name": "M18A1",
        "brand_id": brand.pk,
        "brand_candidate_id": None,
        "category": "model-llm",
        "novelty": "new_release",
        "version": None,
        "variant": None,
        "candidate_repo_id": None,
        "issuer_evidence": {
            "relation": "source_author",
            "source_excerpt": post_alias_only.text,
            "source_locator": post_alias_only.tweet_url,
        },
        "assertions": [
            {
                "claim_kind": "release_report",
                "assertion_text": post_alias_only.text,
                "source_excerpt": post_alias_only.text,
                "source_locator": post_alias_only.tweet_url,
            }
        ],
    }
    fp2 = hashlib.sha256(f"fp:{post_alias_only.pk}".encode()).hexdigest()
    rev2 = hashlib.sha256(
        _encoded({"post_id": post_alias_only.pk, "fingerprint": fp2, "producer": "pulse-release-only-v1"}).encode()
    ).hexdigest()
    arch2 = archive_document(
        json.dumps(
            {
                "schema": "pulse-release-intake-v1",
                "source": {"kind": "post", "id": post_alias_only.pk},
                "revision_id": rev2,
                "content_fingerprint": fp2,
                "extraction_version": content_prompt_version,
                "finding": finding2,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode(),
        encoding="selected-json-canonical-v1",
        capture_kind="product_release_intake",
    )
    d2 = EventDossier.objects.create(
        event_kind_reference=EventKind.objects.get(code="product_release"),
        identity_key=hashlib.sha256(f"dossier:{post_alias_only.pk}".encode()).hexdigest(),
    )
    ds2 = EventDossierSource.objects.create(event_dossier=d2, post=post_alias_only)
    anc2 = add_claim(
        ds2.pk,
        claim_kind="release_report",
        scope_key=f"pulse-finding-v1:{fk2}",
        assertion_text="M18A1",
        source_excerpt=post_alias_only.text,
        source_locator=post_alias_only.tweet_url,
        extraction_version=f"pulse-classified-findings-v1:{rev2}",
        source_archive_id=arch2.pk,
        reported_brand_id=brand.pk,
        release_maturity_id=maturity.pk,
    )
    PostBrandClassificationJudgment.objects.create(
        post=post_alias_only,
        brand=brand,
        stage="content",
        contract_version="pulse-release-only-v1",
        taxonomy_version="pulse-release-only-v1",
        prompt_version=content_prompt_version,
        selector_version="pulse-release-only-v1",
        provider_role="classifier-release",
        model="fixture-model",
        revision_id=rev2,
        input_context_fingerprint=fp2,
        validation_state="release_only",
        canonical_judgment={},
        changes_json={"release_output": _output_manifest([finding2]), "brand_ids": [brand.pk]},
    )
    PostEnrichmentState.objects.create(post=post_alias_only)
    with transaction.atomic():
        enqueue_saved_post(post_alias_only.pk, evidence_ready=True)
    pf_alias_only = process_saved_findings(limit=5, max_seconds=10)
    assert pf_alias_only["failed"] == 0 and pf_alias_only["processed"] == 1
    assert resolve_saved_release_finding(claim_id=anc2.pk)["product_id"] == product.pk

    # 4. find_existing_release_dossier() matches a third-party post using the recorded release alias
    p_followup = Post.objects.create(
        tweet_id="m18-clamp-post-2",
        text="Benchmarking M18A1 latency on local GPUs.",
    )
    found_dossier_id = find_existing_release_dossier(
        {"observed_name": "M18A1", "brand_id": brand.pk, "category": "model-llm", "assertions": []},
        post=p_followup,
        brand_id=brand.pk,
    )
    assert found_dossier_id == dossier.pk

    # 5. publisher_model_candidates_for_hf() resolves via PostBrandProduct + ProductAliasEvidence on clamped DB
    assert publisher_model_candidates_for_hf(hf_pub, "M18Clamp-Alpha-1") == [product.pk]
    assert publisher_model_candidates_for_hf(hf_pub, "M18A1") == []

    # 6. merge_dossiers() succeeds cleanly on the clamped DB
    extra_dossier = EventDossier.objects.create(
        event_kind_reference=EventKind.objects.get(code="product_release"),
        identity_key="7" * 64,
    )
    extra_source = EventDossierSource.objects.create(event_dossier=extra_dossier, post=p_followup)
    add_claim(
        extra_source.pk,
        claim_kind="release_context",
        scope_key="pulse-followup-v1:" + "7" * 64,
        assertion_text="M18A1 benchmark report",
        source_excerpt=p_followup.text,
        source_locator=f"https://x.com/i/status/{p_followup.pk}",
        extraction_version="pulse-context-v1",
        reported_product_id=product.pk,
        reported_brand_id=brand.pk,
    )
    merge_dossiers(extra_dossier.pk, dossier.pk, actor="tester", reason="m18 clamp merge")
    extra_dossier.refresh_from_db()
    assert extra_dossier.merged_into_id == dossier.pk

    # 7. smartidentifier() resolves canonical display name, HF redirected slug, GitHub renamed slug, and release alias
    for query in (
        "M18Clamp Alpha 1",
        "m18org/M18Clamp-Old-1",
        "m18org/m18clamp-v1",
        "m18org/m18clamp-renamed",
        "M18A1",
    ):
        found = smartidentifier("product", query)
        assert found.status == "matched" and found.record_id == product.pk, f"Failed query {query!r}: {found}"

    # Final invariant: zero legacy alias keys or retired claim rows anywhere in the clamped DB
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT count(*) FROM source_subject_mappings WHERE identifier_metadata ? 'aliases'"
        )
        assert cursor.fetchone()[0] == 0
    assert EventDossierClaim.objects.filter(extraction_version="pulse-release-alias-v1").count() == 0


def test_corroborated_runtime_alias_cannot_mutate_taxonomy_or_hijack_brand():
    """Guardrails for Deploy 2 activation: corroborated runtime aliases never mutate taxonomy or brand."""
    from core.models import (
        ProductAliasEvidence,
        ProductRelationship,
        ProductRelationshipType,
        ProductType,
    )
    from core.product_identity import (
        _materialize_reported_relationships,
        _resolve_corroborated_or_repo_product,
    )

    llm_type = ProductType.objects.get(code="model-llm")
    brand_a = Brand.objects.create(nickname="rtguard_a", display_name="RTGuardA")
    brand_b = Brand.objects.create(nickname="rtguard_b", display_name="RTGuardB")
    unbranded = Product.objects.create(brand=None, display_name="Unbranded Base 1", product_type=llm_type)
    child = Product.objects.create(brand=brand_b, display_name="GuardChild 2", product_type=llm_type)

    a1 = Account.x.create(author_id="rtguard-a1")
    a2 = Account.x.create(author_id="rtguard-a2")
    p1 = Post.objects.create(tweet_id="rtguard-p1", author=a1, text="Testing MirageCore 7 today")
    p2 = Post.objects.create(tweet_id="rtguard-p2", author=a2, text="Benchmarks for MirageCore 7")
    corrob = ProductAlias.objects.create(
        product=unbranded,
        alias="MirageCore 7",
        normalized_alias="miragecore-7",
        alias_kind=ProductAlias.AliasKind.RUNTIME_OBSERVED,
        trust_status=ProductAlias.TrustStatus.CORROBORATED,
        policy_version="test-v1",
    )
    ProductAliasEvidence.objects.create(product_alias=corrob, source_post=p1, author_account=a1, root_post_id=p1.tweet_id)
    ProductAliasEvidence.objects.create(product_alias=corrob, source_post=p2, author_account=a2, root_post_id=p2.tweet_id)

    # 1. _materialize_reported_relationships() requires confirmed target; corroborated runtime alias writes 0 edges
    dossier = EventDossier.objects.create(
        event_kind_reference=EventKind.objects.get(code="product_release"),
        identity_key="6" * 64,
    )
    ds = EventDossierSource.objects.create(event_dossier=dossier, post=p1)
    rel_type = ProductRelationshipType.objects.order_by("pk").first()
    maturity = ReleaseMaturity.objects.order_by("code").first()
    guard_archive = archive_document(
        b'{"guard":"rt"}',
        encoding="selected-json-canonical-v1",
        capture_kind="product_release_intake",
    )
    fk = "5" * 64
    anchor = add_claim(
        ds.pk,
        claim_kind="release_report",
        scope_key=f"pulse-finding-v1:{fk}",
        assertion_text="GuardChild 2",
        source_excerpt=p1.text,
        source_locator="https://x.com/i/status/rtguard-p1",
        extraction_version="pulse-test-v1",
        source_archive_id=guard_archive.pk,
        reported_brand_id=brand_b.pk,
        release_maturity_id=maturity.pk,
    )
    add_claim(
        ds.pk,
        claim_kind="release_context",
        scope_key=f"pulse-relationship-v1:{fk}:0",
        assertion_text="GuardChild 2 builds on MirageCore 7",
        source_excerpt=p1.text,
        source_locator="https://x.com/i/status/rtguard-p1",
        extraction_version="pulse-test-v1",
        reported_brand_id=brand_b.pk,
        reported_relationship_type_id=rel_type.pk,
        related_offering_name="MirageCore 7",
    )
    _materialize_reported_relationships(anchor, child, {"finding_key": fk})
    assert not ProductRelationship.objects.filter(child_product_id=child.product_key).exists()

    # 2. _resolve_corroborated_or_repo_product() must NOT overwrite unbranded.brand_id from runtime_observed alias
    p_single = Post.objects.create(tweet_id="rtguard-p3", author=a1, text="MirageCore 7 update from RTGuardA")
    ds_single = EventDossierSource.objects.create(event_dossier=dossier, post=p_single)
    single_claim = add_claim(
        ds_single.pk,
        claim_kind="release_report",
        scope_key="pulse-finding-v1:" + "4" * 64,
        assertion_text="MirageCore 7",
        source_excerpt=p_single.text,
        source_locator="https://x.com/i/status/rtguard-p3",
        extraction_version="pulse-test-v1",
        source_archive_id=guard_archive.pk,
        reported_brand_id=brand_a.pk,
        release_maturity_id=maturity.pk,
    )
    with transaction.atomic():
        _resolve_corroborated_or_repo_product(
            dossier,
            single_claim,
            {
                "finding_key": "4" * 64,
                "observed_name": "MirageCore 7",
                "brand_id": None,
                "category": "model-llm",
                "novelty": "new_release",
            },
        )
    unbranded.refresh_from_db()
    assert unbranded.brand_id is None


def test_0254_lock_retry_retries_55p03_and_reraises_other_errors():
    from django.db import OperationalError

    class _LockErr(Exception):
        sqlstate = "55P03"

    class _OtherErr(Exception):
        sqlstate = "40001"

    attempts = {"count": 0}

    def _flaky():
        attempts["count"] += 1
        if attempts["count"] < 3:
            err = OperationalError("lock timeout")
            err.__cause__ = _LockErr()
            raise err
        return "ok"

    assert migration_0254._run_with_lock_retry(_flaky, max_attempts=5, delay_seconds=0) == "ok"
    assert attempts["count"] == 3

    def _other():
        err = OperationalError("serialization failure")
        err.__cause__ = _OtherErr()
        raise err

    with pytest.raises(OperationalError, match="serialization failure"):
        migration_0254._run_with_lock_retry(_other, max_attempts=5, delay_seconds=0)
