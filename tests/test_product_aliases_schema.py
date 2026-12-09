"""PostgreSQL schema, view, collation, and serving-grant tests for product_aliases (U1)."""

from __future__ import annotations

import secrets
import uuid
from unittest.mock import patch

import psycopg
import pytest
from django.db import IntegrityError, connection, connections, transaction
from django.db.migrations.executor import MigrationExecutor
from psycopg import sql

from core.geolocation_access import (
    CATALOGUES,
    SERVING_VIEWS,
    apply_serving_grants,
    serving_grants_ready,
    verify_serving_access,
)
from core.identifier_namespaces import namespace_id
from core.models import (
    Account,
    Brand,
    DataSource,
    EventDossier,
    EventDossierSource,
    EventKind,
    MeasurementSubject,
    MetricCollectionContract,
    Post,
    Product,
    ProductAlias,
    ProductAliasEvidence,
    SourceSubjectMapping,
    TaxonomyVersion,
)
from core.product_identity_locks import hf_offering_key

pytestmark = [pytest.mark.requires_postgres, pytest.mark.django_db(transaction=True)]


def _ensure_source(source_id: str = "github") -> DataSource:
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
    source_id: str = "github",
    subject_kind: str = "repository",
    scope_code: str = "repository_id",
    external_identifier: str = "123456",
    normalized_identifier: str = "123456",
    role: str = "dedicated_product",
    role_in: str = "identity_snapshot",
    purpose: str = "catalog",
) -> SourceSubjectMapping:
    source = _ensure_source(source_id)
    subject, _ = MeasurementSubject.objects.get_or_create(
        product=product,
        defaults={"subject_kind": "product"},
    )
    scope = namespace_id(source_id, subject_kind, scope_code)
    identity_snapshot = {"role": role} if role_in in ("identity_snapshot", "both") else {}
    identifier_metadata = {"role": role} if role_in in ("identifier_metadata", "both") else {}
    contract = None
    if purpose == "metric":
        taxonomy, _ = TaxonomyVersion.objects.get_or_create(
            version_hash="0" * 64,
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
        identity_snapshot=identity_snapshot,
        identifier_metadata=identifier_metadata,
        reviewed_by="tester",
    )


def _query_lookup_view(where_sql: str = "", params: list | None = None) -> list[dict]:
    query = (
        "SELECT product_id, product_key, brand_id, scoped_brand_id, is_active, "
        "match_kind, raw_value, normalized_value, entry_source, alias_kind, "
        "trust_status, source_id, identifier_scope_code, source_subject_mapping_id, "
        "product_alias_id FROM product_lookup_identifiers"
    )
    if where_sql:
        query += f" WHERE {where_sql}"
    with connection.cursor() as cursor:
        cursor.execute(query, params or [])
        columns = [col[0] for col in cursor.description]
        return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]


