"""Release intake must preserve uncertainty and immutable evidence in PostgreSQL."""

import pytest
from django.db import IntegrityError, transaction

from core import models
from core.event_dossiers import add_claim, attach_source, create_dossier, identity_key

pytestmark = [pytest.mark.requires_postgres, pytest.mark.django_db(transaction=True)]


def evidence(key):
    event = create_dossier(
        event_kind="product_release", identity_key=identity_key("test-intake", key)
    )
    post = models.Post.objects.create(tweet_id=key, text="Announcing something new")
    source = attach_source(event.pk, post_id=post.pk)
    claim = add_claim(
        source.pk,
        claim_kind="announcement",
        scope_key="unknown",
        assertion_text=post.text,
        source_excerpt=post.text,
        extraction_version="test-v1",
    )
    return event, claim


def test_intake_decision_cannot_use_another_dossiers_evidence_or_be_rewritten():
    event, claim = evidence("decision-one")
    _, other = evidence("decision-two")
    values = {
        "event_dossier": event,
        "supporting_claim": claim,
        "outcome": "pending",
        "actor": "test",
        "method_version": "test-v1",
        "reason": "Identity unresolved",
        "input_hash": "a" * 64,
    }
    saved = models.EventDossierIntakeDecision.objects.create(**values)
    with pytest.raises(IntegrityError), transaction.atomic():
        models.EventDossierIntakeDecision.objects.filter(pk=saved.pk).update(
            outcome="scam"
        )
    values.update(supporting_claim=other, input_hash="b" * 64)
    with pytest.raises(IntegrityError), transaction.atomic():
        models.EventDossierIntakeDecision.objects.create(**values)


def test_intake_decision_requires_a_reason_and_a_known_outcome():
    event, claim = evidence("invalid-decision")
    values = {
        "event_dossier": event,
        "supporting_claim": claim,
        "outcome": "confirmed",
        "actor": "test",
        "method_version": "test-v1",
        "reason": "",
        "input_hash": "a" * 64,
    }
    with pytest.raises(IntegrityError), transaction.atomic():
        models.EventDossierIntakeDecision.objects.create(**values)


def test_source_claim_product_reference_is_immutable_and_foreign_key_checked():
    import importlib
    import uuid
    from types import SimpleNamespace

    from django.apps import apps
    from django.db import connection
    from django.db.models.deletion import ProtectedError

    _, original = evidence("reported-parent-identity")
    product = models.Product.objects.create(repo_id="test/parent", display_name="parent")
    values = {
        "claim_kind": "release_context", "scope_key": "reported-parent",
        "assertion_text": "Source reports parent", "source_excerpt": "test/parent",
        "extraction_version": "test-v1", "reported_product_id": product.pk,
    }
    resolved = add_claim(original.event_dossier_source_id, **values)
    assert resolved.reported_product_id == product.pk
    with pytest.raises(ProtectedError):
        product.delete()
    migration = importlib.import_module("core.migrations.0214_dossier_claim_reported_product")
    with pytest.raises(RuntimeError, match="Preserve reported Product references"):
        migration.refuse_loss(apps, SimpleNamespace(connection=connection))
    assert add_claim(original.event_dossier_source_id, **values).pk == resolved.pk
    original.refresh_from_db()
    assert original.reported_product_id is None
    with pytest.raises(ValueError, match="not a valid choice"):
        add_claim(original.event_dossier_source_id, **{**values, "reported_product_id": 999999999})
    raw = models.EventDossierClaim.objects.filter(pk=resolved.pk).values().get()
    raw.update(id=uuid.uuid4(), claim_hash="b" * 64, reported_product_id=999999999)
    with pytest.raises(IntegrityError), transaction.atomic():
        models.EventDossierClaim.objects.create(**raw)
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
    with pytest.raises(IntegrityError), transaction.atomic():
        models.EventDossierClaim.objects.filter(pk=resolved.pk).update(reported_product=None)


def test_stored_post_replay_keeps_unknown_release_and_is_idempotent():
    from datetime import timedelta

    from django.utils import timezone

    from core.product_release_pipeline import persist_source
    from core.product_release_replay import ReplayWindow
    from core.product_release_sources import post_page

    now = timezone.now()
    models.Post.objects.create(
        tweet_id="unknown-release", text="Today we announce a new model", created_at=now
    )
    rows = post_page(
        ReplayWindow(now - timedelta(minutes=1), now + timedelta(minutes=1))
    )
    assert len(rows) == 1
    first = persist_source(rows[0])
    assert first["disposition"] == "pending"
    counts = (
        models.EventDossier.objects.count(),
        models.EventDossierClaim.objects.count(),
        models.EventDossierIntakeDecision.objects.count(),
    )
    assert persist_source(rows[0])["dossier_ids"] == first["dossier_ids"]
    assert counts == (
        models.EventDossier.objects.count(),
        models.EventDossierClaim.objects.count(),
        models.EventDossierIntakeDecision.objects.count(),
    )
    assert not models.ProductReleaseDetail.objects.exists()
    assert not models.Product.objects.exists()


@pytest.mark.parametrize(
    ("text", "retweet", "quoted_id", "expect_publisher"),
    [
        ("Excited to announce Nanbeige4.3-33B!", False, None, True),
        ("We announce NewModel-3 today!", False, None, True),
        ("Excited to announce NewModel-3!", True, None, False),
        ("Excited to announce NewModel-3!", False, "123", False),
        ("Will we announce NewModel-3?", False, None, False),
        ("OtherLab announced NewModel-3 today!", False, None, False),
        ('OtherLab says: "Excited to announce NewModel-3!', False, None, False),
    ],
)
def test_unfamiliar_publisher_link_stays_provisional_and_source_specific(
    text, retweet, quoted_id, expect_publisher
):
    from core.product_release_pipeline import persist_source
    from core.product_release_sources import stored_posts

    quoted = models.Post.objects.create(tweet_id=quoted_id, text="Original post") if quoted_id else None
    post = models.Post.objects.create(
        tweet_id="provisional-source", text=text, author_handle="newlab",
        author_name="New Lab", is_retweet=retweet, quoted_status_id=quoted,
    )
    source = stored_posts([post.pk])[0]
    result = persist_source(source)
    assert result["disposition"] == "pending"
    dossier = models.EventDossier.objects.get(pk=result["dossier_ids"][0])
    claims = dossier.sources.get(post=post).claims.filter(scope_key="observed_publisher")
    assert claims.count() == int(expect_publisher)
    milestones = dossier.sources.get(post=post).claims.filter(claim_kind_reference__code="announcement")
    if retweet or text.startswith("OtherLab says:"):
        assert not milestones.exists()
    if text.startswith("Excited to announce") and not retweet and not quoted_id:
        assert milestones.count() == 1
    if expect_publisher:
        claim = claims.get()
        publisher = claim.reported_brand_discovery_candidate
        assert publisher.observed_name == "New Lab"
        assert publisher.verification_status == "pending"
        assert publisher.source_post_id == post.pk
        assert not dossier.reviews.exists()
        persist_source(source)
        assert claims.count() == 1
        assert models.BrandDiscoveryCandidate.objects.filter(pk=publisher.pk).count() == 1
    else:
        assert not models.BrandDiscoveryCandidate.objects.exists()


@pytest.mark.parametrize("mode", ["existing_first", "generic_first", "family", "multiple", "excluded", "fraud", "version_collision", "rejected_anchor", "reviewed_product_generic", "reviewed_product_rejected"])
def test_single_named_announcement_reuses_source_dossier_without_merging_ambiguities(mode):
    from core.product_release_pipeline import persist_source, record_intake_decision
    from core.product_release_sources import stored_posts

    text = ("We announce GLM-5.3 today." if mode in {"reviewed_product_generic", "reviewed_product_rejected"} else
            "We announce Model3 and Model4 today." if mode == "family" else
            "We announce Model-3 today." if mode == "version_collision" else
            "I've released OpenZero Fusion Qwen3-4B Agentic—a standalone local model.")
    post = models.Post.objects.create(tweet_id="named-reconciliation", text=text)
    source = stored_posts([post.pk])[0]
    if mode == "fraud":
        from dataclasses import replace

        from core.product_release_intake import FraudDecision

        source = replace(source, record=replace(source.record, fraud=FraudDecision(
            kind="scam", locator="test-evidence", reason="Documented impersonation"
        )))
    generic = None
    if mode in {"generic_first", "excluded", "reviewed_product_generic"}:
        generic = models.EventDossier.objects.get(pk=persist_source(source)["dossier_ids"][0])
        if mode == "excluded":
            evidence = generic.sources.get(post=post).claims.filter(
                claim_kind_reference__code="release_signal"
            ).first()
            record_intake_decision(generic.pk, claim_id=evidence.pk, outcome="non_release",
                                   actor="test", reason="Existing reviewed exclusion")
    target = create_dossier(event_kind="product_release", identity_key=identity_key("test-target", mode))
    linked = attach_source(target.pk, post_id=post.pk)
    scope = ("release/glm-5-3" if mode in {"reviewed_product_generic", "reviewed_product_rejected"} else
             "lab/model3" if mode in {"family", "version_collision"} else
             "openzero/openzero-fusion-qwen3-4b-agentic")
    target_claim = add_claim(linked.pk, claim_kind="announcement", scope_key=scope,
                             assertion_text=text, source_excerpt=text, extraction_version="test-v1")
    review = None
    if mode in {"generic_first", "reviewed_product_generic"}:
        from django.utils import timezone

        from core.event_dossiers import ProductReleaseInput
        from core.product_release_pipeline import review_release

        product = models.Product.objects.create(repo_id="lab/GLM-5.3") if mode == "reviewed_product_generic" else None
        review = review_release(target.pk, release=ProductReleaseInput(
                                    observed_name="GLM-5.3" if product else "OpenZero Fusion Qwen3-4B Agentic",
                                    product_key=product.product_key if product else None),
                                claim_ids=[target_claim.pk], actor="test", reason="Existing provisional review",
                                evidence_cutoff_at=timezone.now())
    if mode in {"rejected_anchor", "reviewed_product_rejected"}:
        from django.utils import timezone

        from core.event_dossiers import (
            ClaimDecision,
            ProductReleaseInput,
            complete_review,
        )

        rejected_product = models.Product.objects.create(repo_id="lab/GLM-5.3") if mode == "reviewed_product_rejected" else None
        complete_review(target.pk, expected_current_review_id=None, display_title="Other release",
                        review_state="provisional", evidence_cutoff_at=timezone.now(),
                        method_version="test", actor="test", reason="Source claim rejected",
                        claims=[ClaimDecision(target_claim.pk, "rejected", "Not this release")],
                        product_release=ProductReleaseInput(observed_name="Other release",
                            product_key=rejected_product.product_key if rejected_product else None))
    if mode == "multiple":
        other = create_dossier(event_kind="product_release", identity_key=identity_key("test-other", mode))
        other_source = attach_source(other.pk, post_id=post.pk)
        add_claim(other_source.pk, claim_kind="announcement", scope_key="other/model4",
                  assertion_text=text, source_excerpt=text, extraction_version="test-v1")
    result = persist_source(source)
    if mode in {"existing_first", "generic_first", "reviewed_product_generic"}:
        assert result["dossier_ids"] == [str(target.pk)]
        if generic:
            generic.refresh_from_db()
            assert generic.merged_into_id == target.pk
        if review:
            target.refresh_from_db()
            assert target.current_review_id == review.pk
        assert target.sources.get(post=post).claims.filter(claim_kind_reference__code="release_signal").exists()
        before = models.EventDossierClaim.objects.count()
        assert persist_source(source)["dossier_ids"] == [str(target.pk)]
        assert models.EventDossierClaim.objects.count() == before
    else:
        assert result["dossier_ids"] != [str(target.pk)]
        if generic:
            generic.refresh_from_db()
            assert generic.merged_into_id is None


def test_saved_release_report_provides_search_lead_without_repository_link():
    from core.product_release_dossiers import record_release_report
    from core.product_release_pipeline import persist_source
    from core.product_release_sources import stored_posts

    post = models.Post.objects.create(
        tweet_id="saved-name-no-repository", text="Announcing Nanbeige4.3-33B"
    )
    brand = models.Brand.objects.create(nickname="nanbeige-test")
    event, _, _ = record_release_report(
        post=post,
        record={"model_name": "Nanbeige4.3-33B"},
        release_identity="unresolved-nanbeige",
        observed_name="Nanbeige4.3-33B",
        source_url=None,
        brand=brand,
        maturity_code="unknown",
        release_value=None,
        release_precision="unknown",
        extraction_version="saved-classification-v1",
    )
    report = models.EventDossierClaim.objects.get(
        event_dossier_source__event_dossier=event,
        claim_kind_reference__code="release_report",
    )
    source = stored_posts(["saved-name-no-repository"])[0]
    result = persist_source(source)
    assert result["dossier_ids"] == [str(event.pk)]
    assert result["search_leads"] == [
        {
            "term": "Nanbeige4.3-33B",
            "locator": f"event_dossier_claims:{report.pk}",
            "eligible": True,
        }
    ]
    assert result["references"] == []
    assert not models.Product.objects.exists()
    assert persist_source(source) == result


