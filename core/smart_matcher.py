"""Smart-Matcher: one call that answers "what is this name?" from our own records and,
for a newly discovered release with a fillable gap, queues one bounded outside re-check.

First build (plan section "Smart-Matcher", requirements R1–R11 and R16; owner go-ahead
2026-12-08). Three stages sit inside the one entry point:

* ``identify`` runs immediately, reads only our database and never calls a provider. It
  grades every name by evidence (R4): **confirmed** when a Product carries it or the
  publisher used it, **corroborated** when independent posts repeat it, **observed** when
  seen once. A bare token such as ``M4`` or ``H3`` is never valid alone; qualified with
  the finding's verified brand ("MiniMax M4") it can match. A description that is not a
  product name ("new AI model for car crash simulation") can be an observed alias of the
  one named sibling finding on the same brand and category inside a short window.
* ``search`` triages the release's gaps (R7) and, for an eligible model with expected open
  weights and no repository, schedules **one** delayed re-check (R11) as a
  ``release-hf-search:`` acquisition job linked to the finding claim. The job is due at
  the earlier of a source-stated weights date or a few days after discovery; the existing
  acquisition drain executes it under its own budget. Nothing here waits on a provider.
* ``connect`` is Smart-Connector's publisher/brand/company recheck, which identity already
  schedules when a Product is saved.

Storage (R16): zero new tables or columns. Links use the existing ``pulse-self-identity-v1``
claim that identity readers already trust; gap decisions are dated ``release_context``
claims on the finding's source; re-checks are ``collection_jobs`` linked through
``event_dossier_claim_collection_jobs``. The intake review writer records the resolved
Product on the release detail.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone as dt_timezone

from django.db import transaction

logger = logging.getLogger(__name__)

VERSION = "pulse-smart-matcher-v1"
IDENTITY_VERSION = "pulse-product-identity-v1"
IDENTITY_SCOPE = "pulse-self-identity-v1:"
TRIAGE_SCOPE = "pulse-gap-triage-v1:"
SEARCH_JOB_PREFIX = "release-hf-search:"
# A named sibling on the same brand explains a description only inside this window.
SIBLING_WINDOW = timedelta(hours=6)
# R11: the delayed re-check for expected open weights without a source-stated date.
RECHECK_DELAY = timedelta(days=3)
# Tokens such as M4, H3, V4.1, R1: a version-like shorthand that never names a Product alone.
_BARE_TOKEN = re.compile(r"[A-Za-z]{1,2}[- ]?\d+(?:\.\d+)*[A-Za-z]?")

STAGES = ("identify", "search", "connect")
GAP_STATES = ("filled", "fillable", "not_applicable", "blocked", "unknown")


@dataclass(frozen=True)
class GradedName:
    name: str
    grade: str  # confirmed | corroborated | observed
    source: str


@dataclass(frozen=True)
class MatchResult:
    status: str  # matched | pending | conflict
    product_id: int | None = None
    names: tuple[GradedName, ...] = ()
    evidence: tuple[str, ...] = ()
    candidate_ids: tuple[int, ...] = ()
    gaps: dict = field(default_factory=dict)
    job_id: str | None = None


def smart_matcher(table, name, *, stages=("identify",), sources=("stored", "catalog"), budget=None,
                  finding=None, anchor=None, dossier=None):
    """R1 entry point. ``identify`` answers now; ``search`` queues; ``connect`` rechecks ownership.

    ``finding``/``anchor``/``dossier`` carry a saved Pulse finding when the caller has one;
    a bare ``(table, name)`` lookup reads the shared identifier only.
    """
    if table != "product":
        from core.smart_identifier import lookup_identifier

        found = lookup_identifier(table, name)
        return MatchResult(found.status, found.record_id, (GradedName(name, "observed", "caller"),),
                           found.evidence, tuple(found.candidate_ids))
    unknown = set(stages) - set(STAGES)
    if unknown:
        raise ValueError(f"Unknown Smart-Matcher stage(s): {sorted(unknown)}")
    result = identify_product(name, finding=finding, anchor=anchor)
    if "search" in stages and anchor is not None and finding is not None and dossier is not None:
        product = None
        if result.product_id is not None:
            from core.models import Product

            product = Product.objects.filter(pk=result.product_id).first()
        gaps, job = triage_and_schedule(dossier, anchor, finding, product, sources=sources)
        result = MatchResult(result.status, result.product_id, result.names, result.evidence,
                             result.candidate_ids, gaps, str(job.pk) if job is not None else None)
    if "connect" in stages and result.product_id is not None:
        from core.models import Product
        from core.smart_connector import schedule_identified_entity

        product = Product.objects.filter(pk=result.product_id).first()
        if product is not None:
            schedule_identified_entity(product)
    return result


# --- identify -------------------------------------------------------------------------


def is_bare_token(name):
    """A version-like shorthand (M4, H3, V4.1) or a very short single token."""
    token = " ".join((name or "").split())
    if not token or " " in token:
        return False
    return len(token) <= 3 or bool(_BARE_TOKEN.fullmatch(token))


def brand_label(brand_id):
    """The publisher's display label used to qualify a bare token."""
    from core.models import Brand

    brand = Brand.objects.filter(pk=brand_id).first()
    if brand is None:
        return None
    return (brand.display_name_en or brand.display_name or brand.nickname or "").strip() or None


