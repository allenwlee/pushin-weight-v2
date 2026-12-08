"""Ordinary intake saves its release conclusion without changing what readers show."""

import pytest

from core.event_dossiers import INTAKE_REVIEW_METHOD, binding_review
from core.models import EventDossier, ProductReleaseDetail
from core.pulse_readers import release_page
from tests.test_machine_review_parity import _finding_fixture

pytestmark = [pytest.mark.requires_postgres, pytest.mark.django_db(transaction=True)]


def test_resolution_records_a_non_binding_intake_conclusion():
    from core.product_identity import resolve_saved_release_finding

    product, event, anchor_id = _finding_fixture("intake-writer")
    assert event.current_review_id is None
    before_cards = release_page()["entries"]

    outcome = resolve_saved_release_finding(claim_id=anchor_id)
    assert outcome["status"] == "matched"
    event = EventDossier.objects.get(pk=event.pk)
    review = event.current_review
    assert review is not None
    assert review.method_version == INTAKE_REVIEW_METHOD
    assert review.review_state == "provisional"
    assert review.actor == "pulse-intake"
    detail = ProductReleaseDetail.objects.get(review=review)
    assert detail.product_id == product.product_key
    assert detail.observed_name == "Model A"
    assert review.claim_decisions.filter(claim_id=anchor_id, disposition="accepted").exists()
    assert binding_review(event) is None
    # Resolution itself may enrich the card (identity, membership); the recorded
    # conclusion must not surface as a review on it.
    assert len(before_cards) == 1
    card = {row["id"]: row for row in release_page()["entries"]}[str(event.pk)]
    assert card["review_state"] == "pending"
    assert card["review_id"] is None
    assert card["product_key"] == str(product.product_key)


def test_issuer_company_follows_the_brand_ownership_chain():
    """Row 22: the detail names the issuing company when the brand has exactly one owner."""
    from core.models import BrandCompany, Company
    from core.product_identity import resolve_saved_release_finding

    product, event, anchor_id = _finding_fixture("intake-issuer")
    company = Company.objects.create(nickname="issuer-co")
    BrandCompany.objects.create(brand=product.brand, company=company)
    resolve_saved_release_finding(claim_id=anchor_id)
    event = EventDossier.objects.get(pk=event.pk)
    detail = ProductReleaseDetail.objects.get(review=event.current_review)
    assert detail.release_issuer_company_id == company.nickname
    assert event.current_review.review_state == "provisional"


def test_no_issuer_when_the_brand_has_no_single_owner():
    from core.models import BrandCompany, Company
    from core.product_identity import resolve_saved_release_finding

    product, event, anchor_id = _finding_fixture("intake-issuer-ambiguous")
    for name in ("owner-a", "owner-b"):
        BrandCompany.objects.create(brand=product.brand, company=Company.objects.create(nickname=name))
    resolve_saved_release_finding(claim_id=anchor_id)
    event = EventDossier.objects.get(pk=event.pk)
    assert ProductReleaseDetail.objects.get(review=event.current_review).release_issuer_company_id is None


def test_plan_tier_folds_into_the_offering_name():
    """Owner rule 2026-12-07: a subscription plan is an `other` offering; its tier is part of its
    name, not a variant. The classifier's literal split stays on the claim."""
    from core.product_identity import resolve_saved_release_finding

    _, event, anchor_id = _finding_fixture("intake-plan", category="other", variant="Go")
    resolve_saved_release_finding(claim_id=anchor_id)
    event = EventDossier.objects.get(pk=event.pk)
    detail = ProductReleaseDetail.objects.get(review=event.current_review)
    assert (detail.observed_name, detail.variant) == ("Model A Go", None)


def test_model_variant_is_kept_separate():
    from core.product_identity import resolve_saved_release_finding

    _, event, anchor_id = _finding_fixture("intake-model-variant", category="model-llm", variant="Preview")
    resolve_saved_release_finding(claim_id=anchor_id)
    event = EventDossier.objects.get(pk=event.pk)
    detail = ProductReleaseDetail.objects.get(review=event.current_review)
    assert (detail.observed_name, detail.variant) == ("Model A", "Preview")