@pytest.mark.parametrize("status,outcome,private", [
    (200, "found", False), (200, "private", True), (200, "private_or_unverified", None),
    (401, "unauthorized", False), (403, "forbidden_or_throttled", False),
    (404, "missing_or_private", False), (429, "throttled", False),
])
def test_github_repository_reference_is_retained_as_unresolved_and_reused(status, outcome, private):
    import httpx

    from core.measurement_taxonomy import digest
    from core.product_release_acquisition import (
        drain_due_hf_acquisitions,
        execute_github_repository,
        queue_github_repository,
    )
    from core.product_release_pipeline import persist_source
    from core.product_release_sources import stored_posts

    assert not models.DataSource.objects.filter(pk="github").exists()
    models.Post.objects.create(tweet_id="github-release-lead", text=(
        "We release our agent at https://github.com/Example/Agent"
    ))
    source = stored_posts(["github-release-lead"])[0]
    first = persist_source(source)
    assert models.DataSource.objects.get(pk="github").enabled is False
    lead = models.EventDossierClaim.objects.get(scope_key__startswith="github_repo_lead:")
    assert lead.source_locator == "https://github.com/Example/Agent"
    assert "role is unresolved" in lead.assertion_text
    assert not models.Product.objects.exists()
    assert persist_source(source) == first
    assert models.EventDossierClaim.objects.filter(scope_key__startswith="github_repo_lead:").count() == 1
    job = queue_github_repository(lead.pk)
    assert job.targets.get().native_identifier == "Example/Agent"
    assert queue_github_repository(lead.pk).pk == job.pk
    assert job.dossier_claim_links.count() == 1
    assert not models.CollectionRequest.objects.exists()
    fabricated = add_claim(
        lead.event_dossier_source_id, claim_kind="release_context",
        scope_key="github_repo_lead:" + digest("other/unrelated"),
        assertion_text="Unrelated repository", source_excerpt="Unrelated repository",
        source_locator="https://github.com/other/unrelated", extraction_version="test-v1",
    )
    with pytest.raises(ValueError, match="differs from saved source"):
        queue_github_repository(fabricated.pk)
    assert models.CollectionJob.objects.count() == 1
    client = httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(
        status, json={"id": 42, "full_name": "Example/Agent", "private": private,
                   "created_at": "2026-10-01T10:00:00Z",
                   "stargazers_count": 7, "owner": {"login": "Example"}}
    )))
    batch = drain_due_hf_acquisitions(client=client, execute=True, job_ids=[str(job.pk)])
    assert batch["provider_calls"] == 1
    result = batch["jobs"][0]
    assert result["outcome"] == outcome and result["physical_requests"] == 1
    assert models.CollectionRequest.objects.get(attempt__run__job=job).http_status == status
    if outcome == "found":
        from core.collection_capture import observation_object_documents

        assert models.EventDossierClaim.objects.filter(scope_key__startswith="github_capture:").count() == 1
        observation = models.CollectionObservation.objects.get(projection_kind="github-release-exact-v1")
        payload, dimensions, _ = observation_object_documents(observation)
        assert payload["stargazers_count"] == 7 and dimensions["kind"] == "repository"
        snapshot = observation.resource_snapshot
        assert snapshot.native_stable_id == "42"
        assert snapshot.provider_created_at.isoformat() == "2026-10-01T10:00:00+00:00"
        assert snapshot.provider_created_precision == "instant"
        assert execute_github_repository(job.pk, client=client)["physical_requests"] == 0
        assert models.CollectionResourceSnapshot.objects.filter(observation=observation).count() == 1
        models.Post.objects.create(tweet_id="github-second-release", text=(
            "We launch another product at https://github.com/Example/Agent"
        ))
        persist_source(stored_posts(["github-second-release"])[0])
        second = models.EventDossierClaim.objects.get(
            scope_key__startswith="github_repo_lead:",
            event_dossier_source__post_id="github-second-release",
        )
        assert queue_github_repository(second.pk).pk == job.pk
        assert models.EventDossierClaim.objects.filter(scope_key__startswith="github_capture:").count() == 2
        assert models.CollectionRequest.objects.count() == 1
    else:
        job.refresh_from_db()
        assert job.last_attempt.status == "partial" and job.next_retry_at is not None
        assert not models.EventDossierClaim.objects.filter(scope_key__startswith="github_capture:").exists()
    assert not models.Product.objects.exists()


@pytest.mark.parametrize("observed_owner,role,ownership,linked", [
    (42, "dedicated_model", True, True), (99, "dedicated_model", True, False),
    (42, "dedicated_product", True, True), (99, "dedicated_product", True, False),
    (42, "family_repository", True, False), (42, "dedicated_model", False, False),
])
def test_github_release_reuses_only_a_matching_reviewed_dedicated_product(observed_owner, role, ownership, linked):
    import httpx

    from core.collection_identity import review_github_mapping
    from core.product_release_acquisition import (
        execute_github_repository,
        queue_github_repository,
    )
    from core.product_release_pipeline import persist_source
    from core.product_release_sources import stored_posts
    from tests.test_collection_identity import identities

    _, account, subject, repo = identities()
    mapping = review_github_mapping(
        subject=subject, repo=repo, role=role, version_selector="v2" if role == "family_repository" else None,
        evidence_url="https://github.com/publisher/family", reviewed_by="existing-review",
    )
    if not ownership:
        models.BrandAccount.objects.filter(account=account).delete()
    post = models.Post.objects.create(tweet_id="github-reviewed-product", text=(
        "We release our model at https://github.com/publisher/family"
    ))
    persist_source(stored_posts([post.pk])[0])
    lead = models.EventDossierClaim.objects.get(
        scope_key__startswith="github_repo_lead:", event_dossier_source__post=post,
    )
    job = queue_github_repository(lead.pk)
    payload = {**repo, "owner": {**repo["owner"], "id": observed_owner}}
    calls = []
    def respond(request):
        calls.append(request)
        return httpx.Response(200, json=payload)
    client = httpx.Client(transport=httpx.MockTransport(respond))
    first = execute_github_repository(job.pk, client=client)
    observation = models.CollectionObservation.objects.get(run_id=first["run_id"])
    assert observation.product_id == (subject.product.pk if linked else None)
    assert observation.mapping_id == (mapping.pk if linked else None)
    assert observation.mapping_sha256 == (mapping.mapping_hash if linked else None)
    assert observation.processing_outcome == "unresolved"
    assert not models.ProductReleaseDetail.objects.exists()
    assert execute_github_repository(job.pk, client=client)["physical_requests"] == 0
    assert len(calls) == 1 and models.Product.objects.count() == 1
    if linked:
        other = models.Product.objects.create(display_name="Other product")
        models.CollectionObservation.objects.filter(pk=observation.pk).update(product=other)
        with pytest.raises(ValueError, match="conflicting Product identity"):
            execute_github_repository(job.pk, client=client)
        observation.refresh_from_db()
        assert observation.product_id == other.pk and observation.mapping_id == mapping.pk


@pytest.mark.parametrize("status,owner_id,expected", [
    (200, 12, "found"), (200, 99, "identity_mismatch"),
    (404, 12, "missing_or_inaccessible"), (403, 12, "forbidden_or_throttled"), (429, 12, "throttled"),
])
def test_github_owner_profile_is_captured_without_confirming_publisher(status, owner_id, expected):
    import httpx

    from core.collection_capture import observation_object_documents
    from core.product_release_acquisition import (
        drain_due_hf_acquisitions,
        execute_github_repository,
        queue_github_repository,
    )
    from core.product_release_pipeline import persist_source
    from core.product_release_sources import stored_posts

    post = models.Post.objects.create(tweet_id="github-owner-source", text=(
        "We release our agent at https://github.com/Example/Agent"
    ))
    persist_source(stored_posts([post.pk])[0])
    lead = models.EventDossierClaim.objects.get(scope_key__startswith="github_repo_lead:")
    repo_job = queue_github_repository(lead.pk)
    calls = []

    def respond(request):
        calls.append(str(request.url))
        if request.url.path.startswith("/repos/"):
            return httpx.Response(200, json={"id": 42, "full_name": "Example/Agent", "private": False,
                                            "owner": {"login": "Example", "id": 12}})
        return httpx.Response(status, json={"id": owner_id, "login": "Example",
                                            "twitter_username": "example_ai", "blog": "https://example.com"})

    client = httpx.Client(transport=httpx.MockTransport(respond))
    assert execute_github_repository(repo_job.pk, client=client)["outcome"] == "found"
    owner_job = models.CollectionJob.objects.get(targets__target_role="publisher_profile")
    repo_observation = models.CollectionObservation.objects.get(projection_kind="github-release-exact-v1")
    assert owner_job.targets.get().evidence_observation_id == repo_observation.pk
    result = drain_due_hf_acquisitions(client=client, execute=True, job_ids=[str(owner_job.pk)])
    assert result["provider_calls"] == 1 and result["jobs"][0]["outcome"] == expected
    assert calls == ["https://api.github.com/repos/Example/Agent", "https://api.github.com/users/Example"]
    if expected == "found":
        from core.product_release_github_owner import execute_owner

        observation = models.CollectionObservation.objects.get(projection_kind="github-release-owner-v1")
        row, _, _ = observation_object_documents(observation)
        assert row["twitter_username"] == "example_ai" and row["blog"] == "https://example.com"
        assert models.EventDossierClaim.objects.filter(scope_key=f"github_owner:{observation.pk}").exists()
        assert models.EventDossierClaim.objects.get(scope_key=f"github_owner_x:{observation.pk}").source_excerpt == "@example_ai"
        assert execute_owner(owner_job.pk, client=client)["physical_requests"] == 0
        second_post = models.Post.objects.create(tweet_id="github-owner-source-two", text=(
            "We launch another product at https://github.com/Example/Agent"
        ))
        persist_source(stored_posts([second_post.pk])[0])
        second_lead = models.EventDossierClaim.objects.get(
            scope_key__startswith="github_repo_lead:", event_dossier_source__post=second_post,
        )
        assert queue_github_repository(second_lead.pk).pk == repo_job.pk
        assert models.EventDossierClaim.objects.filter(scope_key=f"github_owner:{observation.pk}").count() == 2
        assert drain_due_hf_acquisitions(client=client, execute=True, job_ids=[str(owner_job.pk)])["provider_calls"] == 0
    else:
        owner_job.refresh_from_db()
        assert owner_job.last_attempt.error_code == expected and owner_job.next_retry_at is not None
        assert not models.CollectionObservation.objects.filter(projection_kind="github-release-owner-v1").exists()
    assert not models.Product.objects.exists()
    assert not models.ProductReleaseDetail.objects.exists()


