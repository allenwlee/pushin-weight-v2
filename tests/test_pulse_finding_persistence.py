import pytest
from django.db import transaction

from core import models

pytestmark = [pytest.mark.requires_postgres, pytest.mark.django_db(transaction=True)]


def finding(name="Model A", key="a" * 64):
    return {
        "finding_key": key,
        "observed_name": name,
        "version": None,
        "variant": None,
        "novelty": "new_release",
        "category": "model-llm",
        "brand_id": None,
        "brand_candidate_id": None,
        "candidate_repo_id": None,
        "assertions": [
            {
                "claim_kind": "announcement",
                "assertion_text": "Released Model A",
                "source_excerpt": "Released Model A",
                "source_locator": None,
                "access_channel": None,
                "effective_precision": "unknown",
                "event_timezone": None,
                "effective_at": None,
                "effective_date": None,
                "effective_year": None,
                "effective_month": None,
                "not_before": None,
                "not_after": None,
            }
        ],
    }


def test_saved_findings_replay_and_read_without_creating_products():
    from core.product_release_dossiers import (
        persist_classified_release_findings,
        read_saved_release_findings,
    )

    post = models.Post.objects.create(tweet_id="pulse-p2-1", text="Released Model A")
    args = {
        "source": {"kind": "post", "id": post.pk},
        "revision_id": "b" * 64,
        "content_fingerprint": "c" * 64,
        "extraction_version": "classifier-v1",
        "findings": [finding()],
    }
    first = persist_classified_release_findings(**args)
    second = persist_classified_release_findings(**args)
    assert (
        first["findings"][0]["anchor_claim_id"]
        == second["findings"][0]["anchor_claim_id"]
    )
    assert (
        len(
            read_saved_release_findings(
                source=args["source"], revision_id=args["revision_id"]
            )
        )
        == 1
    )
    assert models.EventDossier.objects.count() == 1
    # 5 claims per single-assertion finding: finding anchor, category, name, novelty, and assertion.
    assert models.EventDossierClaim.objects.count() == 5
    assert models.EventDossierClaim.objects.get(scope_key__startswith="pulse-novelty-v1:").assertion_text == "new_release"
    assert not models.Product.objects.exists()


def test_single_finding_resource_observation_and_replay():
    from time import perf_counter

    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from core.product_release_dossiers import persist_classified_release_findings

    post = models.Post.objects.create(tweet_id="pulse-measurement", text="Released Model A")
    args = {
        "source": {"kind": "post", "id": post.pk}, "revision_id": "b" * 64,
        "content_fingerprint": "c" * 64, "extraction_version": "test", "findings": [finding()],
    }
    observations = []
    for _ in range(2):
        start = perf_counter()
        with CaptureQueriesContext(connection) as queries:
            persist_classified_release_findings(**args)
        observations.append((len(queries), round((perf_counter() - start) * 1000, 2)))
    archive = models.CollectionEvidenceArchive.objects.get(capture_kind="product_release_intake")
    assert models.EventDossier.objects.count() == 1
    assert models.EventDossierSource.objects.count() == 1
    # 5 claims per single-assertion finding: finding anchor, category, name, novelty, and assertion.
    assert models.EventDossierClaim.objects.count() == 5
    assert models.EventDossierClaim.objects.get(scope_key__startswith="pulse-novelty-v1:").assertion_text == "new_release"
    assert models.CollectionEvidenceArchive.objects.count() == 1
    assert not models.Product.objects.exists()
    print(f"first/replay query counts and ms: {observations}; archive bytes: {archive.byte_count}")


def test_lineage_evidence_is_preserved_without_guessing_a_product():
    from core.product_release_dossiers import (
        persist_classified_release_findings,
        read_saved_release_findings,
    )

    post = models.Post.objects.create(tweet_id="pulse-lineage", text="Model A succeeds Model 0")
    item = finding()
    item["lineage_evidence"] = [{
        "relationship_kind": "new_version", "parent_observed_name": "Model 0",
        "source_excerpt": post.text, "source_locator": None,
    }]
    args = {"source": {"kind": "post", "id": post.pk}, "revision_id": "b" * 64,
                "content_fingerprint": "c" * 64, "extraction_version": "test", "findings": [item]}
    result = persist_classified_release_findings(**args)
    assert persist_classified_release_findings(**args)["findings"][0]["anchor_claim_id"] == result["findings"][0]["anchor_claim_id"]
    claim = models.EventDossierClaim.objects.get(scope_key__startswith="pulse-lineage-v1:")
    assert claim.source_excerpt == post.text and claim.reported_product_id is None
    assert read_saved_release_findings(source=args["source"], revision_id=args["revision_id"])[0]["finding"]["lineage_evidence"] == item["lineage_evidence"]
    assert not models.ProductRelationship.objects.exists()


