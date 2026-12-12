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
from django.db.models import Q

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
# Hosted inference speed-tier suffixes (e.g. "DeepSeek V4.1 Flash Ultra Fast") that denote a
# faster hosted serving tier of an existing base model rather than a distinct weights release.
_HOSTED_SPEED_SUFFIX_RE = re.compile(
    r"(?:\s+|[-_])(?:ultra[\s\-]*fast|super[\s\-]*fast|fast[\s\-]*mode|speed[\s\-]*mode)$",
    re.IGNORECASE,
)


def strip_hosted_speed_suffix(name: str | None) -> str | None:
    """Return the base offering name if ``name`` ends with a hosted speed-tier suffix, else None."""
    cleaned = " ".join((name or "").split())
    if not cleaned:
        return None
    stripped = _HOSTED_SPEED_SUFFIX_RE.sub("", cleaned).strip(" -_/")
    if stripped and stripped.casefold() != cleaned.casefold() and len(stripped) >= 3:
        return stripped
    return None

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


def graded_names(name, *, finding=None, product=None, lookup_hits=None):
    """Grade a name by evidence (R4). Independent posts are counted by distinct non-null author & root."""
    from django.db.models import Q, Value
    from django.db.models.functions import MD5, Upper

    from core.models import EventDossierClaim
    from core.product_aliases import lookup_product_identifiers

    if product is not None and (product.display_name or "").casefold() == name.casefold():
        return (GradedName(name, "confirmed", f"Product {product.pk} display name"),)
    brand_id = finding.get("brand_id") if isinstance(finding, dict) else None
    hits = (
        lookup_hits
        if lookup_hits is not None
        else lookup_product_identifiers(
            name,
            min_trust="corroborated",
            brand_id=brand_id,
            finding=finding,
        )
    )
    confirmed_hit = next((h for h in hits if h.trust_status == "confirmed"), None)
    if confirmed_hit is not None:
        return (GradedName(name, "confirmed", confirmed_hit.evidence),)
    corroborated_hit = next((h for h in hits if h.trust_status == "corroborated"), None)
    if corroborated_hit is not None:
        return (GradedName(name, "corroborated", corroborated_hit.evidence),)

    rows = (
        EventDossierClaim.objects.annotate(_name_hash=MD5(Upper("assertion_text")))
        .filter(
            Q(scope_key__startswith="pulse-finding-v1:")
            | Q(scope_key__startswith="pulse-name-v1:"),
            _name_hash=MD5(Upper(Value(name))),
            assertion_text__iexact=name,
            event_dossier_source__post__isnull=False,
            event_dossier_source__post__author_id__isnull=False,
        )
        .exclude(event_dossier_source__post__is_retweet=True)
        .exclude(
            event_dossier_source__post__is_quote=True,
            event_dossier_source__post__quoted_status_id__isnull=True,
        )
        .values_list(
            "event_dossier_source__post__author_id",
            "event_dossier_source__post__quoted_status_id_id",
            "event_dossier_source__post__conversation_id",
            "event_dossier_source__post__in_reply_to_id",
            "event_dossier_source__post__tweet_id",
        )
    )
    authors = set()
    roots = set()
    for author_id, quoted_id, conv_id, reply_id, tweet_id in rows.iterator(chunk_size=50):
        root_id = quoted_id or conv_id or reply_id or tweet_id
        if author_id and root_id:
            authors.add(author_id)
            roots.add(root_id)
            if len(authors) >= 2 and len(roots) >= 2:
                break
    independent = min(len(authors), len(roots))
    grade = "corroborated" if independent >= 2 else "observed"
    return (GradedName(name, grade, f"{independent} independent post author(s)"),)


def _normalized_company_keys(brand_id):
    """Normalized owning-company identifiers for a brand from ``brands_companies``,
    also including the brand's own normalized nickname when a matching ``Company`` exists
    (e.g. brand ``alibaba`` alongside brand ``qwen`` -> company ``alibaba``)."""
    from core.models import BrandCompany, Company

    if not brand_id:
        return set()
    owners = list(BrandCompany.objects.filter(brand_id=brand_id).values_list("company_id", flat=True))
    keys = {re.sub(r"[^0-9a-z]+", "", owner.lower()) for owner in owners if owner}
    norm_brand = re.sub(r"[^0-9a-z]+", "", brand_id.lower())
    if norm_brand and (
        norm_brand in keys
        or Company.objects.filter(nickname__iexact=brand_id).exists()
        or BrandCompany.objects.filter(company__nickname__iexact=brand_id).exists()
    ):
        keys.add(norm_brand)
    return keys


def same_company_brands(brand_a, brand_b):
    """True when two brand IDs are identical or share an owning company in ``brands_companies``."""
    if not brand_a or not brand_b:
        return False
    if brand_a == brand_b:
        return True
    return bool(_normalized_company_keys(brand_a) & _normalized_company_keys(brand_b))


def _same_company_sibling_brands(brand_id):
    """All non-sentinel brand IDs sharing an owning company with ``brand_id``."""
    from core.models import BrandCompany

    keys = _normalized_company_keys(brand_id)
    if not keys:
        return [brand_id] if brand_id else []
    siblings = []
    for b_id, company_id in BrandCompany.objects.filter(
        brand__is_sentinel=False
    ).values_list("brand_id", "company_id"):
        if company_id and re.sub(r"[^0-9a-z]+", "", company_id.lower()) in keys:
            if b_id not in siblings:
                siblings.append(b_id)
    if brand_id and brand_id not in siblings:
        siblings.insert(0, brand_id)
    return siblings


def _has_active_release_dossier(product):
    """True when ``product`` already anchors at least one active ``product_release`` EventDossier."""
    from django.db.models import OuterRef, Q, Subquery

    from core.models import EventDossier, EventDossierIntakeDecision

    latest = EventDossierIntakeDecision.objects.filter(
        event_dossier_id=OuterRef("pk")
    ).order_by("-recorded_at", "-pk").values("outcome")[:1]
    return (
        EventDossier.objects.filter(
            event_kind_reference__code="product_release",
            merged_into__isnull=True,
        )
        .filter(
            Q(sources__claims__reported_product_id=product.pk)
            | Q(current_review__product_release__product_id=product.product_key)
        )
        .annotate(latest_outcome=Subquery(latest))
        .filter(
            Q(latest_outcome__isnull=True)
            | ~Q(latest_outcome__in=("non_release", "scam", "superseded"))
        )
        .exists()
    )


def _name_carries_brand_or_version(name, product):
    """True when ``name`` is specific enough (brand-qualified or versioned) to disambiguate
    an existing dossied catalog Product even when a third-party post carries no ``brand_id``."""
    cleaned = " ".join((name or "").split())
    if not cleaned or is_bare_token(cleaned):
        return False
    lowered = cleaned.casefold()
    if product.brand_id:
        for b_id in _same_company_sibling_brands(product.brand_id):
            label = brand_label(b_id)
            for token in (b_id, label):
                if token and len(token) >= 3 and token.casefold() in lowered:
                    return True
    # Versioned or structured multi-token offering names (e.g. 'Ling-3.2-flash', 'Kimi K3.1 Pro',
    # 'Qwen4-35B-A3B', 'Muse Ember 1.1', 'MiMo-V2.6-Pro').
    if re.search(r"[A-Za-z][A-Za-z0-9]*(?:[-.\s]\d+(?:\.\d+)*|\d+[-.\s][A-Za-z0-9]+)", cleaned):
        return True
    return False


