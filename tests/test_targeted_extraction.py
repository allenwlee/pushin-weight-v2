"""Provider-free tests for classification-gated rare-signal extraction."""


from __future__ import annotations

from datetime import UTC

import pytest
from django.db.models.deletion import ProtectedError

from core.models import (
    Account,
    AccountProfileSnapshot,
    AffiliationType,
    Brand,
    BrandDiscoveryCandidate,
    Event,
    EventEvidence,
    JobListing,
    JobListingEvidence,
    Opportunity,
    Person,
    PersonBrandAffiliation,
    PersonBrandAffiliationEvidence,
    Post,
    PostBrand,
    TargetedExtractionAttempt,
    TargetedExtractionState,
    TimeZone,
)
from core.profile_snapshots import capture_post_profile_snapshot
from core.targeted_extraction import (
    build_targeted_extraction_calls,
    run_targeted_extractions,
)
from tests.person_factory import person_with_name
from x_monitor.config import TargetedExtractionConfig

pytestmark = [pytest.mark.requires_postgres, pytest.mark.django_db(transaction=True)]


def _config():
    config = TargetedExtractionConfig()
    config.enabled = True
    return config


def test_release_prompt_includes_saved_profile_and_all_official_affiliations():
    import json

    from core.models import BrandAccount, Role
    from core.targeted_extraction import _prompts

    post = _post("release-profile", text="DeepSeek released a model.", brand_ids=("deepseek",))
    post.author_description = "The Qwen official account"
    post.save(update_fields=["author_description"])
    qwen = Brand.objects.create(nickname="qwen", display_name="Qwen")
    official, _ = Role.objects.get_or_create(key="official")
    BrandAccount.objects.create(brand=qwen, account=post.author, role=official)

    _, prompt = _prompts("model_release_extraction", post, pulse_release=True)
    payload = json.loads(prompt)
    assert payload["author_affiliations"] == [
        {"brand_id": "qwen", "role": "official", "reviewed": True}
    ]
    assert any(
        source["text"] == "The Qwen official account"
        for source in payload["author_profile_evidence"]["sources"]
    )


def test_release_prompt_includes_parent_passage():
    import json
    from core.targeted_extraction import _prompts

    post = _post("release-parent", text="It is available now.")
    context = [{"provenance": "local_parent", "text": "We introduce Model X."}]
    _, prompt = _prompts("model_release_extraction", post, pulse_release=True, release_context=context)
    assert json.loads(prompt)["context"] == context


def test_replay_sensitive_targeted_roles_use_v2_identities():
    roles = _config().roles
    assert roles["job_listing_extraction"].prompt_version == (
        "job-listing-extraction-v2"
    )
    assert roles["personnel_change_extraction"].prompt_version == (
        "personnel-change-extraction-v2"
    )
    assert roles["profile_affiliation_extraction"].prompt_version == (
        "profile-affiliation-extraction-v2"
    )


def _post(
    tweet_id="targeted",
    *,
    text="Source text",
    brand_ids=("anthropic",),
    source_urls=(),
    author_handle="a_nnawang",
):
    account = Account.objects.create(
        author_id=f"author-{tweet_id}",
        handle=author_handle,
        display_name="Anna Wang",
    )
    post = Post.objects.create(
        tweet_id=tweet_id,
        author=account,
        author_handle=account.handle,
        author_name=account.display_name,
        text=text,
        entities={"urls": [{"expanded_url": url} for url in source_urls]},
    )
    for brand_id in brand_ids:
        brand, _ = Brand.objects.get_or_create(
            nickname=brand_id, defaults={"display_name": brand_id}
        )
        PostBrand.objects.create(post=post, brand=brand)
    return post


def test_negative_post_makes_zero_targeted_calls():
    post = _post()
    called = []
    result = run_targeted_extractions(
        post=post,
        post_types={"opinions_reactions"},
        config=_config(),
        calls={"event_extraction": lambda *args: called.append(args)},
        max_calls=20,
    )
    assert result.calls_made == 0
    assert called == []
    assert TargetedExtractionState.objects.count() == 0


def test_incomplete_combined_release_can_be_filled_by_targeted_role(monkeypatch):
    from core import classified_product_releases

    post = _post("incomplete-combined", text="Qwen released Qwen4.", brand_ids=("qwen",))
    monkeypatch.setattr(classified_product_releases, "classifier_owns_release_extraction", lambda _: True)
    monkeypatch.setattr(classified_product_releases, "selected_release_revision", lambda _: None)
    received = []
    result = run_targeted_extractions(
        post=post, post_types={"releases_updates"}, config=_config(), max_calls=1,
        calls={"model_release_extraction": lambda *_: {"records": []}},
        release_persist=lambda post, records, version: received.append((post.pk, version)) or (0, 0, 0),
    )
    assert result.calls_made == 1 and not result.failed_roles
    assert received == [(post.pk, "model-release-extraction-v2")]


def test_changed_source_does_not_reuse_old_release_answer(monkeypatch):
    from core import classified_product_releases
    from x_monitor import attribution

    monkeypatch.setattr(classified_product_releases, "_selected_release_publication",
                        lambda _: ({"content_fingerprint": "old"}, {}, ("legacy",)))
    monkeypatch.setattr(attribution, "_validated_tracked_brand_catalog_snapshot", lambda _: {})
    monkeypatch.setattr(attribution, "_two_role_fingerprint", lambda *_args, **_kwargs: "new")
    assert not classified_product_releases.selected_release_matches("post", {})


def test_release_fingerprint_tracks_profile_and_expanded_urls(monkeypatch):
    from core.classified_product_releases import _targeted_release_fingerprint
    from x_monitor import attribution

    monkeypatch.setattr(attribution, "_two_role_fingerprint", lambda *_args, **_kwargs: "same-feed")
    post = _post("release-inputs", source_urls=("https://huggingface.co/qwen/old",))
    tweet = {"author_profile_evidence": {"display_name": "Old"}, "affiliations": []}
    original = _targeted_release_fingerprint(post, tweet, {})
    assert _targeted_release_fingerprint(post, {**tweet, "author_profile_evidence": {"display_name": "New"}}, {}) != original
    post.entities = {"urls": [{"expanded_url": "https://huggingface.co/qwen/new"}]}
    assert _targeted_release_fingerprint(post, tweet, {}) != original


def test_release_fingerprint_ignores_unrelated_catalog_revision():
    from core.classified_product_releases import _targeted_release_fingerprint

    post = _post("release-catalog", text="We released Model X.")
    tweet = {"tweet_id": str(post.pk), "text": post.text, "brand_ids": ["anthropic"]}
    assert _targeted_release_fingerprint(post, tweet, {"revision": "old"}) == _targeted_release_fingerprint(
        post, tweet, {"revision": "new"},
    )


def test_release_fingerprint_ignores_profile_observation_time():
    from core.classified_product_releases import _targeted_release_fingerprint

    post = _post("release-profile-clock")
    tweet = {"tweet_id": str(post.pk), "text": post.text, "brand_ids": ["anthropic"],
             "author_profile_evidence": {"sources": [{"id": "bio", "text": "same", "observed_at": "2026-11-01"}]}}
    before = _targeted_release_fingerprint(post, tweet, {})
    tweet["author_profile_evidence"]["sources"][0]["observed_at"] = "2026-11-02"
    assert _targeted_release_fingerprint(post, tweet, {}) == before


def test_malformed_source_url_does_not_break_targeted_prompt():
    from core.targeted_extraction import _source_urls

    post = _post("release-malformed-url", text="Model X is out. https:///broken https://example.com/valid")
    assert _source_urls(post) == ("https://example.com/valid",)


def test_release_retry_waits_after_deferral_or_provider_failure():
    from datetime import timedelta
    from django.utils import timezone
    from monitor.enrichment_queue import targeted_release_due_q

    post = _post("release-retry-delay")
    now = timezone.now()
    state = TargetedExtractionState.objects.create(
        post=post, role="model_release_extraction", status="pending", content_identity="0" * 64,
        model="test", prompt_version="model-release-extraction-v2",
    )
    assert not TargetedExtractionState.objects.filter(pk=state.pk).filter(targeted_release_due_q(now)).exists()
    TargetedExtractionState.objects.filter(pk=state.pk).update(updated_at=now - timedelta(minutes=2))
    assert TargetedExtractionState.objects.filter(pk=state.pk).filter(targeted_release_due_q(now)).exists()
    state.status = "failed"
    state.save(update_fields=["status"])
    assert not TargetedExtractionState.objects.filter(pk=state.pk).filter(targeted_release_due_q(now)).exists()
    TargetedExtractionState.objects.filter(pk=state.pk).update(updated_at=now - timedelta(minutes=6))
    assert TargetedExtractionState.objects.filter(pk=state.pk).filter(targeted_release_due_q(now)).exists()