def test_lineage_evidence_requires_both_names_in_excerpt():
    from core.product_release_dossiers import persist_classified_release_findings

    post = models.Post.objects.create(tweet_id="pulse-bad-lineage", text="Model A released")
    item = finding()
    item["lineage_evidence"] = [{
        "relationship_kind": "new_version", "parent_observed_name": "Model 0",
        "source_excerpt": post.text, "source_locator": None,
    }]
    with pytest.raises(ValueError, match="lineage"):
        persist_classified_release_findings(
            source={"kind": "post", "id": post.pk}, revision_id="b" * 64,
            content_fingerprint="c" * 64, extraction_version="test", findings=[item],
        )
    assert not models.EventDossier.objects.exists()


def test_external_reference_belongs_to_the_selected_finding_and_preserves_the_post_locator():
    from core.product_release_dossiers import (
        persist_classified_release_findings,
        read_saved_release_findings,
    )

    source_url = "https://x.com/toolteam/status/4001"
    section = "Relay Kit published its technical report: https://t.co/relay42"
    sibling_section = "Beacon App published its installation guide: https://t.co/beacon43"
    report = "https://example.org/relay/technical-report.pdf"
    guide = "https://example.org/beacon/install"
    post = models.Post.objects.create(
        tweet_id="4001", tweet_url=source_url, text=section + "\n" + sibling_section,
        entities={"urls": [
            {"url": "https://t.co/relay42", "expanded_url": report},
            {"url": "https://t.co/beacon43", "expanded_url": guide},
        ]},
    )
    relay = finding("Relay Kit")
    beacon = finding("Beacon App", key="d" * 64)
    for item, excerpt in [(relay, section), (beacon, sibling_section)]:
        item["category"] = "other"
        item["assertions"][0].update(assertion_text=excerpt, source_excerpt=excerpt, source_locator=source_url)
    reference = {"role": "publication", "url": report, "source_locator": source_url, "source_excerpt": section}
    relay["reference_evidence"] = [reference]
    args = {
        "source": {"kind": "post", "id": post.pk}, "revision_id": "b" * 64,
        "content_fingerprint": "c" * 64, "extraction_version": "test", "findings": [relay, beacon],
    }
    saved = persist_classified_release_findings(**args)["findings"]
    assert persist_classified_release_findings(**args)["findings"] == saved
    cited = models.EventDossierClaim.objects.get(scope_key__startswith="pulse-reference-v1:")
    assert str(cited.pk) in saved[0]["assertion_claim_ids"]
    assert (str(cited.event_dossier_source.event_dossier_id), str(cited.source_archive_id)) == (
        saved[0]["dossier_id"], saved[0]["archive_id"],
    )
    assert (cited.source_locator, cited.source_excerpt, cited.reported_product_id) == (report, section, None)
    anchors = models.EventDossierClaim.objects.filter(scope_key__startswith="pulse-finding-v1:")
    assert set(anchors.values_list("source_locator", flat=True)) == {source_url}
    read = read_saved_release_findings(source=args["source"], revision_id=args["revision_id"])
    assert {r["finding"]["observed_name"]: r["finding"].get("reference_evidence", []) for r in read} == {
        "Relay Kit": [reference], "Beacon App": [],
    }
    assert not models.Product.objects.exists()

    for changed in ({"url": guide}, {"url": "https://example.org/unsourced"}, {"source_locator": guide}):
        relay["reference_evidence"] = [{**reference, **changed}]
        with pytest.raises(ValueError, match="reference"):
            persist_classified_release_findings(**args)
    assert models.EventDossierClaim.objects.filter(scope_key__startswith="pulse-reference-v1:").count() == 1


