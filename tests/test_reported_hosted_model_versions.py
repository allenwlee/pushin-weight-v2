from copy import deepcopy

import pytest

from core.reported_hosted_model_versions import reported_hosted_version
from x_monitor.compressed_classifier import RELEASE_LIMITS

LABEL = "Acorn Elm 2.1"
LISTING = "Acorn Elm 2.1 is available. OpenRouter (acorn/elm-v2.1:free) and Studio Gateway are both available."
SWITCH = "The old elm-v2.0:free has no providers, so switch IDs."


def finding(text=LISTING):
    return {
        "observed_name": LABEL,
        "category": "model-llm",
        "novelty": "availability_update",
        "version": "2.1",
        "variant": None,
        "assertions": [
            {
                "source_locator": "post",
                "source_excerpt": text,
                "assertion_text": text,
                "claim_kind": "availability",
            }
        ],
    }


@pytest.mark.parametrize(
    "change",
    [
        "other_subject",
        "different_slug",
        "second_code",
        "no_old_version",
        "other_owner",
        "old_still_available",
    ],
)
def test_reported_provider_version_rejects_unbound_subjects_and_comparisons(change):
    base, prior = LISTING, SWITCH
    f = finding()
    if change == "other_subject":
        f["observed_name"] = "Acorn Ash 2.1"
    elif change == "different_slug":
        base = base.replace("elm-v", "ash-v")
    elif change == "second_code":
        base += " OpenRouter (acorn/elm-v2.1)."
    elif change == "no_old_version":
        prior = prior.replace("2.0", "2.2")
    elif change == "other_owner":
        prior = prior.replace("elm-v", "foreign/elm-v")
    else:
        prior = "The old elm-v2.0:free remains available, so either ID works."
    result = reported_hosted_version(
        "1055500041", base + " " + prior, f, RELEASE_LIMITS
    )
    assert not result.get("lineage_evidence")


@pytest.fixture
def published_listing(settings):
    from django.utils import timezone

    from core import models
    from core.classified_product_releases import read_publication_findings
    from tests.test_pulse_product_handoff_replay import publish

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = False
    models.Brand.objects.get_or_create(
        pk="industry", defaults={"display_name": "Industry"}
    )
    post = publish(
        {
            "post": {
                "tweet_id": "2120000000000400664",
                "author_id": "4877777",
                "author_handle": "Reporter",
                "author_name": "Reporter",
                "tweet_url": "https://x.com/Reporter/status/2120000000000400664",
                "created_at": timezone.now(),
                "text": LISTING + " " + SWITCH,
                "entities": {},
            },
            "brand_ids": ["industry"],
            "official_links": [],
            "release_receipt": {
                "release_records": [
                    {
                        "model_name": LABEL,
                        "categories": ["model-llm"],
                        "source_excerpt": LISTING,
                        "version": "2.1",
                        "novelty": "availability_update",
                        "claim_kind": "availability",
                    }
                ]
            },
        }
    )
    (row,) = read_publication_findings(post.pk)
    return post, row


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
def test_normal_publication_retains_reported_identifier_without_native_mapping(published_listing):
    from core import models

    post, row = published_listing
    f = row["finding"]
    assert f["lineage_evidence"][0]["parent_observed_name"] == "elm-v2.0:free"
    assert {
        (r["relationship_kind"], r["related_name"]) for r in f["relationship_evidence"]
    } == {("available_on", "OpenRouter"), ("available_on", "Studio Gateway")}
    facts = models.EventDossierClaim.objects.filter(event_dossier_source__post=post)
    assert facts.filter(
        assertion_text="OpenRouter model ID acorn/elm-v2.1:free",
        source_locator=post.tweet_url,
    ).exists()
    assert facts.filter(
        source_excerpt__endswith=SWITCH, claim_kind_reference__code="availability"
    ).exists()
    assert not models.SourceSubjectMapping.objects.exists()
    prior = deepcopy(finding())
    enriched = reported_hosted_version(
        post.pk, LISTING + " " + SWITCH, prior, RELEASE_LIMITS
    )
    assert (
        reported_hosted_version(
            post.pk, LISTING + " " + SWITCH, enriched, RELEASE_LIMITS
        )
        == enriched
    )
    assert prior == finding()