def test_product_lookup_identifiers_happy_path_and_collation_parity():
    brand = Brand.objects.create(nickname="qwen_test", display_name="Qwen")
    product = Product.objects.create(
        brand=brand,
        display_name="\u3000Qwen\u00a04_Pro  Éclair\t",
        repo_id="Org/My_Model",
    )
    mapping = _make_catalog_mapping(
        product,
        source_id="github",
        subject_kind="repository",
        scope_code="repository_id",
        external_identifier="987654",
        normalized_identifier="987654",
        role="dedicated_product",
    )
    provider_alias = ProductAlias.objects.create(
        product=product,
        alias="Org/My_Model_Repo",
        normalized_alias="org/my_model_repo",
        alias_kind=ProductAlias.AliasKind.PROVIDER_SLUG,
        trust_status=ProductAlias.TrustStatus.CONFIRMED,
        source_id="github",
        source_subject_mapping=mapping,
        policy_version="test-v1",
    )
    name_alias = ProductAlias.objects.create(
        product=product,
        alias="Q4 Pro",
        normalized_alias="q4-pro",
        alias_kind=ProductAlias.AliasKind.MANUAL_ALIAS,
        trust_status=ProductAlias.TrustStatus.CONFIRMED,
        scoped_brand=brand,
        policy_version="test-v1",
        reviewed_by="operator",
        review_reason="curated alias",
    )
    rejected_alias = ProductAlias.objects.create(
        product=product,
        alias="Bad Alias",
        normalized_alias="bad-alias",
        alias_kind=ProductAlias.AliasKind.RUNTIME_OBSERVED,
        trust_status=ProductAlias.TrustStatus.REJECTED,
        policy_version="test-v1",
        reviewed_by="operator",
        review_reason="false positive",
    )

    rows = _query_lookup_view("product_id = %s", [product.pk])
    by_source = {(r["entry_source"], r["product_alias_id"]): r for r in rows}

    # Display name normalizes Unicode whitespace and case consistently with hf_offering_key
    disp = by_source[("product_display_name", None)]
    assert disp["match_kind"] == "name"
    assert disp["normalized_value"] == hf_offering_key(product.display_name)
    assert disp["normalized_value"] == "qwen-4-pro-éclair"
    assert disp["is_active"] is True
    assert disp["brand_id"] == "qwen_test"
    assert disp["scoped_brand_id"] is None

    # ICU case_insensitive repo_id unions cleanly without SQLSTATE 42P21 and preserves _ vs -
    repo = by_source[("product_repo_id", None)]
    assert repo["match_kind"] == "native_slug"
    assert repo["raw_value"] == "Org/My_Model"
    assert repo["normalized_value"] == "org/my_model"
    assert repo["normalized_value"] != "org/my-model"

    # Dedicated catalog mapping arm exposes identifier_scope_code
    ssm_row = by_source[("source_subject_mapping", None)]
    assert ssm_row["match_kind"] == "native_slug"
    assert ssm_row["identifier_scope_code"] == "repository_id"
    assert ssm_row["source_subject_mapping_id"] == mapping.pk

    # Provider slug alias
    pa_slug = by_source[("product_alias", provider_alias.pk)]
    assert pa_slug["match_kind"] == "native_slug"
    assert pa_slug["alias_kind"] == "provider_slug"
    assert pa_slug["source_subject_mapping_id"] == mapping.pk
    assert pa_slug["identifier_scope_code"] == "repository_id"

    # Manual alias carries scoped_brand_id
    pa_name = by_source[("product_alias", name_alias.pk)]
    assert pa_name["match_kind"] == "name"
    assert pa_name["scoped_brand_id"] == "qwen_test"

    # Terminal rejected aliases are strictly excluded from the view
    assert ("product_alias", rejected_alias.pk) not in by_source


def test_view_live_role_toggle_metric_exclusion_and_is_active():
    active_product = Product.objects.create(display_name="Active Model")
    private_product = Product.objects.create(display_name="Private Model", private=True)
    disabled_product = Product.objects.create(display_name="Disabled Model", disabled=True)

    # Dedicated mapping with role only in identifier_metadata (identity_snapshot unset)
    meta_only_mapping = _make_catalog_mapping(
        active_product,
        source_id="github",
        external_identifier="555001",
        normalized_identifier="555001",
        role="dedicated_model",
        role_in="identifier_metadata",
    )
    alias = ProductAlias.objects.create(
        product=active_product,
        alias="publisher/family",
        normalized_alias="publisher/family",
        alias_kind=ProductAlias.AliasKind.PROVIDER_SLUG,
        trust_status=ProductAlias.TrustStatus.CONFIRMED,
        source_id="github",
        source_subject_mapping=meta_only_mapping,
        policy_version="test-v1",
    )

    # Metric-purpose mapping must NEVER appear in product_lookup_identifiers
    _make_catalog_mapping(
        active_product,
        source_id="openrouter",
        subject_kind="model",
        scope_code="rankings_permaslug",
        external_identifier="org/metric-only",
        normalized_identifier="org/metric-only",
        role="dedicated_model",
        purpose="metric",
    )

    rows = _query_lookup_view("product_id = %s", [active_product.pk])
    assert any(r["product_alias_id"] == alias.pk for r in rows)
    assert any(r["source_subject_mapping_id"] == meta_only_mapping.pk and r["entry_source"] == "source_subject_mapping" for r in rows)
    assert not any(r["normalized_value"] == "org/metric-only" for r in rows)

    # Demoting identity_snapshot role to family_repository drops BOTH mapping and alias live
    meta_only_mapping.identity_snapshot = {"role": "family_repository"}
    meta_only_mapping.save(update_fields=["identity_snapshot"])
    rows_after = _query_lookup_view("product_id = %s", [active_product.pk])
    assert not any(r["source_subject_mapping_id"] == meta_only_mapping.pk for r in rows_after)
    assert ProductAlias.objects.filter(pk=alias.pk).exists()

    # Restoring to dedicated_product brings them right back
    meta_only_mapping.identity_snapshot = {"role": "dedicated_product"}
    meta_only_mapping.save(update_fields=["identity_snapshot"])
    rows_restored = _query_lookup_view("product_id = %s", [active_product.pk])
    assert any(r["product_alias_id"] == alias.pk for r in rows_restored)

    # is_active reflects private/disabled flags
    priv_rows = _query_lookup_view("product_id = %s", [private_product.pk])
    dis_rows = _query_lookup_view("product_id = %s", [disabled_product.pk])
    assert priv_rows and all(r["is_active"] is False for r in priv_rows)
    assert dis_rows and all(r["is_active"] is False for r in dis_rows)