def test_reported_relationship_preserves_source_direction_across_dossier_merge():
    from django.db import IntegrityError

    from core.event_dossiers import create_dossier, identity_key
    from core.product_release_dossiers import (
        persist_classified_release_findings,
        read_saved_release_findings,
    )
    from core.product_release_pipeline import merge_dossiers

    source_url = "https://x.com/author/status/7"
    offering, host = "Orchid Reader", "Folio Plus"
    passage = "Orchid Reader is now available on Folio Plus."
    post = models.Post.objects.create(tweet_id="reported-access", text=passage, tweet_url=source_url)
    edge = {"relationship_kind": "available_on", "related_name": host,
            "source_locator": source_url, "source_excerpt": passage}
    item = finding(offering)
    item.update(category="other", novelty="availability_update", relationship_evidence=[edge])
    item["assertions"][0].update(claim_kind="availability", source_excerpt=passage,
                                 assertion_text=passage, source_locator=source_url)
    args = {"source": {"kind": "post", "id": post.pk}, "revision_id": "b" * 64,
            "content_fingerprint": "c" * 64, "extraction_version": "test", "findings": [item]}

    original = persist_classified_release_findings(**args)["findings"][0]
    assert persist_classified_release_findings(**args)["findings"][0] == original
    claim = models.EventDossierClaim.objects.get(reported_relationship_type__isnull=False)
    assert claim.reported_relationship_type.code == "available_on"
    assert (claim.related_offering_name, claim.source_locator, claim.source_excerpt) == (host, source_url, passage)
    assert claim.reported_product_id is None
    assert str(claim.pk) in original["assertion_claim_ids"]
    assert str(claim.source_archive_id) == original["archive_id"]
    assert str(claim.event_dossier_source.event_dossier_id) == original["dossier_id"]
    assert not models.Product.objects.exists()

    # A bulk writer must also supply both halves of a reported relation.
    with pytest.raises(IntegrityError), transaction.atomic():
        models.EventDossierClaim.objects.filter(pk=claim.pk).update(related_offering_name=None)
    for change in ({"related_name": "Folio Basic"}, {"source_locator": "https://x.com/other/status/8"}):
        item["relationship_evidence"] = [{**edge, **change}]
        with pytest.raises(ValueError, match="relationship"):
            persist_classified_release_findings(**args)
    item["relationship_evidence"] = [edge]

    target = create_dossier(event_kind="product_release", identity_key=identity_key("test", "reported-host"))
    merge_dossiers(original["dossier_id"], target.pk, actor="test", reason="Same release")
    copy = models.EventDossierClaim.objects.get(
        event_dossier_source__event_dossier=target, reported_relationship_type__isnull=False,
    )
    assert (copy.reported_relationship_type_id, copy.related_offering_name, copy.source_archive_id) == (
        claim.reported_relationship_type_id, host, claim.source_archive_id,
    )
    saved = read_saved_release_findings(source=args["source"], revision_id=args["revision_id"])
    assert saved[0]["finding"]["relationship_evidence"] == [edge]


def test_reported_window_is_bound_to_the_exact_post_item_and_its_original_clock():
    from datetime import UTC, datetime, timedelta

    from core.product_release_dossiers import (
        persist_classified_release_findings,
        read_saved_release_findings,
    )
    from core.release_reporting_windows import reporting_window

    published = datetime(2025, 1, 1, 2, 15, tzinfo=UTC)
    header = "Cambios de las últimas 36 horas."
    quote = "Orquídea agregó nuevas voces."
    url = "https://x.com/author/status/17"
    post = models.Post.objects.create(
        tweet_id="clocked-list", tweet_url=url, created_at=published,
        text=f"{header}\n1. {quote}\n2. Coral agregó voces ayer.",
    )
    item = finding("Orquídea")
    item["assertions"][0].update(assertion_text=quote, source_excerpt=quote, source_locator=url)
    window = reporting_window(item, post.text, url, "hours_36", published.isoformat())
    assert window is not None
    item["reporting_window"] = window
    args = {"source": {"kind": "post", "id": post.pk}, "revision_id": "b" * 64,
            "content_fingerprint": "c" * 64, "extraction_version": "test", "findings": [item]}
    saved = persist_classified_release_findings(**args)["findings"][0]
    assert persist_classified_release_findings(**args)["findings"][0] == saved
    timed = models.EventDossierClaim.objects.get(scope_key__startswith="pulse-reporting-window-v1:")
    assert (timed.effective_precision, timed.not_before, timed.not_after) == (
        "range", published - timedelta(hours=36), published,
    )
    assert (timed.source_excerpt, timed.source_locator, str(timed.source_archive_id)) == (header, url, saved["archive_id"])
    assert str(timed.pk) in saved["assertion_claim_ids"]
    record, = read_saved_release_findings(source=args["source"], revision_id=args["revision_id"])
    assert record["finding"]["reporting_window"] == window
    for change in ({"quantity": 24}, {"item_excerpt": "Coral agregó voces ayer."},
                   {"source_published_at": "2026-12-02T23:00:00+00:00"}):
        item["reporting_window"] = {**window, **change}
        with pytest.raises(ValueError, match="time window"):
            persist_classified_release_findings(**args)