def graded_names(name, *, finding=None, product=None):
    """Grade a name by evidence (R4). Independent posts are counted by distinct author."""
    from core.models import EventDossierClaim, Product

    names = []
    if product is not None and (product.display_name or "").casefold() == name.casefold():
        names.append(GradedName(name, "confirmed", f"Product {product.pk} display name"))
    elif Product.objects.filter(display_name__iexact=name).exists():
        names.append(GradedName(name, "confirmed", "catalog display name"))
    else:
        from django.db.models import Q

        authors = set(
            EventDossierClaim.objects.filter(
                Q(scope_key__startswith="pulse-finding-v1:")
                | Q(scope_key__startswith="pulse-name-v1:"),
                assertion_text__iexact=name,
                event_dossier_source__post__isnull=False,
            ).values_list("event_dossier_source__post__author_id", flat=True)
        )
        grade = "corroborated" if len(authors) >= 2 else "observed"
        names.append(GradedName(name, grade, f"{len(authors)} independent post author(s)"))
    return tuple(names)


def identify_product(name, *, finding=None, anchor=None):
    """Stage 5a: resolve a finding's name against our own records; never create or call out."""
    from core.product_identity import release_category_supports_product
    from core.smart_identifier import lookup_identifier

    finding = finding or {}
    name = " ".join((name or "").split())
    if not name:
        return MatchResult("pending", evidence=("no name",))
    brand_id = finding.get("brand_id") or (anchor.reported_brand_id if anchor is not None else None) or None
    candidates = [name]
    evidence = []
    if is_bare_token(name):
        label = brand_label(brand_id) if brand_id else None
        if not label:
            return MatchResult("pending", names=(GradedName(name, "observed", "bare token"),),
                               evidence=("a bare token never names a Product alone; no verified brand to qualify it",))
        candidates = [f"{label} {name}"]
        evidence.append(f"bare token {name!r} qualified with brand {brand_id} as {candidates[0]!r}")
    for candidate in candidates:
        found = lookup_identifier("product", candidate)
        names = graded_names(candidate, finding=finding)
        if found.status != "matched":
            if found.status == "conflict":
                return MatchResult("conflict", names=names, evidence=(*evidence, *found.evidence),
                                   candidate_ids=tuple(found.candidate_ids))
            continue
        if names[0].grade == "observed":
            # R5: an observed name does nothing until confirmed or corroborated.
            evidence.append(f"{candidate!r} is observed only; not linked")
            continue
        from core.models import Product

        product = Product.objects.filter(pk=found.record_id).first()
        if product is None:
            continue
        if not brand_id or product.brand_id != brand_id:
            # A name alone is a lead (SmartIdentifier contract); the link needs the finding's
            # verified brand to be the Product's brand. Third-party reports without a brand stay pending.
            evidence.append(f"{candidate!r} names Product {product.pk} of brand {product.brand_id}; finding brand {brand_id or 'none'} does not confirm it")
            continue
        post_id = anchor.event_dossier_source.post_id if anchor is not None else None
        if not release_category_supports_product(product, finding.get("category"), post_id=post_id, name=name):
            evidence.append(f"Product {product.pk} type does not support category {finding.get('category')}")
            continue
        return MatchResult("matched", product.pk, names, (*evidence, *found.evidence), (product.pk,))
    return MatchResult("pending", names=graded_names(name, finding=finding), evidence=tuple(evidence) or ("no record carries this name",))