def test_product_alias_constraints_and_evidence_constraints():
    p1 = Product.objects.create(display_name="Model One")
    p2 = Product.objects.create(display_name="Model Two")
    mapping = _make_catalog_mapping(
        p1,
        source_id="github",
        external_identifier="777111",
        normalized_identifier="777111",
        role="family_repository",
    )

    # Two distinct products may share the same family_repository mapping slug
    ProductAlias.objects.create(
        product=p1,
        alias="pub/family",
        normalized_alias="pub/family",
        alias_kind=ProductAlias.AliasKind.PROVIDER_SLUG,
        trust_status=ProductAlias.TrustStatus.CONFIRMED,
        source_id="github",
        source_subject_mapping=mapping,
        policy_version="test-v1",
    )
    ProductAlias.objects.create(
        product=p2,
        alias="pub/family",
        normalized_alias="pub/family",
        alias_kind=ProductAlias.AliasKind.PROVIDER_SLUG,
        trust_status=ProductAlias.TrustStatus.CONFIRMED,
        source_id="github",
        source_subject_mapping=mapping,
        policy_version="test-v1",
    )

    # Non-mapping uniqueness holds across DIFFERENT alias_kinds on same (product, normalized_alias)
    base_alias = ProductAlias.objects.create(
        product=p1,
        alias="M1 Short",
        normalized_alias="m1-short",
        alias_kind=ProductAlias.AliasKind.RELEASE_CLAIM,
        trust_status=ProductAlias.TrustStatus.CONFIRMED,
        policy_version="test-v1",
    )
    with pytest.raises(IntegrityError), transaction.atomic():
        ProductAlias.objects.create(
            product=p1,
            alias="M1 Short",
            normalized_alias="m1-short",
            alias_kind=ProductAlias.AliasKind.RUNTIME_OBSERVED,
            trust_status=ProductAlias.TrustStatus.OBSERVED,
            policy_version="test-v1",
        )

    # Negative check constraints on ProductAlias
    invalid_cases = [
        {"product": p1, "alias": "   ", "normalized_alias": "nonblank", "alias_kind": "manual_alias", "trust_status": "confirmed", "policy_version": "v1"},
        {"product": p1, "alias": "Valid", "normalized_alias": " bad ", "alias_kind": "manual_alias", "trust_status": "confirmed", "policy_version": "v1"},
        {"product": p1, "alias": "Valid", "normalized_alias": "v1", "alias_kind": "bogus", "trust_status": "confirmed", "policy_version": "v1"},
        {"product": p1, "alias": "Valid", "normalized_alias": "v2", "alias_kind": "runtime_observed", "trust_status": "pending", "policy_version": "v1"},
        {"product": p1, "alias": "org/r", "normalized_alias": "org/r", "alias_kind": "provider_slug", "trust_status": "confirmed", "source_id": "github", "policy_version": "v1"},
        {"product": p1, "alias": "org/r2", "normalized_alias": "org/r2", "alias_kind": "provider_slug", "trust_status": "confirmed", "source_subject_mapping": mapping, "policy_version": "v1"},
        {"product": p1, "alias": "Valid", "normalized_alias": "v3", "alias_kind": "manual_alias", "trust_status": "confirmed", "source_subject_mapping": mapping, "policy_version": "v1"},
        {"product": p1, "alias": "Valid", "normalized_alias": "v4", "alias_kind": "manual_alias", "trust_status": "observed", "policy_version": "v1"},
        {"product": p1, "alias": "Valid", "normalized_alias": "v5", "alias_kind": "release_claim", "trust_status": "corroborated", "policy_version": "v1"},
        {"product": p1, "alias": "Valid", "normalized_alias": "v6", "alias_kind": "manual_alias", "trust_status": "confirmed", "policy_version": "   "},
    ]
    for kwargs in invalid_cases:
        with pytest.raises(IntegrityError), transaction.atomic():
            ProductAlias.objects.create(**kwargs)

    # ProductAliasEvidence requires at least one of source_post or source_claim
    with pytest.raises(IntegrityError), transaction.atomic():
        ProductAliasEvidence.objects.create(product_alias=base_alias)

    # Evidence rows enforce uniqueness per (product_alias, source_post) and (product_alias, source_claim)
    account = Account.x.create(author_id="alias-schema-author")
    post = Post.objects.create(tweet_id="alias-schema-post-1", author=account, text="Hello")
    ProductAliasEvidence.objects.create(
        product_alias=base_alias,
        source_post=post,
        author_account=account,
        root_post_id=post.tweet_id,
    )
    with pytest.raises(IntegrityError), transaction.atomic():
        ProductAliasEvidence.objects.create(
            product_alias=base_alias,
            source_post=post,
            author_account=account,
            root_post_id=post.tweet_id,
        )

    from core.event_dossiers import add_claim

    dossier = EventDossier.objects.create(
        event_kind_reference=EventKind.objects.get(code="product_release"),
        identity_key="e" * 64,
    )
    source = EventDossierSource.objects.create(event_dossier=dossier, post=post)
    claim = add_claim(
        source.pk,
        claim_kind="release_context",
        scope_key="test:scope",
        assertion_text="test",
        source_excerpt="Hello",
        source_locator="https://x.com/i/status/alias-schema-post-1",
        extraction_version="test-v1",
    )
    ProductAliasEvidence.objects.create(product_alias=base_alias, source_post=post, source_claim=claim)
    with pytest.raises(IntegrityError), transaction.atomic():
        ProductAliasEvidence.objects.create(product_alias=base_alias, source_post=post, source_claim=claim)

    # Re-extraction / second claim on the same post succeeds without colliding with post-only or prior claim witnesses
    claim_reextracted = add_claim(
        source.pk,
        claim_kind="release_context",
        scope_key="test:scope-v2",
        assertion_text="test",
        source_excerpt="Hello",
        source_locator="https://x.com/i/status/alias-schema-post-1",
        extraction_version="test-v2",
    )
    ProductAliasEvidence.objects.create(product_alias=base_alias, source_post=post, source_claim=claim_reextracted)