def test_source_signed_promotion_never_publishes_a_release_or_starts_collection():
    from core.classified_product_releases import (
        prepare_publication_findings,
        targeted_release_findings,
    )
    from core.product_release_dossiers import persist_classified_release_findings
    from core.product_release_findings import SCHEMA, excluded_release_promotion

    platform, publisher = "https://t.co/platform", "https://t.co/publisher"
    sentence = "Garden 2 is now on the market."
    post = models.Post.objects.create(
        tweet_id="campaign-with-model", author_handle="reader",
        text=f"{sentence} Try it at {platform}. More from {publisher}. @BAI_AGI #TRONEcoStar",
        entities={"urls": [{"url": platform, "expanded_url": "https://chat.b.ai"},
                           {"url": publisher, "expanded_url": "https://publisher.example/garden"}]},
    )
    result = {"release_findings_version": SCHEMA, "release_findings": [finding("Garden 2")]}
    saved, manifest = prepare_publication_findings(post=post, tweet={"text": post.text}, result=result)
    assert saved == [] and manifest["finding_keys"] == []
    record = {"model_name": "Garden 2", "source_excerpt": sentence, "novelty": "new_release",
              "categories": ["model-llm"]}
    assert targeted_release_findings(post=post, tweet={"text": post.text}, records=[record]) == ()
    persist_classified_release_findings(source={"kind": "post", "id": post.pk}, revision_id="b" * 64,
                                        content_fingerprint="c" * 64, findings=saved, extraction_version="test")
    assert models.Post.objects.filter(pk=post.pk).exists()
    assert not models.EventDossier.objects.exists() and not models.CollectionJob.objects.exists()

    post.text = f"{sentence} Official launch {publisher}. Other distributor @BAI_AGI {platform}."
    assert not excluded_release_promotion(post, [{"name": "B.AI"}])
    independent, = targeted_release_findings(post=post, tweet={"text": post.text}, records=[record])
    assert independent["observed_name"] == "Garden 2"
    post.text = f"Try the new tools at {platform}!"
    assert excluded_release_promotion(post, [{"domain": "b.ai"}])
    post.entities["urls"][0]["expanded_url"] = "https://b.ai.example/"
    assert not excluded_release_promotion(post, [{"domain": "b.ai"}])


@pytest.mark.parametrize("invalid_field", ["access_channel", "unknown_repo_stop", "target_and_stop"])
def test_invalid_second_finding_rolls_back_first_and_empty_creates_no_dossier(invalid_field):
    from core.product_release_dossiers import persist_classified_release_findings

    post = models.Post.objects.create(tweet_id="pulse-p2-2", text="Released Model A")
    args = {
        "source": {"kind": "post", "id": post.pk},
        "revision_id": "b" * 64,
        "content_fingerprint": "c" * 64,
        "extraction_version": "classifier-v1",
    }
    invalid = finding(key="d" * 64)
    if invalid_field == "access_channel":
        invalid["assertions"][0]["access_channel"] = "not-a-channel"
    elif invalid_field == "unknown_repo_stop":
        invalid["repository_stop_reason"] = "unrecognized"
    else:
        invalid["candidate_repo_id"] = "acme/Model-A"
        invalid["repository_stop_reason"] = "no_exact_hf_model_link_in_post"
    with pytest.raises(ValueError), transaction.atomic():
        persist_classified_release_findings(**args, findings=[finding(), invalid])
    assert not models.EventDossier.objects.exists()
    assert (
        persist_classified_release_findings(**args, findings=[])["outcome"]
        == "no_findings"
    )
    assert not models.EventDossier.objects.exists()


def test_unnamed_finding_is_recoverable_and_changed_replay_is_rejected():
    from core.product_release_dossiers import (
        persist_classified_release_findings,
        read_saved_release_findings,
    )

    post = models.Post.objects.create(tweet_id="pulse-p2-3", text="Released Model A")
    args = {
        "source": {"kind": "post", "id": post.pk},
        "revision_id": "b" * 64,
        "content_fingerprint": "c" * 64,
        "extraction_version": "classifier-v1",
    }
    item = finding(name=None)
    result = persist_classified_release_findings(**args, findings=[item])
    anchor = models.EventDossierClaim.objects.get(
        pk=result["findings"][0]["anchor_claim_id"]
    )
    assert anchor.claim_kind_reference.code == "release_signal"
    assert (
        read_saved_release_findings(
            source=args["source"], revision_id=args["revision_id"]
        )[0]["finding"]["observed_name"]
        is None
    )
    item["category"] = "other"
    with pytest.raises(ValueError, match="changed evidence"):
        persist_classified_release_findings(**args, findings=[item])
    assert models.EventDossierClaim.objects.count() == 4
    assert models.EventDossierClaim.objects.get(scope_key__startswith="pulse-novelty-v1:").assertion_text == "new_release"


