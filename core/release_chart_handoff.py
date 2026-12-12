"""Read the canonical release evidence shared by the collector and public chart."""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime
from uuid import UUID

from django.core.exceptions import ValidationError
from django.db import connection
from django.db.models import OuterRef, Q, Subquery
from django.utils import timezone

from core.event_dossiers import binding_review
from core.measurement_taxonomy import digest
from core.models import (
    EventDossier,
    EventDossierClaim,
    EventDossierReviewClaim,
    Post,
    ProductReleaseDetail,
)
from core.product_release_dossiers import _read_pulse_packet
from core.product_release_pipeline import canonical_dossier
from core.publisher_accounts import claim_brand_matches_product


@dataclass(frozen=True)
class CatalogRelease:
    dossier_id: UUID
    product_key: UUID
    brand_id: str
    fingerprint: str


@dataclass(frozen=True)
class QualifiedRelease:
    dossier_id: UUID
    product_key: UUID
    brand_id: str | None
    date: date | None
    precision: str
    effective_at: datetime | None
    source: str
    claim_id: UUID
    review_id: UUID | None
    issuer_company_id: str | None
    fingerprint: str
    milestone_kind: str | None
    update_date: date | None = None
    intake_at: datetime | None = None
    intake_claim_id: UUID | None = None


_DATE_KINDS = ("source_stated_release", "announcement", "release_report")
_PULSE_ACTIVITY_PREFIXES = (
    "pulse-finding-v1:", "pulse-novelty-v1:", "pulse-event-member-v1:", "pulse-self-identity-v1:",
    "pulse-assertion-v1:", "pulse-weights-update-v1:", "pulse-category-v1:", "pulse-name-v1:",
)


class ReleaseDayUnavailable(ValueError):
    """Exact Product evidence is present while the release day is unresolved."""


def _bounded(rows, limit=256):
    result = list(rows[: limit + 1])
    if len(result) > limit:
        raise ValueError("Release evidence exceeds the bounded selection")
    return result


def _day(claim):
    if claim.effective_precision == "day":
        return claim.effective_date
    if claim.effective_precision == "datetime" and claim.effective_at:
        return claim.effective_at.astimezone(UTC).date()
    return None


def _dated_claim(rows, cutoff):
    # A publisher can announce on a different day from the stated release.
    # Within the same milestone, conflicting dates require resolution.
    for kind in _DATE_KINDS:
        relevant = [r for r in rows if r.claim_kind_reference.code == kind and _day(r)]
        if not relevant:
            continue
        instants = {r.effective_at for r in relevant if r.effective_at is not None}
        if len({_day(r) for r in relevant}) != 1 or len(instants) > 1:
            raise ReleaseDayUnavailable("Release evidence has conflicting dates")
        chosen = min(
            relevant, key=lambda r: (r.effective_at is None, r.recorded_at, str(r.pk))
        )
        if _day(chosen) > cutoff.astimezone(UTC).date() or (
            chosen.effective_at and chosen.effective_at > cutoff
        ):
            raise ReleaseDayUnavailable("Release milestone is after the requested cutoff")
        return chosen
    raise ReleaseDayUnavailable("Release has no qualified day or instant")