def _sibling_anchors(brand_id, category, around, *, exclude_dossier=None):
    """Pulse finding anchors on the same brand and category inside the sibling window."""
    from core.models import EventDossierClaim

    rows = EventDossierClaim.objects.filter(
        scope_key__startswith="pulse-finding-v1:",
        extraction_version__startswith="pulse-classified-findings-v1:",
        reported_brand_id=brand_id,
        event_dossier_source__post__isnull=False,
        event_dossier_source__post__created_at__range=(around - SIBLING_WINDOW, around + SIBLING_WINDOW),
        event_dossier_source__event_dossier__merged_into__isnull=True,
    ).select_related("event_dossier_source__post", "event_dossier_source__event_dossier", "source_archive")
    if exclude_dossier is not None:
        rows = rows.exclude(event_dossier_source__event_dossier_id=exclude_dossier)
    from core.product_release_dossiers import _read_pulse_packet

    for claim in rows.order_by("recorded_at", "pk"):
        try:
            packet = _read_pulse_packet(claim)
        except ValueError:
            continue
        if packet["finding"].get("category") == category:
            yield claim, packet


def identify_description(dossier, anchor, finding):
    """AE5: a description on brand B is an observed alias of B's one named sibling release."""
    from core.product_identity import _resolved_anchor_product, looks_like_product_name
    from core.models import Product

    name = finding.get("observed_name") or ""
    brand_id = finding.get("brand_id") or (anchor.reported_brand_id if anchor is not None else None)
    post = anchor.event_dossier_source.post
    if not name or not brand_id or post is None or post.created_at is None or looks_like_product_name(name, finding):
        return None
    products = {}
    for claim, packet in _sibling_anchors(brand_id, finding.get("category"), post.created_at, exclude_dossier=dossier.pk):
        sibling = packet["finding"]
        if not looks_like_product_name(sibling.get("observed_name") or "", sibling):
            continue
        product_id = _resolved_anchor_product(claim, claim.event_dossier_source.event_dossier, packet=packet)
        if product_id:
            products.setdefault(product_id, []).append(str(claim.pk))
    if len(products) != 1:
        return None
    product_id, claims = next(iter(products.items()))
    product = Product.objects.filter(pk=product_id).first()
    if product is None or (product.brand_id and product.brand_id != brand_id):
        return None
    return product, f"observed alias of the one named {brand_id} sibling finding ({', '.join(claims)}) inside {SIBLING_WINDOW}"


def link_identified_product(dossier, anchor, finding, product, reason):
    """Record the link as the identity claim that every anchor reader already trusts."""
    from core.event_dossiers import add_claim

    return add_claim(
        anchor.event_dossier_source_id,
        claim_kind="release_context",
        scope_key=IDENTITY_SCOPE + finding["finding_key"],
        assertion_text=f"Smart-Matcher identified this offering as {product.display_name}: {reason}",
        source_excerpt=anchor.source_excerpt,
        source_locator=anchor.source_locator,
        extraction_version=IDENTITY_VERSION,
        source_archive_id=anchor.source_archive_id,
        reported_product_id=product.pk,
        reported_brand_id=product.brand_id or finding.get("brand_id") or anchor.reported_brand_id or None,
    )