def test_different_offerings_share_post_but_keep_separate_evidence():
    from core.product_release_dossiers import persist_classified_release_findings

    post = models.Post.objects.create(tweet_id="pulse-p2-4", text="Released Model A")
    result = persist_classified_release_findings(
        source={"kind": "post", "id": post.pk},
        revision_id="b" * 64,
        content_fingerprint="c" * 64,
        extraction_version="classifier-v1",
        findings=[finding(), finding(key="e" * 64)],
    )
    assert len({row["dossier_id"] for row in result["findings"]}) == 2
    assert models.EventDossierSource.objects.filter(post=post).count() == 2


def test_merged_finding_replays_and_reads_once_from_canonical_dossier():
    from core.event_dossiers import (
        add_claim,
        attach_source,
        create_dossier,
        identity_key,
    )
    from core.product_release_dossiers import (
        persist_classified_release_findings,
        read_saved_release_findings,
    )
    from core.product_release_pipeline import merge_dossiers

    post = models.Post.objects.create(
        tweet_id="pulse-p2-merge", text="Released Model A"
    )
    args = {
        "source": {"kind": "post", "id": post.pk},
        "revision_id": "b" * 64,
        "content_fingerprint": "c" * 64,
        "extraction_version": "classifier-v1",
        "findings": [finding()],
    }
    original = persist_classified_release_findings(**args)["findings"][0]
    target = create_dossier(
        event_kind="product_release", identity_key=identity_key("test", "merge-target")
    )
    other = models.Post.objects.create(tweet_id="pulse-p2-other", text="Other evidence")
    linked = attach_source(target.pk, post_id=other.pk)
    add_claim(
        linked.pk,
        claim_kind="announcement",
        scope_key="other",
        assertion_text=other.text,
        source_excerpt=other.text,
        extraction_version="test",
    )
    merge_dossiers(
        original["dossier_id"], target.pk, actor="test", reason="Same release"
    )
    saved = read_saved_release_findings(
        source=args["source"], revision_id=args["revision_id"]
    )
    assert len(saved) == 1
    assert saved[0]["dossier_id"] == str(target.pk)
    replay = persist_classified_release_findings(**args)
    assert replay["findings"][0]["dossier_id"] == str(target.pk)


def test_assertion_order_does_not_change_saved_evidence():
    from core.product_release_dossiers import persist_classified_release_findings

    post = models.Post.objects.create(
        tweet_id="pulse-p2-order", text="Released Model A"
    )
    item = finding()
    other = dict(item["assertions"][0], claim_kind="availability", access_channel="api")
    item["assertions"].append(other)
    args = {
        "source": {"kind": "post", "id": post.pk},
        "revision_id": "b" * 64,
        "content_fingerprint": "c" * 64,
        "extraction_version": "test",
    }
    first = persist_classified_release_findings(**args, findings=[item])
    item["assertions"].reverse()
    second = persist_classified_release_findings(**args, findings=[item])
    assert (
        first["findings"][0]["anchor_claim_id"]
        == second["findings"][0]["anchor_claim_id"]
    )
    # 4 finding metadata claims (anchor, category, name, novelty) + 2 distinct assertions.
    assert models.EventDossierClaim.objects.count() == 6


def test_observation_origin_and_post_canonicalization_keep_source_lineage():
    from core.product_release_dossiers import (
        persist_classified_release_findings,
        read_saved_release_findings,
    )
    from tests.test_benchmark_download_db_models import measurement

    _, _, observation = measurement()
    source = {"kind": "observation", "id": observation.pk}
    args = {
        "revision_id": "b" * 64,
        "content_fingerprint": "c" * 64,
        "extraction_version": "test",
        "findings": [finding()],
    }
    result = persist_classified_release_findings(source=source, **args)
    link = models.EventDossierSource.objects.get(pk=result["findings"][0]["source_id"])
    assert link.collection_observation_id == observation.pk and link.post_id is None
    assert (
        len(read_saved_release_findings(source=source, revision_id=args["revision_id"]))
        == 1
    )

    post = models.Post.objects.create(
        tweet_id="pulse-observed-post", text="Released Model A"
    )
    models.CollectionObservation.objects.filter(pk=observation.pk).update(
        source_subject_kind="post",
        post=post,
        source_identifier=post.pk,
        product=None,
        mapping=None,
    )
    result = persist_classified_release_findings(
        source=source, **{**args, "revision_id": "d" * 64}
    )
    link = models.EventDossierSource.objects.get(pk=result["findings"][0]["source_id"])
    assert result["source"] == {"kind": "post", "id": post.pk}
    assert link.post_id == post.pk and link.collection_observation_id is None