def test_catalog_crosswalk_uses_the_exact_dated_listing_and_its_native_upstream():
    from datetime import UTC, datetime

    from core.reported_hosted_model_versions import catalog_repository

    target = "acorn/elm-v2.1:free"
    row = {
        "id": target,
        "canonical_slug": "acorn/elm-v2.1-20261201",
        "hugging_face_id": "AcornAI/elm-v2.1",
        "created": 1796083200,
    }
    alias = {**row, "id": "~acorn/elm-latest:free", "hugging_face_id": "other/elm-v2.1"}
    clock = datetime(2026, 12, 3, tzinfo=UTC)
    assert (
        catalog_repository({"data": [row, alias], "total_count": 2}, target, clock)
        == row["hugging_face_id"]
    )
    for body in (
        {"data": [row, row]},
        {"data": [row], "links": {"next": "additional"}},
        {"data": [{**row, "canonical_slug": "acorn/elm-v2.0"}]},
        {"data": [{**row, "hugging_face_id": "AcornAI/elm-v2.1-int4"}]},
        {"data": [{**row, "created": int(clock.timestamp()) + 1}]},
        {"data": [alias]},
        {"data": [row], "total_count": 2},
    ):
        assert catalog_repository(body, target, clock) is None


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
def test_native_catalog_acquisition_and_chart_bind_the_original_offering(published_listing, settings):
    import time

    import httpx
    from django.utils import timezone

    from core import models
    from core.product_release_acquisition import execute_hf_name_search
    from core.release_chart_handoff import resolve_pulse_chart_release
    from core.reported_hosted_model_versions import (
        recover_hosted_repository,
        saved_hosted_repository,
    )
    from scripts.benchmark_download_collector.sources import Budget

    settings.CACHES = {"default": {"BACKEND": "django.core.cache.backends.dummy.DummyCache"}}
    post, row = published_listing
    target = "acorn/elm-v2.1:free"
    repo = "AcornAI/elm-v2.1"
    created = "2026-10-31T13:12:00Z"
    metadata = {
        "id": repo,
        "author": "AcornAI",
        "createdAt": created,
        "_id": "0123456789abcdef01234567",
        "sha": "a" * 40,
        "private": False,
        "disabled": False,
        "downloads": 314,
    }
    listing = {
        "data": [
            {
                "id": target,
                "canonical_slug": "acorn/elm-v2.1-20261101",
                "hugging_face_id": repo,
                "created": int(timezone.now().timestamp()) - 3600,
            }
        ]
    }
    calls = []

    def respond(request):
        calls.append((request.url.host, request.url.path))
        if request.url.host == "openrouter.ai" and request.url.path == "/api/v1/models":
            return httpx.Response(200, json=listing)
        if (
            request.url.host == "huggingface.co"
            and request.url.path == "/api/models/" + repo
        ):
            return httpx.Response(200, json=metadata)
        return httpx.Response(404)

    anchor = models.EventDossierClaim.objects.get(pk=row["anchor_claim_id"])
    models.DataSource.objects.get_or_create(
        pk="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption"}
    )
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        budget = Budget(client, max_requests=3, max_seconds=25, clock=time.monotonic)
        assert recover_hosted_repository(anchor, row["finding"], budget)
        assert not recover_hosted_repository(anchor, row["finding"], budget)
        assert saved_hosted_repository(anchor, row["finding"]) == repo
        (job,) = [link.job for link in anchor.collection_job_links.all()]
        assert job.targets.get().native_identifier == repo
        result = execute_hf_name_search(job.pk, client=client)
        assert result["integration"]["status"] == "complete", result
    product = models.Product.objects.get(repo_id=repo)
    assert models.SourceSubjectMapping.objects.filter(
        source_id="hf", subject__product=product, normalized_identifier=repo.casefold()
    ).exists()
    assert models.EventDossierClaim.objects.filter(
        event_dossier_source__post=post,
        reported_product=product,
        scope_key__startswith="pulse-event-member-v1:",
    ).exists()
    assert calls.count(("openrouter.ai", "/api/v1/models")) == 1
    chart = resolve_pulse_chart_release(row["dossier_id"])
    assert chart.product_key == product.product_key and chart.intake_at == post.fetched_at