def _resolve_canonical_product(candidate_ids, *, brand_id=None, name="", category=None, post_id=None):
    """Resolve a set of candidate Product PKs into one canonical Product when unambiguous.

    Prefers active non-sentinel branded catalog rows over unbranded third-party mirrors
    (e.g. ``litert-community/...``), and collapses same-company duplicate rows
    (e.g. ``qwen`` + ``alibaba`` both owned by ``alibaba``) toward the official repo-backed
    or already-dossied Product. Returns ``None`` when genuinely competing companies collide.
    """
    from core.models import Product
    from core.product_identity import release_category_supports_product

    rows = list(
        Product.objects.filter(pk__in=candidate_ids)
        .exclude(private=True)
        .exclude(disabled=True)
        .select_related("brand")
        .order_by("pk")
    )
    valid = [
        p for p in rows
        if release_category_supports_product(p, category, post_id=post_id, name=name)
    ]
    if not valid:
        return None
    if len(valid) == 1:
        return valid[0], "unique active catalog product"
    # Never collapse candidates that have genuinely different normalized display names
    # (e.g. a real alias conflict between two distinct catalog Products on the same brand).
    from core.product_identity_locks import hf_offering_key

    name_keys = {
        hf_offering_key(p.display_name)
        if (p.display_name or "").strip()
        else (p.repo_id or str(p.pk)).casefold()
        for p in valid
    }
    if len(name_keys) > 1:
        return None
    if brand_id:
        brand_matched = [p for p in valid if p.brand_id and same_company_brands(p.brand_id, brand_id)]
        if brand_matched:
            valid = brand_matched
            if len(valid) == 1:
                return valid[0], f"brand/company-matched catalog product ({valid[0].brand_id})"
    branded = [p for p in valid if p.brand_id and not (p.brand and p.brand.is_sentinel)]
    if branded:
        valid = branded
        if len(valid) == 1:
            return valid[0], f"canonical branded product over unbranded mirror ({valid[0].brand_id})"
    # Drop auto-generated provisional publisher-<hex> stubs whenever a curated brand exists.
    curated = [p for p in valid if p.brand_id and not p.brand_id.startswith("publisher-")]
    if curated and len(curated) < len(valid):
        valid = curated
        if len(valid) == 1:
            return valid[0], f"canonical curated brand over provisional publisher stub ({valid[0].brand_id})"
    # Cache active-dossier checks across candidates so sorting never repeats SQL per comparator call.
    active_cache: dict[int, bool] = {}

    def _is_active(prod):
        if prod.pk not in active_cache:
            active_cache[prod.pk] = _has_active_release_dossier(prod)
        return active_cache[prod.pk]

    # If all remaining branded candidates share one owning company, prefer official repo / active dossier.
    first = valid[0]
    if first.brand_id and all(p.brand_id and same_company_brands(p.brand_id, first.brand_id) for p in valid[1:]):
        valid.sort(key=lambda p: (
            not bool(p.repo_id),
            not _is_active(p),
            p.pk,
        ))
        return valid[0], f"canonical same-company product ({valid[0].brand_id})"
    # Prefer an established company-owned/repo-backed Product over an unlinked model-prefix
    # brand duplicate (e.g. 'llama' owned by 'meta' over unlinked brand 'muse' on 'Muse Ember 1.1').
    established = [p for p in valid if p.repo_id or _normalized_company_keys(p.brand_id)]
    if established and len(established) < len(valid):
        def _is_unlinked_model_name_brand(prod):
            if prod.repo_id or _normalized_company_keys(prod.brand_id):
                return False
            tokens = {t for t in re.split(r"[^0-9a-z]+", (prod.display_name or "").lower()) if len(t) >= 3}
            return (prod.brand_id or "").lower() in tokens

        others = [p for p in valid if p not in established]
        if all(_is_unlinked_model_name_brand(p) for p in others):
            valid = established
            if len(valid) == 1:
                return valid[0], f"canonical company-owned product over unlinked model-name brand ({valid[0].brand_id})"
            if all(same_company_brands(p.brand_id, valid[0].brand_id) for p in valid[1:]):
                valid.sort(key=lambda p: (not bool(p.repo_id), not _is_active(p), p.pk))
                return valid[0], f"canonical same-company product ({valid[0].brand_id})"
    # Finally, if exactly one candidate already anchors an active release EventDossier while
    # duplicate rows are undossied orphans, prefer the sole active-dossier Product.
    dossied = [p for p in valid if _is_active(p)]
    if len(dossied) == 1:
        return dossied[0], f"sole active-dossier product ({dossied[0].brand_id})"
    return None


def _suffix_brand_candidates(name, *, brand_id=None, post=None, finding=None):
    """Build brand-qualified candidate names (e.g. 'Claude Haiku 5.5' from 'Haiku 5.5') using
    verified brand hints or post brand attributions when direct lookup misses."""
    from core.models import Brand, PostBrand
    from core.product_release_dossiers import _is_link_roundup_post

    hint_brands = []
    if brand_id:
        hint_brands.extend(_same_company_sibling_brands(brand_id))
    if post is not None:
        post_brands = list(
            PostBrand.objects.filter(post=post, brand__is_sentinel=False)
            .select_related("brand")
        )
        excerpt_parts = []
        if isinstance(finding, dict):
            for row in finding.get("assertions") or ():
                if isinstance(row, dict):
                    if row.get("source_excerpt"):
                        excerpt_parts.append(row["source_excerpt"])
                    if row.get("assertion_text"):
                        excerpt_parts.append(row["assertion_text"])
        excerpt_text = " ".join(excerpt_parts).casefold()
        is_roundup = _is_link_roundup_post(getattr(post, "text", None))
        matched_excerpt_brands = []
        if excerpt_text and post_brands:
            for pb in post_brands:
                brand = pb.brand
                primary = (brand.display_name or "").split("/", 1)[0].strip()
                terms = [t for t in (brand.nickname, brand.display_name_en, primary) if t and len(t) >= 3]
                if any(
                    re.search(rf"(?<![0-9a-z]){re.escape(tok.casefold())}(?![0-9a-z])", excerpt_text)
                    for tok in terms
                ):
                    matched_excerpt_brands.append(pb.brand_id)
        if brand_id:
            # Keep only excerpt-corroborated sub-brands when brand_id is already set;
            # never pull uncorroborated roundup brands from PostBrand.
            chosen_brands = matched_excerpt_brands
        else:
            chosen_brands = matched_excerpt_brands or ([] if is_roundup else [pb.brand_id for pb in post_brands])
        for b_id in chosen_brands:
            for sib in _same_company_sibling_brands(b_id):
                if sib not in hint_brands:
                    hint_brands.append(sib)
        scan_text = excerpt_text if is_roundup else (getattr(post, "text", None) or "").casefold()
        if not brand_id and scan_text and not hint_brands:
            for b_id, disp_en, disp in Brand.objects.filter(is_sentinel=False).values_list(
                "nickname", "display_name_en", "display_name"
            ):
                for tok in (b_id, disp_en, disp):
                    if tok and len(tok) >= 4 and re.search(rf"(?<![0-9a-z]){re.escape(tok.casefold())}(?![0-9a-z])", scan_text):
                        for sib in _same_company_sibling_brands(b_id):
                            if sib not in hint_brands:
                                hint_brands.append(sib)
                        break
    qualified = []
    lowered = name.casefold()
    for b_id in hint_brands:
        label = brand_label(b_id)
        if label and not lowered.startswith(label.casefold()):
            cand = f"{label} {name}"
            if cand not in qualified:
                qualified.append(cand)
    return qualified


