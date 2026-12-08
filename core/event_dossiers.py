"""Transactional dossier intake and completed reviews; no collection or model calls.

Review callers supply the exact claims used. Reading a historical review never
substitutes a live post's text for its preserved claim excerpts.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from core.models import (
    CollectionObservation,
    EventClaimKind,
    EventDossier,
    EventDossierClaim,
    EventDossierReview,
    EventDossierReviewClaim,
    EventDossierSource,
    EventKind,
    PersonBrandAffiliation,
    PersonnelChangeDetail,
    PersonnelChangeType,
    Post,
    ProductReleaseDetail,
    ReleaseAccessChannel,
    ReleaseAvailabilityState,
    ReleaseMaturity,
    TimeZone,
)


class StaleReview(ValueError):
    """The caller's review base or evidence cutoff is no longer current."""


# Reviews that ordinary Pulse intake writes itself, identified by method_version.
# Study-imported and human reviews use other method versions.
INTAKE_REVIEW_METHOD = "pulse-intake-review-v1"
MACHINE_REVIEW_METHOD_VERSIONS = frozenset({INTAKE_REVIEW_METHOD})
# A machine review in one of these states records a conclusion without authority.
NON_BINDING_REVIEW_STATES = frozenset({"provisional", "unresolved"})


def review_is_binding(review) -> bool:
    """Whether a current review changes reader, recovery and identity behavior.

    Study-imported and human reviews bind in every state. A review that ordinary
    intake wrote binds only once confirmed; its provisional or unresolved
    conclusion is stored but behaves like no review at every gate.
    """
    if review is None:
        return False
    return not (
        review.method_version in MACHINE_REVIEW_METHOD_VERSIONS
        and review.review_state in NON_BINDING_REVIEW_STATES
    )


def binding_review(dossier):
    """The dossier's current review when it binds, else None."""
    if not dossier.current_review_id:
        return None
    review = dossier.current_review
    return review if review_is_binding(review) else None


def binding_review_id(dossier):
    """The binding current review's id, or None (lineage keys its wakeups on this)."""
    review = binding_review(dossier)
    return review.pk if review is not None else None


def binding_reviews(dossier):
    """Reviews on this dossier that carry authority, current or superseded."""
    return dossier.reviews.exclude(
        method_version__in=sorted(MACHINE_REVIEW_METHOD_VERSIONS),
        review_state__in=sorted(NON_BINDING_REVIEW_STATES),
    )


def _field(prefix, name):
    return f"{prefix}__{name}" if prefix else name


def _non_binding_review_ids():
    from core.models import EventDossierReview

    return EventDossierReview.objects.filter(
        method_version__in=sorted(MACHINE_REVIEW_METHOD_VERSIONS),
        review_state__in=sorted(NON_BINDING_REVIEW_STATES),
    ).values("pk")


def binding_review_fields_q(prefix="current_review"):
    """Field-level form of ``binding_review_q`` for a review already joined (FilteredRelation,
    or "" on the review itself). It follows the review link, so never combine it with a row lock."""
    from django.db.models import Q

    non_binding = Q(**{
        _field(prefix, "method_version__in"): sorted(MACHINE_REVIEW_METHOD_VERSIONS),
        _field(prefix, "review_state__in"): sorted(NON_BINDING_REVIEW_STATES),
    })
    present = Q(**{f"{prefix}__isnull": False}) if prefix else Q()
    return present & ~non_binding


def binding_review_q(prefix="current_review"):
    """Rows whose current review binds; prefix is the ORM path to the review link.

    Compares the link column against a subquery instead of joining the review, so the
    predicate is safe inside ``select_for_update()`` (PostgreSQL cannot lock the nullable
    side of an outer join).
    """
    from django.db.models import Q

    if not prefix:
        return binding_review_fields_q("")
    return Q(**{f"{prefix}__isnull": False}) & ~Q(**{f"{prefix}__in": _non_binding_review_ids()})


def unbound_review_q(prefix="current_review"):
    """Rows with no binding current review: none, or a machine non-binding one. Join-free."""
    from django.db.models import Q

    return Q(**{f"{prefix}__isnull": True}) | Q(**{f"{prefix}__in": _non_binding_review_ids()})