def test_serving_role_gets_select_only_on_tables_and_view_with_zero_security_definer():
    assert {"product_aliases", "product_alias_evidence"} <= CATALOGUES
    assert "product_lookup_identifiers" in SERVING_VIEWS

    product = Product.objects.create(display_name="Serving Check Model")
    ProductAlias.objects.create(
        product=product,
        alias="SCM",
        normalized_alias="scm",
        alias_kind=ProductAlias.AliasKind.MANUAL_ALIAS,
        trust_status=ProductAlias.TrustStatus.CONFIRMED,
        policy_version="test-v1",
    )

    role = "pw_alias_srv_" + uuid.uuid4().hex[:14]
    password = secrets.token_urlsafe(32)
    with connection.cursor() as cursor:
        cursor.execute(
            sql.SQL(
                "CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS PASSWORD {}"
            ).format(sql.Identifier(role), sql.Literal(password))
        )
    try:
        with transaction.atomic():
            apply_serving_grants(connection, role)
        params = {
            k: v
            for k, v in connection.get_connection_params().items()
            if k not in {"user", "password"}
        }
        with psycopg.connect(**params, user=role, password=password, autocommit=True) as serving:
            serving.execute("SET TIME ZONE 'UTC'")
            with patch.object(connections["default"], "connection", serving):
                assert verify_serving_access(connections["default"]) == role
                assert serving_grants_ready(connections["default"]) is True

            # SELECT succeeds on view and both catalogue tables
            with serving.cursor() as cursor:
                cursor.execute(
                    "SELECT count(*) FROM product_lookup_identifiers WHERE product_id = %s",
                    [product.pk],
                )
                assert cursor.fetchone()[0] == 2
                cursor.execute("SELECT count(*) FROM product_aliases WHERE product_id = %s", [product.pk])
                assert cursor.fetchone()[0] == 1
                cursor.execute("SELECT count(*) FROM product_alias_evidence")
                assert cursor.fetchone()[0] >= 0

                # INSERT, UPDATE, DELETE must fail with InsufficientPrivilege on both tables
                for stmt in (
                    f"INSERT INTO product_aliases (product_id, alias, normalized_alias, alias_kind, trust_status, policy_version, reviewed_by, review_reason, created_at, updated_at) VALUES ({product.pk}, 'X', 'x', 'manual_alias', 'confirmed', 'v1', '', '', now(), now())",
                    f"UPDATE product_aliases SET alias = 'Hacked' WHERE product_id = {product.pk}",
                    f"DELETE FROM product_aliases WHERE product_id = {product.pk}",
                    "INSERT INTO product_alias_evidence (product_alias_id, root_post_id, observed_at) VALUES (1, '', now())",
                    "UPDATE product_alias_evidence SET root_post_id = 'x'",
                    "DELETE FROM product_alias_evidence",
                ):
                    with pytest.raises(psycopg.errors.InsufficientPrivilege):
                        cursor.execute(stmt)

        # Revoking view grant flips serving_grants_ready() to False
        with connection.cursor() as cursor:
            cursor.execute(
                sql.SQL("REVOKE SELECT ON product_lookup_identifiers FROM {}").format(
                    sql.Identifier(role)
                )
            )
        with (
            psycopg.connect(**params, user=role, password=password, autocommit=True) as serving,
            patch.object(connections["default"], "connection", serving),
        ):
            assert serving_grants_ready(connections["default"]) is False

        # Zero SECURITY DEFINER functions in public
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND prosecdef"
            )
            assert cursor.fetchone()[0] == 0
    finally:
        with connection.cursor() as cursor:
            cursor.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
            cursor.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


@pytest.mark.parametrize(
    "migration_rehearsal_schema",
    [("core", "0251_posts_in_reply_to_index")],
    indirect=True,
)
def test_migration_0252_applies_and_reverses_cleanly(migration_rehearsal_schema):
    executor = MigrationExecutor(connection)
    executor.migrate([("core", "0252_product_aliases_schema")])

    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT relname, relkind FROM pg_class "
            "WHERE relnamespace = current_schema()::regnamespace "
            "AND relname IN ('product_aliases', 'product_alias_evidence', 'product_lookup_identifiers')"
        )
        found = dict(cursor.fetchall())
    assert found == {
        "product_aliases": "r",
        "product_alias_evidence": "r",
        "product_lookup_identifiers": "v",
    }

    executor = MigrationExecutor(connection)
    executor.migrate([("core", "0251_posts_in_reply_to_index")])
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT relname FROM pg_class "
            "WHERE relnamespace = current_schema()::regnamespace "
            "AND relname IN ('product_aliases', 'product_alias_evidence', 'product_lookup_identifiers')"
        )
        assert cursor.fetchall() == []
