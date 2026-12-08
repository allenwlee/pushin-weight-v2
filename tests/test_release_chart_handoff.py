from datetime import date, timedelta
from uuid import uuid4

import pytest

from core.event_dossiers import ClaimDecision, ProductReleaseInput
from core.models import Brand, Product
from core.release_chart_handoff import resolve_release
from tests.test_event_dossiers import claim, dossier, review
from tests.test_geolocation_access import (
    serving_login,  # noqa: F401 -- production-style PostgreSQL role
)

pytestmark = [pytest.mark.requires_postgres, pytest.mark.django_db]


def confirmed(*days, product=None):
    if product is None:
        brand = Brand.objects.create(nickname="chart-fixture")
        product = Product.objects.create(brand=brand, display_name="River")
    event = dossier("release-chart")
    evidence = [
        claim(event, key=f"river-{n}", effective_precision="day", effective_date=day)
        for n, day in enumerate(days)
    ]
    detail = ProductReleaseInput(
        observed_name="River",
        product_key=product.product_key,
        disclosure_state="announced",
        availability_state="available",
    )
    saved = review(
        event,
        evidence[0],
        review_state="confirmed",
        product_release=detail,
        claims=[
            ClaimDecision(row.pk, "accepted", "producer announcement")
            for row in evidence
        ],
    )
    return product, event, saved, evidence


def test_confirmed_release_resolves_and_pins_evidence():
    day = date(2026, 8, 14)
    product, event, saved, evidence = confirmed(day)
    first = resolve_release(str(event.pk))
    assert (
        first.product_key,
        first.date,
        first.source,
        first.dossier_id,
        first.review_id,
        first.claim_id,
    ) == (
        product.product_key,
        day,
        "dossier-reviewed",
        event.pk,
        saved.pk,
        evidence[0].pk,
    )
    assert first == resolve_release(event.pk)
    assert first.brand_id == product.brand_id
    with pytest.raises(ValueError):
        resolve_release(event.pk, cutoff=saved.recorded_at - timedelta(seconds=1))


def test_conflicting_accepted_dates_stay_pending():
    _, event, _, _ = confirmed(date(2026, 8, 14), date(2026, 8, 15))
    with pytest.raises(ValueError, match="conflict"):
        resolve_release(event.pk)


def test_unreviewed_context_does_not_displace_accepted_milestone_on_card():
    from core.event_dossiers import add_claim
    from core.pulse_readers import release_page

    day = date(2026, 8, 14)
    _, event, _, accepted = confirmed(day)
    for i in range(256):
        add_claim(accepted[0].event_dossier_source_id, claim_kind="release_context", scope_key=f"background-{i}",
                  assertion_text="Background context", source_excerpt="Background context", extraction_version="test-v1")
    assert release_page()["entries"][0]["timeline_date"] == resolve_release(event.pk).date == day


def test_older_identity_cannot_override_superseding_review():
    _, event, old, evidence = confirmed(date(2026, 8, 14))
    review(
        event, evidence[0], expected_current_review_id=old.pk, review_state="unresolved"
    )
    with pytest.raises(ValueError):
        resolve_release(event.pk)


def test_unqualified_and_unknown_release_stay_pending():
    with pytest.raises(ValueError):
        resolve_release(dossier("pending-chart-release").pk)
    with pytest.raises(ValueError):
        resolve_release(uuid4())


def test_old_release_link_uses_the_canonical_review_after_merge():
    from core.product_release_pipeline import merge_dossiers

    _, destination, _, evidence = confirmed(date(2026, 8, 14))
    old = dossier("river-duplicate")
    claim(old, key="duplicate-source")
    merge_dossiers(old.pk, destination.pk, actor="fixture", reason="same named release")
    result = resolve_release(old.pk)
    assert result == resolve_release(destination.pk)
    assert result.claim_id == evidence[0].pk


def test_current_negative_intake_takes_precedence_and_confirmed_correction_can_restore():
    from core.product_release_pipeline import record_intake_decision
    from core.pulse_readers import release_page
    from monitor.pulse_views import _card

    product, event, first, evidence = confirmed(date(2026, 8, 14))
    record_intake_decision(
        event.pk,
        claim_id=evidence[0].pk,
        outcome="non_release",
        actor="fixture",
        reason="new conflicting evidence",
    )
    with pytest.raises(ValueError, match="inactive"):
        resolve_release(event.pk)
    assert not _card(release_page()["entries"][0])["can_open_chart"]
    fixed = review(
        event,
        evidence[0],
        expected_current_review_id=first.pk,
        review_state="confirmed",
        product_release=ProductReleaseInput(
            observed_name=product.display_name,
            product_key=product.product_key,
            disclosure_state="announced",
        ),
    )
    assert resolve_release(event.pk).review_id == fixed.pk
    assert _card(release_page()["entries"][0])["can_open_chart"]



