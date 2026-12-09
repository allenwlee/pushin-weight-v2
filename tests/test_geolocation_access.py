"""Use a real login against the existing database, never SET ROLE as owner."""

import secrets
import uuid
from unittest.mock import patch

import psycopg
import pytest
from django.db import ProgrammingError, connection, connections, transaction
from psycopg import sql

from core.geolocation_access import apply_serving_grants
from core.models import Post

pytestmark = [pytest.mark.requires_postgres, pytest.mark.django_db(transaction=True)]


@pytest.fixture
def serving_login():
    role = "pw_geo_test_" + uuid.uuid4().hex[:16]
    password = secrets.token_urlsafe(32)
    with connection.cursor() as cursor:
        cursor.execute("SELECT current_user")
        owner = cursor.fetchone()[0]
        cursor.execute(sql.SQL("CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS PASSWORD {}").format(sql.Identifier(role), sql.Literal(password)))
    try:
        with transaction.atomic():
            report = apply_serving_grants(connection, role)
        parameters = {key: value for key, value in connection.get_connection_params().items() if key not in {"user", "password"}}
        with psycopg.connect(**parameters, user=role, password=password, autocommit=True) as serving:
            # Match Django's connection initialization before attaching this
            # actual login to its backend (the server default may be Japan).
            serving.execute("SET TIME ZONE 'UTC'")
            yield serving, role, owner, report
    finally:
        with connection.cursor() as cursor:
            cursor.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
            cursor.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


def test_serving_login_reads_canonical_columns_but_cannot_reach_source_or_owner(serving_login):
    serving, role, owner, report = serving_login
    from core.geolocation_evidence import write_source_evidence

    with transaction.atomic():
        post = Post.objects.create(tweet_id="serving-geography")
        write_source_evidence(post, reported_author_location="Springfield")
    assert report["role"] == role and report["relations_checked"] > 0
    with serving.cursor() as cursor:
        cursor.execute("SELECT current_user,session_user")
        assert cursor.fetchone() == (role, role)
        cursor.execute("SELECT tweet_id,author_geolocation_id FROM posts WHERE tweet_id='serving-geography'")
        assert cursor.fetchone() == ("serving-geography", None)
        # collection_runs.raw_payload was retired; its old permission assertion
        # is irrelevant. Keep checking the current protected evidence below.
        for query in (
            "SELECT reported_profile_location FROM accounts",
            "SELECT reported_based_in FROM x_account_details",
            "SELECT reported_value FROM job_listing_locations",
            "SELECT reported_author_location FROM posts",
            "SELECT raw_profile_payload FROM account_profile_snapshots",
            "SELECT profile_data FROM account_profile_snapshots",
            "SELECT raw_payload FROM job_listings",
            "SELECT body FROM collection_evidence_archives",
            "SELECT extracted_claim_data FROM people_brand_affiliation_evidence",
            "CREATE TABLE public.forbidden_serving_table (id bigint)",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                cursor.execute(query)
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            cursor.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(owner)))


def test_web_build_only_verifies_schema_with_actual_restricted_login(serving_login):
    from scripts.render_migrate import main
    serving, _role, _owner, _report = serving_login
    def forbidden(*args, **kwargs):
        raise AssertionError("Web build attempted owner connection or DDL")
    with patch.object(connections["default"], "connection", serving):
        assert main(
            environ={"DATABASE_URL": "postgresql://unused", "PW_DATABASE_ACCESS_MODE": "serving"},
            app_connection=connections["default"], connect=forbidden,
            execute_migrate=forbidden, setup_django=lambda: None,
        ) == 0


def test_rg5_serving_login_reads_references_after_old_columns_are_deleted(serving_login):
    from core.migrations._rg5_retirement_v1 import domains

    serving, _role, _owner, _report = serving_login
    with connection.cursor() as cursor:
        cursor.execute("SELECT table_name,column_name FROM information_schema.columns WHERE table_schema='public'")
        physical = set(cursor.fetchall())
    for item in domains():
        assert (item["table"], item["old"]) not in physical
        with serving.cursor() as cursor:
            cursor.execute(sql.SQL("SELECT {} FROM {} LIMIT 0").format(
                sql.Identifier(item["new"]), sql.Identifier(item["table"]),
            ))


