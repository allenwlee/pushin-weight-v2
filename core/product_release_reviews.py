"""Ordinary intake records Pulse's release conclusion as a non-binding review.

The conclusion lives in ``event_dossier_reviews`` and ``product_release_details``,
the same records the offline study import writes. It carries
``INTAKE_REVIEW_METHOD`` so every reader treats it like no review until it is
confirmed (see ``core.event_dossiers.review_is_binding``). Unchanged evidence
produces an identical packet, which ``complete_review`` returns without a new
revision; changed evidence supersedes the previous conclusion.
"""

import logging
import re

from core.event_dossiers import INTAKE_REVIEW_METHOD, ProductReleaseInput, binding_review

logger = logging.getLogger(__name__)
ACTOR = "pulse-intake"
REASON = "Ordinary intake conclusion"
_INACTIVE = {"non_release", "scam", "superseded"}


_SENTENCE_PUNCT = ("。", "，", "！", "？", "；", "\n", "\r", "→")
_NUMBERED_LIST_LINE = re.compile(r"(?m)^\s*(?:\d+[.)、]|[1-9]\ufe0f?\u20e3)\s+")
_CASUAL_USAGE_REPLY = re.compile(
    r"\b(?:i\s+used|i\s+use|i've\s+been\s+using|if\s+this\s+helps)\b",
    re.IGNORECASE,
)
_RELEASE_VERB = re.compile(
    r"\b(?:releas(?:ed|ing)|launch(?:ed|ing)?|ship(?:ped|ping)?|open[- ]?sourc(?:ed|ing)|"
    r"announc(?:e|ed|ing)|introduc(?:e|ed|ing)|unveil(?:ed|ing)?|roll(?:ed|ing)?\s+out|"
    r"dropp(?:ed|ing)|publish(?:ed|ing))\b"
    r"|发布|开源了|正式开源|推出|正式放出|放出来了|上线了|正式上线|公開|公表|リリース",
    re.IGNORECASE,
)
_ROUNDUP_LISTICLE_HEADER = re.compile(
    r"(?:"
    r"\b(?:top\s+)?\d+\s+(?:best|top|uncensored|open[- ]?weight|open[- ]?source|local|free|new)?\s*"
    r"(?:ai\s+)?models?\b[^\n]{0,80}(?:under|released\s+this\s+(?:month|week|year)|that\s+beat|to\s+try|you\s+can\s+run|worth)"
    r"|(?:盘点|汇总|合集|一览)[^\n]{0,40}(?:大模型|模型|AI)"
    r"|\b\d+\s*个国家(?:/地区)?的代表性大模型"
    r")",
    re.IGNORECASE,
)
_REGIONAL_SURVEY_ROUNDUP = re.compile(
    r"(?:盘点[^\n]{0,30}(?:代表性大模型|大模型)|\d+\s*个国家(?:/地区)?的代表性大模型)",
)
_PROMO_ROUNDUP_ALWAYS = re.compile(
    r"羊毛汇总|羊毛日报|早间羊毛|每日羊毛|福利汇总|集体放水",
    re.IGNORECASE,
)
_STOCK_OR_MARKET_ALERT_ALWAYS = re.compile(
    r"(?:利好[·・]|利空[·・]|★[1-5]\s*[｜|]|A股盘后|A股收盘|盘后交账|板块异动|研报)",
    re.IGNORECASE,
)
_NON_RELEASE_CLARIFICATION = re.compile(
    r"\b(?:this\s+)?(?:isn['’]t|is\s+not)\s+a\s+new\s+(?:base\s+checkpoint|model|release)\b",
    re.IGNORECASE,
)


def _is_sentence_like_name(name):
    """True when text looks like a prose sentence/clause rather than an offering name."""
    cleaned = (name or "").strip()
    if not cleaned:
        return True
    if any(ch in cleaned for ch in _SENTENCE_PUNCT):
        return True
    if len(cleaned) > 64 or len(cleaned.split()) > 10:
        return True
    return False