@pytest.mark.parametrize("same_post", [False, True])
def test_review_accepts_both_launch_and_later_access_update_without_moving_launch(same_post):
    from core.models import EventDossier, EventDossierClaim, Post
    from core.product_release_dossiers import persist_classified_release_findings
    from core.product_release_pipeline import merge_dossiers
    from core.pulse_readers import release_page
    from tests.test_pulse_finding_persistence import finding

    brand = Brand.objects.create(nickname="mixed-reviewed")
    product = Product.objects.create(brand=brand, display_name="River Alpha")
    post = Post.objects.create(tweet_id="mixed-review", text="River Alpha launched Nov 12. API access launched Nov 18.")
    events = []
    for idx, (subtype, day) in enumerate([("new_release", 12), ("availability_update", 18)]):
        source = post if same_post or idx == 0 else Post.objects.create(tweet_id="mixed-review-api", text=post.text)
        item = finding(name=product.display_name, key=str(idx + 1) * 64)
        item.update(brand_id=brand.pk, novelty=subtype)
        item["assertions"][0].update(claim_kind="announcement", effective_precision="day", effective_date=f"2026-11-{day}",
                                     source_excerpt=source.text, assertion_text=source.text)
        events.append(persist_classified_release_findings(
            source={"kind": "post", "id": source.pk}, revision_id="b" * 64,
            content_fingerprint="c" * 64, extraction_version="test", findings=[item]
        )["findings"][0]["dossier_id"])

    merge_dossiers(events[1], events[0], actor="test reviewer", reason="same product and edition")
    event = EventDossier.objects.get(pk=events[0])
    evidence = EventDossierClaim.objects.filter(event_dossier_source__event_dossier=event)
    decisions = [
        ClaimDecision(claim.pk, "accepted", "Confirmed source claim")
        for claim in evidence if claim.scope_key.startswith(("pulse-finding-v1:", "pulse-assertion-v1:"))
    ]
    review(event, evidence.first(), review_state="confirmed", product_release=ProductReleaseInput(
        observed_name=product.display_name, product_key=product.product_key, disclosure_state="announced"
    ), claims=decisions)
    assert resolve_release(event.pk).date == date(2026, 11, 12)
    assert release_page()["entries"][0]["timeline_date"] == date(2026, 11, 12)


def _kimi_source(post_id, product, *, version=None, variant=None, update=False, subtype="new_release", second_announcement=False):
    from core.models import Post, PostBrandProduct
    from core.product_identity import resolve_saved_release_finding
    from core.product_release_dossiers import persist_classified_release_findings
    from tests.test_pulse_finding_persistence import finding

    source_text = f"We released {product.display_name}"
    if update:
        source_text = (f"We released {product.display_name} on Nov 4." if second_announcement else
                       f"Moonshot shipped {product.display_name}'s weights on Nov 4, as promised")
    post = Post.objects.create(tweet_id=post_id, text=source_text)
    PostBrandProduct.objects.create(
        post=post, brand=product.brand, product=product, observed_name=product.display_name,
        source_evidence={"source": "reviewed"}, verification_policy_version="test",
    )
    item = finding(name=product.display_name, key=("2" if update else "1") * 64)
    item.update(brand_id=product.brand_id, version=version, variant=variant, novelty=subtype)
    item["assertions"][0].update(
        claim_kind="availability" if update and not second_announcement else "announcement", effective_precision="day",
        effective_date="2026-11-04" if update else "2026-10-23",
        assertion_text=post.text, source_excerpt=post.text,
    )
    anchor = persist_classified_release_findings(
        source={"kind": "post", "id": post.pk}, revision_id="b" * 64, content_fingerprint="c" * 64,
        extraction_version="test", findings=[item],
    )["findings"][0]
    assert resolve_saved_release_finding(claim_id=anchor["anchor_claim_id"])["product_key"] == str(product.product_key)
    return anchor["dossier_id"]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("subtype", ["new_release", "availability_update"])
