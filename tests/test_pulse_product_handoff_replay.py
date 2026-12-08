"""Offline replay of public source posts, saved extractor answers and HF captures.

The feed decisions and pretrial catalog are fixture inputs. Both acquisition and
P2 use their Django writers; only the provider HTTP transport is replaced.
"""

import json
import os
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path

import httpx
import pytest
from django.db import transaction
from django.utils import timezone

from core import models
from core.classified_product_releases import (
    TARGETED_RELEASE_REVISION,
    persist_release_only,
    read_publication_findings,
    targeted_release_findings,
)
from core.collection_identity import dedicated_product_mapping
from core.identifier_namespaces import namespace_id
from core.measurement_taxonomy import product_measurement_subject
from core.official_company_accounts import build_evidence
from core.product_release_acquisition import (
    execute_hf_name_search,
    queue_hf_name_search,
)
from core.product_release_detection_queue import drain_posts, enqueue_posts
from core.product_release_findings import SCHEMA, finding_identity
from core.publisher_accounts import register_publisher
from core.targeted_extraction import persist_pulse_release_projections
from monitor.cycle import _classification_tracked_brand_catalog
from tests.product_factory import product_type_fields
from tests.test_geolocation_access import serving_login  # noqa: F401 -- restricted reader fixture
from x_monitor.attribution import _tracked_brand_catalog

pytestmark = [pytest.mark.requires_postgres, pytest.mark.django_db(transaction=True)]
FIXTURES = Path(__file__).parent / "fixtures"
DATA = json.loads((FIXTURES / "pulse-product-handoff.json").read_text())
ANNOUNCEMENT = "2120425542688379314"
WEIGHTS = "2125095837063958845"
REPORTER = "2118424941251235931"
# The fixture report is dated; launches created around it must stay relative to
# that date, not to the wall clock, or the "later report" stops being later.
REPORTED_AT = datetime.fromisoformat(DATA["sources"][REPORTER]["post"]["created_at"])
PREVIEW = "baidu/ERNIE-5.5-Flash-Preview"
BASE = "baidu/ERNIE-5.5-Flash-Base"
KIMI = "moonshotai/Kimi-K3.1-Pro"


@pytest.fixture
def catalog(settings):
    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = False
    models.DataSource.objects.get_or_create(
        pk="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption"}
    )
    for brand, label in DATA["brands"].items():
        models.Brand.objects.get_or_create(pk=brand, defaults={"display_name": label})
    for brand, company in DATA["brand_companies"].items():
        models.Company.objects.get_or_create(pk=company)
        models.BrandCompany.objects.get_or_create(brand_id=brand, company_id=company)
    # Preserve the pretrial Kimi crosswalk's foreign keys and identity digest.
    models.Account.objects.create(
        account_key=DATA["kimi_catalog_mapping"]["publisher_account_key"],
        data_source_id="hf",
        identifier_kind="namespace",
        external_identifier="moonshotai",
        handle="moonshotai",
    )
    for kind, native_id, company, role, when, *confirmed in DATA["hf_namespaces"]:
        if kind == "company":
            register_publisher(
                source="hf",
                identifier=native_id,
                company_id=company,
                confirmed=confirmed[0],
            )
    for kind, native_id, brand, role, when, *_ in DATA["hf_namespaces"]:
        if kind == "brand":
            account = models.Account.objects.get(
                data_source_id="hf", normalized_identifier=native_id
            )
            models.BrandAccount.objects.get_or_create(
                account=account, brand_id=brand, role_id=role
            )
    for brand, kind, term in DATA["kimi_catalog_aliases"]:
        if kind == "keyword":
            models.BrandKeyword.objects.get_or_create(brand_id=brand, pattern=term)
        else:
            models.BrandSearchTerm.objects.get_or_create(brand_id=brand, term=term)


@transaction.atomic
def publish(source, *, selected_variants=None):
    # Rebuild the selected release-only publication from the recorded answer.
    # The native author ID is distinct from the application's account foreign key.
    values = dict(source["post"])
    handle = values["author_handle"]
    account, _ = models.Account.objects.get_or_create(
        author_id=values.pop("author_id"),
        defaults={
            "handle": handle,
            "display_name": values.get("author_name"),
            "bio": values.get("author_description"),
        },
    )
    for native, _, role, brand in source["official_links"]:
        assert native == account.author_id
        models.BrandAccount.objects.get_or_create(
            account=account, role_id=role, brand_id=brand
        )
    post = models.Post.objects.create(author=account, **values)
    for brand in source["brand_ids"]:
        models.PostBrand.objects.create(post=post, brand_id=brand)
    run_id = "handoff-" + post.pk
    models.PostEnrichmentState.objects.create(
        post=post,
        classification_status="succeeded",
        claim_run_id=run_id,
        claim_expires_at=timezone.now() + timedelta(minutes=5),
    )
    affiliations = [
        {"brand_id": row[-1], "role": row[-2], "reviewed": True}
        for row in source["official_links"]
    ]
    profile = build_evidence(account, [], include_release_display_name=True)
    tracked = _tracked_brand_catalog(
        [], [{"tracked_brand_catalog": _classification_tracked_brand_catalog()}]
    )
    tweet = {
        "tweet_id": post.pk,
        "text": post.text,
        "author_handle": handle,
        "brand_ids": source["brand_ids"],
        "_classification_catalog_revision": tracked["revision"],
        "tracked_brand_catalog": tracked["brands"],
        "affiliations": affiliations,
        "author_profile_evidence": {
            key: profile[key]
            for key in ("handle", "display_name", "sources", "domains")
        },
    }
    findings = targeted_release_findings(
        post=post, tweet=tweet, records=source["release_receipt"]["release_records"]
    )
    # Targeted receipts have no separate variant field. Replay it as part of
    # the selected finding, using the same identity as the normal writer.
    for finding in findings:
        if selected_variants and finding["observed_name"] in selected_variants:
            finding["variant"] = selected_variants[finding["observed_name"]]
            finding["finding_key"] = finding_identity(
                {"kind": "post", "id": post.pk}, observed_name=finding["observed_name"],
                version=finding["version"], variant=finding["variant"], assertions=finding["assertions"],
            )
    assert persist_release_only(
        post_id=post.pk,
        tweet=tweet,
        model="saved-answer",
        result={
            "valid": False,
            "release_only": True,
            "release_findings_version": SCHEMA,
            "release_findings": findings,
        },
        targeted=True,
        run_id=run_id,
    )
    persist_pulse_release_projections(
        post, findings, TARGETED_RELEASE_REVISION, reconcile=True
    )
    return post