def test_new_release_input_gets_a_fresh_retry_allowance():
    from core.targeted_extraction import request_targeted_release

    post = _post("release-new-input")
    state = TargetedExtractionState.objects.create(
        post=post, role="model_release_extraction", status="failed", content_identity="a" * 64,
        model="test", prompt_version="model-release-extraction-v2", attempts=8,
    )
    request_targeted_release(post.pk, model="test", content_identity="b" * 64)
    state.refresh_from_db()
    assert state.status == "pending" and state.attempts == 0 and state.content_identity == "b" * 64


def test_legacy_replay_does_not_overwrite_pending_pulse_release():
    post = _post("pending-pulse-release", text="We released Model X.")
    TargetedExtractionState.objects.create(
        post=post, role="model_release_extraction", status="pending", content_identity="a" * 64,
        model="test", prompt_version="model-release-extraction-v2",
    )
    calls = []
    result = run_targeted_extractions(
        post=post, post_types={"releases_updates"}, config=_config(), max_calls=1,
        calls={"model_release_extraction": lambda *_: calls.append(True)},
    )
    assert result.calls_made == 0 and calls == []
    assert TargetedExtractionState.objects.get(post=post, role="model_release_extraction").prompt_version == "model-release-extraction-v2"


def test_historical_release_candidate_is_not_lost_when_brand_label_is_other():
    from types import SimpleNamespace
    from scripts.backfill_targeted import requirements

    post = _post("historical-release-candidate", text="Maya v1.1 is out. It runs on NVIDIA GPUs.")
    assert "model_release_extraction" in requirements(post, SimpleNamespace(targeted_extraction=_config()))


def test_named_release_without_url_or_version_keeps_source_specific_pending_dossiers():
    from core import models
    from core.product_release_acquisition import queue_saved_release_claims
    from core.targeted_extraction import _persist_product_release_reports

    models.DataSource.objects.get_or_create(
        pk="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption"}
    )
    first = _post("no-link-first", text="Nanbeige announces Nanbeige Agent", brand_ids=("nanbeige",), author_handle="release_one")
    second = _post("no-link-second", text="Nanbeige announces Nanbeige Agent", brand_ids=("nanbeige",), author_handle="release_two")
    record = {"brand_id": "nanbeige", "model_name": "Nanbeige Agent"}
    assert _persist_product_release_reports(first, [record], "test-v1")[:2] == (1, 1)
    assert _persist_product_release_reports(first, [record], "test-v1")[:2] == (0, 0)
    assert _persist_product_release_reports(second, [record], "test-v1")[:2] == (1, 1)
    claims = models.EventDossierClaim.objects.filter(claim_kind_reference__code="release_report")
    assert claims.count() == 2
    assert claims.values("event_dossier_source__event_dossier_id").distinct().count() == 2
    assert all(claim.effective_precision == "unknown" for claim in claims)
    queued = queue_saved_release_claims(limit=10, persist=True)
    assert queued["queued"] == 0 and models.CollectionJob.objects.count() == 1
    assert models.EventDossierClaimCollectionJob.objects.count() == 2
    assert not models.CollectionRequest.objects.exists()
    assert not models.Product.objects.exists()


def test_named_release_with_unidentified_publisher_is_saved_and_searchable():
    from core import models
    from core.collection_capture import read_document
    from core.product_release_acquisition import queue_saved_release_claims
    from core.targeted_extraction import _persist_product_release_reports

    models.DataSource.objects.get_or_create(
        pk="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption"}
    )
    first = _post("unknown-owner-1", text="Introducing Model Z", brand_ids=(), author_handle="witness_one")
    second = _post("unknown-owner-2", text="Introducing Model Z", brand_ids=(), author_handle="witness_two")
    record = {"model_name": "Model Z", "version": "1.0", "categories": ["model-llm"]}
    assert _persist_product_release_reports(first, [record], "test-v1")[:2] == (1, 1)
    assert _persist_product_release_reports(first, [record], "test-v1")[:2] == (0, 0)
    assert _persist_product_release_reports(second, [record], "test-v1")[:2] == (1, 1)
    claims = models.EventDossierClaim.objects.filter(claim_kind_reference__code="release_report")
    assert claims.count() == 2
    assert claims.values("event_dossier_source__event_dossier_id").distinct().count() == 2
    for claim in claims:
        assert claim.reported_brand_id is None
        assert claim.reported_brand_discovery_candidate_id is None
        assert read_document(claim.source_archive)["record"]["categories"] == ["model-llm"]
    assert not models.BrandDiscoveryCandidate.objects.exists()
    assert not models.ProductVerificationProposal.objects.exists()
    assert not models.RareTypeCategoryAssignment.objects.exists()
    result = queue_saved_release_claims(limit=10, persist=True)
    assert result["queued"] == 0 and models.CollectionJob.objects.count() == 1
    assert models.EventDossierClaimCollectionJob.objects.count() == 2
    assert not models.Product.objects.exists()
    assert not models.CollectionRequest.objects.exists()


def test_postfetch_dispatch_saves_and_queues_named_release_without_link():
    from types import SimpleNamespace
    from scripts.backfill_targeted import requirements

    from core import models
    from core.product_release_acquisition import queue_saved_release_claims

    models.DataSource.objects.get_or_create(
        pk="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption"}
    )
    post = _post("dispatch-no-link", text="Nanbeige announces Nanbeige Agent", brand_ids=("nanbeige",))
    calls = []

    def saved_response(*args):
        calls.append(args)
        return {"records": [{"brand_id": "nanbeige", "model_name": "Nanbeige Agent"}]}

    arguments = {
        "post": post, "post_types": {"releases_updates"}, "config": _config(),
        "calls": {"model_release_extraction": saved_response}, "max_calls": 1,
    }
    result = run_targeted_extractions(**arguments)
    assert result.calls_made == 1 and not result.failed_roles
    models.PostTypeKey.objects.get_or_create(key="releases_updates")
    models.SentimentKey.objects.get_or_create(key="neutral")
    models.PostBrandSignal.objects.create(post=post, brand_id="nanbeige",
                                          post_type_id="releases_updates", sentiment_id="neutral")
    identity = requirements(post, SimpleNamespace(targeted_extraction=arguments["config"]))
    state = TargetedExtractionState.objects.get(post=post, role="model_release_extraction")
    assert identity["model_release_extraction"] == state.content_identity
    assert models.EventDossierClaim.objects.filter(claim_kind_reference__code="release_report").count() == 1
    assert models.EventDossierClaimCollectionJob.objects.count() == 1
    assert queue_saved_release_claims(persist=True)["queued"] == 0
    assert run_targeted_extractions(**arguments).calls_made == 0
    assert len(calls) == 1 and models.CollectionJob.objects.count() == 1
    assert not models.CollectionRequest.objects.exists()


def test_failed_acquisition_registration_keeps_report_for_recovery(monkeypatch):
    from core import models, product_release_acquisition

    models.DataSource.objects.get_or_create(
        pk="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption"}
    )
    post = _post("queue-failure", text="Nanbeige announces Agent", brand_ids=("nanbeige",))
    real_queue = product_release_acquisition.queue_hf_name_search
    def fail_queue(_claim_id):
        raise RuntimeError("temporary registration failure")
    monkeypatch.setattr(product_release_acquisition, "queue_hf_name_search", fail_queue)
    result = run_targeted_extractions(
        post=post, post_types={"releases_updates"}, config=_config(),
        calls={"model_release_extraction": lambda *_: {
            "records": [{"brand_id": "nanbeige", "model_name": "Agent"}]
        }}, max_calls=1,
    )
    assert not result.failed_roles
    assert models.EventDossierClaim.objects.filter(claim_kind_reference__code="release_report").count() == 1
    assert not models.CollectionJob.objects.exists()
    monkeypatch.setattr(product_release_acquisition, "queue_hf_name_search", real_queue)
    assert product_release_acquisition.queue_saved_release_claims(persist=True)["queued"] == 1
    assert not models.CollectionRequest.objects.exists()