def binding_review_sql(alias):
    """SQL predicate for a joined event_dossier_reviews row that binds."""
    methods = ", ".join(f"'{m}'" for m in sorted(MACHINE_REVIEW_METHOD_VERSIONS))
    states = ", ".join(f"'{s}'" for s in sorted(NON_BINDING_REVIEW_STATES))
    return f"({alias}.method_version NOT IN ({methods}) OR {alias}.review_state NOT IN ({states}))"


@dataclass(frozen=True)
class ClaimDecision:
    claim_id: UUID
    disposition: str
    reason: str


@dataclass(frozen=True, kw_only=True)
class ProductReleaseInput:
    observed_name: str
    native_identifier: str | None = None
    product_key: UUID | None = None
    version_label: str | None = None
    variant: str | None = None
    release_channel: str = "unknown"
    availability_state: str = "unknown"
    disclosure_state: str = "unknown"
    release_issuer_company_id: str | None = None


@dataclass(frozen=True, kw_only=True)
class PersonnelChangeInput:
    observed_person_name: str
    change_kind: str
    person_id: UUID | None = None
    from_affiliation_id: int | None = None
    to_affiliation_id: int | None = None
    from_organization_name: str | None = None
    to_organization_name: str | None = None
    from_title: str | None = None
    to_title: str | None = None


def _encode(value):
    if isinstance(value, datetime):
        _aware(value)
        return value.astimezone(UTC).isoformat()
    if isinstance(value, (date, UUID, Decimal)):
        return str(value)
    raise TypeError(f"Unsupported dossier input: {type(value).__name__}")


def _digest(value):
    return hashlib.sha256(
        json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            default=_encode,
            allow_nan=False,
        ).encode()
    ).hexdigest()


def identity_key(namespace: str, native_identity: str) -> str:
    if not namespace.strip() or not native_identity.strip():
        raise ValueError("Namespace and atomic native identity are required")
    return _digest(["event-dossier-key-v1", namespace, native_identity])


def _aware(value):
    if not isinstance(value, datetime) or timezone.is_naive(value):
        raise ValueError("Dossier timestamps must be timezone-aware")


def _validate(row, *, validate_constraints=True):
    try:
        row.full_clean(validate_constraints=validate_constraints)
    except ValidationError as error:
        raise ValueError(str(error)) from error
    return row


def _insert(row):
    _validate(row)
    row.save(force_insert=True)
    return row


@transaction.atomic
def create_dossier(*, event_kind: str, identity_key: str, first_seen_at=None) -> EventDossier:
    now = timezone.now()
    first_seen_at = first_seen_at or now
    _aware(first_seen_at)
    try:
        kind = EventKind.objects.get(code=event_kind)
    except EventKind.DoesNotExist as error:
        raise ValueError("Unknown event kind") from error
    row, created = EventDossier.objects.get_or_create(
        identity_key=identity_key,
        defaults={
            "event_kind_reference": kind,
            "first_seen_at": first_seen_at,
            "last_seen_at": first_seen_at,
        },
    )
    if row.event_kind_reference_id != kind.pk:
        raise ValueError("Dossier identity already belongs to another event kind")
    if created:
        _validate(row)
    return row


@transaction.atomic
def attach_source(
    dossier_id, *, post_id=None, observation_id=None
) -> EventDossierSource:
    if (post_id is None) == (observation_id is None):
        raise ValueError("Supply exactly one Post or CollectionObservation")
    event = EventDossier.objects.select_for_update().get(pk=dossier_id)
    if event.merged_into_id:
        raise ValueError("Attach sources to the canonical dossier")
    if observation_id is not None:
        observation = CollectionObservation.objects.get(pk=observation_id)
        if observation.post_id is not None:
            post_id, observation_id = observation.post_id, None
    if post_id is not None:
        Post.objects.get(pk=post_id)
    row, created = EventDossierSource.objects.get_or_create(
        event_dossier=event,
        post_id=post_id,
        collection_observation_id=observation_id,
    )
    if created:
        EventDossier.objects.filter(pk=event.pk).update(last_seen_at=timezone.now())
    return row