def identify_product(
    name,
    *,
    finding=None,
    anchor=None,
    post=None,
    allow_existing_dossier_match=False,
):
    """Stage 5a: resolve a finding's name against our own records; never create or call out."""
    from core.models import Product
    from core.product_identity import release_category_supports_product
    from core.smart_identifier import lookup_identifier

    finding = finding or {}
    name = " ".join((name or "").split())
    if not name:
        return MatchResult("pending", evidence=("no name",))
    brand_id = finding.get("brand_id") or (anchor.reported_brand_id if anchor is not None else None) or None
    if post is None and anchor is not None:
        source = getattr(anchor, "event_dossier_source", None)
        post = getattr(source, "post", None) if source is not None else None
    post_id = getattr(post, "pk", None) if post is not None else None
    candidates = [name]
    evidence = []
    if is_bare_token(name):
        if not brand_id and post is not None:
            from core.models import PostBrand

            sole_brands = list(
                PostBrand.objects.filter(post=post, brand__is_sentinel=False)
                .values_list("brand_id", flat=True)[:2]
            )
            if len(sole_brands) == 1:
                brand_id = sole_brands[0]
        label = brand_label(brand_id) if brand_id else None
        if not label:
            return MatchResult("pending", names=(GradedName(name, "observed", "bare token"),),
                               evidence=("a bare token never names a Product alone; no verified brand to qualify it",))
        candidates = [f"{label} {name}"]
        evidence.append(f"bare token {name!r} qualified with brand {brand_id} as {candidates[0]!r}")
    else:
        for qual in _suffix_brand_candidates(name, brand_id=brand_id, post=post, finding=finding):
            if qual not in candidates:
                candidates.append(qual)
        if not finding.get("candidate_repo_id"):
            speed_base = strip_hosted_speed_suffix(name)
            if speed_base and speed_base not in candidates:
                candidates.append(speed_base)
                evidence.append(f"stripped hosted speed-tier suffix from {name!r} to {speed_base!r}")
    for candidate in candidates:
        found = lookup_identifier(
            "product",
            candidate,
            brand_id=brand_id,
            finding=finding,
        )
        if found.status not in {"matched", "conflict"}:
            continue
        names = graded_names(candidate, finding=finding)
        product = None
        extra_evidence = list(found.evidence)
        if found.status == "matched":
            if names[0].grade == "observed" and not allow_existing_dossier_match:
                evidence.append(f"{candidate!r} is observed only; not linked")
                continue
            product = Product.objects.filter(pk=found.record_id).first()
            if product is None:
                continue
            if not release_category_supports_product(product, finding.get("category"), post_id=post_id, name=name):
                evidence.append(f"Product {product.pk} type does not support category {finding.get('category')}")
                continue
        else:
            resolved = _resolve_canonical_product(
                found.candidate_ids,
                brand_id=brand_id,
                name=name,
                category=finding.get("category"),
                post_id=post_id,
            )
            if resolved is None:
                return MatchResult("conflict", names=names, evidence=(*evidence, *found.evidence),
                                   candidate_ids=tuple(found.candidate_ids))
            product, resolve_note = resolved
            extra_evidence.append(resolve_note)

        # Cross-name precision guard: never attach a distinct/versioned release name onto a
        # bare-brand umbrella Product (e.g. 'Claude Mythos 5' -> 'Claude', 'Minis' -> 'Gemini'),
        # and reject version/variant mismatches on implicit (non-manual) matches.
        from core.product_aliases import (
            _variant_quant_tokens,
            has_version_or_code_mismatch,
            is_bare_brand_or_company_label,
            normalize_name_alias,
        )

        if product.display_name and normalize_name_alias(candidate) != normalize_name_alias(product.display_name):
            # On conflict resolution, scope evidence flags strictly to the chosen product so
            # a manual alias on a discarded candidate cannot disable guards for this product.
            product_evidence = (
                [ev for ev in found.evidence if ev.startswith(f"{product.pk}: ")]
                if found.status == "conflict"
                else list(found.evidence)
            )
            is_manual_alias = any("manual product alias" in ev for ev in product_evidence)
            is_release_claim_alias = any("release_claim" in ev or "release alias" in ev for ev in product_evidence)
            if not is_manual_alias and is_bare_brand_or_company_label(product.display_name):
                evidence.append(
                    f"Product {product.pk} ({product.display_name!r}) is a bare brand/company label; "
                    f"refusing cross-name link from {candidate!r}"
                )
                continue
            if not is_manual_alias:
                if is_release_claim_alias:
                    if has_version_or_code_mismatch(candidate, product.display_name, allow_unversioned_codename=True):
                        evidence.append(
                            f"{candidate!r} conflicts with version/code of Product {product.pk} ({product.display_name!r})"
                        )
                        continue
                else:
                    eff_brand = product.brand_id or brand_id
                    if (
                        has_version_or_code_mismatch(candidate, product.display_name)
                        or _variant_quant_tokens(candidate, brand_id=eff_brand)
                        != _variant_quant_tokens(product.display_name, brand_id=eff_brand)
                    ):
                        evidence.append(
                            f"{candidate!r} alters version/variant of Product {product.pk} ({product.display_name!r})"
                        )
                        continue

        # Guard against alias conflict: if the finding explicitly declares an alias that
        # already maps to a DIFFERENT confirmed catalog Product, preserve conflict instead of linking.
        alias_ev = finding.get("alias_evidence")
        alias_name = alias_ev.get("observed_name") if isinstance(alias_ev, dict) else None
        if alias_name and alias_name.strip().casefold() != candidate.casefold():
            from core.product_aliases import lookup_product_identifiers

            alias_ids = {
                hit.product_id
                for hit in lookup_product_identifiers(
                    alias_name.strip(),
                    min_trust="confirmed",
                )
            }
            if alias_ids - {product.pk}:
                return MatchResult(
                    "conflict",
                    names=names,
                    evidence=(*evidence, *extra_evidence, f"alias {alias_name!r} maps to competing Product(s) {sorted(alias_ids - {product.pk})}"),
                    candidate_ids=tuple(sorted(alias_ids | {product.pk})),
                )

        # Brand / dossier confirmation:
        # 1. Exact brand match or same-company brand match (e.g. ernie <-> baidu, qwen <-> alibaba).
        # 2. Unbranded catalog Product (e.g. Kimi K3.1 Pro) or specific / secondary mention matching
        #    a Product that already anchors an active EventDossier (never overriding competing non-null brands).
        brand_confirmed = bool(brand_id and product.brand_id and same_company_brands(product.brand_id, brand_id))
        if not brand_confirmed:
            if brand_id and product.brand_id and not same_company_brands(product.brand_id, brand_id):
                evidence.append(
                    f"{candidate!r} names Product {product.pk} of competing brand {product.brand_id}; "
                    f"finding brand {brand_id} disagrees"
                )
                continue
            has_dossier = _has_active_release_dossier(product)
            secondary_or_specific = (
                allow_existing_dossier_match
                or finding.get("novelty") in {"unresolved", "availability_update", "historical_release"}
                or product.brand_id is None
                or _name_carries_brand_or_version(candidate, product)
            )
            if has_dossier and secondary_or_specific:
                extra_evidence.append(
                    f"confirmed via existing active EventDossier for Product {product.pk}"
                )
            else:
                evidence.append(
                    f"{candidate!r} names Product {product.pk} of brand {product.brand_id}; "
                    f"finding brand {brand_id or 'none'} does not confirm it"
                )
                continue
        return MatchResult("matched", product.pk, names, (*evidence, *extra_evidence), (product.pk,))
    return MatchResult(
        "pending",
        names=graded_names(name, finding=finding),
        evidence=tuple(evidence) or ("no record carries this name",),
    )