def test_replaying_unchanged_evidence_adds_no_revision():
    from core.product_identity import resolve_saved_release_finding

    _, event, anchor_id = _finding_fixture("intake-replay")
    resolve_saved_release_finding(claim_id=anchor_id)
    first = EventDossier.objects.get(pk=event.pk).current_review_id
    resolve_saved_release_finding(claim_id=anchor_id)
    again = EventDossier.objects.get(pk=event.pk)
    assert again.current_review_id == first
    assert again.reviews.count() == 1


def test_rejected_release_gets_no_intake_conclusion():
    from core.product_identity import resolve_saved_release_finding
    from core.product_release_pipeline import record_intake_decision

    _, event, anchor_id = _finding_fixture("intake-rejected")
    record_intake_decision(event.pk, claim_id=anchor_id, outcome="non_release",
                           actor="fixture", reason="not a release")
    resolve_saved_release_finding(claim_id=anchor_id)
    event = EventDossier.objects.get(pk=event.pk)
    assert event.current_review_id is None
    assert not event.reviews.exists()


def test_merged_anchor_records_the_conclusion_on_the_canonical_dossier():
    """A finding whose dossier was merged cites the copied claim on the canonical dossier."""
    from core.event_dossiers import create_dossier, identity_key
    from core.product_identity import resolve_saved_release_finding
    from core.product_release_pipeline import merge_dossiers

    product, event, anchor_id = _finding_fixture("intake-merged-anchor")
    target = create_dossier(event_kind="product_release", identity_key=identity_key("intake", "merged-target"))
    merge_dossiers(event.pk, target.pk, actor="test", reason="same release")

    outcome = resolve_saved_release_finding(claim_id=anchor_id)
    assert outcome["status"] == "matched" and outcome["dossier_id"] == str(target.pk)
    target = EventDossier.objects.get(pk=target.pk)
    assert target.current_review is not None, "the conclusion must land on the canonical dossier"
    detail = ProductReleaseDetail.objects.get(review=target.current_review)
    assert detail.product_id == product.product_key
    cited = target.current_review.claim_decisions.get(disposition="accepted", claim__scope_key__startswith="pulse-finding-v1:")
    assert str(cited.claim_id) != anchor_id, "the review cites the canonical dossier's copy, not the merged original"
    assert EventDossier.objects.get(pk=event.pk).current_review_id is None


def test_an_unresolved_secondary_finding_keeps_the_resolved_product():
    from core.models import EventDossierClaim
    from core.product_identity import resolve_saved_release_finding
    from core.product_release_reviews import record_intake_conclusion

    product, event, anchor_id = _finding_fixture("intake-no-downgrade")
    resolve_saved_release_finding(claim_id=anchor_id)
    event = EventDossier.objects.get(pk=event.pk)
    first = event.current_review_id
    assert ProductReleaseDetail.objects.get(review_id=first).product_id == product.product_key

    anchor = EventDossierClaim.objects.get(pk=anchor_id)
    written = record_intake_conclusion(
        dossier=event, anchor=anchor, finding={"observed_name": "Model A", "finding_key": "x"}, product=None,
    )
    assert written is None
    event.refresh_from_db()
    assert event.current_review_id == first and event.reviews.count() == 1


def test_identity_conflict_records_an_unresolved_non_binding_state():
    from core.models import EventDossierClaim
    from core.product_release_reviews import record_intake_conclusion

    _, event, anchor_id = _finding_fixture("intake-conflict")
    anchor = EventDossierClaim.objects.get(pk=anchor_id)
    review = record_intake_conclusion(
        dossier=event, anchor=anchor, finding={"observed_name": "Model A"}, product=None, identity_conflict=True,
    )
    assert review is not None and review.review_state == "unresolved"
    assert review.method_version == INTAKE_REVIEW_METHOD
    assert binding_review(EventDossier.objects.get(pk=event.pk)) is None