@transaction.atomic
def add_claim(
    source_id,
    *,
    claim_kind: str,
    scope_key: str,
    assertion_text: str,
    source_excerpt: str,
    extraction_version: str,
    source_locator: str | None = None,
    event_timezone: str | None = None,
    access_channel: str | None = None,
    effective_precision: str = "unknown",
    effective_at: datetime | None = None,
    effective_date: date | None = None,
    effective_year: int | None = None,
    effective_month: int | None = None,
    not_before: datetime | None = None,
    not_after: datetime | None = None,
    reported_brand_id: str | None = None,
    reported_candidate_id: int | None = None,
    reported_product_id: int | None = None,
    reported_relationship_type_id: int | None = None,
    related_offering_name: str | None = None,
    source_archive_id=None,
    release_maturity_id=None,
) -> EventDossierClaim:
    source = EventDossierSource.objects.get(pk=source_id)
    try:
        kind = EventClaimKind.objects.get(code=claim_kind)
    except EventClaimKind.DoesNotExist as error:
        raise ValueError("Unknown dossier claim kind") from error
    if event_timezone:
        try:
            ZoneInfo(event_timezone)
        except (ValueError, ZoneInfoNotFoundError) as error:
            raise ValueError("Unknown event timezone") from error
        timezone_reference = TimeZone.objects.filter(pk=event_timezone).first()
        if timezone_reference is None:
            raise ValueError("Unregistered event timezone")
    else:
        timezone_reference = None
    if access_channel is not None:
        channel_reference = ReleaseAccessChannel.objects.filter(
            code=access_channel
        ).first()
        if channel_reference is None:
            raise ValueError("Unknown release access channel")
    else:
        channel_reference = None
    for value in (effective_at, not_before, not_after):
        if value is not None:
            _aware(value)
    values = {
        "event_dossier_source_id": source.pk,
        "claim_kind": claim_kind,
        "scope_key": scope_key,
        "assertion_text": assertion_text,
        "source_excerpt": source_excerpt,
        "extraction_version": extraction_version,
        "source_locator": source_locator,
        "event_timezone": event_timezone,
        "effective_precision": effective_precision,
        "effective_at": effective_at,
        "effective_date": effective_date,
        "effective_year": effective_year,
        "effective_month": effective_month,
        "not_before": not_before,
        "not_after": not_after,
        "source_hash": hashlib.sha256(source_excerpt.encode()).hexdigest(),
    }
    if access_channel is not None:
        values["access_channel"] = access_channel
    if reported_brand_id is not None and reported_candidate_id is not None:
        raise ValueError("A claim cannot report two owners")
    # Omit absent optional references to preserve established claim hashes.
    if reported_brand_id is not None:
        values["reported_brand_id"] = reported_brand_id
    if reported_candidate_id is not None:
        values["reported_brand_discovery_candidate_id"] = reported_candidate_id
    if reported_product_id is not None:
        if type(reported_product_id) is not int or reported_product_id <= 0:
            raise ValueError("Reported Product must use a positive Product ID")
        values["reported_product_id"] = reported_product_id
    if (reported_relationship_type_id is None) != (related_offering_name is None):
        raise ValueError("A reported relationship needs both a type and a related offering")
    if reported_relationship_type_id is not None:
        if not isinstance(related_offering_name, str) or not related_offering_name.strip():
            raise ValueError("A reported relationship needs the source's related offering name")
        values["reported_relationship_type_id"] = reported_relationship_type_id
        values["related_offering_name"] = related_offering_name
    if source_archive_id is not None:
        values["source_archive_id"] = source_archive_id
    if release_maturity_id is not None:
        values["release_maturity_reference_id"] = release_maturity_id
    claim_hash = _digest(["event-dossier-claim-v1", values])
    # Serialize claims for this dossier as well as its source attachments/reviews.
    event = EventDossier.objects.select_for_update().get(pk=source.event_dossier_id)
    if event.merged_into_id:
        raise ValueError("Add claims to the canonical dossier")
    existing = EventDossierClaim.objects.filter(claim_hash=claim_hash).first()
    if existing:
        return existing
    values.pop("claim_kind")
    values.pop("event_timezone")
    values.pop("access_channel", None)
    row = EventDossierClaim(
        claim_hash=claim_hash, claim_kind_reference=kind,
        event_timezone_reference=timezone_reference,
        release_access_channel_reference=channel_reference,
        **values,
    )
    # PostgreSQL enforces the same check constraints at INSERT. Avoid issuing
    # one SELECT per constraint for every claim in a multi-finding packet.
    _validate(row, validate_constraints=False)
    try:
        with transaction.atomic():
            row.save(force_insert=True)
    except IntegrityError as error:
        if getattr(error.__cause__, "sqlstate", None) != "23514":
            raise
        raise ValueError("Invalid dossier claim") from error
    return row