def test_issuer_report_is_preserved_with_source_without_assigning_ownership():
    from core.product_release_dossiers import (
        persist_classified_release_findings,
        read_saved_release_findings,
    )

    post = models.Post.objects.create(
        tweet_id="issuer-report", text="We released Model A"
    )
    item = finding()
    item["issuer_evidence"] = {
        "relation": "source_author",
        "source_locator": None,
        "source_excerpt": "We released Model A",
        "observed_name": None,
    }
    args = {
        "source": {"kind": "post", "id": post.pk},
        "revision_id": "b" * 64,
        "content_fingerprint": "c" * 64,
        "extraction_version": "test",
        "findings": [item],
    }
    result = persist_classified_release_findings(**args)
    saved = read_saved_release_findings(
        source=args["source"], revision_id=args["revision_id"]
    )
    assert saved[0]["finding"]["issuer_evidence"] == item["issuer_evidence"]
    claim = models.EventDossierClaim.objects.get(
        scope_key__startswith="pulse-reported-issuer-v1:"
    )
    assert claim.reported_brand_id is None and claim.reported_product_id is None
    assert result["findings"][0]["identity"] == "unresolved"


def test_attributed_issuer_must_be_named_in_its_source_excerpt():
    from core.product_release_dossiers import persist_classified_release_findings

    post = models.Post.objects.create(
        tweet_id="invalid-issuer", text="Someone released Model A"
    )
    item = finding()
    item["issuer_evidence"] = {
        "relation": "attributed_party",
        "source_locator": None,
        "source_excerpt": "Someone released Model A",
        "observed_name": "Unrelated",
    }
    with pytest.raises(ValueError, match="issuer"):
        persist_classified_release_findings(
            source={"kind": "post", "id": post.pk},
            revision_id="b" * 64,
            content_fingerprint="c" * 64,
            extraction_version="test",
            findings=[item],
        )
    assert not models.EventDossier.objects.exists()


def test_source_qualified_hf_repository_is_queued_from_saved_finding(monkeypatch, settings):
    from core.product_release_dossiers import persist_classified_release_findings

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = False
    models.DataSource.objects.get_or_create(pk='hf', defaults={'name':'Hugging Face', 'source_type':'model_adoption'})
    post = models.Post.objects.create(tweet_id='pulse-exact-hf', text='Released Model A https://huggingface.co/acme/Model-A')
    item = finding()
    item['candidate_repo_id'] = 'acme/Model-A'
    persist_classified_release_findings(source={'kind':'post', 'id':post.pk}, revision_id='b' * 64,
        content_fingerprint='c' * 64, extraction_version='test', findings=[item])
    job = models.CollectionJob.objects.get(targets__target_role='exact_model')
    assert job.targets.get().native_identifier == 'acme/Model-A'
    assert job.dossier_claim_links.count() == 2


def test_finding_cannot_queue_repo_absent_from_saved_source(settings):
    from core.product_release_dossiers import persist_classified_release_findings

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = False
    models.DataSource.objects.get_or_create(pk='hf', defaults={'name':'Hugging Face', 'source_type':'model_adoption'})
    post = models.Post.objects.create(tweet_id='pulse-wrong-hf', text='Released Model A https://huggingface.co/other/Model-A')
    item = finding()
    item['candidate_repo_id'] = 'acme/Model-A'
    persist_classified_release_findings(source={'kind':'post', 'id':post.pk}, revision_id='b' * 64,
        content_fingerprint='c' * 64, extraction_version='test', findings=[item])
    assert not models.CollectionJob.objects.filter(operation='release_acquisition').exists()


def test_multiple_findings_do_not_guess_which_offering_owns_hf_link(settings):
    from core.product_release_dossiers import persist_classified_release_findings

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = False
    models.DataSource.objects.get_or_create(pk='hf', defaults={'name':'Hugging Face', 'source_type':'model_adoption'})
    post = models.Post.objects.create(tweet_id='pulse-ambiguous-hf', text='Released Model A https://huggingface.co/acme/Model-A')
    first, second = finding(), finding(name='Model B', key='d' * 64)
    persist_classified_release_findings(source={'kind':'post', 'id':post.pk}, revision_id='b' * 64,
        content_fingerprint='c' * 64, extraction_version='test', findings=[first, second])
    assert not models.CollectionJob.objects.filter(operation='release_acquisition').exists()