def test_web_build_waits_for_grants_after_migration_ledger_is_complete(serving_login):
    from scripts.database_lock import DatabaseLockError
    from scripts.render_migrate import verify_serving_schema

    serving, role, _owner, _report = serving_login
    with connection.cursor() as cursor:
        cursor.execute(sql.SQL("REVOKE SELECT (author_geolocation_id) ON posts FROM {}").format(sql.Identifier(role)))
    with patch.object(connections["default"], "connection", serving):
        with pytest.raises(DatabaseLockError, match="serving_schema_not_ready"):
            verify_serving_schema(connections["default"], wait_seconds=0)
    with connection.cursor() as cursor:
        cursor.execute(sql.SQL("GRANT SELECT (author_geolocation_id) ON posts TO {}").format(sql.Identifier(role)))
    with patch.object(connections["default"], "connection", serving):
        verify_serving_schema(connections["default"], wait_seconds=0)


def test_home_sentiment_falls_back_when_old_deploy_revokes_new_views(serving_login):
    from datetime import timedelta

    from django.utils import timezone

    from core.classification_contract import CONTRACT_VERSION, TAXONOMY_VERSION
    from core.materializations import refresh_materialization
    from core.models import Brand, PostBrand, PostBrandClassificationState, SentimentKey
    from monitor.home_sentiment_counts import (
        HOME_SENTIMENT,
        HOME_SENTIMENT_V1,
        read_home_multibrand_sentiment_counts,
    )

    now = timezone.now()
    brand = Brand.objects.create(nickname='a', accent_color='#001100')
    Brand.objects.create(nickname='b', accent_color='#002200')
    SentimentKey.objects.get_or_create(key='positive')
    post = Post.objects.create(tweet_id='summary-grant-fixture', created_at=now-timedelta(days=3))
    PostBrand.objects.create(post=post, brand=brand)
    PostBrandClassificationState.objects.create(
        post=post, brand=brand, contract_version=CONTRACT_VERSION,
        taxonomy_version=TAXONOMY_VERSION, prompt_version='fixture', model='fixture',
        input_context_fingerprint='a'*64, outcome='classified', sentiment_id='positive',
    )
    assert refresh_materialization(HOME_SENTIMENT)['status'] == 'refreshed'
    assert refresh_materialization(HOME_SENTIMENT_V1)['status'] == 'refreshed'
    serving, role, _owner, _report = serving_login
    args = {
        'brands': ['a', 'b'], 'output_brands': ['a', 'b'], 'sentiments': ['positive'],
        'start': now-timedelta(days=365), 'end': now, 'at': now, 'timezone_name': 'UTC',
        'promotion_mode': 'any', 'legacy_mode': 'any',
    }
    with patch.object(connections['default'], 'connection', serving):
        expected = read_home_multibrand_sentiment_counts(**args)
        assert expected is not None and sum(row['count'] for row in expected) > 0
    with connection.cursor() as cursor:
        cursor.execute(sql.SQL('REVOKE ALL ON {} FROM {}').format(
            sql.Identifier('home_post_sentiment_facts_v2'), sql.Identifier(role)))
    with patch.object(connections['default'], 'connection', serving):
        # Losing only the new grant still uses the retained v1 summary.
        assert read_home_multibrand_sentiment_counts(**args) == expected
    with connection.cursor() as cursor:
        for name in ('home_post_sentiment_facts', 'home_post_sentiment_facts_source'):
            cursor.execute(sql.SQL('REVOKE ALL ON {} FROM {}').format(sql.Identifier(name), sql.Identifier(role)))
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        serving.execute('SELECT * FROM home_post_sentiment_facts LIMIT 1')
    with patch.object(connections['default'], 'connection', serving):
        result = read_home_multibrand_sentiment_counts(**args)
        assert result is None
        # The failed summary read rolled back its transaction before fallback.
        assert Post.objects.count() >= 0


