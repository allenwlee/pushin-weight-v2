"""Exercise the real harvester/classifier/publisher with offline transports."""

import json
from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from django.core.management import call_command
from django.db import connection
from django.utils import timezone

from core import models, product_release_dossiers
from core.classified_product_releases import (
    read_publication_findings,
    selected_release_revision,
)
from monitor import cycle
from tests.test_compressed_classifier import answers, case, extraction
from tests.test_geolocation_access import (
    serving_login,  # noqa: F401 -- production-style PostgreSQL role
)
from tests.test_post_enrichment_queue import _cfg

pytestmark = [pytest.mark.requires_postgres, pytest.mark.django_db(transaction=True)]


class CombinedTransport:
    request_profile = "compressed8_pulse_v1"
    request_identity = "fixture-combined"
    release_channels = ("api", "weights")
    model = "deepseek-ai/DeepSeek-V4-Flash-0731"

    def __init__(self, *, empty=False):
        self.calls = []
        self.document = extraction()
        if empty:
            self.document["release_findings"]["findings"] = []

    def messages_create(self, **kwargs):
        self.calls.append(kwargs)
        if kwargs["model"].startswith("deepseek"):
            return deepcopy(self.document)
        response = answers(json.loads(kwargs["messages"][0]["content"]))
        for index, finding in enumerate(self.document["release_findings"]["findings"]):
            if finding.get("issuer_evidence") is not None:
                response["answers"][f"release:{index}:issuer_supported"]["noul"] = 0.9
        return response


def test_switch_to_two_role_preserves_saved_release_findings(monkeypatch):
    from tests.test_u18_two_role_foundation import FixedSlotTwoRoleTransport

    state, runner, _ = setup_cycle(monkeypatch)
    runner._run_post_fetch([], run_id="before-switch")
    original = read_publication_findings(state.post_id)
    assert original

    state.refresh_from_db()
    state.post.text += " Additional source context."
    state.post.save(update_fields=["text"])
    state.classification_status = "pending"
    state.classification_next_attempt_at = None
    state.save(update_fields=["classification_status", "classification_next_attempt_at"])
    runner.cfg.llm.classifier_pipeline = "two_role"
    runner._post_fetch_clients["classification"] = FixedSlotTwoRoleTransport()
    runner._run_post_fetch([], run_id="after-switch")

    state.refresh_from_db()
    assert state.classification_status == "succeeded"
    findings = read_publication_findings(state.post_id)
    assert findings is not None
    assert [row["finding"] for row in findings] == [row["finding"] for row in original]


def test_switch_reuses_unchanged_combined_release_without_new_extraction(monkeypatch, settings):
    from tests.test_u18_two_role_foundation import FixedSlotTwoRoleTransport

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    state, runner, _ = setup_cycle(monkeypatch)
    runner._run_post_fetch([], run_id="combined-before-switch")
    original = read_publication_findings(state.pk)
    assert original
    state.refresh_from_db()
    state.classification_status = "pending"
    state.classification_next_attempt_at = None
    state.save(update_fields=["classification_status", "classification_next_attempt_at"])
    runner.cfg.llm.classifier_pipeline = "two_role"
    runner.cfg.targeted_extraction.enabled = True
    runner._post_fetch_clients["classification"] = FixedSlotTwoRoleTransport()
    calls = []
    runner._targeted_extraction_calls["model_release_extraction"] = lambda *_: calls.append(True)
    runner._run_post_fetch([], run_id="unchanged-after-switch")
    assert calls == []
    assert [row["finding"] for row in read_publication_findings(state.pk)] == [row["finding"] for row in original]


def test_two_role_release_extraction_reaches_pulse(monkeypatch, tmp_path, settings):
    from monitor import pulse_control
    from monitor.pulse_processing import process_saved_findings
    from tests.test_u18_two_role_foundation import FixedSlotTwoRoleTransport

    class ReleaseTransport(FixedSlotTwoRoleTransport):
        def messages_create(self, **kwargs):
            response = super().messages_create(**kwargs)
            for decision in response["decisions"].values():
                if "post_types" in decision:
                    decision["post_types"] = ["releases_updates"]
            return response

    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    pulse_control.initialize(directory=tmp_path, state="running", actor="fixture", reason="test")
    state, runner, _ = setup_cycle(monkeypatch, official=True)
    runner.cfg.llm.classifier_pipeline = "two_role"
    runner.cfg.targeted_extraction.enabled = True
    transport = ReleaseTransport()
    runner._post_fetch_clients["classification"] = transport
    runner._targeted_extraction_calls["model_release_extraction"] = lambda *_: {
        "records": [{
            "model_name": "Qwen4",
            "brand_id": "qwen",
            "organization_name": "Qwen",
            "publisher_relation": "source_author", "novelty": "new_release",
            "source_excerpt": "We released Qwen4 weights today.",
            "categories": ["model-llm"],
        }]
    }
    runner._run_post_fetch([], run_id="two-role-release")

    findings = read_publication_findings(state.post_id)
    assert findings and findings[0]["finding"]["observed_name"] == "Qwen4"
    assert models.RareTypeCategoryAssignment.objects.filter(post_id=state.pk, brand_id="qwen", category="model-llm").exists()
    assert models.ProductVerificationProposal.objects.filter(source_post_id=state.pk, observed_name="Qwen4").exists()
    models.TargetedExtractionState.objects.filter(post_id=state.pk, role="model_release_extraction").update(
        status="failed", updated_at=timezone.now() - timedelta(minutes=2),
    )
    assert read_publication_findings(state.pk)[0]["finding"]["observed_name"] == "Qwen4"
    models.TargetedExtractionState.objects.filter(post_id=state.pk, role="model_release_extraction").update(status="succeeded")
    process_saved_findings()
    assert models.Product.objects.filter(display_name="Qwen4", brand_id="qwen").exists()
    claim_count = models.EventDossierClaim.objects.count()
    state.refresh_from_db()
    state.classification_status = "pending"
    state.classification_next_attempt_at = None
    state.save(update_fields=["classification_status", "classification_next_attempt_at"])
    runner._run_post_fetch([], run_id="two-role-release-retry")
    process_saved_findings()
    assert models.Product.objects.filter(display_name="Qwen4", brand_id="qwen").count() == 1
    assert models.EventDossierClaim.objects.count() == claim_count


def test_feed_and_release_request_survive_interruption(monkeypatch, settings):
    from core import targeted_extraction
    from scripts.database_lock import DatabaseLockError
    from tests.test_u18_two_role_foundation import FixedSlotTwoRoleTransport

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    state, runner, _ = setup_cycle(monkeypatch, official=True)
    runner.cfg.llm.classifier_pipeline = "two_role"
    runner.cfg.targeted_extraction.enabled = True
    runner._post_fetch_clients["classification"] = FixedSlotTwoRoleTransport()
    monkeypatch.setattr(targeted_extraction, "run_targeted_extractions", lambda **_: (_ for _ in ()).throw(RuntimeError("interrupted")))
    with pytest.raises(DatabaseLockError) as error:
        runner._run_post_fetch([], run_id="feed-then-interruption")
    assert isinstance(error.value.__cause__, RuntimeError)
    assert str(error.value.__cause__) == "interrupted"
    state.refresh_from_db()
    assert state.classification_status == "succeeded"
    assert models.TargetedExtractionState.objects.filter(post_id=state.pk, role="model_release_extraction", status="pending").exists()


def test_malformed_source_url_does_not_block_feed_or_release_queue(monkeypatch, settings):
    from tests.test_u18_two_role_foundation import FixedSlotTwoRoleTransport

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    state, runner, _ = setup_cycle(monkeypatch, official=True)
    state.post.text = "We released Qwen4 today. https:///broken"
    state.post.save(update_fields=["text"])
    runner.cfg.llm.classifier_pipeline = "two_role"
    runner.cfg.targeted_extraction.enabled = True
    runner.cfg.targeted_extraction.max_calls_per_cycle = 0
    runner._post_fetch_clients["classification"] = FixedSlotTwoRoleTransport()
    runner._run_post_fetch([], run_id="release-malformed-source-url")
    state.refresh_from_db()
    assert state.classification_status == "succeeded"
    assert models.TargetedExtractionState.objects.filter(post_id=state.pk, role="model_release_extraction", status="pending").exists()


def test_unnamed_release_keeps_category_without_verification_proposal(monkeypatch, settings):
    from tests.test_u18_two_role_foundation import FixedSlotTwoRoleTransport

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    state, runner, _ = setup_cycle(monkeypatch, official=True)
    runner.cfg.llm.classifier_pipeline = "two_role"
    runner.cfg.targeted_extraction.enabled = True
    runner._post_fetch_clients["classification"] = FixedSlotTwoRoleTransport()
    runner._targeted_extraction_calls["model_release_extraction"] = lambda *_: {"records": [{
        "brand_id": "qwen", "publisher_relation": "source_author", "source_excerpt": "We released Qwen4 weights today.",
        "categories": ["model-llm"], "novelty": "unresolved",
    }]}
    runner._run_post_fetch([], run_id="unnamed-release-signal")
    assert models.RareTypeCategoryAssignment.objects.filter(post_id=state.pk, category="model-llm").exists()
    assert not models.ProductVerificationProposal.objects.filter(source_post_id=state.pk).exists()


def test_malformed_profile_url_does_not_abort_multi_post_feed_batch(monkeypatch, settings):
    from tests.test_post_enrichment_queue import _state
    from tests.test_u18_two_role_foundation import FixedSlotTwoRoleTransport

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    state, runner, _ = setup_cycle(monkeypatch, official=True)
    state.post.author_profile_bio = {"description": "Qwen", "entities": {"url": {"urls": [
        {"expanded_url": "https://[invalid"},
    ]}}}
    state.post.save(update_fields=["author_profile_bio"])
    other = _state("unrelated-feed-post")
    monkeypatch.setattr(cycle, "_classification_tracked_brand_catalog", lambda: [
        {"brand_id": "qwen", "display_name": "Qwen", "aliases": ["Qwen"], "products": [], "accounts": []},
        {"brand_id": "deepseek", "display_name": "DeepSeek", "aliases": ["DeepSeek"], "products": [], "accounts": []},
    ])
    runner.cfg.llm.classifier_pipeline = "two_role"
    runner.cfg.targeted_extraction.enabled = True
    runner.cfg.targeted_extraction.max_calls_per_cycle = 0
    runner._post_fetch_clients["classification"] = FixedSlotTwoRoleTransport()
    runner._run_post_fetch([], run_id="malformed-profile-batch")
    state.refresh_from_db()
    other.refresh_from_db()
    assert state.classification_status == other.classification_status == "succeeded"


def test_edited_post_without_release_supersedes_old_release(monkeypatch, settings):
    from tests.test_u18_two_role_foundation import FixedSlotTwoRoleTransport

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    state, runner, _ = setup_cycle(monkeypatch, official=True)
    runner.cfg.llm.classifier_pipeline = "two_role"
    runner.cfg.targeted_extraction.enabled = True
    runner._post_fetch_clients["classification"] = FixedSlotTwoRoleTransport()
    runner._targeted_extraction_calls["model_release_extraction"] = lambda *_: {
        "records": [{"model_name": "Qwen4", "brand_id": "qwen", "organization_name": "Qwen",
                     "publisher_relation": "source_author", "novelty": "new_release",
                     "source_excerpt": "We released Qwen4 weights today.", "categories": ["model-llm"]}]
    }
    runner._run_post_fetch([], run_id="before-release-edit")
    original = read_publication_findings(state.pk)
    assert original and original[0]["finding"]["observed_name"] == "Qwen4"
    assert models.RareTypeCategoryAssignment.objects.filter(post_id=state.pk, category="model-llm").exists()
    proposal = models.ProductVerificationProposal.objects.get(source_post_id=state.pk, observed_name="Qwen4")
    old_claim = original[0]["anchor_claim_id"]
    state.refresh_from_db()
    state.post.text = "Qwen is a useful model."
    state.post.save(update_fields=["text"])
    state.classification_status = "pending"
    state.classification_next_attempt_at = None
    state.save(update_fields=["classification_status", "classification_next_attempt_at"])
    runner._targeted_extraction_calls["model_release_extraction"] = lambda *_: {"records": []}
    runner.cfg.targeted_extraction.max_calls_per_cycle = 0
    runner._run_post_fetch([], run_id="after-release-edit")
    assert read_publication_findings(state.pk) is None
    assert models.EventDossierClaim.objects.filter(pk=old_claim).exists()
    models.TargetedExtractionState.objects.filter(post_id=state.pk, role="model_release_extraction").update(
        updated_at=timezone.now() - timedelta(minutes=2),
    )
    runner.cfg.targeted_extraction.max_calls_per_cycle = 1
    runner._run_post_fetch([], run_id="release-edit-reassessment")
    assert read_publication_findings(state.pk) == ()
    assert models.EventDossierClaim.objects.filter(pk=old_claim).exists()
    assert not models.RareTypeCategoryAssignment.objects.filter(post_id=state.pk, classification_version="model-release-extraction-v2").exists()
    proposal.refresh_from_db()
    assert "automatic_verification_stopped:release_superseded" in proposal.rule_trace
    state.refresh_from_db()
    state.post.text = "We released Qwen4 weights today."
    state.post.save(update_fields=["text"])
    state.classification_status = "pending"
    state.classification_next_attempt_at = None
    state.save(update_fields=["classification_status", "classification_next_attempt_at"])
    runner._targeted_extraction_calls["model_release_extraction"] = lambda *_: {
        "records": [{"model_name": "Qwen4", "brand_id": "qwen", "organization_name": "Qwen",
                     "publisher_relation": "source_author", "novelty": "new_release",
                     "source_excerpt": "We released Qwen4 weights today.", "categories": ["model-llm"]}]
    }
    runner._run_post_fetch([], run_id="release-edit-reverted")
    assert read_publication_findings(state.pk)[0]["finding"]["observed_name"] == "Qwen4"
    proposal.refresh_from_db()
    assert "automatic_verification_stopped:release_superseded" not in proposal.rule_trace


def test_edit_during_release_request_cannot_publish_old_answer(monkeypatch, settings):
    from tests.test_u18_two_role_foundation import FixedSlotTwoRoleTransport

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    state, runner, _ = setup_cycle(monkeypatch, official=True)
    runner.cfg.llm.classifier_pipeline = "two_role"
    runner.cfg.targeted_extraction.enabled = True
    runner._post_fetch_clients["classification"] = FixedSlotTwoRoleTransport()

    def respond(*_):
        runner._persist_items([{"id": str(state.pk), "author_id": "123456789", "author_handle": "QwenOfficial",
                                "text": "Qwen is a useful model.", "brand_ids": ["qwen"],
                                "mentions": [], "classifications": {}}])
        return {"records": [{"model_name": "Qwen4", "brand_id": "qwen",
                              "source_excerpt": "We released Qwen4 weights today.", "categories": ["model-llm"]}]}

    runner._targeted_extraction_calls["model_release_extraction"] = respond
    runner._run_post_fetch([], run_id="edit-during-release-request")
    release = models.TargetedExtractionState.objects.get(post_id=state.pk, role="model_release_extraction")
    assert release.status == "pending"
    assert read_publication_findings(state.pk) is None
    assert models.TargetedExtractionAttempt.objects.filter(state=release, error_code="input_superseded").exists()


@pytest.mark.parametrize("updated_parent", [
    "The earlier announcement was incorrect.",
    "We released Qwen4 weights today. Also, Qwen5 is now available.",
])
def test_parent_edit_requeues_reply_with_stale_release_evidence(monkeypatch, settings, updated_parent):
    from core.product_release_detection_queue import drain_posts, enqueue_posts
    from tests.test_u18_two_role_foundation import FixedSlotTwoRoleTransport

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    state, runner, _ = setup_cycle(monkeypatch, official=True)
    parent = models.Post.objects.create(tweet_id="release-parent", text="We released Qwen4 weights today.")
    models.PostEnrichmentState.objects.create(post=parent)
    state.post.text = "Interesting announcement."
    state.post.in_reply_to_id = parent.pk
    state.post.save(update_fields=["text", "in_reply_to_id"])
    runner.cfg.llm.classifier_pipeline = "two_role"
    runner.cfg.targeted_extraction.enabled = True
    monkeypatch.setattr("x_monitor.config.load_config", lambda _path: runner.cfg)
    runner._post_fetch_clients["classification"] = FixedSlotTwoRoleTransport()
    runner._targeted_extraction_calls["model_release_extraction"] = lambda *_: {"records": [{
        "model_name": "Qwen4", "brand_id": "qwen", "publisher_relation": "attributed_party",
        "organization_name": "Qwen4", "source_excerpt": "We released Qwen4 weights today.",
        "categories": ["model-llm"],
    }]}
    runner._run_post_fetch([], run_id="reply-parent-before-edit")
    original_claim = read_publication_findings(state.pk)[0]["anchor_claim_id"]
    parent.text = updated_parent
    parent.save(update_fields=["text"])
    assert read_publication_findings(state.pk) is None
    enqueue_posts([parent.pk])
    drain_posts(post_ids=[parent.pk], classified_only=True)
    drain_posts(post_ids=[state.pk], classified_only=True)
    release = models.TargetedExtractionState.objects.get(post_id=state.pk, role="model_release_extraction")
    assert release.status == "pending"
    assert models.EventDossierClaim.objects.filter(pk=original_claim).exists()


@pytest.mark.parametrize("change", ["text", "url", "profile", "retweet"])
def test_harvested_edit_queues_release_reassessment_without_reclassifying(monkeypatch, settings, change):
    from tests.test_u18_two_role_foundation import FixedSlotTwoRoleTransport

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    state, runner, _ = setup_cycle(monkeypatch, official=True)
    runner.cfg.llm.classifier_pipeline = "two_role"
    runner.cfg.targeted_extraction.enabled = True
    transport = FixedSlotTwoRoleTransport()
    runner._post_fetch_clients["classification"] = transport
    runner._targeted_extraction_calls["model_release_extraction"] = lambda *_: {
        "records": [{"model_name": "Qwen4", "brand_id": "qwen", "organization_name": "Qwen",
                     "publisher_relation": "source_author", "novelty": "new_release",
                     "source_excerpt": "We released Qwen4 weights today.", "categories": ["model-llm"]}]
    }
    runner._run_post_fetch([], run_id="before-harvested-edit")
    assert read_publication_findings(state.pk)
    proposal = models.ProductVerificationProposal.objects.get(source_post_id=state.pk, observed_name="Qwen4")
    item = {"id": str(state.pk), "author_id": "123456789", "author_handle": "QwenOfficial",
            "text": "Qwen is a useful model." if change == "text" else "We released Qwen4 weights today.",
            "brand_ids": ["qwen"], "mentions": [], "classifications": {}}
    if change == "url":
        item["entities"] = {"urls": [{"expanded_url": "https://huggingface.co/qwen/qwen4"}]}
    if change == "profile":
        item["author_description"] = "Updated Qwen publisher profile"
    if change == "retweet":
        item["is_retweet"] = True
    assert runner._persist_items([item])[1] == 1
    state.refresh_from_db()
    assert state.classification_status == "succeeded" and len(transport.calls) == 2
    assert read_publication_findings(state.pk) is None
    proposal.refresh_from_db()
    assert "automatic_verification_stopped:release_reassessment_pending" in proposal.rule_trace
    assert models.TargetedExtractionState.objects.filter(post_id=state.pk, role="model_release_extraction", status="pending").exists()


def test_new_brand_reopens_classification_and_release(monkeypatch, settings):
    from tests.test_u18_two_role_foundation import FixedSlotTwoRoleTransport

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    state, runner, _ = setup_cycle(monkeypatch, official=True)
    runner.cfg.llm.classifier_pipeline = "two_role"
    runner.cfg.targeted_extraction.enabled = True
    runner._post_fetch_clients["classification"] = FixedSlotTwoRoleTransport()
    runner._targeted_extraction_calls["model_release_extraction"] = lambda *_: {"records": [{
        "model_name": "Qwen4", "brand_id": "qwen", "publisher_relation": "source_author",
        "source_excerpt": "We released Qwen4 weights today.", "categories": ["model-llm"],
    }]}
    runner._run_post_fetch([], run_id="before-brand-added")
    assert read_publication_findings(state.pk)
    models.Brand.objects.create(nickname="deepseek", display_name="DeepSeek")
    runner._persist_items([{"id": str(state.pk), "author_id": "123456789", "author_handle": "QwenOfficial",
                            "text": "We released Qwen4 weights today.", "brand_ids": ["qwen", "deepseek"],
                            "mentions": [cycle.MentionRow(str(state.pk), "deepseek", "body_keyword", "DeepSeek", "2026-11-23T00:00:00Z")],
                            "classifications": {}}])
    state.refresh_from_db()
    assert state.classification_status == "pending"
    assert models.TargetedExtractionState.objects.get(post_id=state.pk, role="model_release_extraction").status == "pending"


def test_detection_queue_prioritizes_completed_two_role_classification(monkeypatch, settings):
    from core.product_release_detection_queue import drain_posts, enqueue_posts
    from tests.test_u18_two_role_foundation import FixedSlotTwoRoleTransport

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    old = models.Post.objects.create(tweet_id="older-unclassified", text="A post")
    models.PostEnrichmentState.objects.create(post=old)
    enqueue_posts([old.pk])
    state, runner, _ = setup_cycle(monkeypatch)
    runner.cfg.llm.classifier_pipeline = "two_role"
    runner.cfg.targeted_extraction.enabled = True
    runner._post_fetch_clients["classification"] = FixedSlotTwoRoleTransport()
    runner._run_post_fetch([], run_id="two-role-priority")
    models.ProductReleaseDetectionState.objects.filter(post=old).update(
        completed_at=None, retry_at=None, requested_at=timezone.now() - timedelta(hours=1),
    )
    enqueue_posts([state.pk])
    drain_posts(limit=1, classified_only=True)
    old_state = models.ProductReleaseDetectionState.objects.get(post=old)
    assert old_state.completed_at is None and old_state.retry_at is None


@pytest.mark.parametrize("limit", [1, 2, 3])
def test_saved_targeted_release_advances_among_older_two_role_finals(monkeypatch, tmp_path, settings, limit):
    """GLM-5.4 had a separate release publication while older posts had only feed labels."""
    from monitor import pulse_control
    from monitor.pulse_processing import process_saved_findings
    from tests.test_u18_two_role_foundation import FixedSlotTwoRoleTransport

    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    pulse_control.initialize(directory=tmp_path, state="running", actor="fixture", reason="test")
    old, runner, _ = setup_cycle(monkeypatch, official=True)
    old.post.text = "I have been using Qwen."
    old.post.save(update_fields=["text"])
    runner.cfg.llm.classifier_pipeline = "two_role"
    runner.cfg.targeted_extraction.enabled = False
    runner._post_fetch_clients["classification"] = FixedSlotTwoRoleTransport()
    with monkeypatch.context() as setup:
        setup.setattr("monitor.pulse_processing.process_saved_findings", dict)
        setup.setattr("core.product_release_acquisition.dispatch_due_recovery", dict)
        runner._run_post_fetch([], run_id="older-feed-only")
        for post_id in ("saved-release", "second-release-report"):
            release = models.Post.objects.create(
                tweet_id=post_id, text="We released Qwen4 weights today.",
                lang="en", lang_detected="en", author=old.post.author, author_handle=old.post.author_handle,
            )
            cycle._persist_attribution(release, ["qwen"], [])
            models.PostBrand.objects.create(post=release, brand_id="qwen")
            models.PostEnrichmentState.objects.create(post=release, translation_status="succeeded")
        runner.cfg.targeted_extraction.enabled = True
        runner._targeted_extraction_calls["model_release_extraction"] = lambda *_: {
            "records": [{"model_name": "Qwen4", "brand_id": "qwen", "organization_name": "Qwen",
                         "publisher_relation": "source_author", "novelty": "new_release",
                         "source_excerpt": release.text, "categories": ["model-llm"]}]
        }
        runner._run_post_fetch([], run_id="ready-targeted-release")

    # Put both published findings inside the queue, beyond the bounded scan
    # of either end. Keep one older feed final eligible for ordinary recovery.
    now = timezone.now()
    edges = [models.Post(tweet_id=f"pending-{i}") for i in range(64)]
    models.Post.objects.bulk_create(edges)
    models.ProductReleaseDetectionState.objects.bulk_create([
        models.ProductReleaseDetectionState(post=post, requested_at=now + timedelta(hours=-1 if i < 32 else 1))
        for i, post in enumerate(edges)
    ])
    queue = models.ProductReleaseDetectionState.objects
    queue.filter(post=old.post).update(requested_at=now - timedelta(hours=2), completed_at=None, retry_at=None)
    queue.filter(post_id="saved-release").update(requested_at=now - timedelta(minutes=5))
    queue.filter(post_id="second-release-report").update(requested_at=now)
    assert models.PostBrandClassificationState.objects.filter(
        post_id=old.pk, selected_final_judgment__isnull=False,
    ).exists()
    assert read_publication_findings(old.pk) is None
    assert read_publication_findings("saved-release")[0]["finding"]["observed_name"] == "Qwen4"
    result = process_saved_findings(limit=limit)
    assert result["candidates"] == (2 if limit == 3 else 1)
    assert result["provider_calls"] == result["failed"] == 0
    assert (queue.get(post_id="saved-release").completed_at is not None) == (limit != 2)
    assert (queue.get(post_id="second-release-report").completed_at is not None) == (limit > 1)
    assert models.Product.objects.filter(display_name="Qwen4", brand_id="qwen").exists()
    assert (queue.get(post=old.post).completed_at is not None) == (limit > 1)


def test_queue_does_not_treat_one_brands_saved_manifest_as_a_complete_publication(monkeypatch, tmp_path, settings):
    from monitor import pulse_control
    from monitor.pulse_processing import process_saved_findings

    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    pulse_control.initialize(directory=tmp_path, state="running", actor="fixture", reason="test")
    old, runner, _ = setup_cycle(monkeypatch, official=True)
    runner._run_post_fetch([], run_id="older-partial-after-brand-change")
    new_brand = models.Brand.objects.create(nickname="another")
    models.PostBrand.objects.create(post=old.post, brand=new_brand)
    assert read_publication_findings(old.pk) is None

    release = models.Post.objects.create(tweet_id="fully-published", text=old.post.text, lang="en",
                                         lang_detected="en", author=old.post.author, author_handle=old.post.author_handle)
    cycle._persist_attribution(release, ["qwen"], [])
    models.PostBrand.objects.create(post=release, brand_id="qwen")
    models.PostEnrichmentState.objects.create(post=release, translation_status="succeeded")
    runner._run_post_fetch([], run_id="later-complete-release")
    assert read_publication_findings(release.pk)
    assert process_saved_findings(limit=1)["candidates"] == 1
    assert models.ProductReleaseDetectionState.objects.get(post=old.post).completed_at is None
    assert models.ProductReleaseDetectionState.objects.get(post=release).completed_at is not None


def test_disabled_targeted_extraction_does_not_queue_release_work(monkeypatch, settings):
    from tests.test_u18_two_role_foundation import FixedSlotTwoRoleTransport

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    state, runner, _ = setup_cycle(monkeypatch, official=True)
    runner.cfg.llm.classifier_pipeline = "two_role"
    runner.cfg.targeted_extraction.enabled = False
    monkeypatch.setattr("x_monitor.config.load_config", lambda _path: runner.cfg)
    runner._post_fetch_clients["classification"] = FixedSlotTwoRoleTransport()
    runner._run_post_fetch([], run_id="release-extraction-disabled")
    state.refresh_from_db()
    assert state.classification_status == "succeeded"
    assert not models.TargetedExtractionState.objects.filter(
        post_id=state.pk, role="model_release_extraction", prompt_version="model-release-extraction-v2",
    ).exists()


def test_deferred_release_retries_without_reclassifying_feed(monkeypatch, settings):
    from tests.test_u18_two_role_foundation import FixedSlotTwoRoleTransport

    class ReleaseTransport(FixedSlotTwoRoleTransport):
        def messages_create(self, **kwargs):
            response = super().messages_create(**kwargs)
            for decision in response["decisions"].values():
                if "post_types" in decision:
                    decision["post_types"] = ["releases_updates"]
            return response

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    state, runner, _ = setup_cycle(monkeypatch, official=True)
    runner.cfg.llm.classifier_pipeline = "two_role"
    runner.cfg.targeted_extraction.enabled = True
    runner.cfg.targeted_extraction.max_calls_per_cycle = 0
    transport = ReleaseTransport()
    runner._post_fetch_clients["classification"] = transport
    runner._targeted_extraction_calls["model_release_extraction"] = lambda *_: {
        "records": [{"model_name": "Qwen4", "brand_id": "qwen", "organization_name": "Qwen",
                     "publisher_relation": "source_author", "novelty": "new_release",
                     "source_excerpt": "We released Qwen4 weights today.", "categories": ["model-llm"]}]
    }
    runner._run_post_fetch([], run_id="feed-with-deferred-release")
    state.refresh_from_db()
    assert state.classification_status == "succeeded"
    assert len(transport.calls) == 2
    assert read_publication_findings(state.pk) is None

    runner.cfg.targeted_extraction.max_calls_per_cycle = 1
    models.TargetedExtractionState.objects.filter(post_id=state.pk, role="model_release_extraction").update(
        updated_at=timezone.now() - timedelta(minutes=2),
    )
    runner._run_post_fetch([], run_id="release-only-retry")
    assert len(transport.calls) == 2
    assert read_publication_findings(state.pk)[0]["finding"]["observed_name"] == "Qwen4"


def test_two_role_nonrelease_does_not_stall_pulse_queue(monkeypatch, tmp_path, settings):
    from core.product_release_detection_queue import enqueue_posts
    from monitor import pulse_control
    from monitor.pulse_processing import process_saved_findings
    from tests.test_u18_two_role_foundation import FixedSlotTwoRoleTransport

    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    pulse_control.initialize(directory=tmp_path, state="running", actor="fixture", reason="test")
    state, runner, _ = setup_cycle(monkeypatch)
    state.post.text = "Qwen is a useful model."
    state.post.save(update_fields=["text"])
    runner.cfg.llm.classifier_pipeline = "two_role"
    runner._post_fetch_clients["classification"] = FixedSlotTwoRoleTransport()
    enqueue_posts([state.post_id])
    runner._run_post_fetch([], run_id="two-role-nonrelease")
    process_saved_findings()
    queued = models.ProductReleaseDetectionState.objects.get(post_id=state.post_id)
    assert queued.completed_at >= queued.requested_at
    assert read_publication_findings(state.post_id) == ()


@pytest.mark.parametrize("enabled", [True, False])
def test_saved_classification_schedules_missing_release_extraction(monkeypatch, tmp_path, settings, enabled):
    from core.product_release_detection_queue import enqueue_posts
    from monitor import pulse_control
    from monitor.pulse_processing import process_saved_findings
    from tests.test_u18_two_role_foundation import FixedSlotTwoRoleTransport

    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = False
    pulse_control.initialize(directory=tmp_path, state="running", actor="fixture", reason="test")
    state, runner, _ = setup_cycle(monkeypatch, official=True)
    runner.cfg.llm.classifier_pipeline = "two_role"
    # A separate worker reloads config.yaml. Give both normal entry points
    # the same operator setting, including the supported disabled case.
    runner.cfg.targeted_extraction.enabled = enabled
    monkeypatch.setattr("x_monitor.config.load_config", lambda _: runner.cfg)
    runner._post_fetch_clients["classification"] = FixedSlotTwoRoleTransport()
    runner._run_post_fetch([], run_id="saved-classification-only")
    assert not models.TargetedExtractionState.objects.filter(post_id=state.pk).exists()
    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    enqueue_posts([state.pk])
    process_saved_findings()
    assert models.TargetedExtractionState.objects.filter(post_id=state.pk, role="model_release_extraction", status="pending").exists() is enabled


def test_exhausted_release_retry_stops_polling_until_new_evidence(monkeypatch, tmp_path, settings):
    from monitor import pulse_control
    from monitor.pulse_processing import process_saved_findings
    from tests.test_u18_two_role_foundation import FixedSlotTwoRoleTransport

    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    pulse_control.initialize(directory=tmp_path, state="running", actor="fixture", reason="test")
    state, runner, _ = setup_cycle(monkeypatch, official=True)
    runner.cfg.llm.classifier_pipeline = "two_role"
    runner.cfg.targeted_extraction.enabled = True
    runner._post_fetch_clients["classification"] = FixedSlotTwoRoleTransport()
    runner._targeted_extraction_calls["model_release_extraction"] = lambda *_: {"records": [{"source_excerpt": "invented"}]}
    runner._run_post_fetch([], run_id="release-before-exhaustion")
    limit = runner.cfg.harvest.enrichment.max_attempts
    models.TargetedExtractionState.objects.filter(post_id=state.pk, role="model_release_extraction").update(
        attempts=limit, status="failed", updated_at=timezone.now() - timedelta(minutes=6),
    )
    models.ProductReleaseDetectionState.objects.filter(post_id=state.pk).update(retry_at=None)
    process_saved_findings()
    queued = models.ProductReleaseDetectionState.objects.get(post_id=state.pk)
    assert queued.error_code == "release_extraction_exhausted" and queued.attempts == 3
    item = {"id": str(state.pk), "author_id": "123456789", "author_handle": "QwenOfficial",
            "text": "We released Qwen5 weights today.", "brand_ids": ["qwen"], "mentions": [], "classifications": {}}
    assert runner._persist_items([item])[1] == 1
    queued.refresh_from_db()
    assert queued.error_code == "" and queued.attempts == 0 and queued.retry_at is None


def test_terminal_context_missing_without_release_does_not_stall_queue(monkeypatch, tmp_path, settings):
    from core.product_release_detection_queue import enqueue_posts
    from monitor import pulse_control
    from monitor.pulse_processing import process_saved_findings
    from tests.test_u18_two_role_foundation import FixedSlotTwoRoleTransport

    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    pulse_control.initialize(directory=tmp_path, state="running", actor="fixture", reason="test")
    state, runner, _ = setup_cycle(monkeypatch)
    state.post.text = "A quiet discussion of Qwen."
    state.post.save(update_fields=["text"])
    runner.cfg.llm.classifier_pipeline = "two_role"
    runner._post_fetch_clients["classification"] = FixedSlotTwoRoleTransport()
    runner._run_post_fetch([], run_id="two-role-missing-nonrelease")
    models.PostBrandClassificationState.objects.filter(post_id=state.pk).update(outcome="context_missing")
    enqueue_posts([state.pk])
    process_saved_findings()
    queued = models.ProductReleaseDetectionState.objects.get(post_id=state.pk)
    assert queued.completed_at >= queued.requested_at


def test_historical_legacy_release_report_is_reused_without_provider_calls(monkeypatch, tmp_path, settings):
    from core.product_release_detection_queue import enqueue_posts
    from core.targeted_extraction import _persist_product_release_reports
    from monitor import pulse_control
    from monitor.pulse_processing import process_saved_findings
    from tests.test_backfill_collection import ready_job

    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    pulse_control.initialize(directory=tmp_path, state="running", actor="fixture", reason="test")
    state, _runner, _ = setup_cycle(monkeypatch, official=True)
    state.source_collection_job = ready_job()
    state.classification_status = "succeeded"
    state.save(update_fields=["source_collection_job", "classification_status"])
    _persist_product_release_reports(state.post, [{
        "brand_id": "qwen", "model_name": "Qwen4", "categories": ["model-llm"],
    }], "model-release-extraction-v1")
    enqueue_posts([state.pk])
    result = process_saved_findings()
    queued = models.ProductReleaseDetectionState.objects.get(post_id=state.pk)
    assert result["processed"] == 1 and result["provider_calls"] == 0
    assert queued.completed_at >= queued.requested_at
    assert models.EventDossierClaim.objects.filter(event_dossier_source__post_id=state.pk,
                                                    claim_kind_reference__code="release_report").exists()


def test_historical_empty_release_answer_stays_with_its_job(monkeypatch, tmp_path, settings):
    from core.product_release_detection_queue import enqueue_posts
    from monitor import pulse_control
    from monitor.pulse_processing import process_saved_findings
    from tests.test_backfill_collection import ready_job

    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    pulse_control.initialize(directory=tmp_path, state="running", actor="fixture", reason="test")
    state, _runner, _ = setup_cycle(monkeypatch, official=True)
    state.source_collection_job = ready_job()
    state.classification_status = "succeeded"
    state.save(update_fields=["source_collection_job", "classification_status"])
    models.TargetedExtractionState.objects.create(
        post_id=state.pk, role="model_release_extraction", status="succeeded", attempts=1,
        model="test", prompt_version="model-release-extraction-v1", content_identity="a" * 64,
        result_hash="b" * 64,
    )
    enqueue_posts([state.pk])
    result = process_saved_findings()
    assert result["processed"] == 1 and result["provider_calls"] == 0
    extraction = models.TargetedExtractionState.objects.get(post_id=state.pk, role="model_release_extraction")
    assert extraction.status == "succeeded" and extraction.prompt_version == "model-release-extraction-v1"


def test_two_role_third_party_release_keeps_publisher_and_named_family(monkeypatch, tmp_path, settings):
    from core.pulse_readers import release_page
    from monitor import pulse_control
    from tests.test_u18_two_role_foundation import FixedSlotTwoRoleTransport

    class ReleaseTransport(FixedSlotTwoRoleTransport):
        def messages_create(self, **kwargs):
            response = super().messages_create(**kwargs)
            for decision in response["decisions"].values():
                if "post_types" in decision:
                    decision["post_types"] = ["releases_updates"]
            return response

    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    pulse_control.initialize(directory=tmp_path, state="running", actor="fixture", reason="test")
    state, runner, _ = setup_cycle(monkeypatch, official=True)
    text = "DeepSeek released DeepSeek-X in the DeepSeek Nova family."
    state.post.text = text
    state.post.save(update_fields=["text"])
    deepseek = models.Brand.objects.create(nickname="deepseek", display_name="DeepSeek")
    models.PostBrand.objects.create(post=state.post, brand=deepseek)
    monkeypatch.setattr(cycle, "_classification_tracked_brand_catalog", lambda: [
        {"brand_id": "qwen", "display_name": "Qwen", "aliases": ["Qwen"], "products": [], "accounts": []},
        {"brand_id": "deepseek", "display_name": "DeepSeek", "aliases": ["DeepSeek"], "products": [], "accounts": []},
    ])
    runner.cfg.llm.classifier_pipeline = "two_role"
    runner.cfg.targeted_extraction.enabled = True
    runner._post_fetch_clients["classification"] = ReleaseTransport()
    runner._targeted_extraction_calls["model_release_extraction"] = lambda *_: {
        "records": [{
            "model_name": "DeepSeek-X", "brand_id": "deepseek",
            "organization_name": "DeepSeek", "publisher_relation": "attributed_party", "novelty": "new_release",
            "source_excerpt": text, "categories": ["model-llm"],
            "family_name": "DeepSeek Nova", "family_excerpt": text,
        }]
    }
    runner._run_post_fetch([], run_id="two-role-third-party")
    finding = read_publication_findings(state.post_id)[0]["finding"]
    assert finding["brand_id"] == "deepseek"
    assert finding["family_evidence"]["name"] == "DeepSeek Nova"
    assert models.Product.objects.filter(display_name="DeepSeek-X", brand_id="deepseek").exists()
    entry = release_page()["entries"][0]
    assert entry["brand"]["name"] == "DeepSeek"
    assert entry["family"]["name"] == "DeepSeek Nova"


def test_two_role_invalid_release_quote_keeps_feed_and_retries(monkeypatch, tmp_path, settings):
    from monitor import pulse_control
    from tests.test_u18_two_role_foundation import FixedSlotTwoRoleTransport

    class ReleaseTransport(FixedSlotTwoRoleTransport):
        def messages_create(self, **kwargs):
            response = super().messages_create(**kwargs)
            for decision in response["decisions"].values():
                if "post_types" in decision:
                    decision["post_types"] = ["releases_updates"]
            return response

    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    pulse_control.initialize(directory=tmp_path, state="running", actor="fixture", reason="test")
    state, runner, _ = setup_cycle(monkeypatch, official=True)
    runner.cfg.llm.classifier_pipeline = "two_role"
    runner.cfg.targeted_extraction.enabled = True
    transport = ReleaseTransport()
    runner._post_fetch_clients["classification"] = transport
    runner._targeted_extraction_calls["model_release_extraction"] = lambda *_: {
        "records": [{"model_name": "Qwen4", "source_excerpt": "fabricated quote"}]
    }
    runner._run_post_fetch([], run_id="invalid-release-quote")
    state.refresh_from_db()
    assert state.classification_status == "succeeded"
    assert models.PostBrandClassificationState.objects.filter(
        post_id=state.post_id, brand_id="qwen", outcome="classified",
    ).exists()
    assert read_publication_findings(state.post_id) is None
    previous = models.PostBrandClassificationState.objects.get(post_id=state.post_id, brand_id="qwen")
    previous_final = previous.selected_final_judgment_id
    release_state = models.TargetedExtractionState.objects.get(post_id=state.pk, role="model_release_extraction")
    assert release_state.status == "failed"
    models.TargetedExtractionState.objects.filter(pk=release_state.pk).update(updated_at=timezone.now() - timedelta(minutes=6))
    runner._targeted_extraction_calls.clear()
    runner._run_post_fetch([], run_id="release-provider-unavailable")
    release_state.refresh_from_db()
    assert release_state.status == "failed" and release_state.updated_at > timezone.now() - timedelta(minutes=1)
    assert len(transport.calls) == 2
    models.TargetedExtractionState.objects.filter(pk=release_state.pk).update(updated_at=timezone.now() - timedelta(minutes=6))
    runner._targeted_extraction_calls["model_release_extraction"] = lambda *_: {
        "records": [{
            "model_name": "Qwen4", "brand_id": "qwen", "organization_name": "Qwen",
            "publisher_relation": "source_author", "novelty": "new_release",
            "source_excerpt": "We released Qwen4 weights today.", "categories": ["model-llm"],
        }]
    }
    runner._run_post_fetch([], run_id="corrected-release-quote")
    state.refresh_from_db()
    previous.refresh_from_db()
    assert state.classification_status == "succeeded"
    assert previous.selected_final_judgment_id == previous_final
    assert len(transport.calls) == 2
    assert read_publication_findings(state.post_id)[0]["finding"]["observed_name"] == "Qwen4"


@pytest.mark.parametrize('mode', [None, 'baseline', 'compact_baseline'])
def test_two_role_publishes_maya_hardware_mention_as_other_neutral(monkeypatch, mode):
    from tests.test_u18_two_role_foundation import FixedSlotTwoRoleTransport

    class IncorrectLaunchTransport(FixedSlotTwoRoleTransport):
        def messages_create(self, **kwargs):
            response = super().messages_create(**kwargs)
            for decision in response["decisions"].values():
                if "post_types" in decision:
                    decision["post_types"] = ["releases_updates"]
                if "sentiment" in decision:
                    decision["sentiment"] = "positive"
            return response

    state, runner, _ = setup_cycle(monkeypatch)
    state.post.text = "Maya v1.1.64 is out 💫\n\nEXL3 now works on AMD APUs paired with NVIDIA GPUs."
    state.post.save(update_fields=["text"])
    models.PostBrand.objects.filter(post=state.post).delete()
    nvidia = models.Brand.objects.create(nickname="nemo_megatron", display_name="NVIDIA")
    models.PostBrand.objects.create(post=state.post, brand=nvidia)
    monkeypatch.setattr(cycle, "_classification_tracked_brand_catalog", lambda: [
        {"brand_id": "nemo_megatron", "display_name": "NVIDIA", "aliases": ["NVIDIA"],
         "products": [], "accounts": []},
    ])
    runner.cfg.llm.classifier_pipeline = "two_role"
    if mode is not None:
        runner.cycle_kind = "enrichment"
        runner.cfg.llm.feed_catalog_mode = mode
    runner._post_fetch_clients["classification"] = IncorrectLaunchTransport()
    runner._run_post_fetch([], run_id="maya-passing-hardware")
    selected = models.PostBrandClassificationState.objects.get(post_id=state.post_id, brand=nvidia)
    assert selected.outcome == "classified"
    assert selected.sentiment_id == "neutral"
    assert list(models.PostBrandSignal.objects.filter(
        post_id=state.post_id, brand=nvidia,
    ).values_list("post_type_id", flat=True)) == ["other"]


def test_two_role_third_party_preserves_unknown_publisher_without_a_dedicated_account(monkeypatch, tmp_path, settings):
    from monitor import pulse_control
    from tests.test_u18_two_role_foundation import FixedSlotTwoRoleTransport

    class ReleaseTransport(FixedSlotTwoRoleTransport):
        def messages_create(self, **kwargs):
            response = super().messages_create(**kwargs)
            for decision in response["decisions"].values():
                if "post_types" in decision:
                    decision["post_types"] = ["releases_updates"]
            return response

    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    pulse_control.initialize(directory=tmp_path, state="running", actor="fixture", reason="test")
    state, runner, _ = setup_cycle(monkeypatch, sentinel=True)
    statement = "NewLab released NewLab-Z today."
    state.post.text = statement
    state.post.save(update_fields=["text"])
    runner.cfg.llm.classifier_pipeline = "two_role"
    runner.cfg.targeted_extraction.enabled = True
    runner._post_fetch_clients["classification"] = ReleaseTransport()
    runner._targeted_extraction_calls["model_release_extraction"] = lambda *_: {
        "records": [{
            "model_name": "NewLab-Z", "organization_name": "NewLab",
            "publisher_relation": "attributed_party", "source_excerpt": statement, "novelty": "new_release",
            "categories": ["model-llm"],
        }]
    }
    runner._run_post_fetch([], run_id="two-role-new-publisher")
    saved = read_publication_findings(state.pk)[0]["finding"]
    assert (saved["observed_name"], saved["category"]) == ("NewLab-Z", "model-llm")
    assert saved["issuer_evidence"]["observed_name"] == "NewLab"
    assert not models.Brand.objects.filter(display_name="NewLab").exists()
    assert not models.Product.objects.filter(display_name="NewLab-Z").exists()


def test_two_role_uses_saved_profile_for_new_first_person_publisher(monkeypatch, tmp_path, settings):
    from monitor import pulse_control
    from tests.test_u18_two_role_foundation import FixedSlotTwoRoleTransport

    class ReleaseTransport(FixedSlotTwoRoleTransport):
        def messages_create(self, **kwargs):
            response = super().messages_create(**kwargs)
            for decision in response["decisions"].values():
                if "post_types" in decision:
                    decision["post_types"] = ["releases_updates"]
            return response

    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    pulse_control.initialize(directory=tmp_path, state="running", actor="fixture", reason="test")
    state, runner, _ = setup_cycle(monkeypatch, sentinel=True)
    author = models.Account.objects.create(
        author_id="88123499", handle="newlab", display_name="NewLab",
        bio="NewLab builds AI models.",
    )
    statement = "We released NewLab-Z today."
    state.post.author = author
    state.post.author_handle = author.handle
    state.post.text = statement
    state.post.save(update_fields=["author", "author_handle", "text"])
    runner.cfg.llm.classifier_pipeline = "two_role"
    runner.cfg.targeted_extraction.enabled = True
    runner._post_fetch_clients["classification"] = ReleaseTransport()
    runner._targeted_extraction_calls["model_release_extraction"] = lambda *_: {
        "records": [{
            "model_name": "NewLab-Z", "organization_name": "NewLab",
            "publisher_relation": "source_author", "source_excerpt": statement, "novelty": "new_release",
            "categories": ["model-llm"],
        }]
    }
    runner._run_post_fetch([], run_id="two-role-saved-profile")
    finding = read_publication_findings(state.post_id)[0]["finding"]
    assert finding["publisher_profile"]["display_name"] == "NewLab"
    assert models.Product.objects.filter(display_name="NewLab-Z", brand__display_name="NewLab").exists()


@pytest.mark.parametrize("excerpt", ["", "We released another model.", "Qwen4"])
def test_targeted_release_rejects_missing_or_ambiguous_source_quotes(excerpt):
    from core.classified_product_releases import targeted_release_findings

    post = models.Post.objects.create(tweet_id="quote-check", text="We released Qwen4.")
    tweet = {"text": post.text, "context": [{"text": "Qwen4"}]}
    with pytest.raises(ValueError):
        targeted_release_findings(post=post, tweet=tweet, records=[{
            "model_name": "Qwen4", "source_excerpt": excerpt, "categories": ["model-llm"],
        }])


def test_targeted_release_retains_only_source_backed_lineage():
    from core.classified_product_releases import targeted_release_findings

    statement = "Qwen4 is a fine-tune of Qwen3."
    post = models.Post.objects.create(tweet_id="lineage-check", text=statement)
    tweet = {"text": statement, "context": []}
    record = {
        "model_name": "Qwen4", "source_excerpt": statement, "categories": ["model-llm"],
        "lineage_evidence": [{
            "relationship_kind": "finetune", "parent_observed_name": "Qwen3",
            "source_excerpt": statement,
        }],
    }
    findings = targeted_release_findings(post=post, tweet=tweet, records=[record])
    assert findings[0]["lineage_evidence"][0]["parent_observed_name"] == "Qwen3"
    record["lineage_evidence"][0]["parent_observed_name"] = "Qwen2"
    recovered = targeted_release_findings(post=post, tweet=tweet, records=[record])[0]
    assert recovered["observed_name"] == "Qwen4"
    assert not recovered.get("lineage_evidence")


def test_lineage_uses_existing_repository_name_without_creating_an_alias():
    from core.classified_product_releases import targeted_release_findings

    parent = models.Product.objects.create(display_name="Model 27B", repo_id="Repo/Exact-27B")
    sentence = "Acme-Preview is a fine-tune of Repo/Exact-27B."
    post = models.Post.objects.create(tweet_id="release-parent-crosswalk", text=sentence)
    findings = targeted_release_findings(post=post, tweet={"text": sentence}, records=[{
        "model_name": "Acme-Preview", "source_excerpt": sentence, "categories": ["model-llm"],
        "lineage_evidence": [{"relationship_kind": "finetune", "parent_observed_name": parent.display_name,
                              "source_excerpt": sentence}],
    }])
    assert findings[0]["lineage_evidence"][0]["parent_observed_name"] == "Repo/Exact-27B"
    assert models.Product.objects.count() == 1


def test_targeted_release_does_not_bind_a_different_offering_from_the_post():
    from core.classified_product_releases import targeted_release_findings

    statement = "We released Maya. It also runs on NVIDIA GPUs."
    post = models.Post.objects.create(tweet_id="wrong-release-subject", text=statement)
    with pytest.raises(ValueError, match="targeted_release_name_not_in_excerpt"):
        targeted_release_findings(post=post, tweet={"text": statement}, records=[{
            "model_name": "NVIDIA GPUs", "source_excerpt": "We released Maya.",
            "novelty": "new_release", "categories": ["model-other"],
        }])


def test_targeted_release_does_not_invent_novelty_or_pick_multiple_categories():
    from core.classified_product_releases import targeted_release_findings

    statement = "Qwen4 was released on 2026-11-23."
    post = models.Post.objects.create(tweet_id="release-unknown-fields", text=statement)
    findings = targeted_release_findings(post=post, tweet={"text": statement}, records=[{
        "model_name": "Qwen4", "source_excerpt": statement,
        "categories": ["model-llm", "model-other"],
        "release_precision": "day", "release_value": "2026-11-23",
    }])
    assert findings[0]["novelty"] == "unresolved"
    assert findings[0]["category"] is None
    assert findings[0]["assertions"][0]["effective_date"] == "2026-11-23"


def test_targeted_release_retains_source_backed_availability():
    from core.classified_product_releases import targeted_release_findings

    statement = "Qwen4 weights are available today."
    post = models.Post.objects.create(tweet_id="release-availability", text=statement)
    finding = targeted_release_findings(post=post, tweet={"text": statement}, records=[{
        "model_name": "Qwen4", "source_excerpt": statement, "categories": ["model-llm"],
        "claim_kind": "availability", "access_channel": "weights",
    }])[0]
    assert finding["assertions"][0]["claim_kind"] == "availability"
    assert finding["assertions"][0]["access_channel"] == "weights"


def test_targeted_release_accepts_complete_empty_answer():
    from core.classified_product_releases import targeted_release_findings

    post = models.Post.objects.create(tweet_id="release-empty", text="A quiet post.")
    assert targeted_release_findings(post=post, tweet={"text": post.text}, records=[]) == ()


def test_targeted_release_preserves_normalized_source_date():
    from core.classified_product_releases import targeted_release_findings

    text = "Alpha launches November 23, 2026."
    post = models.Post.objects.create(tweet_id="release-spelled-date", text=text)
    finding = targeted_release_findings(post=post, tweet={"text": text}, records=[{
        "model_name": "Alpha", "source_excerpt": text, "categories": ["model-llm"],
        "release_precision": "day", "release_value": "2026-11-23",
    }])[0]
    assert finding["assertions"][0]["effective_date"] == "2026-11-23"


@pytest.mark.parametrize("name", ["Model2026", "Model 2026"])
def test_model_name_digits_are_not_release_date_evidence(name):
    from core.classified_product_releases import targeted_release_findings

    text = f"We released {name} today."
    post = models.Post.objects.create(tweet_id="release-name-not-date", text=text)
    finding = targeted_release_findings(post=post, tweet={"text": text}, records=[{
        "model_name": name, "source_excerpt": text, "categories": ["model-llm"],
        "release_precision": "year", "release_value": "2026",
    }])[0]
    assert finding["assertions"][0]["effective_precision"] == "unknown"


def test_release_fingerprint_ignores_unrelated_real_catalog_growth(monkeypatch):
    from core.classified_product_releases import _targeted_release_fingerprint

    build_catalog = cycle._classification_tracked_brand_catalog
    state, _runner, _ = setup_cycle(monkeypatch)
    before = build_catalog()
    tweet = {"tweet_id": str(state.pk), "text": state.post.text, "brand_ids": ["qwen"]}
    original = _targeted_release_fingerprint(state.post, tweet, {"revision": "before", "brands": before})
    models.Product.objects.create(brand_id="qwen", display_name="Unrelated New Product")
    after = build_catalog()
    assert before != after
    assert _targeted_release_fingerprint(state.post, tweet, {"revision": "after", "brands": after}) == original


def test_targeted_release_preserves_separate_access_milestones():
    from core.classified_product_releases import targeted_release_findings

    text = "Qwen4 weights are available on 2026-11-23. API access starts on 2026-12-01."
    post = models.Post.objects.create(tweet_id="release-milestones", text=text)
    finding = targeted_release_findings(post=post, tweet={"text": text}, records=[{
        "model_name": "Qwen4", "source_excerpt": "Qwen4 weights are available on 2026-11-23.",
        "categories": ["model-llm"], "claim_kind": "availability", "access_channel": "weights",
        "release_precision": "day", "release_value": "2026-11-23",
        "milestones": [{"claim_kind": "availability", "access_channel": "api",
                        "source_excerpt": "API access starts on 2026-12-01.",
                        "release_precision": "day", "release_value": "2026-12-01"}],
    }])[0]
    assert {(item["access_channel"], item["effective_date"]) for item in finding["assertions"]} == {
        ("weights", "2026-11-23"), ("api", "2026-12-01"),
    }


def test_milestone_for_another_product_is_not_attached():
    from core.classified_product_releases import targeted_release_findings

    text = "Alpha is out. Beta's API opens on 2026-12-01."
    post = models.Post.objects.create(tweet_id="release-other-milestone", text=text)
    finding = targeted_release_findings(post=post, tweet={"text": text}, records=[{
        "model_name": "Alpha", "source_excerpt": "Alpha is out.", "categories": ["model-llm"],
        "milestones": [{"claim_kind": "availability", "access_channel": "api",
                        "source_excerpt": "Beta's API opens on 2026-12-01.",
                        "release_precision": "day", "release_value": "2026-12-01"}],
    }])[0]
    assert len(finding["assertions"]) == 1


def test_retweeter_affiliation_does_not_identify_original_publisher():
    from core.classified_product_releases import targeted_release_findings

    text = "We released Alpha today."
    post = models.Post.objects.create(tweet_id="retweeted-release", text=text, is_retweet=True)
    finding = targeted_release_findings(post=post, tweet={
        "text": text, "affiliations": [{"brand_id": "qwen", "role": "official", "reviewed": True}],
    }, records=[{"model_name": "Alpha", "source_excerpt": text, "brand_id": "qwen",
                 "publisher_relation": "source_author", "categories": ["model-llm"]}])[0]
    assert not finding.get("brand_id")
    assert finding.get("issuer_evidence") is None


def setup_cycle(monkeypatch, *, empty=False, sentinel=False, official=False, post_id="combined-cycle"):
    call_command("seed_i18n_labels", verbosity=0)
    sample = case()
    if official:
        sample["state"]["source_text"] = "We released Qwen4 weights today."
    post = models.Post.objects.create(
        tweet_id=post_id, text=sample["state"]["source_text"],
        lang="en", lang_detected="en", author_handle="QwenOfficial",
    )
    brand = models.Brand.objects.create(
        nickname="_unattributed" if sentinel else "qwen",
        display_name="Unattributed" if sentinel else "Qwen", is_sentinel=sentinel,
    )
    cycle._persist_attribution(post, [brand.pk], [], allow_unattributed=sentinel)
    if not sentinel:
        models.PostBrand.objects.create(post=post, brand=brand)
    if official:
        account = models.Account.objects.create(author_id="123456789", handle="QwenOfficial")
        role, _ = models.Role.objects.get_or_create(key="official")
        models.BrandAccount.objects.create(brand=brand, account=account, role=role)
        post.author = account
        post.save(update_fields=["author"])
    state = models.PostEnrichmentState.objects.create(post=post, translation_status="succeeded")
    monkeypatch.setattr(cycle, "_requeue_recent_incomplete_translations", lambda **kwargs: 0)
    monkeypatch.setattr(cycle, "_classification_tracked_brand_catalog", lambda: sample["state"]["tracked_brands"])
    cfg = _cfg()
    cfg.llm.classifier_pipeline = "compressed8_pulse_v1"
    cfg.llm.classifier_model = CombinedTransport.model
    transport = CombinedTransport(empty=empty)
    if official:
        transport.document["entities"][0]["evidence"] = post.text
        finding = transport.document["release_findings"]["findings"][0]
        finding["assertions"][0]["source_excerpt"] = post.text
        finding["issuer_evidence"] = {
            "relation": "source_author", "source_locator": "post",
            "source_excerpt": post.text, "observed_name": None,
        }
    runner = cycle.CycleRunner(
        cfg=cfg, _post_fetch_clients={"translation": None, "classification": transport},
    )
    return state, runner, transport


def stub_saved_findings(monkeypatch):
    """Keep control-flow fixtures bound to the real publisher's complete output."""
    saved = []

    def write(**kwargs):
        saved[:] = [{"anchor_claim_id": 7 + index, "finding": finding}
                    for index, finding in enumerate(kwargs["findings"])]
        return ()

    monkeypatch.setattr(product_release_dossiers, "persist_classified_release_findings", write)
    monkeypatch.setattr(product_release_dossiers, "read_saved_release_findings", lambda **kwargs: tuple(saved))


@pytest.mark.parametrize("empty,sentinel", [(False, False), (True, False), (False, True)])
def test_cycle_publishes_findings_and_queues_atomically(monkeypatch, empty, sentinel):
    state, runner, transport = setup_cycle(monkeypatch, empty=empty, sentinel=sentinel)
    writes = []

    def write(**kwargs):
        assert connection.in_atomic_block
        assert selected_release_revision(state.pk)["revision_id"] == kwargs["revision_id"]
        writes.append(kwargs)
        return ()

    monkeypatch.setattr(product_release_dossiers, "persist_classified_release_findings", write, raising=False)
    runner._run_post_fetch([], run_id="combined-cycle")
    state.refresh_from_db()
    assert state.classification_status == "succeeded"
    assert len(transport.calls) == runner._llm_call_count == 2
    assert len(writes) == 1
    assert len(writes[0]["findings"]) == (0 if empty else 1)
    assert writes[0]["source"] == {"kind": "post", "id": state.pk}
    assert models.ProductReleaseDetectionState.objects.get(post=state.post).completed_at is None
    selected = models.PostBrandClassificationState.objects.get(post_id=state.pk)
    assert selected.model.endswith("+jev-1.14.0")
    assert len(selected_release_revision(state.pk)["revision_id"]) == 64
    if not empty:
        assert models.PostBrandSignal.objects.filter(post_id=state.pk, post_type_id="releases_updates").exists()
    assert not models.Product.objects.exists()
    assert not models.CollectionRequest.objects.exists()


@pytest.mark.parametrize("changed_during_dispatch", [False, True])
def test_post_fetch_binds_confirmed_reference_from_saved_entities(monkeypatch, changed_during_dispatch):
    state, runner, transport = setup_cycle(monkeypatch)
    post = state.post
    short, url = "https://t.co/driver", "https://github.com/studio/driver/pull/419"
    excerpt = "Qwen4 driver fix #419 is merged. " + short
    post.text += "\n" + excerpt
    post.tweet_url = "https://x.com/studio/status/1234"
    post.entities = {"urls": [{"url": short, "expanded_url": url}]}
    post.save(update_fields=["text", "tweet_url", "entities"])
    proposal = {"role": "change", "reference_id": "url_0", "source_locator": "post", "source_excerpt": excerpt}
    transport.document["release_findings"]["findings"][0]["reference_evidence"] = [proposal]
    original = transport.messages_create

    def respond(**kwargs):
        response = original(**kwargs)
        if kwargs["model"].startswith("deepseek"):
            packet = json.loads(kwargs["messages"][0]["content"])
            assert packet["post_links"] == [{"id": "url_0", "source_url": short, "url": url}]
        else:
            response["answers"]["release:0:reference:0:supported"]["noul"] = 0.9
            if changed_during_dispatch:
                models.Post.objects.filter(pk=post.pk).update(
                    entities={"urls": [{"url": short, "expanded_url": "https://github.com/studio/driver/pull/420"}]})
        return response

    transport.messages_create = respond
    runner._run_post_fetch([], run_id="source-bound-reference")
    assert len(transport.calls) == 2
    saved, = read_publication_findings(post.pk)
    assert saved["finding"]["observed_name"] == "Qwen4"
    if changed_during_dispatch:
        assert "reference_evidence" not in saved["finding"]
    else:
        assert saved["finding"]["reference_evidence"] == [
            {"role": "change", "url": url, "source_locator": post.tweet_url, "source_excerpt": excerpt}
        ]


@pytest.mark.parametrize("stored_quote_url", ["https://x.com/studio/status/221", None])
def test_post_fetch_preserves_only_locatable_reported_relationships(monkeypatch, stored_quote_url):
    state, runner, transport = setup_cycle(monkeypatch)
    passage = "Qwen4 is now available on Relay."
    quoted = models.Post.objects.create(tweet_id="221", text=passage, tweet_url=stored_quote_url)
    post = state.post
    post.quoted_status_id, post.quoted_text, post.is_quote = quoted, passage, True
    post.save(update_fields=["quoted_status_id", "quoted_text", "is_quote"])
    finding = transport.document["release_findings"]["findings"][0]
    finding.pop("observed_name")
    finding.update(subjects=["Qwen4"], source_item="context_0", relationship_evidence=[{
        "relationship_kind": "available_on", "related_name": "Relay",
        "source_locator": "context_0", "source_excerpt": passage,
    }])
    finding["assertions"][0].update(source_locator="context_0", source_excerpt=passage, assertion_text=passage)
    original = transport.messages_create

    def respond(**kwargs):
        response = original(**kwargs)
        if not kwargs["model"].startswith("deepseek"):
            response["answers"]["release:0:relationship:0:supported"]["noul"] = 0.9
        return response

    transport.messages_create = respond
    runner._run_post_fetch([], run_id="quoted-reported-relationship")
    assert len(transport.calls) == 2
    saved, = read_publication_findings(post.pk)
    assert saved["finding"]["observed_name"] == "Qwen4"
    edges = models.EventDossierClaim.objects.filter(reported_relationship_type__isnull=False)
    if stored_quote_url:
        edge = edges.get()
        assert (edge.reported_relationship_type.code, edge.related_offering_name, edge.source_locator) == (
            "available_on", "Relay", stored_quote_url,
        )
        assert saved["finding"]["relationship_evidence"][0]["source_locator"] == stored_quote_url
        assert edge.reported_product_id is None
    else:
        assert "relationship_evidence" not in saved["finding"]
        assert not edges.exists()


def test_failed_evidence_write_rolls_back_classification_and_outbox(monkeypatch):
    state, runner, transport = setup_cycle(monkeypatch)

    def fail(**kwargs):
        raise ValueError("classification_fixture_evidence_failure")

    monkeypatch.setattr(product_release_dossiers, "persist_classified_release_findings", fail, raising=False)
    runner._run_post_fetch([], run_id="combined-cycle")
    state.refresh_from_db()
    assert len(transport.calls) == 2
    assert state.classification_status == "pending"
    assert not models.PostBrandClassificationState.objects.filter(post_id=state.pk).exists()
    assert not models.PostBrandClassificationJudgment.objects.filter(post_id=state.pk).exists()
    assert not models.ProductReleaseDetectionState.objects.filter(post_id=state.pk).exists()
    assert selected_release_revision(state.pk) is None


def test_failed_release_enqueue_rolls_back_real_saved_evidence(monkeypatch):
    from core import product_release_detection_queue

    state, runner, transport = setup_cycle(monkeypatch)

    def fail(post_id, **kwargs):
        assert connection.in_atomic_block
        assert models.EventDossierClaim.objects.filter(
            scope_key__startswith="pulse-finding-v1:",
        ).exists()
        raise ValueError("fixture_outbox_failure")

    monkeypatch.setattr(product_release_detection_queue, "enqueue_saved_post", fail)
    runner._run_post_fetch([], run_id="combined-outbox-rollback")
    state.refresh_from_db()
    assert len(transport.calls) == 2 and state.classification_status == "pending"
    assert not models.EventDossierClaim.objects.filter(scope_key__startswith="pulse-finding-v1:").exists()
    assert not models.CollectionEvidenceArchive.objects.exists()
    assert not models.PostBrandClassificationJudgment.objects.filter(post_id=state.pk).exists()
    assert not models.ProductReleaseDetectionState.objects.filter(post_id=state.pk).exists()


def test_missing_classification_is_pending_not_an_empty_release_answer(monkeypatch):
    state, _runner, _transport = setup_cycle(monkeypatch)
    assert selected_release_revision(state.pk) is None


def test_targeted_release_extraction_does_not_repeat_combined_classifier(monkeypatch):
    _state, runner, transport = setup_cycle(monkeypatch)
    writes = []
    monkeypatch.setattr(product_release_dossiers, "persist_classified_release_findings", lambda **kw: writes.append(kw), raising=False)
    runner.cfg.targeted_extraction.enabled = True
    calls = []
    runner._targeted_extraction_calls = {"model_release_extraction": lambda *a: calls.append(a)}
    runner._run_post_fetch([], run_id="combined-cycle")
    assert len(transport.calls) == 2
    assert len(writes) == 1
    assert calls == []


def test_identity_stop_preserves_evidence_and_resume_never_reclassifies(monkeypatch, tmp_path, settings):
    from core.product_release_detection_queue import enqueue_posts
    from monitor import pulse_control
    from monitor.pulse_processing import process_saved_findings

    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    pulse_control.initialize(directory=tmp_path, state="stopped", actor="fixture", reason="test")
    state, runner, transport = setup_cycle(monkeypatch)
    stub_saved_findings(monkeypatch)
    calls = []
    monkeypatch.setattr(product_release_dossiers, "resolve_saved_release_finding", lambda **kw: calls.append(kw) or {"status": "unresolved"}, raising=False)
    runner._run_post_fetch([], run_id="combined-cycle")
    assert process_saved_findings()["status"] == "stopped"
    assert calls == []
    assert len(transport.calls) == 2
    assert models.ProductReleaseDetectionState.objects.get(post_id=state.pk).completed_at is None
    pulse_control.request_state("running", expected_revision=1, actor="fixture", reason="resume")
    result = process_saved_findings()
    assert result["status"] == "running"
    assert result["processed"] == result["unresolved"] == 1
    assert result["queries"] > 0 and result["affected_rows"] > 0
    assert result["provider_calls"] == 0
    assert calls == [{"claim_id": 7}]
    enqueue_posts([state.pk])
    assert process_saved_findings()["processed"] == 1
    assert len(transport.calls) == 2


def test_missing_classifier_does_not_complete_or_consume_identity_retry(monkeypatch, tmp_path, settings):
    from core.product_release_detection_queue import enqueue_posts
    from monitor import pulse_control
    from monitor.pulse_processing import process_saved_findings

    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    pulse_control.initialize(directory=tmp_path, state="running", actor="fixture", reason="test")
    state, _runner, _transport = setup_cycle(monkeypatch)
    monkeypatch.setattr(product_release_dossiers, "resolve_saved_release_finding", lambda **kw: pytest.fail("unexpected identity write"), raising=False)
    enqueue_posts([state.pk])
    result = process_saved_findings()
    assert result["waiting_for_classification"] == 1
    assert result["processed"] == result["failed"] == 0
    work = models.ProductReleaseDetectionState.objects.get(post_id=state.pk)
    assert work.attempts == 0 and work.completed_at is None
    assert work.retry_at > timezone.now()


@pytest.mark.parametrize("request_limit,expected_calls", [(1, 0), (20, 2)])
def test_combined_pair_uses_existing_durable_budget_before_dispatch(monkeypatch, request_limit, expected_calls):
    from monitor.enrichment_budget import config_fingerprint

    state, runner, transport = setup_cycle(monkeypatch)
    monkeypatch.setattr(product_release_dossiers, "persist_classified_release_findings", lambda **kw: (), raising=False)
    now = timezone.now()
    window = models.EnrichmentBudgetWindow.objects.create(
        enrichment_window_kind="scheduled", starts_at=now, ends_at=now + timedelta(hours=1),
        request_limit=request_limit, usd_limit=Decimal(1),
        config_fingerprint=config_fingerprint(runner.cfg),
    )
    runner.cfg.harvest.enrichment.budget_window_id = str(window.pk)
    result = runner._run_post_fetch([], run_id="combined-budget")
    state.refresh_from_db()
    window.refresh_from_db()
    assert len(transport.calls) == result["provider_requests"] == expected_calls
    if expected_calls:
        from x_monitor.attribution import _MAX_RETRIES

        assert window.reserved_requests == 2 * _MAX_RETRIES
        assert window.reserved_usd > 0
        assert state.classification_status == "succeeded"
    else:
        assert window.reserved_requests == window.reserved_usd == 0
        assert state.classification_attempts == 0
        assert state.classification_status == "pending"
        assert result["enrichment_stop_reason"] == "enrichment_budget_exhausted"


def test_classification_backlog_cannot_starve_saved_release_identity(monkeypatch, tmp_path, settings):
    from core.product_release_detection_queue import enqueue_posts
    from monitor import pulse_control
    from monitor.pulse_processing import process_saved_findings

    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    pulse_control.initialize(directory=tmp_path, state="running", actor="fixture", reason="test")
    old = models.Post.objects.create(tweet_id="older-unclassified", text="Pending translation")
    models.PostEnrichmentState.objects.create(post=old)
    enqueue_posts([old.pk])
    state, runner, _transport = setup_cycle(monkeypatch)
    stub_saved_findings(monkeypatch)
    monkeypatch.setattr(product_release_dossiers, "resolve_saved_release_finding", lambda **kw: {"status": "unresolved"}, raising=False)
    runner._run_post_fetch([], run_id="combined-priority")
    result = process_saved_findings(limit=1)
    assert result["processed"] == 1 and result["waiting_for_classification"] == 0
    assert models.ProductReleaseDetectionState.objects.get(post_id=state.pk).completed_at is not None
    assert models.ProductReleaseDetectionState.objects.get(post_id=old.pk).completed_at is None


def test_real_dossier_writer_and_identity_reader_from_scheduled_publication(monkeypatch, tmp_path, settings):
    from pathlib import Path

    from core.collection_capture import read_document
    from monitor import pulse_control
    from monitor.pulse_processing import process_saved_findings

    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    pulse_control.initialize(directory=tmp_path, state="running", actor="fixture", reason="test")
    state, runner, transport = setup_cycle(monkeypatch)
    runner._run_post_fetch([], run_id="combined-real-dossier")
    state.refresh_from_db()
    assert state.classification_status == "succeeded"
    findings = read_publication_findings(state.pk)
    assert len(findings) == 1
    assert findings[0]["finding"]["observed_name"] == "Qwen4"
    assert findings[0]["finding"]["category"] == "model-llm"
    assert models.EventDossier.objects.count() == 1
    assert models.EventDossierSource.objects.get().post_id == state.pk
    claim = models.EventDossierClaim.objects.get(claim_kind_reference__code="availability")
    assert claim.release_access_channel_reference.code == "weights"
    assert claim.source_excerpt == "Qwen4 weights are available today."
    artifact = Path(settings.BASE_DIR) / ".local/p1-classified-example.json"
    artifact.parent.mkdir(exist_ok=True)
    artifact.write_text(json.dumps({
        "evidence_kind": "synthetic provider responses through real classifier/publication/archive writer",
        "packet": read_document(claim.source_archive),
    }, indent=2))
    counts = (models.EventDossier.objects.count(), models.EventDossierClaim.objects.count())
    outcome = process_saved_findings()
    assert outcome["processed"] == outcome["unresolved"] == 1
    assert len(transport.calls) == 2
    assert not models.Product.objects.exists()  # A release mention alone does not identify its issuer.
    assert (models.EventDossier.objects.count(), models.EventDossierClaim.objects.count()) == counts


def test_official_source_author_creates_product_through_real_cycle_and_saved_evidence(monkeypatch, tmp_path, settings):
    from core.product_release_detection_queue import enqueue_posts
    from monitor import pulse_control
    from monitor.pulse_processing import process_saved_findings

    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    pulse_control.initialize(directory=tmp_path, state="running", actor="fixture", reason="test")
    state, runner, transport = setup_cycle(monkeypatch, official=True)
    company = models.Company.objects.create(nickname="alibaba")
    models.BrandCompany.objects.create(brand_id="qwen", company=company)
    runner._run_post_fetch([], run_id="combined-official-source")
    state.refresh_from_db()
    assert state.classification_status == "succeeded"
    saved = read_publication_findings(state.pk)
    assert saved[0]["finding"]["issuer_evidence"] == {
        "relation": "source_author", "source_locator": None,
        "source_excerpt": "We released Qwen4 weights today.", "observed_name": None,
    }
    outcome = process_saved_findings()
    assert outcome["processed"] == 1
    assert outcome["unresolved"] == outcome["failed"] == 0
    product = models.Product.objects.get()
    assert product.display_name == "Qwen4"
    assert product.product_type.code == "model-llm"
    assert product.brand_id == "qwen"
    assert models.PostBrandProduct.objects.get(post_id=state.pk).product_id == product.pk
    from core.measurement_taxonomy import resolve_subject_id
    from core.pulse_readers import release_page

    subject = models.MeasurementSubject.objects.get(pk=resolve_subject_id("product", str(product.product_key)))
    assert subject.product_id == product.product_key
    row = release_page()["entries"][0]
    assert row["product_key"] == str(product.product_key)
    assert row["brand"]["id"] == "qwen"
    assert [owner["id"] for owner in row["companies"]] == ["alibaba"]
    assert row["category"] == "model-llm"
    assert not row["provider_mapping_present"]
    enqueue_posts([state.pk])
    assert process_saved_findings()["processed"] == 1
    assert models.Product.objects.count() == 1
    assert read_publication_findings(state.pk) == saved
    assert len(transport.calls) == 2


def captured_publication(monkeypatch, *, count=1):
    """Capture the real selected producer result for same-generation replay."""
    state, runner, transport = setup_cycle(monkeypatch, empty=count == 0)
    if count == 2:
        extra = deepcopy(transport.document["release_findings"]["findings"][0])
        extra["observed_name"] = None
        transport.document["release_findings"]["findings"].append(extra)
    captured = []
    publisher = cycle._publish_stage1_classification

    def publish(**kwargs):
        captured.append(deepcopy({key: value for key, value in kwargs.items() if key != "cfg"}))
        return publisher(**kwargs)

    monkeypatch.setattr(cycle, "_publish_stage1_classification", publish)
    runner._run_post_fetch([], run_id="combined-manifest")
    state.refresh_from_db()
    assert state.classification_status == "succeeded"
    assert len(captured) == 1
    # Reacquire the existing generation's claim, without calling a provider again.
    models.PostEnrichmentState.objects.filter(pk=state.pk).update(
        claim_run_id="combined-manifest", claim_expires_at=timezone.now() + timedelta(minutes=5),
    )
    return state, captured[0]


@pytest.mark.parametrize("initial_count,change", [(0, "extra"), (1, "empty"), (2, "subset"), (1, "extra")])
def test_same_revision_cannot_change_complete_release_output(monkeypatch, initial_count, change):
    from core.product_release_findings import FindingLimits, parse_release_findings

    state, publication = captured_publication(monkeypatch, count=initial_count)
    before = read_publication_findings(state.pk)
    findings = list(publication["result"]["release_findings"])
    if change == "empty":
        findings = []
    elif change == "subset":
        findings = findings[:1]
    else:
        document = extraction()["release_findings"]
        if initial_count:
            document["findings"][0]["observed_name"] = None
        findings.extend(parse_release_findings(document, source={"kind": "post", "id": state.pk},
            passages={"post": state.post.text}, allowed_channels=("weights",), limits=FindingLimits(8, 8, 4096)))
    publication["result"]["release_findings"] = findings
    with pytest.raises(ValueError, match="classification_trace_revision_conflict"):
        cycle._publish_stage1_classification(**publication)
    assert read_publication_findings(state.pk) == before
    assert models.PostBrandClassificationJudgment.objects.filter(post_id=state.pk).count() == 3


@pytest.mark.parametrize("count,older_writer", [(0, False), (1, False), (2, False), (1, True)])
def test_complete_output_manifest_replay_is_idempotent_and_ignores_trace_metadata(monkeypatch, count, older_writer):
    with monkeypatch.context() as initial:
        if older_writer:
            initial.setattr("core.classified_product_releases._record_repository_handoff", lambda post, findings: None)
        state, publication = captured_publication(monkeypatch, count=count)
    before = read_publication_findings(state.pk)
    if older_writer:
        assert "repository_stop_reason" not in before[0]["finding"]
    counts = (models.EventDossier.objects.count(), models.EventDossierClaim.objects.count(),
              models.CollectionEvidenceArchive.objects.count())
    # Untrusted trace envelopes cannot replace the manifest derived by the publisher.
    publication["result"]["classification_trace"]["final"]["changes_json"] = {"release_output": {"forged": True}}
    publication["result"]["release_findings"] = list(reversed(publication["result"]["release_findings"]))
    cycle._publish_stage1_classification(**publication)
    assert read_publication_findings(state.pk) == before
    assert (models.EventDossier.objects.count(), models.EventDossierClaim.objects.count(),
            models.CollectionEvidenceArchive.objects.count()) == counts
    assert models.PostBrandClassificationJudgment.objects.filter(post_id=state.pk).count() == 3


def test_empty_output_is_final_but_missing_manifest_is_pending(monkeypatch):
    state, _publication = captured_publication(monkeypatch, count=0)
    assert read_publication_findings(state.pk) == ()
    assert not models.EventDossier.objects.exists()
    final = models.PostBrandClassificationJudgment.objects.get(post_id=state.pk, stage="final")
    assert final.changes_json["release_output"]["finding_keys"] == []
    final.changes_json.pop("release_output")
    final.save(update_fields=["changes_json"])
    assert selected_release_revision(state.pk) is None
    assert read_publication_findings(state.pk) is None


@pytest.mark.parametrize("tamper", ["missing", "extra", "digest"])
def test_reader_rejects_actual_saved_output_tampering(monkeypatch, tamper):
    from django.db import IntegrityError

    from core.product_release_findings import finding_identity

    state, _publication = captured_publication(monkeypatch)
    saved = read_publication_findings(state.pk)
    anchor = models.EventDossierClaim.objects.get(pk=saved[0]["anchor_claim_id"])
    if tamper == "missing":
        with pytest.raises(IntegrityError, match="immutable"):
            anchor.delete()
        assert read_publication_findings(state.pk) == saved
        # The DB guard prevents deletion; independently prove the reader's
        # complete-output check rejects an incomplete storage response.
        monkeypatch.setattr(product_release_dossiers, "read_saved_release_findings", lambda **kwargs: ())
    elif tamper == "extra":
        extra = deepcopy(saved[0]["finding"])
        extra["observed_name"] = None
        extra["finding_key"] = finding_identity({"kind": "post", "id": state.pk},
            observed_name=None, version=extra["version"], variant=extra["variant"], assertions=extra["assertions"])
        product_release_dossiers.persist_classified_release_findings(
            source={"kind": "post", "id": state.pk}, **selected_release_revision(state.pk),
            findings=[extra], extraction_version="test-tampered-extra",
        )
    else:
        with pytest.raises(IntegrityError, match="immutable"):
            models.EventDossierClaim.objects.filter(pk=anchor.pk).update(source_archive=None)
        assert read_publication_findings(state.pk) == saved
        altered = deepcopy(saved)
        altered[0]["finding"]["category"] = "other"
        monkeypatch.setattr(product_release_dossiers, "read_saved_release_findings", lambda **kwargs: altered)
    with pytest.raises(ValueError, match="classification_release_output_mismatch"):
        read_publication_findings(state.pk)


@pytest.mark.parametrize("manifest", [
    None, {}, {"schema": "unknown", "finding_keys": [], "sha256": "a" * 64},
    {"schema": "pulse-classified-release-output-v1", "finding_keys": [], "sha256": "a" * 64, "extra": True},
    {"schema": "pulse-classified-release-output-v1", "finding_keys": ["b" * 64, "a" * 64], "sha256": "a" * 64},
    {"schema": "pulse-classified-release-output-v1", "finding_keys": ["a" * 64] * 2, "sha256": "a" * 64},
    {"schema": "pulse-classified-release-output-v1", "finding_keys": [str(n) * 64 for n in range(9)], "sha256": "a" * 64},
    {"schema": "pulse-classified-release-output-v1", "finding_keys": [], "sha256": "bad"},
])
def test_selected_trace_writer_requires_strict_manifest_even_for_direct_callers(monkeypatch, manifest):
    state, publication = captured_publication(monkeypatch)
    selected = models.PostBrandClassificationState.objects.get(post_id=state.pk)
    trace = publication["result"]["classification_trace"]
    trace["final"]["changes_json"] = selected.selected_final_judgment.changes_json
    with pytest.raises(ValueError, match="classification_release_manifest_invalid"):
        cycle._persist_classification_trace(
            post_id=state.pk, brand_ids={"qwen"}, trace=trace,
            final_by_brand=cycle._parse_published_classifications(publication["result"]["by_brand"], {"qwen"}),
            model=publication["model"], run_id="new-untrusted-run",
            fingerprint=selected.input_context_fingerprint, release_manifest=manifest,
        )
    assert models.PostBrandClassificationJudgment.objects.filter(post_id=state.pk).count() == 3


@pytest.mark.parametrize("saved_url", [None, "https://x.com/QwenOfficial/status/quoted-source"])
def test_publication_maps_only_saved_source_urls_and_preserves_finding_key(saved_url):
    from core.classified_product_releases import _source_bound_findings
    from core.product_release_findings import FindingLimits, parse_release_findings

    quoted = models.Post.objects.create(tweet_id="quoted-source", text=case()["state"]["source_text"],
                                        tweet_url=saved_url)
    post = models.Post.objects.create(tweet_id="quoting-post", text="Interesting release", quoted_status_id=quoted)
    document = extraction()["release_findings"]
    document["findings"][0]["assertions"][0]["source_locator"] = "context_0"
    findings = parse_release_findings(document, source={"kind": "post", "id": post.pk},
        passages={"context_0": quoted.text}, allowed_channels=("weights",),
        limits=FindingLimits(8, 8, 4096))
    saved = _source_bound_findings(post, {"text": post.text,
        "context": [{"text": quoted.text, "provenance": "stored_quote"}]}, findings)
    assert saved[0]["assertions"][0]["source_locator"] == saved_url
    assert saved[0]["finding_key"] == findings[0]["finding_key"]


@pytest.mark.parametrize("forged_issuer", [False, True])
def test_publication_rechecks_passage_evidence_before_writing(forged_issuer):
    from core.classified_product_releases import _source_bound_findings
    from core.product_release_findings import FindingLimits, parse_release_findings

    text = case()["state"]["source_text"]
    post = models.Post.objects.create(tweet_id="source-recheck", text=text)
    findings = parse_release_findings(extraction()["release_findings"],
        source={"kind": "post", "id": post.pk}, passages={"post": text},
        allowed_channels=("weights",), limits=FindingLimits(8, 8, 4096))
    if forged_issuer:
        findings[0]["issuer_evidence"] = {"relation": "source_author", "source_locator": "post",
            "source_excerpt": "We release Qwen4", "observed_name": None}
        supplied = text
    else:
        supplied = "Different source content"
    with pytest.raises(ValueError, match="evidence_not_supplied"):
        _source_bound_findings(post, {"text": supplied}, findings)


@pytest.mark.parametrize("saved_url", [None, "https://x.com/QwenOfficial/status/lineage"])
def test_lineage_survives_real_publication_as_source_evidence_without_product_relationships(monkeypatch, saved_url):
    state, runner, transport = setup_cycle(monkeypatch)
    excerpt = "Qwen4 is the successor to Qwen3."
    state.post.text += " " + excerpt
    state.post.tweet_url = saved_url
    state.post.save(update_fields=["text", "tweet_url"])
    relation = {"relationship_kind": "new_version", "parent_observed_name": "Qwen3",
                "source_locator": "post", "source_excerpt": excerpt}
    transport.document["release_findings"]["findings"][0]["lineage_evidence"] = [relation]
    respond = transport.messages_create

    def supported(**kwargs):
        response = respond(**kwargs)
        if not kwargs["model"].startswith("deepseek"):
            response["answers"]["release:0:lineage:0:supported"]["noul"] = 0.9
        return response

    monkeypatch.setattr(transport, "messages_create", supported)
    runner._run_post_fetch([], run_id="combined-lineage")
    state.refresh_from_db()
    assert state.classification_status == "succeeded"
    saved = read_publication_findings(state.pk)
    assert saved[0]["finding"]["lineage_evidence"] == [{**relation, "source_locator": saved_url}]
    claim = models.EventDossierClaim.objects.get(scope_key__startswith="pulse-lineage-v1:")
    assert claim.source_excerpt == excerpt
    assert claim.source_locator == saved_url
    assert claim.claim_kind_reference.code == "release_context"
    assert not models.ProductRelationship.objects.exists()
    assert len(transport.calls) == 2


@pytest.mark.parametrize("mutation", ["excerpt", "locator"])
def test_publication_rechecks_lineage_source_binding(mutation):
    from core.classified_product_releases import _source_bound_findings
    from core.product_release_findings import FindingLimits, parse_release_findings

    text = case()["state"]["source_text"] + " Qwen4 replaces Qwen3."
    post = models.Post.objects.create(tweet_id="lineage-recheck", text=text)
    document = extraction()["release_findings"]
    document["findings"][0]["lineage_evidence"] = [{
        "relationship_kind": "new_version", "parent_observed_name": "Qwen3",
        "source_locator": "post", "source_excerpt": "Qwen4 replaces Qwen3.",
    }]
    findings = parse_release_findings(document, source={"kind": "post", "id": post.pk},
        passages={"post": text}, allowed_channels=("weights",), limits=FindingLimits(8, 8, 4096))
    findings[0]["lineage_evidence"][0]["source_" + mutation] = "invented"
    with pytest.raises(ValueError, match="classification_lineage_evidence_not_supplied"):
        _source_bound_findings(post, {"text": text}, findings)


@pytest.mark.parametrize("novelty,channel", [("historical_release", "weights"), ("availability_update", "api")])
def test_qualified_recap_or_availability_post_joins_original_release_without_reclassification(
    monkeypatch, tmp_path, settings, novelty, channel,
):
    from core.product_release_detection_queue import enqueue_posts
    from core.pulse_readers import release_page, release_sources
    from monitor import pulse_control
    from monitor.pulse_processing import process_saved_findings

    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    pulse_control.initialize(directory=tmp_path, state="running", actor="fixture", reason="test")
    original, runner, transport = setup_cycle(monkeypatch, official=True)
    runner._run_post_fetch([], run_id="original-launch")
    assert process_saved_findings()["processed"] == 1
    product = models.Product.objects.get()
    original_packet = read_publication_findings(original.pk)
    later_text = ("Recap: Qwen4 weights were released on 2026-11-16." if novelty == "historical_release"
                  else "Qwen4 API access became available on 2026-11-17.")
    effective_day = "2026-11-16" if novelty == "historical_release" else "2026-11-17"
    post = models.Post.objects.create(tweet_id="later-qualified-source", text=later_text,
                                     lang="en", lang_detected="en", author_handle="independent-commentator")
    cycle._persist_attribution(post, ["qwen"], [])
    models.PostBrand.objects.create(post=post, brand_id="qwen")
    # Existing independently qualified identity evidence is the input here;
    # neither the classifier's brand topic nor a matching name creates it.
    models.PostBrandProduct.objects.create(
        post=post, brand_id="qwen", product=product, observed_name="Qwen4",
        source_evidence={"original_release_claim": str(original_packet[0]["anchor_claim_id"])},
        verification_policy_version="fixture-qualified-source-v1",
    )
    models.PostEnrichmentState.objects.create(post=post, translation_status="succeeded")
    transport.document = extraction()
    transport.document["entities"][0]["evidence"] = later_text
    finding = transport.document["release_findings"]["findings"][0]
    finding["novelty"] = novelty
    finding["assertions"][0]["source_excerpt"] = later_text
    finding["assertions"][0]["assertion_text"] = later_text
    finding["assertions"][0]["access_channel"] = channel
    finding["assertions"][0]["effective"] = {"precision": "day", "value": effective_day, "timezone": None}
    respond = transport.messages_create

    def milestone(**kwargs):
        answer = respond(**kwargs)
        if not kwargs["model"].startswith("deepseek"):
            question = answer["answers"]["release:0:novelty"]
            question["choice"] = novelty
            question["probabilities"] = {key: float(key == novelty) for key in question["probabilities"]}
        return answer

    monkeypatch.setattr(transport, "messages_create", milestone)
    runner._run_post_fetch([], run_id="later-release-source")
    before = read_publication_findings(post.pk)
    assert models.EventDossier.objects.filter(merged_into__isnull=True).count() == 2
    outcome = process_saved_findings(limit=1)
    assert outcome["failed"] == 0 and outcome["merged"] == 1
    assert models.Product.objects.count() == 1
    page = release_page()["entries"]
    assert len(page) == 1 and page[0]["product_key"] == str(product.product_key)
    assert page[0]["sources_count"] == 2
    sources = release_sources(page[0]["id"])["entries"]
    assert {source["post_id"] for source in sources} == {original.pk, post.pk}
    after = read_publication_findings(post.pk)
    assert after[0]["finding"] == before[0]["finding"]
    assert after[0]["finding"]["assertions"][0]["access_channel"] == channel
    assert after[0]["finding"]["assertions"][0]["effective_date"] == effective_day
    assert read_publication_findings(original.pk)[0]["finding"] == original_packet[0]["finding"]
    counts = (models.EventDossier.objects.count(), models.EventDossierSource.objects.count(),
              models.EventDossierClaim.objects.count(), models.CollectionEvidenceArchive.objects.count())
    enqueue_posts([original.pk, post.pk])
    assert process_saved_findings()["failed"] == 0
    assert counts == (models.EventDossier.objects.count(), models.EventDossierSource.objects.count(),
                      models.EventDossierClaim.objects.count(), models.CollectionEvidenceArchive.objects.count())
    assert len(transport.calls) == 4
    from pathlib import Path

    receipt_path = Path(settings.BASE_DIR) / ".local/p1-association-growth.json"
    receipt = json.loads(receipt_path.read_text()) if receipt_path.exists() else {}
    receipt[novelty] = {
        "posts": 2, "products": models.Product.objects.count(), "canonical_events": 1,
        "stored_dossiers": counts[0], "stored_source_links": counts[1],
        "stored_claims": counts[2], "stored_archives": counts[3],
        "canonical_source_links": page[0]["sources_count"], "unchanged_replay_growth": 0,
        "physical_provider_calls": 0, "synthetic_transport_requests": 4,
        "storage_note": "Existing merge preserves retired dossier/source/claim history and copies claims to the canonical event.",
    }
    receipt_path.write_text(json.dumps(receipt, indent=2))


@pytest.mark.parametrize("limited", [False, True])
def test_association_progress_is_pending_without_retry_charge_or_model_calls(monkeypatch, tmp_path, settings, limited):
    from core import product_identity
    from monitor import pulse_control
    from monitor.pulse_processing import process_saved_findings

    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    pulse_control.initialize(directory=tmp_path, state="running", actor="fixture", reason="test")
    state, runner, transport = setup_cycle(monkeypatch, official=True)
    runner._run_post_fetch([], run_id="association-progress")
    models.ProductReleaseDetectionState.objects.filter(post_id=state.pk).update(attempts=2)
    calls = []

    def reconcile(**kwargs):
        assert not connection.in_atomic_block
        assert kwargs["max_merges"] == 1
        assert kwargs["candidate_limit"] == 50
        assert kwargs["claim_limit"] == 50
        assert 0 < kwargs["max_seconds"] <= 5
        calls.append(kwargs)
        return {"status": "candidate_limit" if limited and len(calls) == 1 else "ready",
                "merged_ids": [], "more_remaining": len(calls) == 1}

    monkeypatch.setattr(product_identity, "reconcile_product_release_events", reconcile, raising=False)
    first = process_saved_findings()
    pending = models.ProductReleaseDetectionState.objects.get(post_id=state.pk)
    assert first["association_pending"] == 1 and first["due_remaining"]
    assert first["association_limited"] == int(limited)
    if limited:
        assert pulse_control.read_status()["diagnostics"][-1]["code"] == "association_candidate_limit"
    assert pending.completed_at is None and pending.attempts == 2 and pending.error_code == ""
    second = process_saved_findings()
    pending.refresh_from_db()
    assert second["processed"] == 1 and not second["due_remaining"]
    assert pending.completed_at == pending.requested_at and pending.attempts == 0
    assert len(transport.calls) == 2


@pytest.mark.parametrize("interruption", ["failure", "new_generation"])
def test_association_recovery_preserves_committed_identity_and_fences_queue_completion(
    monkeypatch, tmp_path, settings, interruption,
):
    from core import product_identity
    from core.product_release_detection_queue import enqueue_posts
    from monitor import pulse_control
    from monitor.pulse_processing import process_saved_findings

    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    pulse_control.initialize(directory=tmp_path, state="running", actor="fixture", reason="test")
    state, runner, transport = setup_cycle(monkeypatch, official=True)
    runner._run_post_fetch([], run_id="association-recovery")
    calls = []

    def reconcile(**kwargs):
        assert not connection.in_atomic_block
        calls.append(kwargs)
        if len(calls) == 1:
            if interruption == "failure":
                raise ValueError("injected merge failure")
            enqueue_posts([state.pk])
        return {"merged_ids": [], "more_remaining": False}

    monkeypatch.setattr(product_identity, "reconcile_product_release_events", reconcile, raising=False)
    first = process_saved_findings()
    pending = models.ProductReleaseDetectionState.objects.get(post_id=state.pk)
    assert pending.completed_at is None
    assert pending.attempts == int(interruption == "failure")
    assert first["failed"] == int(interruption == "failure")
    product_key = models.Product.objects.get().product_key
    if interruption == "failure":
        assert pending.retry_at is not None
        models.ProductReleaseDetectionState.objects.filter(pk=pending.pk).update(retry_at=None)
    second = process_saved_findings()
    pending.refresh_from_db()
    assert second["processed"] == 1 and not second["due_remaining"]
    assert pending.completed_at == pending.requested_at and pending.attempts == 0
    assert models.Product.objects.get().product_key == product_key
    assert len(transport.calls) == 2


def test_nonprogressing_association_cannot_starve_later_ready_post(monkeypatch, tmp_path, settings):
    from core import product_identity
    from monitor import pulse_control
    from monitor.pulse_processing import process_saved_findings

    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    pulse_control.initialize(directory=tmp_path, state="running", actor="fixture", reason="test")
    original, runner, transport = setup_cycle(monkeypatch, official=True)
    runner._run_post_fetch([], run_id="first-association-request")
    later = models.Post.objects.create(tweet_id="later-no-new-product", text="Qwen usage discussion.",
                                       lang="en", lang_detected="en")
    cycle._persist_attribution(later, ["qwen"], [])
    models.PostBrand.objects.create(post=later, brand_id="qwen")
    models.PostEnrichmentState.objects.create(post=later, translation_status="succeeded")
    transport.document = {"entities": [], "release_findings": {"schema": "pulse-release-findings-v1", "findings": []}}
    runner._run_post_fetch([], run_id="later-association-request")
    monkeypatch.setattr(product_identity, "reconcile_product_release_events", lambda **kwargs: {
        "status": "busy", "merged_ids": [], "more_remaining": True,
    }, raising=False)
    first = process_saved_findings(limit=1)
    old_work = models.ProductReleaseDetectionState.objects.get(post_id=original.pk)
    later_work = models.ProductReleaseDetectionState.objects.get(post_id=later.pk)
    assert first["association_pending"] == 1 and old_work.completed_at is None
    assert old_work.requested_at > later_work.requested_at
    second = process_saved_findings(limit=1)
    later_work.refresh_from_db()
    old_work.refresh_from_db()
    assert second["processed"] == 1 and second["association_pending"] == 0
    assert later_work.completed_at == later_work.requested_at
    assert old_work.completed_at is None and old_work.attempts == 0
    assert len(transport.calls) == 4


def test_cycle_supplies_saved_profile_to_jev_without_an_extra_call(monkeypatch):
    from x_monitor.attribution import _two_role_fingerprint

    state, runner, transport = setup_cycle(monkeypatch, official=True)
    account = state.post.author
    other = models.Brand.objects.create(nickname="otherpublisher")
    models.BrandAccount.objects.create(brand=other, account=account, role_id="official")
    account.bio = "We build Qwen models."
    account.save(update_fields=["bio"])
    state.post.author_profile_bio = {
        "description": "We build Qwen models.",
        "entities": {"url": {"urls": [{"expanded_url": "https://qwen.example"}]}},
    }
    state.post.save(update_fields=["author_profile_bio"])
    runner._run_post_fetch([], run_id="pulse-profile-fallback")
    assert len(transport.calls) == 2
    request = json.loads(transport.calls[1]["messages"][0]["content"])
    assert "otherpublisher" in [a["brand_id"] for a in request["state"]["author_affiliations"]]
    profile = request["state"]["author_profile_evidence"]
    assert "qwen.example" in profile["domains"]
    assert any(source["text"] == "We build Qwen models." for source in profile["sources"])
    assert not any(source["id"] == f"post:{state.post_id}" for source in profile["sources"])
    tweet = {"tweet_id": "fixture", "text": "Post", "_classification_pipeline": "compressed8_pulse_v1"}
    before = _two_role_fingerprint(tweet)
    tweet["author_profile_evidence"] = profile
    assert _two_role_fingerprint(tweet) != before


def test_classifier_supported_third_party_creates_product_without_official_author(monkeypatch, tmp_path, settings):
    from monitor import pulse_control
    from monitor.pulse_processing import process_saved_findings

    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    pulse_control.initialize(directory=tmp_path, state='running', actor='fixture', reason='test')
    state, runner, transport = setup_cycle(monkeypatch)
    statement = 'Qwen released Qwen4 weights today, says reporter.'
    state.post.text = statement
    state.post.save(update_fields=['text'])
    transport.document['entities'][0]['evidence'] = statement
    finding = transport.document['release_findings']['findings'][0]
    finding['assertions'][0]['source_excerpt'] = statement
    finding['issuer_evidence'] = {'relation': 'attributed_party', 'source_locator': 'post',
                                  'source_excerpt': statement, 'observed_name': 'Qwen'}
    call = transport.messages_create

    def affirmative_publisher(**kwargs):
        result = call(**kwargs)
        if not kwargs['model'].startswith('deepseek'):
            result['answers']['release:0:publisher:qwen']['noul'] = 0.9
        return result

    transport.messages_create = affirmative_publisher
    runner._run_post_fetch([], run_id='third-party-publisher')
    state.refresh_from_db()
    assert state.classification_status == 'succeeded'
    assert read_publication_findings(state.pk)[0]['finding']['brand_id'] == 'qwen'
    outcome = process_saved_findings()
    assert outcome['processed'] == 1 and outcome['unresolved'] == outcome['failed'] == 0
    product = models.Product.objects.get()
    assert (product.display_name, product.brand_id) == ('Qwen4', 'qwen')
    assert models.PostBrandProduct.objects.get(post_id=state.pk).source_evidence['issuer_claim'] == 'attributed_party'
    assert not models.BrandAccount.objects.exists()



@pytest.mark.parametrize("case_kind", [
    "aliases", "smartidentifier-dsv4", "smartidentifier-dsv4-catalog", "quoted-aliases", "variants", "quoted-variants", "category-conflict",
    "different-publisher", "different-variant", "withdrawn-evidence",
    "alternate-first", "product-conflict", "prior-variant-conflict", "alternate-repo-link", "alternate-repo-printed",
    "alternate-repo-ambiguous", "alternate-repo-variant", "alternate-repo-withdrawn", "article-repo", "article-repo-unproven-alias",
])
def test_explicit_release_aliases_share_product_and_launch_evidence(
    monkeypatch, settings, tmp_path, case_kind, client, request,
):
    from core.pulse_readers import release_page
    from monitor import pulse_control
    from monitor.pulse_processing import process_saved_findings

    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    pulse_control.initialize(directory=tmp_path, state="running", actor="fixture", reason="test")
    first, runner, transport = setup_cycle(monkeypatch, sentinel=True, post_id="2127427537999683638")
    models.Brand.objects.create(nickname="mistral", display_name="Mistral")
    separate_variants = case_kind in {"variants", "quoted-variants"}
    second_name = "Clipstral Preview" if separate_variants else "Mistral Multimodal Embed"
    names = ("Clipstral", second_name)
    if case_kind.startswith("smartidentifier-dsv4"):
        models.Brand.objects.get_or_create(nickname="deepseek", defaults={"display_name": "DeepSeek"})
        names = ("DeepSeek V4", "dsv4")
        second_name = names[1]
    template = deepcopy(transport.document["release_findings"]["findings"][0])
    call = transport.messages_create

    def model_category(**kwargs):
        response = call(**kwargs)
        if not kwargs["model"].startswith("deepseek"):
            request = json.loads(kwargs["messages"][0]["content"])
            second_category = "model-llm" if case_kind == "category-conflict" else "model-other"
            categorized = answers(request, choices={
                "release:0:category": "model-other", "release:1:category": second_category,
            })
            for index in range(2):
                key = f"release:{index}:category"
                if key in response["answers"]:
                    response["answers"][key] = categorized["answers"][key]
        return response

    monkeypatch.setattr(transport, "messages_create", model_category)

    def publish(post, statement, issuer_index, ordinal, *, report_names=names, publisher="Mistral",
                variant=None, weights=None, quote=None):
        post.text = statement
        post.created_at = timezone.now() - timedelta(minutes=3 - ordinal)
        post.tweet_url = f"https://x.com/reporter/status/{post.pk}"
        post.is_quote = bool(quote)
        post.quoted_text = quote
        post.save(update_fields=["text", "created_at", "tweet_url", "is_quote", "quoted_text"])
        findings = []
        for index, name in enumerate(report_names):
            finding = deepcopy(template)
            finding.update(observed_name=name, category="model-other", variant=variant)
            excerpt = quote if quote and name == second_name else statement
            finding["assertions"][0].update(
                claim_kind="release_report", assertion_text=excerpt, source_excerpt=excerpt,
                source_locator="context_0" if excerpt == quote else "post", access_channel=None,
            )
            if weights and name == second_name:
                finding["assertions"].append({
                    **finding["assertions"][0], "claim_kind": "availability", "access_channel": "weights",
                    "assertion_text": weights, "source_excerpt": weights,
                })
            if index == issuer_index or separate_variants:
                finding["issuer_evidence"] = {
                    "relation": "attributed_party", "source_locator": "post",
                    "source_excerpt": statement, "observed_name": publisher,
                }
            findings.append(finding)
        transport.document["entities"] = []
        transport.document["release_findings"]["findings"] = findings
        runner._run_post_fetch([], run_id=f"clipstral-alias-{ordinal}")
        assert models.PostEnrichmentState.objects.get(post_id=post.pk).classification_status == "succeeded"
        saved = read_publication_findings(post.pk)
        assert len(saved) == (2 if separate_variants else 1)
        if not case_kind.startswith("smartidentifier-dsv4"):
            process_saved_findings()
        return saved

    first_statement = f"Mistral released Clipstral ({second_name}), a 1.2B open-weight model that embeds images, videos and multilingual text in one shared space."
    if case_kind.startswith("smartidentifier-dsv4"):
        from core.smart_identifier import lookup_identifier, smartidentifier

        has_catalog_row = case_kind == "smartidentifier-dsv4-catalog"
        catalog_row = None
        if has_catalog_row:
            catalog_row = models.Product.objects.create(brand_id="deepseek", display_name="DeepSeek V4")
        assert smartidentifier("product", "dsv4").status == "pending"
        statement = "DeepSeek released DeepSeek V4 (dsv4), an open-weight model."
        publish(first.post, statement, 0, 0, publisher="DeepSeek")
        assert models.Product.objects.filter(brand_id="deepseek").count() == int(has_catalog_row)
        assert lookup_identifier("product", "dsv4").status == "pending"
        pulse_control.request_state("stopped", expected_revision=1, actor="fixture", reason="test")
        assert smartidentifier("product", "dsv4").status == "pending"
        assert models.Product.objects.filter(brand_id="deepseek").count() == int(has_catalog_row)
        pulse_control.request_state("running", expected_revision=2, actor="fixture", reason="resume")
        identified = smartidentifier("product", "dsv4")
        product = models.Product.objects.get(brand_id="deepseek")
        if catalog_row:
            assert product == catalog_row
        assert identified.record_id == product.pk and "selected release claim" in identified.evidence[0]
        for spelling in ("deepseek-v4", "deepseek v4", "dsv4"):
            assert smartidentifier("product", spelling).record_id == product.pk
        source_only_name = "dsv4" if has_catalog_row else "DeepSeek V4"
        assert any("release alias" in rule for rule in smartidentifier("product", source_only_name).evidence)
        models.Post.objects.filter(pk=first.post_id).update(text="Source corrected.")
        assert smartidentifier("product", source_only_name).status == "pending"
        return
    if case_kind.startswith("article-repo"):
        from unittest.mock import patch

        import httpx
        from django.db import connections

        from core.benchmark_attribution import USES
        from core.benchmark_metric_identity import register_definitions
        from core.release_chart_collection import collect_due_release_metrics
        from tests.test_benchmark_use_policy import decision

        settings.BENCHMARK_COLLECTION_ENABLED = True
        settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
        official = models.Account.objects.create(
            author_id="1667249535519805451", handle="MistralAI", display_name="Mistral AI",
        )
        models.BrandAccount.objects.create(brand_id="mistral", account=official, role_id="official")
        hf, _ = models.DataSource.objects.get_or_create(
            pk="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption"},
        )
        register_definitions(sources={"hf"})
        hf.enabled = True
        hf.metadata["use_policy"] = {use: decision() for use in USES}
        hf.save(update_fields=["enabled", "metadata"])
        shortlink = "https://t.co/PaGw0w1rSi"
        status_link = "https://t.co/YtZsctedQh"
        publisher_url = "https://mistral.ai/news/mistral-multimodal-embed/"
        status_id = "2127405079850271079"
        repository = "mistralai/Mistral-Multimodal-Embed"
        canonical = repository + "-1B"
        quote = "Meet Mistral Multimodal Embed, aka Clipstral: a 1.2B-parameter open-weight model."
        original_statement = quote if case_kind == "article-repo" else "We released Clipstral."
        original = original_statement + "\n\nWeights, code, technical report: " + shortlink
        first.post.quoted_author_handle = "MistralAI"
        first.post.entities = {"urls": [{
            "url": status_link, "expanded_url": f"https://x.com/MistralAI/status/{status_id}",
        }]}
        first.post.save(update_fields=["quoted_author_handle", "entities"])
        [row] = publish(first.post, "Mistral just released Clipstral. " + status_link, 0, 0, quote=quote)
        assert row["finding"]["observed_name"] == "Clipstral"
        lookups = []

        def native_status(handle, name, budget, report_id, *, status_id):
            lookups.append((handle, name, report_id, status_id))
            budget.remaining -= 1
            return [{
                "id": status_id, "author_id": official.author_id, "author_handle": "MistralAI",
                "author_name": "Mistral AI", "text": original,
                "created_at": (first.post.created_at - timedelta(days=1)).isoformat(),
            }]

        def public_page(url, *, max_bytes, deadline, max_requests):
            assert (url, max_requests) == (shortlink, 3)
            metadata = {
                "@type": "BlogPosting", "@id": publisher_url, "mainEntityOfPage": publisher_url,
                "name": "Introducing Mistral Multimodal Embed",
                "datePublished": (first.post.created_at - timedelta(days=1)).date().isoformat(),
            }
            html = (
                f'<script type="application/ld+json">{json.dumps(metadata)}</script>'
                '<a href="https://x.com/mistralai">Mistral on X</a>'
                f'<a href="https://huggingface.co/{repository}">Weights</a>'
            )
            return html.encode(), publisher_url, "text/html"

        requests = []

        def hub(request):
            if request.url.host != "huggingface.co" or not request.url.path.startswith("/api/models/"):
                return httpx.Response(404)
            requests.append(request.url.path)
            if request.url.path == f"/api/models/{repository}":
                return httpx.Response(307, headers={"location": f"/api/models/{canonical}"})
            assert request.url.path == f"/api/models/{canonical}"
            return httpx.Response(200, json={
                "id": canonical, "author": "mistralai", "downloads": 28,
                "_id": "6afd807edf50a30dd18ca7da", "createdAt": "2026-11-29T10:00:00.000Z",
                "private": False, "disabled": False,
            })

        monkeypatch.setattr("core.release_publisher_recovery._metered_publisher_lookup", native_status)
        monkeypatch.setattr("core.staff_assets.public_fetch.fetch_before_deadline", public_page)
        with httpx.Client(transport=httpx.MockTransport(hub)) as provider:
            retained = collect_due_release_metrics(client=provider, confirm_identities=True)
            assert retained["fresh_publisher_progress"]
            assert models.Post.objects.filter(pk=status_id).exists()
            article = collect_due_release_metrics(client=provider, confirm_identities=True)
            if case_kind == "article-repo-unproven-alias":
                assert not article.get("fresh_publisher_progress")
                assert not models.SourceSubjectMapping.objects.filter(source_id="hf").exists()
                assert not models.MetricValue.objects.exists()
                assert not requests
                return
            assert article["fresh_publisher_progress"]
            assert models.EventDossierClaim.objects.filter(
                scope_key=f"official-hf-model:{repository}", source_locator=publisher_url,
            ).exists()
            measured = collect_due_release_metrics(client=provider, confirm_identities=True)
        assert measured["applied"] == 1, measured
        assert lookups == [("mistralai", "Clipstral", first.post.pk, status_id)]
        assert requests[:2] == [f"/api/models/{repository}", f"/api/models/{canonical}"]
        product = models.Product.objects.get()
        assert product.repo_id == canonical
        mapping = models.SourceSubjectMapping.objects.get(
            purpose="catalog", source_id="hf", external_identifier=canonical,
        )
        assert mapping.subject.product_id == product.product_key
        value = models.MetricValue.objects.get(source_metric__metric_key="downloads")
        assert value.integer_value == 28
        assert value.observation.mapping.subject.product_id == product.product_key
        assert first.post.fetched_at <= value.observation.observed_at <= first.post.fetched_at + timedelta(minutes=15)
        card, = [entry for entry in release_page()["entries"] if entry["name"] == "Clipstral"]
        assert card["product_key"] == str(product.product_key)
        serving, *_ = request.getfixturevalue("serving_login")
        with patch.object(connections["default"], "connection", serving):
            listing = client.get("/pulse", secure=True)
            chart = client.get("/general/chart/", {"release": card["id"]}, secure=True)
        assert f'release={card["id"]}' in listing.content.decode()
        assert chart.status_code == 200, chart.content
        latest, = [reading for reading in chart.json()["latest_observations"] if reading["key"] == "hf:downloads"]
        assert str(latest["value"]) == "28" and str(latest["observation_id"]) == str(value.observation_id)
        return

    if case_kind.startswith("alternate-repo-"):
        import httpx

        from core.product_release_acquisition import (
            _source_bound_hf_repo,
            drain_due_hf_acquisitions,
        )

        repository = "mistralai/Mistral-Multimodal-Embed"
        weights = None
        if case_kind == "alternate-repo-printed":
            models.DataSource.objects.get_or_create(
                pk="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption"},
            )
            owner = models.Account.objects.create(data_source_id="hf", external_identifier="mistralai")
            models.BrandAccount.objects.create(brand_id="mistral", account=owner, role_id="official")
            first.post.author = models.Account.objects.create(author_id="12345678", handle="reporter")
            first.post.save(update_fields=["author"])
            weights = f"Weights are available on Hugging Face ({repository})."
            first_statement += f"\n{weights}"
        else:
            suffix = "-Preview" if case_kind == "alternate-repo-variant" else ""
            first_statement += f"\nhttps://huggingface.co/{repository}{suffix}"
            if case_kind == "alternate-repo-ambiguous":
                first_statement += "\nhttps://huggingface.co/another-lab/Mistral-Multimodal-Embed"
        [row] = publish(first.post, first_statement, 0, 0, weights=weights)
        assert row["finding"]["observed_name"] == "Clipstral"
        claim = models.EventDossierClaim.objects.get(pk=row["anchor_claim_id"])
        if case_kind in {"alternate-repo-variant", "alternate-repo-ambiguous"}:
            assert not claim.collection_job_links.exists()
            return
        target = claim.collection_job_links.get().job.targets.get()
        assert target.native_identifier == repository and target.target_role == "exact_model"
        if case_kind == "alternate-repo-withdrawn":
            models.Post.objects.filter(pk=first.post_id).update(
                text=f"Correction. https://huggingface.co/{repository}",
            )
            assert _source_bound_hf_repo(models.EventDossierClaim.objects.get(pk=claim.pk)) is None
            return
        product = models.Product.objects.get(brand_id="mistral")
        requests = []

        def provider(request):
            requests.append(request.url.path)
            return httpx.Response(200, json={
                "id": repository, "author": "mistralai", "downloads": 0, "_id": "0123456789abcdef01234567",
                "createdAt": "2026-11-29T10:00:00.000Z", "private": False, "disabled": False,
            })

        with httpx.Client(transport=httpx.MockTransport(provider)) as transport_client:
            drain_due_hf_acquisitions(client=transport_client, limit=1, execute=True)
        assert requests == [f"/api/models/{repository}"]
        mappings = models.SourceSubjectMapping.objects.filter(purpose="catalog", source_id="hf")
        if weights:
            assert mappings.get().subject.product_id == product.product_key
            product.refresh_from_db()
            assert product.repo_id == repository
            assert models.Product.objects.count() == 1
        else:
            assert not mappings.exists()
        return

    first_names = names
    first_variant = None
    if case_kind in {"alternate-first", "product-conflict", "prior-variant-conflict"}:
        first_names = (second_name,)
        first_statement = f"Mistral released {second_name}, a 1.2B open-weight model."
    if case_kind == "prior-variant-conflict":
        first_variant = "Preview"
        first_statement = f"Mistral released the Preview of {second_name}, a 1.2B open-weight model."
        provisional = models.Product.objects.create(brand_id="mistral", display_name=second_name)
        models.PostBrandProduct.objects.create(
            brand_id="mistral", post=first.post, product=provisional, observed_name=second_name,
        )
    quote = None
    if case_kind in {"quoted-aliases", "quoted-variants"}:
        first_statement = "Mistral just released Clipstral."
        quote = (f"Meet {second_name}, aka Clipstral: "
                 "a 1.2B-parameter open-weight model that embeds images, videos and multilingual text into one shared space.")
    saved = publish(first.post, first_statement, 0, 0, report_names=first_names, variant=first_variant, quote=quote)
    if first_variant:
        assert saved[0]["finding"]["variant"] == first_variant
        assert models.EventDossierClaim.objects.filter(
            event_dossier_source__post_id=first.post_id, scope_key__startswith="pulse-event-member-v1:",
            reported_product=provisional,
        ).exists()
    if case_kind == "category-conflict":
        assert saved[0]["finding"]["category"] is None
        assert not models.CollectionJob.objects.filter(operation="release_acquisition").exists()
        return
    if separate_variants:
        if case_kind == "variants":
            assert set(models.Product.objects.values_list("display_name", flat=True)) == set(names)
        assert len({row["dossier_id"] for row in saved}) == 2
        return

    second = models.Post.objects.create(
        tweet_id="2127426965531463794", author_handle="different_reporter", lang="en", lang_detected="en",
    )
    cycle._persist_attribution(second, ["_unattributed"], [], allow_unattributed=True)
    models.PostEnrichmentState.objects.create(post=second, translation_status="succeeded")
    second_statement = "Mistral just released Mistral Multimodal Embed, aka Clipstral, a model that embeds images, video, and multilingual text into one shared space"
    if case_kind == "product-conflict":
        models.Product.objects.create(brand_id="mistral", display_name="Clipstral")
    if case_kind == "quoted-aliases":
        second_statement = f"Mistral released {second_name} weights today."
        [later] = publish(second, second_statement, 0, 1, report_names=(second_name,))
    else:
        [later] = publish(second, second_statement, 1, 1)
    if case_kind in {"product-conflict", "prior-variant-conflict"}:
        assert models.Product.objects.filter(brand_id="mistral").count() == (
            2 if case_kind == "product-conflict" else 1
        )
        assert not models.EventDossierClaim.objects.filter(
            event_dossier_source__post_id=second.pk, scope_key__startswith="pulse-event-member-v1:",
        ).exists()
        assert later["dossier_id"] != saved[0]["dossier_id"]
        return
    product = models.Product.objects.get(brand_id="mistral")
    if case_kind == "aliases":
        from core.smart_identifier import smartidentifier

        assert smartidentifier("product", second_name).record_id == product.pk
    assert product.display_name == ("Mistral Multimodal Embed" if case_kind == "alternate-first" else "Clipstral")
    [card] = [card for card in release_page()["entries"] if card["product_key"] == str(product.product_key)]
    assert str(card["id"]) == saved[0]["dossier_id"]
    retained = models.EventDossierClaim.objects.filter(
        event_dossier_source__event_dossier_id=card["id"], scope_key__startswith="pulse-assertion-v1:",
    )
    assert {(post_id, excerpt) for post_id, excerpt in retained.values_list(
        "event_dossier_source__post_id", "source_excerpt",
    )} >= {(first.pk, first_statement), (second.pk, second_statement)}
    assert len({
        (post_id, dated) for post_id, dated in retained.values_list(
            "event_dossier_source__post_id", "event_dossier_source__post__created_at",
        ) if dated
    }) == 2

    if case_kind == "quoted-aliases":
        assert retained.filter(event_dossier_source__post_id=first.pk, source_excerpt=quote).exists()
        assert saved[0]["finding"]["alias_evidence"]["source_locator"] is None
        return
    if case_kind == "alternate-first":
        return

    third = models.Post.objects.create(
        tweet_id="999999999999999999", author_handle="later_reporter",
        lang="en", lang_detected="en",
    )
    cycle._persist_attribution(third, ["_unattributed"], [], allow_unattributed=True)
    models.PostEnrichmentState.objects.create(post=third, translation_status="succeeded")
    publisher, variant = "Mistral", None
    if case_kind == "withdrawn-evidence":
        models.Post.objects.filter(pk__in=(first.pk, second.pk)).update(text="Source corrected.")
    if case_kind == "different-publisher":
        publisher = "Other Lab"
        models.Brand.objects.create(nickname="other-lab", display_name=publisher)
    if case_kind == "different-variant":
        variant = "Preview"
    statement = f"{publisher} released {second_name} {variant or ''} weights today."
    publish(third, statement, 0, 2, report_names=(second_name,), publisher=publisher, variant=variant)
    incoming = set(models.EventDossierClaim.objects.filter(
        event_dossier_source__post_id=third.pk, scope_key__startswith="pulse-event-member-v1:",
    ).values_list("reported_product_id", flat=True))
    if case_kind != "aliases":
        assert product.pk not in incoming
        return
    assert incoming == {product.pk}
    assert models.Product.objects.count() == 1
    [later_card] = [row for row in release_page()["entries"] if row["product_key"] == str(product.product_key)]
    assert later_card["id"] == card["id"]
    assert retained.filter(
        event_dossier_source__post_id=third.pk, source_excerpt=statement,
    ).exists()


def test_classifier_supported_third_party_preserves_new_name_without_creating_brand(monkeypatch, tmp_path, settings):
    from monitor import pulse_control
    from monitor.pulse_processing import process_saved_findings

    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    pulse_control.initialize(directory=tmp_path, state='running', actor='fixture', reason='test')
    state, runner, transport = setup_cycle(monkeypatch, sentinel=True)
    statement = 'Acme Labs released Qwen4 weights today, says reporter.'
    state.post.text = statement
    state.post.save(update_fields=['text'])
    transport.document['entities'][0]['evidence'] = statement
    finding = transport.document['release_findings']['findings'][0]
    finding['assertions'][0]['source_excerpt'] = statement
    finding['issuer_evidence'] = {'relation': 'attributed_party', 'source_locator': 'post',
                                  'source_excerpt': statement, 'observed_name': 'Acme Labs'}
    runner._run_post_fetch([], run_id='third-party-new-publisher')
    state.refresh_from_db()
    assert state.classification_status == 'succeeded'
    assert read_publication_findings(state.pk)[0]['finding']['issuer_evidence']['observed_name'] == 'Acme Labs'
    outcome = process_saved_findings()
    assert outcome['processed'] == outcome['unresolved'] == 1 and outcome['failed'] == 0
    assert not models.Product.objects.exists()
    assert not models.Brand.objects.filter(display_name='Acme Labs').exists()
    assert not models.Company.objects.exists()
    assert not models.BrandAccount.objects.exists()
    assert len(transport.calls) == 2


def test_source_author_profile_can_identify_new_publisher_without_worker(monkeypatch, tmp_path, settings):
    from monitor import pulse_control
    from monitor.pulse_processing import process_saved_findings

    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    pulse_control.initialize(directory=tmp_path, state='running', actor='fixture', reason='test')
    state, runner, transport = setup_cycle(monkeypatch, sentinel=True)
    author = models.Account.objects.create(author_id='88123480', handle='acmelabs',
                                           display_name='Acme Labs', bio='We build AI models at Acme Labs.')
    statement = 'We released Qwen4 weights today.'
    state.post.author = author
    state.post.text = statement
    state.post.save(update_fields=['author', 'text'])
    transport.document['entities'][0]['evidence'] = statement
    finding = transport.document['release_findings']['findings'][0]
    finding['assertions'][0]['source_excerpt'] = statement
    finding['issuer_evidence'] = {'relation': 'source_author', 'source_locator': 'post',
                                  'source_excerpt': statement, 'observed_name': None}
    call = transport.messages_create

    def affirmative_profile(**kwargs):
        result = call(**kwargs)
        if not kwargs['model'].startswith('deepseek'):
            result['answers']['release:0:profile_publisher_supported']['noul'] = 0.9
        return result

    transport.messages_create = affirmative_profile
    runner._run_post_fetch([], run_id='source-author-new-publisher')
    state.refresh_from_db()
    assert state.classification_status == 'succeeded'
    saved = read_publication_findings(state.pk)[0]['finding']
    assert saved['issuer_evidence']['observed_name'] == 'Acme Labs'
    assert saved['publisher_profile']['display_name'] == 'Acme Labs'
    assert any('Acme Labs' in source['text'] for source in saved['publisher_profile']['sources'])
    outcome = process_saved_findings()
    assert outcome['processed'] == 1 and outcome['unresolved'] == outcome['failed'] == 0
    assert models.Product.objects.get().brand.display_name == 'Acme Labs'
    assert not models.Company.objects.exists()
    assert models.BrandAccount.objects.get(account=author, role_id='official').brand.display_name == 'Acme Labs'
    assert len(transport.calls) == 2


def test_unconfirmed_author_profile_does_not_create_publisher(monkeypatch, tmp_path, settings):
    from monitor import pulse_control
    from monitor.pulse_processing import process_saved_findings

    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    pulse_control.initialize(directory=tmp_path, state='running', actor='fixture', reason='test')
    state, runner, transport = setup_cycle(monkeypatch, sentinel=True)
    author = models.Account.objects.create(author_id='88123481', handle='reporter',
                                           display_name='Acme Reporter', bio='Reporting about AI.')
    statement = 'We released Qwen4 weights today.'
    state.post.author = author
    state.post.text = statement
    state.post.save(update_fields=['author', 'text'])
    transport.document['entities'][0]['evidence'] = statement
    finding = transport.document['release_findings']['findings'][0]
    finding['assertions'][0]['source_excerpt'] = statement
    finding['issuer_evidence'] = {'relation': 'source_author', 'source_locator': 'post',
                                  'source_excerpt': statement, 'observed_name': None}
    runner._run_post_fetch([], run_id='source-author-unclear-publisher')
    saved = read_publication_findings(state.pk)[0]['finding']
    assert saved['issuer_evidence']['observed_name'] is None
    assert 'publisher_profile' not in saved
    outcome = process_saved_findings()
    assert outcome['unresolved'] == 1
    assert not models.Product.objects.exists()
    assert not models.Brand.objects.exclude(is_sentinel=True).exists()


def test_classifier_family_name_reaches_product_and_pulse(monkeypatch, tmp_path, settings):
    from core.pulse_readers import release_page
    from monitor import pulse_control
    from monitor.pulse_processing import process_saved_findings

    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    pulse_control.initialize(directory=tmp_path, state='running', actor='fixture', reason='test')
    state, runner, transport = setup_cycle(monkeypatch)
    statement = 'Qwen released Qwen4 in the Qwen Nova family.'
    state.post.text = statement
    state.post.save(update_fields=['text'])
    transport.document['entities'][0]['evidence'] = statement
    finding = transport.document['release_findings']['findings'][0]
    finding['assertions'][0]['source_excerpt'] = statement
    finding['issuer_evidence'] = {'relation': 'attributed_party', 'source_locator': 'post',
                                  'source_excerpt': statement, 'observed_name': 'Qwen'}
    finding['family_evidence'] = {'name': 'Qwen Nova', 'source_locator': 'post', 'source_excerpt': statement}
    call = transport.messages_create

    def supported_family(**kwargs):
        result = call(**kwargs)
        if not kwargs['model'].startswith('deepseek'):
            result['answers']['release:0:publisher:qwen']['noul'] = 0.9
            result['answers']['release:0:family_supported']['noul'] = 0.9
        return result

    transport.messages_create = supported_family
    runner._run_post_fetch([], run_id='explicit-family')
    saved = read_publication_findings(state.pk)[0]['finding']
    assert saved['family_evidence']['name'] == 'Qwen Nova'
    outcome = process_saved_findings()
    assert outcome['processed'] == 1 and outcome['unresolved'] == outcome['failed'] == 0
    assert release_page()['entries'][0]['family']['name'] == 'Qwen Nova'
    assert len(transport.calls) == 2


def test_legacy_combined_publication_remains_readable_after_classifier_revision(monkeypatch):
    from core import classification_contract
    from monitor import classification_persistence
    from x_monitor import attribution, compressed_classifier

    old = classification_contract.COMPRESSED_CLASSIFIER_LEGACY_REVISIONS
    with monkeypatch.context() as legacy:
        legacy.setattr(classification_contract, 'COMPRESSED_CLASSIFIER_REVISIONS', old)
        legacy.setattr(classification_persistence, 'COMPRESSED_CLASSIFIER_REVISIONS', old)
        legacy.setattr(attribution, 'COMPRESSED_CLASSIFIER_REVISIONS', old)
        legacy.setattr(compressed_classifier, 'REVISIONS', old)
        legacy.setattr(cycle, '_TWO_ROLE_ALLOWED_REVISION_TRIPLETS',
                       cycle._TWO_ROLE_ALLOWED_REVISION_TRIPLETS | {old})
        state, runner, transport = setup_cycle(legacy)
        runner._run_post_fetch([], run_id='legacy-release-generation')
        state.refresh_from_db()
        assert state.classification_status == 'succeeded'
        assert len(transport.calls) == 2
    assert selected_release_revision(state.pk) is not None
    findings = read_publication_findings(state.pk)
    assert len(findings) == 1 and findings[0]['finding']['observed_name'] == 'Qwen4'
    assert models.ProductReleaseDetectionState.objects.filter(post_id=state.pk).exists()


def test_release_survives_unrelated_classifier_answer_failure(monkeypatch, tmp_path, settings):
    from monitor import pulse_control
    from monitor.pulse_processing import process_saved_findings

    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    pulse_control.initialize(directory=tmp_path, state='running', actor='fixture', reason='test')
    state, runner, transport = setup_cycle(monkeypatch)
    call = transport.messages_create

    def broken_unrelated_answer(**kwargs):
        result = call(**kwargs)
        if not kwargs['model'].startswith('deepseek'):
            result['answers'].pop('relevant')
        return result

    transport.messages_create = broken_unrelated_answer
    runner._run_post_fetch([], run_id='partial-release')
    state.refresh_from_db()
    assert state.classification_status == 'pending'
    assert not models.PostBrandClassificationState.objects.filter(post_id=state.pk).exists()
    partial = models.PostBrandClassificationJudgment.objects.get(post_id=state.pk, validation_state='release_only')
    assert partial.canonical_judgment == {}
    saved = read_publication_findings(state.pk)
    assert len(saved) == 1 and saved[0]['finding']['observed_name'] == 'Qwen4'
    outcome = process_saved_findings()
    assert outcome['processed'] == 1 and outcome['failed'] == 0
    assert len(transport.calls) == 2


def test_invalid_release_answer_is_not_published_as_release_only(monkeypatch):
    state, runner, transport = setup_cycle(monkeypatch)
    call = transport.messages_create

    def broken_release_answer(**kwargs):
        result = call(**kwargs)
        if not kwargs['model'].startswith('deepseek'):
            result['answers'].pop('release:0:novelty')
        return result

    transport.messages_create = broken_release_answer
    runner._run_post_fetch([], run_id='invalid-release-answer')
    state.refresh_from_db()
    assert state.classification_status == 'pending'
    assert not models.PostBrandClassificationJudgment.objects.filter(post_id=state.pk, validation_state='release_only').exists()
    assert read_publication_findings(state.pk) is None
    assert not models.EventDossier.objects.exists()


def test_later_complete_classification_supersedes_release_only(monkeypatch):
    state, runner, transport = setup_cycle(monkeypatch)
    call = transport.messages_create

    def broken_unrelated_answer(**kwargs):
        result = call(**kwargs)
        if not kwargs['model'].startswith('deepseek'):
            result['answers'].pop('relevant')
        return result

    transport.messages_create = broken_unrelated_answer
    runner._run_post_fetch([], run_id='partial-first')
    partial = selected_release_revision(state.pk)
    assert partial is not None
    models.PostEnrichmentState.objects.filter(pk=state.pk).update(classification_next_attempt_at=None)
    transport.messages_create = call
    runner._run_post_fetch([], run_id='complete-next')
    state.refresh_from_db()
    assert state.classification_status == 'succeeded'
    complete = selected_release_revision(state.pk)
    assert complete is not None and complete != partial
    assert len(read_publication_findings(state.pk)) == 1
    assert models.EventDossier.objects.count() == 1
    assert len(transport.calls) == 4


@pytest.mark.parametrize("source_change", ["same", "extended", "different-passages"])
def test_classification_retry_retains_dossiers_for_the_same_named_evidence(monkeypatch, source_change):
    state, runner, transport = setup_cycle(monkeypatch, sentinel=True)
    # Literal short and extended excerpts saved in the two staging revisions.
    first_excerpts = (
        "LlamaIndex 刚开源了一款仅 810 万参数的轻量模型 OCRia-nano-1",
        "官方顺手把配套工具 LiteParse 也一起开源了",
    )
    later_excerpts = (
        first_excerpts[0] + "，离线就能把复杂 PDF 拆得明明白白",
        first_excerpts[1] + "，不用配显卡，也不用一直联网，直接把权重下到本地笔记本里",
    )
    body = "。\n".join(later_excerpts)
    state.post.text = body
    state.post.save(update_fields=["text"])

    model, = transport.document["release_findings"]["findings"]
    tool = deepcopy(model)
    names = ("OCRia-nano-1", "LiteParse")
    for finding, name, excerpt in zip((model, tool), names, first_excerpts, strict=True):
        finding.update(observed_name=name, novelty="new_release")
        finding["assertions"][0].update(
            claim_kind="release_report", assertion_text=excerpt, source_excerpt=excerpt, access_channel=None,
        )
    model["issuer_evidence"] = {
        "relation": "attributed_party", "source_locator": "post",
        "source_excerpt": first_excerpts[0], "observed_name": "LlamaIndex",
    }
    transport.document["entities"] = [
        {"name": finding["observed_name"], "source": "post", "evidence": finding["assertions"][0]["source_excerpt"]}
        for finding in (model, tool)
    ]
    transport.document["release_findings"]["findings"] = [model, tool]
    call = transport.messages_create
    partial = True

    def respond(**kwargs):
        response = call(**kwargs)
        if not kwargs["model"].startswith("deepseek") and partial:
            response["answers"].pop("relevant")
        return response

    monkeypatch.setattr(transport, "messages_create", respond)
    runner._run_post_fetch([], run_id="ocria-release-only")
    before = {row["finding"]["observed_name"]: row for row in read_publication_findings(state.pk)}
    first_revision = selected_release_revision(state.pk)
    assert set(before) == set(names)

    partial = False
    different = source_change == "different-passages"
    if different:
        later_excerpts = (
            "SeparateLab released OCRia-nano-1 to experimental users.",
            "LiteParse appeared independently at a demo.",
        )
        body = " ".join(later_excerpts)
        model["issuer_evidence"].update(source_excerpt=later_excerpts[0], observed_name="SeparateLab")
    if source_change != "same":
        models.Post.objects.filter(pk=state.pk).update(text=body + " A report about document software.")
    for index, (finding, excerpt) in enumerate(zip((model, tool), later_excerpts, strict=True)):
        finding["assertions"][0].update(claim_kind="announcement", source_excerpt=excerpt)
        transport.document["entities"][index]["evidence"] = excerpt
    models.PostEnrichmentState.objects.filter(pk=state.pk).update(classification_next_attempt_at=None)
    runner._run_post_fetch([], run_id="ocria-feed-retry")
    state.refresh_from_db()
    assert state.classification_status == "succeeded"
    latest_revision = selected_release_revision(state.pk)
    assert latest_revision["revision_id"] != first_revision["revision_id"]
    assert (latest_revision["content_fingerprint"] != first_revision["content_fingerprint"]) is (source_change != "same")
    after = {row["finding"]["observed_name"]: row for row in read_publication_findings(state.pk)}
    assert set(after) == set(names)
    for name in names:
        assert after[name]["archive_id"] != before[name]["archive_id"]
        assert after[name]["finding"]["finding_key"] != before[name]["finding"]["finding_key"]
        assert (after[name]["dossier_id"] != before[name]["dossier_id"]) is different
    assert models.EventDossierSource.objects.filter(post_id=state.pk).count() == (4 if different else 2)
    assert models.EventDossierClaim.objects.filter(
        event_dossier_source__post_id=state.pk, scope_key__startswith="pulse-finding-v1:",
    ).count() == 4
    assert not models.Product.objects.exists()


@pytest.mark.parametrize("older_writer", [False, True], ids=["current", "before-repository-handoff"])
def test_release_only_replay_is_idempotent_and_cannot_change_same_generation(monkeypatch, older_writer):
    state, runner, transport = setup_cycle(monkeypatch)
    state.post.text += " https://huggingface.co/Qwen/Qwen4"
    state.post.save(update_fields=["text"])
    call = transport.messages_create

    def broken_unrelated_answer(**kwargs):
        result = call(**kwargs)
        if not kwargs['model'].startswith('deepseek'):
            result['answers'].pop('relevant')
        return result

    transport.messages_create = broken_unrelated_answer
    captured = []
    publish = cycle._publish_stage1_classification

    def capture(**kwargs):
        captured.append({key: deepcopy(value) if key != 'cfg' else value for key, value in kwargs.items()})
        return publish(**kwargs)

    monkeypatch.setattr(cycle, '_publish_stage1_classification', capture)
    with monkeypatch.context() as initial:
        if older_writer:
            initial.setattr("core.classified_product_releases._record_repository_handoff", lambda post, findings: None)
        runner._run_post_fetch([], run_id='partial-replay')
    before = read_publication_findings(state.pk)
    assert len(before) == 1 and len(captured) == 1
    if older_writer:
        from core.product_release_acquisition import _source_bound_hf_repo

        assert before[0]["finding"]["candidate_repo_id"] is None
        anchor = models.EventDossierClaim.objects.get(pk=before[0]["anchor_claim_id"])
        assert _source_bound_hf_repo(anchor) == "Qwen/Qwen4"
    claim_count = models.EventDossierClaim.objects.count()
    models.PostEnrichmentState.objects.filter(pk=state.pk).update(
        claim_run_id='partial-replay', claim_expires_at=timezone.now() + timedelta(minutes=5),
    )
    cycle._publish_stage1_classification(**captured[0])
    assert read_publication_findings(state.pk) == before
    assert models.EventDossierClaim.objects.count() == claim_count
    changed = deepcopy(captured[0])
    changed['result']['release_findings'] = list(changed['result']['release_findings'])
    changed['result']['release_findings'][0]['novelty'] = 'historical_release'
    with pytest.raises(ValueError, match='classification_release_only_generation_conflict'):
        cycle._publish_stage1_classification(**changed)
    assert read_publication_findings(state.pk) == before


@pytest.mark.parametrize("conflicting_owner", [False, True], ids=["one-owner", "two-owners"])
def test_classifier_publication_queues_single_exact_hf_link_without_provider_calls(
    monkeypatch, settings, conflicting_owner,
):
    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = False
    models.DataSource.objects.get_or_create(pk='hf', defaults={'name':'Hugging Face', 'source_type':'model_adoption'})
    state, runner, transport = setup_cycle(monkeypatch)
    state.post.text += ' https://huggingface.co/Qwen/Qwen4'
    if conflicting_owner:
        state.post.text += ' https://huggingface.co/Elsewhere/Qwen4'
    state.post.save(update_fields=['text'])
    runner._run_post_fetch([], run_id='classifier-hf-handoff')
    row, = read_publication_findings(state.post_id)
    finding = row['finding']
    if conflicting_owner:
        assert finding['candidate_repo_id'] is None
        assert finding['repository_stop_reason'] == 'no_unique_repository_for_finding'
        assert not models.CollectionJob.objects.filter(targets__target_role='exact_model').exists()
        return
    assert finding['candidate_repo_id'] == 'Qwen/Qwen4'
    assert 'repository_stop_reason' not in finding
    job = models.CollectionJob.objects.get(targets__target_role='exact_model')
    assert job.targets.get().native_identifier == 'Qwen/Qwen4'
    assert job.dossier_claim_links.count() == 2
    lead = job.dossier_claim_links.get(claim__scope_key__startswith='pulse-hf-source-link-v1:').claim
    from core.collection_capture import read_document
    models.Post.objects.filter(pk=state.post_id).update(text='changed after capture', entities={})
    assert 'https://huggingface.co/Qwen/Qwen4' in read_document(lead.source_archive)['matched_urls']
    assert not models.CollectionRequest.objects.exists()
    assert len(transport.calls) == 2  # Both responses are local fixtures.


def test_pulse_backfill_reuses_a_saved_empty_decision(monkeypatch):
    from monitor.management.commands.backfill_pulse_candidates import saved_result

    state, runner, transport = setup_cycle(monkeypatch, empty=True)
    assert saved_result(state.post_id) == ("missing", ())
    runner._process_enrichment_claim_batch([], run_id="pulse-history-test",
        post_ids={state.post_id}, pulse_backfill=True)
    assert saved_result(state.post_id) == ("selected", ())
    assert len(transport.calls) == 2


def test_invalid_release_finding_publishes_feed_and_keeps_release_unresolved(monkeypatch):
    state, runner, transport = setup_cycle(monkeypatch)
    transport.document["release_findings"] = {"schema": "invalid", "findings": []}
    runner._run_post_fetch([], run_id="partial-feed")
    state.refresh_from_db()
    assert state.classification_status == "pending"
    assert len(transport.calls) == 2
    assert models.PostBrandClassificationState.objects.filter(post_id=state.pk).exists()
    assert selected_release_revision(state.pk) is None
    assert read_publication_findings(state.pk) is None
    assert not models.EventDossier.objects.exists()
    from monitor.views import _enrich_posts_with_classifications

    rows = _enrich_posts_with_classifications(models.Post.objects.filter(pk=state.pk))
    assert rows[0]["classifications_by_brand"]["qwen"]["classification_status"] == "classified"
    assert rows[0]["classifications_by_brand"]["qwen"]["post_types"]
    assert rows[0]["enrichment_stages"]["classification"][0] == "succeeded"
    final = models.PostBrandClassificationState.objects.get(post_id=state.pk).selected_final_judgment
    final.changes_json.pop('feed_axes_complete')
    final.save(update_fields=['changes_json'])
    rows = _enrich_posts_with_classifications(models.Post.objects.filter(pk=state.pk))
    assert rows[0]["enrichment_stages"]["classification"][0] == "succeeded"


def test_fast_classification_is_saved_before_slow_sibling_finishes(monkeypatch):
    import threading
    import time
    from django.db import close_old_connections
    from x_monitor import compressed_classifier

    state, runner, _ = setup_cycle(monkeypatch)
    other = models.Post.objects.create(
        tweet_id="slow-sibling", text=state.post.text, lang="en", lang_detected="en",
    )
    models.PostBrand.objects.create(post=other, brand_id="qwen")
    models.PostEnrichmentState.objects.create(post=other, translation_status="succeeded")
    release = threading.Event()
    slow_started = threading.Event()
    original = compressed_classifier._run_prepared_case

    def delayed(sample, request, call, *, release_channels):
        if sample["case_id"] == "slow-sibling":
            slow_started.set()
            assert release.wait(10)
        return original(sample, request, call, release_channels=release_channels)

    monkeypatch.setattr(compressed_classifier, "_run_prepared_case", delayed)
    errors = []

    def run():
        close_old_connections()
        try:
            runner._run_post_fetch([], run_id="streaming-test")
        except Exception as exc:
            errors.append(exc)
        finally:
            close_old_connections()

    thread = threading.Thread(target=run)
    thread.start()
    try:
        assert slow_started.wait(10)
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if models.PostBrandClassificationState.objects.filter(post_id=state.pk).exists():
                break
            time.sleep(.05)
        assert models.PostBrandClassificationState.objects.filter(post_id=state.pk).exists()
        assert not models.PostBrandClassificationState.objects.filter(post_id=other.pk).exists()
    finally:
        release.set()
        thread.join(timeout=15)
    assert not thread.is_alive()
    assert not errors
    assert models.PostBrandClassificationState.objects.filter(post_id=other.pk).exists()


@pytest.mark.parametrize("ambiguous", [False, True])
def test_repository_namesake_stays_pending_without_publisher_evidence(monkeypatch, ambiguous):
    from core.product_identity import resolve_saved_release_finding

    state, runner, _ = setup_cycle(monkeypatch)
    product = models.Product.objects.create(
        display_name="Qwen4", brand_id="qwen", repo_id="Qwen/Qwen4", hf_type="model",
    )
    if ambiguous:
        other = models.Brand.objects.create(nickname="other")
        models.Product.objects.create(
            display_name="Qwen4", brand=other, repo_id="other/Qwen4", hf_type="model",
        )
    runner._run_post_fetch([], run_id="hf-exact-identity")
    rows = read_publication_findings(state.pk)
    assert rows and len(rows) == 1
    assert not rows[0]["finding"].get("issuer_evidence")
    outcome = resolve_saved_release_finding(claim_id=rows[0]["anchor_claim_id"])
    assert outcome["status"] == "unresolved"
    assert outcome["product_id"] is None
    assert not models.EventDossierClaim.objects.filter(
        event_dossier_source__post_id=state.pk, reported_product_id=product.pk,
    ).exists()


@pytest.mark.parametrize("legacy_release_prompt", [False, True])
def test_unresolved_release_retry_preserves_previous_selected_release(monkeypatch, legacy_release_prompt):
    state, runner, transport = setup_cycle(monkeypatch)
    with monkeypatch.context() as first_run:
        if legacy_release_prompt:
            first_run.setattr("x_monitor.compressed_classifier.RELEASE_PROMPT_REVISION", None)
        runner._run_post_fetch([], run_id="first-complete")
    previous = selected_release_revision(state.pk)
    before = read_publication_findings(state.pk)
    assert previous and before
    models.PostEnrichmentState.objects.filter(pk=state.pk).update(
        classification_status="pending", classification_next_attempt_at=None,
    )
    transport.document["release_findings"] = {"schema": "invalid", "findings": []}
    runner._run_post_fetch([], run_id="incomplete-retry")
    assert selected_release_revision(state.pk) == previous
    assert read_publication_findings(state.pk) == before


def test_release_only_retry_uses_the_new_prompt_without_changing_the_old_evidence(monkeypatch):
    state, runner, transport = setup_cycle(monkeypatch)
    original = transport.messages_create

    def incomplete_feed(**kwargs):
        result = original(**kwargs)
        if not kwargs["model"].startswith("deepseek"):
            result["answers"].pop("relevant")
        return result

    transport.messages_create = incomplete_feed
    finding, = transport.document["release_findings"]["findings"]
    finding["observed_name"] = None
    with monkeypatch.context() as first_run:
        first_run.setattr("x_monitor.compressed_classifier.RELEASE_PROMPT_REVISION", None)
        runner._run_post_fetch([], run_id="before-release-prompt-change")
    previous, = read_publication_findings(state.pk)
    assert previous["finding"]["observed_name"] is None
    old_revision = selected_release_revision(state.pk)

    models.PostEnrichmentState.objects.filter(pk=state.pk).update(classification_next_attempt_at=None)
    finding["observed_name"] = "Qwen4"
    runner._run_post_fetch([], run_id="after-release-prompt-change")
    current, = read_publication_findings(state.pk)
    assert current["finding"]["observed_name"] == "Qwen4"
    assert selected_release_revision(state.pk)["content_fingerprint"] != old_revision["content_fingerprint"]
    assert current["anchor_claim_id"] != previous["anchor_claim_id"]
    assert models.EventDossierClaim.objects.filter(pk=previous["anchor_claim_id"], source_archive_id=previous["archive_id"]).exists()


def test_feed_only_retry_preserves_prior_release_only(monkeypatch):
    state, runner, transport = setup_cycle(monkeypatch)
    original = transport.messages_create

    def missing_feed_answer(**kwargs):
        result = original(**kwargs)
        if not kwargs['model'].startswith('deepseek'):
            result['answers'].pop('relevant')
        return result

    transport.messages_create = missing_feed_answer
    runner._run_post_fetch([], run_id='release-only-first')
    previous = selected_release_revision(state.pk)
    assert previous and read_publication_findings(state.pk)
    models.PostEnrichmentState.objects.filter(pk=state.pk).update(classification_next_attempt_at=None)
    transport.messages_create = original
    transport.document['release_findings'] = {'schema': 'invalid', 'findings': []}
    runner._run_post_fetch([], run_id='feed-only-next')
    assert models.PostBrandClassificationState.objects.filter(post_id=state.pk).exists()
    assert selected_release_revision(state.pk) == previous
    assert read_publication_findings(state.pk)


def test_missing_release_answer_still_publishes_feed(monkeypatch):
    state, runner, transport = setup_cycle(monkeypatch)
    original = transport.messages_create

    def missing_release_answer(**kwargs):
        result = original(**kwargs)
        if not kwargs['model'].startswith('deepseek'):
            result['answers'].pop('release:0:novelty')
        return result

    transport.messages_create = missing_release_answer
    runner._run_post_fetch([], run_id='missing-release-answer')
    state.refresh_from_db()
    assert state.classification_status == 'pending'
    assert models.PostBrandClassificationState.objects.filter(post_id=state.pk).exists()
    assert selected_release_revision(state.pk) is None


def test_hf_name_match_does_not_override_named_publisher(monkeypatch):
    from core.product_identity import resolve_saved_release_finding

    state, runner, transport = setup_cycle(monkeypatch)
    product = models.Product.objects.create(display_name='Qwen4', brand_id='qwen', repo_id='Qwen/Qwen4', hf_type='model')
    statement = 'OtherCorp released Qwen4 weights today.'
    state.post.text = statement
    state.post.save(update_fields=['text'])
    transport.document['entities'][0]['evidence'] = statement
    finding = transport.document['release_findings']['findings'][0]
    finding['assertions'][0]['source_excerpt'] = statement
    finding['issuer_evidence'] = {'relation': 'attributed_party', 'source_locator': 'post',
                                  'source_excerpt': statement, 'observed_name': 'OtherCorp'}
    runner._run_post_fetch([], run_id='different-publisher')
    row = read_publication_findings(state.pk)[0]
    assert row['finding']['issuer_evidence']['observed_name'] == 'OtherCorp'
    outcome = resolve_saved_release_finding(claim_id=row['anchor_claim_id'])
    assert outcome.get('product_id') != product.pk


def test_hf_name_match_does_not_override_nonmodel_category(monkeypatch):
    from core.product_identity import resolve_saved_release_finding

    state, runner, transport = setup_cycle(monkeypatch)
    models.Product.objects.create(display_name='Qwen4', brand_id='qwen', repo_id='Qwen/Qwen4', hf_type='model')
    original = transport.messages_create

    def app_category(**kwargs):
        result = original(**kwargs)
        if not kwargs['model'].startswith('deepseek'):
            result['answers']['release:0:category'] = answers(
                json.loads(kwargs['messages'][0]['content']),
                choices={'release:0:category': 'other'},
            )['answers']['release:0:category']
        return result

    transport.messages_create = app_category
    runner._run_post_fetch([], run_id='nonmodel-category')
    row = read_publication_findings(state.pk)[0]
    assert row['finding']['category'] == 'other'
    assert resolve_saved_release_finding(claim_id=row['anchor_claim_id'])['status'] == 'unresolved'


def test_hf_name_match_preserves_conflicting_prior_identity(monkeypatch):
    from core.event_dossiers import add_claim
    from core.product_identity import resolve_saved_release_finding

    state, runner, _ = setup_cycle(monkeypatch)
    models.Product.objects.create(display_name='Qwen4', brand_id='qwen', repo_id='Qwen/Qwen4', hf_type='model')
    previous = models.Product.objects.create(display_name='Earlier model', brand_id='qwen')
    runner._run_post_fetch([], run_id='prior-identity-conflict')
    row = read_publication_findings(state.pk)[0]
    anchor = models.EventDossierClaim.objects.get(pk=row['anchor_claim_id'])
    add_claim(
        anchor.event_dossier_source_id, claim_kind='release_context',
        scope_key='pulse-self-identity-v1:' + row['finding']['finding_key'],
        assertion_text='Previously selected product', source_excerpt=anchor.source_excerpt,
        source_locator=anchor.source_locator, extraction_version='pulse-product-identity-v1',
        source_archive_id=anchor.source_archive_id, reported_brand_id='qwen', reported_product_id=previous.pk,
    )
    outcome = resolve_saved_release_finding(claim_id=anchor.pk)
    assert outcome['status'] == 'unresolved'
    assert models.EventDossierClaim.objects.filter(
        event_dossier_source=anchor.event_dossier_source,
        scope_key='pulse-self-identity-v1:' + row['finding']['finding_key'],
    ).count() == 1


def test_unresolved_promotion_saves_sentiment_without_changing_existing_promotion(monkeypatch, client):
    state, runner, transport = setup_cycle(monkeypatch)
    prior = models.PostUntrackedBrandPromotion.objects.create(
        post=state.post, promotion_keys=['general'], evidence={'source': 'previous'},
        contract_version='previous', taxonomy_version='previous', prompt_version='previous',
        model='previous', provider_role='previous',
    )
    original = transport.messages_create

    def uncertain_promotion(**kwargs):
        result = original(**kwargs)
        if not kwargs['model'].startswith('deepseek'):
            result['answers']['binding:missing_subject']['noul'] = 0.9
        return result

    transport.messages_create = uncertain_promotion
    runner._run_post_fetch([], run_id='uncertain-promotion')
    state.refresh_from_db()
    assert state.classification_status == 'pending'
    selected = models.PostBrandClassificationState.objects.get(post_id=state.pk, brand_id='qwen')
    assert selected.sentiment_id == 'neutral'
    assert models.PostBrandSignal.objects.filter(post_id=state.pk, post_type_id='releases_updates').exists()
    prior.refresh_from_db()
    assert prior.promotion_keys == ['general'] and prior.evidence == {'source': 'previous'}
    assert read_publication_findings(state.pk)
    from monitor.views import _enrich_posts_with_classifications

    row = _enrich_posts_with_classifications(models.Post.objects.filter(pk=state.pk))[0]
    assert row['classifications_by_brand']['qwen']['sentiments'] == ['neutral']
    assert row['enrichment_stages']['classification'][0] == 'succeeded'
    response = client.post('/api/v2/post-synthesis-demands/', data=json.dumps({
        'post_ids': [state.pk], 'poll_only': True, 'locale': 'en',
    }), content_type='application/json', secure=True)
    assert response.status_code == 200
    assert not any('analysis pending' in badge['message'].lower()
                   for badge in response.json()['results'][0]['processing_badges'])
    other = models.Brand.objects.create(nickname='unclassified-brand')
    models.PostBrand.objects.create(post=state.post, brand=other)
    row = _enrich_posts_with_classifications(models.Post.objects.filter(pk=state.pk))[0]
    assert row['enrichment_stages']['classification'][0] == 'pending'


def test_unresolved_combined_release_is_owned_by_pulse_during_targeted_replay(monkeypatch):
    from core.targeted_extraction import run_targeted_extractions
    state, runner, transport = setup_cycle(monkeypatch)
    transport.document["release_findings"]["schema"] = "invalid"
    runner.cfg.targeted_extraction.enabled = True
    calls = []
    runner._targeted_extraction_calls = {"model_release_extraction": lambda *args: calls.append(args)}
    runner._run_post_fetch([], run_id="partial-release-with-targeted")
    state.refresh_from_db()
    assert state.classification_status == "pending"
    assert selected_release_revision(state.pk) is None
    run_targeted_extractions(post=state.post, post_types={"releases_updates"},
        config=runner.cfg.targeted_extraction, calls=runner._targeted_extraction_calls, max_calls=1)
    assert len(transport.calls) == 2
    assert calls == []


def test_continuous_worker_completes_targeted_and_requested_translation_after_pair(monkeypatch, settings):
    from monitor.enrichment_worker import process_enrichment_batch
    from tests.test_literal_translation_plaintext import PlaintextClient, TextResponse
    from x_monitor import reattribute
    from x_monitor.provider_telemetry import ProviderResponse

    settings.X_MONITOR_LLM_PAUSE_SECONDS = 0
    state, runner, transport = setup_cycle(monkeypatch, empty=True)
    state.post.text += " Join the live Qwen workshop."
    state.post.save(update_fields=["text"])
    state.translation_status = "pending"
    state.translation_requested = True
    state.save(update_fields=("translation_requested", "translation_status"))
    runner.cfg.harvest.enrichment.max_calls_per_batch = 6
    runner.cfg.harvest.enrichment.classifier_reserved_calls = 2
    runner.cfg.targeted_extraction.enabled = True
    runner.cfg.llm.literal_translation_v2_enabled = True
    runner.cfg.llm.translator_model = "google/gemma-4-31B-it-turbo"
    translator = PlaintextClient([TextResponse("今天可以使用通义千问四代权重。"), TextResponse("今日からモデルの重みを利用できます。")])
    runner._post_fetch_clients["translation"] = translator
    dispatch = transport.messages_create

    def classify(**kwargs):
        response = dispatch(**kwargs)
        if "answers" in response:
            response["answers"]["type:events"]["noul"] = 0.9
        return response

    monkeypatch.setattr(transport, "messages_create", classify)
    class TargetedProvider:
        def messages_create(self, **kwargs):
            return ProviderResponse({"records": [{
                "brand_id": "qwen", "organization_name": "Qwen", "title": "Live Qwen workshop",
                "attendance_mode": "online_live", "start_value": None, "start_precision": "unknown",
                "end_value": None, "end_precision": "unknown", "source_status": "scheduled",
            }]})

    monkeypatch.setattr(reattribute, "build_relevancy_client_from_env", lambda *a, **kw: TargetedProvider())
    result = process_enrichment_batch(runner, [], scope="continuous", run_id="release-unused", fair_queue=True)
    state.refresh_from_db()
    assert state.translation_status == state.classification_status == "succeeded"
    assert result["n_targeted_extraction_calls"] == 1
    assert models.TargetedExtractionState.objects.get(post=state.post).status == "succeeded"
    assert models.EventEvidence.objects.get(source_post=state.post).event.title == "Live Qwen workshop"
    assert len(transport.calls) == len(translator.calls) == 2
    assert result["reserved_dispatches"] == result["provider_requests"] == 5


def test_cycle_publishes_sibling_when_release_brand_identity_is_disputed(monkeypatch):
    state, runner, transport = setup_cycle(monkeypatch)
    deepseek = models.Brand.objects.create(nickname="deepseek", display_name="DeepSeek")
    models.PostBrand.objects.create(post=state.post, brand=deepseek)
    catalog = [
        {"brand_id": "qwen", "aliases": ["Qwen"], "products": [], "accounts": []},
        {"brand_id": "deepseek", "aliases": ["DeepSeek"], "products": [], "accounts": []},
    ]
    monkeypatch.setattr(cycle, "_classification_tracked_brand_catalog", lambda: catalog)
    original = transport.messages_create

    def disputed(**kwargs):
        response = original(**kwargs)
        if kwargs["model"].startswith("deepseek"):
            return response
        request = json.loads(kwargs["messages"][0]["content"])
        brands = request["state"]["target_brands"]
        qwen = brands.index("qwen")
        sibling = brands.index("deepseek")
        for key in (
            f"b{qwen}:identity_namesake_only",
            f"b{sibling}:relevant",
            f"b{sibling}:type:hands_on_usage",
            f"b{sibling}:negative",
            f"b{sibling}:product:bug",
            "release:0:concerns:qwen",
        ):
            response["answers"][key]["noul"] = 0.9
        return response

    transport.messages_create = disputed
    runner._run_post_fetch([], run_id="disputed-brand")
    state.refresh_from_db()
    assert state.classification_status == "succeeded"
    selected = models.PostBrandClassificationState.objects.get(post=state.post, brand=deepseek)
    assert selected.sentiment_id == "negative"
    assert models.PostBrandSignal.objects.filter(
        post=state.post, brand=deepseek, post_type_id="hands_on_usage", sentiment_id="negative",
    ).exists()
    assert models.PostBrandProductLabel.objects.filter(post=state.post, brand=deepseek, product_label_id="bug").exists()
    assert models.PostBrandClassificationState.objects.get(post=state.post, brand_id="qwen").outcome == "context_missing"
    assert read_publication_findings(state.pk)[0]["finding"]["brand_id"] is None
    assert not models.PostBrandClassificationJudgment.objects.filter(post=state.post, validation_state="release_only").exists()


def test_promotion_retry_preserves_completed_feed_when_later_vote_loses_context(monkeypatch):
    state, runner, transport = setup_cycle(monkeypatch)
    original = transport.messages_create
    retry = False

    def responses(**kwargs):
        result = original(**kwargs)
        if not kwargs['model'].startswith('deepseek'):
            result['answers']['binding:missing_subject']['noul'] = 0.9
            if retry:
                result['answers']['identity_namesake_only']['noul'] = 0.9
                result['answers']['relevant']['noul'] = 0.1
        return result

    transport.messages_create = responses
    runner._run_post_fetch([], run_id='promotion-first')
    first = models.PostBrandClassificationState.objects.get(post=state.post, brand_id='qwen')
    assert first.outcome == 'classified'
    selected_id = first.selected_final_judgment_id
    before = list(models.PostBrandSignal.objects.filter(post=state.post).values_list('post_type_id', 'sentiment_id'))
    release = read_publication_findings(state.pk)
    models.PostEnrichmentState.objects.filter(pk=state.pk).update(classification_next_attempt_at=None)
    retry = True
    runner._run_post_fetch([], run_id='promotion-retry')
    first.refresh_from_db()
    assert first.outcome == 'classified'
    assert first.selected_final_judgment_id == selected_id
    assert list(models.PostBrandSignal.objects.filter(post=state.post).values_list('post_type_id', 'sentiment_id')) == before
    assert read_publication_findings(state.pk) == release


def test_completed_promotion_retry_keeps_prior_feed_and_records_reason(monkeypatch):
    from core.pulse_readers import release_page

    state, runner, transport = setup_cycle(monkeypatch)
    original = transport.messages_create
    retry = False

    def responses(**kwargs):
        result = original(**kwargs)
        if not kwargs['model'].startswith('deepseek'):
            result['answers']['binding:missing_subject']['noul'] = 0.1 if retry else 0.9
            if retry:
                result['answers']['identity_namesake_only']['noul'] = 0.9
                result['answers']['relevant']['noul'] = 0.1
        return result

    transport.messages_create = responses
    runner._run_post_fetch([], run_id='promotion-unresolved')
    first = models.PostBrandClassificationState.objects.get(post=state.post, brand_id='qwen')
    selected_id = first.selected_final_judgment_id
    original_signals = list(models.PostBrandSignal.objects.filter(post=state.post).values_list('post_type_id', 'sentiment_id'))
    original_release = read_publication_findings(state.pk)
    [card] = release_page()['entries']
    assert card['name'] == original_release[0]['finding']['observed_name']
    models.PostEnrichmentState.objects.filter(pk=state.pk).update(classification_next_attempt_at=None)
    # The retry can produce a different release answer while filling promotion.
    transport.document['release_findings']['findings'] = []
    retry = True
    runner._run_post_fetch([], run_id='promotion-resolved')
    first.refresh_from_db()
    state.refresh_from_db()
    assert state.classification_status == 'succeeded'
    assert first.selected_final_judgment_id == selected_id
    assert list(models.PostBrandSignal.objects.filter(post=state.post).values_list('post_type_id', 'sentiment_id')) == original_signals
    assert read_publication_findings(state.pk) == original_release
    [after] = release_page()['entries']
    assert (after['id'], after['name']) == (card['id'], card['name'])
    assert models.PostBrandClassificationJudgment.objects.filter(
        post=state.post, stage='final', changes_json__promotion_retry_reason='fill_unresolved_promotion',
        changes_json__release_output__finding_keys=[],
    ).exists()


def test_promotion_retry_reassesses_when_source_text_materially_changes(monkeypatch):
    state, runner, transport = setup_cycle(monkeypatch)
    original = transport.messages_create
    retry = False

    def responses(**kwargs):
        result = original(**kwargs)
        if not kwargs['model'].startswith('deepseek'):
            result['answers']['binding:missing_subject']['noul'] = 0.9
            if retry:
                result['answers']['identity_namesake_only']['noul'] = 0.9
                result['answers']['relevant']['noul'] = 0.1
        return result

    transport.messages_create = responses
    runner._run_post_fetch([], run_id='material-first')
    first = models.PostBrandClassificationState.objects.get(post=state.post, brand_id='qwen')
    assert first.outcome == 'classified'
    selected_id = first.selected_final_judgment_id
    state.post.text += ' The quoted context has changed.'
    state.post.save(update_fields=['text'])
    models.PostEnrichmentState.objects.filter(pk=state.pk).update(classification_next_attempt_at=None)
    retry = True
    runner._run_post_fetch([], run_id='material-retry')
    first.refresh_from_db()
    assert first.selected_final_judgment_id != selected_id
    assert first.outcome == 'context_missing'
    assert first.selected_final_judgment.changes_json['feed_replacement_reason'] == 'feed_material_source_changed'


def test_ambiguous_legacy_promotion_retry_keeps_feed_and_fills_release(monkeypatch):
    state, runner, transport = setup_cycle(monkeypatch)
    original = transport.messages_create
    document = deepcopy(transport.document)
    transport.document['release_findings'] = {'schema': 'invalid', 'findings': []}
    retry = False

    def responses(**kwargs):
        result = original(**kwargs)
        if not kwargs['model'].startswith('deepseek'):
            result['answers']['binding:missing_subject']['noul'] = 0.1 if retry else 0.9
            if retry:
                result['answers']['identity_namesake_only']['noul'] = 0.9
                result['answers']['relevant']['noul'] = 0.1
        return result

    transport.messages_create = responses
    runner._run_post_fetch([], run_id='ambiguous-first')
    first = models.PostBrandClassificationState.objects.get(post=state.post, brand_id='qwen')
    selected_id = first.selected_final_judgment_id
    assert first.outcome == 'classified'
    assert read_publication_findings(state.pk) is None
    models.PostEnrichmentState.objects.filter(pk=state.pk).update(classification_next_attempt_at=None)
    transport.document = document
    retry = True
    runner._run_post_fetch([], run_id='ambiguous-retry')
    first.refresh_from_db()
    state.refresh_from_db()
    assert state.classification_status == 'succeeded'
    assert first.selected_final_judgment_id == selected_id
    assert first.outcome == 'classified'
    assert read_publication_findings(state.pk)[0]['finding']['observed_name'] == 'Qwen4'
    assert models.PostBrandClassificationJudgment.objects.filter(
        post=state.post, stage='final', changes_json__promotion_retry_reason='fill_unresolved_promotion',
    ).exists()


def test_promotion_retry_keeps_completed_brand_while_other_brand_improves(monkeypatch):
    state, runner, transport = setup_cycle(monkeypatch)
    deepseek = models.Brand.objects.create(nickname='deepseek', display_name='DeepSeek')
    models.PostBrand.objects.create(post=state.post, brand=deepseek)
    catalog = [
        {'brand_id': 'qwen', 'aliases': ['Qwen'], 'products': [], 'accounts': []},
        {'brand_id': 'deepseek', 'aliases': ['DeepSeek'], 'products': [], 'accounts': []},
    ]
    monkeypatch.setattr(cycle, '_classification_tracked_brand_catalog', lambda: catalog)
    original = transport.messages_create
    retry = False

    def responses(**kwargs):
        result = original(**kwargs)
        if not kwargs['model'].startswith('deepseek'):
            request = json.loads(kwargs['messages'][0]['content'])
            brands = request['state']['target_brands']
            qwen, other = brands.index('qwen'), brands.index('deepseek')
            result['answers']['binding:missing_subject']['noul'] = 0.9
            result['answers'][f'b{qwen}:relevant']['noul'] = 0.9
            result['answers'][f'b{other}:relevant']['noul'] = 0.9
            result['answers'][f'b{qwen if retry else other}:identity_namesake_only']['noul'] = 0.9
            result['answers'][f'b{qwen if retry else other}:relevant']['noul'] = 0.1
        return result

    transport.messages_create = responses
    runner._run_post_fetch([], run_id='mixed-first')
    qwen = models.PostBrandClassificationState.objects.get(post=state.post, brand_id='qwen')
    other = models.PostBrandClassificationState.objects.get(post=state.post, brand=deepseek)
    assert qwen.outcome == 'classified' and other.outcome == 'context_missing'
    selected_id = qwen.selected_final_judgment_id
    release_fingerprint = selected_release_revision(state.pk)['content_fingerprint']
    catalog[0]['aliases'].append('Additional Qwen alias')
    models.PostEnrichmentState.objects.filter(pk=state.pk).update(classification_next_attempt_at=None)
    retry = True
    runner._run_post_fetch([], run_id='mixed-retry')
    qwen.refresh_from_db()
    other.refresh_from_db()
    assert qwen.outcome == 'classified' and qwen.selected_final_judgment_id == selected_id
    assert other.outcome == 'classified'
    assert other.selected_final_judgment.changes_json['feed_replacement_reason'] == 'unresolved_feed_improved'
    assert read_publication_findings(state.pk)
    assert selected_release_revision(state.pk)['content_fingerprint'] == release_fingerprint


def test_promotion_retry_does_not_reclassify_completed_feed_from_identity_vote(monkeypatch):
    state, runner, transport = setup_cycle(monkeypatch)
    original = transport.messages_create
    retry = False

    def responses(**kwargs):
        result = original(**kwargs)
        if not kwargs['model'].startswith('deepseek'):
            result['answers']['binding:missing_subject']['noul'] = 0.9
            if retry:
                result['answers']['identity_namesake_only']['noul'] = 0.9
                result['answers']['relevant']['noul'] = 0.1
        return result

    transport.messages_create = responses
    runner._run_post_fetch([], run_id='identity-first')
    prior = models.PostBrandClassificationState.objects.get(post=state.post, brand_id='qwen')
    assert prior.outcome == 'classified'
    selected_id = prior.selected_final_judgment_id
    models.PostEnrichmentState.objects.filter(pk=state.pk).update(classification_next_attempt_at=None)
    retry = True
    runner._run_post_fetch([], run_id='identity-exclusion')
    prior.refresh_from_db()
    assert prior.outcome == 'classified'
    assert prior.selected_final_judgment_id == selected_id


def test_promotion_retry_preserves_legacy_completed_feed_without_partial_marker(monkeypatch):
    state, runner, transport = setup_cycle(monkeypatch)
    original = transport.messages_create
    retry = False

    def responses(**kwargs):
        result = original(**kwargs)
        if not kwargs['model'].startswith('deepseek'):
            result['answers']['binding:missing_subject']['noul'] = 0.9
            if retry:
                result['answers']['identity_namesake_only']['noul'] = 0.9
                result['answers']['relevant']['noul'] = 0.1
        return result

    transport.messages_create = responses
    runner._run_post_fetch([], run_id='legacy-promotion-first')
    selected = models.PostBrandClassificationState.objects.get(post=state.post, brand_id='qwen')
    final = selected.selected_final_judgment
    selected_id = final.pk
    final.changes_json.pop('feed_axes_complete')
    final.changes_json.pop('feed_input_fingerprint')
    final.save(update_fields=['changes_json'])
    models.PostEnrichmentState.objects.filter(pk=state.pk).update(classification_next_attempt_at=None)
    retry = True
    runner._run_post_fetch([], run_id='legacy-promotion-retry')
    selected.refresh_from_db()
    assert selected.outcome == 'classified'
    assert selected.selected_final_judgment_id == selected_id


def test_promotion_retry_new_brand_does_not_replace_completed_brand(monkeypatch):
    state, runner, transport = setup_cycle(monkeypatch)
    original = transport.messages_create
    retry = False

    def responses(**kwargs):
        result = original(**kwargs)
        if not kwargs['model'].startswith('deepseek'):
            result['answers']['binding:missing_subject']['noul'] = 0.9
            if retry:
                request = json.loads(kwargs['messages'][0]['content'])
                brands = request['state']['target_brands']
                qwen = brands.index('qwen')
                other = brands.index('deepseek')
                result['answers'][f'b{qwen}:identity_namesake_only']['noul'] = 0.9
                result['answers'][f'b{qwen}:relevant']['noul'] = 0.1
                result['answers'][f'b{other}:relevant']['noul'] = 0.9
        return result

    transport.messages_create = responses
    runner._run_post_fetch([], run_id='new-brand-first')
    qwen = models.PostBrandClassificationState.objects.get(post=state.post, brand_id='qwen')
    selected_id = qwen.selected_final_judgment_id
    deepseek = models.Brand.objects.create(nickname='deepseek', display_name='DeepSeek')
    models.PostBrand.objects.create(post=state.post, brand=deepseek)
    catalog = [
        {'brand_id': 'qwen', 'aliases': ['Qwen'], 'products': [], 'accounts': []},
        {'brand_id': 'deepseek', 'aliases': ['DeepSeek'], 'products': [], 'accounts': []},
    ]
    monkeypatch.setattr(cycle, '_classification_tracked_brand_catalog', lambda: catalog)
    models.PostEnrichmentState.objects.filter(pk=state.pk).update(classification_next_attempt_at=None)
    retry = True
    runner._run_post_fetch([], run_id='new-brand-retry')
    qwen.refresh_from_db()
    assert qwen.outcome == 'classified'
    assert qwen.selected_final_judgment_id == selected_id
    assert models.PostBrandClassificationState.objects.get(post=state.post, brand=deepseek).outcome == 'classified'


def test_resolved_positive_promotion_retains_audit_judgment(monkeypatch):
    state, runner, transport = setup_cycle(monkeypatch)
    state.post.text += ' Try OrbitChat today!'
    state.post.save(update_fields=['text'])
    transport.document['entities'].append({
        'name': 'OrbitChat', 'source': 'post', 'evidence': 'Try OrbitChat today!',
    })
    original = transport.messages_create
    retry = False

    def responses(**kwargs):
        result = original(**kwargs)
        if not kwargs['model'].startswith('deepseek'):
            result['answers']['binding:missing_subject']['noul'] = 0.1 if retry else 0.9
            if retry:
                result['answers']['untracked_pitch']['noul'] = 0.9
                result['answers']['binding:S0:pitch']['noul'] = 0.9
        return result

    transport.messages_create = responses
    runner._run_post_fetch([], run_id='positive-promotion-first')
    previous = models.PostBrandClassificationState.objects.get(post=state.post, brand_id='qwen')
    selected_id = previous.selected_final_judgment_id
    models.PostEnrichmentState.objects.filter(pk=state.pk).update(classification_next_attempt_at=None)
    retry = True
    runner._run_post_fetch([], run_id='positive-promotion-retry')
    previous.refresh_from_db()
    assert previous.selected_final_judgment_id == selected_id
    promotion = models.PostUntrackedBrandPromotion.objects.get(post=state.post)
    assert promotion.final_judgment_id is not None
    assert promotion.final_judgment.changes_json['promotion_retry_reason'] == 'fill_unresolved_promotion'


def test_replaying_old_generation_without_feed_fingerprint_is_idempotent(monkeypatch):
    state, publication = captured_publication(monkeypatch)
    selected = models.PostBrandClassificationState.objects.get(post=state.post, brand_id='qwen')
    final = selected.selected_final_judgment
    final.changes_json.pop('feed_input_fingerprint')
    final.save(update_fields=['changes_json'])
    previous = read_publication_findings(state.pk)
    cycle._publish_stage1_classification(**publication)
    selected.refresh_from_db()
    assert selected.selected_final_judgment_id == final.pk
    assert read_publication_findings(state.pk) == previous


def test_retry_does_not_replace_an_unimproved_context_missing_judgment(monkeypatch):
    state, runner, transport = setup_cycle(monkeypatch)
    original = transport.messages_create

    def responses(**kwargs):
        result = original(**kwargs)
        if not kwargs['model'].startswith('deepseek'):
            result['answers']['binding:missing_subject']['noul'] = 0.9
            result['answers']['identity_namesake_only']['noul'] = 0.9
            result['answers']['relevant']['noul'] = 0.1
        return result

    transport.messages_create = responses
    runner._run_post_fetch([], run_id='missing-first')
    selected = models.PostBrandClassificationState.objects.get(post=state.post, brand_id='qwen')
    assert selected.outcome == 'context_missing'
    selected_id = selected.selected_final_judgment_id
    models.PostEnrichmentState.objects.filter(pk=state.pk).update(classification_next_attempt_at=None)
    runner._run_post_fetch([], run_id='missing-retry')
    selected.refresh_from_db()
    assert selected.outcome == 'context_missing'
    assert selected.selected_final_judgment_id == selected_id


def test_explicit_reassessment_can_replace_completed_feed_and_records_reason(monkeypatch):
    state, publication = captured_publication(monkeypatch)
    selected = models.PostBrandClassificationState.objects.get(post=state.post, brand_id='qwen')
    prior_id = selected.selected_final_judgment_id
    models.PostEnrichmentState.objects.filter(pk=state.pk).update(
        claim_run_id='explicit-reassessment', claim_expires_at=timezone.now() + timedelta(minutes=5),
    )
    publication['run_id'] = 'explicit-reassessment'
    publication['force_feed_reassessment'] = True
    cycle._publish_stage1_classification(**publication)
    selected.refresh_from_db()
    assert selected.selected_final_judgment_id != prior_id
    assert selected.selected_final_judgment.changes_json['feed_replacement_reason'] == 'explicit_reassessment'
    assert read_publication_findings(state.pk)


def test_worker_publishes_feed_and_retries_release_after_jev_overflow(monkeypatch):
    from x_monitor import compressed_classifier

    state, runner, transport = setup_cycle(monkeypatch)
    original = compressed_classifier._context_limits

    def limits(request):
        result = original(request)
        if any(key.startswith("release:") for key in request["questions"]):
            result["context_valid"] = False
        return result

    monkeypatch.setattr(compressed_classifier, "_context_limits", limits)
    runner._run_post_fetch([], run_id="overflow-feed")
    state.refresh_from_db()
    assert state.classification_status == "pending"
    assert len(transport.calls) == 2
    selected = models.PostBrandClassificationState.objects.get(post_id=state.pk).selected_final_judgment
    assert selected is not None
    from monitor.views import _enrich_posts_with_classifications

    rows = _enrich_posts_with_classifications(models.Post.objects.filter(pk=state.pk))
    assert rows[0]["classifications_by_brand"]["qwen"]["classification_status"] == "classified"
    assert rows[0]["classifications_by_brand"]["qwen"]["post_types"]
    assert selected_release_revision(state.pk) is None
    assert read_publication_findings(state.pk) is None


def test_worker_saves_release_when_only_release_questions_fit(monkeypatch):
    from x_monitor import compressed_classifier

    state, runner, transport = setup_cycle(monkeypatch)
    original = compressed_classifier._context_limits

    def limits(request):
        result = original(request)
        if any(not key.startswith("release:") for key in request["questions"]):
            result["context_valid"] = False
        return result

    monkeypatch.setattr(compressed_classifier, "_context_limits", limits)
    runner._run_post_fetch([], run_id="overflow-release")
    state.refresh_from_db()
    assert state.classification_status == "pending"
    assert len(transport.calls) == 2
    assert not models.PostBrandClassificationState.objects.filter(post_id=state.pk).exists()
    assert selected_release_revision(state.pk) is not None
    assert read_publication_findings(state.pk)[0]["finding"]["observed_name"] == "Qwen4"


def test_overflow_retry_finishes_release_without_replacing_saved_feed(monkeypatch):
    from x_monitor import compressed_classifier

    state, runner, transport = setup_cycle(monkeypatch)
    original = compressed_classifier._context_limits

    def limits(request):
        result = original(request)
        keys = request["questions"]
        if any(key.startswith("release:") for key in keys) and any(not key.startswith("release:") for key in keys):
            result["context_valid"] = False
        return result

    monkeypatch.setattr(compressed_classifier, "_context_limits", limits)
    runner._run_post_fetch([], run_id="overflow-first")
    state.refresh_from_db()
    assert state.classification_status == "pending"
    previous = models.PostBrandClassificationState.objects.get(post_id=state.pk).selected_final_judgment_id
    assert previous is not None
    state.classification_next_attempt_at = timezone.now() - timedelta(seconds=1)
    state.save(update_fields=["classification_next_attempt_at"])
    runner._run_post_fetch([], run_id="overflow-retry")
    state.refresh_from_db()
    assert state.classification_status == "succeeded"
    assert len(transport.calls) == 4
    assert models.PostBrandClassificationState.objects.get(post_id=state.pk).selected_final_judgment_id == previous
    assert read_publication_findings(state.pk)[0]["finding"]["observed_name"] == "Qwen4"


def test_overflow_retry_does_not_reuse_feed_after_source_changes(monkeypatch):
    from x_monitor import compressed_classifier

    state, runner, transport = setup_cycle(monkeypatch)
    original = compressed_classifier._context_limits

    def limits(request):
        result = original(request)
        keys = request["questions"]
        if any(key.startswith("release:") for key in keys) and any(not key.startswith("release:") for key in keys):
            result["context_valid"] = False
        return result

    monkeypatch.setattr(compressed_classifier, "_context_limits", limits)
    runner._run_post_fetch([], run_id="overflow-first-changed")
    models.Post.objects.filter(pk=state.pk).update(text=state.post.text + " A correction follows.")
    state.refresh_from_db()
    state.classification_next_attempt_at = timezone.now() - timedelta(seconds=1)
    state.save(update_fields=["classification_next_attempt_at"])
    runner._run_post_fetch([], run_id="overflow-second-changed")
    state.refresh_from_db()
    assert state.classification_status == "pending"
    request = json.loads(transport.calls[-1]["messages"][0]["content"])
    assert any(not key.startswith("release:") for key in request["questions"])
    assert selected_release_revision(state.pk) is None


def test_overflow_with_unresolved_promotion_does_not_mark_feed_complete_for_release_retry(monkeypatch):
    from x_monitor import compressed_classifier

    state, runner, transport = setup_cycle(monkeypatch)
    original_limits = compressed_classifier._context_limits
    original_send = transport.messages_create

    def limits(request):
        result = original_limits(request)
        keys = request["questions"]
        if any(key.startswith("release:") for key in keys) and any(not key.startswith("release:") for key in keys):
            result["context_valid"] = False
        return result

    def send(**kwargs):
        result = original_send(**kwargs)
        if not kwargs["model"].startswith("deepseek"):
            result["answers"].pop("untracked_pitch", None)
        return result

    monkeypatch.setattr(compressed_classifier, "_context_limits", limits)
    monkeypatch.setattr(transport, "messages_create", send)
    runner._run_post_fetch([], run_id="overflow-promotion-unknown")
    state.refresh_from_db()
    assert state.classification_status == "pending"
    final = models.PostBrandClassificationState.objects.get(post_id=state.pk).selected_final_judgment
    assert final.changes_json.get("release_overflow_deferred") is not True


def test_changed_source_overflow_publishes_new_feed_and_preserves_prior_release(monkeypatch):
    from x_monitor import compressed_classifier

    state, runner, transport = setup_cycle(monkeypatch)
    runner._run_post_fetch([], run_id="complete-before-overflow")
    saved = read_publication_findings(state.pk)
    saved_fingerprint = selected_release_revision(state.pk)["content_fingerprint"]
    previous = models.PostBrandClassificationState.objects.get(post_id=state.pk).selected_final_judgment_id
    assert saved[0]["finding"]["observed_name"] == "Qwen4"
    models.Post.objects.filter(pk=state.pk).update(text=state.post.text + " A correction follows.")
    state.refresh_from_db()
    state.classification_status = "pending"
    state.classification_next_attempt_at = timezone.now() - timedelta(seconds=1)
    state.save(update_fields=["classification_status", "classification_next_attempt_at"])
    original = compressed_classifier._context_limits

    def limits(request):
        result = original(request)
        keys = request["questions"]
        if any(key.startswith("release:") for key in keys) and any(not key.startswith("release:") for key in keys):
            result["context_valid"] = False
        return result

    monkeypatch.setattr(compressed_classifier, "_context_limits", limits)
    runner._run_post_fetch([], run_id="changed-overflow")
    current = models.PostBrandClassificationState.objects.get(post_id=state.pk).selected_final_judgment_id
    assert current != previous
    assert read_publication_findings(state.pk)[0]["finding"] == saved[0]["finding"]
    assert selected_release_revision(state.pk)["content_fingerprint"] == saved_fingerprint
    assert len(transport.calls) == 4

def test_p2_rechecks_publisher_after_matching_ingestion_finishes(
    monkeypatch, tmp_path, settings
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from time import monotonic

    from django.db import connections, transaction

    from core import publisher_accounts
    from core.organization_identity_locks import (
        acquire_ingestion_identity_locks,
        organization_lock_keys,
    )
    from monitor import pulse_control
    from monitor.pulse_processing import process_saved_findings

    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    pulse_control.initialize(
        directory=tmp_path, state="running", actor="fixture", reason="test"
    )
    state, runner, transport = setup_cycle(monkeypatch, sentinel=True)
    existing_companies = set(models.Company.objects.values_list("pk", flat=True))
    existing_edges = set(models.BrandAccount.objects.values_list("pk", flat=True))
    statement = "Acme Labs released Qwen4 weights today, says reporter."
    state.post.text = statement
    state.post.save(update_fields=["text"])
    transport.document["entities"][0]["evidence"] = statement
    finding = transport.document["release_findings"]["findings"][0]
    finding["assertions"][0]["source_excerpt"] = statement
    finding["issuer_evidence"] = {
        "relation": "attributed_party",
        "source_locator": "post",
        "source_excerpt": statement,
        "observed_name": "Acme Labs",
    }
    runner._run_post_fetch([], run_id="publisher-contention")
    started, looked_up = Event(), Event()
    backend = []
    original_lookup = publisher_accounts.brand_label_candidates

    def checked_lookup(*args, **kwargs):
        looked_up.set()
        return original_lookup(*args, **kwargs)

    monkeypatch.setattr(publisher_accounts, "brand_label_candidates", checked_lookup)

    def p2_worker():
        try:
            with connection.cursor() as cursor:
                cursor.execute("SHOW transaction_isolation")
                assert cursor.fetchone()[0] == "read committed"
                cursor.execute("SELECT pg_backend_pid()")
                backend.append(cursor.fetchone()[0])
            started.set()
            return process_saved_findings()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            keys = organization_lock_keys(name="Acme Labs", nickname="acme-labs")
            assert acquire_ingestion_identity_locks(keys)
            task = pool.submit(p2_worker)
            assert started.wait(5)
            deadline = monotonic() + 5
            waited = False
            while monotonic() < deadline:
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT wait_event_type = 'Lock' FROM pg_stat_activity WHERE pid = %s",
                        [backend[0]],
                    )
                    row = cursor.fetchone()
                if row and row[0]:
                    waited = True
                    break
                if task.done():
                    task.result()
                    break
                Event().wait(0.02)
            assert waited and not looked_up.is_set()
            models.Brand.objects.create(
                nickname="ingestion-created", display_name="Acme Labs"
            )
        outcome = task.result(timeout=10)
    assert looked_up.is_set()
    assert outcome["processed"] == 1 and outcome["failed"] == 0
    assert models.Product.objects.get().brand_id == "ingestion-created"
    assert (
        models.Brand.objects.filter(
            display_name__iexact="Acme Labs", is_sentinel=False
        ).count()
        == 1
    )
    assert set(models.Company.objects.values_list("pk", flat=True)) == existing_companies
    assert set(models.BrandAccount.objects.values_list("pk", flat=True)) == existing_edges

def test_worker_keeps_and_records_conflicting_identity_votes(monkeypatch):
    state, runner, transport = setup_cycle(monkeypatch)
    original = transport.messages_create

    def response(**kwargs):
        result = original(**kwargs)
        if not kwargs["model"].startswith("deepseek"):
            result["answers"]["relevant"]["noul"] = 0.70
            result["answers"]["identity_namesake_only"]["noul"] = 0.71
        return result

    transport.messages_create = response
    runner._run_post_fetch([], run_id="identity-conflict")
    selected = models.PostBrandClassificationState.objects.get(post_id=state.pk)
    assert selected.outcome == "classified"
    votes = selected.selected_final_judgment.changes_json["identity_votes"]
    assert votes["relevant"] == 0.70
    assert votes["identity_namesake_only"] == 0.71
    from monitor.views import _enrich_posts_with_classifications

    rows = _enrich_posts_with_classifications(models.Post.objects.filter(pk=state.pk))
    assert rows[0]["classifications_by_brand"]["qwen"]["post_types"] == ["releases_updates"]


def test_v3_retry_preserves_v2_brand_and_release_while_sibling_improves(monkeypatch):
    from core import classification_contract
    from monitor import classification_persistence
    from x_monitor import attribution, compressed_classifier

    old = classification_contract.COMPRESSED_CLASSIFIER_PREVIOUS_REVISIONS
    with monkeypatch.context() as legacy:
        legacy.setattr(classification_contract, "COMPRESSED_CLASSIFIER_REVISIONS", old)
        legacy.setattr(classification_persistence, "COMPRESSED_CLASSIFIER_REVISIONS", old)
        legacy.setattr(attribution, "COMPRESSED_CLASSIFIER_REVISIONS", old)
        legacy.setattr(compressed_classifier, "REVISIONS", old)
        legacy.setattr(cycle, "_TWO_ROLE_ALLOWED_REVISION_TRIPLETS", cycle._TWO_ROLE_ALLOWED_REVISION_TRIPLETS | {old})
        state, runner, transport = setup_cycle(legacy)
        deepseek = models.Brand.objects.create(nickname="deepseek", display_name="DeepSeek")
        models.PostBrand.objects.create(post=state.post, brand=deepseek)
        catalog = [{"brand_id": b, "aliases": [b], "products": [], "accounts": []} for b in ("qwen", "deepseek")]
        legacy.setattr(cycle, "_classification_tracked_brand_catalog", lambda: catalog)
        original = transport.messages_create
        retry = False

        def response(**kwargs):
            result = original(**kwargs)
            if not kwargs["model"].startswith("deepseek"):
                request = json.loads(kwargs["messages"][0]["content"])
                brands = request["state"]["target_brands"]
                qwen, other = brands.index("qwen"), brands.index("deepseek")
                result["answers"]["binding:missing_subject"]["noul"] = 0.9
                result["answers"][f"b{qwen}:relevant"]["noul"] = 0.9 if not retry else 0.1
                result["answers"][f"b{other}:relevant"]["noul"] = 0.1 if not retry else 0.9
                result["answers"][f"b{qwen if retry else other}:identity_namesake_only"]["noul"] = 0.9
            return result

        transport.messages_create = response
        runner._run_post_fetch([], run_id="v2-mixed-first")
        first = models.PostBrandClassificationState.objects.get(post_id=state.pk, brand_id="qwen")
        sibling = models.PostBrandClassificationState.objects.get(post_id=state.pk, brand_id="deepseek")
        assert first.outcome == "classified" and sibling.outcome == "context_missing"
        selected_id = first.selected_final_judgment_id
        old_release = read_publication_findings(state.pk)
        old_fingerprint = selected_release_revision(state.pk)["content_fingerprint"]
        models.PostEnrichmentState.objects.filter(pk=state.pk).update(classification_next_attempt_at=None)
        retry = True
    monkeypatch.setattr(cycle, "_classification_tracked_brand_catalog", lambda: catalog)
    runner._run_post_fetch([], run_id="v3-mixed-retry")
    first.refresh_from_db()
    sibling.refresh_from_db()
    assert first.selected_final_judgment_id == selected_id
    assert sibling.outcome == "classified"
    assert sibling.selected_final_judgment.prompt_version == classification_contract.COMPRESSED_CLASSIFIER_REVISIONS[2]
    assert read_publication_findings(state.pk)[0]["finding"] == old_release[0]["finding"]
    assert selected_release_revision(state.pk)["content_fingerprint"] == old_fingerprint


def test_release_evidence_uses_unique_source_span_and_credited_builder():
    from core.classified_product_releases import targeted_release_findings

    text = "Introducing P-H3-Image.\nBuilt by @PrunaAI, powered by MiniMax H3 open weights."
    post = models.Post.objects.create(tweet_id="p-h3-evidence", text=text)
    record = {"model_name": "P-H3-Image", "categories": ["model-other"], "novelty": "new_release",
              "source_excerpt": text.replace("\n", " "), "publisher_relation": "attributed_party"}
    [finding] = targeted_release_findings(post=post, tweet={"text": text}, records=[record])
    assert finding["assertions"][0]["source_excerpt"] == text
    assert finding["issuer_evidence"]["observed_handle"] == "prunaai"
    assert finding["issuer_evidence"]["relation"] == "attributed_party"
    with pytest.raises(ValueError):
        targeted_release_findings(post=post, tweet={"text": text, "context": {"stored_quote": text}}, records=[record])


def test_release_evidence_binds_adjacent_product_heading_only():
    from core.classified_product_releases import targeted_release_findings

    evidence = "SenseTime just open-sourced the industry’s first major model built specifically for code-driven video generation."
    text = "SenseNova 6.8 Code2Video is here.\n\n" + evidence
    post = models.Post.objects.create(tweet_id="code2video-evidence", text=text)
    record = {"model_name": "SenseNova 6.8 Code2Video", "categories": ["model-other"], "source_excerpt": evidence}
    [finding] = targeted_release_findings(post=post, tweet={"text": text}, records=[record])
    assert finding["assertions"][0]["source_excerpt"] == text
    unrelated = text.replace("is here.\n\n", "is here. Another product launched.\n")
    with pytest.raises(ValueError):
        targeted_release_findings(post=post, tweet={"text": unrelated}, records=[record])


@pytest.mark.parametrize("existing_product", [False, True])
def test_saved_software_patch_and_desktop_launch_bind_the_independently_cited_publisher(
    monkeypatch, tmp_path, settings, existing_product,
):
    import httpx

    from core.release_chart_collection import collect_due_release_metrics
    from monitor import pulse_control
    from tests.test_u18_two_role_foundation import FixedSlotTwoRoleTransport

    class ReleaseTransport(FixedSlotTwoRoleTransport):
        def messages_create(self, **kwargs):
            response = super().messages_create(**kwargs)
            for decision in response["decisions"].values():
                if "post_types" in decision:
                    decision["post_types"] = ["releases_updates"]
            return response

    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    pulse_control.initialize(directory=tmp_path, state="running", actor="fixture", reason="test")
    state, runner, _ = setup_cycle(monkeypatch, sentinel=True)
    report = ("Open WebUI (@OpenWebUI), the self-hosted AI chat platform, released version 0.13.1 on Sunday, "
              "bringing coding agents such as Claude Code, Codex and Pi into its model picker and introducing "
              "Tether, a new desktop companion app.")
    detail = "Tether: an app for macOS, Windows and Linux that links your own computer to Open WebUI, with no ports to open"
    state.post.text = report + "\n\n" + detail
    state.post.save(update_fields=["text"])
    publisher = models.Account.objects.create(author_id="1735429419010031616", handle="OpenWebUI", display_name="Open WebUI")
    models.Post.objects.create(tweet_id="2125641509727019243", author=publisher, text="Thank you to our community",
                               author_profile_bio={"entities": {"url": {"urls": [{"expanded_url": "https://openwebui.com"}]}}})
    prior = None
    if existing_product:
        brand = models.Brand.objects.create(nickname="open_web_ui", display_name="Open WebUI")
        prior = models.Product.objects.create(brand=brand, display_name="Open WebUI",
                                             product_type=models.ProductType.objects.get(code="other"))

    def reported(name, quote, version=None):
        return {"model_name": name, "brand_id": "_unattributed", "organization_name": "Open WebUI",
                "organization_handle": "OpenWebUI", "publisher_relation": "attributed_party", "categories": ["other"],
                "novelty": "new_release", "source_excerpt": quote, "version": version,
                "claim_kind": "availability", "access_channel": "software_download", "milestones": [
                    {"claim_kind": "availability", "source_excerpt": quote, "access_channel": "software_download"}]}

    runner.cfg.llm.classifier_pipeline = "two_role"
    runner.cfg.targeted_extraction.enabled = True
    runner._post_fetch_clients["classification"] = ReleaseTransport()
    runner._targeted_extraction_calls["model_release_extraction"] = lambda *_: {
        "records": [reported("Open WebUI", report, "0.13.1"), reported("Tether", detail)],
    }
    companies_before = set(models.Company.objects.values_list("pk", flat=True))
    runner._run_post_fetch([], run_id="reported-software-pair")
    saved = {row["finding"]["observed_name"]: row["finding"] for row in read_publication_findings(state.pk)}
    assert set(saved) == {"Open WebUI", "Tether"}
    assert saved["Tether"]["issuer_evidence"]["source_excerpt"] == report
    assert saved["Tether"]["issuer_evidence"]["observed_handle"] == "openwebui"
    assert (saved["Open WebUI"]["novelty"], saved["Tether"]["novelty"]) == ("availability_update", "new_release")
    brand = models.BrandAccount.objects.get(account=publisher, role_id="official").brand
    assert set(models.PostBrandProduct.objects.filter(post=state.post, brand=brand).values_list(
        "product__display_name", "product__product_type__code")) == {("Open WebUI", "other"), ("Tether", "other")}
    if prior:
        assert models.PostBrandProduct.objects.get(post=state.post, observed_name="Open WebUI").product_id == prior.pk
    assert not models.CollectionJob.objects.filter(targets__target_role="exact_model").exists()
    assert models.BrandAccount.objects.filter(role_id="official", brand=brand).count() == 1
    assert set(models.Company.objects.values_list("pk", flat=True)) == companies_before
    settings.BENCHMARK_COLLECTION_ENABLED = True
    with httpx.Client(transport=httpx.MockTransport(lambda request: pytest.fail(f"Software triggered {request.url}"))) as client:
        collection = collect_due_release_metrics(client=client, confirm_identities=True,
            dossier_ids=[row["dossier_id"] for row in read_publication_findings(state.pk)])
    assert collection["selected"] == 2
    assert collection["requests"] == collection["qualified"] == collection["linked_jobs"] == 0
    assert not models.ProductGroupMembership.objects.filter(product__brand=brand).exists()
    assert models.PostBrandClassificationState.objects.get(post=state.post).outcome == "classified"


def test_old_software_report_reuses_only_an_explicit_publisher_passage():
    from copy import deepcopy
    from types import SimpleNamespace

    from core.classified_product_releases import replay_saved_publisher

    label = "Harbor Labs (@HarborLabs)"
    named = label + ", the platform, released version 1.2.0, adding a new menu and introducing Dock, a desktop app."
    detail = "Dock links the computer to Harbor Labs"
    url = "https://x.com/Report/status/123"
    finding = {"observed_name": "Dock", "category": "other",
               "issuer_evidence": {"relation": "attributed_party", "observed_name": "Harbor Labs",
                                   "source_excerpt": detail, "source_locator": url},
               "assertions": [{"source_excerpt": detail, "source_locator": url}]}
    original = deepcopy(finding)
    def post(*lines):
        return SimpleNamespace(text="\n\n".join(lines), tweet_url=url, tweet_twitter_url=None,
                               author_handle="Report", is_retweet=False)
    recovered = replay_saved_publisher(finding, post(named, detail))
    assert recovered["issuer_evidence"]["observed_handle"] == "harborlabs"
    assert recovered["issuer_evidence"]["source_excerpt"] == named
    assert finding == original
    assert replay_saved_publisher(finding, post(named, named, detail)) is finding
    competitor = named.replace("adding a new menu and introducing Dock", "adding a new menu. Other Labs is introducing Dock")
    assert replay_saved_publisher(finding, post(competitor, detail)) is finding
    different_publisher = named + "\nHarbor Labs (@OtherOwner) introduced Dock."
    assert replay_saved_publisher(finding, post(different_publisher, detail)) is finding


@pytest.mark.parametrize("text,name,handle,expected", [
    ("@seedance 2.5 Flash is now available on Clico!", "2.5 Flash", "seedance", "seedance 2.5 Flash"),
    ("@seedance preview: 2.5 Flash is available", "2.5 Flash", "seedance", "2.5 Flash"),
    ("@other 2.5 Flash is here", "2.5 Flash", "seedance", "2.5 Flash"),
    ("@seedance 2.5 Flash and @seedance 2.5 Flash", "2.5 Flash", "seedance", "2.5 Flash"),
    ("@seedance 2.5 Flashier is here", "2.5 Flash", "seedance", "2.5 Flash"),
    ("@seedance Pixel 2 is here", "Pixel 2", "seedance", "Pixel 2"),
])
def test_source_attached_publisher_handle_completes_a_version_only_offering(text, name, handle, expected):
    from core.classified_product_releases import _versioned_handle_name

    assert _versioned_handle_name(text, name, handle) == expected


def test_hosting_update_uses_literal_evidence_with_unprinted_version_separator():
    from core.classified_product_releases import targeted_release_findings

    name = "Kimi K3.1 Pro"
    sentence = f"{name} from Moonshot AI is now available on Amazon Bedrock."
    title = f"Introducing {name} on Amazon Bedrock: {sentence}"
    source = title.replace("3.1", "3.\u200b1")
    post = models.Post.objects.create(tweet_id="bedrock-citation", text=source)
    record = {"model_name": name, "version": "K3.1 Pro", "categories": ["model-llm"],
              "source_excerpt": title, "novelty": "availability_update", "milestones": [
                  {"claim_kind": "availability", "access_channel": "api", "source_excerpt": sentence}]}
    finding, = targeted_release_findings(post=post, tweet={"text":source}, records=[record])
    assert finding["observed_name"] == name
    assert {a["source_excerpt"] for a in finding["assertions"]} == {source, sentence.replace("3.1", "3.\u200b1")}
    with pytest.raises(ValueError, match="ambiguous"):
        targeted_release_findings(post=post, tweet={"text":source,"context":[{"text":title}]}, records=[record])


@pytest.mark.parametrize("earlier_excerpt,expected_visible", [
    ("@seedance 2.5 Flash is now available on Clico!", 1),
    ("@another 2.5 Flash is now available on Clico!", 2),
])
def test_only_the_same_version_and_source_quote_collapse_on_name_correction(earlier_excerpt, expected_visible):
    from core.product_release_dossiers import persist_classified_release_findings, read_saved_release_findings
    from core.targeted_extraction import _merge_corrected_version_dossier
    from tests.test_pulse_finding_persistence import finding

    full = "@seedance 2.5 Flash is now available on Clico!"
    post = models.Post.objects.create(tweet_id="hosting-correction", text=earlier_excerpt+"\n"+full)
    source = {"kind": "post", "id": post.pk}
    saved = []
    for token, name, excerpt in [("a", "2.5 Flash", earlier_excerpt), ("b", "seedance 2.5 Flash", full)]:
        item = finding()
        item.update(finding_key=token*64, observed_name=name, version="2.5 Flash", novelty="availability_update")
        item["assertions"][0].update(source_excerpt=excerpt, assertion_text=excerpt)
        persist_classified_release_findings(source=source, revision_id=token*64, content_fingerprint="c"*64,
                                            findings=[item], extraction_version="targeted")
        saved.extend(read_saved_release_findings(source=source, revision_id=token*64))
    for _ in range(2):
        _merge_corrected_version_dossier(post, saved[-1])
    assert models.EventDossier.objects.filter(merged_into__isnull=True).count() == expected_visible
    for token in ("a", "b"):
        assert len(read_saved_release_findings(source=source, revision_id=token*64)) == 1


def test_hosted_distribution_reuses_only_the_named_catalog_models_publisher():
    from core.product_availability_identity import reported_existing_offer

    brand = models.Brand.objects.create(nickname="bedrock-test-publisher", display_name="Moonshot Kimi")
    company = models.Company.objects.create(nickname="bedrock-test-company")
    models.CompanyLabel.objects.create(company=company, locale_id="und", label="Moonshot AI")
    models.BrandCompany.objects.create(brand=brand, company=company)
    product = models.Product.objects.create(brand=brand, display_name="Kimi K3.1 Pro")
    source = "https://x.com/a/status/912818180"
    quote = "Introducing Kimi K3.\u200b1 Pro on Amazon Bedrock: Kimi K3.\u200b1 Pro from Moonshot AI is now available on Amazon Bedrock."
    post = models.Post.objects.create(tweet_id="912818180", text=quote, tweet_url=source)
    item = {"observed_name":"Kimi K3.1 Pro","category":"model-llm","novelty":"availability_update",
            "issuer_evidence":{"observed_name":"Moonshot AI"},"assertions":[{"source_excerpt":quote,"source_locator":source}]}
    assert reported_existing_offer(post, item)[0] == product
    product.display_name = "Kimi-K3.1-Pro"
    product.save(update_fields=["display_name"])
    assert reported_existing_offer(post, item)[0] == product
    rival = models.Brand.objects.create(nickname="rival-kimi")
    rival_product = models.Product.objects.create(brand=rival, display_name="Kimi K3.1 Pro")
    assert reported_existing_offer(post, item) is None
    rival_product.delete()
    assert reported_existing_offer(post, {**item,"issuer_evidence":{"observed_name":"Amazon"}}) is None
    post.text = "It would be nice if " + quote
    assert reported_existing_offer(post, item) is None
    headline = "Kimi K3.1 Pro from Moonshot AI now available on Amazon Bedrock."
    for prefix, quoted_prefix, supported in (
        ("NEWS: ", "NEWS: ", True),
        ("NEWS: ", "", True),
        ("RUMOR: ", "", False),
        ("Might happen: ", "", False),
    ):
        post.text = prefix + headline
        answer = {**item, "assertions": [{"source_excerpt": quoted_prefix + headline, "source_locator": source}]}
        assert bool(reported_existing_offer(post, answer)) is supported


@pytest.mark.parametrize("repo, expect_lead", [("UniversityLab/SurfaceMap", True), ("UniversityLab/Framework", False)])
def test_classified_research_model_preserves_reported_lab_and_exact_project_lead(repo, expect_lead):
    from core.classified_product_releases import targeted_release_findings
    from core.product_release_dossiers import persist_classified_release_findings

    text = "SurfaceMap, from Example University’s CAD Lab, reconstructs faces. The team has released code and checkpoints."
    post = models.Post.objects.create(
        tweet_id="research-model-release", text=text + " https://t.co/project https://t.co/demo",
        tweet_url="https://x.com/reporter/status/91001", author_handle="reporter",
        entities={"urls": [{"url": "https://t.co/project", "expanded_url": "https://github.com/" + repo},
                           {"url": "https://t.co/demo", "expanded_url": "https://huggingface.co/spaces/UniversityLab/SurfaceMap"}]},
    )
    record = {"model_name": "SurfaceMap", "source_excerpt": text, "novelty": "new_release",
              "publisher_relation": "attributed_party", "organization_name": "Example University CAD Lab",
              "candidate_repo_id": repo, "categories": ["model-other"]}
    item, = targeted_release_findings(post=post, tweet={"text": post.text}, records=[record])
    assert item["issuer_evidence"]["observed_name"] == "Example University’s CAD Lab"
    assert not item.get("brand_id") and not item.get("candidate_repo_id")
    # The persistence boundary receives the absolute original post locator.
    item["issuer_evidence"]["source_locator"] = post.tweet_url
    for assertion in item["assertions"]:
        assertion["source_locator"] = post.tweet_url
    for _ in range(2):
        persist_classified_release_findings(source={"kind": "post", "id": post.pk}, revision_id="b"*64,
            content_fingerprint="c"*64, findings=[item], extraction_version="targeted")
    links = models.EventDossierClaim.objects.filter(scope_key__startswith="github_repo_lead:")
    assert list(links.values_list("source_locator",flat=True)) == (["https://github.com/" + repo] if expect_lead else [])
    if expect_lead:
        from core.product_release_acquisition import queue_github_repository
        assert queue_github_repository(links.get().pk).targets.get().native_identifier == repo
    assert not models.PostBrandProduct.objects.filter(post=post).exists()


@pytest.fixture
def pulse_loop3_trial(monkeypatch, tmp_path, settings):
    from io import StringIO
    from pathlib import Path

    from tests.test_u18_two_role_foundation import FixedSlotTwoRoleTransport

    class ReleaseTransport(FixedSlotTwoRoleTransport):
        def messages_create(self, **kwargs):
            response = super().messages_create(**kwargs)
            for decision in response["decisions"].values():
                if "post_types" in decision:
                    decision["post_types"] = ["releases_updates"]
            return response

    clock = [timezone.now()]
    monkeypatch.setattr(timezone, "now", lambda: clock[0])
    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    # Keep this proof at the evidence writer; the coordinator owns P2.
    monkeypatch.setattr("monitor.pulse_processing.process_saved_findings", dict)
    monkeypatch.setattr("core.product_release_acquisition.dispatch_due_recovery", dict)
    monkeypatch.setattr("core.product_release_acquisition._dispatch_if_enabled", lambda job: None)
    monkeypatch.setattr(cycle, "_requeue_recent_incomplete_translations", lambda **kwargs: 0)
    call_command("seed_i18n_labels", verbosity=0, stdout=StringIO())
    transport = ReleaseTransport()
    cfg = _cfg()
    cfg.llm.classifier_pipeline = "two_role"
    cfg.targeted_extraction.enabled = True
    runner = cycle.CycleRunner(cfg=cfg, _post_fetch_clients={"translation": None, "classification": transport})
    data = json.loads(Path(__file__).with_name("golden").joinpath("pulse_loop3_saved_releases.json").read_text())

    def insert(key):
        row = deepcopy(data[key]["post"])
        brand_ids = row.pop("brand_ids")
        row["created_at"] = datetime.fromisoformat(row["created_at"])
        post = models.Post.objects.create(**row, lang="en", lang_detected="en")
        for nickname in brand_ids:
            brand, _ = models.Brand.objects.get_or_create(
                nickname=nickname, defaults={"display_name": nickname, "is_sentinel": nickname == "_unattributed"},
            )
            models.PostBrand.objects.create(post=post, brand=brand)
        models.PostEnrichmentState.objects.create(post=post, translation_status="succeeded")
        return post

    return data, insert, runner, transport, clock


@pytest.mark.parametrize(("key", "name", "repo"), [
    ("viggle", "Viggle Remake", "Viggle/Viggle-Remake"),
    ("chatr", "Qwen Image 2.1 Uncensored", "chatrlabs/Qwen-Image-2.1-Uncensored-Omni-Quantized"),
])
def test_pulse_loop3_saved_answer_publishes_supported_offering(pulse_loop3_trial, key, name, repo):
    from core.targeted_extraction import _hash

    data, insert, runner, transport, clock = pulse_loop3_trial
    post = insert(key)
    records = data[key]["receipt"]["release_records"]
    requests = []

    def saved_answer(*_):
        requests.append(True)
        return {"records": deepcopy(records)}

    runner._targeted_extraction_calls["model_release_extraction"] = saved_answer
    runner._run_post_fetch([], run_id=f"{key}-saved-answer")
    state = models.TargetedExtractionState.objects.get(post=post)
    assert state.status == "succeeded", state.last_error_code
    assert state.result_hash == _hash(records)
    [saved] = read_publication_findings(post.pk)
    assert saved["finding"]["observed_name"] == name
    assert saved["finding"]["candidate_repo_id"] == repo
    assert saved["finding"]["assertions"][0]["source_excerpt"] == records[0]["source_excerpt"]
    assert not models.EventDossierClaim.objects.filter(
        event_dossier_source__post=post, assertion_text__in=[row["model_name"] for row in records[1:]],
    ).exists()
    feed = list(models.PostBrandClassificationState.objects.filter(post=post).values_list("selected_final_judgment_id", flat=True))
    assert feed and all(feed)
    claims = models.EventDossierClaim.objects.filter(event_dossier_source__post=post).count()

    clock[0] += timedelta(minutes=6)
    runner._run_post_fetch([], run_id=f"{key}-repeat")
    assert len(requests) == 1 and len(transport.calls) == 2
    assert read_publication_findings(post.pk) == (saved,)
    assert models.EventDossierClaim.objects.filter(event_dossier_source__post=post).count() == claims

    # Replaying the answer in the same publication generation also exercises the writer.
    models.TargetedExtractionState.objects.filter(pk=state.pk).update(status="failed", updated_at=clock[0] - timedelta(minutes=5))
    runner._run_post_fetch([], run_id=f"{key}-saved-answer")
    assert len(requests) == 2 and len(transport.calls) == 2
    assert read_publication_findings(post.pk) == (saved,)
    assert models.EventDossierClaim.objects.filter(event_dossier_source__post=post).count() == claims


def test_pulse_loop3_transport_failure_retries_only_due_release(pulse_loop3_trial):
    from x_monitor.deepinfra import DeepInfraRetryableError

    data, insert, runner, transport, clock = pulse_loop3_trial
    done = insert("workforge")
    runner._targeted_extraction_calls["model_release_extraction"] = lambda *_: {
        "records": data["workforge"]["receipt"]["release_records"],
    }
    runner._run_post_fetch([], run_id="workforge-before-hy")
    original = read_publication_findings(done.pk)
    [workforge] = original
    assert workforge["finding"]["observed_name"] == "WorkForge"
    assert workforge["finding"]["category"] == "other"
    completed = models.TargetedExtractionState.objects.get(post=done)
    hy = insert("hy_nomas")
    requests = []

    def hy_answer(*_):
        requests.append(True)
        if len(requests) == 1:
            raise DeepInfraRetryableError("offline transport fixture")
        return {"records": [{
            "model_name": "Hy-Nomas", "brand_id": "hunyuan", "categories": ["model-other"],
            "novelty": "new_release", "publisher_relation": "source_author",
            "source_excerpt": "Introducing Hy-Nomas: An Open Source Free-Form Interactive Video World Model",
        }]}

    runner._targeted_extraction_calls["model_release_extraction"] = hy_answer
    runner._run_post_fetch([], run_id="hy-transport-failure")
    state = models.TargetedExtractionState.objects.get(post=hy)
    assert (state.status, state.attempts, state.last_error_code) == ("failed", 1, "DeepInfraRetryableError")
    assert read_publication_findings(hy.pk) is None
    assert models.PostEnrichmentState.objects.get(post=hy).classification_status == "succeeded"
    feed_query = models.PostBrandClassificationState.objects.order_by("post_id", "brand_id")
    feed = list(feed_query.values_list("post_id", "selected_final_judgment_id"))
    assert len(feed) >= 2 and all(judgment for _, judgment in feed)
    feed_calls = len(transport.calls)

    clock[0] += timedelta(minutes=4, seconds=59)
    runner._run_post_fetch([], run_id="hy-before-due")
    assert len(requests) == 1
    clock[0] += timedelta(seconds=1)
    runner._run_post_fetch([], run_id="hy-due")
    state.refresh_from_db()
    assert (state.status, state.attempts, state.last_error_code) == ("succeeded", 2, "")
    assert list(state.attempt_events.values_list("outcome", "error_code")) == [
        ("failed", "DeepInfraRetryableError"), ("succeeded", ""),
    ]
    [finding] = read_publication_findings(hy.pk)
    assert finding["finding"]["observed_name"] == "Hy-Nomas"
    assert finding["finding"]["assertions"][0]["source_excerpt"] in hy.text
    assert list(feed_query.values_list("post_id", "selected_final_judgment_id")) == feed
    assert len(transport.calls) == feed_calls
    assert read_publication_findings(done.pk) == original
    assert models.TargetedExtractionState.objects.get(pk=completed.pk).updated_at == completed.updated_at
    clock[0] += timedelta(minutes=5)
    runner._run_post_fetch([], run_id="hy-after-success")
    assert len(requests) == 2


@pytest.mark.parametrize("control", [
    "ambiguous_title", "different_repo", "teacher_link", "literal_teacher_link", "unattached_link",
])
def test_pulse_loop3_repository_name_requires_its_own_source_link(pulse_loop3_trial, control):
    data, insert, runner, _, _ = pulse_loop3_trial
    post = insert("chatr")
    [record] = deepcopy(data["chatr"]["receipt"]["release_records"])
    if control == "ambiguous_title":
        post.text = "Qwen Image 2.1 (Chatr Labs)\n\n" + post.text
    elif control == "different_repo":
        post.entities["urls"][0]["expanded_url"] = "https://huggingface.co/chatrlabs/Another-Model"
    elif control in {"teacher_link", "literal_teacher_link"}:
        label = "Teacher model:\n\n"
        url = post.entities["urls"][0]
        link = url["expanded_url"] if control == "literal_teacher_link" else url["url"]
        original_link = "🔗 " + url["url"]
        teacher_link = label + "🔗 " + link
        post.text = post.text.replace(original_link, teacher_link)
        record["source_excerpt"] = record["source_excerpt"].replace(original_link, teacher_link)
    else:
        record["source_excerpt"] = record["source_excerpt"].split("\n\n🔗 ")[0]
    post.save(update_fields=["text", "entities"])

    runner._targeted_extraction_calls["model_release_extraction"] = lambda *_: {"records": [record]}
    runner._run_post_fetch([], run_id=f"chatr-{control}")
    assert models.PostEnrichmentState.objects.get(post=post).classification_status == "succeeded"
    assert models.TargetedExtractionState.objects.get(post=post).status == "failed"
    assert read_publication_findings(post.pk) is None


def test_pulse_loop3_held_out_mixed_categories(pulse_loop3_trial):
    data, insert, runner, _, _ = pulse_loop3_trial
    post = insert("workforge")
    [valid] = data["workforge"]["receipt"]["release_records"]
    extra = "Introducing WorkForge Preview, an agent training framework."
    post.text += "\n\n" + extra
    post.save(update_fields=["text"])
    invalid = {**valid, "model_name": "WorkForge Preview", "source_excerpt": extra, "categories": ["invalid-category"]}
    runner._targeted_extraction_calls["model_release_extraction"] = lambda *_: {"records": [invalid, valid]}
    runner._run_post_fetch([], run_id="workforge-mixed-category")
    assert models.TargetedExtractionState.objects.get(post=post).status == "succeeded"
    [saved] = read_publication_findings(post.pk)
    assert saved["finding"]["observed_name"] == "WorkForge"
    assert saved["finding"]["category"] == "other"
    assert saved["finding"]["assertions"][0]["source_excerpt"] == valid["source_excerpt"]


def test_pulse_loop3_wave_one_feed_retry_is_upstream(pulse_loop3_trial, monkeypatch):
    from x_monitor.deepinfra import DeepInfraRetryableError

    _, insert, runner, transport, clock = pulse_loop3_trial
    wave_one_ids = {insert(key).pk for key in ("gulliver", "ernie_base", "hyra", "qwen_max")}
    answer = transport.messages_create

    def offline_feed(**_):
        raise DeepInfraRetryableError("offline feed transport fixture")

    extraction_calls = []

    def empty_release(*_):
        extraction_calls.append(True)
        return {"records": []}

    runner._targeted_extraction_calls["model_release_extraction"] = empty_release
    monkeypatch.setattr(transport, "messages_create", offline_feed)
    runner._run_post_fetch([], run_id="wave-one-feed-failure")
    states = list(models.PostEnrichmentState.objects.filter(post_id__in=wave_one_ids))
    assert all(
        (state.classification_status, state.classification_error_code, state.classification_attempts)
        == ("pending", "classification_transport_error", 1) for state in states
    )
    assert all(state.classification_next_attempt_at == clock[0] + timedelta(minutes=5) for state in states)
    assert extraction_calls == []
    assert not models.TargetedExtractionState.objects.filter(post_id__in=wave_one_ids).exists()

    monkeypatch.setattr(transport, "messages_create", answer)
    clock[0] += timedelta(minutes=4, seconds=59)
    runner._run_post_fetch([], run_id="wave-one-before-feed-due")
    assert transport.calls == [] and extraction_calls == []
    clock[0] += timedelta(seconds=1)
    runner._run_post_fetch([], run_id="wave-one-feed-due")
    assert len(extraction_calls) == 4
    assert models.PostEnrichmentState.objects.filter(
        post_id__in=wave_one_ids, classification_status="succeeded", classification_attempts=2,
    ).count() == 4


def test_pulse_loop3_literal_repository_link_uses_prose_name(pulse_loop3_trial):
    from core.classified_product_releases import targeted_release_findings

    data, insert, _, _, _ = pulse_loop3_trial
    post = insert("chatr")
    [record] = deepcopy(data["chatr"]["receipt"]["release_records"])
    link = post.entities["urls"][0]
    post.text = post.text.replace(link["url"], link["expanded_url"])
    record["source_excerpt"] = record["source_excerpt"].replace(link["url"], link["expanded_url"])
    [finding] = targeted_release_findings(post=post, tweet={"text": post.text}, records=[record])
    assert finding["observed_name"] == "Qwen Image 2.1 Uncensored"
    assert finding["candidate_repo_id"] == record["candidate_repo_id"]


@pytest.mark.parametrize("duplicate_category", ["model-other", "other"])
def test_targeted_writer_keeps_supported_siblings_when_a_record_repeats(pulse_loop3_trial, duplicate_category):
    _, insert, runner, _, _ = pulse_loop3_trial
    post = insert("viggle")
    alpha = "Introducing Alpha, an open image model."
    beta = "Introducing Beta, a second open image model."
    post.text = f"{alpha}\n{beta}"
    post.save(update_fields=["text"])
    record = {"model_name": "Alpha", "source_excerpt": alpha, "novelty": "new_release",
              "categories": ["model-other"]}
    records = [
        record,
        {**record, "categories": [duplicate_category]},
        {**record, "model_name": "Beta", "source_excerpt": beta},
        {**record, "model_name": "Unauthored offering"},
    ]
    runner._targeted_extraction_calls["model_release_extraction"] = lambda *_: {"records": records}
    runner._run_post_fetch([], run_id="repeated-offering")
    state = models.TargetedExtractionState.objects.get(post=post)
    assert state.status == "succeeded", state.last_error_code
    saved = read_publication_findings(post.pk)
    expected = ["Alpha", "Beta"] if duplicate_category == "model-other" else ["Beta"]
    assert sorted(row["finding"]["observed_name"] for row in saved) == expected


@pytest.mark.parametrize("known_company_line", [False, True])
def test_targeted_writer_attributes_named_lab_launch_to_issuer(pulse_loop3_trial, known_company_line):
    from core.product_release_detection_queue import drain_posts

    _, insert, runner, _, _ = pulse_loop3_trial
    post = insert("viggle")
    statement = "Baidu’s ERNIE team open-sourced HiUni, an image generation model."
    post.text = statement
    post.tweet_url = f"https://x.com/{post.author_handle}/status/{post.pk}"
    post.save(update_fields=["text", "tweet_url"])
    brand = models.Brand.objects.create(nickname="ernie", display_name="Baidu ERNIE")
    company = models.Company.objects.create(nickname="baidu")
    if known_company_line:
        models.BrandCompany.objects.create(brand=brand, company=company)
    runner._targeted_extraction_calls["model_release_extraction"] = lambda *_: {"records": [{
        "model_name": "HiUni", "source_excerpt": statement, "novelty": "new_release",
        "organization_name": "ERNIE", "publisher_relation": "source_author",
        "categories": ["model-other"],
    }]}
    runner._run_post_fetch([], run_id="reported-lab-offering")
    [saved] = read_publication_findings(post.pk)
    issuer = saved["finding"]["issuer_evidence"]
    assert issuer["relation"] == "attributed_party"
    assert issuer["observed_name"] == "Baidu’s ERNIE team"
    assert issuer["source_excerpt"] == statement
    assert issuer["source_locator"] == post.tweet_url
    assert saved["finding"].get("brand_id") == (brand.pk if known_company_line else None)
    assert drain_posts(post_ids=[post.pk], classified_only=True)["processed"] == 1
    assert list(models.PostBrandProduct.objects.filter(post=post).values_list("brand_id", flat=True)) == (
        [brand.pk] if known_company_line else []
    )


@pytest.mark.parametrize("confirmed", [True, False])
def test_p2_reaches_company_via_existing_official_brand(monkeypatch, confirmed):
    from core.product_release_detection_queue import drain_posts

    state, runner, _ = setup_cycle(monkeypatch, official=True)
    company = models.Company.objects.create(nickname="release-publisher-company")
    models.CompanyAccount.objects.create(
        company=company, account=state.post.author, role_id="official", ownership_confirmed=confirmed,
    )
    runner._run_post_fetch([], run_id="existing-official-publisher-company")
    outcome = drain_posts(post_ids=[state.pk], classified_only=True)
    assert outcome["processed"] == 1, outcome
    product = models.PostBrandProduct.objects.get(post_id=state.pk).product
    assert product.brand_id == "qwen"
    assert list(product.brand.companies.values_list("company_id", flat=True)) == (
        [company.pk] if confirmed else []
    )
    drain_posts(post_ids=[state.pk], classified_only=True)
    assert models.BrandCompany.objects.filter(brand_id="qwen", company=company).count() == int(confirmed)


@pytest.mark.parametrize("native_first", [False, True])
def test_paired_release_repo_keeps_the_derivative_product_in_both_orders(
    pulse_loop3_trial, native_first, tmp_path,
):
    import httpx

    from core.product_release_acquisition import drain_due_hf_acquisitions
    from core.product_release_detection_queue import drain_posts
    from monitor import pulse_control
    from tests.publisher_fixtures import hf_publisher

    pulse_control.initialize(directory=tmp_path, state="running", actor="fixture", reason="test")
    data, insert, runner, _, _ = pulse_loop3_trial
    post = insert("chatr")
    post.author = models.Account.objects.create(author_id="10378056", handle=post.author_handle)
    post.tweet_url = f"https://x.com/{post.author_handle}/status/{post.pk}"
    post.save(update_fields=["author", "tweet_url"])
    brand = models.Brand.objects.create(nickname="chatr-labs", display_name="Chatr Labs")
    company = models.Company.objects.create(nickname="chatr-labs")
    models.BrandCompany.objects.create(brand=brand, company=company)
    hf = hf_publisher(namespace="chatrlabs", company=company, confirmed=True)
    models.PostBrand.objects.create(post=post, brand=brand)
    [record] = data["chatr"]["receipt"]["release_records"]
    name = "Qwen Image 2.1 Uncensored"
    repo = record["candidate_repo_id"]
    runner._targeted_extraction_calls["model_release_extraction"] = lambda *_: {"records": [record]}
    runner._run_post_fetch([], run_id="source-paired-repo")
    [saved] = read_publication_findings(post.pk)
    assert saved["finding"]["observed_name"] == name
    job_links = models.EventDossierClaimCollectionJob.objects.filter(claim_id=saved["anchor_claim_id"])
    assert list(job_links.values_list("job__targets__native_identifier", flat=True)) == [repo]

    if not native_first:
        assert drain_posts(post_ids=[post.pk], classified_only=True)["processed"] == 1
    payload = {
        "id": repo, "author": "chatrlabs", "private": False,
        "sha": "ace1100dcde7bf4eb06add6ae11ce4f43a11ddfe", "_id": "6b0400ad0d321c6d6c870687",
        "createdAt": "2026-11-23T09:00:29.000Z", "likes": 472, "downloads": 4711,
    }

    def response(request):
        assert request.url.path == f"/api/models/{repo}"
        return httpx.Response(200, json=payload)

    with httpx.Client(transport=httpx.MockTransport(response)) as client:
        result = drain_due_hf_acquisitions(client=client, execute=True)
    assert result["selected"] == 1, result
    [capture] = result["jobs"]
    assert capture["outcome"] == "found", json.dumps(capture)
    assert capture["integration"]["status"] == "complete", json.dumps(capture)
    if native_first:
        assert drain_posts(post_ids=[post.pk], classified_only=True)["processed"] == 1
    product = models.PostBrandProduct.objects.get(post=post).product
    assert product.repo_id == repo, (result, list(models.Product.objects.values("id", "repo_id", "brand_id")),
        models.PostBrandProduct.objects.get(post=post).source_evidence)
    assert models.Product.objects.filter(repo_id=repo).count() == 1
    assert not models.Product.objects.filter(display_name=name).exclude(pk=product.pk).exists()
    assert models.CollectionObservation.objects.filter(
        source_identifier=repo, product=product, projection_kind="hf-release-exact-v1",
    ).exists()
    mapping = models.SourceSubjectMapping.objects.get(purpose="catalog", external_identifier=repo)
    assert mapping.subject.product_id == product.product_key
    assert mapping.publisher_account_id == hf.account_id

    publisher_job = models.CollectionJob.objects.get(targets__target_role="publisher_socials")
    assert publisher_job.state == "ready"
    assert not publisher_job.runs.exists()

    def publisher_response(request):
        if request.url.path == "/api/organizations/chatrlabs/socials":
            return httpx.Response(200, json={"org": "chatrlabs", "socialHandles": {"twitter": "chatrlabs"}})
        if request.url.path == f"/api/models/{repo}":
            return httpx.Response(200, json=payload)
        assert request.url.path in {"/api/collections", f"/{repo}/raw/{payload['sha']}/README.md"}
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(publisher_response)) as client:
        followup = drain_due_hf_acquisitions(client=client, execute=True)
    [publisher_run] = [row for row in followup["jobs"] if row["job_id"] == str(publisher_job.pk)]
    assert publisher_run["outcome"] == "found"


def test_extractor_candidate_cannot_queue_a_comparator_link(pulse_loop3_trial):
    data, insert, runner, _, _ = pulse_loop3_trial
    post = insert("chatr")
    [record] = deepcopy(data["chatr"]["receipt"]["release_records"])
    first = "Introducing Image Studio, a new image model based on Qwen 2.1."
    post.text = first + "\nBase repository: " + post.text.splitlines()[-1].removeprefix("🔗 ")
    post.save(update_fields=["text"])
    record.update(model_name="Image Studio", source_excerpt=first)
    runner._targeted_extraction_calls["model_release_extraction"] = lambda *_: {"records": [record]}
    runner._run_post_fetch([], run_id="unrelated-comparator-repo")
    [saved] = read_publication_findings(post.pk)
    assert saved["finding"]["observed_name"] == "Image Studio"
    assert not saved["finding"].get("candidate_repo_id")
    assert not models.EventDossierClaimCollectionJob.objects.filter(claim_id=saved["anchor_claim_id"]).exists()


def test_guide_only_statement_does_not_create_a_second_model(pulse_loop3_trial):
    _, insert, runner, _, _ = pulse_loop3_trial
    post = insert("viggle")
    launch = "Kling 4.0 launched Oct 15"
    guide = "the official Image 4.0 guide is live"
    post.text = f'Still seeing “Kling 3.0” or “Image 4.0 coming soon” in AI guides? {launch}; {guide}.'
    post.save(update_fields=["text"])
    common = {"novelty": "new_release", "publisher_relation": "source_author", "categories": ["model-other"],
              "release_precision": "day", "release_value": "2024-10-15"}
    records = [
        {**common, "model_name": "Kling 4.0", "source_excerpt": launch},
        {**common, "model_name": "Image 4.0", "source_excerpt": guide},
        {**common, "model_name": "Image 4.0 guide", "source_excerpt": guide, "categories": ["other"]},
    ]
    runner._targeted_extraction_calls["model_release_extraction"] = lambda *_: {"records": records}
    runner._run_post_fetch([], run_id="kling-guide-separate-from-model")
    saved = [row["finding"] for row in read_publication_findings(post.pk)]
    assert {(row["observed_name"], row["category"]) for row in saved} == {
        ("Kling 4.0", "model-other"), ("Image 4.0 guide", "other"),
    }
    model = next(row for row in saved if row["observed_name"] == "Kling 4.0")
    assert not model.get("issuer_evidence")
    assert model["assertions"][0]["effective_date"] is None


@pytest.mark.parametrize("empty", [False, True])
def test_compressed_enrichment_wakes_recovery_only_for_published_model(monkeypatch, settings, tmp_path, empty):
    from monitor import pulse_control
    from monitor.tasks import recover_due_product_releases

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    pulse_control.initialize(directory=tmp_path, state="running", actor="fixture", reason="test")
    state, runner, _ = setup_cycle(monkeypatch, empty=empty)
    runner.cycle_kind = "enrichment"
    wakes = []

    def dispatch(**options):
        assert not connection.in_atomic_block
        assert read_publication_findings(state.pk)
        wakes.append(options)

    monkeypatch.setattr(recover_due_product_releases, "apply_async", dispatch)
    result = runner._run_post_fetch([], run_id="compressed-enrichment-wakeup")
    if empty:
        assert read_publication_findings(state.pk) == ()
        assert not wakes
    else:
        assert read_publication_findings(state.pk)
        assert result["product_release_acquisition_dispatch"]["status"] == "scheduled"
        assert len(wakes) == 1
        runner._run_post_fetch([], run_id="compressed-enrichment-idle")
        assert len(wakes) == 1


@pytest.mark.parametrize("has_launch", [False, True])
def test_compressed_worker_preserves_referral_feed_without_promoting_it_to_a_release(
    monkeypatch, has_launch,
):
    from tests.test_compressed_classifier import referral_case

    state, runner, transport = setup_cycle(monkeypatch, sentinel=True)
    sample, transport.document, choices = referral_case(has_launch)
    state.post.text = sample["state"]["source_text"]
    state.post.lang = state.post.lang_detected = "ja"
    state.post.save(update_fields=["text", "lang", "lang_detected"])
    runner.cycle_kind = "enrichment"
    original = transport.messages_create

    def respond(**kwargs):
        if kwargs["model"].startswith("deepseek"):
            return original(**kwargs)
        return answers(json.loads(kwargs["messages"][0]["content"]),
                       positive_keys={"relevant", "target_pitch"}, choices=choices)

    monkeypatch.setattr(transport, "messages_create", respond)
    runner._run_post_fetch([], run_id="compressed-referral")
    state.refresh_from_db()
    assert state.classification_status == "succeeded"
    assert models.PostBrandSignal.objects.filter(
        post_id=state.pk, post_type_id="advertising_marketing",
    ).exists()
    findings = read_publication_findings(state.pk)
    assert [row["finding"]["observed_name"] for row in findings] == (["Muse"] if has_launch else [])
    assert models.EventDossierSource.objects.filter(post_id=state.pk).exists() is has_launch
    assert not models.Product.objects.exists()
    assert not models.CollectionJob.objects.filter(operation="release_acquisition").exists()


@pytest.mark.parametrize(("name", "text", "excerpt", "assertion", "has_release"), [
    (
        "Bonsai 3",
        "@KavinAIReal Or.... Just wait until Prism LLM makes Bonsai 3 (from qwen 4) and use 10gb card",
        "Just wait until Prism LLM makes Bonsai 3 (from qwen 4) and use 10gb card",
        "A user suggests waiting until Prism LLM makes Bonsai 3 from qwen 4, implying a future model release, though it is speculative.",
        False,
    ),
    (
        "Kimi K3.1",
        "@SelfHostedSI @deepseek_ai @Blackwellboy @ashxhart @bertholomusai Holy f*ck dude, insane setup. Aren't you able to run a quantised version of Kimi K3.1? Or at least GLM-5.3 full at a really good tok/s?",
        "a quantised version of Kimi K3.1",
        "A quantised version of Kimi K3.1 is mentioned as a hypothetical possibility.",
        False,
    ),
    (
        "Qwen4",
        "Qwen4 is rolling out on invitation.",
        "Qwen4 is rolling out on invitation.",
        "Qwen4 is reaching invited users.",
        True,
    ),
    (
        "Qwen4",
        "I can confirm Qwen4 is now available. Are you able to run Qwen4?",
        "Are you able to run Qwen4?",
        "The poster asks about running Qwen4.",
        True,
    ),
], ids=["wait-for-bonsai", "existing-kimi-use", "pending-rollout", "release-and-usage-question"])
def test_compressed_worker_distinguishes_discussion_from_pending_release(
    monkeypatch, name, text, excerpt, assertion, has_release,
):
    from tests.test_compressed_classifier import extraction

    state, runner, transport = setup_cycle(monkeypatch, sentinel=True)
    state.post.text = text
    state.post.save(update_fields=["text"])
    runner.cycle_kind = "enrichment"
    transport.document = extraction()
    transport.document["entities"] = [{"name": name, "source": "post", "evidence": excerpt}]
    finding, = transport.document["release_findings"]["findings"]
    finding.update(observed_name=name, novelty="unresolved")
    finding["assertions"][0].update(
        claim_kind="release_signal", access_channel=None, source_excerpt=excerpt, assertion_text=assertion,
    )
    original = transport.messages_create

    def respond(**kwargs):
        if kwargs["model"].startswith("deepseek"):
            return original(**kwargs)
        return answers(
            json.loads(kwargs["messages"][0]["content"]),
            positive_keys={"relevant"},
            choices={"release:0:novelty": "unresolved"},
        )

    monkeypatch.setattr(transport, "messages_create", respond)
    runner._run_post_fetch([], run_id="compressed-discussion")
    state.refresh_from_db()
    assert state.classification_status == "succeeded"
    assert bool(read_publication_findings(state.pk)) is has_release
    assert models.EventDossierSource.objects.filter(post_id=state.pk).exists() is has_release
    assert not models.CollectionJob.objects.filter(operation="release_acquisition").exists()


@pytest.mark.parametrize("source_kind", ["usage", "translated_usage", "weights_release", "both", "quoted_launch"])
def test_compressed_worker_does_not_turn_personal_inference_into_weights_delivery(monkeypatch, source_kind):
    from core.pulse_readers import release_page

    name = "Deepseek v4.1 flash"
    usage = "我记住了 Deepseek v4.1 flash 10.17 的每一个权重，并且正在以每秒 500 个 token 的速度积极进行推理"
    translated = "I memorized every weight of Deepseek v4.1 flash and am running inference at 500 tokens per second."
    delivery = "DeepSeek 已放出 Deepseek v4.1 flash 的模型权重。"
    excerpt = translated if source_kind == "translated_usage" else delivery if source_kind == "weights_release" else usage
    text = excerpt
    if source_kind == "usage":
        text += "\n\n你做什么都无法阻止我"
    if source_kind == "both":
        text += "\n\n" + delivery

    state, runner, transport = setup_cycle(monkeypatch, sentinel=True, post_id="2127468658251468923")
    state.post.text = text
    state.post.author_handle = "JJBondBuilds"
    state.post.tweet_url = f"https://x.com/JJBondBuilds/status/{state.pk}"
    if source_kind == "quoted_launch":
        state.post.is_quote = True
        state.post.quoted_text = delivery
    state.post.save(update_fields=["text", "author_handle", "tweet_url", "is_quote", "quoted_text"])
    finding, = transport.document["release_findings"]["findings"]
    finding.update(observed_name=name, version="v4.1", variant="flash", novelty="availability_update")
    transport.document["entities"] = []
    assertion = finding["assertions"][0]
    assertion.update(
        claim_kind="release_signal", access_channel="weights", source_excerpt=excerpt,
        assertion_text=(
            "Source claims to have memorized the weights of Deepseek v4.1 flash 10.17 and is actively "
            "inferring with them at 500 tokens per second, implying access to the model's parameters."
            if source_kind != "weights_release" else "DeepSeek released the model weights."
        ),
    )
    original = transport.messages_create

    def respond(**kwargs):
        if kwargs["model"].startswith("deepseek"):
            return original(**kwargs)
        return answers(
            json.loads(kwargs["messages"][0]["content"]),
            positive_keys={"relevant", "type:hands_on_usage"},
            choices={"release:0:novelty": "availability_update"},
        )

    monkeypatch.setattr(transport, "messages_create", respond)
    runner.cycle_kind = "enrichment"
    runner._run_post_fetch([], run_id="compressed-weights-use")
    state.refresh_from_db()
    assert state.classification_status == "succeeded"
    assert models.PostBrandSignal.objects.filter(post_id=state.pk, post_type_id="hands_on_usage").exists()
    has_release = source_kind in {"weights_release", "both", "quoted_launch"}
    expected = [name] if has_release else []
    selected = read_publication_findings(state.pk)
    assert [row["finding"]["observed_name"] for row in selected] == expected
    assert models.EventDossierSource.objects.filter(post_id=state.pk).exists() is has_release
    assert [row["name"] for row in release_page()["entries"]] == expected
    assert not models.EventDossierClaimCollectionJob.objects.exists()
    assert not models.MetricValue.objects.exists()


@pytest.mark.parametrize(("novelty", "publisher", "stale_intake", "metadata_failure", "slow_recovery"), [
    ("new_release", "Qwen", False, False, False),
    ("availability_update", "Qwen", False, False, False),
    ("availability_update", "Qwen", False, True, False),
    ("availability_update", "Qwen", True, False, False),
    ("availability_update", "Another Lab", False, False, False),
    ("new_release", "Qwen", False, False, True),
    pytest.param("new_release", "Qwen", False, False, "one-second", id="exact-capture-before-deadline"),
    ("availability_update", "Qwen", True, False, True),
    ("availability_update", "Another Lab", False, False, True),
])
def test_cited_model_resolves_the_exact_target_used_by_ordinary_acquisition(
    monkeypatch, settings, tmp_path, novelty, publisher, stale_intake, metadata_failure, slow_recovery, request,
):
    import time
    from urllib.parse import urlsplit

    import httpx
    from django.core.cache.backends.locmem import LocMemCache
    from playwright.sync_api import expect, sync_playwright

    from core import product_release_acquisition
    from core.benchmark_attribution import USES
    from core.benchmark_metric_identity import register_definitions
    from core.release_chart_collection import collect_due_release_metrics
    from monitor import pulse_control, single_brand_chart
    from monitor.tasks import acquire_product_release, recover_due_product_releases
    from tests.test_benchmark_use_policy import decision

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    acquisition, recovery = [], []
    monkeypatch.setattr(acquire_product_release, "apply_async", lambda **message: acquisition.append(message))
    monkeypatch.setattr(recover_due_product_releases, "apply_async", lambda **message: recovery.append(message))
    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    pulse_control.initialize(directory=tmp_path, state="running", actor="fixture", reason="test")
    models.DataSource.objects.get_or_create(
        pk="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption"},
    )
    state, runner, transport = setup_cycle(monkeypatch, post_id="1234567890123456789")
    account = models.Account.objects.create(data_source_id="hf", external_identifier="Qwen")
    role, _ = models.Role.objects.get_or_create(key="official")
    models.BrandAccount.objects.create(brand_id="qwen", account=account, role=role)
    source = (f"{publisher} released Qwen4." if novelty == "new_release"
              else f"{publisher} made Qwen4 weights available.")
    state.post.text = source + " https://huggingface.co/Qwen/Qwen4"
    reporter = models.Account.objects.create(author_id="123456789", handle="ModelReporter")
    state.post.author = reporter
    state.post.author_handle = reporter.handle
    state.post.tweet_url = f"https://x.com/{reporter.handle}/status/{state.pk}"
    state.post.save(update_fields=["text", "author", "author_handle", "tweet_url"])
    transport.document["entities"][0]["evidence"] = source
    finding = transport.document["release_findings"]["findings"][0]
    finding["assertions"][0]["source_excerpt"] = source
    finding["issuer_evidence"] = {
        "relation": "attributed_party", "source_locator": "post",
        "source_excerpt": source, "observed_name": publisher,
    }

    original = transport.messages_create

    def classify(**kwargs):
        if kwargs["model"].startswith("deepseek"):
            return original(**kwargs)
        response = answers(json.loads(kwargs["messages"][0]["content"]), choices={"release:0:novelty": novelty})
        response["answers"]["release:0:issuer_supported"]["noul"] = 0.9
        return response

    monkeypatch.setattr(transport, "messages_create", classify)
    runner.cycle_kind = "enrichment"
    runner._run_post_fetch([], run_id="source-bound-target")
    saved, = read_publication_findings(state.pk)
    assert saved["finding"]["candidate_repo_id"] == "Qwen/Qwen4"
    assert not models.Product.objects.filter(repo_id="Qwen/Qwen4").exists()
    request_urls = []

    def respond(request):
        request_urls.append(request.url.path)
        return httpx.Response(200, json={
            "id": "Qwen/Qwen4", "author": "Qwen", "createdAt": "2026-11-29T10:00:00.000Z",
            "private": False, "disabled": False, "_id": "0123456789abcdef01234567",
        })

    # The periodic sweep exercises the slow unscoped lane. Publication can
    # also wake just this dossier while the global acquisition queue is busy.
    [scoped] = [m for m in recovery if m.get("kwargs", {}).get("dossier_ids")]
    assert scoped["kwargs"]["dossier_ids"] == [saved["dossier_id"]]
    [message] = [m for m in recovery if not m.get("kwargs", {}).get("dossier_ids")] if slow_recovery else acquisition
    recovery.clear()  # Measure the new wake from the worker completing capture.
    if stale_intake:
        models.Post.objects.filter(pk=state.pk).update(fetched_at=timezone.now() - timedelta(minutes=16))
    if metadata_failure:
        def fail_metadata_registration(*args, **kwargs):
            raise ValueError("expanded metadata registration unavailable")

        monkeypatch.setattr(product_release_acquisition, "queue_hf_expanded_capture", fail_metadata_registration)
    settings.BENCHMARK_COLLECTION_ENABLED = True
    actual_client = httpx.Client
    with monkeypatch.context() as provider:
        provider.setattr(httpx, "Client", lambda **kwargs: actual_client(
            transport=httpx.MockTransport(respond), **kwargs,
        ))
        if slow_recovery:
            real_monotonic = time.monotonic
            started_at = real_monotonic()
            after_capture = None
            drain = product_release_acquisition.drain_due_hf_acquisitions

            def drain_then_expire(**kwargs):
                nonlocal after_capture
                assert kwargs.get("job_ids") is None
                result = drain(**kwargs)
                after_capture = started_at + (98.5 if slow_recovery == "one-second" else 100)
                return result

            provider.setattr(time, "monotonic", lambda: real_monotonic() if after_capture is None else after_capture)
            provider.setattr(product_release_acquisition, "drain_due_hf_acquisitions", drain_then_expire)
            result = recover_due_product_releases.run(**message.get("kwargs", {}))
            assert result["chart_metrics"] == {"status": "deferred", "requests": 0}
        else:
            result = acquire_product_release.run(**message["kwargs"])

    assert result["jobs"][0]["integration"]["status"] == ("pending" if metadata_failure else "complete")
    assert request_urls == ["/api/models/Qwen/Qwen4"]
    product = models.Product.objects.get(repo_id="Qwen/Qwen4")
    assert models.EventDossierClaim.objects.filter(
        event_dossier_source__post_id=state.pk, reported_product=product,
        scope_key__startswith="pulse-event-member-v1:",
    ).exists() is (publisher == "Qwen")
    assert models.SourceSubjectMapping.objects.filter(
        source_id="hf", normalized_identifier="qwen/qwen4",
        subject__product=product, publisher_account=account,
    ).exists() is (publisher == "Qwen")

    assert len(recovery) == int(publisher == "Qwen" and not stale_intake)
    if stale_intake:
        return
    register_definitions(sources={"hf"})
    source = models.DataSource.objects.get(pk="hf")
    source.enabled = True
    source.metadata["use_policy"] = {use: decision() for use in USES}
    source.save(update_fields=["enabled", "metadata"])

    def metric_response(request):
        assert publisher == "Qwen", "Conflicting issuer must stay pending"
        if "downloads" in request.url.params.get_list("expand"):
            assert request.url.path == "/api/models/Qwen/Qwen4"
            return httpx.Response(200, json={"id": "Qwen/Qwen4", "downloads": 0})
        return httpx.Response(404)  # Additional optional metadata is unavailable in this replay.

    if recovery:
        [wake] = recovery
        with monkeypatch.context() as provider:
            provider.setattr(httpx, "Client", lambda **kwargs: actual_client(
                transport=httpx.MockTransport(metric_response), **kwargs,
            ))
            measured = recover_due_product_releases.run(**wake.get("kwargs", {}))["chart_metrics"]
    else:
        with httpx.Client(transport=httpx.MockTransport(metric_response)) as client:
            measured = collect_due_release_metrics(client=client)

    assert measured["applied"] == int(publisher == "Qwen"), measured
    values = models.MetricValue.objects.filter(
        observation__mapping__subject__product=product, source_metric__metric_key="downloads",
    )
    if publisher == "Qwen":
        value = values.get()
        assert value.integer_value == 0
        assert state.post.fetched_at <= value.observation.observed_at <= (
            state.post.fetched_at + timedelta(minutes=15)
        )
        settings.SECURE_SSL_REDIRECT = False
        server = request.getfixturevalue("live_server")
        monkeypatch.setattr(single_brand_chart, "cache", LocMemCache("source-bound-model", {}))

        with sync_playwright() as driver:
            browser = driver.chromium.launch(headless=True)
            page = browser.new_page()
            page.route("**/*", lambda route: route.continue_() if (
                urlsplit(route.request.url).netloc == urlsplit(server.url).netloc
            ) else route.abort())
            page.goto(f"{server.url}/pulse?locale=en")
            card = page.locator(".release-card").filter(has=page.get_by_role("heading", name="Qwen4", exact=True))
            with page.expect_response(lambda reply: "/general/chart/?" in reply.url) as received:
                card.get_by_role("link", name="View chart").click()
            assert received.value.status == 200, received.value.text()
            body = received.value.json()
            assert body["product"]["key"] == str(product.product_key)
            [reading] = [item for item in body["latest_observations"] if item["value_id"] == value.pk]
            assert reading["value"] == "0"
            expect(page.locator("#ce-latest-values").get_by_text(
                f"{reading['label']}: 0 {reading['unit']}", exact=False,
            )).to_be_visible()
            browser.close()
    else:
        assert not values.exists()


@pytest.mark.parametrize("environment", ["staging", "production"])
def test_compressed_worker_saves_independent_valid_siblings(monkeypatch, caplog, environment):
    import hashlib

    from tests.test_compressed_classifier import sibling_findings_case

    monkeypatch.setenv("X_MONITOR_DEPLOYMENT_ENVIRONMENT", environment)
    state, runner, transport = setup_cycle(monkeypatch)
    sample, transport.document = sibling_findings_case()
    discussion = "Someone asked whether Qwen4 Ultra exists."
    state.post.text = sample["state"]["source_text"] + " " + discussion
    state.post.save(update_fields=["text"])
    runner.cycle_kind = "enrichment"
    findings = transport.document["release_findings"]["findings"]
    unannounced = deepcopy(findings[0])
    unannounced["observed_name"] = "Qwen4 Ultra"
    unannounced["assertions"][0].update(source_excerpt=discussion, assertion_text=discussion)
    findings.append(unannounced)
    original = transport.messages_create

    def respond(**kwargs):
        if kwargs["model"].startswith("deepseek"):
            return original(**kwargs)
        return answers(
            json.loads(kwargs["messages"][0]["content"]),
            choices={"release:2:novelty": "nonrelease"},
        )

    monkeypatch.setattr(transport, "messages_create", respond)
    with caplog.at_level("INFO", logger="x_monitor.compressed_classifier"):
        runner._run_post_fetch([], run_id="compressed-release-siblings")

    assert {row["finding"]["observed_name"] for row in read_publication_findings(state.pk)} == {"Qwen4", "Qwen4 Lite"}
    assert models.EventDossierSource.objects.filter(post_id=state.pk).count() == 2
    assert models.EventDossierClaim.objects.filter(
        event_dossier_source__post_id=state.pk, scope_key__startswith="pulse-finding-v1:",
    ).count() == 2
    lines = [record.message for record in caplog.records if record.message.startswith("PULSE_RELEASE_STAGES ")]
    if environment == "production":
        assert not lines
        return
    [line] = lines
    receipt = json.loads(line.removeprefix("PULSE_RELEASE_STAGES "))
    assert receipt["post_id"] == state.pk
    assert receipt["run_id"] == "compressed-release-siblings"
    assert receipt["input_fingerprint"] == selected_release_revision(state.pk)["content_fingerprint"]
    assert receipt["selection"] == "completed"
    refs = [hashlib.sha256(json.dumps([name, "", ""]).encode()).hexdigest()[:16]
            for name in ("qwen4", "qwen4 lite", "qwen4 ultra")]
    assert receipt["extracted"] == {"count": 5, "offerings": [refs[0], refs[0], refs[1], refs[1], refs[2]]}
    assert receipt["validated"] == {"count": 3, "offerings": refs}
    assert receipt["selected"] == {"count": 2, "offerings": refs[:2]}
    assert discussion not in line


@pytest.mark.parametrize(
    "case_name, field, expected_reason",
    [
        ("step5", "issuer_evidence", "issuer_author_is_not_primary_source"),
        ("seed-audio", "family_evidence", "family_evidence_not_supplied"),
        ("seed-audio", "lineage_evidence", "lineage_names_not_supplied"),
    ],
)
def test_compressed_worker_keeps_release_when_optional_evidence_fails(
    monkeypatch, caplog, case_name, field, expected_reason,
):
    from core.pulse_readers import release_page

    if case_name == "step5":
        name, companion = "Step 5", "HungerG"
        earlier = "If you tried HungerG in Qoder, you got an early look at Step 5."
        launch = "Our latest flagship for agentic work is now live across Qoder. Pick Step 5 in the model selector."
        quote = "Step 5 from @StepFun_ai launches first in Qoder, live today."
    else:
        name, companion = "Seed Audio 1.5", "Seed TTS 3.0"
        launch = "Seed Audio 1.5 Launched on Dreamina!"
        earlier = "Seed TTS 3.0 also brings 100+ languages and 1,000+ voices for expressive AI voice generation."
        quote = None

    monkeypatch.setenv("X_MONITOR_DEPLOYMENT_ENVIRONMENT", "staging")
    post_id = "2127465432810402183" if case_name == "step5" else "2127468009363329503"
    state, runner, transport = setup_cycle(monkeypatch, sentinel=True, post_id=post_id)
    state.post.text = f"{earlier}\n\n{launch}"
    state.post.is_quote = bool(quote)
    state.post.quoted_text = quote
    state.post.save(update_fields=["text", "is_quote", "quoted_text"])
    runner.cycle_kind = "enrichment"

    def report(observed_name, excerpt):
        row = deepcopy(extraction()["release_findings"]["findings"][0])
        row.update(observed_name=observed_name, category=None)
        row["assertions"][0].update(
            claim_kind="release_report", access_channel=None, source_excerpt=excerpt, assertion_text=excerpt,
        )
        return row

    primary = report(name, launch)
    supporting = report(companion, earlier)
    if case_name == "seed-audio":
        primary["version"], supporting["version"] = "1.5", "3.0"
    unsupported_excerpt = "An unrelated sentence that is absent from the post."
    optional = {
        "issuer_evidence": {
            "relation": "source_author", "observed_name": "StepFun_ai",
            "source_locator": "context_0", "source_excerpt": quote,
        },
        "family_evidence": {
            "name": "Seed Audio", "source_locator": "post", "source_excerpt": unsupported_excerpt,
        },
        "lineage_evidence": [{
            "relationship_kind": "new_version", "parent_observed_name": companion,
            "source_locator": "post", "source_excerpt": launch,
        }],
    }
    primary[field] = optional[field]
    transport.document["entities"] = []
    unsupported = report("Unsupported Model", unsupported_excerpt)
    unsupported["family_evidence"] = optional["family_evidence"]
    missing_passage = report("Missing Passage Model", launch)
    missing_passage["assertions"][0]["source_locator"] = "missing_passage"
    transport.document["release_findings"]["findings"] = [primary, supporting, unsupported, missing_passage]
    original = transport.messages_create

    def respond(**kwargs):
        if kwargs["model"].startswith("deepseek"):
            return original(**kwargs)
        return answers(json.loads(kwargs["messages"][0]["content"]))

    monkeypatch.setattr(transport, "messages_create", respond)
    with caplog.at_level("INFO", logger="x_monitor.compressed_classifier"):
        runner._run_post_fetch([], run_id="compressed-release-valid-core")

    rows = {row["finding"]["observed_name"]: row["finding"] for row in read_publication_findings(state.pk)}
    assert set(rows) == {name, companion}
    assert not rows[name].get(field)
    assert rows[name]["assertions"][0]["source_excerpt"] == launch
    assert rows[name]["brand_id"] is None
    card = next(entry for entry in release_page()["entries"] if entry["name"] == name)
    assert card["product_key"] is None
    assert card["timeline_date"] is None
    [line] = [record.message for record in caplog.records if record.message.startswith("PULSE_RELEASE_STAGES ")]
    receipt = json.loads(line.removeprefix("PULSE_RELEASE_STAGES "))
    # The same offering references appeared in the failed staging validation.
    refs = (["8dd086e440aea921", "0834f675425da5a8"] if case_name == "step5"
            else ["0ff61299fde8ac9d", "d52f348db7bc766c"])
    assert receipt["selected"] == {"count": 2, "offerings": refs}
    assert receipt["validation_issues"] == [
        {"index": 0, "discarded_optional": {field: expected_reason}},
        {"index": 2, "rejected": "finding_excerpt_mismatch"},
        {"index": 3, "rejected": "finding_passage_not_supplied"},
    ]
    assert receipt["input_fingerprint"] == selected_release_revision(state.pk)["content_fingerprint"]
    assert unsupported_excerpt not in line


@pytest.mark.parametrize("category", ["model-llm", "other"])
def test_ordinary_recovery_keeps_classified_assertions_from_becoming_name_searches(
    monkeypatch, settings, tmp_path, category,
):
    import httpx

    from core.pulse_readers import release_page
    from monitor import pulse_control
    from monitor.tasks import recover_due_product_releases

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    settings.BENCHMARK_COLLECTION_ENABLED = False
    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    pulse_control.initialize(directory=tmp_path, state="running", actor="fixture", reason="test")
    wakes = []
    monkeypatch.setattr(recover_due_product_releases, "apply_async", lambda **message: wakes.append(message))
    models.DataSource.objects.get_or_create(
        pk="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption"},
    )
    state, runner, transport = setup_cycle(monkeypatch)
    announcement = "Announcing Qwen4"
    state.post.text = announcement
    state.post.save(update_fields=["text"])
    transport.document["entities"][0]["evidence"] = announcement
    finding, = transport.document["release_findings"]["findings"]
    finding["assertions"][0].update(
        claim_kind="release_report", source_excerpt=announcement, assertion_text=announcement, access_channel=None,
    )
    original = transport.messages_create

    def classify(**kwargs):
        if kwargs["model"].startswith("deepseek"):
            return original(**kwargs)
        return answers(
            json.loads(kwargs["messages"][0]["content"]),
            choices={"release:0:category": category},
        )

    monkeypatch.setattr(transport, "messages_create", classify)
    runner.cycle_kind = "enrichment"
    runner._run_post_fetch([], run_id="source-without-provider-target")
    [selected] = read_publication_findings(state.pk)
    assert selected["finding"]["category"] == category
    assert not models.CollectionJob.objects.filter(targets__target_role="name_search").exists()
    requested = []
    client = httpx.Client

    def provider(request):
        requested.append(request.url.path)
        return httpx.Response(200, json=[])

    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(provider), **kwargs))
    if category == "model-llm":
        [wake] = wakes
        recover_due_product_releases.run(**wake.get("kwargs", {}))
    else:
        assert not wakes
        recover_due_product_releases.run()  # The recurring recovery wake also sees non-model dossiers.
    assert not models.CollectionJob.objects.filter(targets__target_role="name_search").exists()
    assert requested == []
    assert selected["dossier_id"] in {str(entry["id"]) for entry in release_page()["entries"]}

    if category == "model-llm":
        from core.product_release_acquisition import (
            drain_due_hf_acquisitions,
            link_claim_to_job,
            queue_hf_name_search,
        )
        from core.product_release_dossiers import record_release_report

        legacy_post = models.Post.objects.create(tweet_id="older-report", text=announcement)
        dossier, _, _ = record_release_report(
            post=legacy_post, record={"model_name": announcement}, observed_name=announcement,
            release_identity="older-release", source_url=None, maturity_code="unknown",
            release_value=None, release_precision="unknown", extraction_version="legacy-fixture",
            brand=models.Brand.objects.get(pk="qwen"),
        )
        legacy_claim = models.EventDossierClaim.objects.get(
            event_dossier_source__event_dossier=dossier, claim_kind_reference__code="release_report",
        )
        legacy_job = queue_hf_name_search(legacy_claim.pk)
        [assertion] = models.EventDossierClaim.objects.filter(
            event_dossier_source__post_id=state.pk, scope_key__startswith="pulse-assertion-v1:",
        )
        link_claim_to_job(assertion.pk, legacy_job.pk)  # Reproduce the earlier sweep’s durable link.
        legacy_job.dossier_claim_links.filter(claim=legacy_claim).delete()
        with httpx.Client() as recovery_client:
            assert drain_due_hf_acquisitions(client=recovery_client, execute=True)["selected"] == 0
            assert requested == []
            link_claim_to_job(legacy_claim.pk, legacy_job.pk)
            assert drain_due_hf_acquisitions(client=recovery_client, execute=True)["selected"] == 1
        assert requested == ["/api/models"]

@pytest.mark.parametrize("application_vote,category", [(0.9, "other"), (0.5, None), (None, None)])
def test_compressed_feed_keeps_application_release_and_separate_audio_model(
    monkeypatch, application_vote, category,
):
    from core import product_release_acquisition
    from core.pulse_readers import release_page

    application = (
        "Tencent unveiled Chatterfly, which turns speech into text and can also rewrite, translate, and draft. "
        "Tencent’s site lists it as a limited beta."
    )
    model = "Tencent also released the VoiceMatrix audio model as downloadable weights."
    state, runner, transport = setup_cycle(monkeypatch, sentinel=True)
    state.post.text = application + "\n" + model
    state.post.save(update_fields=["text"])
    application_finding = transport.document["release_findings"]["findings"][0]
    application_finding.update(observed_name="Chatterfly", category="model-other")
    application_finding["assertions"][0].update(
        claim_kind="announcement", access_channel=None, assertion_text=application, source_excerpt=application,
    )
    model_finding = deepcopy(application_finding)
    model_finding.update(observed_name="VoiceMatrix")
    model_finding["assertions"][0].update(assertion_text=model, source_excerpt=model)
    transport.document["release_findings"]["findings"].append(model_finding)
    transport.document["entities"] = [
        {"name": name, "source": "post", "evidence": excerpt}
        for name, excerpt in (("Chatterfly", application), ("VoiceMatrix", model))
    ]
    original = transport.messages_create

    def classify(**kwargs):
        if kwargs["model"].startswith("deepseek"):
            return original(**kwargs)
        request = json.loads(kwargs["messages"][0]["content"])
        choices = {f"release:{index}:category": "model-other" for index in range(2)}
        result = answers(request, choices=choices)
        key = "release:0:application_supported"
        if key in result["answers"]:
            if application_vote is None:
                del result["answers"][key]
            else:
                result["answers"][key]["noul"] = application_vote
        return result

    queued = []
    queue = product_release_acquisition.queue_after_commit

    def track_model_queue(claim_id, **kwargs):
        from core.product_release_dossiers import _read_pulse_packet

        queued.append(_read_pulse_packet(models.EventDossierClaim.objects.get(pk=claim_id))["finding"]["observed_name"])
        return queue(claim_id, **kwargs)

    monkeypatch.setattr(product_release_acquisition, "queue_after_commit", track_model_queue)
    monkeypatch.setattr(transport, "messages_create", classify)
    runner.cycle_kind = "enrichment"
    runner._run_post_fetch([], run_id="application-or-model")

    state.refresh_from_db()
    assert state.classification_status == "succeeded"
    findings = {row["finding"]["observed_name"]: row["finding"]["category"]
                for row in read_publication_findings(state.pk)}
    assert findings == {"Chatterfly": category, "VoiceMatrix": "model-other"}
    cards = {row["name"]: row["category"] for row in release_page()["entries"]}
    assert cards == findings
    assert queued == ["VoiceMatrix"]

@pytest.mark.parametrize("missing", ["category", "issuer_supported"])
def test_compressed_worker_persists_supported_findings_with_optional_answer_missing(monkeypatch, missing):
    from core import product_release_acquisition
    from core.pulse_readers import release_page
    from tests.test_compressed_classifier import sibling_findings_case

    state, runner, transport = setup_cycle(monkeypatch, sentinel=True)
    sample, transport.document = sibling_findings_case()
    announcement = "Qwen released Qwen4 weights today."
    state.post.text = announcement + " " + sample["state"]["source_text"]
    state.post.save(update_fields=["text"])
    findings = transport.document["release_findings"]["findings"]
    first, lite = findings[0], findings[-1]
    findings[:] = [first, lite]
    first["assertions"][0].update(assertion_text=announcement, source_excerpt=announcement)
    first["issuer_evidence"] = {
        "relation": "attributed_party", "observed_name": "Qwen",
        "source_locator": "post", "source_excerpt": announcement,
    }
    original = transport.messages_create
    queued = []
    queue = product_release_acquisition.queue_after_commit

    def track_model_queue(claim_id, **kwargs):
        from core.product_release_dossiers import _read_pulse_packet

        queued.append(_read_pulse_packet(models.EventDossierClaim.objects.get(pk=claim_id))["finding"]["observed_name"])
        return queue(claim_id, **kwargs)

    def classify(**kwargs):
        if kwargs["model"].startswith("deepseek"):
            return original(**kwargs)
        result = original(**kwargs)
        if "release:0:issuer_supported" in result["answers"]:
            result["answers"]["release:0:issuer_supported"]["noul"] = 0.9
        result["answers"].pop(f"release:0:{missing}")
        return result

    monkeypatch.setattr(product_release_acquisition, "queue_after_commit", track_model_queue)
    monkeypatch.setattr(transport, "messages_create", classify)
    runner.cycle_kind = "enrichment"
    runner._run_post_fetch([], run_id="optional-release-evidence-missing")

    rows = {row["finding"]["observed_name"]: row["finding"]
            for row in read_publication_findings(state.pk) or ()}
    assert set(rows) == {"Qwen4", "Qwen4 Lite"}
    assert rows["Qwen4 Lite"]["category"] == "model-llm"
    assert rows["Qwen4"]["category"] == (None if missing == "category" else "model-llm")
    assert (rows["Qwen4"].get("issuer_evidence") is None) is (missing == "issuer_supported")
    assert {row["name"] for row in release_page()["entries"]} == set(rows)
    assert set(queued) == ({"Qwen4 Lite"} if missing == "category" else set(rows))

@pytest.mark.parametrize("shared", [False, True])
def test_compressed_worker_queues_distinct_links_for_each_supported_model(monkeypatch, shared):
    import httpx

    from core.product_release_acquisition import drain_due_hf_acquisitions

    state, runner, transport = setup_cycle(monkeypatch, sentinel=True, post_id="1234567890123456789")
    first = transport.document["release_findings"]["findings"][0]
    offerings = (("Qwen4", "Qwen/Qwen4"), ("Qwen4 Preview", "Qwen/Qwen4-Preview"))
    document = []
    for name, repo in offerings:
        finding = deepcopy(first)
        excerpt = f"We released {name} weights at https://huggingface.co/{repo}."
        finding["observed_name"] = name
        finding["assertions"][0].update(assertion_text=excerpt, source_excerpt=excerpt)
        document.append(finding)
    unrelated = deepcopy(first)
    unrelated["observed_name"] = "Qwen4 Mini"
    excerpt = "Qwen4 Mini is out. Compare it to https://huggingface.co/Qwen/Qwen4."
    unrelated["assertions"][0].update(source_excerpt=excerpt, assertion_text=excerpt)
    document.append(unrelated)
    if shared:
        competing = deepcopy(document[0])
        excerpt = "Qwen4 weights are available at https://huggingface.co/Qwen/Qwen4."
        competing["assertions"][0].update(assertion_text=excerpt, source_excerpt=excerpt)
        document.append(competing)
    state.post.text = "\n".join(row["assertions"][0]["source_excerpt"] for row in document)
    state.post.tweet_url = f"https://x.com/QwenOfficial/status/{state.pk}"
    state.post.save(update_fields=["text", "tweet_url"])
    transport.document["entities"] = []
    transport.document["release_findings"]["findings"] = document

    runner.cycle_kind = "enrichment"
    runner._run_post_fetch([], run_id="multi-offering-exact-links")

    selected = {row["finding"]["observed_name"]: row for row in read_publication_findings(state.pk)}
    assert set(selected) == {"Qwen4", "Qwen4 Preview", "Qwen4 Mini"}
    jobs = models.EventDossierClaimCollectionJob.objects.filter(
        claim__event_dossier_source__post_id=state.pk, job__operation="release_acquisition",
    )
    expected = offerings[1:] if shared else offerings
    assert set(jobs.values_list("job__targets__native_identifier", flat=True)) == {repo for _, repo in expected}
    assert jobs.values("job_id").distinct().count() == len(expected)
    anchors = jobs.filter(claim__scope_key__startswith="pulse-finding-v1:")
    from core.product_release_dossiers import _read_pulse_packet

    assert {_read_pulse_packet(row.claim)["finding"]["observed_name"] for row in anchors} == {name for name, _ in expected}
    for name, repo in expected:
        link = anchors.get(claim_id=selected[name]["anchor_claim_id"])
        assert link.job.targets.get().native_identifier == repo

    requested = []

    def metadata(request):
        if "blobs" not in request.url.params:
            return httpx.Response(404)
        repo = request.url.path.removeprefix("/api/models/")
        requested.append(repo)
        return httpx.Response(200, json={"id": repo})

    with httpx.Client(transport=httpx.MockTransport(metadata)) as provider:
        drain_due_hf_acquisitions(client=provider, limit=3, execute=True)
    assert sorted(requested) == sorted(repo for _, repo in expected)
    assert set(models.CollectionObservation.objects.filter(
        projection_kind="hf-release-exact-v1",
    ).values_list("source_identifier", flat=True)) == set(requested)
    assert not models.SourceSubjectMapping.objects.exists()



@pytest.mark.parametrize("legacy_backlog", [False, True])
def test_worker_gives_fresh_uncaptured_release_a_turn(monkeypatch, legacy_backlog):
    import httpx

    from core.product_release_acquisition import (
        drain_due_hf_acquisitions,
        link_claim_to_job,
        queue_hf_name_search,
    )
    from monitor.tasks import acquire_product_release, recover_due_product_releases

    monkeypatch.setattr(acquire_product_release, "apply_async", lambda **_: None)
    monkeypatch.setattr(recover_due_product_releases, "apply_async", lambda **_: None)
    models.DataSource.objects.get_or_create(
        pk="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption"},
    )
    older, runner, transport = setup_cycle(monkeypatch, sentinel=True, post_id="999999999999990001")
    models.Post.objects.filter(pk=older.pk).update(fetched_at=timezone.now() - timedelta(hours=1))
    template = deepcopy(transport.document["release_findings"]["findings"][0])

    def publish(post, names):
        findings = []
        for name in names:
            finding = deepcopy(template)
            statement = f"We released {name} weights at https://huggingface.co/Qwen/{name}."
            finding["observed_name"] = name
            finding["assertions"][0].update(assertion_text=statement, source_excerpt=statement)
            findings.append(finding)
        post.text = "\n".join(row["assertions"][0]["source_excerpt"] for row in findings)
        post.tweet_url = f"https://x.com/reporter/status/{post.pk}"
        post.save(update_fields=["text", "tweet_url"])
        transport.document["entities"] = []
        transport.document["release_findings"]["findings"] = findings
        runner.cycle_kind = "enrichment"
        runner._run_post_fetch([], run_id=f"ordinary-{post.pk}")
        return set(models.EventDossierClaimCollectionJob.objects.filter(
            claim__event_dossier_source__post_id=post.pk,
        ).values_list("job__targets__native_identifier", flat=True))

    assert publish(older.post, ("BacklogOne", "BacklogTwo", "BacklogThree")) == {
        "Qwen/BacklogOne", "Qwen/BacklogTwo", "Qwen/BacklogThree",
    }
    recent = models.Post.objects.create(tweet_id="999999999999990002", author_handle="reporter",
                                        lang="en", lang_detected="en")
    cycle._persist_attribution(recent, ["_unattributed"], [], allow_unattributed=True)
    models.PostEnrichmentState.objects.create(post=recent, translation_status="succeeded")
    if legacy_backlog:
        def report(post, name):
            dossier, _, _ = product_release_dossiers.record_release_report(
                post=post, record={"model_name": name}, observed_name=name,
                release_identity=name, source_url=None, maturity_code="unknown",
                release_value=None, release_precision="unknown", extraction_version="legacy-fixture",
            )
            return models.EventDossierClaim.objects.get(
                event_dossier_source__event_dossier=dossier, claim_kind_reference__code="release_report",
            )

        # Reproduce the links retained by the old sweep, using ordinary legacy jobs.
        assertion_post = models.Post.objects.create(tweet_id="retained-assertion", text="Announcing another model")
        assertion = report(assertion_post, "pulse-assertion-v1:retained")
        legacy_post = models.Post.objects.create(tweet_id="legacy-reports", text="Announcing models")
        models.Post.objects.filter(pk=legacy_post.pk).update(fetched_at=older.post.fetched_at - timedelta(hours=1))
        legacy_post.refresh_from_db()
        rejected = []
        for index in range(26):
            claim = report(legacy_post, f"Announcing LegacyModel{index}")
            job = queue_hf_name_search(claim.pk)
            link_claim_to_job(assertion.pk, job.pk)
            if index < 25:
                job.dossier_claim_links.filter(claim=claim).delete()
                rejected.append(job.pk)
            else:
                shared = job
    assert publish(recent, ("FreshOffering",)) == {"Qwen/FreshOffering"}

    requested = []

    def respond(request):
        if request.url.path == "/api/models":
            assert legacy_backlog
            requested.append(request.url.params["search"])
            return httpx.Response(200, json=[])
        repo = request.url.path.removeprefix("/api/models/")
        if "blobs" not in request.url.params:
            return httpx.Response(404)
        requested.append(repo)
        return httpx.Response(200, json={"id": repo})

    with httpx.Client(transport=httpx.MockTransport(respond)) as provider:
        drain_due_hf_acquisitions(client=provider, limit=3, execute=True)
        assert requested[0] == "Qwen/FreshOffering"
        assert sum(repo.startswith("Qwen/Backlog") for repo in requested) == 2
        if legacy_backlog:
            preview = drain_due_hf_acquisitions(client=provider, limit=100)
            assert preview["skipped_excluded"] == 0
            assert str(shared.pk) in {row["job_id"] for row in preview["jobs"]}
            assert not models.CollectionRun.objects.filter(job_id__in=rejected).exists()
            scoped = drain_due_hf_acquisitions(client=provider, limit=1, job_ids=[rejected[0]])
            assert scoped["selected"] == 0 and scoped["skipped_excluded"] == 1
            assert drain_due_hf_acquisitions(
                client=provider, job_ids=[shared.pk], execute=True,
            )["provider_calls"] == 1
            assert requested[-1] == shared.targets.get().native_identifier


@pytest.mark.parametrize("case_kind", [
    "weights", "comparison", "parent", "ambiguous", "wrong_repository",
    "clipped_comparison", "clipped_alternative", "after_sentence",
])
def test_sensenova_weights_report_uses_only_its_own_printed_repository(monkeypatch, case_kind):
    import httpx

    from core.product_release_acquisition import drain_due_hf_acquisitions

    repository = "sensenova/SenseNova-U1.6-8B-MoT"
    name = repository.split("/", 1)[1]
    weights = (
        f"Weights are on Hugging Face under Apache 2.0 ({repository}), with a GGUF build."
    )
    lite = "An API version (U1.6 Lite) is already inside SenseTime apps such as Raccoon Work and Seko."
    parent = models.Post.objects.create(
        tweet_id="2127387479896461498", text=lite + " " + weights,
        tweet_url="https://x.com/paperswithcodee/status/2127387479896461498",
    )
    state, runner, transport = setup_cycle(monkeypatch, sentinel=True, post_id="2127387482857587104")
    if case_kind == "comparison":
        weights = f"For comparison, the teacher weights are on Hugging Face ({repository})."
    elif case_kind == "ambiguous":
        weights = f"Weights are on Hugging Face ({repository}) or (OtherLab/{name})."
    primary_text = weights
    if case_kind == "clipped_comparison":
        primary_text = f"For comparison, the teacher {weights[0].lower() + weights[1:]}"
        weights = weights[0].lower() + weights[1:]
    elif case_kind == "clipped_alternative":
        weights = f"Weights are on Hugging Face ({repository})"
        primary_text = f"{weights} or (OtherLab/{name})."
    elif case_kind == "after_sentence":
        primary_text = f"The release is available. {weights}"
    post = state.post
    post.tweet_url = f"https://x.com/paperswithcodee/status/{post.pk}"
    post.in_reply_to_id = parent.pk
    post.text = (
        ("See the original post." if case_kind == "parent" else primary_text)
        + "\n\nCode: https://t.co/slQ3bQwecY"
    )
    post.entities = {"urls": [{
        "url": "https://t.co/slQ3bQwecY", "expanded_url": "https://github.com/OpenSenseNova/SenseNova-U1",
    }]}
    post.save(update_fields=["tweet_url", "in_reply_to_id", "text", "entities"])

    finding = transport.document["release_findings"]["findings"][0]
    companion = deepcopy(finding)
    finding.update(observed_name=name, novelty="availability_update", category="model-other")
    finding["assertions"][0].update(
        claim_kind="release_signal", assertion_text=weights, source_excerpt=weights,
        source_locator="context_0" if case_kind == "parent" else "post",
    )
    companion.update(observed_name="U1.6 Lite", novelty="availability_update", category="other")
    companion["assertions"][0].update(
        assertion_text=lite, source_excerpt=lite, source_locator="context_0", access_channel="api",
    )
    transport.document["entities"] = []
    transport.document["release_findings"]["findings"].append(companion)
    original = transport.messages_create

    def classify(**kwargs):
        if kwargs["model"].startswith("deepseek"):
            return original(**kwargs)
        request = json.loads(kwargs["messages"][0]["content"])
        return answers(request, choices={
            "release:0:novelty": "availability_update", "release:0:category": "model-other",
            "release:1:novelty": "availability_update", "release:1:category": "other",
        })

    monkeypatch.setattr(transport, "messages_create", classify)
    runner.cycle_kind = "enrichment"
    runner._run_post_fetch([], run_id="ordinary-sensenova-weights")

    findings = {row["finding"]["observed_name"]: row for row in read_publication_findings(post.pk)}
    assert set(findings) == {name, "U1.6 Lite"}
    claim = models.EventDossierClaim.objects.get(pk=findings[name]["anchor_claim_id"])
    assert claim.source_excerpt == weights
    exact = case_kind in {"weights", "wrong_repository", "after_sentence"}
    if exact:
        target = claim.collection_job_links.get().job.targets.get()
        assert target.native_identifier == repository and target.target_role == "exact_model"
        assert claim.source_locator == post.tweet_url
    else:
        assert not models.EventDossierClaimCollectionJob.objects.exists()
    assert not models.EventDossierClaim.objects.filter(scope_key__startswith="pulse-hf-source-link-v1:").exists()

    requested = []

    def provider(request):
        requested.append(request.url.path)
        identifier = "sensenova/SenseNova-U1.6-Lite" if case_kind == "wrong_repository" else repository
        return httpx.Response(200, json={"id": identifier, "downloads": 0})

    with httpx.Client(transport=httpx.MockTransport(provider)) as client:
        drain_due_hf_acquisitions(client=client, limit=1, execute=True)
    assert requested == ([f"/api/models/{repository}"] if exact else [])
    assert list(models.CollectionObservation.objects.filter(
        projection_kind="hf-release-exact-v1",
    ).values_list("source_identifier", flat=True)) == ([repository] if case_kind in {"weights", "after_sentence"} else [])
    assert not models.SourceSubjectMapping.objects.exists()
    assert not models.MetricValue.objects.exists()


@pytest.mark.parametrize("ownership_current", [True, False])
def test_later_printed_weights_report_reuses_independently_verified_product(
    monkeypatch, settings, tmp_path, ownership_current,
):
    import httpx

    from core.product_release_acquisition import drain_due_hf_acquisitions
    from core.pulse_readers import release_page
    from core.release_chart_collection import collect_due_release_metrics
    from core.release_chart_handoff import resolve_pulse_chart_release
    from monitor import pulse_control
    from monitor.tasks import acquire_product_release, recover_due_product_releases

    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    pulse_control.initialize(directory=tmp_path, state="running", actor="fixture", reason="test")
    monkeypatch.setattr(acquire_product_release, "apply_async", lambda **kwargs: None)
    monkeypatch.setattr(recover_due_product_releases, "apply_async", lambda **kwargs: None)
    repository = "Qwen/Qwen4"
    models.DataSource.objects.get_or_create(
        pk="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption"},
    )
    state, runner, transport = setup_cycle(monkeypatch, post_id="1234567890123456789")
    publisher = models.Account.objects.create(data_source_id="hf", external_identifier="Qwen")
    reporter = models.Account.objects.create(author_id="123456789", handle="ReleaseReporter")
    role, _ = models.Role.objects.get_or_create(key="official")
    ownership = models.BrandAccount.objects.create(brand_id="qwen", account=publisher, role=role)

    launch = "Qwen released Qwen4."
    original = state.post
    original.author = reporter
    original.author_handle = reporter.handle
    original.text = launch + " https://huggingface.co/" + repository
    original.tweet_url = f"https://x.com/{reporter.handle}/status/{original.pk}"
    original.save(update_fields=["author", "author_handle", "text", "tweet_url"])
    launch_finding = transport.document["release_findings"]["findings"][0]
    launch_finding["assertions"][0].update(source_excerpt=launch, assertion_text=launch)
    launch_finding["issuer_evidence"] = {
        "relation": "attributed_party", "observed_name": "Qwen",
        "source_locator": "post", "source_excerpt": launch,
    }
    transport.document["entities"] = []
    runner.cycle_kind = "enrichment"
    runner._run_post_fetch([], run_id="ordinary-existing-model-launch")

    response = {
        "id": repository, "author": "Qwen", "createdAt": "2026-11-29T10:00:00.000Z",
        "private": False, "disabled": False, "_id": "0123456789abcdef01234567",
    }
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=response))) as client:
        acquired = drain_due_hf_acquisitions(client=client, execute=True, limit=1)
    assert acquired["selected"] == 1
    launch_row, = read_publication_findings(original.pk)
    launch_claim = models.EventDossierClaim.objects.get(pk=launch_row["anchor_claim_id"])
    launch_dossier_id = launch_claim.event_dossier_source.event_dossier_id
    known = models.SourceSubjectMapping.objects.get(source_id="hf", purpose="catalog")
    product = known.subject.product
    assert product.repo_id == repository and known.publisher_account == publisher
    if not ownership_current:
        ownership.delete()

    weights = f"Weights are available on Hugging Face ({repository})."
    later = models.Post.objects.create(
        tweet_id="1234567890123456790", text=weights, author=reporter, author_handle=reporter.handle,
        tweet_url=f"https://x.com/{reporter.handle}/status/1234567890123456790",
        created_at=timezone.now(), lang="en", lang_detected="en",
    )
    cycle._persist_attribution(later, ["qwen"], [])
    models.PostBrand.objects.create(post=later, brand_id="qwen")
    models.PostEnrichmentState.objects.create(post=later, translation_status="succeeded")
    update_finding = deepcopy(launch_finding)
    update_finding.pop("issuer_evidence")
    update_finding["assertions"][0].update(source_excerpt=weights, assertion_text=weights)
    transport.document["release_findings"]["findings"] = [update_finding]
    original_response = transport.messages_create

    def classify(**kwargs):
        if kwargs["model"].startswith("deepseek"):
            return original_response(**kwargs)
        request = json.loads(kwargs["messages"][0]["content"])
        return answers(request, choices={"release:0:novelty": "availability_update"})

    monkeypatch.setattr(transport, "messages_create", classify)
    runner._run_post_fetch([], run_id="ordinary-later-printed-weights")

    update, = read_publication_findings(later.pk)
    assert not update["finding"].get("issuer_evidence")
    assert models.Product.objects.count() == 1
    assert models.EventDossierClaim.objects.filter(
        event_dossier_source__post=later, reported_product=product,
        scope_key__startswith="pulse-event-member-v1:",
    ).exists() is ownership_current
    assert models.EventDossierSource.objects.filter(
        post=later, event_dossier_id=launch_dossier_id,
    ).exists() is ownership_current
    if not ownership_current:
        return
    resolved = resolve_pulse_chart_release(launch_dossier_id, cutoff=timezone.now())
    assert resolved.product_key == product.product_key
    assert resolved.date is None
    assert resolved.intake_at == later.fetched_at
    [card] = [row for row in release_page()["entries"] if row["product_key"] == str(product.product_key)]
    assert card["id"] == str(launch_dossier_id)

    from core.benchmark_attribution import USES
    from core.benchmark_metric_identity import register_definitions
    from tests.test_benchmark_use_policy import decision

    register_definitions(sources={"hf"})
    source = models.DataSource.objects.get(pk="hf")
    source.enabled = True
    source.metadata["use_policy"] = {use: decision() for use in USES}
    source.save(update_fields=["enabled", "metadata"])
    settings.BENCHMARK_COLLECTION_ENABLED = True

    def measure(request):
        assert request.url.path == "/api/models/" + repository
        return httpx.Response(200, json={"id": repository, "downloads": 0})

    with httpx.Client(transport=httpx.MockTransport(measure)) as provider:
        result = collect_due_release_metrics(client=provider)
    assert result["applied"] == 1
    value = models.MetricValue.objects.get(
        source_metric__metric_key="downloads", observation__mapping__subject__product=product,
    )
    assert value.integer_value == 0
    assert later.fetched_at <= value.observation.observed_at <= later.fetched_at + timedelta(minutes=15)


def test_company_attribution_does_not_publish_unrelated_brand(monkeypatch):
    from core.pulse_readers import release_page

    state, runner, transport = setup_cycle(monkeypatch, post_id="2127467446219035125")
    post = state.post
    excerpt = "Meta把内部用了8年的设计系统开源了：Astryx，150多个React组件，支撑过1.3万多个应用。"
    post.text = (
        excerpt + "定位很直接：让人和AI助手用同一套组件、同一份文档搭界面，AI写界面先查组件接口再动手。"
        "MIT协议，测试阶段，11月11日冲上GitHub趋势榜第一。"
    )
    post.author_handle = "xwbbb8"
    post.tweet_url = f"https://x.com/{post.author_handle}/status/{post.pk}"
    post.save(update_fields=["text", "author_handle", "tweet_url"])
    brand = models.Brand.objects.create(nickname="llama", display_name="Meta Llama")
    company = models.Company.objects.create(nickname="meta")
    models.BrandCompany.objects.create(brand=brand, company=company)
    models.PostBrand.objects.filter(post=post).delete()
    cycle._persist_attribution(post, [brand.pk], [])
    models.PostBrand.objects.create(post=post, brand=brand)
    monkeypatch.setattr(cycle, "_classification_tracked_brand_catalog", lambda: [
        {"brand_id": "llama", "display_name": "Meta Llama", "aliases": ["Llama"], "products": [], "accounts": []},
    ])

    transport.document["entities"] = []
    finding = transport.document["release_findings"]["findings"][0]
    finding.update(observed_name="Astryx", version=None)
    finding["assertions"][0].update(
        claim_kind="announcement", access_channel=None, source_excerpt=excerpt, assertion_text=excerpt,
    )
    finding["issuer_evidence"] = {
        "relation": "attributed_party", "observed_name": "Meta", "source_locator": "post", "source_excerpt": excerpt,
    }
    call = transport.messages_create

    def classify(**kwargs):
        if kwargs["model"].startswith("deepseek"):
            return call(**kwargs)
        request = json.loads(kwargs["messages"][0]["content"])
        result = answers(request, choices={"release:0:category": "other"})
        result["answers"]["release:0:issuer_supported"]["noul"] = 0.9
        result["answers"]["release:0:publisher:llama"]["noul"] = 0.9
        return result

    monkeypatch.setattr(transport, "messages_create", classify)
    runner.cycle_kind = "enrichment"
    runner._run_post_fetch([], run_id="ordinary-company-attribution")

    saved, = read_publication_findings(post.pk)
    assert saved["finding"]["issuer_evidence"]["observed_name"] == "Meta"
    assert saved["finding"]["brand_id"] is None
    assert models.EventDossierClaim.objects.get(pk=saved["anchor_claim_id"]).reported_brand_id is None
    card, = [row for row in release_page()["entries"] if row["name"] == "Astryx"]
    assert card["category"] == "other" and card["brand"] is None
    assert not models.EventDossierClaimCollectionJob.objects.exists()


@pytest.mark.parametrize("corroboration", [
    "reciprocal", "wrong_variant", "unlinked_code", "ambiguous_variant", "wrong_count", "missing_count",
    "misplaced_checkout", "revised_card",
])
def test_minimind_exact_acquisition_recovers_linked_maintainer_evidence(
    monkeypatch, settings, tmp_path, corroboration, client, request,
):
    import base64
    from unittest.mock import patch

    import httpx
    from django.db import connections

    from core.benchmark_attribution import USES
    from core.benchmark_metric_identity import register_definitions
    from core.product_release_acquisition import drain_due_hf_acquisitions
    from core.pulse_readers import release_page
    from core.release_chart_collection import collect_due_release_metrics
    from monitor import pulse_control
    from monitor.tasks import acquire_product_release, recover_due_product_releases
    from tests.test_benchmark_use_policy import decision

    companies_before = set(models.Company.objects.values_list("pk", flat=True))
    brand_accounts_before = set(models.BrandAccount.objects.values_list("pk", flat=True))
    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    pulse_control.initialize(directory=tmp_path, state="running", actor="fixture", reason="test")
    monkeypatch.setattr(acquire_product_release, "apply_async", lambda **kwargs: None)
    monkeypatch.setattr(recover_due_product_releases, "apply_async", lambda **kwargs: None)

    repository = "jingyaogong/minimind-3"
    excerpt = "官方已经把训练好的 minimind-3（64M）权重放出来了，直接在本机跑起来"
    sibling_name = "minimind-3" if corroboration == "ambiguous_variant" else "minimind-3 Zero"
    training = "如果用轻量数据从 0 训出 minimind-3 Zero，在单卡 3090 上的经验估算大概是 2.31 小时、约 3.0 元"
    download_options = (
        "接着在项目根目录把权重下下来，官方给了两种方式，挑一个顺手的就行：\n\n"
        "modelscope download --model gongjy/minimind-3 --local_dir ./minimind-3\n\n"
        "或者：\n\ngit clone https://t.co/7wq51yJPY3"
    )
    models.DataSource.objects.get_or_create(
        pk="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption"},
    )
    state, runner, transport = setup_cycle(monkeypatch, sentinel=True, post_id="2127468215970271595")
    post = state.post
    post.author = models.Account.objects.create(author_id="123456789", handle="ErrolLaiX")
    post.author_handle = "ErrolLaiX"
    post.created_at = timezone.now()
    post.tweet_url = f"https://x.com/{post.author_handle}/status/{post.pk}"
    sections = [download_options, training]
    if corroboration == "misplaced_checkout":
        sections.reverse()
    post.text = (
        "想折腾 MiniMind 的话，先别急着一上来就从 0 开训。" + excerpt
        + "，先看看这个体量的小模型实际能聊成什么样，心里更有底。\n\n"
        "按官方仓库的步骤，先把代码拉下来装好依赖：\n\n"
        "git clone --depth 1 https://t.co/ZyiLqRDp1Y\n"
        "cd minimind && pip install -r requirements.txt -i https://t.co/JfzEQ40PAI\n\n"
        + "\n\n".join(sections)
    )
    post.entities = {"urls": [
        {"url": "https://t.co/ZyiLqRDp1Y", "expanded_url": "https://github.com/jingyaogong/minimind"},
        {"url": "https://t.co/JfzEQ40PAI", "expanded_url": "https://mirrors.aliyun.com/pypi/simple"},
        {"url": "https://t.co/7wq51yJPY3", "expanded_url": f"https://huggingface.co/{repository}"},
    ]}
    post.save(update_fields=["author", "author_handle", "created_at", "tweet_url", "text", "entities"])
    transport.document["entities"] = []
    finding = transport.document["release_findings"]["findings"][0]
    finding.update(observed_name="minimind-3", version="3", variant="64M")
    finding["assertions"][0].update(
        claim_kind="availability", access_channel="weights", source_excerpt=excerpt,
        assertion_text=(
            "The official repository has released pretrained weights for minimind-3 (64M), "
            "making it available for local inference."
        ),
    )
    sibling = deepcopy(finding)
    sibling.update(observed_name=sibling_name, variant="Zero")
    sibling["assertions"][0].update(
        claim_kind="release_report", access_channel=None, source_excerpt=training,
        assertion_text="Training minimind-3 Zero on one 3090 takes about 2.31 hours.",
    )
    transport.document["release_findings"]["findings"] = [sibling, finding]
    original = transport.messages_create

    def classify(**kwargs):
        if kwargs["model"].startswith("deepseek"):
            return original(**kwargs)
        request = json.loads(kwargs["messages"][0]["content"])
        return answers(request, choices={"release:0:novelty": "historical_release", "release:1:novelty": "availability_update"})

    monkeypatch.setattr(transport, "messages_create", classify)
    runner.cycle_kind = "enrichment"
    runner._run_post_fetch([], run_id="ordinary-minimind-availability")

    by_variant = {row["finding"]["variant"]: row for row in read_publication_findings(post.pk)}
    assert set(by_variant) == {"64M", "Zero"}
    saved = by_variant["64M"]
    anchors = models.EventDossierClaimCollectionJob.objects.filter(job__targets__target_role="exact_model")
    assert not anchors.filter(claim_id=by_variant["Zero"]["anchor_claim_id"]).exists()
    assert by_variant["Zero"]["finding"]["candidate_repo_id"] is None
    assert by_variant["Zero"]["finding"]["repository_stop_reason"] == "no_unique_repository_for_finding"
    if corroboration in {"ambiguous_variant", "misplaced_checkout"}:
        assert not anchors.filter(claim_id=saved["anchor_claim_id"]).exists()
        assert saved["finding"]["candidate_repo_id"] is None
        assert saved["finding"]["repository_stop_reason"] == "no_unique_repository_for_finding"
        return
    assert saved["finding"]["candidate_repo_id"] == repository
    assert "repository_stop_reason" not in saved["finding"]
    assert saved["finding"].get("issuer_evidence") is None
    assert not models.Product.objects.exists()
    target = models.EventDossierClaim.objects.get(pk=saved["anchor_claim_id"]).collection_job_links.get().job.targets.get()
    assert (target.target_role, target.native_identifier) == ("exact_model", repository)

    def measure(request):
        assert request.url.path == "/api/models/" + repository
        return httpx.Response(200, json={
            "id": repository, "author": "jingyaogong", "createdAt": "2026-03-24T08:22:12.000Z",
            "private": False, "disabled": False, "_id": "69c249b42762128935c433b6",
            "sha": "f92512d4cd6142fa9acc0d6022375049a8974bf6",
            "downloads": 1876, "likes": 18,
            **({} if corroboration == "missing_count" else {
                "safetensors": {"total": 128000000 if corroboration == "wrong_count" else 63912192},
            }),
        })

    with httpx.Client(transport=httpx.MockTransport(measure)) as transport_client:
        acquisition = drain_due_hf_acquisitions(client=transport_client, execute=True, limit=1)
    assert acquisition["selected"] == 1

    observed = models.CollectionObservation.objects.select_related("product").get(projection_kind="hf-release-exact-v1")
    assert observed.product.repo_id == repository
    assert observed.product.publisher_account_id is None
    assert not models.SourceSubjectMapping.objects.filter(subject__product=observed.product).exists()
    assert not models.MetricValue.objects.exists()
    card, = [row for row in release_page()["entries"] if row["name"] == "minimind-3"]
    assert card["product_key"] is None and card["brand"] is None and card["companies"] == []

    github = "jingyaogong/minimind"
    hf_revision = "f92512d4cd6142fa9acc0d6022375049a8974bf6"
    gh_revision = "b" * 40
    if corroboration == "revised_card":
        from core.collection_capture import archive_document
        from core.event_dossiers import add_claim
        from core.product_release_github_readme import LINKED_REPOSITORY_EVIDENCE

        # Earlier deployments retained one reciprocal pair without a revision in its scope.
        anchor = models.EventDossierClaim.objects.get(pk=saved["anchor_claim_id"])
        for side, locator, target_url in (
            ("model-card", f"https://huggingface.co/{repository}/blob/{'a' * 40}/README.md", f"https://github.com/{github}"),
            ("project-readme", f"https://github.com/{github}/blob/{'e' * 40}/README.md", f"https://huggingface.co/{repository}"),
        ):
            body = f"git clone {target_url}".encode()
            archive = archive_document(body, media_type="text/markdown", encoding="decoded-body-v1")
            add_claim(
                anchor.event_dossier_source_id, claim_kind="release_context",
                scope_key=f"{anchor.source_archive_id}:{side}", extraction_version=LINKED_REPOSITORY_EVIDENCE,
                assertion_text=f"Source links {target_url}", source_excerpt=target_url,
                source_locator=locator, source_archive_id=archive.pk,
            )
    requests = []
    settings.BENCHMARK_COLLECTION_ENABLED = True
    register_definitions(sources={"hf"})
    hf = models.DataSource.objects.get(pk="hf")
    hf.enabled = True
    hf.metadata["use_policy"] = {use: decision() for use in USES}
    hf.save(update_fields=["enabled", "metadata"])

    def provider(request):
        requests.append((request.url.host, request.url.path))
        if request.url.path == f"/api/models/{repository}":
            return httpx.Response(200, json={"id": repository, "downloads": 0})
        if request.url.path == f"/{repository}/raw/{hf_revision}/README.md":
            linked_code = github if corroboration != "unlinked_code" else "another-owner/minimind"
            return httpx.Response(200, text=(
                "# MiniMind\n```bash\ngit clone --depth 1 https://github.com/" + linked_code + "\n```"
            ))
        assert request.url.host == "api.github.com"
        if request.url.path == f"/repos/{github}/commits":
            assert request.url.params["per_page"] == "1"
            return httpx.Response(
                200,
                json=[{"sha": gh_revision}],
                headers={"Link": '<https://api.github.com/repositories/834369920/commits?per_page=1&page=2>; rel="next"'},
            )
        assert request.url.path == f"/repos/{github}/contents/README.md"
        assert request.url.params["ref"] == gh_revision
        target = repository + ("-moe" if corroboration == "wrong_variant" else "")
        body = (
            "# MiniMind\n### 下载模型\n```bash\ngit clone https://huggingface.co/" + target
            + "\n```\n" + "Details\n" * 19000
        ).encode()
        return httpx.Response(200, json={
            "type": "file", "encoding": "base64", "size": len(body),
            "content": base64.b64encode(body).decode(),
        })

    with httpx.Client(transport=httpx.MockTransport(provider)) as transport_client:
        result = collect_due_release_metrics(client=transport_client, confirm_identities=True)
        assert result["selected"] == len(by_variant)
        claims = models.EventDossierClaim.objects.filter(extraction_version="pulse-linked-model-repositories-v1")
        if corroboration in {"reciprocal", "revised_card", "wrong_count", "missing_count"}:
            if corroboration == "revised_card":
                assert claims.count() == 4
                claims = claims.exclude(scope_key__in=[
                    f"{anchor.source_archive_id}:model-card", f"{anchor.source_archive_id}:project-readme",
                ])
            assert set(claims.values_list("source_locator", "source_excerpt")) == {
                (f"https://huggingface.co/{repository}/blob/{hf_revision}/README.md", f"https://github.com/{github}"),
                (f"https://github.com/{github}/blob/{gh_revision}/README.md", f"https://huggingface.co/{repository}"),
            }
            assert claims.filter(source_archive_id__isnull=False, reported_brand_id__isnull=True).count() == 2
            if corroboration in {"wrong_count", "missing_count"}:
                assert result["applied"] == 0 and len(requests) == 3
                assert not models.SourceSubjectMapping.objects.exists()
                assert not models.MetricValue.objects.exists()
                return
            assert result["applied"] == 1
            assert requests[-1] == ("huggingface.co", f"/api/models/{repository}")
            assert len(requests) == 4
            requests.clear()
            collect_due_release_metrics(client=transport_client, confirm_identities=True)
            assert not requests
        else:
            assert len(requests) == (1 if corroboration == "unlinked_code" else 3)
            assert not claims.exists()
    assert set(models.BrandAccount.objects.values_list("pk", flat=True)) == brand_accounts_before
    assert set(models.Company.objects.values_list("pk", flat=True)) == companies_before
    if corroboration not in {"reciprocal", "revised_card"}:
        assert not models.SourceSubjectMapping.objects.exists()
        return

    product = observed.product
    catalog = models.SourceSubjectMapping.objects.get(purpose="catalog", subject__product=product)
    assert catalog.publisher_account.normalized_identifier == "jingyaogong"
    assert models.Product.objects.count() == 1
    value = models.MetricValue.objects.get(
        source_metric__metric_key="downloads", observation__mapping__subject__product=product,
    )
    assert value.integer_value == 0
    post.refresh_from_db()
    assert post.fetched_at <= value.observation.observed_at <= post.fetched_at + timedelta(minutes=15)

    card, = [row for row in release_page()["entries"] if row["name"] == "minimind-3"]
    assert card["product_key"] == str(product.product_key) and card["brand"] is None and card["companies"] == []
    sibling_card, = [row for row in release_page()["entries"] if row["name"] == sibling_name]
    assert sibling_card["product_key"] is None
    assert card["timeline_date"] is None
    from monitor import single_brand_chart

    monkeypatch.setattr(single_brand_chart, "_LAST_BUILD_FINISHED", float("-inf"))
    serving, *_ = request.getfixturevalue("serving_login")
    with patch.object(connections["default"], "connection", serving):
        page = client.get("/pulse", secure=True)
        assert f'release={card["id"]}' in page.content.decode()
        chart = client.get("/general/chart/", {"release": card["id"]}, secure=True)
    assert chart.status_code == 200, chart.content
    latest, = [reading for reading in chart.json()["latest_observations"] if reading["key"] == "hf:downloads"]
    assert str(latest["value"]) == "0"
    assert str(latest["observation_id"]) == str(value.observation_id)


@pytest.mark.parametrize("proof", ["official", "wrong_actor", "wrong_status", "unrelated", "unreviewed", "no_status"])
def test_ordinary_quoted_launch_recovers_only_the_exact_official_status(monkeypatch, settings, tmp_path, proof, client):
    import httpx

    from core import release_publisher_recovery
    from core.release_chart_collection import collect_due_release_metrics
    from monitor import pulse_control
    from monitor.tasks import recover_due_product_releases

    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    pulse_control.initialize(directory=tmp_path, state="running", actor="fixture", reason="test")
    monkeypatch.setattr(recover_due_product_releases, "apply_async", lambda **kwargs: None)

    name, status_id = "Qwen-Audio-3.1-Live", "2127335657353969688"
    status_url = f"https://x.com/Alibaba_Qwen/status/{status_id}"
    statement = f"Meet {name}, a full-duplex real-time speech model for live conversations and task collaboration."
    state, runner, transport = setup_cycle(monkeypatch, post_id="2127468832419656065")
    post = state.post
    post.text = "Source: · pricing https://t.co/TZrt2xNvG1"
    post.entities = {"urls": [{"url": "https://t.co/TZrt2xNvG1", "expanded_url": status_url}]}
    if proof == "no_status":
        post.text = "Don't wait for the bot to finish talking before you add the order number."
        post.entities = {}
    post.author_handle = "kovdeny"
    post.quoted_author_handle = "Alibaba_Qwen"
    post.quoted_text = f"🎙️ {statement}"
    post.is_quote = True
    post.created_at = timezone.now()
    post.save()
    account = models.Account.objects.create(author_id="1753339277386342400", handle="Alibaba_Qwen")
    if proof != "unreviewed":
        role, _ = models.Role.objects.get_or_create(key="official")
        models.BrandAccount.objects.create(brand_id="qwen", account=account, role=role)

    transport.document["entities"] = []
    item, = transport.document["release_findings"]["findings"]
    item.update(observed_name=name, category="model-other")
    item["assertions"][0].update(
        claim_kind="announcement", access_channel="api", source_locator="context_0",
        source_excerpt=statement, assertion_text=statement,
    )
    runner.cycle_kind = "enrichment"
    runner._run_post_fetch([], run_id="ordinary-qwen-audio-quote")
    sources = json.loads(transport.calls[0]["messages"][0]["content"])["sources"]
    assert any(source["text"] == post.quoted_text and source["author"] == "Alibaba_Qwen" for source in sources)
    saved, = read_publication_findings(post.pk)
    assert not saved["finding"].get("issuer_evidence")

    lookups = []

    def original(handle, product, budget, report_id=None, *, status_id=None):
        lookups.append((handle, product, report_id, status_id))
        return [{
            "id": status_id if proof != "wrong_status" else "2345678901234567890",
            "author_id": account.author_id if proof != "wrong_actor" else "987654321",
            "author_handle": "Alibaba_Qwen", "author_name": "Qwen", "tweet_url": status_url,
            "created_at": (post.created_at - timedelta(days=2)).isoformat(),
            "text": f"🎙️ {statement}" if proof != "unrelated" else "We released Qwen-Audio-3.1-Live-Preview.",
        }]

    monkeypatch.setattr(release_publisher_recovery, "_metered_publisher_lookup", original)
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(404))) as provider_client:
        result = collect_due_release_metrics(client=provider_client, confirm_identities=True)
    assert result["selected"] == 1
    expected = [] if proof in {"unreviewed", "no_status"} else [("alibaba_qwen", name, post.pk, status_id)]
    assert lookups == expected
    if proof != "official":
        assert not models.Post.objects.filter(pk=status_id).exists()
        assert not models.Product.objects.exists()
        return

    original_post = models.Post.objects.get(pk=status_id)
    assert original_post.author_id == account.pk
    assert original_post.text == "🎙️ " + statement
    product = models.Product.objects.get(display_name=name, brand_id="qwen")
    from core.pulse_readers import release_page

    first, = [row for row in release_page()["entries"] if row["name"] == name]
    assert first["product_key"] == str(product.product_key)
    assert first["timeline_date"] == original_post.created_at.date()

    later = models.Post.objects.create(
        tweet_id="2127386100008362270", text="Don't wait for the bot to finish talking before you add the order number.",
        author_handle="han8jrp", is_quote=True, quoted_author_handle="Alibaba_Qwen",
        quoted_text=post.quoted_text, created_at=timezone.now(), lang="en", lang_detected="en",
        tweet_url="https://x.com/han8jrp/status/2127386100008362270",
    )
    cycle._persist_attribution(later, ["qwen"], [])
    models.PostBrand.objects.create(post=later, brand_id="qwen")
    models.PostEnrichmentState.objects.create(post=later, translation_status="succeeded")
    runner._run_post_fetch([], run_id="ordinary-later-qwen-audio-quote")
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(404))) as provider_client:
        collect_due_release_metrics(client=provider_client, confirm_identities=True)
    card, = [row for row in release_page()["entries"] if row["name"] == name]
    assert card["id"] == first["id"]
    assert set(models.EventDossierSource.objects.filter(
        event_dossier_id=card["id"], post__isnull=False,
    ).values_list("post_id", flat=True)) == {post.pk, later.pk, original_post.pk}
    assert set(models.EventDossierClaim.objects.filter(
        event_dossier_source__event_dossier_id=card["id"],
        reported_product=product, scope_key__startswith="pulse-event-member-v1:",
    ).values_list("event_dossier_source__post_id", flat=True)) == {post.pk, later.pk}
    assert models.EventDossierClaim.objects.filter(
        event_dossier_source__event_dossier_id=card["id"],
        event_dossier_source__post=original_post, effective_at=original_post.created_at,
        scope_key__startswith="pulse-history-v1:",
    ).exists()
    assert lookups == expected
    assert not models.SourceSubjectMapping.objects.exists()
    assert not models.MetricValue.objects.exists()

    chart = client.get("/general/chart/", {"release": card["id"]}, secure=True)
    assert chart.status_code == 200, chart.content
    assert chart.json()["product"]["release_date"] == original_post.created_at.date().isoformat()
    assert chart.json()["latest_observations"] == []


@pytest.mark.parametrize("proof", [
    "hosted", "aged", "conflicting_product", "wrong_variant", "wrong_article_link", "future_article", "foreign_article",
    "unrelated_site", "wrong_link", "wrong_actor", "wrong_text", "ambiguous", "future", "negated",
])
def test_belfort_recovery_reuses_the_literal_reported_publisher_name(monkeypatch, settings, tmp_path, proof):
    import httpx

    from core import classified_product_releases, product_release_github_readme, release_publisher_recovery
    from core.release_chart_collection import collect_due_release_metrics
    from monitor import pulse_control
    from monitor.tasks import recover_due_product_releases

    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    settings.BENCHMARK_COLLECTION_ENABLED = True
    pulse_control.initialize(directory=tmp_path, state="running", actor="fixture", reason="test")
    wakes = []
    monkeypatch.setattr(recover_due_product_releases, "apply_async", lambda **kwargs: wakes.append(kwargs))
    state, runner, transport = setup_cycle(monkeypatch, sentinel=True, post_id="2127467743226073370")
    post = state.post
    text = "Belfort has released Bel-0, a first-of-its-kind end-to-end encrypted AI model."
    if proof == "negated":
        text = "Belfort has not released Bel-0."
    quote = (
        "Four years ago today, ChatGPT launched, and AI started reading everything we type.\n\n"
        "Today we’re releasing Bel-0, a research preview of the first end-to-end encrypted LLM.\n\n"
        "Try it in your browser: https://t.co/TovMEpWBZl"
    )
    post.text = text
    post.author_handle = "testingcatalog"
    post.tweet_url = f"https://x.com/testingcatalog/status/{post.pk}"
    post.quoted_author_handle = "laurensdp"
    post.quoted_text = quote
    post.is_quote = True
    post.created_at = timezone.now()
    post.save()
    if proof == "aged":
        models.Post.objects.filter(pk=post.pk).update(fetched_at=post.created_at - timedelta(minutes=16))

    transport.document["entities"] = []
    item, = transport.document["release_findings"]["findings"]
    item.update(observed_name="Bel-0")
    item["assertions"][0].update(claim_kind="release_report", source_excerpt=text, assertion_text=text)
    # An unsupported self-issuer attachment must not lose the literal reported release.
    item["issuer_evidence"] = {
        "relation": "source_author", "observed_name": None,
        "source_locator": "context_0", "source_excerpt": quote,
    }
    original = transport.messages_create

    def respond(**kwargs):
        if kwargs["model"].startswith("deepseek"):
            return original(**kwargs)
        return answers(json.loads(kwargs["messages"][0]["content"]))

    monkeypatch.setattr(transport, "messages_create", respond)
    runner.cycle_kind = "enrichment"
    runner._run_post_fetch([], run_id="ordinary-belfort-report")
    saved, = read_publication_findings(post.pk)
    assert saved["finding"]["observed_name"] == "Bel-0"
    assert not saved["finding"].get("issuer_evidence")

    evidence = []
    project = classified_product_releases.replay_saved_publisher

    def capture(finding, report):
        projected = project(finding, report)
        evidence.append(projected.get("issuer_evidence"))
        return projected

    creator = "1776123412341234"
    status_id = "2127467356314300000"
    lookups = []
    payload = {
        "id": status_id,
        "author_id": creator,
        "author_handle": "laurensdp" if proof != "wrong_actor" else "unrelated",
        "author_name": "Laurens",
        "text": quote if proof != "wrong_text" else quote.replace("in your browser", "next week"),
        "created_at": (post.created_at + timedelta(days=1 if proof == "future" else -1)).isoformat(),
        "tweet_url": f"https://x.com/laurensdp/status/{status_id}",
    }

    def lookup(handle, offering, budget, report_id=None):
        lookups.append((handle, offering, report_id))
        if proof == "ambiguous":
            return [payload, {**payload, "id": "2127467356314300001"}]
        return [payload]

    article_cases = {"hosted", "aged", "conflicting_product", "wrong_variant", "wrong_article_link", "future_article", "foreign_article"}
    homepage = "https://belfortlabs.example/"
    preview = "https://bel.belfortlabs.example"
    index = homepage + "blog"
    article = index + "/bel-0"
    published_day = (post.created_at - timedelta(days=1)).date()
    fetched = []

    def public_page(url, *, max_bytes, deadline, max_requests):
        fetched.append((url, max_requests))
        if url == "https://t.co/TovMEpWBZl":
            return b"<title>Bel-0</title>", "https://bel.belfortlabs.example/", "text/html"
        if url == index:
            return b'<a href="/blog/bel-0">Bel-0</a>', url, "text/html"
        if url == article:
            day = published_day if proof != "future_article" else post.created_at.date() + timedelta(days=1)
            offering = "Bel-0 Preview" if proof == "wrong_variant" else "Bel-0"
            link = preview + "/other" if proof == "wrong_article_link" else preview
            final = "https://foreign.example/blog/bel-0" if proof == "foreign_article" else url
            body = (
                f'<p><strong>San Francisco / Leuven, {day:%B %d, %Y}.</strong> '
                f'Belfort today released {offering}, an encrypted AI preview.</p>'
                f'<a href="{link}">Try it</a>'
            )
            return body.encode(), final, "text/html"
        assert url == homepage
        organization = {
            "@type": "Organization",
            "@id": url + "#organization",
            "url": url,
            "name": "Other" if proof == "unrelated_site" else "Belfort",
        }
        path = "/other" if proof == "wrong_link" else ""
        return (
            f'<script type="application/ld+json">{json.dumps(organization)}</script>'
            f'<a href="{preview}{path}">Try Bel-0</a><a href="/blog">Blog</a>'
        ).encode(), url, "text/html"

    monkeypatch.setattr("core.staff_assets.public_fetch.fetch_before_deadline", public_page)
    fallback_calls = []

    def inspect_fallback(dossier, offering, budget):
        if models.Post.objects.filter(pk=status_id).exists():
            fallback_calls.append(offering)
        return False

    monkeypatch.setattr(product_release_github_readme, "recover_model_link", inspect_fallback)
    monkeypatch.setattr(release_publisher_recovery, "_metered_publisher_lookup", lookup)
    monkeypatch.setattr(classified_product_releases, "replay_saved_publisher", capture)
    client_class = httpx.Client
    offline = httpx.MockTransport(lambda _: pytest.fail("unexpected provider call"))
    task_cases = {"hosted", "aged", "wrong_variant"}

    def advance():
        if proof in task_cases:
            return recover_due_product_releases.run()["chart_metrics"]
        with client_class(transport=offline) as client:
            return collect_due_release_metrics(client=client, confirm_identities=True)

    def check_wake(expected):
        assert wakes == ([{"queue": "trend-narratives", "retry": False, "countdown": None}] if expected else [])
        wakes.clear()

    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client_class(transport=offline, **kwargs))
    wakes.clear()
    if proof == "conflicting_product":
        unrelated = models.Product.objects.create(display_name="Bel-0")
    advance()
    if proof in task_cases:
        check_wake(proof != "aged")
    expected = None if proof == "negated" else {
        "relation": "attributed_party", "observed_name": "Belfort", "source_excerpt": text,
        "source_locator": post.tweet_url,
    }
    assert evidence and all(issuer == expected for issuer in evidence)
    assert lookups == ([] if proof == "negated" else [("laurensdp", "Bel-0", post.pk)])
    if proof in article_cases | {"unrelated_site", "wrong_link"}:
        source = models.Post.objects.get(pk=status_id)
        assert source.text == quote and source.author.author_id == creator
        preview_result = advance()
        if proof in task_cases:
            check_wake(proof != "aged")
        assert preview_result["requests"] == 3
        assert len(lookups) == 1
        assert fetched == [("https://t.co/TovMEpWBZl", 2), ("https://belfortlabs.example/", 1)]
        claims = models.EventDossierClaim.objects.filter(extraction_version="pulse-hosted-preview-source-v1")
        if proof in article_cases:
            claim = claims.get()
            assert claim.source_locator == "https://belfortlabs.example/"
            assert claim.source_excerpt == "https://bel.belfortlabs.example"
            assert not claim.reported_product_id and not claim.reported_brand_id
            assert claim.effective_precision == "unknown"
            article_result = advance()
            if proof in task_cases:
                check_wake(proof == "hosted")
            assert article_result["requests"] == 3
            assert fetched[2:] == [(homepage, 1), (index, 1), (article, 1)]
            announcements = models.EventDossierClaim.objects.filter(
                extraction_version="pulse-hosted-announcement-source-v1"
            )
            if proof in {"hosted", "aged", "conflicting_product"}:
                dated = announcements.get()
                assert dated.source_locator == article
                assert dated.effective_date == published_day
                assert dated.reported_product_id is None
                assert dated.reported_brand_id is None
                advance()
                check_wake(False)
                assert len(fetched) == 5
            else:
                assert not announcements.exists()
        else:
            assert not claims.exists()
        assert fallback_calls == ["Bel-0"]
    else:
        assert not models.Post.objects.filter(pk=status_id).exists()
    assert not models.BrandAccount.objects.exists()
    assert not models.Company.objects.exists()
    if proof in {"hosted", "aged"}:
        from core.release_chart_handoff import resolve_pulse_chart_release

        product = models.Product.objects.get()
        assert product.display_name == "Bel-0"
        assert product.brand_id is None and product.publisher_account_id is None and not product.repo_id
        dossier_id = saved["dossier_id"]
        chart_release = resolve_pulse_chart_release(dossier_id)
        assert chart_release.product_key == product.product_key
        assert chart_release.date == published_day
        assert models.EventDossierSource.objects.filter(event_dossier_id=dossier_id, post_id=status_id).exists()
        if proof == "hosted":
            from core.product_release_pipeline import canonical_dossier

            later = models.Post.objects.create(
                tweet_id="9000000000000000001", text=text, lang="en", lang_detected="en",
                author_handle="otherreporter", quoted_author_handle="laurensdp", quoted_text=quote,
                tweet_url="https://x.com/otherreporter/status/9000000000000000001",
                is_quote=True, created_at=timezone.now(),
            )
            cycle._persist_attribution(later, ["_unattributed"], [], allow_unattributed=True)
            models.PostEnrichmentState.objects.create(post=later, translation_status="succeeded")
            runner._run_post_fetch([], run_id="ordinary-belfort-repeat")
            later_finding, = read_publication_findings(later.pk)
            # Exhaustive Smart-Matcher lookup attaches this secondary/unresolved repeat report
            # directly onto Bel-0's existing EventDossier before creating a duplicate ED,
            # preserving all 3 sources and avoiding redundant publisher re-fetches.
            assert later_finding["dossier_id"] == dossier_id
            wakes.clear()
            advance()
            check_wake(True)
            advance()
            check_wake(True)
            assert len(lookups) == 1
            assert models.Product.objects.count() == 1
            assert str(canonical_dossier(later_finding["dossier_id"]).pk) == dossier_id
            assert set(models.EventDossierSource.objects.filter(
                event_dossier_id=dossier_id,
            ).values_list("post_id", flat=True)) == {post.pk, later.pk, status_id}
            assert resolve_pulse_chart_release(dossier_id).product_key == product.product_key
            assert models.Post.objects.get(pk=later.pk).created_at == later.created_at
            assert len(fetched) == 10
            advance()
            check_wake(False)
            assert len(fetched) == 10
    elif proof == "conflicting_product":
        assert list(models.Product.objects.values_list("pk", flat=True)) == [unrelated.pk]
        from core.release_chart_handoff import resolve_pulse_chart_release

        with pytest.raises(ValueError):
            resolve_pulse_chart_release(saved["dossier_id"])
    else:
        assert not models.Product.objects.exists()
    assert not models.MetricValue.objects.exists()


@pytest.mark.parametrize("authority", ["owned", "unconfirmed", "ambiguous", "sibling", "wrong_author", "redirect_sibling"])
def test_ordinary_ling_publisher_catalog_checks_one_exact_owned_coordinate(monkeypatch, settings, authority, client):
    import httpx

    from core.benchmark_attribution import USES
    from core.benchmark_metric_identity import register_definitions
    from core.pulse_readers import release_page
    from core.release_chart_collection import collect_due_release_metrics
    from monitor.tasks import recover_due_product_releases
    from tests.test_benchmark_use_policy import decision

    settings.BENCHMARK_COLLECTION_ENABLED = True
    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    monkeypatch.setattr(recover_due_product_releases, "apply_async", lambda **kwargs: None)
    state, runner, transport = setup_cycle(monkeypatch, sentinel=True, post_id="2127466634453381615")
    hf, _ = models.DataSource.objects.get_or_create(
        pk="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption"},
    )
    register_definitions(sources={"hf"})
    hf.enabled = True
    hf.metadata["use_policy"] = {use: decision() for use in USES}
    hf.save(update_fields=["enabled", "metadata"])
    brand = models.Brand.objects.create(nickname="inclusionai", display_name="InclusionAI")
    company = models.Company.objects.create(nickname="inclusion_ai")
    models.BrandCompany.objects.create(brand=brand, company=company)
    namespace = models.Account.objects.create(data_source_id="hf", external_identifier="inclusionAI")
    role, _ = models.Role.objects.get_or_create(key="official")
    models.CompanyAccount.objects.create(
        company=company, account=namespace, role=role, ownership_confirmed=authority != "unconfirmed",
    )
    if authority == "ambiguous":
        second = models.Account.objects.create(data_source_id="hf", external_identifier="inclusionAI-alt")
        models.CompanyAccount.objects.create(
            company=company, account=second, role=role, ownership_confirmed=True,
        )

    post = state.post
    post.author = models.Account.objects.create(author_id="123456789", handle="LLMPriceIndex")
    post.author_handle = post.author.handle
    post.tweet_url = f"https://x.com/{post.author_handle}/status/{post.pk}"
    excerpt = "Ling 3.2 Air from inclusionAI is out."
    link = "https://t.co/BSMc47OaIg"
    post.text = f"🆕 {excerpt}\n\nThe new model is priced at $0.50/M input, $1.00/M output. {link}"
    post.entities = {"urls": [{"url": link, "expanded_url": post.tweet_url}]}
    if authority == "sibling":
        post.text += "\nhttps://huggingface.co/inclusionAI/Ling-3.2-Air-Preview"
    post.created_at = timezone.now() - timedelta(minutes=2)
    post.save()
    transport.document["entities"] = []
    item, = transport.document["release_findings"]["findings"]
    item.update(observed_name="Ling 3.2 Air", category="model-llm")
    item["assertions"][0].update(claim_kind="release_report", assertion_text=excerpt, source_excerpt=excerpt)
    item["issuer_evidence"] = {
        "relation": "attributed_party", "observed_name": "inclusionAI",
        "source_locator": "post", "source_excerpt": excerpt,
    }
    complete = transport.messages_create

    def classify(**kwargs):
        if kwargs["model"].startswith("deepseek"):
            return complete(**kwargs)
        result = answers(json.loads(kwargs["messages"][0]["content"]))
        result["answers"]["release:0:issuer_supported"]["noul"] = 0.9
        return result

    monkeypatch.setattr(transport, "messages_create", classify)
    runner.cycle_kind = "enrichment"
    runner._run_post_fetch([], run_id="ling-known-owner-catalog")
    saved, = read_publication_findings(post.pk)
    assert saved["finding"]["candidate_repo_id"] is None
    from monitor.pulse_processing import process_saved_findings

    process_saved_findings()
    product = models.Product.objects.get()
    assert product.brand_id == brand.pk and product.repo_id is None
    repository = "inclusionAI/Ling-3.2-air"
    requests = []

    def provider(request):
        if request.url.host != "huggingface.co" or not request.url.path.startswith("/api/models/"):
            return httpx.Response(404)
        requests.append(request.url.path)
        if request.url.path == "/api/models/inclusionAI/Ling-3.2-Air":
            target = repository + "-Preview" if authority == "redirect_sibling" else repository
            return httpx.Response(307, headers={"location": f"/api/models/{target}"})
        assert request.url.path == f"/api/models/{repository}"
        return httpx.Response(200, json={
            "id": repository, "author": "Other" if authority == "wrong_author" else "inclusionAI",
            "downloads": 3411, "_id": "6b03b920ecac90284c84be7c",
            "createdAt": "2026-11-23T03:55:12.000Z", "private": False, "disabled": False,
        })

    with httpx.Client(transport=httpx.MockTransport(provider)) as provider_client:
        result = collect_due_release_metrics(client=provider_client, confirm_identities=True)
    if authority != "owned":
        assert len(requests) == {"wrong_author": 2, "redirect_sibling": 1}.get(authority, 0)
        assert not models.MetricValue.objects.exists()
        assert not models.SourceSubjectMapping.objects.filter(source_id="hf").exists()
        return
    assert result["applied"] == 1, result
    assert requests == [
        "/api/models/inclusionAI/Ling-3.2-Air",
        f"/api/models/{repository}",
        f"/api/models/{repository}",
    ]
    product.refresh_from_db()
    assert product.repo_id == repository and product.publisher_account_id == namespace.pk
    reading = models.MetricValue.objects.get(source_metric__metric_key="downloads")
    assert reading.integer_value == 3411 and reading.observation.mapping.subject.product_id == product.product_key
    assert post.fetched_at <= reading.observation.observed_at <= post.fetched_at + timedelta(minutes=15)
    card, = [entry for entry in release_page()["entries"] if entry["name"] == "Ling 3.2 Air"]
    assert str(card["id"]) == saved["dossier_id"] and card["timeline_date"] is None
    chart = client.get("/general/chart/", {"release": card["id"]}, secure=True)
    assert chart.status_code == 200, chart.content
    latest, = [value for value in chart.json()["latest_observations"] if value["key"] == "hf:downloads"]
    assert str(latest["value"]) == "3411" and str(latest["observation_id"]) == str(reading.observation_id)


@pytest.mark.parametrize("proof", [
    "official", "unreviewed", "future", "different_variant", "approval_later", "explicit_denial",
])
def test_ordinary_step_5_selector_announcement_resolves_only_its_own_product(
    monkeypatch, settings, proof, request,
):
    import httpx
    from django.core.cache import cache

    from core.benchmark_attribution import USES
    from core.benchmark_metric_identity import register_definitions
    from core.pulse_readers import release_page
    from core.release_chart_collection import collect_due_release_metrics
    from monitor.pulse_processing import process_saved_findings
    from monitor.tasks import recover_due_product_releases
    from tests.test_benchmark_use_policy import decision

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    settings.BENCHMARK_COLLECTION_ENABLED = True
    monkeypatch.setattr(recover_due_product_releases, "apply_async", lambda **kwargs: None)
    state, runner, transport = setup_cycle(monkeypatch, sentinel=True, post_id="2127465432810402183")
    brand = models.Brand.objects.create(nickname="stepfun", display_name="StepFun")
    role, _ = models.Role.objects.get_or_create(key="official")
    account = models.Account.objects.create(
        author_id="1888791214864072705", handle="StepFun_ai", display_name="StepFun",
    )
    if proof != "unreviewed":
        models.BrandAccount.objects.create(brand=brand, account=account, role=role)
    preview = models.Product.objects.create(brand=brand, display_name="Step 5 Preview")
    previous = models.Product.objects.create(brand=brand, display_name="HungerG")
    post = state.post
    post.author = account
    post.native_author_id = account.author_id
    post.author_handle = account.handle
    post.tweet_url = f"https://x.com/{account.handle}/status/{post.pk}"
    post.created_at = timezone.now() - timedelta(minutes=2)
    post.is_quote = True
    post.quoted_text = "Step 5 from @StepFun_ai launches first in Qoder, live today."
    availability = "will be live soon" if proof == "future" else "is now live"
    selector = "Step 5 Preview" if proof == "different_variant" else "Step 5"
    launch = f"Our latest flagship for agentic work {availability} across Qoder. Pick {selector} in the model selector."
    earlier = "If you tried HungerG in Qoder, you got an early look at Step 5."
    post.text = f"{earlier}\n\n{launch}"
    post.save()

    transport.document["entities"] = []
    item, = transport.document["release_findings"]["findings"]
    item.update(observed_name="Step 5", category="model-llm")
    item["assertions"][0].update(claim_kind="release_report", assertion_text=launch, source_excerpt=launch)
    item["issuer_evidence"] = {
        "relation": "source_author", "observed_name": "StepFun_ai",
        "source_locator": "context_0", "source_excerpt": post.quoted_text,
    }
    complete = transport.messages_create

    def classify(**kwargs):
        if kwargs["model"].startswith("deepseek"):
            return complete(**kwargs)
        return answers(json.loads(kwargs["messages"][0]["content"]))

    monkeypatch.setattr(transport, "messages_create", classify)
    runner.cycle_kind = "enrichment"
    runner._run_post_fetch([], run_id="ordinary-step5-selector")
    saved, = read_publication_findings(post.pk)
    assert not saved["finding"].get("issuer_evidence")
    from core.classified_product_releases import replay_saved_publisher

    post.refresh_from_db()
    owner_evidence = replay_saved_publisher(saved["finding"], post).get("issuer_evidence")
    resolved = proof in {"official", "approval_later", "explicit_denial"}
    if resolved:
        assert owner_evidence and owner_evidence["relation"] == "source_author", (post.native_author_id, saved["finding"])
    outcome = process_saved_findings()
    card, = [entry for entry in release_page()["entries"] if entry["name"] == "Step 5"]
    if not resolved:
        assert card["product_key"] is None
        assert not models.Product.objects.filter(display_name="Step 5").exists()
        return

    assert card["product_key"] is not None, (outcome, owner_evidence, saved["finding"])
    product = models.Product.objects.get(display_name="Step 5")
    assert product.brand_id == brand.pk
    assert product.pk not in {preview.pk, previous.pk}
    assert card["product_key"] == str(product.product_key)
    source, _ = models.DataSource.objects.get_or_create(
        pk="opencode", defaults={"name": "OpenCode", "source_type": "model_adoption"},
    )
    register_definitions(sources={"opencode"})
    source.enabled = True
    source.metadata["use_policy"] = (
        {use: decision() for use in USES} if proof == "official"
        else {"collection": decision("prohibited")} if proof == "explicit_denial" else {}
    )
    source.save(update_fields=["enabled", "metadata"])
    origin = "https://opencode.ai/data"
    native_id = "stepfun/step-5"
    steps = []
    cache.clear()

    def provider(request):
        if request.url.host != "opencode.ai":
            return httpx.Response(404)
        path = request.url.path
        steps.append(path)
        if path == "/data/llms.txt":
            return httpx.Response(200, text=f"## Labs\n- [StepFun]({origin}/stepfun.md): 2 models\n")
        if path == "/data/stepfun.json":
            return httpx.Response(200, json={
                "page": origin + "/stepfun", "lab": {"id": "stepfun", "name": "StepFun"},
                "models": [
                    {"id": native_id, "name": "Step 5", "page": f"{origin}/{native_id}"},
                    {"id": native_id + "-preview", "name": "Step 5 Preview", "page": f"{origin}/{native_id}-preview"},
                ],
            })
        assert path == f"/data/{native_id}.json"
        now = timezone.now()
        return httpx.Response(200, json={
            "page": f"{origin}/{native_id}", "updatedAt": now.isoformat(),
            "model": {"id": native_id, "name": "Step 5", "lab": "stepfun", "labName": "StepFun"},
            "usage": {"daily": [{"date": now.date().isoformat(), "tokens": 805000000000}]},
        })

    with httpx.Client(transport=httpx.MockTransport(provider)) as provider_client:
        if proof != "official":
            result = collect_due_release_metrics(client=provider_client, confirm_identities=True)
            metrics = models.SourceSubjectMapping.objects.filter(
                source_id="opencode", subject__product=product, purpose="metric",
            )
            original_contract = metrics.get().contract
            original_policy = original_contract.source_configuration["opencode"]["use_policy"]
            assert not result["applied"] and not models.MetricValue.objects.exists()
            assert steps == ["/data/llms.txt", "/data/stepfun.json", f"/data/{native_id}.json"]
            steps.clear()
            source.metadata["use_policy"] = {use: decision() for use in USES}
            source.save(update_fields=["metadata"])
        result = collect_due_release_metrics(client=provider_client, confirm_identities=True)
    if proof != "official":
        original_contract.refresh_from_db()
        assert original_contract.source_configuration["opencode"]["use_policy"] == original_policy
    if proof == "explicit_denial":
        assert not result["applied"] and not steps and metrics.count() == 1
        assert not models.MetricValue.objects.exists()
        return
    assert result["applied"] == 1, result
    expected = [f"/data/{native_id}.json"]
    if proof == "official":
        expected = ["/data/llms.txt", "/data/stepfun.json", f"/data/{native_id}.json", *expected]
    else:
        assert metrics.count() == 2
    assert steps == expected
    reading = models.MetricValue.objects.get(
        observation__mapping__source_id="opencode", source_metric__metric_key="tokens",
    )
    assert reading.observation.mapping.subject.product_id == product.product_key
    assert reading.integer_value == 805000000000
    assert post.fetched_at <= reading.observation.observed_at <= post.fetched_at + timedelta(minutes=15)
    if proof == "approval_later":
        from unittest.mock import patch

        from django.db import connections
        from django.test import Client

        serving, *_ = request.getfixturevalue("serving_login")
        with patch.object(connections["default"], "connection", serving):
            response = Client().get("/general/chart/", {"release": card["id"]}, secure=True)
        assert response.status_code == 200, response.content
        latest, = [value for value in response.json()["latest_observations"] if value["key"] == "opencode:tokens"]
        assert str(latest["observation_id"]) == str(reading.observation_id)
    from urllib.parse import urlsplit

    from playwright.sync_api import expect, sync_playwright

    settings.SECURE_SSL_REDIRECT = False
    server = request.getfixturevalue("live_server")
    with sync_playwright() as driver:
        browser = driver.chromium.launch(headless=True)
        for ui_locale, browser_locale, period_label in (
            ("en", "en-US", "Data through"),
            ("zh-cn", "zh-CN", "数据截至"),
            ("ja", "ja-JP", "集計時点"),
        ):
            page = browser.new_page(viewport={"width": 1280, "height": 900}, locale=browser_locale)
            page.route("**/*", lambda route: route.continue_() if (
                urlsplit(route.request.url).netloc == urlsplit(server.url).netloc
            ) else route.abort())
            page.goto(f"{server.url}/pulse?locale={ui_locale}")
            tile = page.locator(".release-card").filter(has=page.get_by_role("heading", name="Step 5", exact=True))
            with page.expect_response(lambda reply: "/general/chart/?" in reply.url) as captured:
                tile.locator('a[href*="release="]').click()
            assert captured.value.status == 200, captured.value.text()
            chart = captured.value.json()
            latest, = [value for value in chart["latest_observations"] if value["key"] == "opencode:tokens"]
            assert str(latest["observation_id"]) == str(reading.observation_id)
            assert latest["source_period_end"] == reading.window_end_at.isoformat()
            assert latest["period_status"] == "partial"
            assert not any(
                point["raw"] is not None
                for line in chart["lines"] if line["key"] == "opencode:tokens"
                for point in line["points"]
            )
            shown = page.locator("#ce-latest-values li").get_by_text("805,000,000,000", exact=False)
            expect(shown).to_be_visible()
            expect(shown).to_contain_text(period_label)
            page.close()
        browser.close()


@pytest.mark.parametrize("update_first", [False, True])
def test_step_5_selector_launch_dossier_wins_in_either_intake_order(
    monkeypatch, settings, tmp_path, update_first,
):
    from core.pulse_readers import release_sources
    from core.release_chart_handoff import resolve_pulse_chart_release
    from monitor import pulse_control
    from monitor.pulse_processing import process_saved_findings

    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = False
    pulse_control.initialize(directory=tmp_path, state="running", actor="fixture", reason="test")
    original_id, update_id = "2127465432810402183", "9000000000000000002"
    first_id, second_id = (update_id, original_id) if update_first else (original_id, update_id)
    state, runner, transport = setup_cycle(monkeypatch, sentinel=True, post_id=first_id)
    brand = models.Brand.objects.create(nickname="stepfun", display_name="StepFun")
    official = models.Account.objects.create(
        author_id="1888791214864072705", handle="StepFun_ai", display_name="StepFun",
    )
    role, _ = models.Role.objects.get_or_create(key="official")
    models.BrandAccount.objects.create(brand=brand, account=official, role=role)
    # Starting catalog state only. The normal resolver must independently join
    # each report and the test supplies neither a Post/Product edge nor a dossier.
    product = models.Product.objects.create(
        brand=brand, display_name="Step 5", product_type=models.ProductType.objects.get(code="model-llm"),
    )
    news = models.Account.objects.create(author_id="123456789", handle="independentreporter")
    now = timezone.now()
    update_day = (now - timedelta(days=1)).date()
    update_text = f"Step 5 from StepFun is now available on the Qoder CLI as of {update_day}."
    launch = "Our latest flagship for agentic work is now live across Qoder. Pick Step 5 in the model selector."
    lead = "If you tried HungerG in Qoder, you got an early look at Step 5."
    original_response = transport.messages_create
    novelty = None

    def classify(**kwargs):
        if kwargs["model"].startswith("deepseek"):
            return original_response(**kwargs)
        return answers(json.loads(kwargs["messages"][0]["content"]), choices={"release:0:novelty": novelty})

    monkeypatch.setattr(transport, "messages_create", classify)
    runner.cycle_kind = "enrichment"

    def publish(post):
        nonlocal novelty
        update = post.pk == update_id
        novelty = "availability_update" if update else "new_release"
        post.author = news if update else official
        post.native_author_id = post.author.author_id
        post.author_handle = post.author.handle
        post.created_at = now - timedelta(days=1 if update else 2)
        post.tweet_url = f"https://x.com/{post.author_handle}/status/{post.pk}"
        post.text = update_text if update else f"{lead}\n\n{launch}"
        post.save()
        transport.document = extraction()
        transport.document["entities"] = []
        finding, = transport.document["release_findings"]["findings"]
        finding.update(observed_name="Step 5", category="model-llm")
        excerpt = update_text if update else launch
        finding["assertions"][0].update(
            claim_kind="availability" if update else "release_report",
            assertion_text=excerpt, source_excerpt=excerpt, access_channel="api" if update else None,
            effective={"precision": "day" if update else "unknown",
                       "value": update_day.isoformat() if update else None, "timezone": None},
        )
        runner._run_post_fetch([], run_id=f"step5-selector-order-{post.pk}")
        saved, = read_publication_findings(post.pk)
        assert saved["finding"]["novelty"] == novelty
        result = process_saved_findings()
        assert result["failed"] == 0
        return saved

    first = publish(state.post)
    second_post = models.Post.objects.create(tweet_id=second_id, lang="en", lang_detected="en")
    cycle._persist_attribution(second_post, ["_unattributed"], [], allow_unattributed=True)
    models.PostEnrichmentState.objects.create(post=second_post, translation_status="succeeded")
    second = publish(second_post)
    original, update = (second, first) if update_first else (first, second)
    from core.product_release_pipeline import canonical_dossier

    assert original["dossier_id"] != update["dossier_id"]
    assert str(canonical_dossier(update["dossier_id"]).pk) == original["dossier_id"]
    assert models.Product.objects.count() == 1
    chart = resolve_pulse_chart_release(update["dossier_id"])
    assert chart.product_key == product.product_key and chart.date is None
    assert chart.update_date == update_day
    assert {row["post_id"] for row in release_sources(original["dossier_id"])["entries"]} == {original_id, update_id}
    saved_update, = read_publication_findings(update_id)
    assert saved_update["finding"]["assertions"][0]["effective_date"] == update_day.isoformat()


@pytest.mark.parametrize("proof", ["literal", "unknown", "ambiguous", "negative", "future", "variant", "quoted"])
def test_ordinary_dated_chinese_report_reuses_only_the_named_existing_brand(
    client, monkeypatch, settings, proof,
):
    from core.pulse_readers import release_page
    from monitor.pulse_processing import process_saved_findings
    from monitor.tasks import recover_due_product_releases

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    settings.BENCHMARK_COLLECTION_ENABLED = False
    monkeypatch.setattr(recover_due_product_releases, "apply_async", lambda **kwargs: None)
    state, runner, transport = setup_cycle(monkeypatch, sentinel=True, post_id="2127425691864232396")
    post = state.post
    post.author_handle = "MUMUAI66"
    post.tweet_url = f"https://x.com/{post.author_handle}/status/{post.pk}"
    post.created_at = datetime(2026, 11, 30, 15, 33, 5, tzinfo=timezone.get_fixed_timezone(0))
    name = "Hy3D 3.6"
    excerpt = "混元 11 月 27 日刚发布的 Hy3D 3.6，每天还能白嫖 5 次 3D 生成。"
    if proof == "unknown":
        excerpt = excerpt.replace("混元", "未录厂商")
    if proof == "negative":
        excerpt = excerpt.replace("刚发布", "尚未发布")
    if proof == "future":
        excerpt = excerpt.replace("11 月 27 日刚发布", "12 月 12 日即将发布")
    if proof == "variant":
        excerpt = excerpt.replace(name, name + " Preview")
    if proof == "quoted":
        post.is_quote = True
        post.quoted_author_handle = "another_account"
        post.quoted_text = excerpt
        post.text = "腾讯云 TokenHub 现有多项体验权益。"
    else:
        post.text = "语言模型、视频、3D 生成全覆盖；" + excerpt
    post.save()
    brand = models.Brand.objects.create(nickname="hunyuan", display_name="Hunyuan", display_name_zh_cn="混元")
    if proof == "ambiguous":
        models.Brand.objects.create(nickname="duplicate-label", display_name_zh_cn="混元")

    transport.document["entities"] = []
    item, = transport.document["release_findings"]["findings"]
    item.update(observed_name=name, version="3.6", category="model-other")
    item["assertions"][0].update(
        claim_kind="release_report", assertion_text=excerpt, source_excerpt=excerpt,
        source_locator="context_0" if proof == "quoted" else "post", access_channel="api",
    )
    if proof == "literal":
        item["assertions"][0]["effective"] = {"precision": "day", "value": "2026-11-27", "timezone": None}
    complete = transport.messages_create

    def classify(**kwargs):
        if kwargs["model"].startswith("deepseek"):
            return complete(**kwargs)
        return answers(json.loads(kwargs["messages"][0]["content"]), choices={"release:0:category": "model-other"})

    monkeypatch.setattr(transport, "messages_create", classify)
    runner.cycle_kind = "enrichment"
    runner._run_post_fetch([], run_id="hy3d-dated-report")
    saved, = read_publication_findings(post.pk)
    assert not saved["finding"].get("issuer_evidence")
    process_saved_findings()
    card, = [entry for entry in release_page()["entries"] if entry["name"] == name]
    if proof == "literal":
        product = models.Product.objects.get(display_name=name)
        assert product.brand_id == brand.pk
        assert card["product_key"] == str(product.product_key)
        assert any(day["value"] == "2026-11-27" for day in card["release_dates"])
        from monitor import single_brand_chart

        monkeypatch.setattr(single_brand_chart, "_LAST_BUILD_FINISHED", float("-inf"))
        chart = client.get("/general/chart/", {"release": card["id"]}, secure=True)
        assert chart.status_code == 200, chart.content
        assert chart.json()["product"]["release_date"] == "2026-11-27"
        assert chart.json()["latest_observations"] == []
    else:
        assert card["product_key"] is None
        assert not models.Product.objects.exists()
    assert not models.BrandAccount.objects.exists()
    assert not models.SourceSubjectMapping.objects.exists()
    assert not models.MetricValue.objects.exists()


@pytest.mark.parametrize("proof", [
    "exact", "wrong_actor", "wrong_quote", "future", "foreign_redirect", "ambiguous",
    "wrong_variant", "unreviewed", "direct_launch",
])
def test_ordinary_release_recovery_retains_the_native_status_inside_seed_audio_quote(
    monkeypatch, settings, proof,
):
    import httpx

    from core.pulse_readers import release_page
    from core.release_chart_collection import collect_due_release_metrics
    from monitor.tasks import recover_due_product_releases

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    settings.BENCHMARK_COLLECTION_ENABLED = True
    monkeypatch.setattr(recover_due_product_releases, "apply_async", lambda **kwargs: None)
    state, runner, transport = setup_cycle(monkeypatch, sentinel=True, post_id="2127467596400541922")
    post = state.post
    post.author_handle = "AiwithNomi"
    post.tweet_url = f"https://x.com/{post.author_handle}/status/{post.pk}"
    own_video = "https://t.co/QJQeHRFn07"
    post.text = f"Seed Audio can dub the locked cut in 30+ languages. {own_video}"
    post.entities = {"urls": [{"url": own_video, "expanded_url": post.tweet_url + "/video/1"}]}
    post.is_quote = True
    post.quoted_author_handle = "BytePlusGlobal"
    post.created_at = timezone.now() - timedelta(minutes=2)
    name = "Seed Audio 1.5"
    title = (
        f"Introducing {name}, our new audio model"
        if proof == "direct_launch" else f"Introducing video reference generation with {name}"
    )
    quote_link = "https://t.co/LuVsOqfJFH"
    quote_title = title + " Preview" if proof == "wrong_variant" else title
    quote = (
        f"{quote_title}\n\nGive it video and audio references to create dialogue, sound effects, "
        f"and music that match your visuals.\nSound is no longer a post-edit patch — "
        f"it's part of the creation workflow. {quote_link}"
    )
    if proof == "ambiguous":
        quote += " https://t.co/Other"
    post.quoted_text = quote
    post.save()

    account = models.Account.objects.create(
        author_id="1943470572450762752", handle="BytePlusGlobal", display_name="BytePlus",
    )
    role, _ = models.Role.objects.get_or_create(key="official")
    for nickname in ("seed", "doubao"):
        brand = models.Brand.objects.create(nickname=nickname, display_name=nickname.title())
        if proof != "unreviewed":
            models.BrandAccount.objects.create(brand=brand, account=account, role=role)

    transport.document["entities"] = []
    item, = transport.document["release_findings"]["findings"]
    item.update(observed_name=name, version="1.5", category="model-other")
    item["assertions"][0].update(
        claim_kind="release_signal",
        assertion_text=title if proof == "direct_launch" else f"{name} has video reference generation.",
        source_excerpt=title, source_locator="context_0", access_channel=None,
    )
    complete = transport.messages_create

    def classify(**kwargs):
        if kwargs["model"].startswith("deepseek"):
            return complete(**kwargs)
        return answers(json.loads(kwargs["messages"][0]["content"]), choices={"release:0:category": "model-other"})

    monkeypatch.setattr(transport, "messages_create", classify)
    runner.cycle_kind = "enrichment"
    runner._run_post_fetch([], run_id="seed-audio-quoted-feature")
    saved, = read_publication_findings(post.pk)
    assert saved["finding"]["category"] == "model-other"
    assert saved["finding"]["assertions"][0]["source_locator"] is None
    if proof == "direct_launch":
        assert saved["finding"]["novelty"] == "new_release"
        return
    if proof == "exact":
        assert saved["finding"]["novelty"] == "availability_update"

    status = "2127297773590712359"
    redirects, native = [], []

    def provider(request):
        redirects.append(str(request.url))
        assert str(request.url) == quote_link
        target = (
            "https://outside.example/BytePlusGlobal/status/" if proof == "foreign_redirect"
            else "https://twitter.com/BytePlusGlobal/status/"
        )
        return httpx.Response(301, headers={"location": target + status + "/video/1"})

    def native_status(handle, offering, budget, report_id, *, status_id):
        native.append((handle, offering, report_id, status_id))
        budget.remaining -= 1
        return [{
            "id": status, "author_handle": "BytePlusGlobal",
            "author_id": account.author_id if proof != "wrong_actor" else "123456789",
            "text": quote if proof != "wrong_quote" else quote.replace("your visuals", "someone else's work"),
            "created_at": (post.created_at + timedelta(days=1 if proof == "future" else -1)).isoformat(),
        }]

    monkeypatch.setattr("core.release_publisher_recovery._metered_publisher_lookup", native_status)
    with httpx.Client(transport=httpx.MockTransport(provider)) as client:
        result = collect_due_release_metrics(client=client, confirm_identities=True)
        evidence = models.EventDossierClaim.objects.filter(extraction_version="pulse-quoted-status-source-v1")
        if proof == "exact":
            claim = evidence.get()
            original = models.Post.objects.get(pk=status)
            assert original.author_id == account.pk and original.text == quote
            assert claim.source_locator == f"https://x.com/byteplusglobal/status/{status}"
            assert claim.source_excerpt == title and claim.effective_precision == "unknown"
            assert claim.reported_brand_id is None and claim.reported_product_id is None
            assert result["fresh_publisher_progress"]
            replay = collect_due_release_metrics(client=client, confirm_identities=True)
            assert not replay.get("fresh_publisher_progress")
            assert evidence.count() == 1
        else:
            assert not evidence.exists()
            assert not models.Post.objects.filter(pk=status).exists()
            assert not result.get("fresh_publisher_progress")

    assert redirects == ([] if proof in {"ambiguous", "wrong_variant", "unreviewed"} else [quote_link])
    assert native == (
        [("byteplusglobal", name, post.pk, status)]
        if proof in {"exact", "wrong_actor", "wrong_quote", "future"} else []
    )
    card, = [entry for entry in release_page()["entries"] if entry["name"] == name]
    assert card["product_key"] is None and card["timeline_date"] is None
    if proof == "exact":
        assert card["novelty"] == "availability_update"
    assert not models.Product.objects.exists()
    assert not models.MetricValue.objects.exists()


@pytest.mark.parametrize(
    "missing",
    [
        "nothing", "publisher_label", "repo_link", "capture", "native_owner",
        "counter", "zero_counter", "launch_date", "provider_policy",
        "model_category", "release_finding", "retry_timeout", "unauthorized", "rate_limited",
        "closed_model", "owner_recovered", "owner_conflict", "counter_recovered", "counter_invalid",
        "policy_recovered", "repo_recovered", "repo_recovered_late",
    ],
)
def test_ming_release_keeps_independent_prerequisites_separate(
    monkeypatch, settings, tmp_path, client, missing, request,
):
    """Exercise the worker and reader with offline provider responses."""
    from unittest.mock import patch

    import httpx
    from django.core.cache.backends.locmem import LocMemCache
    from django.db import connections

    from core.benchmark_attribution import USES
    from core.benchmark_metric_identity import register_definitions
    from core.pulse_readers import release_page
    from monitor import pulse_control, single_brand_chart
    from monitor.tasks import acquire_product_release, recover_due_product_releases
    from tests.test_benchmark_use_policy import decision

    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    settings.BENCHMARK_COLLECTION_ENABLED = True
    pulse_control.initialize(directory=tmp_path, state="running", actor="fixture", reason="test")
    monkeypatch.setattr(acquire_product_release, "apply_async", lambda **kwargs: None)
    scheduled = []
    monkeypatch.setattr(recover_due_product_releases, "apply_async", lambda **kwargs: scheduled.append(kwargs))
    register_definitions(sources={"hf"})
    hf = models.DataSource.objects.get(pk="hf")
    hf.enabled = True
    hf.metadata["use_policy"] = {} if missing in {"provider_policy", "policy_recovered"} else {use: decision() for use in USES}
    hf.save(update_fields=["enabled", "metadata"])

    repo = "inclusionAI/Ming-Image-0.2-Design"
    product_name = repo.split("/")[1]
    statement = (f"Ant Group liberó {product_name}, un modelo abierto (MIT) para generar pósters."
                 if missing != "publisher_label" else f"Ya está disponible {product_name}.")
    if missing == "closed_model":
        statement = f"{product_name} is a closed-source model."
    if missing != "launch_date":
        statement += " El lanzamiento fue el 22 de noviembre de 2026."
    fixture_state, runner, transport = setup_cycle(monkeypatch, sentinel=True)
    fixture_state.post.delete()
    post_id = "2127385288611946560"
    item = {
        "id": post_id,
        "author_handle": "joacoperezcoria",
        "author_id": "123456789",
        "tweet_url": f"https://x.com/joacoperezcoria/status/{post_id}",
        "created_at": timezone.now().isoformat(),
        "text": statement,
        "brand_ids": ["_unattributed"],
        "_discovery_lane": "models",
        "lang": "es",
    }
    if missing == "launch_date":
        # Preserve the archived report, including its expanded short link.
        item["text"] = (
            "Ant Group liberó Ming-Image-0.2-Design, un modelo abierto (MIT) para generar "
            "pósters y pantallas de apps con texto legible.\n\n"
            "Lo malo: lo probaron con una placa de 80 GB. Mi GTX 1660 Ti mira desde lejos 😅\n\n"
            "Ustedes con qué generan imágenes?\n\nhttps://t.co/s3UhmQEeZR"
        )
        statement = item["text"].split("\n", 1)[0]
        item["entities"] = {"urls": [{
            "url": "https://t.co/s3UhmQEeZR", "expanded_url": f"https://huggingface.co/{repo}",
        }]}
    elif missing not in {"repo_link", "repo_recovered", "repo_recovered_late"}:
        item["text"] += f" https://huggingface.co/{repo}"
    assert runner._persist_items([item])[0] == 1
    first_commit = datetime.fromisoformat(item["_db_committed_at"])
    post = models.Post.objects.get(pk=post_id)
    transport.document["entities"] = []
    findings = transport.document["release_findings"]["findings"]
    finding = findings[0]
    finding.update(observed_name=product_name, category="model-other")
    finding["assertions"][0].update(
        claim_kind="release_report", assertion_text=statement,
        source_excerpt=post.text.split("\n", 1)[0],
    )
    if missing != "launch_date":
        finding["assertions"][0].update(
            claim_kind="source_stated_release",
            effective={"precision": "day", "value": "2026-11-22", "timezone": None},
        )
    if missing not in {"publisher_label", "closed_model"}:
        finding["issuer_evidence"] = {
            "relation": "attributed_party", "source_locator": "post",
            "source_excerpt": statement, "observed_name": "Ant Group",
        }
    if missing == "release_finding":
        findings.clear()

    original = transport.messages_create

    def classify(**kwargs):
        if kwargs["model"].startswith("deepseek") or not findings:
            return original(**kwargs)
        response = answers(
            json.loads(kwargs["messages"][0]["content"]),
            choices={"release:0:category": "other" if missing == "model_category" else "model-other"},
        )
        if "issuer_evidence" in finding:
            response["answers"]["release:0:issuer_supported"]["noul"] = 0.9
        return response

    monkeypatch.setattr(transport, "messages_create", classify)
    runner.cycle_kind = "enrichment"
    runner._run_post_fetch([], run_id=f"ming-fixture-{missing}")
    if missing in {"repo_link", "closed_model"}:
        row, = read_publication_findings(post_id)
        assert row["finding"]["candidate_repo_id"] is None
        assert row["finding"]["repository_stop_reason"] == (
            "no_exact_hf_model_link_in_post" if missing == "repo_link" else "repository_search_ineligible"
        )
    assert not models.Account.objects.filter(data_source_id="hf").exists()
    assert not models.Product.objects.exists()
    assert not models.MetricValue.objects.exists()
    requests = []
    fail_fetch = True
    omit_counter = True
    real_client = httpx.Client

    def provider(http_request):
        if http_request.url.path != f"/api/models/{repo}":
            return httpx.Response(404)
        requests.append(http_request.url.path)
        if missing == "capture":
            return httpx.Response(404)
        if missing == "unauthorized":
            return httpx.Response(401)
        if missing == "rate_limited":
            return httpx.Response(429, headers={"Retry-After": "1200"})
        if missing == "retry_timeout" and fail_fetch:
            raise httpx.ReadTimeout("fixture exact lookup timeout", request=http_request)
        payload = {
            "id": repo, "author": "inclusionAI", "createdAt": "2026-11-22T00:00:00.000Z",
            "private": False, "disabled": False, "_id": "69c249b42762128935c433b6",
            "sha": "3538f4c311cf8f5256d631ddb7f47793f741aa2e",
            "pipeline_tag": "text-to-image",
        }
        expanded = "author" in http_request.url.params.get_list("expand")
        if missing == "native_owner" or (missing == "owner_recovered" and not expanded):
            payload.pop("author")
        if missing == "owner_conflict":
            payload["author"] = "unrelated"
        counters_only = set(http_request.url.params.get_list("expand")) == {
            "downloads", "downloadsAllTime", "likes",
        }
        if missing == "counter_invalid":
            payload["downloads"] = "invalid"
        elif missing != "counter" and (missing != "counter_recovered" or not (counters_only and omit_counter)):
            payload["downloads"] = 0 if missing == "zero_counter" else 1300
        return httpx.Response(200, json=payload)

    monkeypatch.setattr(
        httpx, "Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(provider), **kwargs),
    )
    scheduled.clear()
    result = recover_due_product_releases()
    if missing in {"retry_timeout", "unauthorized", "rate_limited", "capture"}:
        job = models.CollectionJob.objects.get(targets__target_role="exact_model")
        retry = next(row for row in result["jobs"] if row["job_id"] == str(job.pk))
        if missing == "retry_timeout":
            assert job.next_retry_at < post.fetched_at + timedelta(minutes=15)
            assert retry["fresh_acquisition_retry_at"] == job.next_retry_at.isoformat()
            assert any(item.get("countdown", 0) > 0 for item in scheduled)
            assert not models.MetricValue.objects.exists()
            fail_fetch = False
            retry_at = job.next_retry_at + timedelta(seconds=1)
            monkeypatch.setattr(timezone, "now", lambda: retry_at)
            recover_due_product_releases()
        else:
            assert "fresh_acquisition_retry_at" not in retry
            assert job.next_retry_at > post.fetched_at + timedelta(minutes=15)
    if missing in {"repo_recovered", "repo_recovered_late"}:
        if missing == "repo_recovered_late":
            from scripts.benchmark_download_collector import sources

            later_time = first_commit + timedelta(minutes=15, seconds=1)

            class CaptureClock(datetime):
                @classmethod
                def now(cls, tz=None):
                    return later_time.astimezone(tz) if tz else later_time.replace(tzinfo=None)

            monkeypatch.setattr(timezone, "now", lambda: later_time)
            monkeypatch.setattr(sources, "datetime", CaptureClock)
        assert not requests and not models.MetricValue.objects.exists()
        assert [entry["name"] for entry in release_page()["entries"]] == [product_name]
        later_id = "2127385288611946561"
        later = {
            key: value for key, value in item.items()
            if not key.startswith("_db_") and not key.startswith("_persisted_")
        }
        later.update(id=later_id, in_reply_to_id=post_id, created_at=timezone.now().isoformat(),
                     text=f"{statement} https://huggingface.co/{repo}",
                     tweet_url=f"https://x.com/joacoperezcoria/status/{later_id}")
        assert runner._persist_items([later])[0] == 1
        original_fetched_at = post.fetched_at
        assert runner._persist_items([dict(item)])[1] == 1
        post.refresh_from_db()
        assert post.fetched_at == original_fetched_at
        runner._run_post_fetch([], run_id="ming-fixture-repository-later")
        recover_due_product_releases()
        recover_due_product_releases()
    if missing == "owner_recovered":
        recover_due_product_releases()
        owner = models.EventDossierClaim.objects.get(extraction_version="pulse-hf-repository-owner-v1")
        expanded_receipt = models.CollectionObservation.objects.get(projection_kind="hf-release-expanded-v1")
        assert owner.source_archive_id == expanded_receipt.inputs.get().input_request.archive_id
    if missing in {"counter", "counter_recovered", "counter_invalid"}:
        error = "hf_downloads_invalid" if missing == "counter_invalid" else "hf_downloads_missing"
        assert models.CollectionObservation.objects.filter(error_code=error).exists()
        if missing == "counter_recovered":
            retry_at = result["chart_metrics"].get("fresh_retry_at")
            assert retry_at and not models.MetricValue.objects.exists()
            omit_counter = False
            after_retry = datetime.fromisoformat(retry_at) + timedelta(seconds=1)
            monkeypatch.setattr(timezone, "now", lambda: after_retry)
            recover_due_product_releases()
    if missing == "policy_recovered":
        assert not models.MetricValue.objects.exists()
        recover_due_product_releases()
        assert models.CollectionScopeRun.objects.filter(
            scope_kind="release_metric_followup", error_code="source_use_policy_missing",
        ).exists()
        hf.metadata["use_policy"] = {use: decision() for use in USES}
        hf.save(update_fields=["metadata"])
        recover_due_product_releases()
    cards = [row for row in release_page()["entries"] if row["name"] == product_name]
    assert bool(cards) == (missing != "release_finding")
    if missing in {"repo_link", "model_category", "release_finding", "closed_model"}:
        assert not requests
    if missing not in {
        "nothing", "launch_date", "publisher_label", "zero_counter", "retry_timeout",
        "owner_recovered", "counter_recovered", "policy_recovered", "repo_recovered", "repo_recovered_late",
    }:
        assert not models.MetricValue.objects.exists()
        return

    card, = cards
    if missing in {"repo_recovered", "repo_recovered_late"}:
        assert set(models.EventDossierSource.objects.filter(event_dossier_id=card["id"])
                   .exclude(post=None).values_list("post_id", flat=True)) == {post_id, later_id}
    monkeypatch.setattr(single_brand_chart, "cache", LocMemCache(f"ming-matrix-{missing}", {}))
    monkeypatch.setattr(single_brand_chart, "_LAST_BUILD_FINISHED", float("-inf"))
    serving, *_ = request.getfixturevalue("serving_login")
    with patch.object(connections["default"], "connection", serving):
        page = client.get("/pulse", secure=True)
        assert f'release={card["id"]}' in page.content.decode()
        chart = client.get("/general/chart/", {"release": card["id"]}, secure=True)
    assert chart.status_code == 200, chart.content
    reading, = [row for row in chart.json()["latest_observations"] if row["key"] == "hf:downloads"]
    value = models.MetricValue.objects.get(pk=reading["value_id"])
    assert card["product_key"] == str(value.observation.mapping.subject.product_id)
    assert str(reading["value"]) == ("0" if missing == "zero_counter" else "1300")
    if missing == "repo_recovered_late":
        assert value.observation.observed_at > first_commit + timedelta(minutes=15)
    else:
        assert first_commit <= value.observation.observed_at <= first_commit + timedelta(minutes=15)
    assert card["brand"] is None and card["companies"] == []
    if missing == "launch_date":
        assert card["timeline_date"] is None
