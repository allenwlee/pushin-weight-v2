"""A review written by ordinary Pulse intake binds only once confirmed.

Study-imported and human reviews keep their authority in every state. These
tests pin the shared predicate that every review gate reads, so a machine
provisional review behaves like no review.
"""

from types import SimpleNamespace

import pytest
from django.utils import timezone

from core.event_dossiers import (
    MACHINE_REVIEW_METHOD_VERSIONS,
    ClaimDecision,
    ProductReleaseInput,
    binding_review,
    binding_review_q,
    complete_review,
    review_is_binding,
    unbound_review_q,
)
from core.models import EventDossier
from tests.conftest import requires_postgres
from tests.test_event_dossiers import claim, dossier

MACHINE = next(iter(sorted(MACHINE_REVIEW_METHOD_VERSIONS)))


def _review(method_version, review_state):
    return SimpleNamespace(method_version=method_version, review_state=review_state)


def test_no_review_never_binds():
    assert review_is_binding(None) is False


@pytest.mark.parametrize("state", ["provisional", "unresolved"])
def test_machine_review_does_not_bind_until_confirmed(state):
    assert review_is_binding(_review(MACHINE, state)) is False


@pytest.mark.parametrize("state", ["confirmed", "retired"])
def test_machine_confirmed_or_retired_review_binds(state):
    assert review_is_binding(_review(MACHINE, state)) is True


@pytest.mark.parametrize("state", ["provisional", "unresolved", "confirmed", "retired"])
def test_study_and_human_reviews_bind_in_every_state(state):
    assert review_is_binding(_review("product-release-persistence-v1", state)) is True
    assert review_is_binding(_review("test-v1", state)) is True


def _reviewed_dossier(method_version, review_state):
    event = dossier(f"{method_version}-{review_state}")
    evidence = claim(event, key=f"post-{method_version}-{review_state}")
    complete_review(
        event.pk,
        expected_current_review_id=None,
        display_title="Model",
        review_state=review_state,
        evidence_cutoff_at=timezone.now(),
        method_version=method_version,
        actor="test",
        reason="Test",
        claims=[ClaimDecision(evidence.pk, "accepted", "Source")],
        product_release=ProductReleaseInput(observed_name="Model"),
    )
    return EventDossier.objects.get(pk=event.pk)


@requires_postgres
@pytest.mark.django_db(transaction=True)
def test_binding_review_and_query_helpers_agree():
    unreviewed = dossier("unreviewed")
    machine_provisional = _reviewed_dossier(MACHINE, "provisional")
    machine_confirmed = _reviewed_dossier(MACHINE, "confirmed")
    study_provisional = _reviewed_dossier("test-v1", "provisional")

    assert binding_review(unreviewed) is None
    assert binding_review(machine_provisional) is None
    assert binding_review(machine_confirmed).pk == machine_confirmed.current_review_id
    assert binding_review(study_provisional).pk == study_provisional.current_review_id

    everything = EventDossier.objects.filter(pk__in=[
        unreviewed.pk, machine_provisional.pk, machine_confirmed.pk, study_provisional.pk,
    ])
    bound = set(everything.filter(binding_review_q()).values_list("pk", flat=True))
    unbound = set(everything.filter(unbound_review_q()).values_list("pk", flat=True))
    assert bound == {machine_confirmed.pk, study_provisional.pk}
    assert unbound == {unreviewed.pk, machine_provisional.pk}
    assert bound | unbound == set(everything.values_list("pk", flat=True))


@requires_postgres
@pytest.mark.django_db(transaction=True)
def test_query_helpers_work_under_a_row_lock():
    """Collectors lock dossiers while filtering on the review gate.

    PostgreSQL rejects FOR UPDATE on the nullable side of an outer join, so the
    helpers must compare the review link column instead of joining the review
    (candidate-20 replay: ``recover_cited_article`` failed on every retry).
    """
    from django.db import transaction

    from core.models import EventDossierClaim

    unreviewed = dossier("locked-unreviewed")
    claim(unreviewed, key="post-locked-unreviewed")
    machine_provisional = _reviewed_dossier(MACHINE, "provisional")
    study_provisional = _reviewed_dossier("test-v1", "provisional")
    ids = [unreviewed.pk, machine_provisional.pk, study_provisional.pk]

    with transaction.atomic():
        unbound = EventDossier.objects.select_for_update().filter(pk__in=ids).filter(unbound_review_q())
        assert "JOIN" not in str(unbound.query).upper()
        assert set(unbound.values_list("pk", flat=True)) == {unreviewed.pk, machine_provisional.pk}
        bound = EventDossier.objects.select_for_update().filter(pk__in=ids).filter(binding_review_q())
        assert set(bound.values_list("pk", flat=True)) == {study_provisional.pk}
        claims = EventDossierClaim.objects.select_for_update(of=("self",)).filter(
            event_dossier_source__event_dossier_id__in=ids,
        ).filter(unbound_review_q("event_dossier_source__event_dossier__current_review"))
        assert set(claims.values_list("event_dossier_source__event_dossier_id", flat=True)) == {
            unreviewed.pk, machine_provisional.pk,
        }
