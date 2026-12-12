"""Regression net for /admin Pulse Audit table, retired proposal flood, and bounded queries."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import Client, override_settings
from django.test.utils import CaptureQueriesContext

from core.models import (
    Account,
    Brand,
    BrandCompany,
    Company,
    DataSource,
    EventClaimKind,
    EventDossier,
    EventDossierClaim,
    EventDossierIntakeDecision,
    EventDossierSource,
    EventKind,
    MeasurementSubject,
    Post,
    Product,
    ProductType,
    ProductVerificationProposal,
    ReleaseAccessChannel,
    SourceIdentifierNamespace,
    SourceSubjectMapping,
)
from core.pulse_admin_audit import ADMIN_PANEL_REGISTRY, pulse_audit_page
from core.targeted_extraction import _persist_release_proposal

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.requires_postgres]


def _make_owner_client():
    User = get_user_model()
    user, _ = User.objects.get_or_create(
        username="admin-audit-owner",
        defaults={"email": "owner@example.com", "is_staff": True, "is_superuser": True},
    )
    client = Client()
    client.force_login(user)
    return client


def test_persist_release_proposal_is_retired_noop():
    """Verify legacy ProductVerificationProposal writer no longer creates flood rows."""
    brand, _ = Brand.objects.get_or_create(
        nickname="qwen", defaults={"display_name": "Qwen", "accent_color": "#0089f4"}
    )
    ds, _ = DataSource.objects.get_or_create(id="x", defaults={"display_name": "X"})
    acct = Account.objects.create(
        data_source=ds, author_id="999111", handle="qwen_official"
    )
    post = Post.objects.create(
        tweet_id="999111222333",
        created_at=datetime.now(UTC),
        text="We released Qwen4-Max today",
        author=acct,
        author_handle="qwen_official",
    )
    kind, _ = EventKind.objects.get_or_create(
        code="product_release", defaults={"display_name": "Product Release"}
    )
    dossier = EventDossier.objects.create(
        event_kind_reference=kind, identity_key="b" * 64, first_seen_at=datetime.now(UTC)
    )

    before = ProductVerificationProposal.objects.count()
    _persist_release_proposal(post, {"candidate_repo_id": ""}, "Qwen4-Max", brand, None, dossier)
    assert ProductVerificationProposal.objects.count() == before


def test_admin_pulse_audit_table_filters_and_bounded_queries():
    """Verify /admin renders the Pulse Audit table, ignores legacy proposals, and bounds queries."""
    now = datetime.now(UTC)
    brand, _ = Brand.objects.get_or_create(
        nickname="deepseek", defaults={"display_name": "DeepSeek", "accent_color": "#2266ff"}
    )
    company, _ = Company.objects.get_or_create(nickname="deepseek_ai")
    BrandCompany.objects.get_or_create(brand=brand, company=company)
    ds_x = DataSource.objects.get(id="x")
    ds_hf = DataSource.objects.get(id="hf")
    acct = Account.objects.create(
        data_source=ds_x, author_id="777888", handle="deepseek_ai"
    )
    post = Post.objects.create(
        tweet_id="777888999000",
        created_at=now - timedelta(hours=1),
        text="DeepSeek V4.1 Flash is live",
        author=acct,
        author_handle="deepseek_ai",
    )
    pt = ProductType.objects.first() or ProductType.objects.create(code="model-llm", display_name="LLM")
    product = Product.objects.create(
        brand=brand,
        display_name="DeepSeek V4.1 Flash",
        product_type=pt,
    )
    subject = MeasurementSubject.objects.create(subject_kind="product", product=product)
    ns = SourceIdentifierNamespace.objects.first() or SourceIdentifierNamespace.objects.create(
        data_source=ds_hf, subject_kind="model", code="hf_repo_id"
    )
    SourceSubjectMapping.objects.create(
        purpose="catalog",
        source=ds_hf,
        source_subject_kind="model",
        identifier_scope=ns,
        external_identifier="deepseek-ai/DeepSeek-V4.1-Flash",
        normalized_identifier="deepseek-ai/deepseek-v4.1-flash",
        subject=subject,
        mapping_hash="f" * 64,
        evidence_url="https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash",
        reviewed_by="test",
    )

    # Seed legacy ProductVerificationProposal rows to prove /admin NEVER queries them.
    for i in range(5):
        ProductVerificationProposal.objects.create(
            proposal_key=f"legacy-flood-{i}",
            source_post=post,
            proposed_brand=brand,
            account=acct,
            account_handle_snapshot="deepseek_ai",
            observed_name=f"Legacy Flood Model {i}",
            review_status="pending",
            hf_outcome="deferred",
        )

    release_kind, _ = EventKind.objects.get_or_create(
        code="product_release", defaults={"display_name": "Product Release"}
    )
    claim_release, _ = EventClaimKind.objects.get_or_create(
        code="source_stated_release", defaults={"display_name": "Source Stated Release"}
    )
    claim_context, _ = EventClaimKind.objects.get_or_create(
        code="release_context", defaults={"display_name": "Release Context"}
    )
    access_api, _ = ReleaseAccessChannel.objects.get_or_create(
        code="api", defaults={"display_name": "API"}
    )

    # Dossier 1: healthy, chartable, with product + supported date + HF provider
    d_good = EventDossier.objects.create(
        event_kind_reference=release_kind,
        identity_key="c" * 64,
        first_seen_at=now - timedelta(hours=1),
    )
    s_good = EventDossierSource.objects.create(event_dossier=d_good, post=post, linked_at=now)
    EventDossierClaim.objects.create(
        event_dossier_source=s_good,
        claim_kind_reference=claim_release,
        extraction_version="test-v1",
        scope_key="pulse-name-v1:good",
        assertion_text="DeepSeek V4.1 Flash",
        reported_product=product,
        reported_brand=brand,
        effective_precision="day",
        effective_date=date(2026, 12, 11),
        release_access_channel_reference=access_api,
        source_excerpt="Fast reasoning model with open weights.",
        claim_hash="1" * 64,
        source_hash="a" * 64,
    )
    EventDossierClaim.objects.create(
        event_dossier_source=s_good,
        claim_kind_reference=claim_context,
        extraction_version="test-v1",
        scope_key="pulse-novelty-v1:good",
        assertion_text="new_release",
        source_excerpt="DeepSeek V4.1 Flash is live",
        claim_hash="2" * 64,
        source_hash="b" * 64,
    )

    # Dossier 2: merged/suppressed dossier with missing product/date
    d_sup = EventDossier.objects.create(
        event_kind_reference=release_kind,
        identity_key="d" * 64,
        first_seen_at=now - timedelta(hours=2),
        merged_into=d_good,
    )

    assert len(ADMIN_PANEL_REGISTRY) >= 4
    assert all(spec.row_cap <= 100 for spec in ADMIN_PANEL_REGISTRY)

    client = _make_owner_client()
    with (
        override_settings(
            ALLOWED_HOSTS=["testserver", "localhost", "127.0.0.1"],
            SECURE_SSL_REDIRECT=False,
            OLLIJA_STAGING_MODE=False,
            OWNER_ALLOWED_EMAILS=frozenset({"owner@example.com"}),
            STORAGES={
                "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
                "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
            },
        ),
        CaptureQueriesContext(connection) as ctx,
    ):
        response = client.get("/admin")

    assert response.status_code == 200
    html = response.content.decode("utf-8")
    assert 'data-admin-menu' in html
    assert 'data-admin-section="product-release"' in html
    assert 'data-admin-section="pulse-control"' in html
    assert 'data-admin-section="canary"' in html
    assert 'data-pulse-audit' in html
    assert 'pulse-audit-scroll' in html
    assert 'data-pulse-scroll-top' in html
    assert 'data-pulse-scroll-main' in html
    assert 'data-pulse-scroll-bottom' in html
    assert 'data-pulse-scroll-range' in html
    assert 'data-local-dt' in html
    assert 'text-overflow: ellipsis' in html
    assert 'desc-col { min-width: 220px; max-width: 340px; white-space: normal; }' not in html
    assert 'id="pulse-control"' not in html
    assert 'data-pulse-health-strip' in html
    assert "DeepSeek V4.1 Flash" in html
    assert "deepseek_ai" in html
    assert "Fast reasoning model with open weights." in html
    assert "✓" in html
    assert "HF" in html
    assert "Legacy Flood Model 0" not in html
    for col_header in (
        '<th>Created <span class="muted" data-local-tz-label>(UTC)</span></th>',
        '<th>Post Date <span class="muted" data-local-tz-label>(UTC)</span></th>',
        '<th>Discovered <span class="muted" data-local-tz-label>(UTC)</span></th>',
        "<th>P2 Status / Lag</th>",
        "<th>Supported Date</th>",
        "<th>Date Kind</th>",
        "<th>Date Sync</th>",
        "<th>Card</th>",
        "<th>Dupes (7d)</th>",
        "<th>Product</th>",
        "<th>Repo</th>",
        "<th>Family</th>",
        "<th>Brand</th>",
        "<th>Company</th>",
        "<th>Type</th>",
        "<th>Access</th>",
        "<th>Description</th>",
        "<th>Sources</th>",
        "<th>Novelty</th>",
        "<th>State</th>",
        "<th>Chart</th>",
        "<th>Providers</th>",
        "<th>Live Series / Obs</th>",
        "<th>Flags</th>",
    ):
        assert col_header in html, f"Missing flat column header: {col_header}"
    assert "Dup products:" in html
    assert "P2 unreviewed (48h):" in html
    assert "live ·" in html and "backfill)" in html

    # Verify /admin?section=canary renders live queue health & logs links cleanly.
    with override_settings(
        ALLOWED_HOSTS=["testserver", "localhost", "127.0.0.1"],
        SECURE_SSL_REDIRECT=False,
        OLLIJA_STAGING_MODE=False,
        OWNER_ALLOWED_EMAILS=frozenset({"owner@example.com"}),
        STORAGES={
            "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
            "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
        },
    ):
        canary_resp = client.get("/admin?section=canary")
    assert canary_resp.status_code == 200
    canary_html = canary_resp.content.decode("utf-8")
    assert 'data-admin-canary' in canary_html
    assert "product_verification_proposals" in canary_html
    assert "pulse_dossiers" in canary_html

    # Verify /admin?section=pulse-control renders the dashboard-styled Pulse Control & Diagnostics.
    with override_settings(
        ALLOWED_HOSTS=["testserver", "localhost", "127.0.0.1"],
        SECURE_SSL_REDIRECT=False,
        OLLIJA_STAGING_MODE=False,
        OWNER_ALLOWED_EMAILS=frozenset({"owner@example.com"}),
        STORAGES={
            "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
            "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
        },
    ):
        pc_resp = client.get("/admin?section=pulse-control")
    assert pc_resp.status_code == 200
    pc_html = pc_resp.content.decode("utf-8")
    assert 'data-pulse-control-dashboard' in pc_html
    assert 'data-pulse-control-status=' in pc_html

    # Anti-OOM CI contract: zero queries to product_verification_proposals on /admin,
    # and every SELECT on event_dossiers must be bounded (LIMIT or IN/PK).
    sqls = [q["sql"] for q in ctx.captured_queries]
    assert not any("product_verification_proposals" in sql for sql in sqls), (
        "GET /admin must not query retired product_verification_proposals table"
    )
    for sql in sqls:
        if 'FROM "event_dossiers"' in sql and sql.lstrip().upper().startswith("SELECT"):
            upper = sql.upper()
            assert (
                "LIMIT " in upper
                or "COUNT(" in upper
                or '"event_dossiers"."id" =' in sql
                or '"event_dossiers"."id" IN' in sql
            ), f"Unbounded SELECT on event_dossiers in /admin: {sql}"
    assert len(sqls) <= 40, f"GET /admin ran {len(sqls)} queries (budget <= 40)"

    # Verify server-side filters
    sup_page = pulse_audit_page(filter_key="suppressed")
    assert any(r["id"] == str(d_sup.id) for r in sup_page["rows"])
    assert not any(r["id"] == str(d_good.id) for r in sup_page["rows"])

    missing_page = pulse_audit_page(filter_key="missing")
    assert any(r["id"] == str(d_sup.id) for r in missing_page["rows"])

    search_page = pulse_audit_page(query="V4.1 Flash")
    assert [r["id"] for r in search_page["rows"]] == [str(d_good.id)]