def test_exact_hf_lead_survives_dossier_merge_before_registration(monkeypatch, settings):
    from core.event_dossiers import create_dossier, identity_key
    from core.product_release_acquisition import queue_hf_name_search
    from core.product_release_dossiers import persist_classified_release_findings
    from core.product_release_pipeline import merge_dossiers

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = False
    monkeypatch.setattr('core.product_release_acquisition.queue_after_commit', lambda *args, **kwargs: None)
    models.DataSource.objects.get_or_create(pk='hf', defaults={'name':'Hugging Face', 'source_type':'model_adoption'})
    post = models.Post.objects.create(tweet_id='pulse-merged-hf', text='Released Model A https://huggingface.co/acme/Model-A')
    item = finding()
    item['candidate_repo_id'] = 'acme/Model-A'
    saved = persist_classified_release_findings(source={'kind':'post', 'id':post.pk}, revision_id='b' * 64,
        content_fingerprint='c' * 64, extraction_version='test', findings=[item])
    original = saved['findings'][0]
    target = create_dossier(event_kind='product_release', identity_key=identity_key('test', 'merged-hf-target'))
    merge_dossiers(original['dossier_id'], target.pk, actor='fixture', reason='same release')
    job = queue_hf_name_search(original['anchor_claim_id'], exact_only=True)
    lead = job.dossier_claim_links.get(claim__scope_key__startswith='pulse-hf-source-link-v1:').claim
    assert lead.event_dossier_source.event_dossier_id == target.pk
    assert lead.event_dossier_source.post_id == post.pk


def test_hf_registration_and_dossier_merge_do_not_deadlock(monkeypatch, settings):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from django.db import connections
    from core import product_release_acquisition as acquisition
    from core.event_dossiers import create_dossier, identity_key
    from core.product_release_dossiers import persist_classified_release_findings
    from core.product_release_pipeline import merge_dossiers

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = False
    monkeypatch.setattr(acquisition, 'queue_after_commit', lambda *args, **kwargs: None)
    models.DataSource.objects.get_or_create(pk='hf', defaults={'name':'Hugging Face', 'source_type':'model_adoption'})
    post = models.Post.objects.create(tweet_id='pulse-concurrent-hf', text='Released Model A https://huggingface.co/acme/Model-A')
    item = finding()
    item['candidate_repo_id'] = 'acme/Model-A'
    saved = persist_classified_release_findings(source={'kind':'post', 'id':post.pk}, revision_id='b' * 64,
        content_fingerprint='c' * 64, extraction_version='test', findings=[item])['findings'][0]
    target = create_dossier(event_kind='product_release', identity_key=identity_key('test', 'concurrent-hf-target'))
    locked, resume = Event(), Event()
    original = acquisition._retain_pulse_hf_lead
    def pause_after_post_lock(*args, **kwargs):
        locked.set()
        assert resume.wait(10)
        return original(*args, **kwargs)
    monkeypatch.setattr(acquisition, '_retain_pulse_hf_lead', pause_after_post_lock)
    def register():
        try:
            return acquisition.queue_hf_name_search(saved['anchor_claim_id'], exact_only=True).pk
        finally:
            connections.close_all()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(register)
        try:
            assert locked.wait(10)
            merge_dossiers(saved['dossier_id'], target.pk, actor='fixture', reason='same release')
        finally:
            resume.set()
        job = models.CollectionJob.objects.get(pk=future.result(timeout=10))
    lead = job.dossier_claim_links.get(claim__scope_key__startswith='pulse-hf-source-link-v1:').claim
    assert lead.event_dossier_source.event_dossier_id == target.pk


def test_saved_pulse_sweep_does_not_expand_unverified_hf_name(settings):
    from core.product_release_acquisition import queue_saved_release_claims
    from core.product_release_dossiers import persist_classified_release_findings

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = False
    models.DataSource.objects.get_or_create(pk='hf', defaults={'name':'Hugging Face', 'source_type':'model_adoption'})
    post = models.Post.objects.create(tweet_id='pulse-sweep-no-hf', text='Released Qwen3.5')
    item = finding(name='Qwen3.5')
    item['assertions'][0]['source_excerpt'] = 'Released Qwen3.5'
    item['assertions'][0]['assertion_text'] = 'Released Qwen3.5'
    persist_classified_release_findings(source={'kind':'post', 'id':post.pk}, revision_id='b' * 64,
        content_fingerprint='c' * 64, extraction_version='test', findings=[item])
    outcome = queue_saved_release_claims(limit=100, persist=True)
    assert outcome['queued'] == 0
    assert not models.CollectionJob.objects.filter(operation='release_acquisition').exists()