def resolve_post(post_id):
    enqueue_posts([post_id])
    result = drain_posts(post_ids=[post_id], classified_only=True)
    assert result["processed"] == 1 and result["failed"] == 0, result


def acquire(post_id, repo, *, parents=False, repeat=False):
    [anchor] = read_publication_findings(post_id)
    assert anchor["finding"]["candidate_repo_id"] == repo
    job = queue_hf_name_search(anchor["anchor_claim_id"], exact_only=True)
    assert job.targets.get().native_identifier == repo

    def respond(request):
        assert request.url.host == "huggingface.co"
        target = request.url.path.removeprefix("/api/models/")
        assert target in ({PREVIEW, BASE} if parents else {repo})
        return archive_response(target)

    roles = [("expanded_model", PREVIEW), ("lineage_model", BASE)] if parents else []
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        for role, target in [("exact_model", repo), *roles]:
            if role != "exact_model":
                job = models.CollectionJob.objects.get(
                    targets__target_role=role,
                    targets__native_identifier=target,
                )
            result = execute_hf_name_search(job.pk, client=client)
            assert result["outcome"] == "found", result
            assert result["physical_requests"] == (0 if repeat else 1), result


def archive_response(repo):
    """Replay complete archived bytes when supplied, otherwise the portable projection."""
    archive_dir = os.environ.get("PULSE_TEST_HF_ARCHIVE_DIR")
    if archive_dir:
        path = Path(archive_dir) / (repo.replace("/", "--") + ".json")
        body = path.read_bytes()
        assert sha256(body).hexdigest() == DATA["hf"][repo]["sha256"], path
        return httpx.Response(200, content=body, headers={"Content-Type": "application/json"})
    return httpx.Response(200, json=DATA["hf"][repo]["body"])


def assert_catalog_mappings(expected):
    mappings = models.SourceSubjectMapping.objects.filter(
        source_id="hf",
        purpose="catalog",
        identifier_scope__code="model",
        source_subject_kind="repository",
    ).select_related("publisher_account", "subject__product")
    assert len(mappings) == len(expected)
    for mapping in mappings:
        assert dedicated_product_mapping(mapping)
        assert mapping.subject.product.pk == expected[mapping.external_identifier]
        assert (
            mapping.publisher_account.normalized_identifier
            == mapping.external_identifier.split("/")[0].casefold()
        )


def rows():
    """Save each PK, including the actual Product and its consumer links."""
    return {
        "products": list(
            models.Product.objects.order_by("pk").values_list(
                "pk", "repo_id", "brand_id"
            )
        ),
        "post_edges": list(
            models.PostBrandProduct.objects.order_by(
                "post_id", "brand_id", "product_id"
            ).values_list("post_id", "brand_id", "product_id")
        ),
        "observations": list(
            models.CollectionObservation.objects.order_by("pk").values_list(
                "pk", "source_identifier", "product_id", "projection_kind"
            )
        ),
        "subjects": list(
            models.MeasurementSubject.objects.order_by("pk").values_list(
                "pk", "product_id"
            )
        ),
        "mappings": list(
            models.SourceSubjectMapping.objects.order_by("pk").values_list(
                "pk", "external_identifier", "subject__product__pk"
            )
        ),
    }


@pytest.mark.parametrize(
    "native_first", [False, True], ids=["announcement-first", "repository-first"]
)
def test_ernie_preview_and_base_remain_two_products(
    catalog, native_first, record_property
):
    if not native_first:
        publish(DATA["sources"][ANNOUNCEMENT])
        resolve_post(ANNOUNCEMENT)
        first = dict(
            models.PostBrandProduct.objects.filter(post_id=ANNOUNCEMENT).values_list(
                "observed_name", "product_id"
            )
        )
        assert len(first) == 2, first
    publish(DATA["sources"][WEIGHTS])
    if not native_first:
        resolve_post(WEIGHTS)
    acquire(WEIGHTS, PREVIEW, parents=True)
    if native_first:
        first = {
            p.repo_id.split("/")[1].replace("-", " "): p.pk
            for p in models.Product.objects.filter(repo_id__in=[PREVIEW, BASE])
        }
        assert len(first) == 2, first
        resolve_post(WEIGHTS)
        publish(DATA["sources"][ANNOUNCEMENT])
        resolve_post(ANNOUNCEMENT)
    before = rows()
    record_property("first_handoff", str(before))
    for post_id in (ANNOUNCEMENT, WEIGHTS):
        resolve_post(post_id)
    acquire(WEIGHTS, PREVIEW, parents=True, repeat=True)
    assert rows() == before
    native = dict(models.Product.objects.values_list("repo_id", "pk"))
    assert set(native) == {PREVIEW, BASE} and len(before["products"]) == 2, before
    assert first == {
        "ERNIE 5.5 Flash Preview": native[PREVIEW],
        "ERNIE 5.5 Flash Base": native[BASE],
    }, before
    assert_catalog_mappings(native)
    assert set(before["post_edges"]) == {
        (ANNOUNCEMENT, "ernie", native[PREVIEW]),
        (ANNOUNCEMENT, "ernie", native[BASE]),
        (WEIGHTS, "ernie", native[PREVIEW]),
    }, before
    assert {
        (repo, product_id)
        for _, repo, product_id, kind in before["observations"]
        if kind in ("hf-release-exact-v1", "hf-release-parent-v1")
    } == {(PREVIEW, native[PREVIEW]), (BASE, native[BASE])}