def test_kimi_named_version_keeps_original_chart_milestone_with_public_projections(request, subtype):
    from unittest.mock import patch

    from django.db import connections
    from django.utils import timezone

    from core.product_release_pipeline import merge_dossiers
    from core.release_chart_handoff import resolve_catalog_release, selected_p2_product

    product = Product.objects.create(brand=Brand.objects.create(nickname="kimi"), display_name="Kimi K3.1 Pro")
    launch = _kimi_source("2113680701770068067", product)
    before_update = timezone.now()
    first = resolve_release(launch, cutoff=before_update)
    weights = _kimi_source("2119405957600116873", product, version="K3.1 Pro", update=True, subtype=subtype)
    merge_dossiers(weights, launch, actor="test", reason="Same product, later weights availability")

    serving, *_ = request.getfixturevalue("serving_login")
    assert not serving.execute(
        "SELECT has_column_privilege(current_user, 'collection_evidence_archives', 'body', 'SELECT')"
    ).fetchone()[0]
    with patch.object(connections["default"], "connection", serving):
        current = resolve_release(launch)
        assert current.product_key == first.product_key == product.product_key
        assert current.date == first.date == date(2026, 10, 23)
        assert current.claim_id == first.claim_id
        assert resolve_release(launch, cutoff=before_update) == first
        assert resolve_catalog_release(launch).product_key == selected_p2_product(launch).product_key == product.product_key


@pytest.mark.parametrize(("original_version", "version", "variant"), [
    ("K3.1", "K3.1 Pro", None),
    (None, None, "Pro"),
])
def test_kimi_explicit_version_or_variant_conflict_stays_pending(original_version, version, variant):
    from core.product_release_pipeline import merge_dossiers

    product = Product.objects.create(brand=Brand.objects.create(nickname="kimi"), display_name="Kimi K3.1 Pro")
    launch = _kimi_source("2113680701770068067", product, version=original_version)
    update = _kimi_source("2119405957600116873", product, version=version, variant=variant, update=True)
    merge_dossiers(update, launch, actor="test", reason="Deliberately conflicting identity evidence")
    with pytest.raises(ValueError, match="unique qualified P2"):
        resolve_release(launch)


def test_kimi_compatible_member_hashes_do_not_clear_conflicting_announcement_dates():
    from core.product_release_pipeline import merge_dossiers

    product = Product.objects.create(brand=Brand.objects.create(nickname="kimi"), display_name="Kimi K3.1 Pro")
    launch = _kimi_source("2113680701770068067", product)
    update = _kimi_source("2119405957600116873", product, version="K3.1 Pro", update=True, second_announcement=True)
    merge_dossiers(update, launch, actor="test", reason="Same product with conflicting announcements")
    with pytest.raises(ValueError, match="conflicting dates"):
        resolve_release(launch)


@pytest.mark.parametrize("claim_prefix,disposition", [
    ("pulse-finding-v1:", "rejected"),
    ("pulse-assertion-v1:", "uncertain"),
])
def test_reviewed_release_uses_unadjudicated_updates_but_excludes_declined_activity(claim_prefix, disposition):
    from core.models import EventDossierClaim
    from core.product_release_pipeline import merge_dossiers
    from core.release_chart_handoff import resolve_pulse_chart_release

    launch_day = date(2026, 10, 23)
    product, original, current_review, [launch] = confirmed(launch_day)
    declined_source = _kimi_source("declined-update", product, update=True, subtype="availability_update")
    merge_dossiers(declined_source, original.pk, actor="test reviewer", reason="same product")
    declined = EventDossierClaim.objects.get(
        event_dossier_source__event_dossier=original,
        event_dossier_source__post__tweet_id="declined-update",
        scope_key__startswith=claim_prefix,
    )
    review(original, launch, expected_current_review_id=current_review.pk, review_state="confirmed",
           claims=[ClaimDecision(launch.pk, "accepted", "Original announcement"),
                   ClaimDecision(declined.pk, disposition, "Unverified availability")],
           product_release=ProductReleaseInput(
               observed_name=product.display_name, product_key=product.product_key, disclosure_state="announced",
           ))

    before = resolve_pulse_chart_release(original.pk)
    assert before.product_key == product.product_key
    assert before.date == launch_day
    assert before.update_date is None
    assert before.intake_claim_id == launch.pk

    supported = _kimi_source("supported-update", product, update=True, subtype="availability_update")
    merge_dossiers(supported, original.pk, actor="test reviewer", reason="same product")
    after = resolve_pulse_chart_release(original.pk)
    assert after.date == launch_day
    assert after.update_date == date(2026, 11, 4)
    assert after.intake_at > before.intake_at
    assert EventDossierClaim.objects.get(pk=after.intake_claim_id).event_dossier_source.post.tweet_id == "supported-update"