def resolve_product_link(dossier, anchor, finding):
    """Fill the Product-link gap from our own records; return (product, identity_claim) or None.

    Called by identity when its ordinary paths left the finding without a Product.
    """
    from core.models import Product

    if source_names_a_repository(anchor, finding):
        # R8: when a post already names a repository, the exact-repository path owns resolution.
        return None
    found = identify_product(finding.get("observed_name"), finding=finding, anchor=anchor)
    if found.status == "matched":
        product = Product.objects.filter(pk=found.product_id).first()
        if product is not None:
            reason = "; ".join(found.evidence) or "exact alias match"
            return product, link_identified_product(dossier, anchor, finding, product, reason)
    described = identify_description(dossier, anchor, finding)
    if described is not None:
        product, reason = described
        return product, link_identified_product(dossier, anchor, finding, product, reason)
    return None


def link_sibling_descriptions(product, anchor, finding):
    """When a named finding resolves, link earlier descriptions of it on the same brand (AE5).

    A description that arrived first resolved to nothing; the named sibling now explains
    it. Each linked dossier gets its identity claim and a superseding intake conclusion.
    """
    from core.product_identity import _resolved_anchor_product, looks_like_product_name
    from core.product_release_pipeline import canonical_dossier
    from core.product_release_reviews import ensure_post_product_edge, record_intake_conclusion

    brand_id = finding.get("brand_id") or anchor.reported_brand_id
    post = anchor.event_dossier_source.post
    if not brand_id or post is None or post.created_at is None or (product.brand_id and product.brand_id != brand_id):
        return []
    linked = []
    own = canonical_dossier(anchor.event_dossier_source.event_dossier_id)
    for claim, packet in _sibling_anchors(brand_id, finding.get("category"), post.created_at, exclude_dossier=own.pk):
        sibling = packet["finding"]
        name = (sibling.get("observed_name") or "").strip()
        if not name:
            continue
        dossier = canonical_dossier(claim.event_dossier_source.event_dossier_id)
        if _resolved_anchor_product(claim, dossier, packet=packet) is not None:
            continue
        reason = None
        if not looks_like_product_name(name, sibling):
            described = identify_description(dossier, claim, sibling)
            if described is not None and described[0].pk == product.pk:
                reason = described[1]
        elif (product.display_name or "").strip().casefold() == name.casefold():
            reason = f"exact name match to sibling Product {product.pk} ({product.display_name}) on brand {brand_id}"
        if reason is None:
            continue
        with transaction.atomic():
            identity = link_identified_product(dossier, claim, sibling, product, reason)
            ensure_post_product_edge(
                post=claim.event_dossier_source.post, product=product, finding=sibling, anchor=claim,
                policy_version=IDENTITY_VERSION,
            )
            record_intake_conclusion(dossier=dossier, anchor=claim, finding=sibling, product=product,
                                     identity_claim=identity)
        try:
            triage_and_schedule(dossier, claim, sibling, product)
        except Exception:  # noqa: BLE001 - scheduling failure must not undo the sibling link
            logger.warning("Smart-Matcher sibling re-check failed for claim %s", claim.pk, exc_info=True)
        linked.append(str(dossier.pk))
    return linked


# --- gap triage and the delayed re-check -----------------------------------------------


_OPEN_WEIGHTS_HINT = re.compile(
    r"\b(?:open[- ]?weights?|open[- ]?models?|hugging\s*face|apache[- ]?2\.0|mit\s+licen[sc]e|under\s+mit)\b"
    r"|オープンモデル|重み(?:とコード|・|が公開|を公開)|开源权重|权重.*(?:放|公开|停)",
    re.IGNORECASE,
)