def test_reconciliation_refuses_to_repurpose_owner():
    with connection.cursor() as cursor:
        cursor.execute("SELECT current_user")
        owner = cursor.fetchone()[0]
    with pytest.raises(ValueError, match="separate dedicated"), transaction.atomic():
        apply_serving_grants(connection, owner)


def test_worker_budget_is_owner_only_and_old_serving_grants_are_revoked(serving_login):
    from datetime import timedelta

    from django.utils import timezone

    from core.geolocation_access import verify_serving_access
    from core.models import EnrichmentBudgetWindow

    serving, role, _owner, _report = serving_login
    now = timezone.now()
    window = EnrichmentBudgetWindow.objects.create(
        enrichment_window_kind="pilot", starts_at=now, ends_at=now + timedelta(hours=1),
        request_limit=10, usd_limit=1, config_fingerprint="a" * 64,
    )
    assert EnrichmentBudgetWindow.objects.filter(pk=window.pk).update(reserved_requests=1) == 1
    queries = (
        "SELECT * FROM enrichment_budget_windows",
        "INSERT INTO enrichment_budget_windows (id) VALUES (gen_random_uuid())",
        "UPDATE enrichment_budget_windows SET request_limit=1000000",
        "DELETE FROM enrichment_budget_windows",
    )
    for query in queries:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            serving.execute(query)
    # Reproduce the previous generic reconciliation's column and table grants.
    with connection.cursor() as cursor:
        cursor.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE (request_limit) ON enrichment_budget_windows TO {}").format(sql.Identifier(role)))
        cursor.execute(sql.SQL("GRANT DELETE ON enrichment_budget_windows TO {}").format(sql.Identifier(role)))
    with patch.object(connections["default"], "connection", serving), pytest.raises(ValueError, match="owner-only"):
        verify_serving_access(connections["default"])
    with transaction.atomic():
        apply_serving_grants(connection, role)
    for query in queries:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            serving.execute(query)
    with patch.object(connections["default"], "connection", serving):
        assert verify_serving_access(connections["default"]) == role
    window.refresh_from_db()
    assert window.reserved_requests == 1 and window.request_limit == 10


@pytest.mark.parametrize("key", ["CELERY_BROKER_URL", "CELERY_RESULT_BACKEND", "MIGRATION_DATABASE_URL", "STAGING_REFRESH_SOURCE_DATABASE_URL"])
def test_serving_environment_rejects_secondary_database_credentials(key):
    from core.geolocation_access import verify_serving_environment
    with pytest.raises(ValueError, match="another database credential") as caught:
        verify_serving_environment({
            "PW_DATABASE_ACCESS_MODE": "serving", "DATABASE_URL": "postgresql://serving:<password>@db/app",
            key: "postgresql://owner:<do-not-print>@db/app",
        })
    assert "do-not-print" not in str(caught.value)


def test_job_orm_document_uses_local_places_without_source_access(serving_login):
    from django.utils import timezone

    from core.collection_capture import archive_document
    from core.geolocation_evidence import source_evidence
    from core.intelligence_readers import job_listing_document
    from core.job_locations import write_job_locations
    from core.models import Brand, Geolocation, GeolocationAlternateName, JobListing

    archive = archive_document(b"India test source")
    place = Geolocation.objects.create(geonames_id=1269750, place_kind=4, source_archive=archive)
    GeolocationAlternateName.objects.create(
        geolocation=place, locale_id="en", name="India", is_preferred=True, source_archive=archive,
    )
    brand = Brand.objects.create(nickname="serving-job", display_name="Serving job")
    listing = JobListing.objects.create(
        brand=brand, hiring_organization="Serving job", title="Researcher",
        first_seen_at=timezone.now(), last_seen_at=timezone.now(), listing_identity="serving-job",
    )
    write_job_locations(listing, ["India", "Springfield"])
    serving, _role, _owner, _report = serving_login
    with patch.object(connections["default"], "connection", serving):
        document = job_listing_document(listing.pk)
        assert document["location"]["values"] == [{"id": place.pk, "label": "India"}]
        assert "Springfield" not in str(document)
        with pytest.raises(ProgrammingError, match="permission denied"):
            source_evidence(listing)