@transaction.atomic
def complete_review(
    dossier_id,
    *,
    expected_current_review_id,
    display_title: str,
    review_state: str,
    evidence_cutoff_at: datetime,
    method_version: str,
    actor: str,
    reason: str,
    claims: list[ClaimDecision],
    product_release: ProductReleaseInput | None = None,
    personnel_change: PersonnelChangeInput | None = None,
    significance_score: Decimal | None = None,
    ranking_method: str = "",
    run_id: int | None = None,
    reviewed_at: datetime | None = None,
) -> EventDossierReview:
    _aware(evidence_cutoff_at)
    if reviewed_at is not None:
        _aware(reviewed_at)
    event = EventDossier.objects.select_for_update().get(pk=dossier_id)
    if event.merged_into_id:
        raise ValueError("Review the canonical dossier")
    if not claims or any(not isinstance(c, ClaimDecision) for c in claims):
        raise ValueError("A completed review needs explicit claim decisions")
    if len({str(c.claim_id) for c in claims}) != len(claims):
        raise ValueError("A claim may occur only once in a review")
    if (significance_score is None) != (not ranking_method):
        raise ValueError("A ranking score requires its ranking method")
    kind = event.event_kind_reference.code
    if kind == "product_release":
        if (
            not isinstance(product_release, ProductReleaseInput)
            or personnel_change is not None
        ):
            raise ValueError("Product release kind requires only product release details")
    elif kind == "personnel_change":
        if (
            not isinstance(personnel_change, PersonnelChangeInput)
            or product_release is not None
        ):
            raise ValueError("Personnel kind requires only personnel details")
    elif kind == "human_interest":
        if product_release is not None or personnel_change is not None:
            raise ValueError("Human-interest reviews use claims without typed details")
    else:
        raise ValueError(f"Unsupported dossier review kind: {kind}")
    decisions = sorted((asdict(c) for c in claims), key=lambda c: str(c["claim_id"]))
    decision = {
        "display_title": display_title,
        "review_state": review_state,
        "evidence_cutoff_at": evidence_cutoff_at,
        "method_version": method_version,
        "actor": actor,
        "reason": reason,
        "significance_score": significance_score,
        "ranking_method": ranking_method,
        "run_id": run_id,
    }
    digest = _digest(
        [
            "event-dossier-review-v1",
            decision,
            decisions,
            asdict(product_release) if product_release else None,
            asdict(personnel_change) if personnel_change else None,
            reviewed_at,
        ]
    )
    existing = event.reviews.filter(input_hash=digest).first()
    if existing:
        return existing
    if product_release is not None:
        from core.product_identity_locks import lock_product_evidence_names

        names = [product_release.observed_name]
        if event.current_review_id:
            previous_name = ProductReleaseDetail.objects.filter(review_id=event.current_review_id).values_list("observed_name", flat=True).first()
            if previous_name is not None:
                names.append(previous_name)
        lock_product_evidence_names(names)
    expected = (
        UUID(str(expected_current_review_id))
        if expected_current_review_id is not None
        else None
    )
    previous = event.current_review if event.current_review_id else None
    if expected is None and previous is not None and not review_is_binding(previous):
        # The caller believes the dossier is unreviewed. In the binding sense it is: a machine
        # provisional review behaves like no review at every gate, so it is superseded here.
        pass
    elif event.current_review_id != expected:
        raise StaleReview("The current dossier review changed; reassess this evidence")
    if previous and review_is_binding(previous) and not review_is_binding(
        EventDossierReview(method_version=method_version, review_state=review_state)
    ):
        raise ValueError("A machine review without authority cannot supersede a binding review")
    if previous and evidence_cutoff_at < previous.evidence_cutoff_at:
        raise StaleReview("An older evidence cutoff cannot replace the current review")
    evidence = list(
        EventDossierClaim.objects.select_related("event_dossier_source").filter(
            pk__in=[c.claim_id for c in claims]
        )
    )
    if len(evidence) != len(claims) or any(
        c.event_dossier_source.event_dossier_id != event.pk for c in evidence
    ):
        raise ValueError("Every claim must belong to this dossier")
    if any(
        c.recorded_at > evidence_cutoff_at
        or c.event_dossier_source.linked_at > evidence_cutoff_at
        for c in evidence
    ):
        raise ValueError("Review evidence was captured after its cutoff")
    now = timezone.now()
    saved = _insert(
        EventDossierReview(
            event_dossier=event,
            revision=previous.revision + 1 if previous else 1,
            supersedes=previous,
            input_hash=digest,
            reviewed_at=reviewed_at or now,
            recorded_at=now,
            **decision,
        )
    )
    for item in claims:
        _insert(
            EventDossierReviewClaim(
                review=saved,
                claim_id=item.claim_id,
                disposition=item.disposition,
                reason=item.reason,
            )
        )
    if product_release:
        detail = asdict(product_release)
        detail["product_id"] = detail.pop("product_key")
        detail["release_maturity_reference"] = ReleaseMaturity.objects.get(
            code=detail.pop("release_channel")
        )
        detail["release_availability_reference"] = ReleaseAvailabilityState.objects.get(
            code=detail.pop("availability_state")
        )
        _insert(ProductReleaseDetail(review=saved, **detail))
    elif personnel_change is not None:
        detail = asdict(personnel_change)
        detail["change_type_reference"] = PersonnelChangeType.objects.get(
            code=detail.pop("change_kind")
        )
        roles = PersonBrandAffiliation.objects.filter(
            pk__in=[detail["from_affiliation_id"], detail["to_affiliation_id"]]
        )
        if any(role.person_id != detail["person_id"] for role in roles):
            raise ValueError("Personnel affiliations must belong to the same person")
        _insert(PersonnelChangeDetail(review=saved, **detail))
    EventDossier.objects.filter(pk=event.pk).update(current_review=saved)
    from core.smart_connector import review_evidence_changed

    review_evidence_changed(event, previous, saved)
    if product_release and product_release.product_key and review_state == "confirmed":
        from core.product_identity import _resolved_anchor_product
        from core.product_release_dossiers import _read_pulse_packet
        from core.product_release_lineage_recovery import (
            WAKEUP_BUDGETS,
            register_lineage_wakeup,
        )

        event.current_review = saved
        accepted_ids = {str(item.claim_id) for item in claims if item.disposition == "accepted"}
        for candidate in sorted(evidence, key=lambda item: str(item.pk)):
            if str(candidate.pk) not in accepted_ids:
                continue
            if candidate.scope_key.startswith("pulse-finding-v1:"):
                packet = _read_pulse_packet(candidate)
                if not _resolved_anchor_product(candidate, event, packet=packet):
                    continue
            # Lineage keys its wakeup on the binding review; a machine review is "unreviewed".
            register_lineage_wakeup(parent_claim_id=candidate.pk,
                                    cause_review_id=saved.pk if review_is_binding(saved) else None,
                                    budgets=WAKEUP_BUDGETS, only_if_dependents=True)
            break
    return saved


