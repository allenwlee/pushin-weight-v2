"""Unified read-only lookup and guarded writeback boundary for product identifiers and aliases.

Physical canonical identifiers stay on ``products`` and ``source_subject_mappings``;
non-canonical aliases live in ``product_aliases`` with witness rows in ``product_alias_evidence``.
All product-identity readers query ``product_lookup_identifiers`` through this module, and all
writers record aliases through the atomic upsert helpers defined here.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone

from core.models import (
    Brand,
    BrandDiscoveryCandidateToken,
    Company,
    EventDossierClaim,
    EventDossierIntakeDecision,
    Post,
    Product,
    ProductAlias,
    ProductAliasEvidence,
    SourceSubjectMapping,
)

MAX_NORMALIZED_LENGTH = 256
MAX_RUNTIME_OBSERVED_LENGTH = 64

_WS_STRIP = " \t\r\n\f\v\u00a0\u3000"
_TRUST_RANK = {
    ProductAlias.TrustStatus.OBSERVED: 1,
    ProductAlias.TrustStatus.CORROBORATED: 2,
    ProductAlias.TrustStatus.CONFIRMED: 3,
}
_REJECTED_DOSSIER_OUTCOMES = frozenset({"non_release", "scam", "superseded"})
_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")
_VERSION_OR_SIZE_TOKEN_RE = re.compile(
    r"^(?:v?\d+(?:\.\d+)*[a-z]?|\d+(?:\.\d+)?[bmk](?:-a\d+(?:\.\d+)?[bmk])?)$",
    re.IGNORECASE,
)
_GENERIC_TIER_STEMS = frozenset(
    {
        "flash",
        "pro",
        "mini",
        "max",
        "air",
        "lite",
        "nano",
        "ultra",
        "coder",
        "plus",
        "turbo",
        "preview",
        "exp",
        "experimental",
        "instruct",
        "chat",
        "base",
        "reasoning",
        "thinking",
        "vision",
        "audio",
        "omni",
        "code",
        "fast",
        "small",
        "medium",
        "large",
        "xl",
    }
)
_VARIANT_QUANT_RE = re.compile(
    r"(?<![0-9A-Za-z])(?:"
    r"fp4|fp8|fp16|bf16|int4|int8|gguf|awq|gptq|mlx|nvfp4|q[2-8]_[0k](?:_[sml])?|"
    r"instruct|base|chat|preview|alpha|beta|rc\d*|"
    r"lite|mini|nano|micro|pro|max|ultra|air|flash|turbo|plus|code|coder|"
    r"thinking|reasoning|vision|vl|omni|audio|tts|asr|embedding|reranker|"
    r"distill(?:ed)?|quant(?:ized)?|"
    r"\d+(?:\.\d+)?[bmk](?:-a\d+(?:\.\d+)?[bmk])?"
    r")(?![0-9A-Za-z])",
    re.IGNORECASE,
)
_VERSION_CORE_RE = re.compile(r"\d+(?:\.\d+)*")
_MODEL_CODE_RE = re.compile(
    r"(?<![0-9A-Za-z])([A-Za-z]{1,2})-?(\d+(?:\.\d+)*)(?![0-9A-Za-z])"
)


@dataclass(frozen=True)
class ProductLookupHit:
    product_id: int
    product_key: uuid.UUID
    brand_id: str | None
    scoped_brand_id: str | None
    is_active: bool
    match_kind: str
    raw_value: str
    normalized_value: str
    entry_source: str
    alias_kind: str | None
    trust_status: str
    source_id: str | None
    identifier_scope_code: str | None
    source_subject_mapping_id: uuid.UUID | None
    product_alias_id: int | None
    evidence: str


def normalize_name_alias(value: str | None) -> str:
    """Punctuation-tolerant display-name normalization matching ``hf_offering_key`` and SQL view."""
    if not isinstance(value, str):
        return ""
    trimmed = value.strip(_WS_STRIP)
    if not trimmed:
        return ""
    return re.sub(r"[\s\u00a0\u3000_-]+", "-", trimmed).casefold()


def normalize_native_slug(value: str | None) -> str:
    """Case-insensitive native-slug normalization preserving ``_`` vs ``-`` distinctions."""
    if not isinstance(value, str):
        return ""
    trimmed = value.strip(_WS_STRIP)
    if not trimmed:
        return ""
    return trimmed.casefold()


def _allowed_trusts(min_trust: str) -> set[str]:
    if min_trust not in _TRUST_RANK:
        raise ValueError(f"Unsupported min_trust: {min_trust!r}")
    floor = _TRUST_RANK[min_trust]
    return {status for status, rank in _TRUST_RANK.items() if rank >= floor}


def _brands_compatible(brand_a: str | None, brand_b: str | None) -> bool:
    if not brand_a or not brand_b:
        return False
    if brand_a.casefold() == brand_b.casefold():
        return True
    from core.smart_matcher import same_company_brands

    return same_company_brands(brand_a, brand_b)


def _derive_witness_provenance(post: Post | None) -> tuple[uuid.UUID | None, str]:
    """Return ``(author_account_key, root_post_id)`` obeying retweet & unharvested-quote rules."""
    if post is None:
        return None, ""
    author_key = None if post.is_retweet else post.author_id
    if post.is_quote and not post.quoted_status_id_id:
        return author_key, ""
    root_post_id = (
        post.quoted_status_id_id
        or post.conversation_id
        or post.in_reply_to_id
        or post.tweet_id
        or ""
    )
    return author_key, str(root_post_id)


def _clean_alias_text(value: str) -> str:
    return " ".join(value.split())


def _dossier_is_rejected(canonical_dossier_id: uuid.UUID) -> bool:
    latest = (
        EventDossierIntakeDecision.objects.filter(event_dossier_id=canonical_dossier_id)
        .order_by("-recorded_at", "-pk")
        .values_list("outcome", flat=True)
        .first()
    )
    return latest in _REJECTED_DOSSIER_OUTCOMES


def _compile_alias_mention_pattern(alias: str) -> re.Pattern[str] | None:
    norm = normalize_name_alias(alias)
    if not norm:
        return None
    parts = [re.escape(part) for part in norm.split("-") if part]
    if not parts:
        return None
    return re.compile(
        r"(?<![0-9A-Za-z])" + r"[\s\u00a0\u3000_-]+".join(parts) + r"(?![0-9A-Za-z])",
        re.IGNORECASE,
    )


def _post_still_mentions_alias(
    post: Post,
    alias: str,
    *,
    pattern: re.Pattern[str] | None = None,
) -> bool:
    """True when the witness post text/translation/quote still supports the alias spelling."""
    compiled = pattern if pattern is not None else _compile_alias_mention_pattern(alias)
    if compiled is None:
        return False
    haystack = "\n".join(
        value for value in (post.text, post.text_en, post.quoted_text) if isinstance(value, str) and value
    )
    if not haystack:
        return False
    return bool(compiled.search(haystack)) or alias.casefold() in haystack.casefold()


def _count_independent_runtime_witnesses(
    product_alias_id: int,
    *,
    alias_text: str | None = None,
    verify_live_text: bool = False,
    stop_at: int | None = 2,
) -> tuple[int, int]:
    """Count distinct non-null authors and distinct root posts on non-rejected canonical dossiers."""
    from core.product_release_pipeline import canonical_dossier

    witnesses = (
        ProductAliasEvidence.objects.filter(
            product_alias_id=product_alias_id,
            author_account_id__isnull=False,
        )
        .exclude(root_post_id="")
        .select_related("source_post", "source_claim__event_dossier_source__event_dossier")
    )
    mention_pattern = (
        _compile_alias_mention_pattern(alias_text) if verify_live_text and alias_text else None
    )
    if verify_live_text and alias_text and mention_pattern is None:
        return 0, 0
    authors: set[uuid.UUID] = set()
    roots: set[str] = set()
    rejected_by_dossier: dict[uuid.UUID, bool] = {}
    for ev in witnesses:
        if ev.author_account_id in authors and ev.root_post_id in roots:
            continue
        post = ev.source_post
        if post is not None:
            if post.is_retweet or (post.is_quote and not post.quoted_status_id_id):
                continue
            if verify_live_text and alias_text and not _post_still_mentions_alias(
                post, alias_text, pattern=mention_pattern
            ):
                continue
        if ev.source_claim_id is not None:
            dossier = ev.source_claim.event_dossier_source.event_dossier
            canonical_id = (
                dossier.pk if dossier.merged_into_id is None else canonical_dossier(dossier.pk).pk
            )
            rejected = rejected_by_dossier.get(canonical_id)
            if rejected is None:
                rejected = _dossier_is_rejected(canonical_id)
                rejected_by_dossier[canonical_id] = rejected
            if rejected:
                continue
        authors.add(ev.author_account_id)
        roots.add(ev.root_post_id)
        if stop_at is not None and len(authors) >= stop_at and len(roots) >= stop_at:
            break
    return len(authors), len(roots)


def _verify_release_claim_alias(
    *,
    product_id: int,
    product_brand_id: str | None,
    product_alias_id: int,
    alias_raw: str,
    owner: str | None = None,
    finding: Mapping[str, Any] | None = None,
    strict_finding: bool = False,
) -> uuid.UUID | None:
    """Verify live post support, post-merge canonical dossier state, and variant compatibility."""
    from core.classified_product_releases import (
        read_publication_findings,
        source_release_names,
    )
    from core.product_identity import _resolved_anchor_product
    from core.product_release_pipeline import canonical_dossier

    if owner is not None and (not product_brand_id or product_brand_id.casefold() != owner.casefold()):
        return None
    if is_bare_brand_or_company_label(alias_raw):
        return None
    product_display_name = (
        Product.objects.filter(pk=product_id).values_list("display_name", flat=True).first()
    )
    if product_display_name:
        if is_bare_brand_or_company_label(product_display_name):
            return None
        if has_version_or_code_mismatch(
            alias_raw, product_display_name, allow_unversioned_codename=True
        ):
            return None
        if _release_claim_variant_tokens(alias_raw) != _release_claim_variant_tokens(product_display_name):
            return None
    target_norm = normalize_name_alias(alias_raw)
    witnesses = (
        ProductAliasEvidence.objects.filter(
            product_alias_id=product_alias_id,
            source_post_id__isnull=False,
            source_claim_id__isnull=False,
        )
        .select_related(
            "source_post",
            "source_claim__event_dossier_source__event_dossier",
        )
        .order_by("observed_at", "pk")
    )
    selected_by_post: dict[str, tuple] = {}
    rejected_by_dossier: dict[uuid.UUID, bool] = {}
    for ev in witnesses:
        post = ev.source_post
        claim = ev.source_claim
        dossier = claim.event_dossier_source.event_dossier
        canonical = dossier if dossier.merged_into_id is None else canonical_dossier(dossier.pk)
        rejected = rejected_by_dossier.get(canonical.pk)
        if rejected is None:
            rejected = _dossier_is_rejected(canonical.pk)
            rejected_by_dossier[canonical.pk] = rejected
        if rejected:
            continue
        if post.pk not in selected_by_post:
            selected_by_post[post.pk] = read_publication_findings(post.pk) or ()
        expected_key = (
            claim.scope_key.removeprefix("pulse-finding-v1:")
            if claim.scope_key.startswith("pulse-finding-v1:")
            else None
        )
        for row in selected_by_post[post.pk]:
            if (
                row["dossier_id"] != str(canonical.pk)
                or row["archive_id"] != str(claim.source_archive_id)
            ):
                continue
            previous = row["finding"]
            if expected_key is not None and previous.get("finding_key") != expected_key:
                continue
            if finding is not None:
                if strict_finding:
                    if any(
                        (previous.get(field) or "").casefold() != (finding.get(field) or "").casefold()
                        for field in ("version", "variant")
                    ):
                        continue
                elif any(
                    bool((finding.get(field) or "").strip())
                    and (previous.get(field) or "").casefold() != (finding.get(field) or "").strip().casefold()
                    for field in ("version", "variant")
                ):
                    continue
            names = source_release_names(post, previous)
            if len(names) != 2:
                continue
            if target_norm not in {normalize_name_alias(n) for n in names}:
                continue
            anchor = (
                claim
                if str(claim.pk) == str(row["anchor_claim_id"])
                else EventDossierClaim.objects.get(pk=row["anchor_claim_id"])
            )
            if _resolved_anchor_product(anchor, canonical, packet=row) == product_id:
                return anchor.pk
    return None


def lookup_provider_qualified_identifier(
    value: str,
    *,
    include_inactive: bool = False,
) -> list[ProductLookupHit] | None:
    """Resolve explicit ``source:scope:native`` keys directly via ``SourceSubjectMapping``.

    Returns ``None`` when ``value`` is not provider-qualified, or a list of hits (possibly
    empty) preserving exact-case checks and ``release_metric_mapping_is_current()``.
    """
    source, sep1, rest = value.partition(":")
    scope, sep2, native = rest.partition(":")
    if not (sep1 and sep2 and source and scope and native):
        return None
    from core.collection_identity import (
        dedicated_product_mapping,
        release_metric_mapping_is_current,
    )

    lookup_native = native.casefold() if source == "hf" else native
    mappings = SourceSubjectMapping.objects.filter(
        source_id=source,
        identifier_scope__code=scope,
        normalized_identifier=lookup_native,
        subject__subject_kind="product",
    ).select_related("subject__product", "contract", "identifier_scope")
    hits: list[ProductLookupHit] = []
    for mapping in mappings:
        if not dedicated_product_mapping(mapping):
            continue
        if mapping.purpose == "metric" and (
            not mapping.reviewed_by.strip()
            or mapping.contract is None
            or not mapping.contract.reviewed_by.strip()
            or not mapping.evidence_url.strip()
            or not release_metric_mapping_is_current(mapping)
        ):
            continue
        product = mapping.subject.product
        is_active = product.private is not True and product.disabled is not True
        if not include_inactive and not is_active:
            continue
        hits.append(
            ProductLookupHit(
                product_id=product.pk,
                product_key=product.product_key,
                brand_id=product.brand_id,
                scoped_brand_id=None,
                is_active=is_active,
                match_kind="native_slug",
                raw_value=mapping.external_identifier,
                normalized_value=normalize_native_slug(mapping.normalized_identifier),
                entry_source="source_subject_mapping",
                alias_kind=None,
                trust_status="confirmed",
                source_id=mapping.source_id,
                identifier_scope_code=mapping.identifier_scope.code,
                source_subject_mapping_id=mapping.pk,
                product_alias_id=None,
                evidence=f"{mapping.purpose} mapping {mapping.pk}",
            )
        )
    return hits


def _format_hit_evidence(
    *,
    entry_source: str,
    alias_kind: str | None,
    trust_status: str,
    source_subject_mapping_id: uuid.UUID | None,
    product_alias_id: int | None,
    verified_anchor_id: uuid.UUID | None = None,
) -> str:
    if entry_source == "product_display_name":
        return "catalog display name"
    if entry_source == "product_repo_id":
        return "HF repository ID"
    if entry_source == "source_subject_mapping":
        return f"catalog mapping {source_subject_mapping_id}"
    if alias_kind == "provider_slug":
        return f"catalog mapping {source_subject_mapping_id}"
    if alias_kind == "release_claim":
        if verified_anchor_id is not None:
            return f"release alias {product_alias_id} (claim {verified_anchor_id})"
        return f"release alias {product_alias_id}"
    if alias_kind == "manual_alias":
        return f"manual product alias {product_alias_id}"
    return f"{trust_status} product alias {product_alias_id}"


def lookup_product_identifiers(
    value: str,
    *,
    min_trust: str = "corroborated",
    alias_kinds: Sequence[str] | None = None,
    match_mode: str = "auto",
    brand_id: str | None = None,
    finding: Mapping[str, Any] | None = None,
    strict_owner_brand_id: str | None = None,
    strict_finding: Mapping[str, Any] | None = None,
    include_inactive: bool = False,
    include_runtime_corroborated: bool = True,
    entry_sources: Sequence[str] | None = None,
) -> list[ProductLookupHit]:
    """Read-only unified lookup over canonical products, mappings, and ``product_aliases``."""
    if not isinstance(value, str) or not value.strip(_WS_STRIP):
        return []
    if match_mode not in {"auto", "name", "native_slug"}:
        raise ValueError(f"Unsupported match_mode: {match_mode!r}")
    effective_rt = include_runtime_corroborated
    allowed_trusts = _allowed_trusts(min_trust)
    allowed_alias_kinds = set(alias_kinds) if alias_kinds is not None else None
    allowed_entry_sources = set(entry_sources) if entry_sources is not None else None
    effective_brand = brand_id or strict_owner_brand_id or (finding.get("brand_id") if isinstance(finding, Mapping) else None) or None

    if match_mode == "auto" and allowed_entry_sources is None:
        provider_hits = lookup_provider_qualified_identifier(value, include_inactive=include_inactive)
        if provider_hits is not None:
            return provider_hits

    norm_name = normalize_name_alias(value)
    norm_slug = normalize_native_slug(value)
    if not norm_name and not norm_slug:
        return []

    if match_mode == "name":
        match_clause = "v.match_kind = 'name' AND v.normalized_value = %s"
        params: list[Any] = [norm_name]
    elif match_mode == "native_slug":
        match_clause = (
            "v.match_kind = 'native_slug' AND v.normalized_value = %s "
            "AND NOT (v.entry_source = 'source_subject_mapping' AND v.identifier_scope_code = 'repository_id')"
        )
        params = [norm_slug]
    else:
        match_clause = (
            "((v.match_kind = 'name' AND v.normalized_value = %s) "
            "OR (v.match_kind = 'native_slug' AND v.normalized_value = %s "
            "AND NOT (v.entry_source = 'source_subject_mapping' AND v.identifier_scope_code = 'repository_id')))"
        )
        params = [norm_name, norm_slug]

    where_parts = [f"({match_clause})", "v.trust_status = ANY(%s)"]
    params.append(sorted(allowed_trusts))
    if not include_inactive:
        where_parts.append("v.is_active IS TRUE")
    if allowed_entry_sources is not None:
        where_parts.append("v.entry_source = ANY(%s)")
        params.append(sorted(allowed_entry_sources))

    sql = (
        "SELECT v.product_id, v.product_key, v.brand_id, v.scoped_brand_id, v.is_active, "
        "v.match_kind, v.raw_value, v.normalized_value, v.entry_source, v.alias_kind, "
        "v.trust_status, v.source_id, v.identifier_scope_code, v.source_subject_mapping_id, "
        "v.product_alias_id "
        "FROM product_lookup_identifiers v "
        f"WHERE {' AND '.join(where_parts)} "
        "ORDER BY v.product_id, v.entry_source, v.product_alias_id NULLS FIRST"
    )
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        rows = cursor.fetchall()

    authoritative_hits: list[ProductLookupHit] = []
    runtime_hits: list[ProductLookupHit] = []

    for (
        product_id,
        product_key,
        row_brand_id,
        scoped_brand_id,
        is_active,
        match_kind,
        raw_value,
        normalized_value,
        entry_source,
        alias_kind,
        trust_status,
        source_id,
        identifier_scope_code,
        source_subject_mapping_id,
        product_alias_id,
    ) in rows:
        if entry_source == "product_alias":
            if allowed_alias_kinds is not None and alias_kind not in allowed_alias_kinds:
                continue
            if (
                alias_kind == "runtime_observed"
                and trust_status == "corroborated"
                and not effective_rt
                and min_trust != "observed"
            ):
                continue
            if scoped_brand_id is not None and not _brands_compatible(scoped_brand_id, effective_brand):
                continue
            if (
                alias_kind == "runtime_observed"
                and effective_brand is not None
                and row_brand_id is not None
                and not _brands_compatible(row_brand_id, effective_brand)
            ):
                continue

        verified_anchor_id: uuid.UUID | None = None
        if entry_source == "product_alias" and alias_kind == "release_claim":
            verified_anchor_id = _verify_release_claim_alias(
                product_id=product_id,
                product_brand_id=row_brand_id,
                product_alias_id=product_alias_id,
                alias_raw=raw_value,
                owner=strict_owner_brand_id,
                finding=strict_finding if strict_finding is not None else finding,
                strict_finding=strict_finding is not None,
            )
            if verified_anchor_id is None:
                continue
        elif (
            entry_source == "product_alias"
            and alias_kind == "runtime_observed"
            and trust_status == "corroborated"
        ):
            distinct_authors, distinct_roots = _count_independent_runtime_witnesses(
                product_alias_id,
                alias_text=raw_value,
                verify_live_text=True,
            )
            if distinct_authors < 2 or distinct_roots < 2:
                continue

        hit = ProductLookupHit(
            product_id=product_id,
            product_key=product_key,
            brand_id=row_brand_id,
            scoped_brand_id=scoped_brand_id,
            is_active=is_active,
            match_kind=match_kind,
            raw_value=raw_value,
            normalized_value=normalized_value,
            entry_source=entry_source,
            alias_kind=alias_kind,
            trust_status=trust_status,
            source_id=source_id,
            identifier_scope_code=identifier_scope_code,
            source_subject_mapping_id=source_subject_mapping_id,
            product_alias_id=product_alias_id,
            evidence=_format_hit_evidence(
                entry_source=entry_source,
                alias_kind=alias_kind,
                trust_status=trust_status,
                source_subject_mapping_id=source_subject_mapping_id,
                product_alias_id=product_alias_id,
                verified_anchor_id=verified_anchor_id,
            ),
        )
        if entry_source == "product_alias" and alias_kind == "runtime_observed" and trust_status != "confirmed":
            runtime_hits.append(hit)
        else:
            authoritative_hits.append(hit)

    # Canonical & confirmed matches take precedence over non-confirmed runtime_observed hits (KTD7).
    if authoritative_hits and min_trust != "observed":
        return authoritative_hits
    return [*authoritative_hits, *runtime_hits]


def product_aliases_for_product(
    product_id: int,
    *,
    min_trust: str = "confirmed",
    alias_kinds: Sequence[str] | None = None,
    include_rejected: bool = False,
    source_id: str | None = None,
) -> list[ProductAlias]:
    """Return ``ProductAlias`` rows for one Product filtered by trust, kind, and source."""
    qs = ProductAlias.objects.filter(product_id=product_id).select_related("source_subject_mapping")
    if include_rejected:
        allowed = _allowed_trusts(min_trust) | {ProductAlias.TrustStatus.REJECTED}
    else:
        allowed = _allowed_trusts(min_trust)
    qs = qs.filter(trust_status__in=sorted(allowed))
    if alias_kinds is not None:
        qs = qs.filter(alias_kind__in=list(alias_kinds))
    if source_id is not None:
        qs = qs.filter(source_id=source_id)
    return list(qs.order_by("id"))


# --- Admission gate & writeback helpers --------------------------------------------------


_RELEASE_CLAIM_VARIANT_RE = re.compile(
    r"\b(?:base|preview|lite|pro|mini|max|nano|turbo|instruct|thinking|code|coder)\b",
    re.IGNORECASE,
)


def _release_claim_variant_tokens(value: str | None) -> set[str]:
    if not value:
        return set()
    return {match.group(0).casefold() for match in _RELEASE_CLAIM_VARIANT_RE.finditer(value)}


def strip_leading_brand_prefix(value: str | None, brand_id: str | None) -> str:
    """Remove a leading exact brand label prefix so brand names like 'Alpha' do not look like tier tokens."""
    if not value:
        return ""
    trimmed = _clean_alias_text(value)
    if not brand_id or not trimmed:
        return trimmed
    from core.smart_matcher import brand_label

    prefixes = [tok for tok in (brand_id, brand_label(brand_id)) if tok]
    # Try longest prefix first so multi-word brand labels strip cleanly.
    for prefix in sorted(set(prefixes), key=len, reverse=True):
        pattern = re.compile(rf"^{re.escape(prefix)}[\s._-]+(.+)$", re.IGNORECASE)
        match = pattern.match(trimmed)
        if match and match.group(1).strip():
            return match.group(1).strip()
    return trimmed


def _variant_quant_tokens(value: str | None, *, brand_id: str | None = None) -> set[str]:
    if not value:
        return set()
    cleaned = strip_leading_brand_prefix(value, brand_id) if brand_id else value
    return {match.group(0).casefold() for match in _VARIANT_QUANT_RE.finditer(cleaned)}


def _version_number_tokens(value: str | None) -> set[str]:
    """Numeric version cores (e.g. '1.1', '4', '5.5'), excluding parameter/quant tokens."""
    if not value:
        return set()
    stripped = _VARIANT_QUANT_RE.sub(" ", value)
    return set(_VERSION_CORE_RE.findall(stripped))


def _model_code_tokens(value: str | None) -> set[str]:
    """Standalone letter+digit model codes (e.g. 'H4', 'M4', 'V4', 'o3') after stripping quant tokens."""
    if not value:
        return set()
    stripped = _VARIANT_QUANT_RE.sub(" ", value)
    return {f"{letters.casefold()}{digits}" for letters, digits in _MODEL_CODE_RE.findall(stripped)}


def has_version_or_code_mismatch(
    candidate: str | None,
    target: str | None,
    *,
    allow_unversioned_codename: bool = False,
) -> bool:
    """True when ``candidate`` and ``target`` carry incompatible version numbers or model codes."""
    if not candidate or not target:
        return False
    c_vers = _version_number_tokens(candidate)
    t_vers = _version_number_tokens(target)
    if allow_unversioned_codename:
        if c_vers and t_vers and c_vers != t_vers:
            return True
    elif c_vers != t_vers:
        return True
    c_codes = _model_code_tokens(candidate)
    t_codes = _model_code_tokens(target)
    if c_codes and t_codes and c_codes != t_codes:
        return True
    return False


def is_bare_brand_or_company_label(value: str | None) -> bool:
    """True when ``value`` is solely a Brand or Company label (e.g. 'Claude', 'Gemini')."""
    if not isinstance(value, str):
        return False
    trimmed = _clean_alias_text(value)
    if not trimmed:
        return False
    if Brand.objects.filter(
        Q(nickname__iexact=trimmed)
        | Q(display_name__iexact=trimmed)
        | Q(display_name_en__iexact=trimmed)
        | Q(display_name_zh_cn__iexact=trimmed)
    ).exists():
        return True
    if Company.objects.filter(
        Q(nickname__iexact=trimmed) | Q(labels__label__iexact=trimmed)
    ).exists():
        return True
    return False


def _is_generic_tier_stem_name(value: str) -> bool:
    tokens = [tok.casefold() for tok in re.split(r"[\s._-]+", value.strip(_WS_STRIP)) if tok]
    if not tokens:
        return True
    non_version = [tok for tok in tokens if not _VERSION_OR_SIZE_TOKEN_RE.fullmatch(tok)]
    if not non_version:
        return True
    return all(tok in _GENERIC_TIER_STEMS for tok in non_version)


def _infer_scoped_brand(name: str, product: Product, explicit_brand_id: str | None) -> str | None:
    if explicit_brand_id:
        return explicit_brand_id
    if not product.brand_id or not product.display_name:
        return None
    from core.smart_matcher import _same_company_sibling_brands, brand_label

    display_norm = normalize_name_alias(product.display_name)
    alias_norm = normalize_name_alias(name)
    if not display_norm or not alias_norm or not display_norm.endswith(f"-{alias_norm}"):
        return None
    prefix = display_norm[: -(len(alias_norm) + 1)]
    sibling_brands = _same_company_sibling_brands(product.brand_id)
    brand_tokens = set()
    for candidate_brand in sibling_brands:
        for tok in (candidate_brand, brand_label(candidate_brand)):
            if tok:
                brand_tokens.add(normalize_name_alias(tok))
    if prefix in brand_tokens:
        return product.brand_id
    return None


def _admit_runtime_alias(
    name: str | None,
    product: Product,
    *,
    finding: Mapping[str, Any] | None = None,
    scoped_brand_id: str | None = None,
) -> tuple[bool, str, str | None, str | None, str | None]:
    from core.product_identity import looks_like_product_name
    from core.product_release_reviews import _is_sentence_like_name
    from core.smart_matcher import is_bare_token

    if not isinstance(name, str):
        return False, "non-string", None, None, None
    trimmed = _clean_alias_text(name)
    if not trimmed:
        return False, "blank", None, None, None
    if len(trimmed) > MAX_RUNTIME_OBSERVED_LENGTH:
        return False, "exceeds runtime_observed max length", None, None, None
    if "/" in trimmed:
        return False, "contains slash", None, None, None
    normalized = normalize_name_alias(trimmed)
    if not normalized or len(normalized) > MAX_NORMALIZED_LENGTH:
        return False, "invalid normalized length", None, None, None

    if product.display_name and normalize_name_alias(product.display_name) == normalized:
        return False, "duplicates product display_name", None, None, None
    if product.repo_id and normalize_native_slug(product.repo_id) == normalize_native_slug(trimmed):
        return False, "duplicates product repo_id", None, None, None

    finding_ctx = dict(finding or {})
    if (
        finding_ctx.get("policy_version") == "pulse-publisher-preview-v1"
        or finding_ctx.get("preview_resolved") is True
    ):
        return False, "preview codename", None, None, None
    from core.product_preview_names import preview_targets

    if (
        preview_targets(product.brand_id, trimmed)
        or (product.brand_id is not None and preview_targets(None, trimmed))
        or EventDossierClaim.objects.filter(
            extraction_version="pulse-publisher-preview-v1",
            scope_key=f"pulse-publisher-preview-v1:{trimmed.casefold()}",
        ).exists()
    ):
        return False, "preview codename", None, None, None

    # CJK-safe minimum length: allow >=2 chars for CJK product names, >=4 alphanumeric for ASCII.
    if _CJK_RE.search(trimmed):
        if len(trimmed) < 2:
            return False, "too short", None, None, None
    else:
        alnum = re.sub(r"[^0-9A-Za-z]+", "", trimmed)
        if len(alnum) < 4:
            return False, "too short", None, None, None

    if not _CJK_RE.search(trimmed) and is_bare_token(trimmed):
        return False, "bare token", None, None, None
    if _is_sentence_like_name(trimmed):
        return False, "sentence-like description", None, None, None
    if _is_generic_tier_stem_name(trimmed):
        return False, "generic tier stem", None, None, None

    if not finding_ctx.get("brand_id") and product.brand_id:
        finding_ctx["brand_id"] = product.brand_id
    if not finding_ctx.get("brand_id") and not finding_ctx.get("category") and product.product_type_id:
        finding_ctx["category"] = product.product_type_code
    if not looks_like_product_name(trimmed, finding_ctx):
        return False, "does not look like product name", None, None, None

    if product.display_name and _variant_quant_tokens(
        trimmed, brand_id=product.brand_id
    ) != _variant_quant_tokens(product.display_name, brand_id=product.brand_id):
        return False, "altered variant or quantization token", None, None, None
    if product.display_name and has_version_or_code_mismatch(trimmed, product.display_name):
        return False, "altered version or model code token", None, None, None
    if product.display_name and is_bare_brand_or_company_label(product.display_name):
        return False, "target product display_name is bare brand or company label", None, None, None

    if Brand.objects.filter(
        Q(nickname__iexact=trimmed)
        | Q(display_name__iexact=trimmed)
        | Q(display_name_en__iexact=trimmed)
        | Q(display_name_zh_cn__iexact=trimmed)
    ).exists():
        return False, "matches brand label", None, None, None
    if Company.objects.filter(
        Q(nickname__iexact=trimmed) | Q(labels__label__iexact=trimmed)
    ).exists():
        return False, "matches company label", None, None, None
    if BrandDiscoveryCandidateToken.objects.filter(form__iexact=trimmed).exists():
        return False, "matches brand discovery token", None, None, None

    # Reject aliases already owned by a competing Product's canonical/confirmed identity.
    effective_scope = _infer_scoped_brand(trimmed, product, scoped_brand_id)
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT v.product_id, v.scoped_brand_id
            FROM product_lookup_identifiers v
            WHERE v.match_kind = 'name'
              AND v.normalized_value = %s
              AND v.trust_status = 'confirmed'
              AND v.product_id <> %s
            LIMIT 10
            """,
            [normalized, product.pk],
        )
        for _other_id, other_scope in cursor.fetchall():
            if other_scope is None or effective_scope is None or _brands_compatible(other_scope, effective_scope):
                return False, "owned by competing confirmed product", None, None, None

    return True, "ok", trimmed, normalized, effective_scope


