"""Real PostgreSQL 18 end-to-end tests for 30-day rolling staging refresh."""

from __future__ import annotations

import hashlib
import subprocess
import uuid
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
import pytest
from psycopg import sql

from scripts.staging_refresh import database as refresh_database
from scripts.staging_refresh.database import (
    PostgresRuntime,
    QuiescenceInspection,
)
from scripts.staging_refresh.grants import render_source_reader_grants_sql
from scripts.staging_refresh.policy import load_policy
from tests.collection_fixtures import evidence_job

REPO_ROOT = Path(__file__).resolve().parents[2]
POLICY_PATH = REPO_ROOT / "config" / "staging_refresh.yaml"


def _conn_url(settings_dict: dict[str, object], *, dbname: str, user: str) -> str:
    host = str(settings_dict.get("HOST") or "127.0.0.1")
    port = str(settings_dict.get("PORT") or "5432")
    password = settings_dict.get("PASSWORD")
    if password and user == str(settings_dict.get("USER")):
        return f"postgresql://{user}:{password}@{host}:{port}/{dbname}"
    return f"postgresql://{user}@{host}:{port}/{dbname}"


def _drop_db_if_exists(admin_url: str, dbname: str) -> None:
    with psycopg.connect(admin_url, autocommit=True) as conn:
        conn.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = %s AND pid <> pg_backend_pid()",
            [dbname],
        )
        conn.execute(
            sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(dbname))
        )


