"""A review that ordinary intake writes must not reduce any result until confirmed.

Each test runs the same evidence twice: with no review, and with a machine
provisional review. The outputs must match. Study and human reviews keep their
existing behavior, which the sibling tests in this suite already pin.
"""

import pytest
from django.utils import timezone

from core.event_dossiers import (
    MACHINE_REVIEW_METHOD_VERSIONS,
    ClaimDecision,
    ProductReleaseInput,
    complete_review,
)
from core.models import Brand, EventDossier, Post, PostBrandProduct, Product
from core.pulse_readers import release_page
from tests.test_pulse_readers import pending_release

pytestmark = [pytest.mark.requires_postgres, pytest.mark.django_db(transaction=True)]

MACHINE = next(iter(sorted(MACHINE_REVIEW_METHOD_VERSIONS)))


def machine_review(event, claim, *, state="provisional", name="Observed model", reviewed_at=None,
                   product_release=None, **kwargs):
    cutoff = kwargs.pop("evidence_cutoff_at", timezone.now())
    return complete_review(
        event.pk,
        expected_current_review_id=kwargs.pop("expected_current_review_id", event.current_review_id),
        display_title=name,
        review_state=state,
        evidence_cutoff_at=cutoff,
        reviewed_at=reviewed_at or cutoff,
        method_version=MACHINE,
        actor="pulse",
        reason="Ordinary intake conclusion",
        claims=[ClaimDecision(claim.pk, "accepted", "Selected finding")],
        product_release=product_release or ProductReleaseInput(observed_name=name),
        **kwargs,
    )


def _finding_fixture(tweet_id, **finding_overrides):
    from core.product_release_dossiers import persist_classified_release_findings
    from tests.test_pulse_finding_persistence import finding

    post = Post.objects.create(tweet_id=tweet_id, text="Released Model A")
    brand = Brand.objects.create(nickname=f"brand-{tweet_id}")
    product = Product.objects.create(display_name="Model A", brand=brand)
    PostBrandProduct.objects.create(
        post=post, brand=brand, product=product, observed_name="Model A",
        source_evidence={"source": "reviewed"}, verification_policy_version="test",
    )
    item = finding()
    item["brand_id"] = brand.pk
    item.update(finding_overrides)
    result = persist_classified_release_findings(
        source={"kind": "post", "id": post.pk}, revision_id="b" * 64,
        content_fingerprint="c" * 64, extraction_version="test", findings=[item],
    )
    row = result["findings"][0]
    return product, EventDossier.objects.get(pk=row["dossier_id"]), row["anchor_claim_id"]


def test_identity_resolves_the_same_with_a_machine_provisional_review():
    from core.models import EventDossierClaim
    from core.product_identity import resolve_saved_release_finding

    product, event, anchor_id = _finding_fixture("parity-identity")
    before = resolve_saved_release_finding(claim_id=anchor_id)
    assert before["status"] == "matched" and before["product_key"] == str(product.product_key)

    # Resolution itself recorded the intake conclusion; the dossier now carries a
    # machine provisional review. Resolving again must give the same answer.
    event.refresh_from_db()
    assert event.current_review.method_version == MACHINE
    assert event.current_review.review_state == "provisional"
    assert EventDossierClaim.objects.filter(pk=anchor_id).exists()
    after = resolve_saved_release_finding(claim_id=anchor_id)
    assert after["status"] == before["status"]
    assert after["product_key"] == before["product_key"]
    assert Product.objects.count() == 1


def test_study_provisional_review_still_withholds_identity():
    from core.product_identity import resolve_saved_release_finding

    product, event, anchor_id = _finding_fixture("parity-study")
    claim = event.sources.get().claims.get(pk=anchor_id)
    complete_review(
        event.pk, expected_current_review_id=None, display_title="Model A",
        review_state="provisional", evidence_cutoff_at=timezone.now(),
        method_version="test-v1", actor="analyst", reason="Study",
        claims=[ClaimDecision(claim.pk, "accepted", "Source")],
        product_release=ProductReleaseInput(observed_name="Model A", product_key=product.product_key),
    )
    assert resolve_saved_release_finding(claim_id=anchor_id)["status"] == "unresolved"


def _card(event):
    rows = {row["id"]: row for row in release_page()["entries"]}
    return rows[str(event.pk)]


def test_reader_card_is_identical_with_a_machine_provisional_review():
    event = pending_release("parity-card")
    claim = event.sources.get().claims.get()
    before = _card(event)
    assert before["review_state"] == "pending" and before["name"] == "Observed model"

    saved = machine_review(event, claim)
    event.refresh_from_db()
    assert event.current_review_id == saved.pk
    assert _card(event) == before


def test_consecutive_machine_revisions_over_unchanged_evidence_keep_the_card():
    event = pending_release("parity-stable")
    claim = event.sources.get().claims.get()
    cutoff = timezone.now()
    before = _card(event)
    first = machine_review(event, claim, evidence_cutoff_at=cutoff)
    event.refresh_from_db()
    again = machine_review(event, claim, evidence_cutoff_at=cutoff)
    assert again.pk == first.pk, "an unchanged packet must not create a revision"
    assert _card(event) == before
    assert event.reviews.count() == 1