def test_availability_state_follows_the_findings_own_availability_claim():
    from core.models import EventDossierClaim
    from core.product_identity import resolve_saved_release_finding

    _, event, anchor_id = _finding_fixture("intake-availability")
    resolve_saved_release_finding(claim_id=anchor_id)
    event = EventDossier.objects.get(pk=event.pk)
    detail = ProductReleaseDetail.objects.get(review=event.current_review)
    accepted = event.current_review.claim_decisions.filter(disposition="accepted").values_list("claim_id", flat=True)
    available = EventDossierClaim.objects.filter(pk__in=accepted, claim_kind_reference__code="availability").exists()
    # `review_release` refuses "available" without an accepted availability claim; the
    # writer must therefore cite the finding's availability assertion whenever it sets it.
    assert detail.release_availability_reference.code == ("available" if available else "unknown")
    if not available:
        assert not EventDossierClaim.objects.filter(
            event_dossier_source__event_dossier=event, claim_kind_reference__code="availability",
            scope_key__startswith="pulse-assertion-v1:",
        ).exists()


def test_qualified_product_name_uses_display_name_for_descriptions_and_bare_suffixes():
    from types import SimpleNamespace
    from core.product_release_reviews import qualified_product_name

    anchor = SimpleNamespace(assertion_text="Mistral unveils a new AI model for car crash simulation.")
    assert (
        qualified_product_name(
            {"observed_name": "new AI model for car crash simulation", "brand_id": "mistral", "category": "model-other"},
            anchor,
            product=SimpleNamespace(display_name="Crashtral"),
        )
        == "Crashtral"
    )
    assert (
        qualified_product_name(
            {"observed_name": "M4", "brand_id": "minimax", "category": "model-llm"},
            anchor,
            product=SimpleNamespace(display_name="MiniMax M4"),
        )
        == "MiniMax M4"
    )
    assert (
        qualified_product_name(
            {"observed_name": "Recursive Flint 1.1", "brand_id": None, "category": "model-llm"},
            anchor,
            product=SimpleNamespace(display_name="flint-v1.1"),
        )
        == "Recursive Flint 1.1"
    )


def test_ensure_post_product_edge_writes_branded_and_unattributed_edges():
    from core.models import Brand, EventDossierClaim, PostBrandProduct, Product
    from core.product_release_reviews import ensure_post_product_edge

    Brand.objects.get_or_create(nickname="_unattributed", defaults={"display_name": "Unattributed", "is_sentinel": True})
    _, _, anchor_id = _finding_fixture("intake-pbp-unbranded")
    anchor = EventDossierClaim.objects.get(pk=anchor_id)
    post = anchor.event_dossier_source.post
    unbranded = Product.objects.create(display_name="Unbranded Tool X", brand=None)
    edge = ensure_post_product_edge(
        post=post,
        product=unbranded,
        finding={"observed_name": "Unbranded Tool X", "brand_id": None, "category": "other"},
        anchor=anchor,
    )
    assert edge is not None
    assert edge.brand_id == "_unattributed"
    assert edge.product_id == unbranded.pk
    assert PostBrandProduct.objects.filter(post=post, product=unbranded).count() == 1


def test_anchor_claim_stores_change_statement_and_name_projection():
    from core.models import EventDossierClaim
    from core.pulse_readers import release_page

    _, event, anchor_id = _finding_fixture("intake-claim-content")
    anchor = EventDossierClaim.objects.get(pk=anchor_id)
    key = anchor.scope_key.removeprefix("pulse-finding-v1:")
    name_claim = EventDossierClaim.objects.get(
        event_dossier_source=anchor.event_dossier_source,
        scope_key=f"pulse-name-v1:{key}",
        extraction_version=anchor.extraction_version,
    )
    assert anchor.assertion_text != name_claim.assertion_text
    assert name_claim.assertion_text in anchor.assertion_text
    page = release_page(limit=50)
    entry = next(row for row in page["entries"] if row["id"] == str(event.pk))
    assert entry["name"] == name_claim.assertion_text