def test_ambiguous_profile_candidate_routes_to_profile_extractor_without_images():
    post = _post("profile-candidate", text="A normal unrelated post")
    from django.db import transaction

    with transaction.atomic():
        snapshot = AccountProfileSnapshot.objects.create(
            account=post.author,
            profile_hash="a" * 64,
            first_observed_at=post.fetched_at,
            last_observed_at=post.fetched_at,
            first_source_kind="post",
            first_source_post=post,
            handle="a_nnawang",
            display_name="Anna Wang",
            description="Researcher @Anthropic",
            profile_image_url="https://example.com/profile.jpg",
            affiliate_badge_image_url="https://example.com/badge.jpg",
            present_fields=["description", "profile_image_url"],
        )
        from core.geolocation_evidence import write_source_evidence

        write_source_evidence(snapshot, profile_data={"description": "Researcher @Anthropic"})
    person = person_with_name("Anna Wang")
    candidate = PersonBrandAffiliation.objects.create(
        person=person,
        brand_id="anthropic",
        affiliation_type_reference=AffiliationType.objects.get(code="other"),
        observed_organization_name="Anthropic",
        status="unknown",
        claim_identity="b" * 64,
    )
    with transaction.atomic():
        evidence = PersonBrandAffiliationEvidence.objects.create(
            affiliation=candidate,
            source_profile_snapshot=snapshot,
            evidence_text="Researcher @Anthropic",
            observed_at=post.fetched_at,
            extraction_method="profile-affiliation-rules-v1",
            evidence_hash="c" * 64,
        )
        write_source_evidence(evidence, extracted_claim_data={"candidate_role": "unknown"})
    requests = []

    def provider(system, user, model, max_tokens):
        requests.append((system, user, model, max_tokens))
        return {
            "records": [
                {
                    "person_name": "Anna Wang",
                    "person_handle": "a_nnawang",
                    "brand_id": "anthropic",
                    "organization_name": "Anthropic",
                    "affiliation_type": "employment",
                    "status": "current",
                    "start_date": None,
                    "start_date_precision": "unknown",
                    "end_date": None,
                    "end_date_precision": "unknown",
                    "confidence": 0.8,
                    "source_profile_snapshot_id": snapshot.pk,
                    "source_quote": "Researcher @Anthropic",
                }
            ]
        }

    result = run_targeted_extractions(
        post=post,
        post_types={"opinions_reactions"},
        config=_config(),
        calls={"profile_affiliation_extraction": provider},
        max_calls=20,
    )

    assert result.calls_made == 1
    assert result.records_written == 1
    assert (
        TargetedExtractionState.objects.get().role == "profile_affiliation_extraction"
    )
    request_text = requests[0][1]
    assert "Researcher @Anthropic" in request_text
    assert "profile.jpg" not in request_text
    assert "badge.jpg" not in request_text
    extracted = PersonBrandAffiliationEvidence.objects.get(extraction_method="structured_text")
    assert extracted.source_profile_snapshot_id == snapshot.pk
    assert extracted.evidence_text == "Researcher @Anthropic"


def test_invalid_choice_fails_atomically_and_records_sanitized_attempt():
    post = _post("bad-event", text="Attend our live session")

    result = run_targeted_extractions(
        post=post,
        post_types={"events"},
        config=_config(),
        calls={
            "event_extraction": lambda *args: {
                "records": [
                    {
                        "brand_id": "anthropic",
                        "organization_name": "Anthropic",
                        "title": "Session",
                        "attendance_mode": "watch_async",
                    }
                ]
            }
        },
        max_calls=20,
    )

    assert result.failed_roles == ("event_extraction",)
    assert Event.objects.count() == 0
    attempt = TargetedExtractionAttempt.objects.get()
    assert attempt.outcome == "failed"
    assert attempt.error_code == "ValueError"
    assert not hasattr(attempt, "source_text")


def test_one_post_can_create_23_jobs_once_with_source_evidence():
    source_urls = tuple(f"https://example.com/jobs/{index}" for index in range(23))
    post = _post(
        "jobs-23",
        text="We are hiring for 23 roles.",
        source_urls=source_urls,
    )
    records = [
        {
            "brand_id": "anthropic",
            "organization_name": "Anthropic",
            "title": f"Research Engineer {index}",
            "application_url": f"https://example.com/jobs/{index}",
            "application_route_kind": "direct_url",
            "status": "open",
            "locations": [],
            "confidence": 0.9,
        }
        for index in range(23)
    ]
    calls = []

    def provider(*args):
        calls.append(args)
        return {
            "records": records,
            "usage": {"input_tokens": 100, "output_tokens": 200},
        }

    first = run_targeted_extractions(
        post=post,
        post_types={"job_listings"},
        config=_config(),
        calls={"job_listing_extraction": provider},
        max_calls=20,
    )
    second = run_targeted_extractions(
        post=post,
        post_types={"job_listings"},
        config=_config(),
        calls={"job_listing_extraction": provider},
        max_calls=20,
    )

    assert first.calls_made == 1
    assert first.records_written == 23
    assert second.calls_made == 0
    assert len(calls) == 1
    assert JobListing.objects.count() == 23
    assert JobListingEvidence.objects.filter(source_post=post).count() == 23
    attempt = TargetedExtractionAttempt.objects.get()
    assert attempt.input_tokens == 100
    assert attempt.output_tokens == 200
    assert not hasattr(attempt, "source_text")


def test_untracked_job_uses_source_visible_handle_when_name_is_absent():
    post = _post(
        "untracked-job-handle-only",
        text="Hiring for an AI Data Annotator. Apply via @gulfcareerhunt.",
        brand_ids=(),
        author_handle="gulfcareerhunt",
    )

    result = run_targeted_extractions(
        post=post,
        post_types={"job_listings"},
        config=_config(),
        calls={
            "job_listing_extraction": lambda *_args: {
                "records": [
                    {
                        "brand_id": "_unattributed",
                        "organization_name": None,
                        "organization_handle": "gulfcareerhunt",
                        "title": "AI Data Annotator",
                        "application_route_kind": "direct_message",
                        "status": "open",
                        "locations": [],
                        "extraction_method": "llm_extraction",
                        "confidence": 0.7,
                    }
                ]
            }
        },
        max_calls=1,
    )

    assert result.failed_roles == ()
    assert result.records_written == 1
    assert result.organization_candidates_written == 1
    candidate = BrandDiscoveryCandidate.objects.get()
    listing = JobListing.objects.get()
    assert candidate.observed_name == "gulfcareerhunt"
    assert candidate.candidate_handles == ["gulfcareerhunt"]
    assert listing.hiring_organization == "gulfcareerhunt"
    assert listing.brand_id is None
    assert listing.brand_discovery_candidate == candidate
    assert listing.evidence.get().extraction_method == "structured_text"


def test_later_job_evidence_converges_on_listing_and_advances_last_seen():
    canonical_url = "https://example.com/jobs/researcher"
    first = _post(
        "job-evidence-first",
        text="Anthropic is hiring a researcher.",
        source_urls=(canonical_url,),
        author_handle="job_source_first",
    )
    later = _post(
        "job-evidence-later",
        text="The Anthropic researcher role is still open.",
        source_urls=(canonical_url,),
        author_handle="job_source_later",
    )
    later.fetched_at = first.fetched_at.replace(year=first.fetched_at.year + 1)
    later.save(update_fields=["fetched_at"])
    first_record = {
        "brand_id": "anthropic",
        "organization_name": "Anthropic",
        "title": "Researcher",
        "canonical_url": canonical_url,
        "application_url": canonical_url,
        "application_route_kind": "direct_url",
        "status": "unknown",
    }
    later_record = {
        **first_record,
        "status": "open",
        "posted_at": "2026-09-10T01:00:00Z",
        "education_requirements": "Doctorate or equivalent experience",
        "experience_requirements": "Published machine-learning research",
        "locations": ["San Francisco"],
    }

    for post, record in ((first, first_record), (later, later_record)):
        result = run_targeted_extractions(
            post=post,
            post_types={"job_listings"},
            config=_config(),
            calls={
                "job_listing_extraction": (
                    lambda *_args, record=record: {"records": [record]}
                )
            },
            max_calls=20,
        )
        assert result.failed_roles == ()

    listing = JobListing.objects.get()
    assert listing.first_seen_at == first.fetched_at
    assert listing.last_seen_at == later.fetched_at
    assert listing.status == "open"
    assert listing.posted_at.isoformat() == "2026-09-10T01:00:00+00:00"
    assert listing.education_requirements == "Doctorate or equivalent experience"
    assert listing.experience_requirements == "Published machine-learning research"
    from core.collection_capture import read_document

    assert read_document(listing.geolocation_source_archive)["locations"] == ["San Francisco"]
    assert listing.evidence.count() == 2