@pytest.mark.parametrize("author,existing,expected,merged,style", [
    ("example_ai", False, True, False, "first_person"),
    ("example_ai", False, True, True, "first_person"),
    ("example_ai", False, True, False, "announcement"),
    ("someone_else", False, False, False, "first_person"),
    ("example_ai", True, False, False, "first_person"),
    ("example_ai", False, False, False, "retweet"),
    ("example_ai", False, False, False, "quoted"),
])
def test_unknown_github_named_product_is_provisional_and_reused(author, existing, expected, merged, style):
    import httpx

    from core.product_release_acquisition import (
        execute_github_repository,
        queue_github_repository,
    )
    from core.product_release_github_owner import execute_owner
    from core.product_release_pipeline import persist_source
    from core.product_release_sources import stored_posts

    if existing:
        models.Product.objects.create(display_name="Example Agent", hf_type="model", repo_id="other/Example-Agent")
    quoted = models.Post.objects.create(tweet_id="quoted-github-source", text="Quoted context") if style == "quoted" else None
    opening = "Excited to announce" if style == "announcement" else "We released"
    post = models.Post.objects.create(tweet_id="named-github-source", author_handle=author,
        is_retweet=style == "retweet", quoted_status_id=quoted,
        text=f"{opening} Example Agent today. https://github.com/Example/Example-Agent")
    persist_source(stored_posts([post.pk])[0])
    lead = models.EventDossierClaim.objects.get(scope_key__startswith="github_repo_lead:")
    job = queue_github_repository(lead.pk)
    calls = []
    def respond(request):
        calls.append(str(request.url))
        if request.url.path.startswith("/repos/"):
            return httpx.Response(200, json={"id": 123, "full_name": "Example/Example-Agent", "private": False,
                                            "owner": {"id": 12, "login": "Example"}})
        return httpx.Response(200, json={"id": 12, "login": "Example", "twitter_username": "example_ai"})
    client = httpx.Client(transport=httpx.MockTransport(respond))
    assert execute_github_repository(job.pk, client=client)["outcome"] == "found"
    if merged:
        from core.product_release_pipeline import merge_dossiers
        target = create_dossier(event_kind="product_release", identity_key=identity_key("test-intake", "merged-target"))
        merge_dossiers(lead.event_dossier_source.event_dossier_id, target.pk, actor="test", reason="same release")
    owner_job = models.CollectionJob.objects.get(targets__target_role="publisher_profile")
    assert execute_owner(owner_job.pk, client=client)["outcome"] == "found"
    observation = models.CollectionObservation.objects.get(projection_kind="github-release-exact-v1")
    observation.refresh_from_db()
    assert bool(observation.product_id) is expected
    assert not models.ProductReleaseDetail.objects.exists()
    if expected:
        product = observation.product
        assert product.display_name == "Example-Agent" and product.repo_id is None and product.hf_type == ""
        assert models.MeasurementSubject.objects.filter(product=product).exists()
        assert models.EventDossierClaim.objects.filter(reported_product_id=product.pk,
            scope_key="github_named_product:123", event_dossier_source__post=post).exists()
        assert execute_owner(owner_job.pk, client=client)["physical_requests"] == 0
        assert models.Product.objects.count() == 1 and models.EventDossierClaim.objects.filter(
            scope_key="github_named_product:123").count() == 1
        other_post = models.Post.objects.create(tweet_id="named-github-source-two", author_handle=author, text=(
            "We released Example Agent today. https://github.com/Example/Example-Agent"
        ))
        persist_source(stored_posts([other_post.pk])[0])
        other_lead = models.EventDossierClaim.objects.get(scope_key__startswith="github_repo_lead:",
            event_dossier_source__post=other_post)
        assert queue_github_repository(other_lead.pk).pk == job.pk
        assert models.Product.objects.count() == 1
        assert models.EventDossierClaim.objects.filter(scope_key="github_named_product:123",
            reported_product_id=product.pk).count() == 2
        from core.collection_corrections import attribution_at, correct_attribution

        corrected = models.Product.objects.create(display_name="Reviewed product", hf_type="")
        actor = models.Actor.objects.create(actor_kind="human", actor_key="product-reviewer")
        correct_attribution(observation, product=corrected, mapping=None, reason="reviewed_identity",
                            actor_identity=actor)
        assert execute_owner(owner_job.pk, client=client)["physical_requests"] == 0
        assert attribution_at(observation)["product_id"] == corrected.pk
        assert models.EventDossierClaim.objects.filter(scope_key="github_named_product:123",
            reported_product_id=product.pk).count() == 2
        import threading

        from django.db import connection

        from core.measurement_taxonomy import digest
        from core.product_release_pipeline import ReleaseIdentityBusy

        held, unlock = threading.Event(), threading.Event()
        key = int(digest(["catalog-native-v1", "github", "repository", "repository_id", "123"])[:15], 16)
        def hold_identity():
            with transaction.atomic(), connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_xact_lock(%s)", [key])
                held.set()
                assert unlock.wait(10)
        thread = threading.Thread(target=hold_identity)
        thread.start()
        try:
            assert held.wait(5)
            with pytest.raises(ReleaseIdentityBusy):
                execute_owner(owner_job.pk, client=client)
        finally:
            unlock.set()
            thread.join(10)
        assert not thread.is_alive()
        assert execute_owner(owner_job.pk, client=client)["physical_requests"] == 0
        assert attribution_at(observation)["product_id"] == corrected.pk
    else:
        assert not models.EventDossierClaim.objects.filter(scope_key="github_named_product:123").exists()
    assert len(calls) == 2


def test_github_checkpoint_recovers_without_refetch(monkeypatch):
    from datetime import timedelta

    import httpx
    from django.utils import timezone

    import core.collection_state as state
    from core.product_release_acquisition import (
        drain_due_hf_acquisitions,
        execute_github_repository,
        queue_github_repository,
    )
    from core.product_release_pipeline import persist_source
    from core.product_release_sources import stored_posts

    models.DataSource.objects.get_or_create(
        pk="github", defaults={"name": "GitHub", "source_type": "model_adoption"}
    )
    models.Post.objects.create(tweet_id="github-crash", text=(
        "We release https://github.com/Example/Agent"
    ))
    persist_source(stored_posts(["github-crash"])[0])
    lead = models.EventDossierClaim.objects.get(scope_key__startswith="github_repo_lead:")
    job = queue_github_repository(lead.pk)
    calls = []
    def respond(request):
        calls.append(request)
        return httpx.Response(200, json={"id": 42, "full_name": "Example/Agent", "private": False})
    client = httpx.Client(transport=httpx.MockTransport(respond))
    finish = state.finish_run
    monkeypatch.setattr(state, "finish_run", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("crash")))
    with pytest.raises(RuntimeError, match="crash"):
        execute_github_repository(job.pk, client=client)
    run = models.CollectionRun.objects.get(job=job)
    models.CollectionRun.objects.filter(pk=run.pk).update(lease_expires_at=timezone.now() - timedelta(seconds=1))
    monkeypatch.setattr(state, "finish_run", finish)
    batch = drain_due_hf_acquisitions(client=client, execute=True, job_ids=[str(job.pk)])
    assert batch["provider_calls"] == 0
    result = batch["jobs"][0]
    assert result["outcome"] == "found" and result["physical_requests"] == 0
    assert len(calls) == 1 and models.CollectionRequest.objects.filter(attempt__run=run).count() == 1


def test_registration_recovery_resumes_bounded_pages(monkeypatch):
    from core import product_release_acquisition as acquisition
    from core.product_release_pipeline import persist_source
    from core.product_release_sources import stored_posts

    for source in ("hf", "github"):
        models.DataSource.objects.get_or_create(
            pk=source, defaults={"name": source, "source_type": "model_adoption"}
        )
    original = acquisition.queue_github_repository
    monkeypatch.setattr(acquisition, "queue_github_repository",
                        lambda _claim_id: (_ for _ in ()).throw(RuntimeError("queue failure")))
    for index in range(2):
        post_id = f"registration-page-{index}"
        models.Post.objects.create(tweet_id=post_id, text=(
            f"We release https://github.com/Example/Agent{index}"
        ))
        persist_source(stored_posts([post_id])[0])
    attempts = []
    def temporarily_unavailable(claim_id):
        attempts.append(claim_id)
        if len(attempts) == 1:
            raise RuntimeError("one transient registration failure")
        return original(claim_id)
    monkeypatch.setattr(acquisition, "queue_github_repository", temporarily_unavailable)
    first = acquisition.recover_release_registrations(limit=1)
    second = acquisition.recover_release_registrations(limit=1)
    last = acquisition.recover_release_registrations(limit=1)
    assert first["claims"][0]["outcome"] == "registration_failed" and first["queued"] == 0
    assert second["queued"] == 1
    assert first["status"] == second["status"] == "pending"
    assert last["status"] == "complete" and last["scanned"] == 0
    retried = acquisition.recover_release_registrations(limit=1)
    assert retried["queued"] == 1
    assert models.CollectionJob.objects.filter(source_id="github").count() == 2
    assert not models.CollectionRequest.objects.exists()
    assert acquisition.recover_release_registrations(limit=1)["scanned"] == 0


def test_worker_recovers_failed_registration_and_fetches(monkeypatch, settings):
    import httpx

    from core import product_release_acquisition as acquisition
    from core.product_release_pipeline import persist_source
    from core.product_release_sources import stored_posts
    from monitor.tasks import recover_due_product_releases

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = False
    for source in ("hf", "github"):
        models.DataSource.objects.get_or_create(
            pk=source, defaults={"name": source, "source_type": "model_adoption"}
        )
    original = acquisition.queue_github_repository
    monkeypatch.setattr(acquisition, "queue_github_repository",
                        lambda _claim_id: (_ for _ in ()).throw(RuntimeError("queue failure")))
    models.Post.objects.create(tweet_id="worker-queue-recovery", text=(
        "We release https://github.com/Example/Agent"
    ))
    persist_source(stored_posts(["worker-queue-recovery"])[0])
    monkeypatch.setattr(acquisition, "queue_github_repository", original)
    assert not models.CollectionJob.objects.exists()
    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    factory = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **_kwargs: factory(transport=httpx.MockTransport(
        lambda _request: httpx.Response(200, json={"id": 42, "full_name": "Example/Agent", "private": False})
    )))
    result = recover_due_product_releases.run()
    assert result["registration_recovery"]["queued"] == 1
    assert result["provider_calls"] == 1 and result["jobs"][0]["outcome"] == "found"
    assert models.EventDossierClaim.objects.filter(scope_key__startswith="github_capture:").count() == 1


def test_github_registration_failure_can_be_recovered(monkeypatch):
    from core import product_release_acquisition as acquisition
    from core.product_release_pipeline import persist_source
    from core.product_release_sources import stored_posts

    models.DataSource.objects.get_or_create(
        pk="github", defaults={"name": "GitHub", "source_type": "model_adoption"}
    )
    models.Post.objects.create(tweet_id="github-queue-recovery", text=(
        "We release https://github.com/Example/Agent"
    ))
    original = acquisition.queue_github_repository
    monkeypatch.setattr(acquisition, "queue_github_repository",
                        lambda _claim_id: (_ for _ in ()).throw(RuntimeError("queue failure")))
    persist_source(stored_posts(["github-queue-recovery"])[0])
    assert not models.CollectionJob.objects.exists()
    monkeypatch.setattr(acquisition, "queue_github_repository", original)
    assert acquisition.queue_saved_release_claims(persist=True)["queued"] == 1
    assert models.CollectionJob.objects.get().targets.get().native_identifier == "Example/Agent"


def test_stale_raw_name_job_is_not_fetched_after_selector_improves(monkeypatch):
    import httpx

    from core import product_release_intake as intake
    from core.product_release_acquisition import drain_due_hf_acquisitions
    from core.product_release_pipeline import persist_source
    from core.product_release_sources import stored_posts

    models.DataSource.objects.get_or_create(
        pk="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption"}
    )
    text = "I released OpenZero Fusion Qwen3-4B Agentic—trained on Qwen3-1.7B and Gemma4 E2B. F16 release."
    post = models.Post.objects.create(tweet_id="stale-lead", text=text)
    original = intake.raw_versioned_name_leads
    start = text.index("F16")
    monkeypatch.setattr(intake, "raw_versioned_name_leads",
                        lambda _text: ({"term": "F16", "start": start, "end": start + 3},))
    persist_source(stored_posts([post.pk])[0])
    stale = models.CollectionJob.objects.get(targets__native_identifier="F16")
    monkeypatch.setattr(intake, "raw_versioned_name_leads", original)
    persist_source(stored_posts([post.pk])[0])
    assert models.CollectionJob.objects.filter(
        targets__native_identifier="OpenZero Fusion Qwen3-4B Agentic"
    ).exists()
    client = httpx.Client(transport=httpx.MockTransport(
        lambda _request: (_ for _ in ()).throw(AssertionError("stale lead fetched"))
    ))
    result = drain_due_hf_acquisitions(client=client, execute=True, job_ids=[str(stale.pk)])
    assert result["provider_calls"] == 0 and result["skipped_excluded"] == 1
    assert not models.CollectionRequest.objects.exists()
    assert models.EventDossierClaim.objects.filter(assertion_text="F16").exists()


def test_raw_repo_lead_registration_failure_can_be_recovered(monkeypatch):
    from core import product_release_acquisition
    from core.product_release_pipeline import persist_source
    from core.product_release_sources import stored_posts

    models.DataSource.objects.get_or_create(
        pk="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption"}
    )
    models.Post.objects.create(tweet_id="raw-recovery", text=(
        "We release a model at https://huggingface.co/lab/raw-model"
    ))
    original = product_release_acquisition.queue_hf_name_search
    def fail(_claim_id):
        raise RuntimeError("temporary queue error")
    monkeypatch.setattr(product_release_acquisition, "queue_hf_name_search", fail)
    persist_source(stored_posts(["raw-recovery"])[0])
    assert models.EventDossierClaim.objects.filter(scope_key__startswith="hf_repo_lead:").count() == 1
    assert not models.CollectionJob.objects.exists()
    monkeypatch.setattr(product_release_acquisition, "queue_hf_name_search", original)
    result = product_release_acquisition.queue_saved_release_claims(persist=True)
    assert result["queued"] == 1
    assert models.CollectionJob.objects.get().targets.get().native_identifier == "lab/raw-model"
    assert not models.CollectionRequest.objects.exists()