def expected_open_weights(dossier, finding, *, product=None, anchor=None):
    """Evidence that this model's weights are expected publicly: a stated date, brand/company
    HF catalog history, or an explicit open-weights / HF / permissive-license statement.

    Returns ``(reason, stated_date)``; ``stated_date`` is the first day of a source-stated
    month or the stated day, else None. Returns ``(None, None)`` when nothing supports it.
    """
    from core.models import BrandCompany, EventDossierClaim, Product

    stated = (
        EventDossierClaim.objects.filter(
            event_dossier_source__event_dossier=dossier,
            release_access_channel_reference__code="weights",
        )
        .exclude(effective_precision="unknown")
        .order_by("recorded_at", "pk")
        .values("effective_date", "effective_year", "effective_month", "effective_precision")
    )
    for row in stated:
        if row["effective_date"]:
            return "source states a weights date", row["effective_date"]
        if row["effective_year"] and row["effective_month"]:
            return "source states a weights month", date(row["effective_year"], row["effective_month"], 1)
        if row["effective_year"]:
            return "source states a weights year", date(row["effective_year"], 1, 1)
    brand_id = (
        finding.get("brand_id")
        or (product.brand_id if product is not None else None)
        or (anchor.reported_brand_id if anchor is not None else None)
    )
    if brand_id:
        brand_ids = {brand_id}
        company_ids = list(BrandCompany.objects.filter(brand_id=brand_id).values_list("company_id", flat=True))
        if company_ids:
            brand_ids.update(
                BrandCompany.objects.filter(company_id__in=company_ids).values_list("brand_id", flat=True)
            )
        history = Product.objects.filter(brand_id__in=brand_ids, repo_id__isnull=False).exclude(repo_id="").count()
        if history:
            return f"brand {brand_id} has {history} public Hugging Face repositories in the catalog", None
    texts = [
        a.get("assertion_text") or a.get("source_excerpt") or ""
        for a in (finding.get("assertions") or ())
        if isinstance(a, dict)
    ]
    if anchor is not None and anchor.assertion_text:
        texts.append(anchor.assertion_text)
    if any(_OPEN_WEIGHTS_HINT.search(t) for t in texts if t):
        return "source explicitly describes open weights, Hugging Face release, or permissive model license", None
    return None, None


def source_names_a_repository(anchor, finding):
    """True when the post links or prints a Hugging Face repository or the finding carries one."""
    from core.classified_product_releases import printed_hf_repositories
    from core.product_release_intake import _URL
    from core.product_verification import _repo_from_hf_url

    if finding.get("candidate_repo_id"):
        return True
    post = anchor.event_dossier_source.post
    if post is None:
        return False
    text = post.text or ""
    urls = [m.group() for m in _URL.finditer(text)]
    entities = post.entities if isinstance(post.entities, dict) else {}
    for item in entities.get("urls") or ():
        if isinstance(item, dict):
            urls.extend(str(item.get(key) or "") for key in ("expanded_url", "unwound_url", "url"))
    if any(_repo_from_hf_url(url) for url in urls if url):
        return True
    try:
        return bool(printed_hf_repositories(post, finding))
    except (ValueError, TypeError, KeyError):
        return False