def is_admissible_runtime_alias(
    name: str | None,
    product: Product,
    *,
    finding: Mapping[str, Any] | None = None,
    scoped_brand_id: str | None = None,
) -> tuple[bool, str]:
    """Validate whether ``name`` may be recorded as a ``runtime_observed`` alias for ``product``."""
    admitted, reason, _, _, _ = _admit_runtime_alias(
        name,
        product,
        finding=finding,
        scoped_brand_id=scoped_brand_id,
    )
    return admitted, reason


def _insert_alias_evidence(
    cursor,
    *,
    alias_id: int,
    post: Post | None,
    anchor_claim: EventDossierClaim | None,
    observed_at,
) -> None:
    author_key, root_post_id = _derive_witness_provenance(post)
    cursor.execute(
        """
        INSERT INTO product_alias_evidence (
            product_alias_id, source_post_id, source_claim_id,
            author_account_key, root_post_id, observed_at
        )
        VALUES (%s, %s, %s, %s, %s, %s)
        ON CONFLICT DO NOTHING
        """,
        [
            alias_id,
            post.pk if post is not None else None,
            anchor_claim.pk if anchor_claim is not None else None,
            author_key,
            root_post_id,
            observed_at,
        ],
    )


@transaction.atomic
def record_mapping_alias(
    product: Product,
    mapping: SourceSubjectMapping,
    alias: str,
    *,
    policy_version: str = "mapping-alias-v1",
) -> ProductAlias | None:
    """Atomically record a confirmed ``provider_slug`` alias linked to a catalog mapping."""
    if mapping.purpose != "catalog":
        raise ValueError("product_aliases only accepts purpose='catalog' mappings")
    if not isinstance(alias, str):
        return None
    raw_alias = alias.strip(_WS_STRIP)
    normalized = normalize_native_slug(raw_alias)
    if not raw_alias or not normalized or len(normalized) > MAX_NORMALIZED_LENGTH:
        return None

    # Never duplicate canonical identifiers.
    if normalized == normalize_native_slug(mapping.normalized_identifier):
        return None
    if mapping.source_id == "hf" and product.repo_id and normalized == normalize_native_slug(product.repo_id):
        return None
    if SourceSubjectMapping.objects.filter(
        purpose="catalog",
        subject_id=mapping.subject_id,
        source_id=mapping.source_id,
        normalized_identifier__iexact=normalized,
    ).exists():
        return None

    with connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO product_aliases (
                product_id, alias, normalized_alias, alias_kind, trust_status,
                scoped_brand_id, source_id, source_subject_mapping_id,
                policy_version, reviewed_by, reviewed_at, review_reason,
                created_at, updated_at
            )
            VALUES (
                %s, %s, %s, 'provider_slug', 'confirmed',
                NULL, %s, %s, %s, '', NULL, '', NOW(), NOW()
            )
            ON CONFLICT (product_id, source_subject_mapping_id, normalized_alias)
            WHERE source_subject_mapping_id IS NOT NULL
            DO UPDATE SET updated_at = NOW()
            WHERE product_aliases.trust_status <> 'rejected'
            RETURNING id
            """,
            [product.pk, raw_alias, normalized, mapping.source_id, mapping.pk, policy_version],
        )
        row = cursor.fetchone()
    if row is None:
        return ProductAlias.objects.filter(
            product_id=product.pk,
            source_subject_mapping_id=mapping.pk,
            normalized_alias=normalized,
        ).first()
    return ProductAlias.objects.get(pk=row[0])


@transaction.atomic
def record_release_claim_alias(
    product: Product,
    alias: str,
    *,
    post: Post | None,
    anchor_claim: EventDossierClaim,
    policy_version: str = "pulse-release-alias-v2",
) -> ProductAlias | None:
    """Atomically record a confirmed ``release_claim`` alias and its anchor witness row."""
    if not isinstance(alias, str):
        return None
    raw_alias = _clean_alias_text(alias)
    normalized = normalize_name_alias(raw_alias)
    if not raw_alias or not normalized or len(normalized) > MAX_NORMALIZED_LENGTH:
        return None
    if product.display_name and normalize_name_alias(product.display_name) == normalized:
        return None
    if is_bare_brand_or_company_label(raw_alias):
        return None
    if product.display_name and is_bare_brand_or_company_label(product.display_name):
        return None
    if product.display_name and has_version_or_code_mismatch(
        raw_alias, product.display_name, allow_unversioned_codename=True
    ):
        return None
    if product.display_name and _release_claim_variant_tokens(raw_alias) != _release_claim_variant_tokens(
        product.display_name
    ):
        return None

    with connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO product_aliases (
                product_id, alias, normalized_alias, alias_kind, trust_status,
                scoped_brand_id, source_id, source_subject_mapping_id,
                policy_version, reviewed_by, reviewed_at, review_reason,
                created_at, updated_at
            )
            VALUES (
                %s, %s, %s, 'release_claim', 'confirmed',
                NULL, NULL, NULL, %s, '', NULL, '', NOW(), NOW()
            )
            ON CONFLICT (product_id, normalized_alias)
            WHERE source_subject_mapping_id IS NULL
            DO UPDATE SET
                alias = CASE
                    WHEN product_aliases.alias_kind = 'runtime_observed'
                    THEN EXCLUDED.alias
                    ELSE product_aliases.alias
                END,
                alias_kind = CASE
                    WHEN product_aliases.alias_kind = 'runtime_observed'
                    THEN 'release_claim'
                    ELSE product_aliases.alias_kind
                END,
                trust_status = 'confirmed',
                scoped_brand_id = CASE
                    WHEN product_aliases.alias_kind = 'runtime_observed'
                    THEN NULL
                    ELSE product_aliases.scoped_brand_id
                END,
                policy_version = CASE
                    WHEN product_aliases.alias_kind = 'runtime_observed'
                    THEN EXCLUDED.policy_version
                    ELSE product_aliases.policy_version
                END,
                updated_at = NOW()
            WHERE product_aliases.trust_status <> 'rejected'
            RETURNING id
            """,
            [product.pk, raw_alias, normalized, policy_version],
        )
        row = cursor.fetchone()
        if row is None:
            # Terminal rejected row stayed untouched; never attach new evidence or revive.
            return ProductAlias.objects.filter(
                product_id=product.pk,
                normalized_alias=normalized,
                source_subject_mapping__isnull=True,
            ).first()
        alias_id = row[0]
        _insert_alias_evidence(
            cursor,
            alias_id=alias_id,
            post=post,
            anchor_claim=anchor_claim,
            observed_at=anchor_claim.recorded_at or timezone.now(),
        )
    return ProductAlias.objects.get(pk=alias_id)


