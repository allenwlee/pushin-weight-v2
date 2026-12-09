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

    # Valid claim succeeds, then direct ORM create and raw SQL UPDATE/INSERT fail with ERRCODE 23514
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