def test_machine_confirmed_review_binds_and_study_review_stays_binding():
    from core.event_dossiers import binding_review

    event = pending_release("parity-confirm")
    claim = event.sources.get().claims.get()
    provisional = machine_review(event, claim)
    event.refresh_from_db()
    assert binding_review(event) is None
    confirmed = machine_review(event, claim, state="confirmed", expected_current_review_id=provisional.pk)
    event.refresh_from_db()
    assert binding_review(event).pk == confirmed.pk


def test_study_review_supersedes_a_machine_review_when_caller_expects_none():
    """The study import and human tools pass expected_current_review_id=None for dossiers they
    believe unreviewed. A machine provisional review is unreviewed in the binding sense."""
    event = pending_release("parity-expect-none")
    claim = event.sources.get().claims.get()
    machine = machine_review(event, claim)
    event.refresh_from_db()
    study = complete_review(
        event.pk, expected_current_review_id=None, display_title="Reviewed",
        review_state="provisional", evidence_cutoff_at=timezone.now(),
        method_version="test-v1", actor="analyst", reason="Study",
        claims=[ClaimDecision(claim.pk, "accepted", "Source")],
        product_release=ProductReleaseInput(observed_name="Reviewed"),
    )
    event.refresh_from_db()
    assert event.current_review_id == study.pk and study.supersedes_id == machine.pk


def test_machine_provisional_review_cannot_supersede_a_binding_review():
    event = pending_release("parity-supersede")
    claim = event.sources.get().claims.get()
    study = complete_review(
        event.pk, expected_current_review_id=None, display_title="Reviewed",
        review_state="provisional", evidence_cutoff_at=timezone.now(),
        method_version="test-v1", actor="analyst", reason="Study",
        claims=[ClaimDecision(claim.pk, "accepted", "Source")],
        product_release=ProductReleaseInput(observed_name="Reviewed"),
    )
    with pytest.raises(ValueError, match="cannot supersede a binding review"):
        machine_review(event, claim, expected_current_review_id=study.pk)
    event.refresh_from_db()
    assert event.current_review_id == study.pk


def test_chart_handoff_does_not_pin_or_show_a_machine_provisional_review():
    """Rows the chart depends on (badge, lock fingerprint) ignore the intake conclusion."""
    from core.product_identity import resolve_saved_release_finding
    from core.release_chart_handoff import resolve_pulse_chart_release

    product, event, anchor_id = _finding_fixture("parity-chart-handoff")
    resolve_saved_release_finding(claim_id=anchor_id)
    event.refresh_from_db()
    assert event.current_review_id is not None and event.current_review.method_version == MACHINE
    first = resolve_pulse_chart_release(event.pk)
    assert first.product_key == product.product_key
    assert first.review_id is None, "a provisional intake conclusion is not a reviewed anchor"

    # A superseding machine revision must not move the chart's lock fingerprint.
    claim = event.sources.get().claims.get(pk=anchor_id)
    machine_review(event, claim, name="Model A (revised)", expected_current_review_id=event.current_review_id)
    event.refresh_from_db()
    again = resolve_pulse_chart_release(event.pk)
    assert again.fingerprint == first.fingerprint and again.review_id is None


def test_release_document_reader_keeps_a_provisional_dossier_pending():
    from core.intelligence_readers import product_release_document

    event = pending_release("parity-reader-status")
    claim = event.sources.get().claims.get()
    assert product_release_document(event.pk)["status"] == "pending"
    machine_review(event, claim)
    document = product_release_document(event.pk)
    assert (document["status"], document["review_id"]) == ("pending", None)
    event.refresh_from_db()
    confirmed = complete_review(
        event.pk, expected_current_review_id=event.current_review_id, display_title="Observed model",
        review_state="confirmed", evidence_cutoff_at=timezone.now(), method_version="study-v1",
        actor="analyst", reason="Study", claims=[ClaimDecision(claim.pk, "accepted", "Source")],
        product_release=ProductReleaseInput(observed_name="Observed model"),
    )
    document = product_release_document(event.pk)
    assert (document["status"], document["review_id"]) == ("reviewed", str(confirmed.pk))


def test_provisional_release_details_do_not_seed_identity_candidates():
    """An immutable provisional detail naming another Product must not create a conflict."""
    from core.product_identity import resolve_saved_release_finding

    product, event, anchor_id = _finding_fixture("parity-detail-pollution")
    other = Product.objects.create(display_name="Model A", brand=product.brand, product_type=product.product_type)
    claim = event.sources.get().claims.get(pk=anchor_id)
    machine_review(event, claim, name="Model A", product_release=ProductReleaseInput(
        observed_name="Model A", product_key=other.product_key,
    ))
    outcome = resolve_saved_release_finding(claim_id=anchor_id)
    assert outcome["status"] == "matched" and outcome["product_key"] == str(product.product_key)


def test_automatic_merge_onto_a_provisionally_reviewed_target_succeeds():
    from core.event_dossiers import create_dossier, identity_key
    from core.product_release_pipeline import merge_dossiers

    target = pending_release("parity-merge-target")
    machine_review(target, target.sources.get().claims.get())
    source = pending_release("parity-merge-source")
    # Automatic reconciliation believes an unbound target is unreviewed.
    merged = merge_dossiers(source.pk, target.pk, actor="test", reason="same release", guard_target_review_id=None)
    assert merged.pk == target.pk
    source.refresh_from_db()
    assert source.merged_into_id == target.pk