def test_dossier_search_leads_do_not_leak_other_product_from_same_post():
    import httpx

    from core.hf_metadata_client import HFMetadataClient
    from core.product_release_acquisition import (
        dossier_name_leads,
        search_dossier_names,
    )
    from core.product_release_dossiers import record_release_report
    from core.product_release_pipeline import record_intake_decision

    post = models.Post.objects.create(
        tweet_id="family-two-products", text="Announcing Alto and Solo"
    )
    brand = models.Brand.objects.create(nickname="family-lab-test")
    events = []
    for name in ("Alto", "Solo"):
        event, _, _ = record_release_report(
            post=post,
            record={"model_name": name},
            release_identity="family-" + name,
            observed_name=name,
            source_url=None,
            brand=brand,
            maturity_code="unknown",
            release_value=None,
            release_precision="unknown",
            extraction_version="test",
        )
        events.append(event)
    assert [row["term"] for row in dossier_name_leads(events[0].pk)] == ["Alto"]
    assert [row["term"] for row in dossier_name_leads(events[1].pk)] == ["Solo"]
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json=[{"id": "lab/Solo"}])

    hf = HFMetadataClient(
        httpx.Client(transport=httpx.MockTransport(respond)),
        max_requests=1,
        max_seconds=5,
    )
    results = search_dossier_names(events[1].pk, hf)
    assert len(results) == 1 and results[0]["term"] == "Solo"
    assert results[0]["repository_ids"] == ["lab/Solo"]
    assert requests[0].url.params["search"] == "Solo"
    assert not models.Product.objects.exists()
    report = models.EventDossierClaim.objects.get(
        event_dossier_source__event_dossier=events[1],
        claim_kind_reference__code="release_report",
    )
    record_intake_decision(
        events[1].pk, claim_id=report.pk, outcome="scam", actor="test",
        reason="Explicit evidence of impersonation",
    )
    excluded = search_dossier_names(events[1].pk, hf)
    assert excluded[0]["outcome"] == "excluded"
    assert len(requests) == 1


def test_one_lookup_job_can_be_linked_to_multiple_release_claims_without_duplicates():
    from core.collection_jobs import register_job
    from core.product_release_acquisition import link_claim_to_job
    from core.product_release_dossiers import record_release_report

    post = models.Post.objects.create(tweet_id="shared-lookup", text="Two announcements")
    brand = models.Brand.objects.create(nickname="shared-lookup-lab")
    claims = []
    for name in ("Alpha", "Beta"):
        event, _, _ = record_release_report(
            post=post, record={"model_name": name},
            release_identity="shared-lookup-" + name, observed_name=name,
            source_url=None, brand=brand, maturity_code="unknown",
            release_value=None, release_precision="unknown", extraction_version="test",
        )
        claims.append(models.EventDossierClaim.objects.get(
            event_dossier_source__event_dossier=event,
            claim_kind_reference__code="release_report",
        ))
    source, _ = models.DataSource.objects.get_or_create(
        pk="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption"}
    )
    job = register_job(
        job_key="shared-lookup-test", source=source, purpose="catalog",
        operation="hf_catalog", mode="historical",
        definition={"version": 1, "scope": {},
                    "schedule": {"kind": "manual", "driver": "manual"},
                    "budgets": {"requests": 2, "bytes": 10000, "seconds": 10, "items": 10}},
    )
    first = link_claim_to_job(claims[0].pk, job.pk)
    assert link_claim_to_job(claims[0].pk, job.pk).pk == first.pk
    second = link_claim_to_job(claims[1].pk, job.pk)
    assert first.pk != second.pk
    assert job.dossier_claim_links.count() == 2
    assert models.CollectionJob.objects.filter(pk=job.pk).count() == 1
    with pytest.raises(IntegrityError), transaction.atomic():
        models.EventDossierClaimCollectionJob.objects.create(claim=claims[0], job=job)


def test_queue_saved_name_shares_one_bounded_job_without_provider_requests():
    import httpx

    from core.collection_capture import observation_object_documents
    from core.product_release_acquisition import (
        execute_hf_name_search,
        queue_hf_name_search,
    )
    from core.product_release_dossiers import record_release_report

    brand = models.Brand.objects.create(nickname="lookup-publisher")
    models.DataSource.objects.get_or_create(
        pk="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption"}
    )
    claims = []
    for index in range(2):
        post = models.Post.objects.create(
            tweet_id=f"search-source-{index}", text="We announce Nanbeige4.3-33B"
        )
        event, _, _ = record_release_report(
            post=post, record={"model_name": "Nanbeige4.3-33B"},
            release_identity=f"source-release-{index}", observed_name="Nanbeige4.3-33B",
            source_url=None, brand=brand, maturity_code="unknown", release_value=None,
            release_precision="unknown", extraction_version="test",
        )
        claims.append(models.EventDossierClaim.objects.get(
            event_dossier_source__event_dossier=event, claim_kind_reference__code="release_report"
        ))
    first = queue_hf_name_search(claims[0].pk)
    second = queue_hf_name_search(claims[1].pk)
    assert first.pk == second.pk == queue_hf_name_search(claims[0].pk).pk
    assert first.state == "ready" and first.mode == "manual"
    assert first.budgets == {"requests": 3, "bytes": 1048576, "seconds": 30, "items": 10}
    assert first.targets.get().native_identifier == "Nanbeige4.3-33B"
    assert first.dossier_claim_links.count() == 2
    assert not models.CollectionRun.objects.exists()
    assert not models.CollectionRequest.objects.exists()
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json=[{"id": "lab/Nanbeige4.3-33B", "likes": 7}])

    client = httpx.Client(transport=httpx.MockTransport(respond))
    result = execute_hf_name_search(first.pk, client=client)
    assert result["outcome"] == "found" and result["request_count"] == 1
    request = models.CollectionRequest.objects.get()
    assert request.archive_id and request.transport_outcome == "received"
    observation = models.CollectionObservation.objects.get(run_id=result["run_id"])
    assert observation_object_documents(observation)[0]["id"] == "lab/Nanbeige4.3-33B"
    assert observation.inputs.get().input_request_id == request.pk
    observation.payload_sha256 = "0" * 64
    with pytest.raises(ValueError, match="identity or content"):
        observation_object_documents(observation)
    assert execute_hf_name_search(first.pk, client=client)["run_id"] == result["run_id"]
    assert len(requests) == 1 and models.CollectionObservation.objects.count() == 1
    assert not models.Product.objects.exists()


@pytest.mark.parametrize("card_status,expected,card_body", [
    (200, "found", b"# Student4\nStudent trained from filtered outputs from Qwen3-1.7B and Gemma4-E2B specialists.\n"),
    (404, "missing_or_private", b""), (302, "http_error", b""),
    (429, "throttled", b""), (200, "malformed_text", b"\xff"),
    (200, "response_size_cap", b"x" * 1048577),
    (200, "request_error", b"broken-stream"),
])
def test_exact_model_queues_pinned_card_and_preserves_text(card_status, expected, card_body):
    import httpx

    from core.collection_capture import observation_object_documents
    from core.product_release_acquisition import (
        drain_due_hf_acquisitions,
        execute_hf_name_search,
        queue_hf_name_search,
    )
    from core.product_release_dossiers import record_release_report

    models.DataSource.objects.get_or_create(
        pk="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption"}
    )
    repo = "creator/Student4"
    revision = "a" * 40
    url = f"https://huggingface.co/{repo}"
    post = models.Post.objects.create(tweet_id="card-release", text=f"We release Student4 {url}")
    dossier, _, _ = record_release_report(
        post=post, record={"model_name": "Student4", "source_url": url},
        release_identity="card-release", observed_name="Student4", source_url=url,
        maturity_code="unknown", release_value=None, release_precision="unknown", extraction_version="test",
    )
    claim = models.EventDossierClaim.objects.get(
        event_dossier_source__event_dossier=dossier, claim_kind_reference__code="release_report"
    )
    exact_job = queue_hf_name_search(claim.pk)
    calls = []
    def respond(request):
        calls.append(request.url.path)
        if request.url.path.startswith("/api/models/"):
            return httpx.Response(200, json={"id": repo, "author": "creator", "sha": revision})
        assert request.url.path == f"/{repo}/raw/{revision}/README.md"
        if card_body == b"broken-stream":
            class BrokenStream(httpx.SyncByteStream):
                def __iter__(self):
                    yield b"partial"
                    raise httpx.ReadError("connection lost")
            return httpx.Response(200, stream=BrokenStream())
        return httpx.Response(card_status, content=card_body,
                              headers={"location": "https://example.com/unsafe"} if card_status == 302 else {})
    client = httpx.Client(transport=httpx.MockTransport(respond))
    assert execute_hf_name_search(exact_job.pk, client=client)["outcome"] == "found"
    card_job = models.CollectionJob.objects.get(targets__target_role="model_card")
    assert card_job.targets.get().native_identifier == f"{repo}@{revision}"
    batch = drain_due_hf_acquisitions(client=client, execute=True, job_ids=[str(card_job.pk)])
    assert batch["provider_calls"] == 1
    assert batch["jobs"][0]["outcome"] == expected
    if expected == "found":
        card = models.CollectionObservation.objects.get(projection_kind="hf-release-card-v1")
        document, dimensions, _ = observation_object_documents(card)
        assert document["text"] == card_body.decode()
        assert document["revision"] == revision and dimensions["kind"] == "model_card"
        assert dossier.sources.filter(collection_observation=card).exists()
        teachers = dossier.sources.get(collection_observation=card).claims.filter(
            scope_key__startswith="hf_card_teacher:"
        )
        assert teachers.count() == 2
        assert {c.assertion_text.split(" reports ")[1].split(" as ")[0] for c in teachers} == {
            "Qwen3-1.7B", "Gemma4-E2B"
        }
        assert all(c.source_archive_id == card.inputs.get().input_request.archive_id for c in teachers)
        assert not models.ProductRelationship.objects.exists()
        from core.product_release_hf_card import integrate_card
        integrate_card(card)
        assert teachers.count() == 2
        assert card.run.physical_bytes_received == len(document["text"].encode())
        card.payload_sha256 = "0" * 64
        with pytest.raises(ValueError, match="content changed"):
            observation_object_documents(card)
        repeat = drain_due_hf_acquisitions(client=client, execute=True, job_ids=[str(card_job.pk)])
        assert repeat["provider_calls"] == 0
    else:
        assert not models.CollectionObservation.objects.filter(projection_kind="hf-release-card-v1").exists()
        assert models.Product.objects.filter(repo_id=repo, brand__isnull=True).exists()
        if expected == "request_error":
            card_job.refresh_from_db()
            assert not card_job.last_attempt.attempts.get().accounting_complete
    assert len(calls) == 2


def test_teacher_mentions_require_a_specific_unnegated_training_statement():
    from core.product_release_hf_card import teacher_mentions

    assert not teacher_mentions("Not trained with outputs from Qwen3-1.7B specialists.")
    assert not teacher_mentions("May be trained with outputs from Qwen3-1.7B specialists.")
    assert not teacher_mentions("Trained with outputs from Qwen3-1.7B but not Gemma4-E2B specialists.")
    assert not teacher_mentions("The model was trained. We discuss outputs from Qwen3-1.7B specialists.")
    assert not teacher_mentions("The model uses Qwen3-1.7B as a base.")


def test_pinned_card_recovers_after_checkpoint_without_refetch(monkeypatch):
    from datetime import timedelta

    import httpx
    from django.utils import timezone

    from core import product_release_hf_card as cards
    from core.product_release_acquisition import (
        execute_hf_name_search,
        queue_hf_name_search,
    )
    from core.product_release_dossiers import record_release_report

    models.DataSource.objects.get_or_create(
        pk="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption"}
    )
    repo, revision = "creator/Student4", "a" * 40
    url = f"https://huggingface.co/{repo}"
    post = models.Post.objects.create(tweet_id="card-crash", text=f"We release Student4 {url}")
    dossier, _, _ = record_release_report(
        post=post, record={"model_name": "Student4", "source_url": url},
        release_identity="card-crash", observed_name="Student4", source_url=url,
        maturity_code="unknown", release_value=None, release_precision="unknown", extraction_version="test",
    )
    claim = models.EventDossierClaim.objects.get(
        event_dossier_source__event_dossier=dossier, claim_kind_reference__code="release_report"
    )
    exact = queue_hf_name_search(claim.pk)
    calls = []
    def respond(request):
        calls.append(request.url.path)
        if request.url.path.startswith("/api/models/"):
            return httpx.Response(200, json={"id": repo, "author": "creator", "sha": revision})
        return httpx.Response(200, content=b"# Student4\n")
    client = httpx.Client(transport=httpx.MockTransport(respond))
    execute_hf_name_search(exact.pk, client=client)
    card_job = models.CollectionJob.objects.get(targets__target_role="model_card")
    finish = cards.finish_run
    monkeypatch.setattr(cards, "finish_run", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("crash")))
    with pytest.raises(RuntimeError, match="crash"):
        cards.execute_card(card_job.pk, client=client)
    run = models.CollectionRun.objects.get(job=card_job)
    models.CollectionRun.objects.filter(pk=run.pk).update(lease_expires_at=timezone.now() - timedelta(seconds=1))
    monkeypatch.setattr(cards, "finish_run", finish)
    result = cards.execute_card(card_job.pk, client=client)
    assert result["outcome"] == "found" and result["physical_requests"] == 0
    assert len(calls) == 2 and run.observations.filter(projection_kind="hf-release-card-v1").count() == 1
    assert dossier.sources.filter(collection_observation__run=run).count() == 1