def non_release_intake_reason(anchor, finding, product=None):
    """Return a concise non-release reason ONLY for pure non-product junk posts.

    Real post-launch / secondary evidence about a named AI model or product (safety
    evaluations, delayed weights notices, spec recaps, third-party hosting or free-access
    updates, compatibility mentions, and esoteric uncataloged releases) is intentionally
    preserved so SmartMatcher can attach it to an existing EventDossier or open a pending
    EventDossier when no prior dossier exists.
    """
    if anchor is None:
        return None
    source = getattr(anchor, "event_dossier_source", None)
    post = getattr(source, "post", None) if source is not None else None
    post_text = (getattr(post, "text", None) or "").strip()
    if not post_text:
        return None
    quoted_text = (getattr(post, "quoted_text", None) or "").strip()
    release_text = f"{post_text}\n{quoted_text}" if quoted_text else post_text
    has_release_verb = bool(_RELEASE_VERB.search(release_text))
    assertion = (getattr(anchor, "assertion_text", None) or "").strip()

    if _ROUNDUP_LISTICLE_HEADER.search(post_text) and len(_NUMBERED_LIST_LINE.findall(post_text)) >= 3:
        return "The source is a multi-model roundup listicle rather than a release announcement."
    if _REGIONAL_SURVEY_ROUNDUP.search(post_text):
        return "The source is a multi-model survey roundup rather than a release announcement."
    if (
        product is None
        and len(_NUMBERED_LIST_LINE.findall(post_text)) >= 3
        and _NUMBERED_LIST_LINE.match(assertion)
        and finding.get("novelty") == "availability_update"
    ):
        return "The source is a numbered multi-item availability listicle rather than a release announcement."
    if _PROMO_ROUNDUP_ALWAYS.search(post_text):
        return "The source is a generic coupon or promotional roundup rather than a release announcement."
    if _STOCK_OR_MARKET_ALERT_ALWAYS.search(post_text):
        return "The source is stock-market or brokerage commentary rather than a release announcement."
    if _NON_RELEASE_CLARIFICATION.search(post_text) and not has_release_verb:
        return "The source explicitly clarifies that this is not a new model or checkpoint."
    is_reply = bool(getattr(post, "in_reply_to_id", None)) or post_text.startswith("@")
    if (
        product is None
        and is_reply
        and _CASUAL_USAGE_REPLY.search(post_text)
        and not has_release_verb
    ):
        return "The source is an unlinked casual usage reply without a release announcement."
    return None


def _is_non_release_listicle_or_casual_reply(anchor, finding, product):
    """Backward-compatible boolean wrapper around ``non_release_intake_reason``."""
    return bool(non_release_intake_reason(anchor, finding, product=product))


def qualified_product_name(finding, anchor, product=None):
    """Best offering name for a review or edge: prefer a resolved Product's display name
    when the finding's literal name is descriptive/unqualified or a bare suffix of it.

    Never falls back to ``anchor.assertion_text`` (which holds the full change statement).
    """
    name = (finding.get("observed_name") or "").strip()
    if product is not None:
        display = (product.display_name or "").strip()
        if display:
            from core.product_identity import looks_like_product_name

            if not name or not looks_like_product_name(name, finding):
                return display
            if (
                len(name) < len(display)
                and display.casefold().endswith(name.casefold())
                and re.search(rf"(?<![0-9a-z]){re.escape(name)}$", display, re.IGNORECASE)
            ):
                return display
    return name


def offering_name_and_variant(finding, anchor, *, product=None):
    """The detail's observed name and variant for a finding.

    Owner rule 2026-12-07: a variant is a model concept (Preview, Flash, Turbo). A subscription
    plan or other non-model offering is commercial terms on an access channel, not a Product,
    and its tier word is part of its name: "Kimi" + "Go" is the offering "Kimi Go" with no
    variant. The classifier's literal split is kept on the claim; only the review layout folds.
    """
    name = qualified_product_name(finding, anchor, product=product)
    variant = (finding.get("variant") or "").strip() or None
    if variant and (finding.get("category") or "other") == "other":
        if variant.casefold() not in name.casefold():
            name = f"{name} {variant}"
        variant = None
    return name, variant