def record_runtime_observed_alias(
    product: Product,
    alias: str | None,
    *,
    post: Post | None,
    anchor_claim: EventDossierClaim | None = None,
    finding: Mapping[str, Any] | None = None,
    scoped_brand_id: str | None = None,
    policy_version: str = "pulse-runtime-alias-v1",
) -> ProductAlias | None:
    """Gate and atomically upsert a ``runtime_observed`` alias, promoting on independent corroboration."""
    if post is None and anchor_claim is None:
        return None
    admitted, _reason, raw_alias, normalized, effective_scope = _admit_runtime_alias(
        alias,
        product,
        finding=finding,
        scoped_brand_id=scoped_brand_id,
    )
    if not admitted or raw_alias is None or normalized is None:
        return None

    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO product_aliases (
                    product_id, alias, normalized_alias, alias_kind, trust_status,
                    scoped_brand_id, source_id, source_subject_mapping_id,
                    policy_version, reviewed_by, reviewed_at, review_reason,
                    created_at, updated_at
                )
                VALUES (
                    %s, %s, %s, 'runtime_observed', 'observed',
                    %s, NULL, NULL, %s, '', NULL, '', NOW(), NOW()
                )
                ON CONFLICT (product_id, normalized_alias)
                WHERE source_subject_mapping_id IS NULL
                DO UPDATE SET updated_at = NOW()
                WHERE product_aliases.trust_status <> 'rejected'
                RETURNING id, alias_kind, trust_status
                """,
                [product.pk, raw_alias, normalized, effective_scope, policy_version],
            )
            row = cursor.fetchone()
            if row is None:
                # Terminal rejected row: leave completely untouched.
                return ProductAlias.objects.filter(
                    product_id=product.pk,
                    normalized_alias=normalized,
                    source_subject_mapping__isnull=True,
                ).first()
            alias_id, alias_kind, trust_status = row
            observed_at = (
                (post.created_at if post is not None and post.created_at is not None else None)
                or (
                    anchor_claim.recorded_at
                    if anchor_claim is not None and anchor_claim.recorded_at is not None
                    else None
                )
                or timezone.now()
            )
            _insert_alias_evidence(
                cursor,
                alias_id=alias_id,
                post=post,
                anchor_claim=anchor_claim,
                observed_at=observed_at,
            )

        if (
            alias_kind == ProductAlias.AliasKind.RUNTIME_OBSERVED
            and trust_status == ProductAlias.TrustStatus.OBSERVED
        ):
            distinct_authors, distinct_roots = _count_independent_runtime_witnesses(
                alias_id,
                alias_text=raw_alias,
                verify_live_text=True,
            )
            if distinct_authors >= 2 and distinct_roots >= 2:
                with connection.cursor() as cursor:
                    cursor.execute(
                        """
                        UPDATE product_aliases
                        SET trust_status = 'corroborated', updated_at = NOW()
                        WHERE id = %s
                          AND alias_kind = 'runtime_observed'
                          AND trust_status = 'observed'
                        """,
                        [alias_id],
                    )
        return ProductAlias.objects.get(pk=alias_id)


def validate_manual_alias(
    product: Product,
    alias: str,
    *,
    reviewed_by: str,
    review_reason: str,
    scoped_brand_id: str | None = None,
) -> tuple[str, str]:
    """Validate inputs and terminal-rejection invariants for curated ``manual_alias`` curation."""
    if not isinstance(reviewed_by, str) or not reviewed_by.strip():
        raise ValueError("reviewed_by is required")
    if not isinstance(review_reason, str) or not review_reason.strip():
        raise ValueError("review_reason is required")
    if not isinstance(alias, str) or not alias.strip(_WS_STRIP):
        raise ValueError("alias must be non-blank")
    raw_alias = _clean_alias_text(alias)
    if "/" in raw_alias:
        raise ValueError("manual alias cannot contain '/'; register provider slugs via catalog mappings")
    normalized = normalize_name_alias(raw_alias)
    if not normalized or len(normalized) > MAX_NORMALIZED_LENGTH:
        raise ValueError("normalized alias exceeds 256 characters or is blank")
    if product.display_name and normalize_name_alias(product.display_name) == normalized:
        raise ValueError("alias duplicates product display_name")
    if scoped_brand_id is not None and not Brand.objects.filter(pk=scoped_brand_id).exists():
        raise ValueError(f"Unknown scoped_brand_id: {scoped_brand_id!r}")
    if ProductAlias.objects.filter(
        product_id=product.pk,
        normalized_alias=normalized,
        source_subject_mapping__isnull=True,
        trust_status=ProductAlias.TrustStatus.REJECTED,
    ).exists():
        raise ValueError("Cannot revive a terminally rejected product alias")
    return raw_alias, normalized


@transaction.atomic
def record_manual_alias(
    product: Product,
    alias: str,
    *,
    reviewed_by: str,
    review_reason: str,
    scoped_brand_id: str | None = None,
    policy_version: str = "manual-alias-v1",
) -> ProductAlias:
    """Register or promote a curated ``manual_alias`` with mandatory reviewer provenance."""
    raw_alias, normalized = validate_manual_alias(
        product,
        alias,
        reviewed_by=reviewed_by,
        review_reason=review_reason,
        scoped_brand_id=scoped_brand_id,
    )

    now = timezone.now()
    with connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO product_aliases (
                product_id, alias, normalized_alias, alias_kind, trust_status,
                scoped_brand_id, source_id, source_subject_mapping_id,
                policy_version, reviewed_by, reviewed_at, review_reason,
                created_at, updated_at
            )
            VALUES (
                %s, %s, %s, 'manual_alias', 'confirmed',
                %s, NULL, NULL, %s, %s, %s, %s, NOW(), NOW()
            )
            ON CONFLICT (product_id, normalized_alias)
            WHERE source_subject_mapping_id IS NULL
            DO UPDATE SET
                alias = EXCLUDED.alias,
                alias_kind = 'manual_alias',
                trust_status = 'confirmed',
                scoped_brand_id = EXCLUDED.scoped_brand_id,
                policy_version = EXCLUDED.policy_version,
                reviewed_by = EXCLUDED.reviewed_by,
                reviewed_at = EXCLUDED.reviewed_at,
                review_reason = EXCLUDED.review_reason,
                updated_at = NOW()
            WHERE product_aliases.trust_status <> 'rejected'
            RETURNING id
            """,
            [
                product.pk,
                raw_alias,
                normalized,
                scoped_brand_id,
                policy_version,
                reviewed_by.strip(),
                now,
                review_reason.strip(),
            ],
        )
        row = cursor.fetchone()
    if row is None:
        raise ValueError("Cannot revive a terminally rejected product alias")
    return ProductAlias.objects.get(pk=row[0])


@transaction.atomic
def review_product_alias(
    alias_id: int,
    *,
    decision: str,
    reviewed_by: str,
    review_reason: str,
) -> ProductAlias:
    """Confirm or terminally reject an existing ``ProductAlias`` with reviewer audit fields."""
    if decision not in {"confirm", "reject"}:
        raise ValueError("decision must be 'confirm' or 'reject'")
    if not isinstance(reviewed_by, str) or not reviewed_by.strip():
        raise ValueError("reviewed_by is required")
    if not isinstance(review_reason, str) or not review_reason.strip():
        raise ValueError("review_reason is required")

    row = ProductAlias.objects.select_for_update().get(pk=alias_id)
    if row.trust_status == ProductAlias.TrustStatus.REJECTED and decision == "confirm":
        raise ValueError("Cannot confirm a terminally rejected product alias")
    row.trust_status = (
        ProductAlias.TrustStatus.CONFIRMED
        if decision == "confirm"
        else ProductAlias.TrustStatus.REJECTED
    )
    row.reviewed_by = reviewed_by.strip()
    row.reviewed_at = timezone.now()
    row.review_reason = review_reason.strip()
    row.save(update_fields=["trust_status", "reviewed_by", "reviewed_at", "review_reason", "updated_at"])
    return row