def _dossier_is_compatible(dossier, finding, brand_id, *, post=None, strict_brand=False):
    """True when ``dossier`` carries no conflicting version, variant, category, or company brand."""
    from django.utils import timezone

    from core.event_dossiers import binding_review
    from core.models import EventDossierClaim, ProductReleaseDetail
    from core.product_release_dossiers import _read_pulse_packet

    # Never auto-attach an unreviewed finding directly onto a dossier locked by a binding
    # human review: resolve_saved_release_finding() skips binding-reviewed dossiers, so
    # new sources must resolve on their own dossier first before any reconciliation/merge.
    if binding_review(dossier) is not None:
        return False

    wanted_version = (finding.get("version") or "").strip().casefold()
    wanted_variant = (finding.get("variant") or "").strip().casefold()
    wanted_category = finding.get("category") or None
    wanted_novelty = finding.get("novelty") or None
    if wanted_novelty == "availability_update" and dossier.first_seen_at is not None:
        post_created = getattr(post, "created_at", None)
        post_fetched = getattr(post, "fetched_at", None)
        ref_time = post_created or post_fetched or timezone.now()
        # Compare in matching clock domains: post.created_at against earliest source post.created_at,
        # OR post.fetched_at against dossier.first_seen_at (prevents backlog clock-skew misses, U3).
        dossier_post_created = (
            dossier.sources.filter(post__created_at__isnull=False)
            .order_by("post__created_at")
            .values_list("post__created_at", flat=True)
            .first()
        )
        within_post_window = (
            post_created is not None
            and dossier_post_created is not None
            and abs((post_created - dossier_post_created).total_seconds()) <= 72 * 3600
        )
        within_fetch_window = (
            abs(((post_fetched or ref_time) - dossier.first_seen_at).total_seconds()) <= 72 * 3600
            or abs((ref_time - dossier.first_seen_at).total_seconds()) <= 72 * 3600
        )
        if not (within_post_window or within_fetch_window):
            return False

    brand_confirmed = False
    if dossier.current_review_id:
        det = ProductReleaseDetail.objects.filter(review_id=dossier.current_review_id).select_related("product").first()
        if det:
            if det.version_label and wanted_version and det.version_label.strip().casefold() != wanted_version:
                return False
            if det.variant and wanted_variant and det.variant.strip().casefold() != wanted_variant:
                return False
            # Only treat det_brand as authoritative when the review actually bound a Product
            # with a brand (provisional intake reviews have product_key=None and det_brand=None).
            det_brand = det.product.brand_id if det.product_id else None
            if det_brand is not None:
                if strict_brand and brand_id is None:
                    return False
                if brand_id:
                    if not same_company_brands(det_brand, brand_id):
                        return False
                    brand_confirmed = True

    anchors = list(
        EventDossierClaim.objects.filter(
            event_dossier_source__event_dossier=dossier,
            scope_key__startswith="pulse-finding-v1:",
            claim_kind_reference__code__in=("release_report", "release_signal"),
        ).select_related("source_archive")[:20]
    )
    # Never auto-attach an availability_update onto a dossier that has no pulse-finding
    # availability_update anchor (e.g., a legacy or confirmed launch dossier), since
    # resolve_saved_release_finding skips binding-reviewed dossiers and updates stay distinct
    # from launches.
    if wanted_novelty == "availability_update" and not anchors:
        return False
    has_update_anchor = False
    for anc in anchors:
        try:
            other = _read_pulse_packet(anc)["finding"]
        except ValueError:
            continue
        other_ver = (other.get("version") or "").strip().casefold()
        other_var = (other.get("variant") or "").strip().casefold()
        other_cat = other.get("category") or None
        other_brand = other.get("brand_id") or anc.reported_brand_id or None
        other_novelty = other.get("novelty") or None
        if other_novelty == "availability_update":
            has_update_anchor = True
        if wanted_novelty == "availability_update" and other_novelty in {"new_release", "historical_release"}:
            return False
        if wanted_novelty in {"new_release", "historical_release"} and other_novelty == "availability_update":
            return False
        # Only reject on version/variant conflict when BOTH sides explicitly state a
        # non-empty value and disagree (avoids splitting identical names like Qwen4-35B-A3B
        # when one LLM call fills version="4" and another leaves version=None, U3).
        if wanted_version and other_ver and wanted_version != other_ver:
            return False
        if wanted_variant and other_var and wanted_variant != other_var:
            return False
        if wanted_category and other_cat and wanted_category != other_cat:
            return False
        if strict_brand and brand_id is None and other_brand is not None:
            return False
        if brand_id and other_brand:
            if not same_company_brands(brand_id, other_brand):
                return False
            brand_confirmed = True
    if wanted_novelty == "availability_update" and not has_update_anchor:
        return False
    if strict_brand and brand_id is not None and not brand_confirmed:
        return False
    return True


def _pick_canonical_dossier(dossiers):
    """Deterministically select the single canonical EventDossier among active compatible matches."""
    from django.db.models import Count

    from core.event_dossiers import binding_review
    from core.models import EventDossier

    ids = [d.pk for d in dossiers]
    source_counts = dict(
        EventDossier.objects.filter(pk__in=ids)
        .annotate(src_count=Count("sources", distinct=True))
        .values_list("pk", "src_count")
    )
    dossiers.sort(key=lambda d: (
        not bool(binding_review(d)),
        d.current_review_id is None,
        -(source_counts.get(d.pk, 0)),
        d.first_seen_at,
        str(d.pk),
    ))
    return dossiers[0].pk