def issuer_company(product, finding, *, anchor=None):
    """The issuing company along the stored ownership chain, or None.

    Smart-Connector maintains brand ownership (``brands_companies``); this reads it. The
    brand comes from the resolved Product, else from the finding's verified brand
    attribution, else from the anchor's host-guarded source brand. Collapses duplicate
    underscore/hyphen company nickname aliases (e.g. ``inclusion_ai`` vs ``inclusionai``)
    when they denote the same owning company.
    """
    from core.models import BrandCompany

    brand_id = (
        (product.brand_id if product else None)
        or finding.get("brand_id")
        or (anchor.reported_brand_id if anchor is not None else None)
        or None
    )
    if not brand_id:
        return None
    owners = list(BrandCompany.objects.filter(brand_id=brand_id).values_list("company_id", flat=True)[:5])
    if not owners:
        return None
    if len(owners) == 1:
        return owners[0]
    normalized = {re.sub(r"[^0-9a-z]+", "", o.lower()): o for o in owners}
    if len(normalized) == 1:
        return brand_id if brand_id in owners else sorted(owners)[0]
    return None


def canonical_claim(claim, dossier):
    """The claim as it exists on ``dossier``: itself, or its copy made by a merge.

    ``merge_dossiers`` copies evidence onto the canonical dossier by semantic
    identity (scope key, source archive and source post) and leaves the original
    on the merged dossier. A review may only cite claims of its own dossier.
    """
    from core.models import EventDossierClaim

    if claim.event_dossier_source.event_dossier_id == dossier.pk:
        return claim
    return (
        EventDossierClaim.objects.filter(
            event_dossier_source__event_dossier=dossier,
            event_dossier_source__post_id=claim.event_dossier_source.post_id,
            scope_key=claim.scope_key,
            source_archive_id=claim.source_archive_id,
        )
        .select_related("event_dossier_source")
        .order_by("recorded_at", "pk")
        .first()
    )


def availability_claims(dossier, anchor, finding):
    """The finding's own availability assertions on this dossier and source archive."""
    from core.models import EventDossierClaim

    key = finding.get("finding_key")
    if not key:
        return []
    return list(
        EventDossierClaim.objects.filter(
            event_dossier_source__event_dossier=dossier,
            event_dossier_source__post_id=anchor.event_dossier_source.post_id,
            scope_key__startswith=f"pulse-assertion-v1:{key}:",
            claim_kind_reference__code="availability",
            source_archive_id=anchor.source_archive_id,
        )
        .select_related("event_dossier_source")
        .order_by("recorded_at", "pk")
    )


def keeps_resolved_product(previous, product):
    """True when the previous intake conclusion names a Product and this one would not.

    A later finding on the same dossier that resolves to no Product (a secondary
    report, an alias the identifier cannot place) must not wipe the Product the
    dossier already carries; the earlier conclusion stands until evidence changes it.
    """
    from core.models import ProductReleaseDetail

    if product is not None or previous is None:
        return False
    return ProductReleaseDetail.objects.filter(review_id=previous.pk, product__isnull=False).exists()