@pytest.mark.parametrize(
    "native_first", [False, True], ids=["announcement-first", "weights-first"]
)
@pytest.mark.parametrize("delivery_after_preface", [False, True], ids=["opening-line", "after-preface"])
def test_ernie_weights_keep_original_launch_and_separate_availability(catalog, native_first, delivery_after_preface):
    from datetime import date

    from core.pulse_readers import _dates
    from core.release_chart_handoff import resolve_release

    def event(row):
        claim = models.EventDossierClaim.objects.get(pk=row["anchor_claim_id"])
        return claim.event_dossier_source.event_dossier_id

    def publish_original():
        publish(DATA["sources"][ANNOUNCEMENT])
        return event(next(
            row for row in read_publication_findings(ANNOUNCEMENT)
            if row["finding"]["observed_name"] == "ERNIE 5.5 Flash Preview"
        ))

    if not native_first:
        original_id = publish_original()
        resolve_post(ANNOUNCEMENT)
    from copy import deepcopy

    weight_source = deepcopy(DATA["sources"][WEIGHTS])
    if delivery_after_preface:
        weight_source["post"]["text"] = "A note for local developers.\n" + weight_source["post"]["text"]
    weights = publish(weight_source)
    resolve_post(WEIGHTS)
    acquire(WEIGHTS, PREVIEW, parents=True)
    if native_first:
        with pytest.raises(ValueError, match="no unique qualified P2 product and milestone"):
            resolve_release(event(read_publication_findings(WEIGHTS)[0]))
        original_id = publish_original()
        resolve_post(ANNOUNCEMENT)

    update, = read_publication_findings(WEIGHTS)
    announcement = next(
        row for row in read_publication_findings(ANNOUNCEMENT)
        if row["finding"]["observed_name"] == "ERNIE 5.5 Flash Preview"
    )

    launch_event = event(announcement)
    assert launch_event == original_id
    assert event(update) == launch_event
    assert update["finding"]["novelty"] == "availability_update"
    assert announcement["finding"]["novelty"] == "new_release"
    launch = resolve_release(launch_event)
    assert launch.date == date(2026, 11, 11)
    assert launch.effective_at.isoformat() == DATA["sources"][ANNOUNCEMENT]["post"]["created_at"]
    assert launch.milestone_kind == "announcement"
    dates = _dates([launch_event], timezone.now())[launch_event]
    delivered = [row for row in dates if row["kind"] == "availability" and row["access_channel"] == "weights"]
    assert [row["value"] for row in delivered] == [weights.created_at], dates
    assert models.EventDossierSource.objects.get(pk=delivered[0]["source_id"]).post_id == WEIGHTS

    base = next(
        row for row in read_publication_findings(ANNOUNCEMENT)
        if row["finding"]["observed_name"] == "ERNIE 5.5 Flash Base"
    )
    assert event(base) != launch_event
    with pytest.raises(ValueError, match="no qualified day or instant"):
        resolve_release(event(base))

    resolve_post(ANNOUNCEMENT)
    resolve_post(WEIGHTS)
    acquire(WEIGHTS, PREVIEW, parents=True, repeat=True)
    assert event(read_publication_findings(WEIGHTS)[0]) == launch_event
    assert _dates([launch_event], timezone.now())[launch_event] == dates


def publish_ernie_update_group(*, omit_update_version, update_variant=None):
    from copy import deepcopy
    from datetime import datetime

    from core.product_release_pipeline import canonical_dossier

    first_source = deepcopy(DATA["sources"][WEIGHTS])
    if omit_update_version:
        first_source["release_receipt"]["release_records"][0]["version"] = None
    variants = {"ERNIE 5.5 Flash Preview": update_variant} if update_variant else None
    first = publish(first_source, selected_variants=variants)
    first_id = read_publication_findings(first.pk)[0]["dossier_id"]
    resolve_post(first.pk)
    acquire(first.pk, PREVIEW)
    second_source = deepcopy(first_source)
    second_pk = "2125095837063958846"
    second_source["post"].update(
        tweet_id=second_pk,
        tweet_url=first.tweet_url.replace(first.pk, second_pk),
        created_at=(datetime.fromisoformat(first_source["post"]["created_at"]) + timedelta(days=1)).isoformat(),
    )
    second = publish(second_source, selected_variants=variants)
    second_id = read_publication_findings(second.pk)[0]["dossier_id"]
    resolve_post(second.pk)

    consolidated = canonical_dossier(first_id)
    assert canonical_dossier(second_id).pk == consolidated.pk
    assert set(consolidated.sources.filter(post_id__isnull=False).values_list("post_id", flat=True)) == {
        first.pk, second.pk,
    }

    return first_source, second_source, first, second, first_id, second_id, consolidated