def test_job_extraction_keeps_source_timestamps_and_requirements():
    application_url = "https://example.com/jobs/source-fields"
    post = _post(
        "job-source-fields",
        text="Apply for our research role.",
        source_urls=(application_url,),
    )
    result = run_targeted_extractions(
        post=post,
        post_types={"job_listings"},
        config=_config(),
        calls={
            "job_listing_extraction": lambda *_args: {
                "records": [
                    {
                        "brand_id": "anthropic",
                        "organization_name": "Anthropic",
                        "title": "Research Engineer",
                        "application_url": application_url,
                        "application_route_kind": "direct_url",
                        "linked_urls": [application_url],
                        "posted_at": "2026-09-10T01:00:00Z",
                        "updated_source_at": "2026-09-10T11:00:00+09:00",
                        "expires_at": "2026-10-01T00:00:00Z",
                        "education_requirements": "Bachelor's degree or equivalent",
                        "experience_requirements": "Three years of Python",
                        "employment_type": ["Full time", "Contract"],
                        "workplace_type": "Some travel, location to be agreed",
                        "salary_currency": "source currency not established",
                        "salary_period": "yearly",
                    }
                ]
            }
        },
        max_calls=20,
    )

    assert result.failed_roles == ()
    listing = JobListing.objects.get()
    assert listing.posted_at.isoformat() == "2026-09-10T01:00:00+00:00"
    assert listing.updated_source_at.isoformat() == "2026-09-10T02:00:00+00:00"
    assert listing.expires_at.isoformat() == "2026-10-01T00:00:00+00:00"
    assert listing.education_requirements == "Bachelor's degree or equivalent"
    assert listing.experience_requirements == "Three years of Python"
    source = listing.evidence.get()
    assert source.source_post_id == post.pk
    assert source.linked_urls == [application_url]
    assert listing.application_url == application_url
    from core.geolocation_evidence import source_evidence

    assert source_evidence(source).raw_evidence["record"] == source_evidence(listing).raw_payload
    assert source_evidence(listing).raw_payload["salary_currency"] == "source currency not established"
    assert listing.salary_currency_reference_id is None
    assert listing.salary_period_reference.code == "year"
    assert set(listing.employment_assignments.values_list("category__code", flat=True)) == {
        "full_time", "contract",
    }
    assert set(listing.employment_assignments.values_list("evidence_id", flat=True)) == {source.pk}
    workplace = listing.workplace_assignments.get()
    assert workplace.category_id is None
    assert workplace.reported_value == "Some travel, location to be agreed"
    assert workplace.evidence_id == source.pk


def test_job_fallback_identity_normalizes_case_whitespace_and_location_order():
    records = [
        {
            "brand_id": "anthropic",
            "organization_name": "Anthropic",
            "title": "Research Engineer",
            "application_route_kind": "direct_message",
            "locations": ["Tokyo", "Remote"],
        },
        {
            "brand_id": "anthropic",
            "organization_name": "  ANTHROPIC  ",
            "title": "research   engineer",
            "application_route_kind": "direct_message",
            "locations": ["remote", "TOKYO"],
        },
    ]
    for index, record in enumerate(records):
        post = _post(
            f"normalized-job-{index}",
            text="Anthropic is hiring a research engineer in Tokyo or remotely.",
            author_handle=f"normalized_source_{index}",
        )
        result = run_targeted_extractions(
            post=post,
            post_types={"job_listings"},
            config=_config(),
            calls={
                "job_listing_extraction": (
                    lambda *_args, record=record: {"records": [record]}
                )
            },
            max_calls=20,
        )
        assert result.failed_roles == ()

    assert JobListing.objects.count() == 1
    assert JobListingEvidence.objects.count() == 2


def test_anna_transition_keeps_current_and_former_with_unknown_dates():
    Brand.objects.create(nickname="google_deepmind", display_name="Google DeepMind")
    post = _post(
        "anna",
        text="I worked at Google DeepMind and now at Anthropic.",
        brand_ids=("anthropic", "google_deepmind"),
    )
    records = [
        {
            "person_name": "Anna Wang",
            "person_handle": "a_nnawang",
            "brand_id": "anthropic",
            "organization_name": "Anthropic",
            "affiliation_type": "employment",
            "status": "current",
            "start_date": None,
            "start_date_precision": "unknown",
            "end_date": None,
            "end_date_precision": "unknown",
            "confidence": 0.95,
        },
        {
            "person_name": "Anna Wang",
            "person_handle": "a_nnawang",
            "brand_id": "google_deepmind",
            "organization_name": "Google DeepMind",
            "affiliation_type": "employment",
            "status": "former",
            "start_date": None,
            "start_date_precision": "unknown",
            "end_date": None,
            "end_date_precision": "unknown",
            "confidence": 0.95,
        },
    ]
    result = run_targeted_extractions(
        post=post,
        post_types={"personnel_changes"},
        config=_config(),
        calls={"personnel_change_extraction": lambda *args: {"records": records}},
        max_calls=20,
    )

    from core.models import StaffCollectionWork
    queued_people = set(StaffCollectionWork.objects.values_list("person_id", flat=True))
    assert queued_people == set(Person.objects.values_list("id", flat=True))
    assert post.author.person_links.get().person_id in queued_people
    assert result.records_written == 2
    affiliations = list(PersonBrandAffiliation.objects.order_by("brand_id"))
    assert [(row.brand_id, row.status) for row in affiliations] == [
        ("anthropic", "current"),
        ("google_deepmind", "former"),
    ]
    assert all(row.start_date is None and row.end_date is None for row in affiliations)
    assert all(row.start_date_precision == "unknown" for row in affiliations)
    assert PersonBrandAffiliationEvidence.objects.filter(source_post=post).count() == 2


def test_personnel_replay_refuses_evidence_on_someone_elses_claim():
    from core.person_identity import IdentityConflict
    from core.targeted_extraction import _persist_personnel

    post = _post(
        "split-personnel",
        text="Lee Jiyin has joined New AI Co.",
        brand_ids=(),
        author_handle="industry_news",
    )
    payload = {
        "person_name": "Lee Jiyin",
        "person_handle": "lee_jiyin_split",
        "brand_id": None,
        "organization_name": "New AI Co",
        "organization_handle": "new_ai_co",
        "affiliation_type": "employment",
        "status": "current",
        "start_date": None,
        "start_date_precision": "unknown",
        "end_date": None,
        "end_date_precision": "unknown",
        "confidence": 0.91,
    }
    from django.db import transaction

    with transaction.atomic():
        _persist_personnel(post, [payload], "test")
    affiliation = PersonBrandAffiliation.objects.get()
    other = person_with_name("Separated person")
    PersonBrandAffiliation.objects.filter(pk=affiliation.pk).update(person=other)
    before = affiliation.evidence.count()
    with pytest.raises(IdentityConflict, match="another person"), transaction.atomic():
        _persist_personnel(post, [payload], "test")
    assert affiliation.evidence.count() == before
    assert not PersonBrandAffiliationEvidence.objects.exclude(
        affiliation=affiliation
    ).exists()


def test_untracked_personnel_organization_keeps_affiliation_and_evidence():
    post = _post(
        "untracked-personnel",
        text="Lee Jiyin has joined New AI Co.",
        brand_ids=(),
        author_handle="industry_news",
    )
    result = run_targeted_extractions(
        post=post,
        post_types={"personnel_changes"},
        config=_config(),
        calls={
            "personnel_change_extraction": lambda *_args: {
                "records": [
                    {
                        "person_name": "Lee Jiyin",
                        "person_handle": "lee_jiyin",
                        "brand_id": None,
                        "organization_name": "New AI Co",
                        "organization_handle": "new_ai_co",
                        "affiliation_type": "employment",
                        "status": "current",
                        "start_date": None,
                        "start_date_precision": "unknown",
                        "end_date": None,
                        "end_date_precision": "unknown",
                        "confidence": 0.91,
                    }
                ]
            }
        },
        max_calls=20,
    )

    assert result.records_written == 1
    assert result.evidence_written == 1
    assert result.organization_candidates_written == 1
    candidate = BrandDiscoveryCandidate.objects.get()
    affiliation = PersonBrandAffiliation.objects.get()
    assert affiliation.brand_id is None
    assert affiliation.brand_discovery_candidate == candidate
    assert affiliation.observed_organization_name == "New AI Co"
    assert affiliation.evidence.get().source_post == post


@pytest.mark.parametrize(
    ("post_type", "role", "record"),
    [
        (
            "personnel_changes",
            "personnel_change_extraction",
            {
                "person_name": "Date Person",
                "brand_id": "anthropic",
                "organization_name": "Anthropic",
                "affiliation_type": "employment",
                "status": "current",
                "start_date": "2026-99-99",
                "start_date_precision": "day",
            },
        ),
        (
            "events",
            "event_extraction",
            {
                "brand_id": "anthropic",
                "organization_name": "Anthropic",
                "title": "Backwards event",
                "attendance_mode": "online_live",
                "start_value": "2026-09-20",
                "start_precision": "day",
                "end_value": "2026-09-19",
                "end_precision": "day",
            },
        ),
        (
            "opportunities",
            "opportunity_extraction",
            {
                "brand_id": "anthropic",
                "organization_name": "Anthropic",
                "opportunity_type": "contest",
                "action_type": "submit",
                "benefit_type": "prize",
                "open_value": "2026-13",
                "open_precision": "month",
            },
        ),
        (
            "job_listings",
            "job_listing_extraction",
            {
                "brand_id": "anthropic",
                "organization_name": "Anthropic",
                "title": "Naive timestamp role",
                "application_route_kind": "direct_message",
                "posted_at": "2026-09-10T01:00:00",
            },
        ),
    ],
)
def test_invalid_source_dates_fail_the_role_atomically(post_type, role, record):
    post = _post(
        f"bad-date-{role}",
        text="Source with a malformed or backwards date.",
    )
    result = run_targeted_extractions(
        post=post,
        post_types={post_type},
        config=_config(),
        calls={role: lambda *_args: {"records": [record]}},
        max_calls=20,
    )

    assert result.failed_roles == (role,)
    assert not Event.objects.exists()
    assert not Opportunity.objects.exists()
    assert not JobListing.objects.exists()
    assert not PersonBrandAffiliation.objects.exists()