def find_existing_release_dossier(
    finding,
    *,
    post=None,
    brand_id=None,
):
    """Exhaustive DB-only Smart-Matcher search for an existing active ``product_release``
    EventDossier BEFORE creating a new EventDossier for a release or update finding.

    Searches:
    1. Catalog ``Product`` matches (including same-company brands, canonical branded products
       over community mirrors, unbranded dossied products like ``Kimi K3.1 Pro``,
       ``category="other"`` tools like ``MFlashKV``/``Qwen Code``, and brand-prefixed suffixes
       like ``Haiku 5.5`` -> ``Claude Haiku 5.5``), then their active compatible ``EventDossier``s
       ordered newest-first so >25 historical dossiers cannot hide a recent compatible one.
    2. Active name-matched ``EventDossier``s even when no catalog ``Product`` exists yet
       (exact normalized key across all time for distinctive product names, plus a strict
       72-hour exact-name + brand-isolated collapse for bare brand/token waves such as
       ``Muse``, ``M4``, or ``Qwen``).

    Returns the canonical existing ``EventDossier`` UUID if conclusively found, or ``None``
    when the finding should intentionally create a new ``EventDossier``. Pure junk posts
    return ``None`` so they are rejected downstream rather than polluting an existing dossier.
    """
    from datetime import timedelta
    from types import SimpleNamespace

    from django.db.models import Exists, OuterRef, Q, Subquery
    from django.utils import timezone

    from core.models import EventDossier, EventDossierClaim, EventDossierIntakeDecision, Product, ProductReleaseDetail
    from core.product_identity import _norm_offering_key, looks_like_product_name
    from core.product_release_reviews import _is_sentence_like_name, non_release_intake_reason

    name = (finding.get("observed_name") or "").strip()
    if not name or _is_sentence_like_name(name):
        return None
    if post is not None:
        # Never attach pure junk (stock alerts, spam roundups, NSFW listicles) to a real dossier.
        first_assertion = (finding.get("assertions") or [{}])[0]
        probe_anchor = SimpleNamespace(
            assertion_text=first_assertion.get("assertion_text") or name,
            event_dossier_source=SimpleNamespace(post=post),
        )
        if non_release_intake_reason(probe_anchor, finding, product=None):
            return None

    eff_brand = brand_id or finding.get("brand_id") or None
    eff_finding = {**finding, "brand_id": eff_brand}
    ref_time = getattr(post, "created_at", None) or getattr(post, "fetched_at", None) or timezone.now()
    fetch_time = getattr(post, "fetched_at", None) or ref_time
    is_update = (finding.get("novelty") or None) == "availability_update"

    latest_outcome = EventDossierIntakeDecision.objects.filter(
        event_dossier_id=OuterRef("pk")
    ).order_by("-recorded_at", "-pk").values("outcome")[:1]
    base_qs = (
        EventDossier.objects.filter(
            event_kind_reference__code="product_release",
            merged_into__isnull=True,
        )
        .annotate(latest_outcome=Subquery(latest_outcome))
        .filter(
            Q(latest_outcome__isnull=True)
            | ~Q(latest_outcome__in=("non_release", "scam", "superseded"))
        )
    )
    window_72h = (ref_time - timedelta(hours=72), ref_time + timedelta(hours=72))
    fetch_window_72h = (fetch_time - timedelta(hours=72), fetch_time + timedelta(hours=72))
    window_72h_q = (
        Q(first_seen_at__range=window_72h)
        | Q(first_seen_at__range=fetch_window_72h)
        | Q(sources__post__created_at__range=window_72h)
    )

    # Pass 1: Exhaustive catalog Product lookup via Smart-Matcher.
    # Never gate Pass 1 on looks_like_product_name(): existing catalog Products such as
    # category='other' tools (MFlashKV, Qwen Code) or brand-qualified bare tokens (M4) must
    # reuse their canonical Product dossier instead of minting duplicates.
    matched = identify_product(
        name,
        finding=eff_finding,
        post=post,
        allow_existing_dossier_match=True,
    )
    if matched.status == "matched" and matched.product_id is not None:
        product = Product.objects.filter(pk=matched.product_id).exclude(disabled=True).first()
        if product is not None:
            has_product_claim = Exists(
                EventDossierClaim.objects.filter(
                    event_dossier_source__event_dossier_id=OuterRef("pk"),
                    reported_product_id=product.pk,
                )
            )
            prod_qs = base_qs.filter(
                has_product_claim
                | Q(current_review__product_release__product_id=product.product_key)
            ).select_related("current_review")
            if is_update:
                cand_dossiers = list(
                    prod_qs.filter(window_72h_q)
                    .distinct()
                    .order_by("-first_seen_at", "-created_at", "-pk")[:25]
                )
            else:
                recent = list(prod_qs.order_by("-first_seen_at", "-created_at", "-pk")[:25])
                seen_ids = {d.pk for d in recent}
                reviewed = [
                    d
                    for d in prod_qs.filter(current_review__isnull=False)
                    .order_by("-first_seen_at", "-pk")[:5]
                    if d.pk not in seen_ids
                ]
                cand_dossiers = reviewed + recent
            # If a binding-reviewed canonical dossier already exists for this Product
            # (with no version/variant conflict), do NOT consolidate new_release posts
            # onto a second unreviewed shadow dossier (source_count > 1), because P2
            # reconciliation refuses to merge consolidated unreviewed new_release dossiers
            # into a binding-reviewed target. Returning None keeps each incoming post as a
            # single-post dossier that P2 merges cleanly into the reviewed dossier.
            from core.event_dossiers import binding_review as _binding_review

            if not is_update and any(_binding_review(d) is not None for d in cand_dossiers):
                return None
            compatible = [d for d in cand_dossiers if _dossier_is_compatible(d, finding, eff_brand, post=post)]
            if compatible:
                return _pick_canonical_dossier(compatible)

    # Pass 2a: Active uncataloged EventDossiers by exact normalized offering key (no 14-day cutoff)
    # for distinctive product names. Exclude bare tokens, bare brand/company labels, and plain
    # single-word unversioned names (e.g. "Qwen", "Muse", "Wan") so they always route through
    # Pass 2b's 72h rolling window and strict brand isolation.
    from core.product_aliases import is_bare_brand_or_company_label
    from core.product_identity import _NAME_STOPWORDS, _distinctive_token

    tokens = name.split()
    is_single_plain_word = (
        len(tokens) == 1
        and not any(c.isdigit() for c in name)
        and not any(c in name for c in "-_/.")
        and not (any(c.islower() for c in name) and any(c.isupper() for c in name[1:]))
    )
    distinctive = (
        looks_like_product_name(name, eff_finding)
        and not is_bare_token(name)
        and not is_bare_brand_or_company_label(name)
        and not is_single_plain_word
    )
    if distinctive:
        import hashlib
        from django.db import connection as _db_conn
        from django.db.models import CharField, Func
        from django.db.models.functions import Upper

        wanted_key = _norm_offering_key(name, brand_id=eff_brand)
        first_token = re.split(r"[\s\-/:]+", name, maxsplit=1)[0]
        probe = first_token if len(first_token) >= 4 else first_token
        if wanted_key and len(probe) >= 3:
            # Query exact MD5(Upper(assertion_text)) first (uses idx_ed_claim_pulse_name_hash)
            # so >30 newer sibling brand dossiers (e.g. other Qwen models) cannot hide exact matches (U3).
            if _db_conn.vendor == "postgresql":
                exact_md5 = hashlib.md5(name.upper().encode("utf-8")).hexdigest()
                exact_name_claim = Exists(
                    EventDossierClaim.objects.annotate(
                        _name_hash=Func(Upper("assertion_text"), function="MD5", output_field=CharField())
                    ).filter(
                        event_dossier_source__event_dossier_id=OuterRef("pk"),
                        scope_key__startswith="pulse-name-v1:",
                        _name_hash=exact_md5,
                        assertion_text__iexact=name,
                    )
                )
            else:
                exact_name_claim = Exists(
                    EventDossierClaim.objects.filter(
                        event_dossier_source__event_dossier_id=OuterRef("pk"),
                        scope_key__startswith="pulse-name-v1:",
                        assertion_text__iexact=name,
                    )
                )
            exact_qs = base_qs.filter(
                exact_name_claim | Q(current_review__product_release__observed_name__iexact=name)
            ).select_related("current_review")
            if is_update:
                exact_qs = exact_qs.filter(window_72h_q).distinct()
            name_dossiers = list(exact_qs.order_by("-first_seen_at", "-created_at", "-pk")[:40])
            seen_nd = {d.pk for d in name_dossiers}
            if len(name_dossiers) < 40:
                short_probe = first_token[:4] if len(first_token) >= 4 else first_token
                has_name_claim = Exists(
                    EventDossierClaim.objects.filter(
                        event_dossier_source__event_dossier_id=OuterRef("pk"),
                        scope_key__startswith="pulse-name-v1:",
                        assertion_text__icontains=short_probe,
                    )
                )
                name_qs = base_qs.filter(
                    has_name_claim
                    | Q(current_review__product_release__observed_name__icontains=short_probe)
                ).select_related("current_review")
                if is_update:
                    name_qs = name_qs.filter(window_72h_q).distinct()
                for d in name_qs.order_by("-first_seen_at", "-created_at", "-pk")[:80]:
                    if d.pk not in seen_nd:
                        seen_nd.add(d.pk)
                        name_dossiers.append(d)
            # Batch-fetch pulse-name claims and reviewed observed_names to avoid N+1 queries.
            cand_ids = [d.pk for d in name_dossiers]
            names_by_dossier = {}
            if cand_ids:
                for did, text in EventDossierClaim.objects.filter(
                    event_dossier_source__event_dossier_id__in=cand_ids,
                    scope_key__startswith="pulse-name-v1:",
                ).values_list("event_dossier_source__event_dossier_id", "assertion_text"):
                    bucket = names_by_dossier.setdefault(did, set())
                    if len(bucket) < 15:
                        bucket.add(text)
                rev_ids = [d.current_review_id for d in name_dossiers if d.current_review_id]
                obs_by_rev = dict(
                    ProductReleaseDetail.objects.filter(review_id__in=rev_ids).values_list(
                        "review_id", "observed_name"
                    )
                ) if rev_ids else {}
            else:
                obs_by_rev = {}
            from core.event_dossiers import binding_review as _binding_review

            exact_dossiers = []
            for dossier in name_dossiers:
                names_seen = set(names_by_dossier.get(dossier.pk, ()))
                obs = obs_by_rev.get(dossier.current_review_id)
                if obs:
                    names_seen.add(obs)
                if not any(
                    _norm_offering_key(cand, brand_id=eff_brand) == wanted_key
                    or _norm_offering_key(cand) == wanted_key
                    for cand in names_seen
                ):
                    continue
                if not is_update and _binding_review(dossier) is not None:
                    return None
                if not _dossier_is_compatible(dossier, finding, eff_brand, post=post):
                    continue
                exact_dossiers.append(dossier)
            if exact_dossiers:
                return _pick_canonical_dossier(exact_dossiers)

    # Pass 2b: Bare brand names (Muse, Qwen, Wan), brand-qualified short bare tokens (M4, H3),
    # and short proper-name uncataloged offerings: collapse exact case-insensitive matches
    # within a strict 72h rolling window and strict brand isolation while rejecting generic
    # lowercase prose descriptions ("new AI model", "coding agent", "recipe").
    content_tokens = [
        t for t in tokens if t.lower().strip("'\"()[]{},.:;!?") not in _NAME_STOPWORDS
    ]
    is_proper_short_name = (
        bool(content_tokens)
        and _distinctive_token(tokens[0])
        and all(_distinctive_token(t) for t in content_tokens)
    )
    if (
        1 <= len(tokens) <= 3
        and 2 <= len(name) <= 40
        and (
            (is_bare_token(name) and bool(eff_brand))
            or is_bare_brand_or_company_label(name)
            or is_proper_short_name
        )
    ):
        import hashlib
        from django.db import connection
        from django.db.models import CharField, Func
        from django.db.models.functions import Upper

        name_filter = Q(assertion_text__iexact=name)
        if connection.vendor == "postgresql":
            name_md5 = hashlib.md5(name.upper().encode("utf-8")).hexdigest()
            exact_qs = EventDossierClaim.objects.annotate(
                _name_hash=Func(Upper("assertion_text"), function="MD5", output_field=CharField())
            ).filter(
                event_dossier_source__event_dossier_id=OuterRef("pk"),
                scope_key__startswith="pulse-name-v1:",
                _name_hash=name_md5,
                assertion_text__iexact=name,
            )
        else:
            exact_qs = EventDossierClaim.objects.filter(
                name_filter,
                event_dossier_source__event_dossier_id=OuterRef("pk"),
                scope_key__startswith="pulse-name-v1:",
            )
        has_exact_name = Exists(exact_qs)
        bare_dossiers = list(
            base_qs.filter(
                has_exact_name,
                window_72h_q,
            )
            .distinct()
            .select_related("current_review")
            .order_by("-first_seen_at", "-created_at", "-pk")[:30]
        )
        compatible_bare = [
            d
            for d in bare_dossiers
            if _dossier_is_compatible(d, finding, eff_brand, post=post, strict_brand=True)
        ]
        if compatible_bare:
            return _pick_canonical_dossier(compatible_bare)
    return None