def test_name_search_selects_at_most_three_exact_followups_with_retained_evidence():
    import httpx

    from core.collection_capture import observation_object_documents
    from core.product_release_acquisition import (
        execute_hf_name_search,
        queue_hf_name_search,
    )
    from core.product_release_dossiers import record_release_report

    models.DataSource.objects.get_or_create(
        pk="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption"}
    )
    post = models.Post.objects.create(tweet_id="no-link-followups", text="Announcing Model4")
    dossier, _, _ = record_release_report(
        post=post, record={"model_name": "Model4"}, release_identity="no-link-followups",
        observed_name="Model4", source_url=None, maturity_code="unknown", release_value=None,
        release_precision="unknown", extraction_version="test",
    )
    claim = models.EventDossierClaim.objects.get(
        event_dossier_source__event_dossier=dossier, claim_kind_reference__code="release_report"
    )
    job = queue_hf_name_search(claim.pk)
    calls = []
    def respond(request):
        calls.append(request.url.path)
        if request.url.path == "/api/models":
            return httpx.Response(200, json=[{"id": f"lab{i}/Model4"} for i in range(4)])
        return httpx.Response(200, json={"id": request.url.path.removeprefix("/api/models/")})
    client = httpx.Client(transport=httpx.MockTransport(respond))
    result = execute_hf_name_search(job.pk, client=client)
    assert result["physical_requests"] == 1
    children = models.CollectionJob.objects.filter(targets__target_role="exact_model")
    assert children.count() == 3
    assert set(children.values_list("targets__native_identifier", flat=True)) == {
        "lab0/Model4", "lab1/Model4", "lab2/Model4"
    }
    for child in children:
        parent = child.dossier_claim_links.get().claim.event_dossier_source.collection_observation
        assert str(parent.run_id) == result["run_id"]
        assert observation_object_documents(parent)[0]["id"] == child.targets.get().native_identifier
    first = children.order_by("created_at").first()
    exact = execute_hf_name_search(first.pk, client=client)
    exact_obs = models.CollectionObservation.objects.get(run_id=exact["run_id"])
    assert observation_object_documents(exact_obs)[0]["id"] == first.targets.get().native_identifier
    assert dossier.sources.filter(collection_observation=exact_obs).exists()
    assert exact_obs.processing_outcome == "unresolved"
    assert exact_obs.product.repo_id == first.targets.get().native_identifier
    assert exact_obs.product.brand_id is None and dossier.current_review_id is None
    execute_hf_name_search(job.pk, client=client)
    assert children.count() == 3 and len(calls) == 2


@pytest.mark.parametrize("followup", ["search_hit", "publisher_socials"])
def test_failed_followup_registration_is_recovered_without_refetch(followup, monkeypatch):
    from datetime import timedelta

    import httpx
    from django.utils import timezone

    from core import product_release_acquisition as acquisition
    from core.product_release_dossiers import record_release_report

    models.DataSource.objects.get_or_create(
        pk="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption"}
    )
    url = "https://huggingface.co/lab/Model4" if followup == "publisher_socials" else None
    post = models.Post.objects.create(tweet_id="followup-recovery", text=f"Announcing Model4 {url or ''}")
    dossier, _, _ = record_release_report(
        post=post, record={"model_name": "Model4", "source_url": url},
        release_identity="followup-recovery", observed_name="Model4", source_url=url,
        maturity_code="unknown", release_value=None, release_precision="unknown", extraction_version="test",
    )
    claim = models.EventDossierClaim.objects.get(
        event_dossier_source__event_dossier=dossier, claim_kind_reference__code="release_report"
    )
    job = acquisition.queue_hf_name_search(claim.pk)
    function_name = "queue_hf_search_hit" if followup == "search_hit" else "queue_hf_publisher_socials"
    original = getattr(acquisition, function_name)
    def fail(*_args):
        raise RuntimeError("temporary registration failure")
    monkeypatch.setattr(acquisition, function_name, fail)
    calls = []
    def respond(request):
        calls.append(request)
        body = [{"id": "lab/Model4"}] if followup == "search_hit" else {"id": "lab/Model4"}
        return httpx.Response(200, json=body)
    client = httpx.Client(transport=httpx.MockTransport(respond))
    result = acquisition.execute_hf_name_search(job.pk, client=client)
    assert result["integration"]["status"] == "pending"
    scope = models.CollectionRun.objects.get(pk=result["run_id"]).scopes.get(scope_kind="release_integration")
    assert scope.raw_count == 1 and scope.retry_at is not None
    assert acquisition.drain_due_hf_acquisitions(client=client, job_ids=[str(job.pk)])["selected"] == 0
    monkeypatch.setattr(acquisition, function_name, original)
    models.CollectionScopeRun.objects.filter(pk=scope.pk).update(retry_at=timezone.now() - timedelta(seconds=1))
    recovered = acquisition.drain_due_hf_acquisitions(client=client, execute=True, job_ids=[str(job.pk)])
    assert recovered["provider_calls"] == 0 and recovered["jobs"][0]["integration"]["status"] == "complete"
    expected = "exact_model" if followup == "search_hit" else "publisher_socials"
    assert models.CollectionJob.objects.filter(targets__target_role=expected).count() == 1
    assert len(calls) == 1
    assert models.Product.objects.count() == (1 if followup == "publisher_socials" else 0)


def test_crash_after_capture_completion_recovers_pending_integration(monkeypatch):
    import httpx

    from core import product_release_acquisition as acquisition
    from core.product_release_dossiers import record_release_report

    models.DataSource.objects.get_or_create(
        pk="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption"}
    )
    post = models.Post.objects.create(tweet_id="integration-crash", text="Announcing Model4")
    dossier, _, _ = record_release_report(
        post=post, record={"model_name": "Model4"}, release_identity="integration-crash",
        observed_name="Model4", source_url=None, maturity_code="unknown", release_value=None,
        release_precision="unknown", extraction_version="test",
    )
    claim = models.EventDossierClaim.objects.get(
        event_dossier_source__event_dossier=dossier, claim_kind_reference__code="release_report"
    )
    job = acquisition.queue_hf_name_search(claim.pk)
    calls = []
    client = httpx.Client(transport=httpx.MockTransport(lambda request: (
        calls.append(request) or httpx.Response(200, json=[{"id": "lab/Model4"}])
    )))
    original = acquisition.integrate_acquisition_run
    def crash(_run_id):
        raise RuntimeError("crash after capture completion")
    monkeypatch.setattr(acquisition, "integrate_acquisition_run", crash)
    with pytest.raises(RuntimeError, match="crash after capture"):
        acquisition.execute_hf_name_search(job.pk, client=client)
    job.refresh_from_db()
    assert job.last_success_id is not None
    assert job.last_success.scopes.get(scope_kind="release_integration").outcome == "pending"
    monkeypatch.setattr(acquisition, "integrate_acquisition_run", original)
    recovered = acquisition.drain_due_hf_acquisitions(client=client, execute=True, job_ids=[str(job.pk)])
    assert recovered["provider_calls"] == 0
    assert recovered["jobs"][0]["integration"]["status"] == "complete"
    assert models.CollectionJob.objects.filter(targets__target_role="exact_model").count() == 1
    assert len(calls) == 1


def test_followup_registration_stops_after_three_failed_attempts(monkeypatch):
    from datetime import timedelta

    import httpx
    from django.utils import timezone

    from core import product_release_acquisition as acquisition
    from core.product_release_dossiers import record_release_report

    models.DataSource.objects.get_or_create(
        pk="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption"}
    )
    post = models.Post.objects.create(tweet_id="followup-limit", text="Announcing Model4")
    dossier, _, _ = record_release_report(
        post=post, record={"model_name": "Model4"}, release_identity="followup-limit",
        observed_name="Model4", source_url=None, maturity_code="unknown", release_value=None,
        release_precision="unknown", extraction_version="test",
    )
    claim = models.EventDossierClaim.objects.get(
        event_dossier_source__event_dossier=dossier, claim_kind_reference__code="release_report"
    )
    job = acquisition.queue_hf_name_search(claim.pk)
    calls, failures = [], []
    def fail(*_args):
        failures.append(1)
        raise RuntimeError("persistent failure")
    monkeypatch.setattr(acquisition, "queue_hf_search_hit", fail)
    client = httpx.Client(transport=httpx.MockTransport(lambda request: (
        calls.append(request) or httpx.Response(200, json=[{"id": "lab/Model4"}])
    )))
    result = acquisition.execute_hf_name_search(job.pk, client=client)
    scope = models.CollectionRun.objects.get(pk=result["run_id"]).scopes.get(scope_kind="release_integration")
    for _ in range(2):
        models.CollectionScopeRun.objects.filter(pk=scope.pk).update(retry_at=timezone.now() - timedelta(seconds=1))
        assert acquisition.drain_due_hf_acquisitions(client=client, execute=True, job_ids=[str(job.pk)])["selected"] == 1
    scope.refresh_from_db()
    assert scope.outcome == "failed" and scope.raw_count == 3
    assert acquisition.drain_due_hf_acquisitions(client=client, execute=True, job_ids=[str(job.pk)])["selected"] == 0
    assert len(failures) == 3 and len(calls) == 1


def test_bounded_claim_sweep_recovers_unqueued_reports_and_reuses_shared_jobs():
    import json
    from io import StringIO

    from django.core.management import call_command

    from core.product_release_acquisition import queue_saved_release_claims
    from core.product_release_dossiers import record_release_report

    brand = models.Brand.objects.create(nickname="sweep-publisher")
    models.DataSource.objects.get_or_create(
        pk="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption"}
    )
    for index in range(2):
        post = models.Post.objects.create(tweet_id=f"sweep-post-{index}", text="Announcing Model Alpha")
        record_release_report(
            post=post, record={"model_name": "Model Alpha"},
            release_identity=f"sweep-release-{index}", observed_name="Model Alpha",
            source_url=None, brand=brand, maturity_code="unknown", release_value=None,
            release_precision="unknown", extraction_version="test",
        )
    preview = queue_saved_release_claims(limit=1, persist=False)
    assert preview["scanned"] == 1 and preview["queued"] == 0
    assert not models.CollectionJob.objects.exists()
    out = StringIO()
    call_command("queue_release_acquisition", limit=1, stdout=out)
    assert json.loads(out.getvalue())["scanned"] == 1
    assert not models.CollectionJob.objects.exists()
    first = queue_saved_release_claims(limit=1, persist=True)
    assert first["scanned"] == 1 and first["queued"] == 1
    second = queue_saved_release_claims(limit=1, after=first["next_cursor"], persist=True)
    assert second["scanned"] == 1 and second["queued"] == 1
    assert models.CollectionJob.objects.count() == 1
    assert models.EventDossierClaimCollectionJob.objects.count() == 2
    assert queue_saved_release_claims(limit=10, persist=True)["scanned"] == 0
    assert not models.CollectionRun.objects.exists()
    assert not models.CollectionRequest.objects.exists()


def test_claim_sweep_reports_unsearchable_and_excluded_without_marking_fraud():
    from core.product_release_acquisition import queue_saved_release_claims
    from core.product_release_dossiers import record_release_report
    from core.product_release_pipeline import record_intake_decision

    brand = models.Brand.objects.create(nickname="sweep-edge-publisher")
    for index, name in enumerate(("x" * 257, "Excluded Model")):
        post = models.Post.objects.create(tweet_id=f"sweep-edge-{index}", text="Announcing a model")
        event, _, _ = record_release_report(
            post=post, record={"model_name": name}, release_identity=f"sweep-edge-{index}",
            observed_name=name, source_url=None, brand=brand, maturity_code="unknown",
            release_value=None, release_precision="unknown", extraction_version="test",
        )
        if index == 1:
            claim = models.EventDossierClaim.objects.get(
                event_dossier_source__event_dossier=event, claim_kind_reference__code="release_report"
            )
            record_intake_decision(event.pk, claim_id=claim.pk, outcome="scam", actor="test",
                                   reason="Documented impersonation")
    result = queue_saved_release_claims(limit=10, persist=True)
    assert [row["outcome"] for row in result["claims"]] == ["ineligible", "excluded"]
    assert result["scanned"] == 2 and result["queued"] == 0 and result["complete"]
    assert not models.CollectionJob.objects.exists()
    assert models.EventDossierIntakeDecision.objects.filter(outcome="scam").count() == 1
    with pytest.raises(ValueError, match="cursor"):
        queue_saved_release_claims(after={"recorded_at": "2026-10-30", "claim_id": "bad"})