@pytest.mark.parametrize("scenario", [
    "exact-version", "omitted-version", "embedded-version", "shared-variant", "reviewed",
    "over-budget", "ambiguous-version", "conflicting-variant",
])
def test_ernie_original_replaces_consolidated_updates(catalog, monkeypatch, request, scenario):
    from copy import deepcopy
    from datetime import date
    from unittest.mock import patch

    from django.db import connections

    from core.product_release_pipeline import canonical_dossier
    from core.pulse_readers import _dates
    from core.release_chart_handoff import resolve_pulse_chart_release

    first_source, second_source, first, second, first_id, second_id, consolidated = publish_ernie_update_group(
        omit_update_version=scenario in {"omitted-version", "embedded-version", "shared-variant", "conflicting-variant"},
        update_variant="Preview" if scenario in {"shared-variant", "conflicting-variant"} else None,
    )

    if scenario == "reviewed":
        from tests.test_event_dossiers import review

        review(consolidated, models.EventDossierClaim.objects.filter(event_dossier_source__event_dossier=consolidated).first())
    if scenario == "over-budget":
        from core import product_identity

        claim_limit = models.EventDossierClaim.objects.filter(event_dossier_source__event_dossier=consolidated).count() - 1
        reconcile = product_identity.reconcile_product_release_events

        def bounded(**kwargs):
            return reconcile(**{**kwargs, "claim_limit": claim_limit})

        monkeypatch.setattr(product_identity, "reconcile_product_release_events", bounded)

    announcement_source = deepcopy(DATA["sources"][ANNOUNCEMENT])
    preview = next(
        row for row in announcement_source["release_receipt"]["release_records"]
        if row["model_name"] == "ERNIE 5.5 Flash Preview"
    )
    launch_variant = None
    if scenario == "ambiguous-version":
        preview["version"] = "5.5 Flash"
    elif scenario == "embedded-version":
        preview["version"] = "5"
    elif scenario in {"shared-variant", "conflicting-variant"}:
        launch_variant = "Preview" if scenario == "shared-variant" else "Flash"
    launch_post = publish(
        announcement_source, selected_variants={preview["model_name"]: launch_variant} if launch_variant else None,
    )
    original_id = next(
        row["dossier_id"] for row in read_publication_findings(launch_post.pk)
        if row["finding"]["observed_name"] == "ERNIE 5.5 Flash Preview"
    )
    resolve_post(launch_post.pk)

    original = canonical_dossier(original_id)
    assert str(original.pk) == original_id
    product = models.Product.objects.get(repo_id=PREVIEW)
    if scenario in {"reviewed", "over-budget", "ambiguous-version", "conflicting-variant"}:
        assert canonical_dossier(first_id).pk == canonical_dossier(second_id).pk == consolidated.pk
        assert original.pk != consolidated.pk
        if scenario in {"ambiguous-version", "conflicting-variant"}:
            assert models.EventDossierClaim.objects.filter(
                event_dossier_source__event_dossier=original,
                scope_key__startswith="pulse-event-member-v1:", reported_product=product,
            ).exists()
        return

    assert canonical_dossier(first_id).pk == canonical_dossier(second_id).pk == original.pk
    serving, *_ = request.getfixturevalue("serving_login")
    assert not serving.execute(
        "SELECT has_column_privilege(current_user, 'collection_evidence_archives', 'body', 'SELECT')"
    ).fetchone()[0]
    with patch.object(connections["default"], "connection", serving):
        release = resolve_pulse_chart_release(first_id)
        assert release.dossier_id == original.pk
        assert release.effective_at.isoformat() == announcement_source["post"]["created_at"]
        assert release.product_key == product.product_key
        assert release.update_date == date(2026, 11, 25)
        dates = _dates([original.pk], timezone.now())[original.pk]
        weights_dates = {
            models.EventDossierSource.objects.get(pk=row["source_id"]).post_id: row["value"]
            for row in dates if row["kind"] == "availability" and row["access_channel"] == "weights"
        }
    assert weights_dates == {
        first.pk: first_source["post"]["created_at"],
        second.pk: second_source["post"]["created_at"],
    }
    assert models.PostBrandProduct.objects.filter(
        post_id__in=(first.pk, second.pk), product_id=product.pk,
    ).count() == 2

    if scenario == "shared-variant":
        proof = models.EventDossierClaim.objects.filter(
            event_dossier_source__event_dossier=original, extraction_version="pulse-event-compatibility-v1",
        )
        proof_id = proof.get().pk
        resolve_post(launch_post.pk)
        assert proof.get().pk == proof_id


@pytest.mark.parametrize("scenario", [
    "exact-version", "omitted-version", "undated-original", "unknown-launch", "two-reviewed",
])
def test_reviewed_ernie_original_absorbs_only_proved_update_group(catalog, scenario):
    from core.event_dossiers import ClaimDecision, ProductReleaseInput, add_claim
    from core.product_release_pipeline import canonical_dossier
    from core.release_chart_handoff import resolve_pulse_chart_release, resolve_release
    from tests.test_event_dossiers import review

    launch_post = publish(DATA["sources"][ANNOUNCEMENT])
    resolve_post(launch_post.pk)
    selected = next(
        row for row in read_publication_findings(launch_post.pk)
        if row["finding"]["observed_name"] == "ERNIE 5.5 Flash Preview"
    )
    original = models.EventDossier.objects.get(pk=selected["dossier_id"])
    original_anchor = models.EventDossierClaim.objects.get(pk=selected["anchor_claim_id"])
    milestone = models.EventDossierClaim.objects.get(
        pk=resolve_release(original.pk).claim_id,
    )
    provisional = review(original, original_anchor)
    _, _, first, second, first_id, second_id, consolidated = publish_ernie_update_group(
        omit_update_version=scenario == "omitted-version",
    )
    assert consolidated.pk != original.pk
    product = models.Product.objects.get(repo_id=PREVIEW)
    detail = ProductReleaseInput(
        observed_name=selected["finding"]["observed_name"],
        version_label=selected["finding"]["version"],
        product_key=product.product_key,
        disclosure_state="announced",
    )
    if scenario == "unknown-launch":
        context = add_claim(
            original_anchor.event_dossier_source_id, claim_kind="release_context",
            scope_key="product-context", source_excerpt=original_anchor.source_excerpt,
            assertion_text=detail.observed_name, extraction_version="test-v1",
            reported_product_id=product.pk,
        )
        accepted = [ClaimDecision(context.pk, "accepted", "Product identity only")]
    else:
        accepted = [ClaimDecision(original_anchor.pk, "accepted", "Original publisher announcement")]
        if scenario != "undated-original":
            accepted.append(ClaimDecision(milestone.pk, "accepted", "Original publisher launch date"))
    confirmed = review(
        original, original_anchor, expected_current_review_id=provisional.pk, review_state="confirmed",
        product_release=detail, claims=accepted,
    )
    if scenario == "two-reviewed":
        group_anchor = models.EventDossierClaim.objects.get(pk=read_publication_findings(second.pk)[0]["anchor_claim_id"])
        review(consolidated, group_anchor, review_state="confirmed", product_release=detail)

    resolve_post(second.pk)

    original.refresh_from_db()
    assert original.merged_into_id is None
    assert original.current_review_id == confirmed.pk
    if scenario in {"unknown-launch", "two-reviewed"}:
        assert canonical_dossier(first_id).pk == canonical_dossier(second_id).pk == consolidated.pk
        return

    assert canonical_dossier(first_id).pk == canonical_dossier(second_id).pk == original.pk
    assert set(original.sources.filter(post_id__isnull=False).values_list("post_id", flat=True)) == {
        launch_post.pk, first.pk, second.pk,
    }
    release = resolve_pulse_chart_release(second_id)
    assert release.dossier_id == original.pk
    assert release.review_id == confirmed.pk
    assert release.product_key == product.product_key
    if scenario == "undated-original":
        assert release.date is None
        assert release.effective_at is None
    else:
        assert release.effective_at == milestone.effective_at
    assert release.update_date.isoformat() == "2026-11-25"