_SIBLING_DESC_CODE_OR_VERSION_RE = re.compile(
    r"(?<![0-9A-Za-z])(?:v?\d+(?:\.\d+)*[a-z]?|[A-Za-z]{1,2}-?\d+(?:\.\d+)*[A-Za-z]?)(?![0-9A-Za-z])",
    re.IGNORECASE,
)
_SIBLING_DESC_SKIP_CATEGORIES = frozenset({None, "", "other", "unknown"})


_SIBLING_ANCHOR_LIMIT = 100


def _is_unnamed_description_for_sibling(name, *, brand_id, finding):
    """True only for genuine multi-word prose descriptions (e.g. 'new AI model for car crash simulation'),
    never for distinct named models, single tokens, versioned codes, or brand/company names."""
    from core.models import Brand, BrandDiscoveryCandidateToken
    from core.product_aliases import _variant_quant_tokens, is_bare_brand_or_company_label
    from core.product_identity import looks_like_product_name

    trimmed = " ".join((name or "").split())
    if not trimmed or not brand_id:
        return False
    if (finding.get("category") or None) in _SIBLING_DESC_SKIP_CATEGORIES:
        return False
    tokens = trimmed.split()
    if len(tokens) < 2:
        return False
    if is_bare_token(trimmed):
        return False
    if _SIBLING_DESC_CODE_OR_VERSION_RE.search(trimmed):
        return False
    if len(tokens) <= 3 and _variant_quant_tokens(trimmed, brand_id=brand_id):
        return False
    finding_ctx = {**finding, "brand_id": brand_id}
    if looks_like_product_name(trimmed, finding_ctx):
        return False
    if is_bare_brand_or_company_label(trimmed):
        return False
    if BrandDiscoveryCandidateToken.objects.filter(form__iexact=trimmed).exists():
        return False
    lead = tokens[0].strip(".,:;!?()[]{}\"'`")
    if len(lead) >= 3:
        lead_brands = list(
            Brand.objects.filter(is_sentinel=False)
            .filter(
                Q(nickname__iexact=lead)
                | Q(display_name__iexact=lead)
                | Q(display_name_en__iexact=lead)
            )
            .values_list("nickname", flat=True)[:2]
        )
        if lead_brands:
            # A 2-word '<brand> <token>' phrase (e.g. 'minimax code', 'google minis') is a
            # lowercase proper offering name, never an unnamed prose description.
            if len(tokens) == 2 or not any(same_company_brands(b, brand_id) for b in lead_brands):
                return False
    return True


def _sibling_anchors_bounded(
    brand_id,
    category,
    around=None,
    *,
    window_start=None,
    window_end=None,
    exclude_dossier=None,
    exclude_post_id=None,
    limit: int = _SIBLING_ANCHOR_LIMIT,
):
    """Fetch same-brand/category pulse finding anchors in the window with truncation detection."""
    from core.models import EventDossierClaim
    from core.product_release_dossiers import _read_pulse_packet

    start = window_start if window_start is not None else around - SIBLING_WINDOW
    end = window_end if window_end is not None else around + SIBLING_WINDOW
    rows = EventDossierClaim.objects.filter(
        scope_key__startswith="pulse-finding-v1:",
        extraction_version__startswith="pulse-classified-findings-v1:",
        reported_brand_id=brand_id,
        event_dossier_source__post__isnull=False,
        event_dossier_source__post__created_at__range=(start, end),
        event_dossier_source__event_dossier__merged_into__isnull=True,
    ).select_related(
        "event_dossier_source__post",
        "event_dossier_source__event_dossier",
        "event_dossier_source__event_dossier__current_review",
        "source_archive",
    )
    if exclude_dossier is not None:
        rows = rows.exclude(event_dossier_source__event_dossier_id=exclude_dossier)
    if exclude_post_id is not None:
        rows = rows.exclude(event_dossier_source__post_id=exclude_post_id)
    # Walk newest claims first on idx_ed_claim_finding_brand_rec instead of scanning from oldest history.
    fetched = list(rows.order_by("-recorded_at", "-pk")[: limit + 1])
    truncated = len(fetched) > limit
    anchors = []
    for claim in fetched[:limit]:
        try:
            packet = _read_pulse_packet(claim)
        except ValueError:
            continue
        if packet["finding"].get("category") == category:
            anchors.append((claim, packet))
    return anchors, truncated


def _sibling_anchors(brand_id, category, around, *, exclude_dossier=None, exclude_post_id=None):
    """Pulse finding anchors on the same brand and category inside the sibling window."""
    anchors, _ = _sibling_anchors_bounded(
        brand_id,
        category,
        around,
        exclude_dossier=exclude_dossier,
        exclude_post_id=exclude_post_id,
    )
    yield from anchors