def test_bounded_due_drain_previews_then_executes_only_due_jobs():
    import json
    from datetime import timedelta
    from io import StringIO

    import httpx
    from django.core.management import call_command
    from django.utils import timezone

    from core.product_release_acquisition import (
        drain_due_hf_acquisitions,
        queue_hf_name_search,
    )
    from core.product_release_dossiers import record_release_report

    brand = models.Brand.objects.create(nickname="due-publisher")
    models.DataSource.objects.get_or_create(
        pk="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption"}
    )
    jobs = []
    for index, name in enumerate(("Due Model", "Later Model")):
        post = models.Post.objects.create(tweet_id=f"due-post-{index}", text=f"Announcing {name}")
        event, _, _ = record_release_report(
            post=post, record={"model_name": name}, release_identity=f"due-release-{index}",
            observed_name=name, source_url=None, brand=brand, maturity_code="unknown",
            release_value=None, release_precision="unknown", extraction_version="test",
        )
        claim = models.EventDossierClaim.objects.get(
            event_dossier_source__event_dossier=event, claim_kind_reference__code="release_report"
        )
        jobs.append(queue_hf_name_search(claim.pk))
    models.CollectionJob.objects.filter(pk=jobs[1].pk).update(next_retry_at=timezone.now() + timedelta(hours=1))
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(200, json=[{"id": "lab/Due-Model"}])

    client = httpx.Client(transport=httpx.MockTransport(respond))
    preview = drain_due_hf_acquisitions(client=client, limit=1)
    assert preview["selected"] == 1 and preview["provider_calls"] == 0
    assert not calls and not models.CollectionRun.objects.exists()
    assert drain_due_hf_acquisitions(client=client, limit=1, job_ids=[str(jobs[1].pk)])["selected"] == 0
    output = StringIO()
    call_command("run_release_acquisition", limit=1, job_ids=[str(jobs[0].pk)], stdout=output)
    assert json.loads(output.getvalue())["selected"] == 1
    assert not models.CollectionRun.objects.exists()
    result = drain_due_hf_acquisitions(client=client, limit=1, execute=True)
    assert result["selected"] == 1 and result["provider_calls"] == 1
    assert result["jobs"][0]["outcome"] == "found" and len(calls) == 1
    assert drain_due_hf_acquisitions(
        client=client, limit=1, execute=True, job_ids=[str(jobs[0].pk)]
    )["selected"] == 0


def test_empty_search_is_retried_and_later_result_keeps_both_request_receipts():
    from datetime import timedelta

    import httpx
    from django.utils import timezone

    from core.product_release_acquisition import (
        execute_hf_name_search,
        queue_hf_name_search,
    )
    from core.product_release_dossiers import record_release_report

    post = models.Post.objects.create(tweet_id="delayed-repo", text="We announce Delayed-Model")
    brand = models.Brand.objects.create(nickname="delayed-publisher")
    models.DataSource.objects.get_or_create(
        pk="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption"}
    )
    event, _, _ = record_release_report(
        post=post, record={"model_name": "Delayed-Model"},
        release_identity="delayed-release", observed_name="Delayed-Model", source_url=None,
        brand=brand, maturity_code="unknown", release_value=None,
        release_precision="unknown", extraction_version="test",
    )
    claim = models.EventDossierClaim.objects.get(
        event_dossier_source__event_dossier=event, claim_kind_reference__code="release_report"
    )
    job = queue_hf_name_search(claim.pk)
    answers = iter([[], [{"id": "publisher/Delayed-Model"}]])
    client = httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=next(answers))))
    first = execute_hf_name_search(job.pk, client=client)
    assert first["outcome"] == "empty"
    assert models.CollectionRun.objects.get(pk=first["run_id"]).status == "partial"
    assert not models.Product.objects.exists()
    models.CollectionJob.objects.filter(pk=job.pk).update(next_retry_at=timezone.now() - timedelta(seconds=1))
    second = execute_hf_name_search(job.pk, client=client)
    assert second["run_id"] == first["run_id"] and second["outcome"] == "found"
    run = models.CollectionRun.objects.get(pk=first["run_id"])
    assert run.request_count == 2 and run.attempts.count() == 2
    assert models.CollectionRequest.objects.filter(attempt__run=run).count() == 2


@pytest.mark.parametrize("already_known,malformed", [(False, False), (True, False), (False, True)])
def test_exact_source_repo_is_captured_after_delayed_availability_without_confirmation(already_known, malformed):
    from datetime import timedelta

    import httpx
    from django.utils import timezone

    from core.collection_capture import observation_object_documents
    from core.product_release_acquisition import (
        execute_hf_name_search,
        queue_hf_name_search,
    )
    from core.product_release_dossiers import record_release_report

    url = "https://huggingface.co/unknown-lab/model-z"
    if already_known:
        models.Product.objects.create(repo_id="unknown-lab/model-z", display_name="Curated name", likes=99)
    post = models.Post.objects.create(tweet_id="exact-delayed", text=f"Announcing Model Z {url}")
    models.DataSource.objects.get_or_create(
        pk="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption"}
    )
    event, _, _ = record_release_report(
        post=post, record={"model_name": "Model Z", "source_url": url},
        release_identity="exact-delayed", observed_name="Model Z", source_url=url,
        maturity_code="unknown", release_value=None, release_precision="unknown",
        extraction_version="test",
    )
    claim = models.EventDossierClaim.objects.get(
        event_dossier_source__event_dossier=event, claim_kind_reference__code="release_report"
    )
    job = queue_hf_name_search(claim.pk)
    assert job.targets.get().target_role == "exact_model"
    responses = iter([httpx.Response(404), httpx.Response(200, json={
        "id": "unknown-lab/model-z", "downloads": "invalid" if malformed else 17, "likes": 3,
    })])
    calls = []
    def respond(request):
        calls.append(request)
        return next(responses)
    client = httpx.Client(transport=httpx.MockTransport(respond))
    first = execute_hf_name_search(job.pk, client=client)
    assert first["outcome"] == "not_found" and first["physical_requests"] == 1
    models.CollectionJob.objects.filter(pk=job.pk).update(next_retry_at=timezone.now() - timedelta(seconds=1))
    second = execute_hf_name_search(job.pk, client=client)
    assert second["outcome"] == "found" and second["run_id"] == first["run_id"]
    observation = models.CollectionObservation.objects.get(run_id=second["run_id"])
    assert observation.processing_outcome == ("projection_error" if malformed else "unresolved")
    assert observation_object_documents(observation)[0]["downloads"] == ("invalid" if malformed else 17)
    assert observation.observed_at is not None
    assert all(str(call.url).startswith("https://huggingface.co/api/models/unknown-lab/model-z?") for call in calls)
    assert models.CollectionRequest.objects.filter(attempt__run_id=second["run_id"]).count() == 2
    product = models.Product.objects.get(repo_id="unknown-lab/model-z")
    assert observation.product_id == product.pk and observation.created_product is not already_known
    assert product.brand_id is None and product.publisher_account_id is None
    subject = models.MeasurementSubject.objects.get(product=product, subject_kind="product")
    assert not models.SourceSubjectMapping.objects.filter(subject=subject).exists()
    if already_known:
        assert product.display_name == "Curated name" and product.likes == 99
    elif malformed:
        assert product.downloads is None and product.likes is None
    else:
        assert product.downloads == 17 and product.likes == 3
        assert product.hf_metadata["groups"]["detail"]["observation"]["id"] == observation.pk
    assert not models.PostBrandProduct.objects.exists()
    assert not models.ProductReleaseDetail.objects.exists()
    assert execute_hf_name_search(job.pk, client=client)["physical_requests"] == 0
    assert len(calls) == 2
    # A later dossier shares the retained capture without another request.
    other, _, _ = record_release_report(
        post=post, record={"model_name": "Model Z", "source_url": url},
        release_identity="another-exact-claim", observed_name="Model Z", source_url=url,
        maturity_code="unknown", release_value=None, release_precision="unknown",
        extraction_version="test",
    )
    other_claim = models.EventDossierClaim.objects.get(
        event_dossier_source__event_dossier=other, claim_kind_reference__code="release_report"
    )
    assert queue_hf_name_search(other_claim.pk).pk == job.pk
    assert other.sources.filter(collection_observation=observation).exists()
    assert models.Product.objects.filter(repo_id="unknown-lab/model-z").count() == 1
    assert models.MeasurementSubject.objects.filter(product=product).count() == 1
    assert len(calls) == 2


def test_unbound_hf_link_does_not_select_exact_lookup():
    from core.product_release_acquisition import queue_hf_name_search
    from core.product_release_dossiers import record_release_report

    post = models.Post.objects.create(tweet_id="unbound-repo", text="Announcing Model Z")
    models.DataSource.objects.get_or_create(
        pk="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption"}
    )
    event, _, _ = record_release_report(
        post=post, record={"model_name": "Model Z", "candidate_repo_id": "somebody/model-z"},
        release_identity="unbound-repo", observed_name="Model Z", source_url=None,
        maturity_code="unknown", release_value=None, release_precision="unknown",
        extraction_version="test",
    )
    claim = models.EventDossierClaim.objects.get(
        event_dossier_source__event_dossier=event, claim_kind_reference__code="release_report"
    )
    assert queue_hf_name_search(claim.pk).targets.get().target_role == "name_search"


@pytest.mark.parametrize("additional_parents", [0, 5])
def test_exact_release_enqueues_expanded_metadata_and_retains_base_model_claims(additional_parents):
    from datetime import timedelta

    import httpx
    from django.utils import timezone

    from core.collection_capture import observation_object_documents
    from core.product_release_acquisition import (
        execute_hf_name_search,
        link_source_reported_parent,
        queue_hf_lineage_parent,
        queue_hf_name_search,
    )
    from core.product_release_dossiers import record_release_report

    models.DataSource.objects.get_or_create(
        pk="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption"}
    )
    url = "https://huggingface.co/author/derived"
    post = models.Post.objects.create(tweet_id="expanded-derived", text=f"We release a model {url}")
    dossier, _, _ = record_release_report(
        post=post, record={"model_name": "derived", "source_url": url},
        release_identity="expanded-derived", observed_name="derived", source_url=url,
        maturity_code="unknown", release_value=None, release_precision="unknown", extraction_version="test",
    )
    claim = models.EventDossierClaim.objects.get(
        event_dossier_source__event_dossier=dossier, claim_kind_reference__code="release_report"
    )
    job = queue_hf_name_search(claim.pk)
    requests = []
    parent_names = ["Qwen/base", "Gemma/base"] + [f"Other/base{index}" for index in range(additional_parents)]
    def respond(request):
        requests.append(request)
        if request.url.params.get("blobs"):
            return httpx.Response(200, json={"id": "author/derived"})
        if len(request.url.params.get_list("expand")) > 10:
            return httpx.Response(400)
        return httpx.Response(200, json={
            "id": "author/derived", "cardData": {
                "base_model": parent_names, "base_model_relation": "merge"
            },
        })
    client = httpx.Client(transport=httpx.MockTransport(respond))
    assert execute_hf_name_search(job.pk, client=client)["outcome"] == "found"
    expanded_job = models.CollectionJob.objects.get(targets__target_role="expanded_model")
    result = execute_hf_name_search(expanded_job.pk, client=client)
    assert result["outcome"] == "found" and result["metadata_coverage"] == "partial_expansion"
    assert result["physical_requests"] == 2
    observation = models.CollectionObservation.objects.get(run_id=result["run_id"])
    assert observation.processing_outcome == "partial_expansion"
    assert observation_object_documents(observation)[0]["cardData"]["base_model_relation"] == "merge"
    lineage = models.EventDossierClaim.objects.filter(
        event_dossier_source__event_dossier=dossier, scope_key__startswith="hf_base_model:"
    )
    assert {row.source_excerpt for row in lineage} == set(parent_names)
    assert models.EventDossierClaim.objects.filter(scope_key__startswith="hf_base_model_limit:").exists() == (additional_parents > 0)
    assert all(row.source_archive_id == observation.inputs.get().input_request.archive_id for row in lineage)
    from core.measurement_taxonomy import digest

    fabricated = add_claim(
        lineage.first().event_dossier_source_id, claim_kind="release_context",
        scope_key="hf_base_model:" + digest(["Other/model", "merge"]),
        assertion_text="A fabricated parent", source_excerpt="Other/model",
        source_locator=url, extraction_version="hf-card-base-model-v1",
    )
    with pytest.raises(ValueError, match="differs from captured"):
        queue_hf_lineage_parent(fabricated.pk, observation.pk)
    assert not models.ProductRelationship.objects.exists()
    assert models.Product.objects.get(repo_id="author/derived").brand_id is None
    parents = list(models.CollectionJob.objects.filter(targets__target_role="lineage_model"))
    assert {job.targets.get().native_identifier for job in parents} == set(parent_names[:5])
    attempts = {}
    def parent_response(request):
        name = request.url.path.removeprefix("/api/models/")
        assert name in set(parent_names[:5])
        attempts[name] = attempts.get(name, 0) + 1
        if name == "Qwen/base" and attempts[name] == 1:
            return httpx.Response(404)
        return httpx.Response(200, json={"id": name})
    parent_client = httpx.Client(transport=httpx.MockTransport(parent_response))
    for parent_job in parents:
        parent_result = execute_hf_name_search(parent_job.pk, client=parent_client)
        if parent_job.targets.get().native_identifier == "Qwen/base":
            assert parent_result["outcome"] == "not_found"
            assert not models.Product.objects.filter(repo_id="Qwen/base").exists()
            models.CollectionJob.objects.filter(pk=parent_job.pk).update(
                next_retry_at=timezone.now() - timedelta(seconds=1),
            )
            parent_result = execute_hf_name_search(parent_job.pk, client=parent_client)
        assert parent_result["outcome"] == "found" and parent_result["physical_requests"] == 1
        parent_observation = models.CollectionObservation.objects.get(
            run_id=parent_result["run_id"], projection_kind="hf-release-parent-v1",
        )
        assert parent_observation.product.repo_id == parent_job.targets.get().native_identifier
        assert models.EventDossierSource.objects.filter(
            event_dossier=dossier, collection_observation=parent_observation,
        ).exists()
        assert execute_hf_name_search(parent_job.pk, client=parent_client)["physical_requests"] == 0
    observation.refresh_from_db()
    assert observation.product_id == models.Product.objects.get(repo_id="author/derived").pk
    resolved = models.EventDossierClaim.objects.filter(
        event_dossier_source__collection_observation=observation,
        scope_key__startswith="hf_base_product:",
    )
    assert set(resolved.values_list("reported_product__repo_id", flat=True)) == set(parent_names[:5])
    assert all(row.reported_product_id is None for row in lineage)
    with pytest.raises(IntegrityError), transaction.atomic():
        resolved.update(assertion_text="rewritten")
    assert models.CollectionJob.objects.filter(targets__target_role="expanded_model").count() == 1
    assert models.CollectionJob.objects.filter(targets__target_role="lineage_model").count() == min(5, len(parent_names))
    second_dossier = create_dossier(event_kind="product_release", identity_key=identity_key("reuse-parent", "second"))
    second_source = attach_source(second_dossier.pk, observation_id=observation.pk)
    second_claim = add_claim(
        second_source.pk, claim_kind="release_context", scope_key="hf_base_model:" + digest(["Qwen/base", "merge"]),
        assertion_text="HF model card reports base model Qwen/base; relation merge",
        source_excerpt="Qwen/base", source_locator=url,
        source_archive_id=observation.inputs.get().input_request.archive_id,
        extraction_version="hf-card-base-model-v1",
    )
    assert queue_hf_lineage_parent(second_claim.pk, observation.pk) is None
    assert second_source.claims.get(scope_key__startswith="hf_base_product:").reported_product_id == (
        models.Product.objects.get(repo_id="Qwen/base").pk
    )
    assert models.EventDossierSource.objects.filter(
        event_dossier=second_dossier, collection_observation__product__repo_id="Qwen/base",
    ).exists()
    assert models.CollectionJob.objects.filter(targets__target_role="lineage_model").count() == min(5, len(parent_names))
    before_replay = models.EventDossierClaim.objects.count()
    assert execute_hf_name_search(expanded_job.pk, client=client)["physical_requests"] == 0
    assert models.EventDossierClaim.objects.count() == before_replay
    conflict = models.Product.objects.create(repo_id="wrong/child", display_name="Wrong child")
    models.CollectionObservation.objects.filter(pk=observation.pk).update(product=conflict)
    parent_claim = lineage.get(source_excerpt=parent_observation.source_identifier)
    with pytest.raises(ValueError, match="child observation has conflicting Product identity"):
        link_source_reported_parent(parent_claim, parent_observation)
    observation.refresh_from_db()
    assert observation.product_id == conflict.pk
    assert len(requests) == 3