def _clone_via_pg_dump(
    admin_url: str,
    *,
    source_db: str,
    target_db: str,
    dump_file: Path,
    settings_dict: dict[str, object],
    owner_role: str,
) -> None:
    src_url = _conn_url(settings_dict, dbname=source_db, user=owner_role)
    tgt_url = _conn_url(settings_dict, dbname=target_db, user=owner_role)
    if not dump_file.exists():
        dump_res = subprocess.run(
            [
                "pg_dump",
                "--format=custom",
                "--no-owner",
                "--no-privileges",
                "--dbname",
                src_url,
                "--file",
                str(dump_file),
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        assert dump_res.returncode == 0, dump_res.stderr

    _drop_db_if_exists(admin_url, target_db)
    with psycopg.connect(admin_url, autocommit=True) as conn:
        conn.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(
                sql.Identifier(target_db)
            )
        )
    restore_res = subprocess.run(
        [
            "pg_restore",
            "--no-owner",
            "--no-privileges",
            "--exit-on-error",
            "--dbname",
            tgt_url,
            str(dump_file),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert restore_res.returncode == 0, restore_res.stderr


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
def test_real_postgres18_windowed_refresh_verify_insert_rollback_prune(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    from django.contrib.auth import get_user_model
    from django.contrib.sites.models import Site
    from django.db import connection, transaction

    from core.models import (
        Account,
        AccountPostAppearance,
        AccountProfileSnapshot,
        Brand,
        BrandDiscoveryCandidate,
        CollectionAttempt,
        CollectionEvidenceArchive,
        CollectionObservation,
        CollectionRequest,
        CollectionRun,
        CollectionScopeRun,
        Event,
        EventDossier,
        EventDossierSource,
        EventKind,
        Geolocation,
        Locale,
        Post,
        PostBrand,
        PostBrandClassificationJudgment,
        PostBrandClassificationState,
        PostTranslationArtifact,
        PostTranslationText,
        TrendNarrative,
        TrendNarrativeSubject,
        TrendNarrativeSubjectLabel,
    )

    settings_dict = connection.settings_dict
    django_db = str(settings_dict["NAME"])
    owner_role = str(settings_dict["USER"])
    admin_url = _conn_url(settings_dict, dbname="postgres", user=owner_role)
    suffix = uuid.uuid4().hex[:8]
    src_db = f"pw_e2e_src_{suffix}"
    tgt_db = f"pw_e2e_tgt_{suffix}"
    reader_role = f"pw_e2e_reader_{suffix}"

    def _cleanup() -> None:
        with psycopg.connect(admin_url, autocommit=True) as conn:
            stale = [
                str(row[0])
                for row in conn.execute(
                    "SELECT datname FROM pg_database "
                    "WHERE datname = %s OR datname = %s OR starts_with(datname, %s)",
                    [src_db, tgt_db, f"{tgt_db}_"],
                ).fetchall()
            ]
        for dbname in stale:
            _drop_db_if_exists(admin_url, dbname)
        with psycopg.connect(admin_url, autocommit=True) as conn:
            exists = conn.execute(
                "SELECT 1 FROM pg_roles WHERE rolname = %s", [reader_role]
            ).fetchone()
            if exists:
                conn.execute(
                    sql.SQL('REVOKE ALL ON DATABASE "postgres" FROM {}').format(
                        sql.Identifier(reader_role)
                    )
                )
                conn.execute(
                    sql.SQL("DROP ROLE IF EXISTS {}").format(
                        sql.Identifier(reader_role)
                    )
                )

    request.addfinalizer(_cleanup)

    # 1. Capture a clean migrated empty target DB before seeding the source DB.
    empty_dump = tmp_path / "empty_migrated.dump"
    _clone_via_pg_dump(
        admin_url,
        source_db=django_db,
        target_db=tgt_db,
        dump_file=empty_dump,
        settings_dict=settings_dict,
        owner_role=owner_role,
    )

    # Ensure existing target DB has minimum required rows + site so rollback passes _verify_shape.
    tgt_url = _conn_url(settings_dict, dbname=tgt_db, user=owner_role)
    base_now = datetime(2026, 12, 8, 12, 0, 0, tzinfo=UTC)
    with psycopg.connect(tgt_url) as conn:
        conn.execute(
            "INSERT INTO brands (nickname, is_sentinel, created_at, display_name_en, display_name_zh_cn) "
            "VALUES ('old_stage_brand', false, %s, 'Old Stage', '旧测试') "
            "ON CONFLICT (nickname) DO NOTHING",
            [base_now],
        )
        conn.execute(
            "INSERT INTO accounts (account_key, author_id, handle, verified, first_seen_at, last_seen_at, "
            "data_source_id, external_identifier, normalized_identifier, identifier_kind) "
            "VALUES (%s, 'auth-stage-0', 'stage_acct', false, %s, %s, 'x', 'auth-stage-0', 'auth-stage-0', 'provider_id') "
            "ON CONFLICT DO NOTHING",
            [str(uuid.uuid4()), base_now, base_now],
        )
        conn.execute(
            "INSERT INTO posts (tweet_id, author_id, text, text_en, text_zh_cn, created_at, fetched_at, lang_detected) "
            "VALUES ('stage-seed-1', 'auth-stage-0', 'hi', 'hi', '你好', %s, %s, 'en') "
            "ON CONFLICT (tweet_id) DO NOTHING",
            [base_now - timedelta(days=1), base_now],
        )
        conn.execute(
            "INSERT INTO posts_brands (post_id, brand_id, weight) "
            "VALUES ('stage-seed-1', 'old_stage_brand', 1.0) ON CONFLICT DO NOTHING"
        )
        conn.execute(
            "UPDATE django_site SET domain = 'staging.pushinweight.test', name = 'PushinWeight Staging' WHERE id = 1"
        )

    # 2. Seed the rich adversarial source dataset via Django ORM on the default test DB.
    Site.objects.update_or_create(
        pk=1,
        defaults={"domain": "prod.pushinweight.example", "name": "Prod"},
    )
    get_user_model().objects.create_user(username="prod_admin", password="secret")

    brand_a = Brand.objects.create(
        nickname="brand_alpha",
        display_name_en="Brand Alpha",
        display_name_zh_cn="阿尔法",
    )
    brand_b = Brand.objects.create(
        nickname="brand_beta",
        display_name_en="Brand Beta",
        display_name_zh_cn="贝塔",
    )
    acct = Account.objects.create(
        author_id="1001",
        handle="alpha_official",
        verified=True,
        first_seen_at=base_now - timedelta(days=90),
        last_seen_at=base_now,
        data_source_id="x",
        external_identifier="1001",
        normalized_identifier="1001",
        identifier_kind="provider_id",
    )

    # Posts: 2-hop old (drop), 1-hop old quoted (keep, null quoted_status_id),
    # recent (keep), old unreferenced (drop), old event-pinned (keep), old dossier-pinned (keep).
    post_2hop = Post.objects.create(
        tweet_id="200001",
        native_author_id="1001",
        author=acct,
        text="two hops old",
        text_en="two hops old",
        text_zh_cn="两跳旧帖",
        created_at=base_now - timedelta(days=75),
        fetched_at=base_now - timedelta(days=75),
        lang_detected="en",
    )
    post_1hop = Post.objects.create(
        tweet_id="200002",
        native_author_id="1001",
        author=acct,
        text="one hop quoted old",
        text_en="one hop quoted old",
        text_zh_cn="一跳引用旧帖",
        created_at=base_now - timedelta(days=45),
        fetched_at=base_now - timedelta(days=45),
        lang_detected="en",
        quoted_status_id=post_2hop,
    )
    post_recent = Post.objects.create(
        tweet_id="200003",
        native_author_id="1001",
        author=acct,
        text="recent post",
        text_en="recent post",
        text_zh_cn="最近帖子",
        created_at=base_now - timedelta(days=5),
        fetched_at=base_now - timedelta(days=5),
        lang_detected="en",
        quoted_status_id=post_1hop,
    )
    post_old_drop = Post.objects.create(
        tweet_id="200004",
        native_author_id="1001",
        author=acct,
        text="old unreferenced",
        text_en="old unreferenced",
        text_zh_cn="无引用旧帖",
        created_at=base_now - timedelta(days=50),
        fetched_at=base_now - timedelta(days=50),
        lang_detected="en",
    )
    post_event_pinned = Post.objects.create(
        tweet_id="200005",
        native_author_id="1001",
        author=acct,
        text="old event pinned",
        text_en="old event pinned",
        text_zh_cn="事件引用旧帖",
        created_at=base_now - timedelta(days=60),
        fetched_at=base_now - timedelta(days=60),
        lang_detected="en",
    )
    post_dossier_pinned = Post.objects.create(
        tweet_id="200006",
        native_author_id="1001",
        author=acct,
        text="old dossier pinned",
        text_en="old dossier pinned",
        text_zh_cn="档案引用旧帖",
        created_at=base_now - timedelta(days=65),
        fetched_at=base_now - timedelta(days=65),
        lang_detected="en",
    )

    # Nullable post FKs on full-copied catalog tables pointing to an out-of-window dropped post.
    snap = AccountProfileSnapshot.objects.create(
        account=acct,
        profile_hash="a" * 64,
        first_observed_at=base_now - timedelta(days=50),
        last_observed_at=base_now - timedelta(days=50),
        observation_count=1,
        first_source_kind="post",
        first_source_post=post_old_drop,
        present_fields=["handle"],
        recorded_at=base_now - timedelta(days=50),
    )
    bdc = BrandDiscoveryCandidate.objects.create(
        observed_name="New AI Lab",
        aliases=[],
        candidate_handles=[],
        source_identities=[],
        verification_status="pending",
        review_note="",
        candidate_identity="new-ai-lab",
        source_post=post_old_drop,
        first_observed_at=base_now - timedelta(days=50),
        last_observed_at=base_now - timedelta(days=50),
    )

    # Curated CHECK-constrained post FKs (events + event_dossier_sources).
    Event.objects.create(
        brand=brand_a,
        title="Alpha Summit",
        organizer_name="Brand Alpha",
        attendance_mode="in_person",
        start_precision="unknown",
        end_precision="unknown",
        source_status="scheduled",
        source_post=post_event_pinned,
        first_seen_at=base_now - timedelta(days=60),
        last_seen_at=base_now - timedelta(days=60),
        event_identity="alpha-summit-2026",
        review_status="confirmed",
    )
    event_kind, _ = EventKind.objects.get_or_create(code="product_release")
    dossier = EventDossier.objects.create(
        identity_key="d" * 64,
        first_seen_at=base_now - timedelta(days=65),
        last_seen_at=base_now - timedelta(days=65),
        event_kind_reference=event_kind,
    )
    EventDossierSource.objects.create(
        event_dossier=dossier,
        post=post_dossier_pinned,
        linked_at=base_now - timedelta(days=65),
    )

    # Direct & transitive post child tables for BOTH retained and dropped posts.
    PostBrand.objects.create(post=post_recent, brand=brand_a, weight=1.0)
    PostBrand.objects.create(post=post_1hop, brand=brand_a, weight=0.8)
    PostBrand.objects.create(post=post_old_drop, brand=brand_a, weight=0.5)

    AccountPostAppearance.objects.create(post=post_recent, account=acct)
    AccountPostAppearance.objects.create(post=post_old_drop, account=acct)

    art_recent = PostTranslationArtifact.objects.create(
        post=post_recent,
        source_content_fingerprint="f1",
        source_language="en",
        prompt_version="v1",
        model="gemma",
        provider_role="translator",
        state="succeeded",
        attempts=1,
        input_tokens=10,
        output_tokens=10,
        error_code="",
        is_current=True,
        started_at=base_now - timedelta(days=5),
        completed_at=base_now - timedelta(days=5),
    )
    PostTranslationText.objects.create(
        artifact=art_recent, locale="zh-cn", text="最近帖子", is_source=False
    )
    art_old = PostTranslationArtifact.objects.create(
        post=post_old_drop,
        source_content_fingerprint="f2",
        source_language="en",
        prompt_version="v1",
        model="gemma",
        provider_role="translator",
        state="succeeded",
        attempts=1,
        input_tokens=10,
        output_tokens=10,
        error_code="",
        is_current=True,
        started_at=base_now - timedelta(days=50),
        completed_at=base_now - timedelta(days=50),
    )
    PostTranslationText.objects.create(
        artifact=art_old, locale="zh-cn", text="旧帖", is_source=False
    )

    # Classification judgment parent/review chain (CHECK ck_pb_cls_judgment_parent).
    j_primary = PostBrandClassificationJudgment.objects.create(
        post=post_recent,
        brand=brand_a,
        revision_id="rev-1",
        stage="primary",
        canonical_judgment={"sentiment": "positive"},
        contract_version="v1",
        taxonomy_version="v3",
        prompt_version="p1",
        model="deepseek",
        provider_role="classifier",
        input_context_fingerprint="ctx1",
        selector_version="s1",
        validation_state="valid",
    )
    j_final = PostBrandClassificationJudgment.objects.create(
        post=post_recent,
        brand=brand_a,
        revision_id="rev-2",
        stage="final",
        parent_judgment=j_primary,
        canonical_judgment={"sentiment": "positive"},
        contract_version="v1",
        taxonomy_version="v3",
        prompt_version="p1",
        model="deepseek",
        provider_role="classifier",
        input_context_fingerprint="ctx1",
        selector_version="s1",
        validation_state="valid",
    )
    PostBrandClassificationState.objects.create(
        post=post_recent,
        brand=brand_a,
        contract_version="v1",
        taxonomy_version="v3",
        prompt_version="p1",
        model="deepseek",
        source_language="en",
        input_context_fingerprint="ctx1",
        outcome="succeeded",
        classified_at=base_now - timedelta(days=5),
        selected_final_judgment=j_final,
    )
    PostBrandClassificationState.objects.create(
        post=post_old_drop,
        brand=brand_a,
        contract_version="v1",
        taxonomy_version="v3",
        prompt_version="p1",
        model="deepseek",
        source_language="en",
        input_context_fingerprint="ctx2",
        outcome="succeeded",
        classified_at=base_now - timedelta(days=50),
    )

    # Snapshot any migration-seeded archives (e.g., RG4 geolocation source archives)
    # so the archive retention assertion is strict AND test-order independent.
    baseline_archive_ids = {
        str(pk) for pk in CollectionEvidenceArchive.objects.values_list("pk", flat=True)
    }

    # Archives: geo (referenced by NOT NULL PROTECT FK), metric (referenced by metric run),
    # and unreferenced content archive (MUST be dropped!).
    def _archive(label: bytes) -> CollectionEvidenceArchive:
        return CollectionEvidenceArchive.objects.create(
            content_sha256=hashlib.sha256(label).hexdigest(),
            encoding="identity",
            media_type="application/json",
            byte_count=len(label),
            body=label,
            capture_kind="http_response",
        )

    arch_geo = _archive(b'{"geo":"tokyo"}')
    arch_metric = _archive(b'{"metric":"downloads"}')
    arch_content_drop = _archive(b'{"backfill":"huge_unreferenced_blob"}')

    Geolocation.objects.create(
        place_kind=1,
        refreshed_at=base_now - timedelta(days=10),
        source_archive=arch_geo,
    )

    # Metric run (retained) vs Content run (dropped + job pointers cleared!).
    from tests.test_benchmark_download_persistence import configured

    configured()
    from core.models import MetricCollectionContract

    metric_contract = MetricCollectionContract.objects.first()
    assert metric_contract is not None
    metric_job = evidence_job(
        source_id="hf", purpose="metric", contract_id=metric_contract.pk
    )
    metric_run = CollectionRun.objects.create(
        job=metric_job,
        ingestion_key="1" * 64,
        status="success",
        started_at=base_now - timedelta(days=2),
        completed_at=base_now - timedelta(days=2),
        lease_expires_at=base_now - timedelta(days=2),
        source_url="https://huggingface.co/api/models",
        request_count=1,
        selected_count=1,
        success_count=1,
        payload_archive=arch_metric,
    )
    metric_scope = CollectionScopeRun.objects.create(
        run=metric_run,
        scope_key="alpha-models",
        scope_kind="publisher",
        enumeration_complete=True,
        outcome="succeeded",
        raw_count=1,
    )
    metric_attempt = CollectionAttempt.objects.create(
        run=metric_run,
        attempt_key="att-metric-1",
        ordinal=1,
        outcome="succeeded",
        actual_requests=1,
        actual_response_bytes=128,
        actual_items=1,
        unknown_sent_requests=0,
        accounting_complete=True,
        retry_count=0,
    )
    CollectionRequest.objects.create(
        attempt=metric_attempt,
        scope_run=metric_scope,
        ordinal=1,
        receipt_kind="physical",
        transport_outcome="succeeded",
        accounting_complete=True,
    )
    CollectionObservation.objects.create(
        run=metric_run,
        scope_run=metric_scope,
        post=post_recent,
        source_identifier="200003",
        source_subject_kind="post",
        observed_at=base_now - timedelta(days=2),
        observation_key="2" * 64,
        status="ok",
        publication_precision="unknown",
    )

    content_job = evidence_job(source_id="x", purpose="content")
    content_run = CollectionRun.objects.create(
        job=content_job,
        ingestion_key="3" * 64,
        status="running",
        started_at=base_now - timedelta(hours=1),
        lease_expires_at=base_now,
        lease_token=uuid.uuid4(),
        source_url="https://api.twitterapi.io/search",
        request_count=1,
        selected_count=1,
        success_count=1,
    )
    content_scope = CollectionScopeRun.objects.create(
        run=content_run,
        scope_key="backfill-page-1",
        scope_kind="query",
        enumeration_complete=False,
        outcome="running",
        raw_count=10,
    )
    content_attempt = CollectionAttempt.objects.create(
        run=content_run,
        attempt_key="att-content-1",
        ordinal=1,
        outcome="running",
        actual_requests=1,
        actual_response_bytes=4096,
        actual_items=10,
        unknown_sent_requests=0,
        accounting_complete=False,
        retry_count=0,
    )
    CollectionRequest.objects.create(
        attempt=content_attempt,
        scope_run=content_scope,
        ordinal=1,
        receipt_kind="physical",
        transport_outcome="succeeded",
        accounting_complete=True,
        archive=arch_content_drop,
    )
    CollectionObservation.objects.create(
        run=content_run,
        scope_run=content_scope,
        source_identifier="drop-obs",
        source_subject_kind="account",
        observed_at=base_now - timedelta(hours=1),
        observation_key="4" * 64,
        status="ok",
        publication_precision="unknown",
    )
    content_job.active_run = content_run
    content_job.last_attempt = content_run
    content_job.last_attempt_attempt = content_attempt
    content_job.save(update_fields=["active_run", "last_attempt", "last_attempt_attempt"])

    # TrendNarrative: 1 published (kept) + 1 checked transient (scrubbed),
    # each with a subject + localized label so scrub CASCADE parity is proven.
    narrative_pub = TrendNarrative.objects.create(
        source_cycle_id="cyc-pub",
        window_days=1,
        status="published",
        semantic_fingerprint="fp-pub",
        publication_epoch=1,
        is_current=True,
        facts_as_of=base_now - timedelta(hours=2),
        latest_checked_source_cycle_id="",
        narrative_type="leader",
        coverage_state="complete",
        primary_brand_key="brand_alpha",
        primary_brand_name_en="Brand Alpha",
        primary_brand_name_zh_hans="阿尔法",
        secondary_brand_key="",
        secondary_brand_name_en="",
        secondary_brand_name_zh_hans="",
        body_en="Published summary.",
        body_zh_hans="已发布摘要。",
        output_hash="h" * 64,
        prompt_version="v1",
        provider="deepseek",
        provider_host="api.deepseek.com",
        model_name="deepseek-chat",
        call_slot_consumed=True,
        claim_owner="worker-1",
        claim_fence=1,
        claimed_at=base_now - timedelta(hours=2),
        claim_expires_at=base_now - timedelta(hours=1),
        transport_started_at=base_now - timedelta(hours=2),
        transport_completed_at=base_now - timedelta(hours=1, minutes=50),
        generated_at=base_now - timedelta(hours=1, minutes=45),
        published_at=base_now - timedelta(hours=1, minutes=40),
        error_code="",
        input_tokens=100,
        output_tokens=50,
    )
    narrative_chk = TrendNarrative.objects.create(
        source_cycle_id="cyc-chk",
        window_days=7,
        status="checked",
        semantic_fingerprint="fp-chk",
        publication_epoch=1,
        is_current=False,
        facts_as_of=base_now - timedelta(hours=1),
        latest_checked_source_cycle_id="",
        narrative_type="leader",
        coverage_state="complete",
        primary_brand_key="brand_alpha",
        primary_brand_name_en="Brand Alpha",
        primary_brand_name_zh_hans="阿尔法",
        secondary_brand_key="",
        secondary_brand_name_en="",
        secondary_brand_name_zh_hans="",
        body_en="",
        body_zh_hans="",
        output_hash="",
        prompt_version="v1",
        provider="deepseek",
        provider_host="api.deepseek.com",
        model_name="deepseek-chat",
        call_slot_consumed=False,
        claim_owner="",
        claim_fence=0,
        error_code="",
        input_tokens=0,
        output_tokens=0,
    )
    locale_en = Locale.objects.get(code="en")
    locale_zh = Locale.objects.get(code="zh-Hans")
    with transaction.atomic():
        subject_pub = TrendNarrativeSubject.objects.create(
            trend_narrative=narrative_pub,
            position=0,
            support_type="measured_candidate",
            entity_type="brand",
            identity_type="brand",
            brand=brand_a,
            canonical_key_snapshot="brand_alpha",
            candidate_id="cand-pub",
        )
        TrendNarrativeSubjectLabel.objects.create(
            subject=subject_pub,
            locale=locale_en,
            label_snapshot="Brand Alpha",
        )
        TrendNarrativeSubjectLabel.objects.create(
            subject=subject_pub,
            locale=locale_zh,
            label_snapshot="阿尔法",
        )
    with transaction.atomic():
        subject_chk = TrendNarrativeSubject.objects.create(
            trend_narrative=narrative_chk,
            position=0,
            support_type="measured_candidate",
            entity_type="brand",
            identity_type="brand",
            brand=brand_a,
            canonical_key_snapshot="brand_alpha",
            candidate_id="cand-chk",
        )
        TrendNarrativeSubjectLabel.objects.create(
            subject=subject_chk,
            locale=locale_en,
            label_snapshot="Brand Alpha Transient",
        )
        TrendNarrativeSubjectLabel.objects.create(
            subject=subject_chk,
            locale=locale_zh,
            label_snapshot="阿尔法临时",
        )

    # 3. Clone populated Django DB into src_db and apply real render-grants SQL.
    populated_dump = tmp_path / "populated_source.dump"
    _clone_via_pg_dump(
        admin_url,
        source_db=django_db,
        target_db=src_db,
        dump_file=populated_dump,
        settings_dict=settings_dict,
        owner_role=owner_role,
    )

    base_policy = load_policy(POLICY_PATH)
    e2e_policy = replace(
        base_policy,
        source=replace(base_policy.source, database=src_db, role=reader_role),
        target=replace(
            base_policy.target,
            database=tgt_db,
            role=owner_role,
            login_roles=(owner_role,),
        ),
        scrub=replace(
            base_policy.scrub,
            site_domain="staging.pushinweight.test",
            site_name="PushinWeight Staging",
        ),
        lifecycle=replace(
            base_policy.lifecycle,
            shadow_prefix=f"{tgt_db}_s_",
            recovery_prefix=f"{tgt_db}_r_",
            retained_recoveries=1,
        ),
    )

    src_admin_url = _conn_url(settings_dict, dbname=src_db, user=owner_role)
    src_reader_url = _conn_url(settings_dict, dbname=src_db, user=reader_role)

    # Local PG test cluster has no TLS cert; keep prod default untouched and patch only in test.
    orig_libpq_env = refresh_database._libpq_environment
    monkeypatch.setattr(
        refresh_database,
        "_libpq_environment",
        lambda url, *, database=None, require_tls=False: orig_libpq_env(
            url, database=database, require_tls=False
        ),
    )

    clock_ticks = iter(
        [
            base_now,
            base_now + timedelta(seconds=10),
            base_now + timedelta(seconds=20),
            base_now + timedelta(seconds=30),
            base_now + timedelta(seconds=40),
            base_now + timedelta(seconds=50),
            base_now + timedelta(seconds=60),
            base_now + timedelta(seconds=70),
            base_now + timedelta(seconds=80),
            base_now + timedelta(seconds=90),
            base_now + timedelta(seconds=100),
            base_now + timedelta(seconds=110),
            base_now + timedelta(seconds=120),
        ]
    )
    last_tick = base_now

    def _tick() -> datetime:
        nonlocal last_tick
        try:
            last_tick = next(clock_ticks)
        except StopIteration:
            last_tick = last_tick + timedelta(seconds=10)
        return last_tick

    @contextmanager
    def _noop_coord_lock(_url: str, **_kwargs: object):
        yield

    # (cleanup handled by outer try/finally below)
    if True:
        with psycopg.connect(src_admin_url, autocommit=True) as conn:
            conn.execute(
                render_source_reader_grants_sql(
                    e2e_policy, database=src_db, role=reader_role
                )
            )

        # Verify least-privilege reader inspection passes on real PG 18.
        source_inspection = PostgresRuntime._inspect(src_reader_url)
        assert source_inspection.default_transaction_read_only is True
        assert source_inspection.has_write_privileges is False
        assert source_inspection.has_temp_privilege is False

        from scripts.database_lock import acquire_cluster_lock

        @contextmanager
        def _dual_cluster_lock(url: str, *, wait_seconds: int, lock_id: int):
            # In production source and target are separate PG servers; locally they share one server.
            effective_id = lock_id + 1 if reader_role in url else lock_id
            with acquire_cluster_lock(
                url, wait_seconds=wait_seconds, lock_id=effective_id
            ):
                yield

        runtime = PostgresRuntime(
            e2e_policy,
            source_url=src_reader_url,
            target_url=tgt_url,
            now=_tick,
            lock_factory=_dual_cluster_lock,
            harvest_lock_factory=_noop_coord_lock,
            quiescence_guard=lambda: QuiescenceInspection((), 0, 0),
        )
        assert runtime.engine is not None
        runtime.engine.temporary_root = tmp_path / "refresh-artifacts"

        # 4. Preflight -> Refresh -> Verify
        preflight_res = runtime.execute("preflight")
        assert preflight_res["action"] == "preflight"

        refresh_receipt = runtime.execute("refresh")
        assert refresh_receipt["action"] == "refresh"
        assert refresh_receipt["window_days"] == 30
        assert "window_cutoff" in refresh_receipt
        recovery_1 = str(refresh_receipt["recovery_database"])

        verified_receipt = runtime.execute("verify")
        assert verified_receipt == refresh_receipt

        # 5. Assert every AE1 data, FK, CHECK, archive, collection, and sequence invariant!
        with psycopg.connect(tgt_url) as conn:
            # Posts: exactly recent + 1-hop quoted + event-pinned + dossier-pinned.
            retained_tweets = {
                row[0] for row in conn.execute("SELECT tweet_id FROM posts").fetchall()
            }
            assert retained_tweets == {"200002", "200003", "200005", "200006"}

            # 1-hop quoted link preserved; 2-hop quoted link nulled.
            quoted_map = dict(
                conn.execute("SELECT tweet_id, quoted_status_id FROM posts").fetchall()
            )
            assert quoted_map["200003"] == "200002"
            assert quoted_map["200002"] is None

            # Direct & transitive post child tables contain ONLY retained posts.
            pb_posts = {
                row[0] for row in conn.execute("SELECT post_id FROM posts_brands").fetchall()
            }
            assert pb_posts == {"200002", "200003"}
            apa_posts = {
                row[0]
                for row in conn.execute("SELECT tweet_id FROM account_post_appearances").fetchall()
            }
            assert apa_posts == {"200003"}
            trans_texts = [
                row[0]
                for row in conn.execute("SELECT text FROM post_translation_texts").fetchall()
            ]
            assert trans_texts == ["最近帖子"]
            cls_states = {
                row[0]
                for row in conn.execute(
                    "SELECT post_id FROM posts_brands_classification_states"
                ).fetchall()
            }
            assert cls_states == {"200003"}
            assert conn.execute(
                "SELECT count(*) FROM posts_brands_classification_judgments"
            ).fetchone()[0] == 2

            # Full-copied catalog tables preserved, out-of-window nullable post FKs nulled.
            assert conn.execute(
                "SELECT first_source_post_id FROM account_profile_snapshots WHERE id = %s",
                [snap.pk],
            ).fetchone() == (None,)
            assert conn.execute(
                "SELECT source_post_id FROM brand_discovery_candidates WHERE id = %s",
                [bdc.pk],
            ).fetchone() == (None,)

            # Curated events & dossiers retained with intact post links.
            assert conn.execute(
                "SELECT source_post_id FROM events WHERE event_identity = 'alpha-summit-2026'"
            ).fetchone() == ("200005",)
            assert conn.execute(
                "SELECT post_id FROM event_dossier_sources"
            ).fetchone() == ("200006",)

            # Archives: baseline + geo + metric retained, unreferenced content archive dropped.
            archive_ids = {
                str(row[0])
                for row in conn.execute("SELECT id FROM collection_evidence_archives").fetchall()
            }
            assert archive_ids == baseline_archive_ids | {str(arch_geo.pk), str(arch_metric.pk)}
            assert str(arch_content_drop.pk) not in archive_ids

            # Benchmark views match validate_view() strictly after pg_dump -> pg_restore + reinstall.
            from core.migrations._benchmark_serving_v3 import (
                VIEWS as BENCHMARK_VIEWS,
            )
            from core.migrations._benchmark_serving_v3 import (
                validate_view,
            )
            from scripts.staging_refresh.database import PsycopgSnapshotAdapter

            PsycopgSnapshotAdapter(base_policy).reinstall_benchmark_views(
                tgt_url, tgt_db
            )
            with conn.cursor() as cur:
                for view_name in BENCHMARK_VIEWS:
                    validate_view(cur, "public", view_name)

            # Collection runs/observations: only metric retained; content job paused & pointers cleared.
            run_ids = {
                str(row[0])
                for row in conn.execute("SELECT id FROM collection_runs").fetchall()
            }
            assert run_ids == {str(metric_run.pk)}
            job_row = conn.execute(
                "SELECT state, active_run_id, last_attempt_id, last_attempt_attempt_id "
                "FROM collection_jobs WHERE id = %s",
                [str(content_job.pk)],
            ).fetchone()
            assert job_row == ("completed", None, None, None)

            # Excluded / scrubbed tables cleared; published narrative + labels kept.
            assert conn.execute("SELECT count(*) FROM auth_user").fetchone()[0] == 0
            assert conn.execute("SELECT count(*) FROM trend_narratives").fetchone()[0] == 1
            assert (
                conn.execute(
                    "SELECT count(*) FROM trend_narrative_subject_labels"
                ).fetchone()[0]
                == 2
            )

            # Zero unvalidated FKs across the entire database.
            invalid_fks = conn.execute(
                "SELECT conname FROM pg_constraint c "
                "JOIN pg_namespace n ON n.oid = c.connamespace "
                "WHERE n.nspname = 'public' AND c.contype = 'f' AND NOT c.convalidated"
            ).fetchall()
            assert invalid_fks == []

            # Sequence sync proof: inserting a new row into a streamed table succeeds with NO UniqueViolation!
            conn.execute(
                "INSERT INTO posts_brands (post_id, brand_id, weight) "
                "VALUES ('200005', %s, 0.9)",
                [brand_b.nickname],
            )
            conn.rollback()

        # 6. Rollback to recovery_1, then verify rollback state!
        rollback_receipt = runtime.execute("rollback", recovery=recovery_1)
        assert rollback_receipt["action"] == "rollback"
        recovery_2 = str(rollback_receipt["recovery_database"])
        with psycopg.connect(tgt_url) as conn:
            assert conn.execute(
                "SELECT count(*) FROM brands WHERE nickname = 'old_stage_brand'"
            ).fetchone()[0] == 1

        # 7. Run a second refresh (creates recovery_3) and prune oldest recovery_2!
        refresh_2 = runtime.execute("refresh")
        assert refresh_2["action"] == "refresh"
        pruned = runtime.execute("prune", recovery=recovery_2)
        assert pruned == {"action": "prune", "recovery_database": recovery_2}