def test_populated_webpages_and_feeds_work_without_source_privileges(serving_login, client, monkeypatch):
    from datetime import timedelta

    from django.contrib.auth import get_user_model

    from core.job_locations import write_job_locations
    from core.models import Account, Event, Opportunity, OpportunityType
    from tests.general_helpers import NOW, classified_post, saved_commentary
    from tests.geolocation_factory import feed_places
    from tests.test_general_jobs_people import affiliation, job

    places = feed_places()
    account = Account.x.create(author_id="serving-pages", based_in_location=places["TW"])
    for index, category in enumerate(("events", "opportunities", "job_listings", "personnel_changes")):
        post = classified_post(str(9500 + index), category)
        saved_commentary(post)
        Post.objects.filter(pk=post.pk).update(author=account, created_at=NOW - timedelta(hours=1))
        if category == "events":
            Event.objects.create(brand_id="qwen", source_post=post, title="Serving event", event_identity="serving-event", first_seen_at=NOW, last_seen_at=NOW)
        elif category == "opportunities":
            Opportunity.objects.create(brand_id="qwen", source_post=post, sponsor_name="Qwen", opportunity_type_reference=OpportunityType.objects.get(code="free_credits"), action_type="apply", benefit_type="credits", benefit_text="Serving offer", opportunity_identity="serving-offer", first_seen_at=NOW, last_seen_at=NOW)
        elif category == "job_listings":
            listing = job(post, "Serving role")
            write_job_locations(listing, ["United States", "Springfield"])
        else:
            affiliation(post, "serving-person")
    monkeypatch.setattr("monitor.general_views.timezone.now", lambda: NOW)
    user = get_user_model().objects.create_user(username="serving-pages", email="reader@example.org", is_staff=True, is_superuser=True)
    client.force_login(user)
    serving, _role, _owner, _report = serving_login
    with patch.object(connections["default"], "connection", serving):
        for locale in ("en", "ja", "zh_hans"):
            for path in ("/", "/general/", "/brands/qwen/", "/stories/", "/posts/9502/", "/admin"):
                language = "zh-cn" if locale == "zh_hans" else locale
                response = client.get(f"{path}?lang={language}&locale={locale}", secure=True)
                assert response.status_code == 200, path
            for section in ("calendar", "free", "jobs", "moving"):
                response = client.get(f"/general/feed/?section={section}&lang={locale}", secure=True)
                assert response.status_code == 200
                assert response.json()["items"], section
                assert "Springfield" not in response.content.decode()


def test_serving_affiliation_save_commits_without_source_column_access(serving_login):
    from core.staff_assets.intake import ingest_record
    from tests.test_person_affiliations import role
    from tests.test_staff_library import record

    intake, _ = ingest_record(record())
    serving, _role, _owner, _report = serving_login
    with patch.object(connections["default"], "connection", serving), transaction.atomic():
        claim = role(intake.person)
        claim.title_raw = "Reviewed role"
        claim.save(update_fields=["title_raw"])
        with connections["default"].cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        serving.execute("SELECT reported_location FROM people_brand_affiliations")