def _launch_member(dossier, post, product):
    from core.event_dossiers import add_claim, attach_source

    source = attach_source(dossier.pk, post_id=post.pk)
    add_claim(
        source.pk,
        claim_kind="release_context",
        scope_key="pulse-event-member-v1:" + "a" * 64 + ":" + "b" * 64,
        assertion_text=product.display_name,
        source_excerpt=post.text[:120],
        extraction_version="pulse-event-identity-v1",
        source_locator=post.tweet_url,
        reported_product_id=product.pk,
    )


def test_launch_absorbs_one_update_when_merge_limit_is_one(catalog):
    from copy import deepcopy
    from datetime import datetime

    from core.product_identity import reconcile_product_release_events, resolve_saved_release_finding
    from core.product_release_pipeline import canonical_dossier

    def weight_copy(tweet_id, day):
        source = deepcopy(DATA["sources"][WEIGHTS])
        created = datetime.fromisoformat(source["post"]["created_at"])
        source["post"].update(
            tweet_id=tweet_id,
            tweet_url=source["post"]["tweet_url"].replace(WEIGHTS, tweet_id),
            created_at=(created + timedelta(days=day)).isoformat(),
        )
        return publish(source)

    announcement = publish(DATA["sources"][ANNOUNCEMENT])
    preview = next(
        row for row in read_publication_findings(announcement.pk)
        if row["finding"]["observed_name"] == "ERNIE 5.5 Flash Preview"
    )
    resolved = resolve_saved_release_finding(claim_id=preview["anchor_claim_id"])
    assert resolved["status"] != "unresolved", resolved
    product = models.Product.objects.get(display_name="ERNIE 5.5 Flash Preview")
    for tweet_id, day in (("2125095837063958901", 1), ("2125095837063958902", 2)):
        post = weight_copy(tweet_id, day)
        row = next(
            item for item in read_publication_findings(post.pk)
            if item["finding"]["observed_name"] == "ERNIE 5.5 Flash Preview"
        )
        dossier = canonical_dossier(row["dossier_id"])
        _launch_member(dossier, post, product)
    result = reconcile_product_release_events(
        claim_id=preview["anchor_claim_id"], candidate_limit=5, claim_limit=50,
        max_merges=1, max_seconds=5,
    )
    assert result["more_remaining"] is True, result
    assert len(result["merged_ids"]) == 1, result
    launch = canonical_dossier(result["dossier_id"])
    assert models.EventDossier.objects.filter(merged_into_id=launch.pk).count() == 1


def test_later_ernie_preview_reuses_original_product_and_dossier(catalog):
    from core.product_release_pipeline import canonical_dossier

    publish(DATA["sources"][ANNOUNCEMENT])
    resolve_post(ANNOUNCEMENT)
    publish(DATA["sources"][WEIGHTS])
    resolve_post(WEIGHTS)

    def selected(post_id, name):
        row = next(
            item for item in read_publication_findings(post_id)
            if item["finding"]["observed_name"] == name
        )
        claim = models.EventDossierClaim.objects.get(pk=row["anchor_claim_id"])
        dossier = canonical_dossier(claim.event_dossier_source.event_dossier_id)
        product_ids = set(models.EventDossierClaim.objects.filter(
            event_dossier_source__event_dossier=dossier,
            reported_product_id__isnull=False,
        ).values_list("reported_product_id", flat=True))
        return dossier, product_ids

    preview, preview_products = selected(ANNOUNCEMENT, "ERNIE 5.5 Flash Preview")
    later, later_products = selected(WEIGHTS, "ERNIE 5.5 Flash Preview")
    base, base_products = selected(ANNOUNCEMENT, "ERNIE 5.5 Flash Base")
    assert later.pk == preview.pk
    assert later_products == preview_products
    assert preview_products
    assert base.pk != preview.pk
    assert base_products
    assert not base_products & preview_products
    names = {
        str(pk): {"repo": repo, "name": display}
        for pk, repo, display in models.Product.objects.filter(
            pk__in=preview_products | base_products,
        ).values_list("pk", "repo_id", "display_name")
    }
    print("GOAL2_IDENTITY " + json.dumps({
        "case": "ernie",
        "preview_dossier": str(preview.pk),
        "later_dossier": str(later.pk),
        "base_dossier": str(base.pk),
        "preview_product_ids": sorted(preview_products),
        "later_product_ids": sorted(later_products),
        "base_product_ids": sorted(base_products),
        "products": names,
        "same_preview_product": later_products == preview_products,
        "base_is_different_product": not bool(base_products & preview_products),
    }))