def test_unknown_publisher_socials_are_separate_unverified_source_evidence():
    import httpx
    from django.utils import timezone

    from core.collection_capture import observation_object_documents
    from core.product_release_acquisition import (
        execute_hf_name_search,
        queue_hf_name_search,
    )
    from core.product_release_dossiers import record_release_report

    url = "https://huggingface.co/newlab/Model"
    post = models.Post.objects.create(tweet_id="new-publisher-socials", text=f"Announcing Model {url}")
    models.DataSource.objects.get_or_create(
        pk="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption"}
    )
    now = timezone.now()
    candidate = models.BrandDiscoveryCandidate.objects.create(
        observed_name="New Lab", candidate_identity="newlab-socials", source_post=post,
        first_observed_at=now, last_observed_at=now,
    )
    dossier, _, _ = record_release_report(
        post=post, record={"model_name": "Model", "source_url": url},
        release_identity="newlab-socials", observed_name="Model", source_url=url,
        candidate=candidate, maturity_code="unknown", release_value=None,
        release_precision="unknown", extraction_version="test",
    )
    claim = models.EventDossierClaim.objects.get(
        event_dossier_source__event_dossier=dossier, claim_kind_reference__code="release_report"
    )
    job = queue_hf_name_search(claim.pk)
    calls = []
    def respond(request):
        calls.append(request.url.path)
        if request.url.path == "/api/models/newlab/Model":
            return httpx.Response(200, json={"id": "newlab/Model", "author": "newlab"})
        assert request.url.path == "/api/organizations/newlab/socials"
        return httpx.Response(200, json={"org": "newlab", "socialHandles": {"twitter": "newlab"}})
    client = httpx.Client(transport=httpx.MockTransport(respond))
    assert execute_hf_name_search(job.pk, client=client)["outcome"] == "found"
    social_job = models.CollectionJob.objects.get(targets__target_role="publisher_socials")
    assert social_job.dossier_claim_links.filter(claim=claim).exists()
    result = execute_hf_name_search(social_job.pk, client=client)
    observation = models.CollectionObservation.objects.get(run_id=result["run_id"])
    assert observation_object_documents(observation)[0]["socialHandles"]["twitter"] == "newlab"
    assert dossier.sources.filter(collection_observation=observation).exists()
    assert observation.processing_outcome == "unresolved"
    assert dossier.current_review_id is None
    assert models.Product.objects.get(repo_id="newlab/Model").brand_id is None
    assert candidate.verification_status == "pending"
    assert execute_hf_name_search(social_job.pk, client=client)["physical_requests"] == 0
    assert len(calls) == 2


def test_partial_search_integration_recovers_during_provider_cooldown(monkeypatch):
    import httpx
    from django.utils import timezone

    from core import product_release_acquisition as acquisition
    from core.product_release_dossiers import record_release_report

    models.DataSource.objects.get_or_create(
        pk="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption"}
    )
    post = models.Post.objects.create(tweet_id="partial-recovery", text="We announce Model4")
    dossier, _, _ = record_release_report(
        post=post, record={"model_name": "Model4"}, release_identity="partial-recovery",
        observed_name="Model4", source_url=None, maturity_code="unknown", release_value=None,
        release_precision="unknown", extraction_version="test",
    )
    claim = models.EventDossierClaim.objects.get(
        event_dossier_source__event_dossier=dossier, claim_kind_reference__code="release_report"
    )
    job = acquisition.queue_hf_name_search(claim.pk)
    calls = []
    def respond(request):
        calls.append(request)
        return httpx.Response(200, json=[{"id": "lab/Model4"}], headers={
            "link": '<https://huggingface.co/api/models?cursor=next>; rel="next"'
        })
    client = httpx.Client(transport=httpx.MockTransport(respond))
    original = acquisition.integrate_acquisition_run
    monkeypatch.setattr(acquisition, "integrate_acquisition_run",
                        lambda _run_id: (_ for _ in ()).throw(RuntimeError("interrupted")))
    with pytest.raises(RuntimeError, match="interrupted"):
        acquisition.execute_hf_name_search(job.pk, client=client)
    job.refresh_from_db()
    assert job.last_attempt.status == "partial" and job.next_retry_at > timezone.now()
    assert job.last_attempt.scopes.get(scope_kind="release_integration").outcome == "pending"
    monkeypatch.setattr(acquisition, "integrate_acquisition_run", original)
    result = acquisition.drain_due_hf_acquisitions(client=client, execute=True, job_ids=[str(job.pk)])
    assert result["provider_calls"] == 0 and result["jobs"][0]["outcome"] == "integration_only"
    assert models.CollectionJob.objects.filter(targets__target_role="exact_model").count() == 1
    assert len(calls) == 1 and not models.Product.objects.exists()


def test_search_resumes_next_page_and_deduplicates_repeated_hits():
    from datetime import timedelta

    import httpx
    from django.utils import timezone

    from core.collection_capture import observation_object_documents
    from core.product_release_acquisition import (
        execute_hf_name_search,
        queue_hf_name_search,
    )
    from core.product_release_dossiers import record_release_report

    post = models.Post.objects.create(tweet_id="paged-release", text="We announce Paged Model")
    brand = models.Brand.objects.create(nickname="paged-publisher")
    models.DataSource.objects.get_or_create(
        pk="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption"}
    )
    event, _, _ = record_release_report(
        post=post, record={"model_name": "Paged Model"},
        release_identity="paged-release", observed_name="Paged Model", source_url=None,
        brand=brand, maturity_code="unknown", release_value=None,
        release_precision="unknown", extraction_version="test",
    )
    claim = models.EventDossierClaim.objects.get(
        event_dossier_source__event_dossier=event, claim_kind_reference__code="release_report"
    )
    job = queue_hf_name_search(claim.pk)
    requests = []

    def respond(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(200, json=[{"id": "lab/one"}], headers={
                "link": '<https://huggingface.co/api/models?cursor=opaque>; rel="next"'
            })
        assert request.url.params["cursor"] == "opaque"
        return httpx.Response(200, json=[
            {"id": "lab/one"}, {"id": "lab/two"}, {"id": "lab/one", "likes": 2}
        ])

    client = httpx.Client(transport=httpx.MockTransport(respond))
    first = execute_hf_name_search(job.pk, client=client)
    assert first["outcome"] == "incomplete"
    models.CollectionJob.objects.filter(pk=job.pk).update(next_retry_at=timezone.now() - timedelta(seconds=1))
    second = execute_hf_name_search(job.pk, client=client)
    assert second["run_id"] == first["run_id"] and second["outcome"] == "found"
    run = models.CollectionRun.objects.get(pk=first["run_id"])
    assert run.request_count == 2 and run.observations.count() == 3
    assert run.observations.filter(source_identifier="lab/one").count() == 2
    assert {observation_object_documents(row)[0]["id"] for row in run.observations.all()} == {"lab/one", "lab/two"}
    scope = run.scopes.get(scope_kind="release_acquisition")
    assert scope.cursor is None and scope.recorded_cursors == ["opaque"]
    assert scope.raw_count == 4


def test_search_stops_when_provider_repeats_continuation_cursor():
    from datetime import timedelta

    import httpx
    from django.utils import timezone

    from core.product_release_acquisition import (
        execute_hf_name_search,
        queue_hf_name_search,
    )
    from core.product_release_dossiers import record_release_report

    post = models.Post.objects.create(tweet_id="loop-release", text="Announcing Loop Model")
    brand = models.Brand.objects.create(nickname="loop-publisher")
    models.DataSource.objects.get_or_create(
        pk="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption"}
    )
    event, _, _ = record_release_report(
        post=post, record={"model_name": "Loop Model"}, release_identity="loop-release",
        observed_name="Loop Model", source_url=None, brand=brand, maturity_code="unknown",
        release_value=None, release_precision="unknown", extraction_version="test",
    )
    claim = models.EventDossierClaim.objects.get(
        event_dossier_source__event_dossier=event, claim_kind_reference__code="release_report"
    )
    job = queue_hf_name_search(claim.pk)
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(200, json=[{"id": "lab/loop"}], headers={
            "link": '<https://huggingface.co/api/models?cursor=loop>; rel="next"'
        })

    client = httpx.Client(transport=httpx.MockTransport(respond))
    first = execute_hf_name_search(job.pk, client=client)
    assert first["outcome"] == "incomplete"
    models.CollectionJob.objects.filter(pk=job.pk).update(next_retry_at=timezone.now() - timedelta(seconds=1))
    second = execute_hf_name_search(job.pk, client=client)
    assert second["outcome"] == "cursor_cycle"
    run = models.CollectionRun.objects.get(pk=first["run_id"])
    assert run.status == "failed" and run.observations.count() == 1
    with pytest.raises(ValueError, match="cursor"):
        execute_hf_name_search(job.pk, client=client)
    assert len(calls) == 2


def test_search_resumes_after_checkpoint_without_repeating_provider_request(monkeypatch):
    from datetime import timedelta

    import httpx
    from django.utils import timezone

    import core.collection_state as state
    from core.product_release_acquisition import (
        execute_hf_name_search,
        queue_hf_name_search,
    )
    from core.product_release_dossiers import record_release_report

    post = models.Post.objects.create(tweet_id="crash-release", text="Announcing Crash Model")
    brand = models.Brand.objects.create(nickname="crash-publisher")
    models.DataSource.objects.get_or_create(
        pk="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption"}
    )
    event, _, _ = record_release_report(
        post=post, record={"model_name": "Crash Model"}, release_identity="crash-release",
        observed_name="Crash Model", source_url=None, brand=brand, maturity_code="unknown",
        release_value=None, release_precision="unknown", extraction_version="test",
    )
    source_claim = models.EventDossierClaim.objects.get(
        event_dossier_source__event_dossier=event, claim_kind_reference__code="release_report"
    )
    job = queue_hf_name_search(source_claim.pk)
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(200, json=[{"id": "lab/model"}])

    client = httpx.Client(transport=httpx.MockTransport(respond))
    finish = state.finish_run
    monkeypatch.setattr(state, "finish_run", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("simulated crash")))
    with pytest.raises(RuntimeError, match="simulated crash"):
        execute_hf_name_search(job.pk, client=client)
    run = models.CollectionRun.objects.get(job=job)
    assert run.observations.count() == 1 and run.scopes.get(scope_kind="release_acquisition").enumeration_complete
    models.CollectionRun.objects.filter(pk=run.pk).update(lease_expires_at=timezone.now() - timedelta(seconds=1))
    monkeypatch.setattr(state, "finish_run", finish)
    result = execute_hf_name_search(job.pk, client=client)
    assert result["outcome"] == "found" and result["run_id"] == str(run.pk)
    assert len(calls) == 1 and models.CollectionRequest.objects.filter(attempt__run=run).count() == 1