@pytest.mark.parametrize(
    "invalid", ["person", "organization", "review", "cycle", "dependency"]
)
def test_restricted_affiliation_replacement_keeps_database_guards(
    serving_login, invalid
):
    from core.staff_assets.intake import ingest_record
    from tests.test_person_affiliations import role
    from tests.test_staff_library import record

    intake, _ = ingest_record(record())
    other, _ = ingest_record(record(source_key="other:permission-person"))
    from core.models import Brand

    other_brand = Brand.objects.create(nickname="permission-other-org")
    old = role(intake.person)
    new = role(other.person if invalid == "person" else intake.person)
    serving, _role, _owner, _report = serving_login
    review = "superseded_at=now(), superseded_by_reviewer='reviewer', supersession_reason='source'"
    expected = {"cycle": "Replacement cycle", "dependency": "dependencies must move"}.get(
        invalid, "Replacement needs same person, organization and review"
    )
    if invalid == "organization":
        serving.execute(
            "UPDATE people_brand_affiliations SET brand_id=%s WHERE id=%s",
            (other_brand.pk, new.pk),
        )
    with pytest.raises(psycopg.errors.CheckViolation, match=expected), serving.transaction():
        serving.execute(
            f"UPDATE people_brand_affiliations SET superseded_by_id=%s, {review if invalid != 'review' else 'superseded_at=NULL'} WHERE id=%s",
            (new.pk, old.pk),
        )
        if invalid == "cycle":
            serving.execute(
                f"UPDATE people_brand_affiliations SET superseded_by_id=%s, {review} WHERE id=%s",
                (old.pk, new.pk),
            )
        if invalid == "dependency":
            serving.execute("SET CONSTRAINTS ALL IMMEDIATE")
            serving.execute(
                "UPDATE people_brand_affiliations SET person_id=%s WHERE id=%s",
                (other.person_id, new.pk),
            )
        serving.execute("SET CONSTRAINTS ALL IMMEDIATE")


def test_affiliation_source_writer_requires_authorized_connection(serving_login):
    from core.geolocation_evidence import source_evidence, write_source_evidence
    from core.staff_assets.intake import ingest_record
    from tests.test_staff_library import record

    intake, _ = ingest_record(record())
    evidence = intake.person.brand_affiliations.get().evidence.first()
    with transaction.atomic():
        write_source_evidence(evidence, extracted_claim_data={"role": "Researcher"})
    assert source_evidence(evidence).extracted_claim_data == {"role": "Researcher"}
    serving, _role, _owner, _report = serving_login
    with (
        patch.object(connections["default"], "connection", serving),
        pytest.raises(ProgrammingError),
        transaction.atomic(),
    ):
        write_source_evidence(evidence, extracted_claim_data={"role": "Changed"})


def test_classification_projection_grants_and_fallback(serving_login):
    from datetime import timedelta
    from django.utils import timezone
    from core.classification_contract import CONTRACT_VERSION, TAXONOMY_VERSION
    from core.materializations import refresh_materialization
    from core.models import Brand, PostBrand, PostBrandClassificationState, PostBrandSignal, PostTypeKey, SentimentKey
    from monitor.home_sentiment_counts import HOME_CLASSIFICATION, HOME_SENTIMENT, read_home_multibrand_sentiment_counts

    now = timezone.now()
    brand = Brand.objects.create(nickname='classification-grant', accent_color='#123456')
    PostTypeKey.objects.get_or_create(key='releases_updates')
    SentimentKey.objects.get_or_create(key='positive')
    post = Post.objects.create(tweet_id='classification-grant-fixture', created_at=now-timedelta(days=3))
    PostBrand.objects.create(post=post, brand=brand)
    PostBrandClassificationState.objects.create(
        post=post, brand=brand, contract_version=CONTRACT_VERSION, taxonomy_version=TAXONOMY_VERSION,
        prompt_version='fixture', model='fixture', input_context_fingerprint='a'*64, outcome='classified',
    )
    PostBrandSignal.objects.create(post=post, brand=brand, post_type_id='releases_updates', sentiment_id='positive')
    assert refresh_materialization(HOME_SENTIMENT)['status'] == 'refreshed'
    assert refresh_materialization(HOME_CLASSIFICATION)['status'] == 'refreshed'
    serving, role, _owner, _report = serving_login
    args = {'brands': [brand.pk], 'output_brands': [brand.pk], 'sentiments': None,
            'post_types': ['releases_updates'], 'start': now-timedelta(days=365), 'end': now,
            'at': now, 'timezone_name': 'UTC', 'promotion_mode': 'any', 'legacy_mode': 'any'}
    with patch.object(connections['default'], 'connection', serving):
        expected = read_home_multibrand_sentiment_counts(**args)
        assert expected and sum(row['count'] for row in expected) == 1
    with connection.cursor() as cursor:
        cursor.execute(sql.SQL('REVOKE ALL ON {} FROM {}').format(
            sql.Identifier('home_post_classification_facts'), sql.Identifier(role)))
    with patch.object(connections['default'], 'connection', serving):
        assert read_home_multibrand_sentiment_counts(**args) == expected