def test_kimi_later_report_reuses_original_launch_dossier(catalog):
    from core.event_dossiers import identity_key
    from core.product_release_pipeline import canonical_dossier

    pk, name, repo, brand, key = DATA["kimi_before"]
    publisher = models.Account.objects.get(data_source_id="hf", normalized_identifier="moonshotai")
    product = models.Product.objects.create(
        pk=pk, product_key=key, display_name=name, repo_id=repo, brand_id=brand,
        publisher_account=publisher, **product_type_fields(models.Product, "model-llm"),
    )
    original_post = models.Post.objects.create(
        tweet_id="2110000000000000001",
        text="Moonshot announces Kimi K3.1 Pro.",
        author=models.Account.objects.create(author_id="9001", handle="moonshotai_x"),
        lang="en",
        created_at=REPORTED_AT - timedelta(days=2),
        tweet_url="https://x.com/moonshotai_x/status/2110000000000000001",
    )
    original = models.EventDossier.objects.create(
        id=DATA["kimi_original_dossier"],
        event_kind_reference=models.EventKind.objects.get(code="product_release"),
        identity_key=identity_key("kimi-original", DATA["kimi_original_dossier"]),
        first_seen_at=original_post.created_at,
        last_seen_at=original_post.created_at,
    )
    _launch_member(original, original_post, product)
    publish(DATA["sources"][REPORTER])
    resolve_post(REPORTER)
    finding = read_publication_findings(REPORTER)[0]
    claim = models.EventDossierClaim.objects.get(pk=finding["anchor_claim_id"])
    stored_dossier = str(canonical_dossier(claim.event_dossier_source.event_dossier_id).pk)
    assert stored_dossier == DATA["kimi_original_dossier"]
    assert models.EventDossierClaim.objects.filter(
        event_dossier_source__event_dossier_id=DATA["kimi_original_dossier"],
        event_dossier_source__post_id=REPORTER,
    ).exists()
    assert models.EventDossierClaim.objects.filter(
        event_dossier_source__event_dossier_id=DATA["kimi_original_dossier"],
        reported_product_id=2425,
    ).exists()
    print("GOAL2_IDENTITY " + json.dumps({
        "case": "kimi",
        "product_id": 2425,
        "launch_dossier": stored_dossier,
        "later_post": REPORTER,
    }))


def test_second_launch_dossier_is_a_stop(catalog):
    from core.event_dossiers import create_dossier

    pk, name, repo, brand, key = DATA["kimi_before"]
    publisher = models.Account.objects.get(data_source_id="hf", normalized_identifier="moonshotai")
    product = models.Product.objects.create(
        pk=pk, product_key=key, display_name=name, repo_id=repo, brand_id=brand,
        publisher_account=publisher, **product_type_fields(models.Product, "model-llm"),
    )
    author = models.Account.objects.create(author_id="9002", handle="moonshot_archive")
    first = models.Post.objects.create(
        tweet_id="2110000000000000002", text="First Kimi K3.1 Pro launch.", author=author,
        lang="en", created_at=REPORTED_AT - timedelta(days=12),
        tweet_url="https://x.com/moonshot_archive/status/2110000000000000002",
    )
    second = models.Post.objects.create(
        tweet_id="2110000000000000003", text="Second Kimi K3.1 Pro launch.", author=author,
        lang="en", created_at=REPORTED_AT - timedelta(days=2),
        tweet_url="https://x.com/moonshot_archive/status/2110000000000000003",
    )
    launch_ids = set()
    for index, post in enumerate((first, second)):
        from core.event_dossiers import identity_key
        dossier = create_dossier(
            event_kind="product_release",
            identity_key=identity_key("kimi-split-launch", str(index)),
        )
        _launch_member(dossier, post, product)
        launch_ids.add(dossier.pk)
    publish(DATA["sources"][REPORTER])
    resolve_post(REPORTER)
    finding = read_publication_findings(REPORTER)[0]
    claim = models.EventDossierClaim.objects.get(pk=finding["anchor_claim_id"])
    from core.product_release_pipeline import canonical_dossier
    current = canonical_dossier(claim.event_dossier_source.event_dossier_id)
    assert current.pk not in launch_ids
    assert current.merged_into_id is None
    assert models.EventDossier.objects.filter(merged_into__isnull=False).count() == 0