def _finding_evidence(claims, cutoff):
    """Use revision-bound projections where available, including on the web login."""
    grouped = defaultdict(list)
    anchors = {}
    for claim in claims:
        if not claim.source_archive_id:
            continue
        grouped[claim.event_dossier_source_id, claim.source_archive_id].append(claim)
        if not re.fullmatch(r"pulse-finding-v1:[0-9a-f]{64}", claim.scope_key):
            continue
        if not re.fullmatch(r"pulse-classified-findings-v1:[0-9a-f]{64}", claim.extraction_version):
            raise ValueError("Invalid release finding revision")
        group = (claim.event_dossier_source_id, claim.scope_key)
        previous = anchors.get(group)
        if previous is None or (claim.recorded_at, claim.pk) > (previous.recorded_at, previous.pk):
            anchors[group] = claim

    from core.pulse_readers import _latest_release_manifest

    # Publication can withdraw a finding with an empty saved manifest; even a
    # still-current anchor in this dossier must then stop supplying chart evidence.
    manifests = dict(EventDossierClaim.objects.filter(pk__in=[row.pk for row in anchors.values()])
                     .annotate(keys=Subquery(_latest_release_manifest(OuterRef("event_dossier_source__post_id"),
                                                                      cutoff=cutoff))).values_list("pk", "keys"))
    can_read_archive = None
    for anchor in anchors.values():
        key = anchor.scope_key.removeprefix("pulse-finding-v1:")
        manifest = manifests.get(anchor.pk)
        if manifest is not None and key not in manifest:
            continue
        archive = anchor.source_archive
        siblings = grouped[anchor.event_dossier_source_id, anchor.source_archive_id]
        if archive.capture_kind != "product_release_intake" or archive.encoding != "selected-json-canonical-v1":
            raise ValueError("Unexpected release finding archive")
        subtypes = [row.assertion_text for row in siblings if row.scope_key == f"pulse-novelty-v1:{key}"
                    and row.claim_kind_reference.code == "release_context"
                    and row.extraction_version == anchor.extraction_version]
        if subtypes:
            if len(subtypes) != 1 or subtypes[0] not in {"new_release", "historical_release", "availability_update", "unresolved"}:
                raise ValueError("Conflicting release subtype")
            yield anchor, siblings, subtypes[0], None
            continue
        if can_read_archive is None:
            with connection.cursor() as cursor:
                cursor.execute("SELECT has_column_privilege(current_user, 'collection_evidence_archives', 'body', 'SELECT')")
                can_read_archive = cursor.fetchone()[0]
        finding = _read_pulse_packet(anchor)["finding"] if can_read_archive and archive.byte_count <= 512 * 1024 else None
        yield anchor, siblings, finding["novelty"] if finding else None, finding