def _columns(row):
    if row is None:
        return None
    return {
        field.column: (
            _encode(value) if isinstance(value, (date, UUID, Decimal)) else value
        )
        for field in row._meta.concrete_fields
        for value in [getattr(row, field.attname)]
    }


def _release_columns(row):
    if row is None:
        return None
    result = _columns(row)
    for column, name, reference in (
        ("release_maturity_id", "release_channel", "release_maturity_reference"),
        ("availability_state_id", "availability_state", "release_availability_reference"),
    ):
        result.pop(column)
        result[name] = getattr(row, reference).code
    return result


def _personnel_columns(row):
    if row is None:
        return None
    result = _columns(row)
    result.pop("change_kind_id")
    result["change_kind"] = row.change_type_reference.code
    return result


def _claim_columns(row):
    result = _columns(row)
    result.pop("source_archive_id", None)
    result.pop("claim_kind_id")
    result["claim_kind"] = row.claim_kind_reference.code
    result.pop("event_timezone_id")
    result["event_timezone"] = (
        row.event_timezone_reference.code if row.event_timezone_reference_id else None
    )
    result.pop("access_channel_id")
    result["access_channel"] = (
        row.release_access_channel_reference.code
        if row.release_access_channel_reference_id else None
    )
    result.pop("release_maturity_id")
    result["release_maturity"] = (
        row.release_maturity_reference.code
        if row.release_maturity_reference_id else None
    )
    return result