def triage(dossier, anchor, finding, product):
    """R7: decide every empty field before any search; each state carries its evidence."""
    from core.product_release_acquisition import _pulse_finding_allows_repository_search
    from core.product_release_findings import MODEL_CATEGORIES

    gaps = {}
    name = finding.get("observed_name") or ""
    if product is not None:
        gaps["product_link"] = ("filled", f"Product {product.pk}")
    elif is_bare_token(name) and not finding.get("brand_id"):
        gaps["product_link"] = ("blocked", "bare token without a verified brand; waits for a brand or a qualified alias")
    else:
        gaps["product_link"] = ("fillable", "no record carries this name yet; an alias or an admitted repository can fill it")
    if finding.get("category") not in MODEL_CATEGORIES:
        gaps["repository"] = ("not_applicable", f"category {finding.get('category')!r} has no model repository")
    elif product is not None and product.repo_id:
        gaps["repository"] = ("filled", product.repo_id)
    elif not _pulse_finding_allows_repository_search(finding):
        gaps["repository"] = ("not_applicable", "the source states the model is closed")
    elif source_names_a_repository(anchor, finding):
        # R8/R11: a post that names a repository runs the ordinary exact-repository
        # path (even when that path later rejects a variant or an ambiguous link);
        # a name search would duplicate or contradict it.
        gaps["repository"] = ("blocked", "the source names a repository; the exact acquisition path owns it")
    else:
        reason, stated = expected_open_weights(dossier, finding, product=product, anchor=anchor)
        brand_id = (
            finding.get("brand_id")
            or (product.brand_id if product is not None else None)
            or (anchor.reported_brand_id if anchor is not None else None)
        )
        if reason:
            gaps["repository"] = ("fillable", reason)
        elif not brand_id:
            gaps["repository"] = ("blocked", "no verified brand to scope a repository search")
        else:
            gaps["repository"] = ("unknown", "no weights statement and no brand repository history; one external pass")
    state = gaps["repository"][0]
    if state in {"fillable", "unknown"}:
        gaps["follow_up_job"] = ("fillable", "one delayed re-check of the brand's repositories (R11)")
    else:
        gaps["follow_up_job"] = ("not_applicable", f"repository gap is {state}")
    return gaps


def search_term(finding, product, *, anchor=None):
    """The name a bounded search may use: a confirmed or corroborated name, never a bare token."""
    name = " ".join((finding.get("observed_name") or "").split())
    if product is not None and product.display_name:
        return product.display_name
    brand_id = finding.get("brand_id") or (anchor.reported_brand_id if anchor is not None else None)
    if is_bare_token(name):
        label = brand_label(brand_id) if brand_id else None
        if not label:
            return None
        name = f"{label} {name}"
    grade = graded_names(name, finding=finding, product=product)[0].grade
    return name if grade in {"confirmed", "corroborated"} else None


def recheck_due_at(anchor, stated_date, *, now=None):
    """The earlier of a source-stated weights date and discovery plus the re-check delay."""
    from django.utils import timezone

    now = now or timezone.now()
    post = anchor.event_dossier_source.post
    discovered = (post.fetched_at if post is not None and post.fetched_at else None) or now
    due = discovered + RECHECK_DELAY
    if stated_date is not None:
        stated = datetime.combine(stated_date, time.min, tzinfo=dt_timezone.utc)
        if stated > now:
            due = min(due, stated)
    return max(due, now + timedelta(minutes=1))


def schedule_recheck(dossier, anchor, finding, product, *, now=None):
    """R11: register one delayed ``release-hf-search`` job linked to the finding claim.

    The job key is the same digest the ordinary name search uses, so an existing search
    for the term is reused rather than duplicated. The drain honours ``next_retry_at``.
    """
    from django.utils import timezone

    from core import models
    from core.collection_jobs import register_job, set_job_state
    from core.measurement_taxonomy import digest
    from core.product_release_acquisition import link_claim_to_job

    now = now or timezone.now()
    term = search_term(finding, product, anchor=anchor)
    if not term:
        return None, None
    _, stated = expected_open_weights(dossier, finding, product=product, anchor=anchor)
    due = recheck_due_at(anchor, stated, now=now)
    key = digest(["release-hf-name-search-v1", term])
    with transaction.atomic():
        job = register_job(
            job_key=SEARCH_JOB_PREFIX + key,
            source=models.DataSource.objects.get(pk="hf"),
            purpose="content", operation="release_acquisition", mode="manual",
            definition={"version": 2, "options": {}},
            settings={
                "owner_kind": "source", "schedule_kind": "manual", "schedule_driver": "manual",
                "max_requests": 3, "max_bytes": 1048576, "max_seconds": 30, "max_items": 10,
            },
            targets=[{
                "target_key": key, "native_identifier": term, "target_kind": "model",
                "target_role": "name_search", "resolution_state": "unresolved",
                "gap_reason": "expected_open_weights",
            }],
        )
        link_claim_to_job(anchor.pk, job.pk)
        if job.state == "paused" and not job.runs.exists():
            job = set_job_state(job.pk, "ready")
        if not job.last_success_id and (job.next_retry_at is None or job.next_retry_at < due):
            # A later due time only ever waits for the stated date; never pull an existing job earlier.
            models.CollectionJob.objects.filter(pk=job.pk).update(next_retry_at=due)
            job.next_retry_at = due
    return job, term