def _assertion_claims(finding, siblings, anchor):
    # The producer keys each persisted assertion by the checksum of its exact archived row.
    evidence = {}
    for assertion in finding["assertions"]:
        if not isinstance(assertion, dict):
            raise ValueError("Invalid saved milestone")  # noqa: TRY004 - malformed persisted evidence
        body = json.dumps(
            assertion, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
        suffix = hashlib.sha256(body).hexdigest()
        evidence[f"pulse-assertion-v1:{finding['finding_key']}:{suffix}"] = assertion
    for row in siblings:
        assertion = evidence.get(row.scope_key)
        if assertion is None or row.extraction_version != anchor.extraction_version:
            continue
        if (
            row.claim_kind_reference.code != assertion.get("claim_kind")
            or row.effective_precision != assertion.get("effective_precision")
            or (row.effective_date and row.effective_date.isoformat())
            != assertion.get("effective_date")
            or row.effective_at
            != (
                datetime.fromisoformat(assertion["effective_at"])
                if assertion.get("effective_at")
                else None
            )
        ):
            raise ValueError("Saved milestone disagrees with its source assertion")
        yield row


def _anchor_observed_name(anchor, siblings):
    key = anchor.scope_key.removeprefix("pulse-finding-v1:")
    names = [
        row.assertion_text for row in siblings
        if row.event_dossier_source_id == anchor.event_dossier_source_id
        and row.scope_key == f"pulse-name-v1:{key}"
        and row.extraction_version == anchor.extraction_version
        and row.claim_kind_reference.code == "release_context"
    ]
    return names[0] if len(names) == 1 else anchor.assertion_text


def _compatible_p2_memberships(product, memberships, claims):
    hashes = {membership_hash for _, membership_hash in memberships}
    if len(hashes) == 1:
        return True
    observed_names = {_anchor_observed_name(anchor, claims).casefold() for anchor, _ in memberships}
    if len(observed_names) != 1:
        return False

    from core.product_identity import (
        _EVENT_COMPATIBILITY_REVISION,
        _event_compatibility_scope,
        _event_identity_hash,
        _event_membership_binding,
    )
    from core.product_identity_locks import hf_offering_key

    scope = _event_compatibility_scope(product, [
        _event_membership_binding(anchor, membership_hash) for anchor, membership_hash in memberships
    ])
    anchors = {(anchor.event_dossier_source_id, anchor.source_archive_id) for anchor, _ in memberships}
    if any(row.scope_key == scope and row.extraction_version == _EVENT_COMPATIBILITY_REVISION
           and row.claim_kind_reference.code == "release_context" and row.reported_product_id == product.pk
           and (row.event_dossier_source_id, row.source_archive_id) in anchors for row in claims):
        return True

    # Earlier dossiers can show a version supported by the common projected
    # name, which may use spaces in place of native Hub repository separators.
    if len(hashes) != 2:
        return False
    name = next(iter(observed_names))
    if not name or len(name) > 256:
        return False
    if name != (product.display_name or "").casefold() and (
        not product.repo_id or hf_offering_key(name) != hf_offering_key(product.repo_id.rsplit("/", 1)[-1])
    ):
        return False
    omitted = _event_identity_hash(product, {})
    if omitted not in hashes:
        return False
    explicit = next(value for value in hashes if value != omitted)
    words = list(re.finditer(r"[^\s_-]+", name))
    return any(
        _event_identity_hash(product, {"version": name[first.start():last.end()]}) == explicit
        for index, first in enumerate(words) for last in words[index:]
    )


def _p2_member(anchor, siblings, finding):
    key = anchor.scope_key.removeprefix("pulse-finding-v1:")
    prefix = f"pulse-event-member-v1:{key}:"
    members = [
        row for row in siblings if row.scope_key.startswith(prefix)
        and row.extraction_version == "pulse-event-identity-v1" and row.reported_product_id
    ]
    identities = {
        row.reported_product_id for row in siblings
        if row.scope_key == f"pulse-self-identity-v1:{key}"
        and row.extraction_version == "pulse-product-identity-v1"
    }
    if not members and not identities:
        return None, None
    if len(members) != 1 or identities != {members[0].reported_product_id}:
        raise ValueError("Exact P2 release identity is pending or conflicting")
    member = members[0]
    suffix = member.scope_key.removeprefix(prefix)
    product = member.reported_product
    # Older P2 rows could match a model on publisher and title even when the
    # same selected packet reported a different offering. Keep other sources usable.
    categories = [
        row.assertion_text for row in siblings if row.scope_key == f"pulse-category-v1:{key}"
        and row.extraction_version == anchor.extraction_version and row.claim_kind_reference.code == "release_context"
    ]
    if categories:
        from core.product_identity import release_category_supports_product

        if len(categories) != 1 or not release_category_supports_product(
            product, None if categories[0] == "unknown" else categories[0],
            post_id=anchor.event_dossier_source.post_id, name=_anchor_observed_name(anchor, siblings),
        ):
            return None, None
    if not re.fullmatch(r"[0-9a-f]{64}", suffix) or not claim_brand_matches_product(
        anchor.reported_brand_id, product.brand_id, allow_null=True
    ):
        raise ValueError("Product version or owner conflicts with qualified release")
    if finding is not None:
        from core.product_identity import _event_identity_hash

        if _event_identity_hash(product, finding) != suffix:
            raise ValueError("Product version conflicts with release archive")
    return member, suffix


def _selected_assertions(anchor, siblings, finding):
    if finding is not None:
        yield from _assertion_claims(finding, siblings, anchor)
        return
    # Match projections to the same source, archive, finding key and producer revision.
    key = anchor.scope_key.removeprefix("pulse-finding-v1:")
    prefix = f"pulse-assertion-v1:{key}:"
    yield from (
        row for row in siblings if row.extraction_version == anchor.extraction_version
        and row.scope_key.startswith(prefix)
        and re.fullmatch(r"[0-9a-f]{64}", row.scope_key.removeprefix(prefix))
    )


def _update_claims(anchor, siblings, finding, product):
    yield from (
        row for row in _selected_assertions(anchor, siblings, finding)
        if row.claim_kind_reference.code == "availability"
    )
    key = anchor.scope_key.removeprefix("pulse-finding-v1:")
    yield from (
        row for row in siblings
        if row.extraction_version == "pulse-weights-update-v1"
        and row.scope_key == f"pulse-weights-update-v1:{key}"
        and row.claim_kind_reference.code == "availability"
        and row.reported_product_id == product.pk
        and claim_brand_matches_product(row.reported_brand_id, product.brand_id, allow_null=False)
    )


def _p2_evidence(claims, cutoff, *, activity=None):
    """Read exact Product and version membership written by P2 for each declared release."""
    memberships = []
    identity_hashes = []
    milestones = []
    product = None
    for anchor, siblings, subtype, finding in _finding_evidence(claims, cutoff):
        if subtype not in {"new_release", "historical_release", "availability_update"}:
            continue
        member, suffix = _p2_member(anchor, siblings, finding)
        if member is None:
            continue
        if product is not None and product.pk != member.reported_product_id:
            raise ValueError("Release has no unique qualified P2 product and milestone")
        product = member.reported_product
        memberships.append((anchor, suffix))
        identity_hashes.append(member.claim_hash)
        if activity is not None:
            activity.append((anchor, subtype))
        if subtype == "availability_update":
            if activity is not None:
                activity.extend((row, subtype) for row in _update_claims(anchor, siblings, finding, product))
        else:
            milestones.extend(_selected_assertions(anchor, siblings, finding))
    if product is None:
        return None, [], []
    if not _compatible_p2_memberships(product, memberships, claims):
        raise ValueError("Release has no unique qualified P2 product and milestone")
    milestones.extend(row for row in claims if row.extraction_version == "pulse-historical-announcement-v1"
                      and row.scope_key == f"pulse-history-v1:{product.product_key}"
                      and row.reported_product_id == product.pk
                      and claim_brand_matches_product(row.reported_brand_id, product.brand_id, allow_null=False)
                      and row.event_dossier_source.post_id is not None
                      and row.claim_kind_reference.code in {"announcement", "source_stated_release"})
    return product, milestones, sorted(identity_hashes)


def _release_claims(event, cutoff):
    return (
        EventDossierClaim.objects.filter(
            event_dossier_source__event_dossier=event,
            event_dossier_source__linked_at__lte=cutoff,
            recorded_at__lte=cutoff,
        )
        .select_related(
            "source_archive",
            "event_dossier_source",
            "reported_product__product_type",
            "claim_kind_reference",
        )
        .defer("source_archive__body")
    )


def selected_p2_product(event_id):
    """Return current P2 identity even while its launch date is pending."""
    now = timezone.now()
    event = canonical_dossier(event_id)
    product, _, _ = _p2_evidence(_bounded(_release_claims(event, now)), now)
    return product


def resolve_release(dossier_id, *, cutoff=None):
    """Resolve current public release evidence as of an aware cutoff, without writes or network."""
    return _resolve(dossier_id, cutoff=cutoff, catalog_only=False)


def resolve_catalog_release(dossier_id, *, cutoff=None):
    """Use the confirmed Product and publisher even when the launch date is unknown."""
    return _resolve(dossier_id, cutoff=cutoff, catalog_only=True)


def resolve_pulse_chart_release(dossier_id, *, cutoff=None):
    """Resolve exact Pulse identity independently of a supported launch day or Brand."""
    return _resolve(dossier_id, cutoff=cutoff, catalog_only=False, pulse_chart=True)


def _pulse_activity(activity, cutoff):
    intake = []
    update_days = []
    post_ids = {row.event_dossier_source.post_id for row, _ in activity} - {None}
    posted = dict(Post.objects.filter(pk__in=post_ids, fetched_at__lte=cutoff).values_list("pk", "fetched_at"))
    cutoff_day = cutoff.astimezone(UTC).date()
    for row, kind in activity:
        fetched = posted.get(row.event_dossier_source.post_id)
        if fetched is not None:
            original_finding = row.scope_key.startswith("pulse-finding-v1:")
            intake.append((fetched, original_finding, str(row.pk), row.pk))
        if kind == "availability_update" and row.claim_kind_reference.code == "availability":
            day = _day(row)
            if day and day <= cutoff_day and (row.effective_at is None or row.effective_at <= cutoff):
                update_days.append(day)
    fetched, _, _, claim_id = max(intake, default=(None, None, None, None))
    return max(update_days, default=None), fetched, claim_id


def _resolve(dossier_id, *, cutoff, catalog_only, pulse_chart=False):
    cutoff = timezone.now() if cutoff is None else cutoff
    if not isinstance(cutoff, datetime) or timezone.is_naive(cutoff):
        raise ValueError("Release cutoff must include a timezone")
    try:
        event = canonical_dossier(dossier_id)
    except (EventDossier.DoesNotExist, ValidationError, TypeError) as exc:
        raise ValueError("Unknown release") from exc
    if event.event_kind_reference.code != "product_release":
        raise ValueError("Dossier is not a product release")
    review = binding_review(event)
    # A machine provisional review is not a reviewed anchor: it must not enter the
    # chart fingerprint (a superseding revision would break the chart lock) and must
    # not surface as the reviewed badge or review_id on a Pulse chart.
    binding_id = review.pk if review is not None else None
    latest = event.intake_decisions.order_by("-recorded_at", "-pk").first()
    if (
        latest
        and latest.outcome in {"scam", "non_release", "superseded"}
        and (not review or latest.recorded_at >= review.recorded_at)
    ):
        raise ValueError("Release intake is inactive")
    claims = _release_claims(event, cutoff)
    identity_hashes = []
    issuer_company = None
    activity = [] if pulse_chart else None
    reviewed_anchor = None
    if review:
        if review.review_state != "confirmed" or review.recorded_at > cutoff:
            raise ValueError("A current confirmed release review is required")
        detail = (
            ProductReleaseDetail.objects.select_related("product")
            .filter(review=review)
            .first()
        )
        if (
            detail is None
            or not detail.product_id
            or detail.disclosure_state == "unannounced"
        ):
            raise ValueError("Public release product is unresolved")
        product, issuer_company = detail.product, detail.release_issuer_company_id
        dates = _bounded(
            claims.filter(
                review_decisions__review=review,
                review_decisions__disposition="accepted",
                claim_kind_reference__code__in=_DATE_KINDS,
            )
        )
        approved_anchors = set(_bounded(EventDossierReviewClaim.objects.filter(
            review=review, disposition="accepted", claim__scope_key__startswith="pulse-finding-v1:",
        ).values_list("claim_id", flat=True)))
        if approved_anchors:
            anchors_and_subtypes = claims.filter(
                Q(scope_key__startswith="pulse-finding-v1:") | Q(scope_key__startswith="pulse-novelty-v1:"),
            )
            evidence = [(anchor, subtype) for anchor, _, subtype, _ in _finding_evidence(_bounded(anchors_and_subtypes), cutoff)
                        if anchor.pk in approved_anchors]
        else:
            evidence = []
        if (catalog_only or pulse_chart) and approved_anchors:
            eligible = [
                anchor for anchor, subtype in evidence
                if subtype in {"new_release", "historical_release", "availability_update"}
            ]
            if not eligible or any(
                not claim_brand_matches_product(row.reported_brand_id, product.brand_id, allow_null=True)
                or row.reported_product_id not in (None, product.pk) for row in eligible
            ):
                raise ValueError("Reviewed release lacks an active eligible finding for the Product")
            identity_hashes = sorted(row.claim_hash for row in eligible)
        elif catalog_only and not dates:
            raise ValueError("Reviewed Product lacks accepted release evidence")
        update_sources, other_sources, update_packets = set(), set(), set()
        for anchor, subtype in evidence:
            source_id = anchor.event_dossier_source_id
            if subtype == "availability_update":
                update_sources.add(source_id)
                key = anchor.scope_key.removeprefix("pulse-finding-v1:")
                update_packets.add((source_id, anchor.source_archive_id, anchor.extraction_version, key))
            else:
                other_sources.add(source_id)
        # A review can accept both a launch and a subsequent announcement of
        # API availability. A roundup can contain both findings on one source.
        update_only_sources = update_sources - other_sources
        dates = [
            row for row in dates if row.event_dossier_source_id not in update_only_sources
            and not (row.scope_key.startswith(("pulse-assertion-v1:", "pulse-finding-v1:"))
                     and (row.event_dossier_source_id, row.source_archive_id, row.extraction_version,
                          row.scope_key.split(":", 2)[1]) in update_packets)
        ]
        if pulse_chart:
            supported_update_claims = _bounded(claims.filter(
                review_decisions__review=review,
                review_decisions__disposition="accepted",
                claim_kind_reference__code="availability",
                event_dossier_source_id__in=update_sources,
            ).filter(Q(reported_product_id__isnull=True) | Q(reported_product_id=product.pk)))
            activity.extend((anchor, subtype) for anchor, subtype in evidence
                            if subtype in {"new_release", "historical_release", "availability_update"})
            activity.extend((row, "availability_update") for row in supported_update_claims
                            if claim_brand_matches_product(row.reported_brand_id, product.brand_id, allow_null=True))
            activity.extend((row, "launch") for row in dates)
            # A later update can have independently verified P2 evidence after
            # the original release review was completed. It can extend coverage,
            # while the review continues to control the launch milestone.
            update_claims = claims.filter(
                Q(*(Q(scope_key__startswith=prefix) for prefix in _PULSE_ACTIVITY_PREFIXES), _connector=Q.OR)
            )
            declined_updates = set(EventDossierReviewClaim.objects.filter(
                review=review, disposition__in=("rejected", "uncertain"), claim__in=update_claims,
            ).values_list("claim_id", flat=True))
            for anchor, siblings, subtype, finding in _finding_evidence(_bounded(update_claims), cutoff):
                if (subtype != "availability_update" or anchor.pk in approved_anchors
                        or anchor.pk in declined_updates):
                    continue
                try:
                    member, _ = _p2_member(anchor, siblings, finding)
                except ValueError:
                    continue
                if member is None or member.reported_product_id != product.pk:
                    continue
                assertions = list(_update_claims(anchor, siblings, finding, product))
                eligible_assertions = [row for row in assertions if row.pk not in declined_updates]
                if assertions and not eligible_assertions:
                    continue
                activity.append((anchor, subtype))
                activity.extend((row, subtype) for row in eligible_assertions)
        if any(
            row.reported_product_id not in (None, product.pk)
            or not claim_brand_matches_product(row.reported_brand_id, product.brand_id, allow_null=True)
            for row in dates
        ):
            raise ValueError("Accepted claim conflicts with reviewed Product")
        source = "dossier-reviewed"
    else:
        product, dates, identity_hashes = _p2_evidence(_bounded(claims), cutoff, activity=activity)
        if product is None or (not dates and not (catalog_only or pulse_chart)):
            raise ValueError("Release has no unique qualified P2 product and milestone")
        source = "p2-qualified"
    if product.brand_id and product.display_name and not product.repo_id:
        from core.product_preview_names import preview_redirects

        redirects = preview_redirects(
            [(product.pk, product.brand_id, product.display_name)], cutoff=cutoff, strict=True
        )
        if product.pk in redirects:
            product = type(product).objects.select_related("brand").get(pk=redirects[product.pk])
    if (
        (not product.brand_id and not pulse_chart)
        or (product.brand_id and product.brand.is_sentinel)
        or product.private
        or product.disabled
    ):
        raise ValueError("Release lacks a public tracked Product")
    if catalog_only:
        identity = digest([
            "release-catalog-v1", str(event.pk), str(product.product_key), product.brand_id,
            str(binding_id or ""), source, identity_hashes,
        ])
        return CatalogRelease(event.pk, product.product_key, product.brand_id, identity)
    try:
        claim = _dated_claim(dates, cutoff)
    except ReleaseDayUnavailable:
        if not pulse_chart:
            raise
        claim = None
    day = _day(claim) if claim else None
    update_date, intake_at, intake_claim_id = _pulse_activity(activity, cutoff) if pulse_chart else (None, None, None)
    claim_id = claim.pk if claim else intake_claim_id
    if claim_id is None and review is not None and pulse_chart:
        reviewed_candidates = (
            claims.filter(
                review_decisions__review=review,
                review_decisions__disposition="accepted",
                claim_kind_reference__code__in=(*_DATE_KINDS, "availability"),
            )
            .filter(Q(reported_product_id__isnull=True) | Q(reported_product_id=product.pk))
            .order_by("recorded_at", "pk")
            .values_list("pk", "reported_brand_id")
        )
        for pk, reported_brand in reviewed_candidates.iterator(chunk_size=64):
            if claim_brand_matches_product(reported_brand, product.brand_id, allow_null=True):
                claim_id = pk
                break
    if claim_id is None:
        raise ValueError("Release lacks a supported Product evidence claim")
    fingerprint = digest([
        str(event.pk),
        str(product.product_key),
        str(binding_id or ""),
        str(claim_id),
        claim.claim_hash if claim else "",
        source,
        day.isoformat() if day else "",
        identity_hashes,
        *([str(update_date or ""), str(intake_at or ""), str(intake_claim_id or "")] if pulse_chart else []),
    ])
    return QualifiedRelease(
        event.pk,
        product.product_key,
        product.brand_id,
        day,
        claim.effective_precision if claim else "unknown",
        claim.effective_at if claim else None,
        source,
        claim_id,
        binding_id,
        issuer_company,
        fingerprint,
        claim.claim_kind_reference.code if claim else None,
        update_date,
        intake_at,
        intake_claim_id,
    )


def lock_pulse_chart_release(dossier_id, *, fingerprint):
    return _lock_release(dossier_id, fingerprint, resolve_pulse_chart_release)


def lock_qualified_release(dossier_id, *, fingerprint):
    """Hold the lock used by dossier merges, reviews and claim writers through this write."""
    return _lock_release(dossier_id, fingerprint, resolve_release)


def lock_catalog_release(release):
    """Keep the exact authorization used for discovery valid through the catalog write."""
    if isinstance(release, QualifiedRelease):
        return lock_qualified_release(release.dossier_id, fingerprint=release.fingerprint)
    if not isinstance(release, CatalogRelease):
        raise TypeError("Expected a qualified release or catalog identity")
    return _lock_release(release.dossier_id, release.fingerprint, resolve_catalog_release)


def _lock_release(dossier_id, fingerprint, resolve):
    if not connection.in_atomic_block:
        raise ValueError("Release revalidation requires an active transaction")
    try:
        event = EventDossier.objects.select_for_update().get(pk=dossier_id)
    except EventDossier.DoesNotExist as exc:
        raise ValueError("Unknown release") from exc
    if event.merged_into_id:
        raise ValueError("Release was merged after preparation")
    current = resolve(event.pk)
    if current.fingerprint != fingerprint:
        raise ValueError("Release evidence changed after preparation")
    return current