def test_self_authored_personnel_reuses_person_created_by_profile_capture():
    post = _post(
        "self-authored-profile-first",
        text="I joined Anthropic.",
    )
    raw = {
        "author_id": post.author_id,
        "author_handle": post.author_handle,
        "author_name": post.author_name,
        "author_description": "Researcher at @Anthropic",
        "_author_present_fields": [
            "author_handle",
            "author_name",
            "author_description",
        ],
    }
    capture_post_profile_snapshot(post=post, raw=raw)
    existing_person = Person.objects.get()

    response = {
        "records": [
            {
                "person_name": "Anna Wang",
                "person_handle": "a_nnawang",
                "brand_id": "anthropic",
                "organization_name": "Anthropic",
                "affiliation_type": "employment",
                "status": "current",
                "start_date": None,
                "start_date_precision": "unknown",
                "end_date": None,
                "end_date_precision": "unknown",
                "confidence": 0.95,
            }
        ]
    }
    result = run_targeted_extractions(
        post=post,
        post_types={"personnel_changes"},
        config=_config(),
        calls={"personnel_change_extraction": lambda *args: response},
        max_calls=20,
    )

    assert result.records_written == 1
    assert Person.objects.count() == 1
    assert Person.objects.get().pk == existing_person.pk
    assert post.author.person_links.get().person_id == existing_person.pk


def test_profile_capture_reuses_person_created_by_self_authored_personnel():
    post = _post(
        "self-authored-targeted-first",
        text="I joined Anthropic.",
    )
    response = {
        "records": [
            {
                "person_name": "Anna Wang",
                "person_handle": "a_nnawang",
                "brand_id": "anthropic",
                "organization_name": "Anthropic",
                "affiliation_type": "employment",
                "status": "current",
                "start_date": None,
                "start_date_precision": "unknown",
                "end_date": None,
                "end_date_precision": "unknown",
                "confidence": 0.95,
            }
        ]
    }
    run_targeted_extractions(
        post=post,
        post_types={"personnel_changes"},
        config=_config(),
        calls={"personnel_change_extraction": lambda *args: response},
        max_calls=20,
    )
    existing_person = Person.objects.get()

    capture_post_profile_snapshot(
        post=post,
        raw={
            "author_id": post.author_id,
            "author_handle": post.author_handle,
            "author_name": post.author_name,
            "author_description": "Researcher at @Anthropic",
            "_author_present_fields": [
                "author_handle",
                "author_name",
                "author_description",
            ],
        },
    )

    assert Person.objects.count() == 1
    assert Person.objects.get().pk == existing_person.pk


def test_official_handle_announcement_and_later_self_post_share_one_person():
    official = _post(
        "official-announcement-first",
        text="Anna Wang @a_nnawang has joined Anthropic.",
        author_handle="anthropic_official",
    )
    self_post = _post(
        "self-announcement-second",
        text="I joined Anthropic.",
        author_handle="a_nnawang",
    )
    record = {
        "person_name": "Anna Wang",
        "person_handle": "a_nnawang",
        "brand_id": "anthropic",
        "organization_name": "Anthropic",
        "affiliation_type": "employment",
        "status": "current",
        "start_date": None,
        "start_date_precision": "unknown",
        "end_date": None,
        "end_date_precision": "unknown",
        "confidence": 0.95,
    }

    run_targeted_extractions(
        post=official,
        post_types={"personnel_changes"},
        config=_config(),
        calls={"personnel_change_extraction": lambda *_args: {"records": [record]}},
        max_calls=20,
    )
    from core.models import StaffCollectionWork
    assert not official.author.person_links.exists()
    assert set(StaffCollectionWork.objects.values_list("person_id", flat=True)) == set(Person.objects.values_list("id", flat=True))
    capture_post_profile_snapshot(
        post=self_post,
        raw={
            "author_id": self_post.author_id,
            "author_handle": self_post.author_handle,
            "author_name": self_post.author_name,
            "author_description": "Researcher at @Anthropic",
            "_author_present_fields": [
                "author_handle",
                "author_name",
                "author_description",
            ],
        },
    )
    run_targeted_extractions(
        post=self_post,
        post_types={"personnel_changes"},
        config=_config(),
        calls={"personnel_change_extraction": lambda *_args: {"records": [record]}},
        max_calls=20,
    )

    assert Person.objects.count() == 1
    assert PersonBrandAffiliation.objects.count() == 2
    assert PersonBrandAffiliationEvidence.objects.count() == 3
    assert self_post.author.person_links.get().person_id == Person.objects.get().pk


def test_profile_account_link_is_reused_by_later_official_handle_announcement():
    profile_post = _post(
        "profile-before-official",
        text="A normal post.",
        author_handle="a_nnawang",
    )
    capture_post_profile_snapshot(
        post=profile_post,
        raw={
            "author_id": profile_post.author_id,
            "author_handle": profile_post.author_handle,
            "author_name": profile_post.author_name,
            "author_description": "Researcher at @Anthropic",
            "_author_present_fields": [
                "author_handle",
                "author_name",
                "author_description",
            ],
        },
    )
    existing_person = Person.objects.get()
    official = _post(
        "official-after-profile",
        text="Anna Wang @a_nnawang has joined Anthropic.",
        author_handle="anthropic_official",
    )

    run_targeted_extractions(
        post=official,
        post_types={"personnel_changes"},
        config=_config(),
        calls={
            "personnel_change_extraction": lambda *_args: {
                "records": [
                    {
                        "person_name": "Anna Wang",
                        "person_handle": "a_nnawang",
                        "brand_id": "anthropic",
                        "organization_name": "Anthropic",
                        "affiliation_type": "employment",
                        "status": "current",
                        "start_date": None,
                        "start_date_precision": "unknown",
                        "end_date": None,
                        "end_date_precision": "unknown",
                        "confidence": 0.95,
                    }
                ]
            },
        },
        max_calls=20,
    )

    assert Person.objects.count() == 1
    assert Person.objects.get().pk == existing_person.pk


def test_event_and_opportunity_multi_label_routes_once_each():
    TimeZone.objects.bulk_create([TimeZone(code="Asia/Tokyo"), TimeZone(code="UTC")])
    post = _post("dual", text="Attend live and submit by Friday to win credits.")
    responses = {
        "event_extraction": {
            "records": [
                {
                    "brand_id": "anthropic",
                    "organization_name": "Anthropic",
                    "title": "Live workshop",
                    "attendance_mode": "online_live",
                    "start_value": "2026-09-18T10:00:00+09:00",
                    "source_timezone": "Asia/Tokyo",
                    "start_precision": "datetime",
                    "end_value": None,
                    "end_precision": "unknown",
                    "source_status": "scheduled",
                }
            ]
        },
        "opportunity_extraction": {
            "records": [
                {
                    "brand_id": "anthropic",
                    "organization_name": "Anthropic",
                    "opportunity_type": "contest",
                    "action_type": "submit an essay",
                    "benefit_type": "free_credits",
                    "benefit_text": "$300 in credits",
                    "close_value": "2026-09-19",
                    "source_timezone": "UTC",
                    "close_precision": "day",
                    "source_status": "open",
                }
            ]
        },
    }
    call_counts = {role: 0 for role in responses}

    def call_for(role):
        def call(*_args):
            call_counts[role] += 1
            return responses[role]

        return call

    result = run_targeted_extractions(
        post=post,
        post_types={"events", "opportunities"},
        config=_config(),
        calls={role: call_for(role) for role in responses},
        max_calls=20,
    )

    assert result.calls_made == 2
    assert call_counts == {"event_extraction": 1, "opportunity_extraction": 1}
    event = Event.objects.get()
    opportunity = Opportunity.objects.get()
    assert event.attendance_mode == "online_live"
    assert opportunity.action_type == "submit an essay"
    assert opportunity.related_event == event
    assert event.source_timezone_reference_id == "Asia/Tokyo"
    assert opportunity.source_timezone_reference_id == "UTC"


def test_event_mentions_resolve_to_occurrence_and_keep_distinct_windows():
    first = _post(
        "hackathon-first",
        text="Qwen Cloud Hackathon starts September 20",
        source_urls=("https://qwen.example/hackathon",),
    )
    second = _post(
        "hackathon-second",
        text="Qwen Cloud Hackathon recap",
        source_urls=("https://qwen.example/hackathon",),
        author_handle="qwen_hackathon_second",
    )
    later = _post(
        "hackathon-later",
        text="Qwen Cloud Hackathon next edition",
        source_urls=("https://qwen.example/hackathon",),
        author_handle="qwen_hackathon_later",
    )

    def response(start):
        return {
            "records": [
                {
                    "brand_id": "anthropic",
                    "organization_name": "Qwen",
                    "title": "Qwen Cloud Hackathon",
                    "source_url": "https://qwen.example/hackathon",
                    "start_value": start,
                    "start_precision": "day",
                    "source_status": "scheduled",
                    "attendance_mode": "online_live",
                }
            ]
        }

    run_targeted_extractions(
        post=first,
        post_types={"events"},
        config=_config(),
        calls={"event_extraction": lambda *_args: response("2026-09-20")},
        max_calls=20,
    )
    run_targeted_extractions(
        post=second,
        post_types={"events"},
        config=_config(),
        calls={"event_extraction": lambda *_args: response("2026-09-20")},
        max_calls=20,
    )
    run_targeted_extractions(
        post=later,
        post_types={"events"},
        config=_config(),
        calls={"event_extraction": lambda *_args: response("2026-10-20")},
        max_calls=20,
    )

    assert Event.objects.count() == 2
    assert EventEvidence.objects.count() == 3
    assert Event.objects.filter(start_value="2026-09-20").get().evidence.count() == 2