def test_duplicate_identical_assertions_are_saved_once_and_remain_replayable():
    from core.product_release_dossiers import persist_classified_release_findings, read_saved_release_findings

    post = models.Post.objects.create(tweet_id="duplicate-finding", text="Released Model A")
    value = finding()
    value["assertions"].append(dict(value["assertions"][0]))
    args = {
        "source": {"kind": "post", "id": post.pk},
        "revision_id": "d" * 64,
        "content_fingerprint": "e" * 64,
        "extraction_version": "classifier-v1",
        "findings": [value],
    }
    first = persist_classified_release_findings(**args)
    second = persist_classified_release_findings(**args)
    assert first["findings"][0]["anchor_claim_id"] == second["findings"][0]["anchor_claim_id"]
    saved = read_saved_release_findings(source=args["source"], revision_id=args["revision_id"])
    assert saved[0]["finding"]["assertions"] == value["assertions"]
    assert models.EventDossierClaim.objects.filter(scope_key__startswith="pulse-assertion-v1:").count() == 1


def test_older_ranking_cannot_reverse_a_newer_source_correction():
    from core.product_identity import resolve_saved_release_finding
    from core.product_release_dossiers import persist_classified_release_findings

    post = models.Post.objects.create(tweet_id="revised-discussion", text="Most used model: Model A")

    def save(text, rev):
        updated = finding()
        updated["assertions"][0].update(assertion_text=text, source_excerpt=text)
        return persist_classified_release_findings(
            source={"kind": "post", "id": post.pk}, revision_id=rev * 64,
            content_fingerprint=rev * 64, extraction_version="test", findings=[updated],
        )["findings"][0]

    original = save(post.text, "a")
    corrected_text = "We released Model A."
    post.text = corrected_text
    post.save(update_fields=["text"])
    updated = save(corrected_text, "b")
    assert updated["dossier_id"] == original["dossier_id"]
    resolve_saved_release_finding(claim_id=updated["anchor_claim_id"])
    resolve_saved_release_finding(claim_id=original["anchor_claim_id"])
    assert not models.EventDossierIntakeDecision.objects.filter(
        event_dossier_id=original["dossier_id"], outcome="non_release").exists()


@pytest.mark.django_db(transaction=True)
def test_new_source_dispatches_its_model_dossiers_once_after_commit(settings, monkeypatch):
    from django.db import transaction

    from core.product_release_dossiers import persist_classified_release_findings
    from monitor.tasks import recover_due_product_releases

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    url = "https://news.paperforge.test/releases"
    report = models.Post.objects.create(tweet_id="source-followup", text=f"Released Alder and Birch. {url}")
    outcome = []
    monkeypatch.setattr(recover_due_product_releases, "apply_async", lambda **kw: outcome.append(kw))
    packet = [finding(name=name, key=f"{i:064x}") for i, name in enumerate(("Alder", "Birch"))]
    for item in packet:
        item["category"] = "model-other"
        item["assertions"][0].update(assertion_text=report.text, source_excerpt=report.text)
    args = {"source": {"kind": "post", "id": report.pk}, "revision_id": "a" * 64,
            "content_fingerprint": "b" * 64, "findings": packet, "extraction_version": "test"}
    with transaction.atomic():
        saved = persist_classified_release_findings(**args)
        assert not outcome
    ids = [row["dossier_id"] for row in saved["findings"]]
    assert len(ids) == 2
    assert [call["kwargs"] for call in outcome] == [{"dossier_ids": ids}]
    persist_classified_release_findings(**args)
    assert len(outcome) == 1

@pytest.mark.parametrize("published", [True, False])
def test_reported_software_preprint_dispatches_from_printed_identifier(settings, monkeypatch, published):
    from django.utils import timezone

    from core.product_release_dossiers import persist_classified_release_findings
    from monitor.tasks import recover_due_product_releases

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    sentence = "We released the code." if published else "We discussed the paper."
    text = f"We describe a Falcon kernel for tiling on Volt chips in arXiv:2610.12345. {sentence}"
    post = models.Post.objects.create(tweet_id="printed-preprint", text=text, created_at=timezone.now())
    item = finding(name="Falcon kernel")
    item["category"] = "other"
    item["assertions"][0].update(assertion_text=text, source_excerpt=text)
    calls = []
    monkeypatch.setattr(recover_due_product_releases, "apply_async", lambda **kwargs: calls.append(kwargs["kwargs"]))
    with transaction.atomic():
        saved = persist_classified_release_findings(source={"kind": "post", "id": post.pk},
            revision_id="1" * 64, content_fingerprint="2" * 64, findings=[item], extraction_version="test")
        assert not calls
    expected = [{"dossier_ids": [saved["findings"][0]["dossier_id"]]}] if published else []
    assert calls == expected