def _batch_resolved_anchor_products(claim_packets):
    """Resolve anchor -> product_id in bulk (<=3 SQL queries) matching ``_resolved_anchor_product``."""
    from core.event_dossiers import binding_review
    from core.models import EventDossierClaim, EventDossierReviewClaim, ProductReleaseDetail

    if not claim_packets:
        return {}
    review_ids = set()
    claim_pks = []
    review_by_claim = {}
    for claim, _packet in claim_packets:
        dossier = claim.event_dossier_source.event_dossier
        review = binding_review(dossier)
        review_by_claim[claim.pk] = review
        if review is not None and review.review_state == "confirmed":
            review_ids.add(review.pk)
            claim_pks.append(claim.pk)

    details_by_review = {}
    dispositions = {}
    if review_ids:
        for row in ProductReleaseDetail.objects.filter(review_id__in=review_ids).values(
            "review_id", "product__id", "version_label", "variant"
        ):
            details_by_review[row["review_id"]] = row
        for review_id, claim_id, disposition in EventDossierReviewClaim.objects.filter(
            review_id__in=review_ids, claim_id__in=claim_pks
        ).values_list("review_id", "claim_id", "disposition"):
            dispositions[(review_id, claim_id)] = disposition

    need_self_identity = []
    resolved = {}
    expected_reviewed = {}
    for claim, packet in claim_packets:
        review = review_by_claim[claim.pk]
        if review is not None:
            if review.review_state != "confirmed":
                resolved[claim.pk] = None
                continue
            detail = details_by_review.get(review.pk)
            if detail is None:
                resolved[claim.pk] = None
                continue
            finding = packet["finding"]
            if any(
                detail[field] and finding.get(source)
                and detail[field].casefold() != finding[source].casefold()
                for field, source in (("version_label", "version"), ("variant", "variant"))
            ):
                resolved[claim.pk] = None
                continue
            reviewed_product = detail["product__id"]
            disp = dispositions.get((review.pk, claim.pk))
            if disp == "accepted":
                resolved[claim.pk] = reviewed_product
                continue
            if disp is not None:
                resolved[claim.pk] = None
                continue
            expected_reviewed[claim.pk] = reviewed_product
        need_self_identity.append(claim)

    if need_self_identity:
        source_ids = {c.event_dossier_source_id for c in need_self_identity}
        scope_keys = {
            "pulse-self-identity-v1:" + c.scope_key.removeprefix("pulse-finding-v1:")
            for c in need_self_identity
        }
        ids_by_tuple: dict[tuple, set[int]] = {}
        for src_id, arch_id, scope_key, pid in EventDossierClaim.objects.filter(
            event_dossier_source_id__in=source_ids,
            scope_key__in=scope_keys,
            extraction_version="pulse-product-identity-v1",
            reported_product__isnull=False,
        ).values_list("event_dossier_source_id", "source_archive_id", "scope_key", "reported_product_id"):
            ids_by_tuple.setdefault((src_id, arch_id, scope_key), set()).add(pid)
        for claim in need_self_identity:
            key = "pulse-self-identity-v1:" + claim.scope_key.removeprefix("pulse-finding-v1:")
            ids = ids_by_tuple.get((claim.event_dossier_source_id, claim.source_archive_id, key), set())
            pid = next(iter(ids)) if len(ids) == 1 else None
            if claim.pk in expected_reviewed and pid != expected_reviewed[claim.pk]:
                pid = None
            resolved[claim.pk] = pid
    return resolved


def identify_description(dossier, anchor, finding):
    """AE5: a description on brand B is an observed alias of B's one named sibling release."""
    from core.product_identity import looks_like_product_name
    from core.models import Product

    name = finding.get("observed_name") or ""
    brand_id = finding.get("brand_id") or (anchor.reported_brand_id if anchor is not None else None)
    post = anchor.event_dossier_source.post
    if (
        not name
        or not brand_id
        or post is None
        or post.created_at is None
        or not _is_unnamed_description_for_sibling(name, brand_id=brand_id, finding=finding)
    ):
        return None
    anchors, truncated = _sibling_anchors_bounded(
        brand_id,
        finding.get("category"),
        post.created_at,
        exclude_dossier=dossier.pk,
        exclude_post_id=post.pk,
    )
    if truncated:
        # Cannot prove uniqueness of "the one named sibling" on a truncated window.
        return None
    named_siblings = []
    for claim, packet in anchors:
        sibling = packet["finding"]
        sib_brand = sibling.get("brand_id") or claim.reported_brand_id or brand_id
        if looks_like_product_name(sibling.get("observed_name") or "", {**sibling, "brand_id": sib_brand}):
            named_siblings.append((claim, packet))
    resolved_map = _batch_resolved_anchor_products(named_siblings)
    products = {}
    for claim, _packet in named_siblings:
        product_id = resolved_map.get(claim.pk)
        if product_id:
            products.setdefault(product_id, []).append(str(claim.pk))
    if len(products) != 1:
        return None
    product_id, claims = next(iter(products.items()))
    product = Product.objects.filter(pk=product_id).first()
    if product is None or not product.brand_id or not same_company_brands(product.brand_id, brand_id):
        return None
    return product, f"observed alias of the one named {brand_id} sibling finding ({', '.join(claims)}) inside {SIBLING_WINDOW}"