def test_undated_event_observations_are_source_scoped_but_reruns_converge():
    first = _post("undated-first", text="Qwen Cloud Hackathon")
    second = _post(
        "undated-second",
        text="Qwen Cloud Hackathon",
        author_handle="qwen_undated_second",
    )
    response = {
        "records": [
            {
                "brand_id": "anthropic",
                "organization_name": "Qwen",
                "title": "Qwen Cloud Hackathon",
                "attendance_mode": "online_live",
            }
        ]
    }

    def call(*_args):
        return response

    for post in (first, second, first):
        run_targeted_extractions(
            post=post,
            post_types={"events"},
            config=_config(),
            calls={"event_extraction": call},
            max_calls=20,
        )
    assert Event.objects.count() == 2
    assert EventEvidence.objects.count() == 2


def test_undated_canonical_url_does_not_absorb_a_later_dated_edition():
    canonical_url = "https://qwen.example/cloud-hackathon"
    undated = _post(
        "canonical-undated",
        text="Qwen Cloud Hackathon",
        source_urls=(canonical_url,),
    )
    dated = _post(
        "canonical-dated",
        text="Qwen Cloud Hackathon begins October 20",
        source_urls=(canonical_url,),
        author_handle="qwen_canonical_dated",
    )

    def response(start_value=None):
        return {
            "records": [
                {
                    "brand_id": "anthropic",
                    "organization_name": "Qwen",
                    "title": "Qwen Cloud Hackathon",
                    "canonical_url": canonical_url,
                    "attendance_mode": "online_live",
                    "start_value": start_value,
                    "start_precision": "day" if start_value else "unknown",
                }
            ]
        }

    for post, start_value in ((undated, None), (dated, "2026-10-20")):
        run_targeted_extractions(
            post=post,
            post_types={"events"},
            config=_config(),
            calls={
                "event_extraction": lambda *_args, start=start_value: response(start)
            },
            max_calls=20,
        )

    assert Event.objects.count() == 2
    assert Event.objects.filter(start_value__isnull=True).count() == 1
    assert Event.objects.filter(start_value="2026-10-20").count() == 1


def test_external_event_identity_requires_namespace_and_rejects_date_conflicts():
    posts = [
        _post("external-devpost-sep", author_handle="event_external_a"),
        _post("external-luma-sep", author_handle="event_external_b"),
        _post("external-devpost-oct", author_handle="event_external_c"),
    ]
    records = [
        ("devpost", "2026-09-20"),
        ("luma", "2026-09-20"),
        ("devpost", "2026-10-20"),
    ]
    for post, (source, start) in zip(posts, records, strict=True):
        response = {
            "records": [
                {
                    "brand_id": "anthropic",
                    "organization_name": "Qwen",
                    "title": "Qwen Cloud Hackathon",
                    "external_event_source": source,
                    "external_event_id": "42",
                    "attendance_mode": "online_live",
                    "start_value": start,
                    "start_precision": "day",
                }
            ]
        }
        run_targeted_extractions(
            post=post,
            post_types={"events"},
            config=_config(),
            calls={"event_extraction": lambda *_args, value=response: value},
            max_calls=20,
        )

    assert Event.objects.count() == 3
    assert Event.objects.filter(external_event_source="devpost").count() == 2
    assert Event.objects.filter(external_event_source="luma").count() == 1


def test_external_event_identity_promotes_a_later_explicit_date():
    first = _post("external-undated", author_handle="event_external_undated")
    second = _post("external-dated", author_handle="event_external_dated")

    def response(start_value=None):
        return {
            "records": [
                {
                    "brand_id": "anthropic",
                    "organization_name": "Qwen",
                    "title": "Qwen Cloud Hackathon",
                    "external_event_source": "devpost",
                    "external_event_id": "qwen-2026",
                    "attendance_mode": "online_live",
                    "start_value": start_value,
                    "start_precision": "day" if start_value else "unknown",
                }
            ]
        }

    for post, start in ((first, None), (second, "2026-09-20")):
        run_targeted_extractions(
            post=post,
            post_types={"events"},
            config=_config(),
            calls={"event_extraction": lambda *_args, value=start: response(value)},
            max_calls=20,
        )

    event = Event.objects.get()
    assert event.start_value == "2026-09-20"
    assert event.start_precision == "day"
    assert event.evidence.count() == 2


def test_conflicting_external_ids_do_not_merge_through_one_canonical_url():
    canonical_url = "https://events.qwen.example/cloud-hackathon"
    first = _post(
        "strong-conflict-first",
        source_urls=(canonical_url,),
        author_handle="strong_conflict_first",
    )
    second = _post(
        "strong-conflict-second",
        source_urls=(canonical_url,),
        author_handle="strong_conflict_second",
    )

    for post, source, external_id in (
        (first, "devpost", "42"),
        (second, "luma", "99"),
    ):
        response = {
            "records": [
                {
                    "brand_id": "anthropic",
                    "organization_name": "Qwen",
                    "title": "Qwen Cloud Hackathon",
                    "external_event_source": source,
                    "external_event_id": external_id,
                    "canonical_url": canonical_url,
                    "attendance_mode": "online_live",
                    "start_value": "2026-09-20",
                    "start_precision": "day",
                }
            ]
        }
        run_targeted_extractions(
            post=post,
            post_types={"events"},
            config=_config(),
            calls={"event_extraction": lambda *_args, value=response: value},
            max_calls=20,
        )

    assert Event.objects.count() == 2


def test_external_event_identity_combines_nonconflicting_partial_windows():
    first = _post("partial-window-start", author_handle="partial_window_start")
    second = _post("partial-window-end", author_handle="partial_window_end")
    records = [
        {
            "brand_id": "anthropic",
            "organization_name": "Qwen",
            "title": "Qwen Cloud Hackathon",
            "external_event_source": "devpost",
            "external_event_id": "partial-2026",
            "attendance_mode": "online_live",
            "start_value": "2026-09-20",
            "start_precision": "day",
        },
        {
            "brand_id": "anthropic",
            "organization_name": "Qwen",
            "title": "Qwen Cloud Hackathon",
            "external_event_source": "devpost",
            "external_event_id": "partial-2026",
            "attendance_mode": "online_live",
            "end_value": "2026-09-22",
            "end_precision": "day",
        },
    ]

    for post, record in zip((first, second), records, strict=True):
        run_targeted_extractions(
            post=post,
            post_types={"events"},
            config=_config(),
            calls={
                "event_extraction": lambda *_args, value=record: {"records": [value]}
            },
            max_calls=20,
        )

    event = Event.objects.get()
    assert event.start_value == "2026-09-20"
    assert event.end_value == "2026-09-22"
    assert event.evidence.count() == 2


def test_resolved_event_tracks_the_earliest_observation_during_backfill():
    later = _post("seen-later", author_handle="seen_later")
    earlier = _post("seen-earlier", author_handle="seen_earlier")
    earlier.fetched_at = later.fetched_at.replace(year=later.fetched_at.year - 1)
    earlier.save(update_fields=["fetched_at"])
    response = {
        "records": [
            {
                "brand_id": "anthropic",
                "organization_name": "Qwen",
                "title": "Qwen Cloud Hackathon",
                "attendance_mode": "online_live",
                "start_value": "2026-09-20",
                "start_precision": "day",
            }
        ]
    }

    for post in (later, earlier):
        run_targeted_extractions(
            post=post,
            post_types={"events"},
            config=_config(),
            calls={"event_extraction": lambda *_args: response},
            max_calls=20,
        )

    event = Event.objects.get()
    assert event.first_seen_at == earlier.fetched_at
    assert event.last_seen_at == later.fetched_at