def test_product_aliases_catalogue_and_lookup_view_grants(serving_login):
    from core.geolocation_access import CATALOGUES, SERVING_VIEWS, serving_grants_ready
    from core.models import Brand, Product, ProductAlias, ProductAliasEvidence

    assert "product_lookup_identifiers" in SERVING_VIEWS
    assert {"product_aliases", "product_alias_evidence"} <= CATALOGUES

    brand = Brand.objects.create(nickname="pa_grant_b", display_name="PAGrant")
    product = Product.objects.create(brand=brand, display_name="PAGrant Model 1")
    post = Post.objects.create(tweet_id="pa-grant-post-1", text="PAGrant Model 1 aka PGM1")
    alias = ProductAlias.objects.create(
        product=product,
        alias="PGM1",
        normalized_alias="pgm1",
        alias_kind=ProductAlias.AliasKind.MANUAL_ALIAS,
        trust_status=ProductAlias.TrustStatus.CONFIRMED,
        policy_version="manual-alias-v1",
        reviewed_by="tester",
        review_reason="grant check",
    )
    evidence = ProductAliasEvidence.objects.create(
        product_alias=alias,
        source_post=post,
        root_post_id=post.tweet_id,
    )

    serving, role, _owner, _report = serving_login
    with patch.object(connections["default"], "connection", serving):
        assert serving_grants_ready(connections["default"]) is True
    with serving.cursor() as cursor:
        cursor.execute("SELECT id, normalized_alias FROM product_aliases WHERE id = %s", [alias.pk])
        assert cursor.fetchone() == (alias.pk, "pgm1")
        cursor.execute("SELECT id, product_alias_id FROM product_alias_evidence WHERE id = %s", [evidence.pk])
        assert cursor.fetchone() == (evidence.pk, alias.pk)
        cursor.execute(
            "SELECT product_id, normalized_value FROM product_lookup_identifiers WHERE product_alias_id = %s",
            [alias.pk],
        )
        assert cursor.fetchone() == (product.pk, "pgm1")

        # Catalogue tables are strictly read-only for the serving login
        for mutation in (
            (
                "INSERT INTO product_aliases (product_id, alias, normalized_alias, alias_kind, trust_status, "
                "policy_version, reviewed_by, review_reason, created_at, updated_at) "
                "VALUES (%s, 'Bad', 'bad', 'manual_alias', 'confirmed', 'test', 'u', 'r', NOW(), NOW())",
                [product.pk],
            ),
            ("UPDATE product_aliases SET review_reason = 'hack' WHERE id = %s", [alias.pk]),
            ("DELETE FROM product_aliases WHERE id = %s", [alias.pk]),
            (
                "INSERT INTO product_alias_evidence (product_alias_id, source_post_id, root_post_id, observed_at) "
                "VALUES (%s, %s, %s, NOW())",
                [alias.pk, post.pk, post.pk],
            ),
            ("UPDATE product_alias_evidence SET root_post_id = 'x' WHERE id = %s", [evidence.pk]),
            ("DELETE FROM product_alias_evidence WHERE id = %s", [evidence.pk]),
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                cursor.execute(mutation[0], mutation[1])

    # Revoking SELECT on product_lookup_identifiers fails serving_grants_ready() until restored
    with connection.cursor() as cursor:
        cursor.execute(sql.SQL("REVOKE SELECT ON {} FROM {}").format(
            sql.Identifier("product_lookup_identifiers"), sql.Identifier(role)))
    try:
        with patch.object(connections["default"], "connection", serving):
            assert serving_grants_ready(connections["default"]) is False
    finally:
        with connection.cursor() as cursor:
            cursor.execute(sql.SQL("GRANT SELECT ON {} TO {}").format(
                sql.Identifier("product_lookup_identifiers"), sql.Identifier(role)))
    with patch.object(connections["default"], "connection", serving):
        assert serving_grants_ready(connections["default"]) is True