def read_current_evidence(dossier_id) -> dict:
    """Read pending or newer saved claims without inventing a completed review."""
    event = EventDossier.objects.select_related("event_kind_reference").get(pk=dossier_id)
    dossier = _columns(event)
    dossier.pop("event_kind_id")
    dossier["event_kind"] = event.event_kind_reference.code
    claims = list(
        EventDossierClaim.objects.filter(event_dossier_source__event_dossier=event)
        .select_related(
            "claim_kind_reference", "event_timezone_reference",
            "release_access_channel_reference", "release_maturity_reference",
        ).order_by("recorded_at", "id")
    )
    sources = list(event.sources.order_by("id"))
    bound = binding_review(event)
    return {
        "dossier": dossier,
        # The raw pointer stays visible for operators; readers that mean "has this
        # dossier been reviewed" use the binding review (a machine provisional
        # intake conclusion is not a completed review).
        "current_review_id": str(event.current_review_id) if event.current_review_id else None,
        "binding_review_id": str(bound.pk) if bound is not None else None,
        "claims": [_claim_columns(claim) for claim in claims],
        "sources": [_columns(source) for source in sources],
    }


def read_dossier(dossier_id, *, review_id=None) -> dict:
    """Read the selected or named completed review with its frozen used claims.

    Announcement, repository, download and other milestone kinds remain separate
    claims. No release timestamp, normalized measurement or projection is inferred.
    """
    event = EventDossier.objects.get(pk=dossier_id)
    dossier = _columns(event)
    dossier.pop("event_kind_id")
    dossier["event_kind"] = event.event_kind_reference.code
    selected_id = review_id if review_id is not None else event.current_review_id
    if selected_id is None:
        return {
            "dossier": dossier,
            "review": None,
            "claims": [],
            "sources": [],
            "product_release": None,
            "personnel_change": None,
        }
    saved = event.reviews.get(pk=selected_id)
    decisions = saved.claim_decisions.select_related(
        "claim__event_dossier_source", "claim__claim_kind_reference",
        "claim__event_timezone_reference", "claim__release_access_channel_reference",
        "claim__release_maturity_reference",
    ).order_by("claim_id")
    claims, sources = [], {}
    for decision in decisions:
        source = decision.claim.event_dossier_source
        claims.append(
            {
                **_claim_columns(decision.claim),
                "disposition": decision.disposition,
                "disposition_reason": decision.reason,
            }
        )
        sources[source.pk] = _columns(source)
    return {
        "dossier": dossier,
        "review": _columns(saved),
        "claims": claims,
        "sources": [sources[key] for key in sorted(sources)],
        "product_release": _release_columns(getattr(saved, "product_release", None)),
        "personnel_change": _personnel_columns(getattr(saved, "personnel_change", None)),
    }