def test_opportunity_links_to_event_resolved_from_another_post():
    first = _post("linked-event-first", author_handle="linked_event_first")
    second = _post("linked-event-second", author_handle="linked_event_second")

    event_response = {
        "records": [
            {
                "brand_id": "anthropic",
                "organization_name": "Qwen",
                "title": "Qwen Cloud Hackathon",
                "attendance_mode": "online_live",
                "start_value": "2026-09-20",
                "start_precision": "day",
            }
        ]
    }
    opportunity_response = {
        "records": [
            {
                "brand_id": "anthropic",
                "organization_name": "Qwen",
                "related_event_title": "Qwen Cloud Hackathon",
                "opportunity_type": "contest",
                "action_type": "submit a project",
                "benefit_type": "prize",
                "open_value": "2026-09-20",
                "open_precision": "day",
            }
        ]
    }
    run_targeted_extractions(
        post=first,
        post_types={"events"},
        config=_config(),
        calls={"event_extraction": lambda *_args: event_response},
        max_calls=20,
    )
    run_targeted_extractions(
        post=second,
        post_types={"events", "opportunities"},
        config=_config(),
        calls={
            "event_extraction": lambda *_args: event_response,
            "opportunity_extraction": lambda *_args: opportunity_response,
        },
        max_calls=20,
    )

    event = Event.objects.get()
    assert event.evidence.count() == 2
    assert Opportunity.objects.get().related_event == event


def test_event_source_post_is_protected_as_provenance():
    post = _post("protected-event-source", author_handle="protected_event_source")
    run_targeted_extractions(
        post=post,
        post_types={"events"},
        config=_config(),
        calls={
            "event_extraction": lambda *_args: {
                "records": [
                    {
                        "brand_id": "anthropic",
                        "organization_name": "Anthropic",
                        "title": "Research livestream",
                        "attendance_mode": "online_live",
                    }
                ]
            }
        },
        max_calls=20,
    )

    with pytest.raises(ProtectedError):
        post.delete()


def test_invalid_url_fails_atomically_and_records_sanitized_attempt():
    post = _post("invalid-job")
    response = {
        "records": [
            {
                "brand_id": "anthropic",
                "organization_name": "Anthropic",
                "title": "Researcher",
                "application_url": "javascript:alert(1)",
            }
        ]
    }
    result = run_targeted_extractions(
        post=post,
        post_types={"job_listings"},
        config=_config(),
        calls={"job_listing_extraction": lambda *args: response},
        max_calls=20,
    )
    assert result.failed_roles == ("job_listing_extraction",)
    assert JobListing.objects.count() == 0
    assert TargetedExtractionState.objects.get().status == "failed"
    attempt = TargetedExtractionAttempt.objects.get()
    assert attempt.error_code == "ValueError"
    assert {field.name for field in attempt._meta.fields}.isdisjoint(
        {"prompt", "source_text", "response"}
    )


def test_valid_but_unobserved_url_fails_source_binding():
    post = _post("unobserved-job-url")
    result = run_targeted_extractions(
        post=post,
        post_types={"job_listings"},
        config=_config(),
        calls={
            "job_listing_extraction": lambda *args: {
                "records": [
                    {
                        "brand_id": "anthropic",
                        "organization_name": "Anthropic",
                        "title": "Researcher",
                        "application_url": "https://invented.example/jobs/1",
                    }
                ]
            }
        },
        max_calls=20,
    )
    assert result.failed_roles == ("job_listing_extraction",)
    assert JobListing.objects.count() == 0


def test_known_brand_id_must_be_present_in_source_evidence():
    Brand.objects.create(nickname="deepseek", display_name="DeepSeek")
    post = _post("invented-brand", text="Anthropic is hiring.")
    result = run_targeted_extractions(
        post=post,
        post_types={"job_listings"},
        config=_config(),
        calls={
            "job_listing_extraction": lambda *args: {
                "records": [
                    {
                        "brand_id": "deepseek",
                        "organization_name": "DeepSeek",
                        "title": "Researcher",
                        "application_route_kind": "direct_message",
                    }
                ]
            }
        },
        max_calls=20,
    )

    assert result.failed_roles == ("job_listing_extraction",)
    assert JobListing.objects.count() == 0


def test_unknown_organization_candidate_keeps_every_source_and_seen_boundary():
    later = _post(
        "candidate-later",
        text="New AI Co is hiring a researcher. Apply by direct message.",
        brand_ids=(),
    )
    earlier = _post(
        "candidate-earlier",
        text="New AI Co is hiring an engineer. Apply by direct message.",
        brand_ids=(),
        author_handle="candidate_source_earlier",
    )
    earlier.fetched_at = later.fetched_at.replace(year=later.fetched_at.year - 1)
    earlier.save(update_fields=["fetched_at"])
    responses = {
        later.pk: {
            "records": [
                {
                    "brand_id": None,
                    "organization_name": "New AI Co",
                    "organization_handle": "new_ai_co",
                    "title": "Researcher",
                    "application_route_kind": "direct_message",
                }
            ]
        },
        earlier.pk: {
            "records": [
                {
                    "brand_id": None,
                    "organization_name": "New AI Co",
                    "organization_handle": "new_ai_co",
                    "title": "Engineer",
                    "application_route_kind": "direct_message",
                }
            ]
        },
    }

    for post in (later, earlier):
        result = run_targeted_extractions(
            post=post,
            post_types={"job_listings"},
            config=_config(),
            calls={
                "job_listing_extraction": (
                    lambda *_args, response=responses[post.pk]: response
                )
            },
            max_calls=20,
        )
        assert result.organization_candidates_written == int(post == later)

    candidate = BrandDiscoveryCandidate.objects.get()
    assert candidate.first_observed_at == earlier.fetched_at
    assert candidate.last_observed_at == later.fetched_at
    assert candidate.source_identities == [
        f"post:{later.pk}",
        f"post:{earlier.pk}",
    ]


def test_failed_targeted_role_retries_and_then_converges():
    post = _post("retry-event", text="Attend our live workshop tomorrow.")
    responses = iter(
        [
            {"records": [{"attendance_mode": "invalid"}]},
            {
                "records": [
                    {
                        "brand_id": "anthropic",
                        "organization_name": "Anthropic",
                        "title": "Live workshop",
                        "attendance_mode": "online_live",
                        "source_status": "scheduled",
                    }
                ]
            },
        ]
    )

    def provider(*_args):
        return next(responses)

    first = run_targeted_extractions(
        post=post,
        post_types={"events"},
        config=_config(),
        calls={"event_extraction": provider},
        max_calls=20,
    )
    second = run_targeted_extractions(
        post=post,
        post_types={"events"},
        config=_config(),
        calls={"event_extraction": provider},
        max_calls=20,
    )

    assert first.failed_roles == ("event_extraction",)
    assert second.failed_roles == ()
    assert Event.objects.count() == 1
    state = TargetedExtractionState.objects.get()
    assert state.status == "succeeded"
    assert state.attempts == 2
    assert TargetedExtractionAttempt.objects.count() == 2


def test_changed_source_context_gets_a_new_attempt_without_duplicate_entity():
    post = _post("changed-context", text="Attend our live workshop.")
    calls = 0

    def provider(*_args):
        nonlocal calls
        calls += 1
        return {
            "records": [
                {
                    "brand_id": "anthropic",
                    "organization_name": "Anthropic",
                    "title": "Live workshop",
                    "attendance_mode": "online_live",
                }
            ]
        }

    first = run_targeted_extractions(
        post=post,
        post_types={"events"},
        config=_config(),
        calls={"event_extraction": provider},
        max_calls=20,
    )
    post.quoted_text = "Updated source context"
    post.save(update_fields=["quoted_text"])
    second = run_targeted_extractions(
        post=post,
        post_types={"events"},
        config=_config(),
        calls={"event_extraction": provider},
        max_calls=20,
    )

    assert first.calls_made == 1
    assert second.calls_made == 1
    assert calls == 2
    assert Event.objects.count() == 1
    assert TargetedExtractionAttempt.objects.count() == 2


def test_targeted_provider_adapter_uses_role_model_timeout_and_usage():
    captured = {}

    class FakeClient:
        _base_url = "https://api.deepseek.com/anthropic"

        def messages_create(self, **kwargs):
            captured.update(kwargs)
            return {
                "content": [{"type": "text", "text": '{"records":[]}'}],
                "usage": {"input_tokens": 12, "output_tokens": 3},
            }

    calls = build_targeted_extraction_calls(
        client=FakeClient(),
        roles={"job_listing_extraction": object()},
        timeout_seconds=17,
    )
    response = calls["job_listing_extraction"](
        "system", "user", "deepseek-v4-flash", 4000
    )

    assert captured == {
        "model": "deepseek-v4-flash",
        "max_tokens": 4000,
        "system": "system",
        "messages": [{"role": "user", "content": "user"}],
        "timeout": 17,
    }
    assert response == {
        "records": [],
        "usage": {"input_tokens": 12, "output_tokens": 3},
    }


def test_targeted_work_defers_before_transport_when_cycle_deadline_is_too_low():
    post = _post("deadline-event", text="Attend our live workshop.")
    provider_called = False

    def provider(*_args):
        nonlocal provider_called
        provider_called = True
        return {"records": []}

    class Deadline:
        def can_start(self, _seconds):
            return False

    result = run_targeted_extractions(
        post=post,
        post_types={"events"},
        config=_config(),
        calls={"event_extraction": provider},
        max_calls=20,
        deadline=Deadline(),
    )
    assert provider_called is False
    assert result.deferred_roles == ("event_extraction",)
    assert TargetedExtractionState.objects.count() == 0