def record_gap_decisions(anchor, finding, gaps, *, job=None, term=None):
    """Persist the actionable, dated decision: the scheduled re-check (R11).

    The other triage states are returned to the caller and shown in health, not stored:
    processing a saved finding must stay write-free when it resolves nothing (pinned by
    the classifier persistence tests), and a decision that changes on a later pass must
    not grow the dossier. The stored text is stable across replays; the due date is the
    claim's effective date.
    """
    from core.event_dossiers import add_claim

    state, _ = gaps.get("follow_up_job", ("not_applicable", ""))
    if job is None or state != "fillable" or job.next_retry_at is None:
        return None
    return add_claim(
        anchor.event_dossier_source_id,
        claim_kind="release_context",
        scope_key=f"{TRIAGE_SCOPE}{finding['finding_key']}:follow_up_job",
        assertion_text=f"follow_up_job: fillable. One delayed re-check of the brand's repositories for {term!r} (R11)",
        source_excerpt=anchor.source_excerpt,
        source_locator=anchor.source_locator,
        extraction_version=VERSION,
        source_archive_id=anchor.source_archive_id,
        effective_precision="day",
        effective_date=job.next_retry_at.date(),
    )


def triage_and_schedule(dossier, anchor, finding, product, *, sources=("stored", "catalog")):
    """Stage 5c for one release: triage, schedule the single re-check, record the decisions."""
    gaps = triage(dossier, anchor, finding, product)
    job = term = None
    if gaps["follow_up_job"][0] == "fillable" and "catalog" in sources:
        job, term = schedule_recheck(dossier, anchor, finding, product)
        if job is None:
            gaps["follow_up_job"] = ("blocked", "no confirmed or corroborated name to search")
    record_gap_decisions(anchor, finding, gaps, job=job, term=term)
    return gaps, job


def follow_up_saved_finding(anchor_claim_id, product_id):
    """The detection drain's hook after identity resolved a saved finding (R6: once per release)."""
    from core.event_dossiers import binding_review
    from core.models import EventDossierClaim, Product
    from core.product_release_dossiers import _read_pulse_packet
    from core.product_release_pipeline import canonical_dossier

    try:
        anchor = EventDossierClaim.objects.select_related("event_dossier_source__post", "source_archive").get(pk=anchor_claim_id)
        dossier = canonical_dossier(anchor.event_dossier_source.event_dossier_id)
        finding = _read_pulse_packet(anchor)["finding"]
    except Exception:  # noqa: BLE001 - a superseded or unreadable anchor is not the drain's failure
        logger.warning("Smart-Matcher follow-up skipped: anchor %s is not a readable saved finding", anchor_claim_id)
        return None
    product = Product.objects.filter(pk=product_id).first() if product_id else None
    return follow_up(dossier, anchor, finding, product, unbound=binding_review(dossier) is None)


def follow_up(dossier, anchor, finding, product, *, unbound=True):
    """After a finding resolves: sibling descriptions, gap triage and the one re-check.

    Runs from the detection drain, not inside identity, so identity resolution itself
    registers no collection work. Never raises; a failure is logged and the next drain retries.
    """
    if not unbound or dossier.merged_into_id:
        return None
    latest = dossier.intake_decisions.order_by("-recorded_at", "-pk").first()
    if latest and latest.outcome in {"non_release", "scam", "superseded"}:
        return None
    try:
        if product is not None:
            link_sibling_descriptions(product, anchor, finding)
        return triage_and_schedule(dossier, anchor, finding, product)
    except Exception:  # noqa: BLE001 - identity must not fail because a follow-up did
        logger.exception("Smart-Matcher follow-up failed for dossier %s", dossier.pk)
        return None