def ensure_post_product_edge(*, post, product, finding, anchor, policy_version="pulse-product-identity-v1"):
    """Ensure a PostBrandProduct edge exists whenever a post's finding resolves to a Product.

    Uses the Product's brand, else the finding's verified brand, else the ``_unattributed``
    sentinel when the Product itself carries no established brand (so the post-to-Product
    edge is still recorded without inventing a brand).
    """
    from core.models import Brand, PostBrandProduct

    if post is None or product is None:
        return None
    brand_id = product.brand_id or finding.get("brand_id") or None
    if brand_id is None:
        if PostBrandProduct.objects.filter(post=post, product=product).exists():
            return None
        if not Brand.objects.filter(pk="_unattributed").exists():
            return None
        brand_id = "_unattributed"
    observed = qualified_product_name(finding, anchor, product=product)
    edge, _ = PostBrandProduct.objects.get_or_create(
        post=post,
        brand_id=brand_id,
        product=product,
        defaults={
            "observed_name": observed,
            "source_evidence": {"finding_claim_id": str(anchor.pk)},
            "verification_policy_version": policy_version,
        },
    )
    return edge


def record_intake_conclusion(*, dossier, anchor, finding, product, identity_claim=None, identity_conflict=False):
    """Save or refresh the dossier's intake conclusion; return the review or None.

    Never supersedes a binding review (study, human or confirmed). Writes nothing
    for a dossier whose latest intake decision rejected it or that was merged,
    and never replaces a resolved Product with an empty link. ``identity_conflict``
    (SmartIdentifier found more than one candidate) records the ``unresolved``
    state; both states are non-binding. A write failure is logged and does not
    disturb identity resolution.
    """
    from core.product_release_pipeline import review_release

    if dossier.merged_into_id or binding_review(dossier):
        return None
    latest = dossier.intake_decisions.order_by("-recorded_at", "-pk").first()
    if latest and latest.outcome in _INACTIVE:
        return None
    anchor = canonical_claim(anchor, dossier)
    if anchor is None:
        logger.warning("Intake conclusion not recorded for dossier %s: anchor not on the canonical dossier", dossier.pk)
        return None
    previous = dossier.current_review if dossier.current_review_id else None
    if keeps_resolved_product(previous, product):
        return None
    if (
        previous is not None
        and previous.method_version == INTAKE_REVIEW_METHOD
        and finding.get("novelty") == "unresolved"
        and dossier.sources.exclude(pk=anchor.event_dossier_source_id).exists()
    ):
        return None
    claims = [anchor]
    if identity_claim is not None:
        identity_claim = canonical_claim(identity_claim, dossier)
        if identity_claim is not None:
            claims.append(identity_claim)
    available = availability_claims(dossier, anchor, finding)
    claims.extend(c for c in available if c.pk not in {x.pk for x in claims})
    # The cutoff follows the evidence, not the clock, so a replay over unchanged
    # evidence hashes to the same packet and creates no revision.
    cutoff = max(
        max(c.recorded_at, c.event_dossier_source.linked_at) for c in claims
    )
    if previous and previous.evidence_cutoff_at > cutoff:
        cutoff = previous.evidence_cutoff_at
    name, variant = offering_name_and_variant(finding, anchor, product=product)
    if not name or (product is None and _is_sentence_like_name(name)):
        return None
    if non_release_intake_reason(anchor, finding, product=product):
        return None
    release = ProductReleaseInput(
        observed_name=name,
        product_key=product.product_key if product else None,
        version_label=finding.get("version") or None,
        variant=variant,
        native_identifier=(product.repo_id or None) if product else None,
        availability_state="available" if available else "unknown",
        release_issuer_company_id=issuer_company(product, finding, anchor=anchor),
    )
    try:
        return review_release(
            dossier.pk,
            release=release,
            claim_ids=[c.pk for c in claims],
            actor=ACTOR,
            reason=REASON,
            evidence_cutoff_at=cutoff,
            state="unresolved" if identity_conflict else "provisional",
            method_version=INTAKE_REVIEW_METHOD,
        )
    except ValueError as error:
        # review_release re-reads the dossier under its row lock and passes the
        # current pointer itself, so a StaleReview cannot arise here; any other
        # ValueError is a contract failure worth a log line, not a lost post.
        logger.warning("Intake conclusion not recorded for dossier %s: %s", dossier.pk, error)
        return None