def test_personnel_extraction_receives_publication_and_collection_clocks():
    import json
    from datetime import datetime

    post = _post("personnel-clock", text="Joining Anthropic next month")
    post.created_at = datetime(2026, 8, 15, 3, 0, tzinfo=UTC)
    post.save(update_fields=["created_at"])
    requests = []

    def provider(system, user, model, max_tokens):
        requests.append(json.loads(user))
        return {"records": []}

    result = run_targeted_extractions(
        post=post,
        post_types={"personnel_changes"},
        config=_config(),
        calls={"personnel_change_extraction": provider},
        max_calls=1,
    )
    assert result.calls_made == 1
    assert requests[0]["source_published_at"] == post.created_at.isoformat()
    assert requests[0]["source_observed_at"] == post.fetched_at.isoformat()


def test_personnel_extraction_keeps_responsibility_and_enriches_empty_fields():
    from django.db import transaction

    from core.targeted_extraction import _persist_personnel

    post = _post("personnel-description", text="I lead strategic research on the Research team at Anthropic.")
    record = {"person_name": "Anna Wang", "person_handle": "a_nnawang", "brand_id": "anthropic", "organization_name": "Anthropic", "affiliation_type": "employment", "status": "current", "start_date_precision": "unknown", "end_date_precision": "unknown"}
    with transaction.atomic():
        _persist_personnel(post, [record], "first")
        _persist_personnel(post, [{**record, "description": "Leads strategic research", "team": "Research"}], "second")
    affiliation = PersonBrandAffiliation.objects.get()
    assert affiliation.description == "Leads strategic research"
    assert affiliation.team == "Research"
    with transaction.atomic():
        _persist_personnel(post, [{**record, "description": "Conflicting description", "team": "Different"}], "third")
    affiliation.refresh_from_db()
    assert affiliation.description == "Leads strategic research"
    assert affiliation.team == "Research"


def test_profile_extraction_rejects_quote_from_unrelated_snapshot():
    from django.db import transaction

    from core.targeted_extraction import _persist_profile_personnel

    post = _post("profile-quote-check", text="Unrelated post")
    snapshot = AccountProfileSnapshot.objects.create(account=post.author, profile_hash="d" * 64, first_observed_at=post.fetched_at, last_observed_at=post.fetched_at, first_source_kind="post", first_source_post=post, description="Researcher at Anthropic", present_fields=["description"])
    record = {"person_name": "Anna Wang", "person_handle": "a_nnawang", "brand_id": "anthropic", "organization_name": "Anthropic", "source_profile_snapshot_id": snapshot.pk, "source_quote": "Invented work"}
    with pytest.raises(ValueError, match="quote"), transaction.atomic():
        _persist_profile_personnel(post, [record], "test")
    assert not PersonBrandAffiliation.objects.exists()


def test_same_version_enrichment_preserves_both_extraction_payloads():
    from core.geolocation_evidence import source_evidence
    from core.targeted_extraction import _persist_personnel

    post = _post("same-version-enrichment", text="Research at Anthropic")
    original = {"person_name": "Anna Wang", "person_handle": "a_nnawang", "brand_id": "anthropic", "organization_name": "Anthropic", "status": "current"}
    enriched = {**original, "description": "Research"}
    _persist_personnel(post, [original], "same-version")
    _persist_personnel(post, [enriched], "same-version")
    _persist_personnel(post, [enriched], "same-version")
    rows = list(PersonBrandAffiliationEvidence.objects.filter(source_post=post))
    assert len(rows) == 2
    payloads = [source_evidence(row).extracted_claim_data for row in rows]
    assert original in payloads and enriched in payloads


def test_profile_extraction_rejects_irrelevant_quote_despite_brand_in_post():
    from core.targeted_extraction import _persist_profile_personnel

    post = _post("profile-irrelevant-quote", text="Anthropic announced news")
    snapshot = AccountProfileSnapshot.objects.create(account=post.author, profile_hash="e" * 64, first_observed_at=post.fetched_at, last_observed_at=post.fetched_at, first_source_kind="post", first_source_post=post, description="Researcher at Anthropic", present_fields=["description"])
    record = {"person_name": "Anna Wang", "person_handle": "a_nnawang", "brand_id": "anthropic", "organization_name": "Anthropic", "source_profile_snapshot_id": snapshot.pk, "source_quote": "Researcher"}
    with pytest.raises(ValueError, match="source evidence"):
        _persist_profile_personnel(post, [record], "test")


def test_profile_prompt_does_not_date_bio_using_old_post():
    from core.targeted_extraction import _prompts

    post = _post("profile-time-context", text="Old post")
    system, _ = _prompts("profile_affiliation_extraction", post)
    assert "Do not use the post publication time to date a profile" in system
    assert "relative employment dates unknown" in system


def test_personnel_relative_date_request_cache_changes_with_source_date():
    from datetime import UTC, datetime

    post = _post("relative-date-cache", text="Joining Anthropic next month")
    post.created_at = datetime(2026, 8, 15, tzinfo=UTC)
    post.save(update_fields=["created_at"])
    requests = []
    def provider(system, user, model, max_tokens):
        requests.append(user)
        return {"records": []}
    kwargs = {"post": post, "post_types": {"personnel_changes"}, "config": _config(), "calls": {"personnel_change_extraction": provider}, "max_calls": 1}
    assert run_targeted_extractions(**kwargs).calls_made == 1
    assert run_targeted_extractions(**kwargs).calls_made == 0
    post.created_at = datetime(2026, 9, 15, tzinfo=UTC)
    post.save(update_fields=["created_at"])
    assert run_targeted_extractions(**kwargs).calls_made == 1
    assert len(requests) == 2 and requests[0] != requests[1]


def test_targeted_capacity_refusal_records_no_provider_attempt(monkeypatch):
    from x_monitor.attribution import LLMCallBudgetExhausted

    class RefusedClient:
        def messages_create(self, **kwargs):
            raise LLMCallBudgetExhausted("enrichment_batch_budget_exhausted")

    emitted = []
    monkeypatch.setattr("core.targeted_extraction.emit_attempt", lambda *a, **kw: emitted.append(kw))
    calls = build_targeted_extraction_calls(client=RefusedClient(), roles=_config().roles, timeout_seconds=1)
    post = _post("before-dispatch", text="Attend our live workshop.")
    result = run_targeted_extractions(post=post, post_types={"events"}, config=_config(),
                                     calls=calls, max_calls=1)
    assert emitted == []
    assert (result.calls_made, result.deferred_roles, result.failed_roles) == (0, ("event_extraction",), ())
    pending = TargetedExtractionState.objects.get(post=post)
    assert pending.status == "pending" and pending.attempts == 0
    assert not pending.attempt_events.exists()


@pytest.mark.parametrize("bad, code", [
    ({"records": [], "untrusted provider text": True}, "release_response_extra_fields"),
    ({"missing_field": 1}, "release_response_missing_records"),
    ({"records": {"title": "a model"}}, "release_response_records_type"),
    ({"records": [None]}, "release_response_record_type"),
    ([], "release_response_type"),
    ({"records": [{}] * 101}, "release_response_too_many_records"),
])
def test_invalid_release_response_records_only_bounded_reason(monkeypatch, bad, code):
    from core import classified_product_releases

    post = _post("invalid-release-response", text="Qwen released Qwen4.", brand_ids=("qwen",))
    monkeypatch.setattr(classified_product_releases, "classifier_owns_release_extraction", lambda _: True)
    monkeypatch.setattr(classified_product_releases, "selected_release_revision", lambda _: None)
    result = run_targeted_extractions(
        post=post, post_types={"releases_updates"}, config=_config(), max_calls=1,
        calls={"model_release_extraction": lambda *_: bad},
        release_persist=lambda *_: pytest.fail("invalid release reached the writer"),
    )
    assert result.failed_roles == ("model_release_extraction",)
    assert TargetedExtractionAttempt.objects.get().error_code == code
    assert TargetedExtractionState.objects.get(post=post).last_error_code == code


def test_pulse_writer_dispatches_the_v2_release_contract():
    post = _post("minimax-wrapper", text="Introducing MiniMax H3-Image.")
    row = {"model_name": "MiniMax H3-Image", "source_excerpt": post.text}
    saved = []
    outcome = run_targeted_extractions(
        post=post, post_types={"releases_updates"}, config=_config(), max_calls=1,
        calls={"model_release_extraction": lambda *_: pytest.fail("legacy release request"),
               "model-release-extraction-v2": lambda *_: {"records": [row]}},
        release_persist=lambda _, records, version: saved.append((records, version)) or (1, 0, 0),
    )
    assert outcome.calls_made == 1 and not outcome.failed_roles
    assert saved == [([row], "model-release-extraction-v2")]