def test_chatr_derivative_stays_distinct_from_upstream_qwen(catalog):
    from core.event_dossiers import create_dossier, identity_key
    from core.product_release_pipeline import canonical_dossier

    saved = json.loads((FIXTURES.parent / "golden" / "pulse_loop3_saved_releases.json").read_text())["chatr"]
    models.Brand.objects.get_or_create(pk="qwen", defaults={"display_name": "Qwen"})
    qwen = models.Product.objects.create(
        display_name="Qwen Image", repo_id="Qwen/Qwen-Image", brand_id="qwen",
        **product_type_fields(models.Product, "model-llm"),
    )
    author = models.Account.objects.create(author_id="9003", handle="qwen_archive")
    launch = models.Post.objects.create(
        tweet_id="2110000000000000004", text="Qwen Image is available.", author=author,
        lang="en", created_at=timezone.now() - timedelta(days=10),
        tweet_url="https://x.com/qwen_archive/status/2110000000000000004",
    )
    dossier = create_dossier(
        event_kind="product_release", identity_key=identity_key("qwen-image", "launch"),
    )
    _launch_member(dossier, launch, qwen)
    post = {key: value for key, value in saved["post"].items() if key != "brand_ids"}
    source = {
        "post": {
            **post,
            "author_id": "10378056",
            "author_name": "itsawful911",
            "author_description": "",
            "lang": "en",
            "tweet_url": "https://x.com/itsawful911/status/2122649361264132361",
        },
        "brand_ids": ["qwen"],
        "official_links": [],
        "release_receipt": saved["receipt"],
    }
    publish(source)
    resolve_post(post["tweet_id"])
    finding = read_publication_findings(post["tweet_id"])[0]
    repo = finding["finding"]["candidate_repo_id"]
    job = queue_hf_name_search(finding["anchor_claim_id"], exact_only=True)

    def respond(request):
        assert request.url.host == "huggingface.co"
        assert repo in request.url.path
        return httpx.Response(200, json={
            "id": repo, "author": "chatrlabs", "private": False,
            "sha": "ace1100dcde7bf4eb06add6ae11ce4f43a11ddfe",
            "_id": "6b0400ad0d321c6d6c870687",
            "createdAt": "2026-11-23T09:00:29.000Z", "likes": 1, "downloads": 1,
        })

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        found = execute_hf_name_search(job.pk, client=client)
    assert found["outcome"] == "found", found
    resolve_post(post["tweet_id"])
    finding = read_publication_findings(post["tweet_id"])[0]
    claim = models.EventDossierClaim.objects.get(pk=finding["anchor_claim_id"])
    chatr_dossier = canonical_dossier(claim.event_dossier_source.event_dossier_id)
    assert chatr_dossier.pk != dossier.pk
    linked = set(models.EventDossierClaim.objects.filter(
        event_dossier_source__post_id=post["tweet_id"], reported_product_id__isnull=False,
    ).values_list("reported_product_id", flat=True))
    assert qwen.pk not in linked
    chatr_products = list(models.Product.objects.filter(
        repo_id="chatrlabs/Qwen-Image-2.1-Uncensored-Omni-Quantized",
    ).values_list("pk", "repo_id"))
    assert chatr_products
    assert all(pk != qwen.pk for pk, _repo in chatr_products)
    print("GOAL2_IDENTITY " + json.dumps({
        "case": "chatr",
        "upstream_qwen_product_id": qwen.pk,
        "upstream_qwen_repo": qwen.repo_id,
        "upstream_qwen_dossier": str(dossier.pk),
        "chatr_dossier": str(chatr_dossier.pk),
        "chatr_products": [{"id": pk, "repo": repo} for pk, repo in chatr_products],
    }))


def _column_snapshot(post_id):
    claims = list(models.EventDossierClaim.objects.filter(
        event_dossier_source__post_id=post_id,
    ).values(
        "id", "reported_product_id", "claim_kind_reference_id",
        "event_dossier_source__event_dossier_id",
        "event_dossier_source__event_dossier__event_kind_reference_id",
    ))
    return {
        "event_dossiers.id": sorted(str(row["event_dossier_source__event_dossier_id"]) for row in claims),
        "event_dossiers.event_kind_id": sorted(
            row["event_dossier_source__event_dossier__event_kind_reference_id"] for row in claims
        ),
        "event_dossier_claims.id": sorted(str(row["id"]) for row in claims),
        "event_dossier_claims.claim_kind_id": [row["claim_kind_reference_id"] for row in claims],
        "event_dossier_claims.reported_product_id": [row["reported_product_id"] for row in claims],
        "posts_brands_products.product_id": list(models.PostBrandProduct.objects.filter(
            post_id=post_id,
        ).values_list("product_id", flat=True)),
    }


def test_goal2_three_posts_record_stored_columns(catalog):
    from core.product_identity import reconcile_product_release_events, resolve_saved_release_finding

    owned = {
        "event_dossiers.id",
        "event_dossier_claims.reported_product_id",
        "posts_brands_products.product_id",
    }
    saved = json.loads((FIXTURES / "goal2-three-posts.json").read_text())
    sheet = {}
    for index, (tweet_id, packet) in enumerate(saved["posts"].items()):
        raw = packet["post"]
        account = models.Account.objects.create(
            author_id=str(8800 + index), handle=raw["author_handle"],
        )
        models.Post.objects.create(
            tweet_id=raw["id"], text=raw["text"], author=account,
            author_handle=raw["author_handle"], lang="en",
            created_at=raw["created_at"], entities=raw.get("entities") or {},
            tweet_url=raw["tweet_url"],
        )
        from core.product_release_dossiers import persist_classified_release_findings
        from core.product_release_findings import finding_identity

        findings = []
        for finding in packet["findings"]:
            prepared = {
                "observed_name": finding["observed_name"],
                "version": finding.get("version"),
                "variant": finding.get("variant"),
                "novelty": finding["novelty"],
                "category": finding.get("category"),
                "brand_id": None,
                "brand_candidate_id": None,
                "candidate_repo_id": finding.get("candidate_repo_id"),
                "assertions": finding["assertions"],
            }
            if finding.get("issuer_evidence"):
                prepared["issuer_evidence"] = finding["issuer_evidence"]
            prepared["finding_key"] = finding_identity(
                {"kind": "post", "id": tweet_id}, **{
                    key: prepared.get(key) for key in (
                        "observed_name", "version", "variant", "assertions",
                    )
                },
            )
            findings.append(prepared)
        revision = sha256(tweet_id.encode()).hexdigest()
        persist_classified_release_findings(
            source={"kind": "post", "id": tweet_id},
            revision_id=revision,
            content_fingerprint=revision,
            findings=findings,
            extraction_version="goal2-three-posts",
        )
        before = _column_snapshot(tweet_id)
        stops = []
        anchors = models.EventDossierClaim.objects.filter(
            event_dossier_source__post_id=tweet_id,
            scope_key__startswith="pulse-finding-v1:",
        )
        for anchor in anchors:
            from core.product_release_dossiers import _read_pulse_packet
            found = _read_pulse_packet(anchor)["finding"]
            resolve_saved_release_finding(claim_id=anchor.pk)
            outcome = reconcile_product_release_events(
                claim_id=anchor.pk, candidate_limit=5, claim_limit=50,
                max_merges=1, max_seconds=5,
            )
            if outcome.get("stop"):
                stops.append(outcome["stop"])
        after = _column_snapshot(tweet_id)
        unowned = sorted(set(before) - owned)
        sheet[tweet_id] = {
            "before": before,
            "after": after,
            "unowned_changed": [column for column in unowned if before[column] != after[column]],
            "stops": stops,
        }
    minimind = sheet["2127468215970271595"]
    assert "multiple_launch_dossiers" in minimind["stops"]
    assert set(minimind["before"]["event_dossiers.id"]) == set(minimind["after"]["event_dossiers.id"])
    stored_products = [value for value in minimind["after"]["event_dossier_claims.reported_product_id"] if value is not None]
    assert stored_products == []
    payload = json.dumps(sheet, default=str)
    print("\nGOAL2_SHEET " + payload)
    sheet_path = os.environ.get("GOAL2_SHEET_PATH")
    if sheet_path:
        Path(sheet_path).write_text(payload + "\n")