def test_queued_search_does_not_run_if_every_linked_release_is_excluded():
    import httpx

    from core.product_release_acquisition import (
        drain_due_hf_acquisitions,
        execute_hf_name_search,
        queue_hf_name_search,
    )
    from core.product_release_dossiers import record_release_report
    from core.product_release_pipeline import record_intake_decision

    post = models.Post.objects.create(tweet_id="excluded-queued", text="Announcing Fake Model")
    brand = models.Brand.objects.create(nickname="excluded-publisher")
    models.DataSource.objects.get_or_create(
        pk="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption"}
    )
    event, _, _ = record_release_report(
        post=post, record={"model_name": "Fake Model"},
        release_identity="excluded-queued-release", observed_name="Fake Model", source_url=None,
        brand=brand, maturity_code="unknown", release_value=None,
        release_precision="unknown", extraction_version="test",
    )
    claim = models.EventDossierClaim.objects.get(
        event_dossier_source__event_dossier=event, claim_kind_reference__code="release_report"
    )
    job = queue_hf_name_search(claim.pk)
    record_intake_decision(event.pk, claim_id=claim.pk, outcome="scam", actor="test",
                           reason="Documented impersonation")
    client = httpx.Client(transport=httpx.MockTransport(lambda _: pytest.fail("unexpected request")))
    result = execute_hf_name_search(job.pk, client=client)
    assert result["outcome"] == "excluded"
    assert not models.CollectionRequest.objects.exists()
    assert not models.CollectionRun.objects.exists()

    # An excluded job must not occupy the entire worker page forever. Another
    # release remains eligible, and a later correction can make the first due.
    other_post = models.Post.objects.create(tweet_id="eligible-queued", text="Announcing Real Model")
    other, _, _ = record_release_report(
        post=other_post, record={"model_name": "Real Model"},
        release_identity="eligible-queued-release", observed_name="Real Model", source_url=None,
        brand=brand, maturity_code="unknown", release_value=None,
        release_precision="unknown", extraction_version="test",
    )
    other_claim = models.EventDossierClaim.objects.get(
        event_dossier_source__event_dossier=other, claim_kind_reference__code="release_report"
    )
    other_job = queue_hf_name_search(other_claim.pk)
    preview = drain_due_hf_acquisitions(client=client, limit=1)
    assert preview["skipped_excluded"] == 1
    assert preview["jobs"][0]["job_id"] == str(other_job.pk)
    record_intake_decision(event.pk, claim_id=claim.pk, outcome="pending", actor="test",
                           reason="Corrected earlier decision")
    preview = drain_due_hf_acquisitions(client=client, limit=1)
    assert preview["jobs"][0]["job_id"] == str(job.pk)


def test_merge_preserves_original_claims_and_rejects_cycles():
    from core.product_release_pipeline import merge_dossiers

    first, original = evidence("merge-source")
    target, _ = evidence("merge-target")
    merge_dossiers(first.pk, target.pk, actor="test", reason="Same identified release")
    first.refresh_from_db()
    assert first.merged_into_id == target.pk
    original.refresh_from_db()
    assert original.event_dossier_source.event_dossier_id == first.pk
    assert target.sources.count() == 2
    merge_dossiers(first.pk, target.pk, actor="test", reason="Same identified release")
    with pytest.raises(ValueError, match="self|cycle"):
        merge_dossiers(target.pk, first.pk, actor="test", reason="Invalid cycle")


def test_management_command_is_dry_by_default_and_resumes_without_duplicates():
    import json
    from datetime import timedelta
    from io import StringIO

    from django.core.management import CommandError, call_command
    from django.utils import timezone

    now = timezone.now()
    for key, text in (
        ("command-1", "Announcing Model A"),
        ("command-2", "ordinary discussion"),
        ("command-3", "New release of Model B"),
    ):
        models.Post.objects.create(tweet_id=key, text=text, created_at=now)
    args = {
        "start": (now - timedelta(minutes=1)).isoformat(),
        "end": (now + timedelta(minutes=1)).isoformat(),
        "source": "post",
        "clock": "publication",
        "batch_size": 2,
    }

    def run(**extra):
        output = StringIO()
        call_command("detect_product_releases", **args, **extra, stdout=output)
        return json.loads(output.getvalue())

    preview = run()
    assert (
        preview["counts"]["candidates"] == 1
        and not models.EventDossier.objects.exists()
    )
    first = run(persist=True)
    second = run(persist=True, cursor=json.dumps(first["next_cursor"]))
    assert second["complete"] and models.EventDossier.objects.count() == 2
    run(persist=True)
    assert models.EventDossier.objects.count() == 2
    bad = dict(first["next_cursor"], selection="wrong")
    with pytest.raises(CommandError, match="Cursor"):
        run(cursor=json.dumps(bad))


def test_supported_non_post_document_can_initiate_pending_release():
    import json
    from datetime import timedelta

    from django.utils import timezone

    from core.collection_capture import archive_document
    from core.product_release_pipeline import persist_source
    from core.product_release_replay import ReplayWindow
    from core.product_release_sources import observation_page
    from tests.collection_fixtures import evidence_job

    now = timezone.now()
    models.DataSource.objects.get_or_create(
        id="github", defaults={"name": "GitHub", "source_type": "model_adoption"}
    )
    run = models.CollectionRun.objects.create(
        job=evidence_job(source_id="github"),
        ingestion_key="f" * 64,
        status="success",
        completed_at=now,
    )
    archive = archive_document(
        json.dumps(
            {
                "listing": {
                    "body": "Today we announce Small Harness",
                    "tag_name": "v1",
                    "draft": False,
                },
                "dimensions": {"kind": "releases"},
                "source_metadata": {},
            }
        ).encode(),
        encoding="selected-json-canonical-v1",
        capture_kind="test",
    )
    observation = models.CollectionObservation.objects.create(
        run=run,
        source_identifier="owner/harness",
        source_subject_kind="repository",
        observation_key="a" * 64,
        legacy_archive=archive,
        published_at=now,
        publication_precision="instant",
    )
    models.CollectionResourceSnapshot.objects.create(
        observation=observation,
        resource_kind="releases",
        native_identifier="owner/harness",
    )
    rows = observation_page(
        ReplayWindow(now - timedelta(minutes=1), now + timedelta(minutes=1))
    )
    assert len(rows) == 1
    result = persist_source(rows[0])
    assert result["disposition"] == "pending"
    assert (
        models.EventDossierSource.objects.get().collection_observation_id
        == observation.pk
    )
    assert not models.Post.objects.exists()


def test_confirmation_refuses_missing_publisher_proof_and_provisional_review_replays():
    from django.utils import timezone

    from core.event_dossiers import ProductReleaseInput
    from core.product_release_pipeline import review_release

    event, claim = evidence("unverified-publisher")
    values = {
        "release": ProductReleaseInput(observed_name="Model A"),
        "claim_ids": [claim.pk],
        "actor": "session analyst",
        "reason": "Source attribution unresolved",
        "evidence_cutoff_at": timezone.now(),
    }
    with pytest.raises(ValueError, match="verified publisher"):
        review_release(event.pk, **values, state="confirmed")
    first = review_release(event.pk, **values)
    assert review_release(event.pk, **values).pk == first.pk
    assert models.EventDossierReview.objects.count() == 1


def test_collection_clock_follows_physical_request_through_cached_page_use():
    from datetime import timedelta

    from django.utils import timezone

    from core.collection_capture import archive_legacy
    from core.collection_pages import append_page_receipt
    from core.collection_state import claim_job, import_scope_checkpoints
    from core.product_release_replay import ReplayWindow
    from core.product_release_sources import post_page
    from core.provider_batches import record_post_membership
    from tests.test_backfill_collection import ready_job

    now = timezone.now()
    models.Post.objects.create(
        tweet_id="refetched-release",
        text="Announcing A",
        created_at=now - timedelta(days=3),
    )
    models.Post.objects.filter(pk="refetched-release").update(
        fetched_at=now - timedelta(days=2)
    )
    job = ready_job()
    claim = claim_job(
        job.pk, invocation_id="release-replay-clock", manual_authorized=True, typed=True
    )
    import_scope_checkpoints(
        claim,
        definition_sha256=job.definition_sha256,
        scopes=job.scope["units"],
        provenance={"format": "fixture"},
        typed=True,
    )
    scope = models.CollectionScopeRun.objects.get(
        run_id=claim.run_id, scope_kind="x_query"
    )
    with transaction.atomic():
        record_post_membership(scope.run, scope, ["refetched-release"])
    request = models.CollectionRequest.objects.create(
        attempt=scope.run.attempts.get(),
        scope_run=scope,
        ordinal=1,
        transport_outcome="received",
        http_status=200,
        received_at=now,
        archive=archive_legacy({"tweets": []}),
    )
    later = now + timedelta(hours=1)
    append_page_receipt(
        scope,
        {
            "observed_at": later.isoformat(),
            "pages_received": 1,
            "raw_count": 1,
            "received_post_ids": ["refetched-release"],
            "post_ids": ["refetched-release"],
            "prefetch_request_id": str(request.pk),
            "prefetch_request_run_id": str(scope.run_id),
            "prefetch_replayed": True,
        },
    )
    physical = post_page(
        ReplayWindow(now - timedelta(seconds=1), now + timedelta(seconds=1)),
        clock="collection",
    )
    assert len(physical) == 1 and physical[0].clock_basis == "physical_receipt"
    cached = post_page(
        ReplayWindow(later - timedelta(seconds=1), later + timedelta(seconds=1)),
        clock="collection",
    )
    assert cached == []


@pytest.mark.parametrize("launch_text", [
    "Introducing Qwen4: our new model.",
    "👋Qwen4 is here, new with vision.",
    "正式发布 Qwen4：我们的新模型。",
    "正式發布 Qwen4：我們的新模型。",
    "Qwen4を正式にリリースしました。",
])
def test_pulse_uses_prior_unclassified_publisher_announcement_for_exact_version(monkeypatch, settings, tmp_path, launch_text):
    from datetime import UTC, datetime

    from core.pulse_readers import release_page
    from monitor import pulse_control
    from monitor.pulse_processing import process_saved_findings
    from tests.test_classified_product_releases import setup_cycle

    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    pulse_control.initialize(directory=tmp_path, state="running", actor="fixture", reason="test")
    state, runner, transport = setup_cycle(monkeypatch, official=True)
    author = state.post.author
    models.Post.objects.filter(pk=state.pk).update(created_at=datetime(2026, 11, 18, tzinfo=UTC))
    # Pre-release mentions and teasers can outnumber the per-product history budget.
    models.Post.objects.bulk_create([
        models.Post(tweet_id=f"prerelease-{i}", author=author, text="Testing Qwen4 internally.",
                    created_at=datetime(2026, 7, 1, tzinfo=UTC)) for i in range(18)
    ])
    for i, text in enumerate(("Meet Qwen4: coming soon.", "Introducing Qwen4: not released yet.",
                              "Announcing Qwen4 tomorrow?", "Meet Qwen4: will launch next week.")):
        models.Post.objects.create(tweet_id=f"teaser-{i}", author=author, text=text,
                                   created_at=datetime(2026, 7, 2, tzinfo=UTC))
    for key, text in [
        ("prior-launch", launch_text),
        ("prior-namesake", "Introducing Qwen4.1: our new model."),
        ("prior-discussion", "We tested Qwen4 today."),
        ("prior-other-release", "Introducing Aster2, trained on Qwen4."),
        ("prior-update", "Introducing Qwen4 API integration."),
    ]:
        models.Post.objects.create(tweet_id=key, author=author, text=text, created_at=datetime(2026, 7, 16, tzinfo=UTC))
    runner._run_post_fetch([], run_id="saved-release-history")
    process_saved_findings()
    event = models.EventDossier.objects.get()
    prior = event.sources.get(post_id="prior-launch")
    claim = prior.claims.get(claim_kind_reference__code="announcement")
    assert claim.effective_at == datetime(2026, 7, 16, tzinfo=UTC)
    assert claim.reported_product.display_name == "Qwen4"
    assert set(event.sources.values_list("post_id", flat=True)) == {state.pk, "prior-launch"}
    assert not models.PostEnrichmentState.objects.filter(pk="prior-launch").exists()
    counts = (models.EventDossierSource.objects.count(), models.EventDossierClaim.objects.count())
    from core.product_release_detection_queue import enqueue_posts
    enqueue_posts([state.pk])
    process_saved_findings()
    assert counts == (models.EventDossierSource.objects.count(), models.EventDossierClaim.objects.count())
    assert len(transport.calls) == 2
    assert release_page()["entries"][0]["timeline_date"] == claim.effective_at.date()