def link_identified_product(dossier, anchor, finding, product, reason, *, record_alias: bool = True):
    """Record the link as the identity claim that every anchor reader already trusts."""
    from core.event_dossiers import add_claim

    identity = add_claim(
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
    post = anchor.event_dossier_source.post if anchor.event_dossier_source.post_id else None
    if record_alias and post is not None and not finding.get("alias_evidence"):
        from core.product_aliases import record_runtime_observed_alias

        record_runtime_observed_alias(
            product,
            finding.get("observed_name"),
            post=post,
            anchor_claim=anchor,
            finding=finding,
        )
    return identity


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
        return product, link_identified_product(
            dossier, anchor, finding, product, reason, record_alias=False
        )
    return None


def link_sibling_descriptions(product, anchor, finding):
    """When a named finding resolves, link earlier descriptions of it on the same brand (AE5).

    A description that arrived first resolved to nothing; the named sibling now explains
    it. Each linked dossier gets its identity claim and a superseding intake conclusion.
    """
    from celery.exceptions import SoftTimeLimitExceeded

    from core.product_identity import looks_like_product_name
    from core.product_release_pipeline import canonical_dossier
    from core.product_release_reviews import ensure_post_product_edge, record_intake_conclusion

    brand_id = finding.get("brand_id") or anchor.reported_brand_id
    post = anchor.event_dossier_source.post
    if (
        not brand_id
        or post is None
        or post.created_at is None
        or not product.brand_id
        or not same_company_brands(product.brand_id, brand_id)
    ):
        return []
    own = (
        anchor.event_dossier_source.event_dossier
        if anchor.event_dossier_source.event_dossier.merged_into_id is None
        else canonical_dossier(anchor.event_dossier_source.event_dossier_id)
    )
    siblings, siblings_truncated = _sibling_anchors_bounded(
        brand_id,
        finding.get("category"),
        post.created_at,
        exclude_dossier=own.pk,
        exclude_post_id=post.pk,
    )
    if not siblings:
        return []
    resolved_map = _batch_resolved_anchor_products(siblings)
    # Build O(S) view of resolved named siblings in the window around this anchor.
    # Each tuple stores (created_at, claim_id_str, post_id, dossier_id).
    named_products: dict[int, list[tuple[datetime, str, str, object]]] = {}
    seen_named_claims: set[str] = set()
    if looks_like_product_name(finding.get("observed_name") or "", {**finding, "brand_id": brand_id}):
        named_products.setdefault(product.pk, []).append((post.created_at, str(anchor.pk), post.pk, own.pk))
        seen_named_claims.add(str(anchor.pk))
    for claim, packet in siblings:
        pid = resolved_map.get(claim.pk)
        if not pid:
            continue
        sib = packet["finding"]
        sib_brand = sib.get("brand_id") or claim.reported_brand_id or brand_id
        sib_post = claim.event_dossier_source.post
        if sib_post is not None and sib_post.created_at is not None and looks_like_product_name(
            sib.get("observed_name") or "", {**sib, "brand_id": sib_brand}
        ):
            cid_str = str(claim.pk)
            if cid_str not in seen_named_claims:
                seen_named_claims.add(cid_str)
                named_products.setdefault(pid, []).append(
                    (sib_post.created_at, cid_str, sib_post.pk, claim.event_dossier_source.event_dossier_id)
                )

    # Identify unresolved unnamed-description candidates that pass local uniqueness; if any have
    # timestamps outside ±1s of post.created_at, verify their full ±SIBLING_WINDOW flanks in ONE
    # batched DB lookup instead of O(U * D) identify_description calls.
    unresolved_desc_candidates = []
    if not siblings_truncated:
        for claim, packet in siblings:
            sibling = packet["finding"]
            name = (sibling.get("observed_name") or "").strip()
            sib_post = claim.event_dossier_source.post
            if (
                name
                and resolved_map.get(claim.pk) is None
                and sib_post is not None
                and sib_post.created_at is not None
                and _is_unnamed_description_for_sibling(name, brand_id=brand_id, finding=sibling)
            ):
                unresolved_desc_candidates.append((claim, packet, sib_post))

    flank_truncated = False
    if unresolved_desc_candidates:
        min_ts = min(sp.created_at for _, _, sp in unresolved_desc_candidates)
        max_ts = max(sp.created_at for _, _, sp in unresolved_desc_candidates)
        left_start, left_end = min_ts - SIBLING_WINDOW, post.created_at - SIBLING_WINDOW
        right_start, right_end = post.created_at + SIBLING_WINDOW, max_ts + SIBLING_WINDOW
        flank_anchors = []
        if left_start < left_end:
            left_rows, left_trunc = _sibling_anchors_bounded(
                brand_id, finding.get("category"),
                window_start=left_start, window_end=left_end,
            )
            flank_anchors.extend(left_rows)
            flank_truncated = flank_truncated or left_trunc
        if right_start < right_end:
            right_rows, right_trunc = _sibling_anchors_bounded(
                brand_id, finding.get("category"),
                window_start=right_start, window_end=right_end,
            )
            flank_anchors.extend(right_rows)
            flank_truncated = flank_truncated or right_trunc
        if flank_anchors and not flank_truncated:
            flank_named = []
            for fclaim, fpacket in flank_anchors:
                fsib = fpacket["finding"]
                fbrand = fsib.get("brand_id") or fclaim.reported_brand_id or brand_id
                if looks_like_product_name(fsib.get("observed_name") or "", {**fsib, "brand_id": fbrand}):
                    flank_named.append((fclaim, fpacket))
            flank_resolved = _batch_resolved_anchor_products(flank_named)
            for fclaim, _fpacket in flank_named:
                pid = flank_resolved.get(fclaim.pk)
                fpost = fclaim.event_dossier_source.post
                cid_str = str(fclaim.pk)
                if pid and fpost is not None and fpost.created_at is not None and cid_str not in seen_named_claims:
                    seen_named_claims.add(cid_str)
                    named_products.setdefault(pid, []).append(
                        (fpost.created_at, cid_str, fpost.pk, fclaim.event_dossier_source.event_dossier_id)
                    )

    desc_candidate_pks = {claim.pk for claim, _, _ in unresolved_desc_candidates}
    linked = []
    for claim, packet in siblings:
        sibling = packet["finding"]
        name = (sibling.get("observed_name") or "").strip()
        if not name or resolved_map.get(claim.pk) is not None:
            continue
        dossier = (
            claim.event_dossier_source.event_dossier
            if claim.event_dossier_source.event_dossier.merged_into_id is None
            else canonical_dossier(claim.event_dossier_source.event_dossier_id)
        )
        sib_post = claim.event_dossier_source.post
        reason = None
        is_description_link = False
        if claim.pk in desc_candidate_pks and not siblings_truncated and not flank_truncated:
            in_window: dict[int, list[str]] = {}
            for pid, entries in named_products.items():
                for ts, cid, p_id, d_id in entries:
                    if (
                        p_id != sib_post.pk
                        and d_id != dossier.pk
                        and abs(ts - sib_post.created_at) <= SIBLING_WINDOW
                    ):
                        in_window.setdefault(pid, []).append(cid)
            if len(in_window) == 1 and product.pk in in_window:
                reason = (
                    f"observed alias of the one named {brand_id} sibling finding "
                    f"({', '.join(in_window[product.pk])}) inside {SIBLING_WINDOW}"
                )
                is_description_link = True
        elif (
            claim.pk not in desc_candidate_pks
            and not _is_unnamed_description_for_sibling(name, brand_id=brand_id, finding=sibling)
            and (product.display_name or "").strip().casefold() == name.casefold()
        ):
            reason = f"exact name match to sibling Product {product.pk} ({product.display_name}) on brand {brand_id}"
        if reason is None:
            continue
        with transaction.atomic():
            identity = link_identified_product(
                dossier, claim, sibling, product, reason, record_alias=not is_description_link
            )
            ensure_post_product_edge(
                post=claim.event_dossier_source.post, product=product, finding=sibling, anchor=claim,
                policy_version=IDENTITY_VERSION,
            )
            record_intake_conclusion(dossier=dossier, anchor=claim, finding=sibling, product=product,
                                     identity_claim=identity)
        try:
            triage_and_schedule(dossier, claim, sibling, product)
        except SoftTimeLimitExceeded:
            raise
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
    from core.product_release_acquisition import (
        compatible_hf_name_search_gap_reason,
        link_claim_to_job,
    )

    now = now or timezone.now()
    term = search_term(finding, product, anchor=anchor)
    if not term:
        return None, None
    _, stated = expected_open_weights(dossier, finding, product=product, anchor=anchor)
    due = recheck_due_at(anchor, stated, now=now)
    key = digest(["release-hf-name-search-v1", term])
    job_key = SEARCH_JOB_PREFIX + key
    with transaction.atomic():
        hf_source = models.DataSource.objects.select_for_update().get(pk="hf")
        gap_reason = compatible_hf_name_search_gap_reason(
            job_key=job_key, target_key=key, term=term
        )
        job = register_job(
            job_key=job_key,
            source=hf_source,
            purpose="content", operation="release_acquisition", mode="manual",
            definition={"version": 2, "options": {}},
            settings={
                "owner_kind": "source", "schedule_kind": "manual", "schedule_driver": "manual",
                "max_requests": 3, "max_bytes": 1048576, "max_seconds": 30, "max_items": 10,
            },
            targets=[{
                "target_key": key, "native_identifier": term, "target_kind": "model",
                "target_role": "name_search", "resolution_state": "unresolved",
                "gap_reason": gap_reason,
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
    from celery.exceptions import SoftTimeLimitExceeded

    try:
        if product is not None:
            link_sibling_descriptions(product, anchor, finding)
        return triage_and_schedule(dossier, anchor, finding, product)
    except SoftTimeLimitExceeded:
        raise
    except Exception:  # noqa: BLE001 - identity must not fail because a follow-up did
        logger.exception("Smart-Matcher follow-up failed for dossier %s", dossier.pk)
        return None