def test_kimi_reporter_reuses_pretrial_product(catalog, record_property):
    pk, name, repo, brand, key = DATA["kimi_before"]
    publisher = models.Account.objects.get(
        data_source_id="hf", normalized_identifier="moonshotai"
    )
    product = models.Product.objects.create(
        pk=pk,
        product_key=key,
        display_name=name,
        repo_id=repo,
        brand_id=brand,
        publisher_account=publisher,
        **product_type_fields(models.Product, "model-llm"),
    )
    mapping = DATA["kimi_catalog_mapping"]
    subject = product_measurement_subject(product)
    assert (
        str(subject.pk) == mapping["subject"]
        and str(publisher.pk) == mapping["publisher_account_key"]
    )
    models.SourceSubjectMapping.objects.create(
        subject=subject,
        publisher_account=publisher,
        source_id="hf",
        purpose="catalog",
        external_identifier=repo,
        normalized_identifier=repo.casefold(),
        identifier_scope_id=namespace_id(
            "hf", mapping["source_subject_kind"], mapping["scope"]
        ),
        **{
            k: mapping[k]
            for k in (
                "id",
                "source_subject_kind",
                "identity_snapshot",
                "identifier_metadata",
                "evidence_url",
                "mapping_hash",
                "reviewed_by",
                "reviewed_at",
            )
        },
    )
    publish(DATA["sources"][REPORTER])
    resolve_post(REPORTER)
    acquire(REPORTER, KIMI)
    before = rows()
    record_property("first_handoff", str(before))
    resolve_post(REPORTER)
    acquire(REPORTER, KIMI, repeat=True)
    assert rows() == before
    assert before["products"] == [(2425, KIMI, "moonshot_kimi")], before
    assert_catalog_mappings({KIMI: 2425})
    assert [
        (str(pk), repo, product_id) for pk, repo, product_id in before["mappings"]
    ] == [(mapping["id"], KIMI, 2425)]
    assert before["post_edges"] == [(REPORTER, "moonshot_kimi", 2425)], before
    assert [
        (repo, product_id)
        for _, repo, product_id, kind in before["observations"]
        if kind == "hf-release-exact-v1"
    ] == [(KIMI, 2425)]


def test_held_out_independent_native_glm_flash_distinct_from_glm53(
    catalog, record_property
):
    # Counterfactual order: the native row has arrived, but its existing Brand
    # and post link have not. Verbatim post text contains only shortened URLs.
    # Supply the finding from the publisher's words to isolate identity.
    packet = json.loads((FIXTURES / "pulse-glm-flash-preview.json").read_text())
    source = next(
        row for row in packet["posts"] if row["tweet_id"] == "2092616204787626030"
    )
    sibling_row = next(row for row in packet["products"] if row["id"] == 2257)
    sibling = models.Product.objects.create(
        **{
            k: sibling_row[k]
            for k in ("id", "display_name", "brand_id", "repo_id", "product_key")
        }
    )
    native = DATA["held_out_native"]
    models.Product.objects.create(
        pk=native["staging_id"],
        product_key=native["product_key"],
        repo_id=native["native_id"],
        display_name=native["native_id"].split("/")[1],
        private=native["private"],
        disabled=native["disabled"],
        author=native["author"],
        sha=native["sha"],
        downloads=native["downloads"],
        likes=native["likes"],
    )
    publisher = json.loads((FIXTURES / "pulse-glm-54-announcement.json").read_text())
    publisher_id = publisher["author"]["author_id"]
    evidence = {
        "post": {**source, "author_id": publisher_id},
        "brand_ids": [row["brand_id"] for row in publisher["links"]],
        "official_links": [
            (publisher_id, source["author_handle"], row["role_id"], row["brand_id"])
            for row in publisher["links"]
        ],
        "release_receipt": {
            "release_records": [
                {
                    "model_name": "GLM-5.3-Flash",
                    "source_excerpt": source["text"].splitlines()[0],
                    "brand_id": "glm",
                    "organization_handle": "Zai_org",
                    "categories": ["model-llm"],
                    "publisher_relation": "source_author",
                    "novelty": "new_release",
                    "claim_kind": "release_report",
                }
            ]
        },
    }
    post = publish(evidence)
    resolve_post(post.pk)
    before = rows()
    record_property("first_handoff", str(before))
    resolve_post(post.pk)
    assert rows() == before
    assert before["post_edges"] == [(post.pk, "glm", 2255)], before
    assert before["products"] == [
        (2255, "zai-org/GLM-5.3-Flash", "glm"),
        (sibling.pk, "zai-org/GLM-5.3", "glm"),
    ], before
