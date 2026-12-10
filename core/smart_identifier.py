"""Deterministic name evidence for entity resolution."""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, replace
from functools import lru_cache
from itertools import groupby
from pathlib import Path
from typing import Literal

from django.conf import settings
from django.db.models import Q

from core.product_identity_locks import hf_offering_key

# A whitespace-separated pictograph suffix can decorate a display name.
# Letters, digits, punctuation and attached symbols stay part of the name.
_TRAILING_PICTOGRAPHS = re.compile(r"(?:\s+[\U0001F300-\U0001FAFF]\ufe0f?)+$")


def publisher_name_match(
    reported: str | None,
    display: str,
) -> Literal["exact", "decorated", "pending"]:
    """Compare publisher labels. The caller supplies account and source proof."""
    reported_key = hf_offering_key(reported or "")
    if not reported_key:
        return "pending"
    if hf_offering_key(display) == reported_key:
        return "exact"
    bare_display = _TRAILING_PICTOGRAPHS.sub("", display.rstrip())
    if hf_offering_key(bare_display) == reported_key:
        return "decorated"
    return "pending"


@dataclass(frozen=True)
class Identification:
    status: Literal["matched", "pending", "conflict"]
    record_id: int | str | None
    evidence: tuple[str, ...]
    candidate_ids: tuple[int | str, ...]


@lru_cache(maxsize=2)
def _policy_tokens(path, modified):
    from x_monitor.harvest_policy import load_policy
    from x_monitor.specs_from_policy import active_policy_tokens

    policy = load_policy(path)
    return policy, active_policy_tokens(policy)


def brand_label_candidates(name):
    """Publisher-label candidates admitted by a Brand label or confirmed discovery token."""
    from core.models import Brand, BrandDiscoveryCandidateToken

    name = unicodedata.normalize("NFKC", name)
    labels = Q(nickname__iexact=name) | Q(display_name__iexact=name)
    labels |= Q(display_name_en__iexact=name) | Q(display_name_zh_cn__iexact=name)
    reviewed = BrandDiscoveryCandidateToken.objects.filter(
        form__iexact=name,
        candidate__verification_status="confirmed",
        candidate__reviewed_brand__isnull=False,
    ).values("candidate__reviewed_brand_id")
    return Brand.objects.filter(is_sentinel=False).filter(labels | Q(pk__in=reviewed))


def _brand_evidence(value):
    from core.models import (
        Brand,
        BrandAccount,
        BrandHashtag,
        BrandKeyword,
        BrandSearchTerm,
    )
    from x_monitor.attribution import compile_keyword_index, detect_brand_mentions
    from x_monitor.harvest_policy import normalize_policy_token
    from x_monitor.specs_from_policy import effective_alias_context

    rows = Brand.objects.exclude(is_sentinel=True)
    for brand_id in brand_label_candidates(value).values_list("pk", flat=True):
        yield brand_id, f"catalog label or confirmed discovery spelling: {value}"
    if value.startswith("#"):
        tags = BrandHashtag.objects.filter(brand__is_sentinel=False).filter(
            Q(hashtag__iexact=value) | Q(hashtag__iexact=value[1:])
        )
        for pk, tag in tags.values_list("brand_id", "hashtag"):
            yield pk, f"brand hashtag: {tag}"
    if value.startswith("@"):
        accounts = BrandAccount.objects.filter(
            role_id="official",
            brand__is_sentinel=False,
            account__data_source_id="x",
            account__normalized_handle=value[1:].casefold(),
        )
        for pk, account_id in accounts.values_list("brand_id", "account_id"):
            yield pk, f"official X account {account_id}"
    path = Path(settings.BASE_DIR) / "config/harvest_policy.yaml"
    policy, tokens = _policy_tokens(path, path.stat().st_mtime_ns)
    observed = normalize_policy_token(value)
    keywords = defaultdict(list)
    for brand, pattern, regex in BrandKeyword.objects.filter(
        brand__is_sentinel=False
    ).values_list("brand_id", "pattern", "is_regex"):
        keywords[brand].append((pattern, regex, "brand keyword"))
    for brand, term in BrandSearchTerm.objects.filter(
        brand__is_sentinel=False
    ).values_list("brand_id", "term"):
        keywords[brand].append((term, False, "brand search term"))
    for brand in rows.values_list("pk", flat=True):
        rule = policy.brands.get(brand)
        if (
            rule
            and "handle" in rule.paths
            and observed.removeprefix("@") in {h.casefold() for h in rule.handles}
        ):
            yield brand, "harvest policy handle"
        scoped_policy = replace(policy, brands={brand: rule} if rule else {})
        contextual = (
            {
                normalize_policy_token(item.alias)
                for item in (*effective_alias_context(rule), *rule.attribution_context)
            }
            if rule
            else set()
        )
        aliases = [
            (term, False, "harvest policy alias") for term in tokens.get(brand, ())
        ]
        for pattern, regex, source in [*aliases, *keywords[brand]]:
            literal = normalize_policy_token(pattern)
            if regex:
                try:
                    if not re.fullmatch(pattern, value, re.IGNORECASE):
                        continue
                except re.error:
                    continue
            elif literal != observed and not (
                literal in contextual and literal in observed
            ):
                continue
            index = compile_keyword_index(
                [(brand, pattern if regex else literal, regex)], policy=scoped_policy
            )
            if brand in detect_brand_mentions(value, index):
                yield brand, f"{source}: {pattern}"


def _product_evidence(
    value,
    unresolved,
    *,
    apply_writers=False,
    brand_id=None,
    finding=None,
):
    from core.product_aliases import (
        lookup_product_identifiers,
        lookup_provider_qualified_identifier,
    )
    from core.product_identity import _resolved_anchor_product

    # Provider-qualified native IDs carry the source and its namespace.
    provider_hits = lookup_provider_qualified_identifier(value)
    if provider_hits is not None:
        for hit in provider_hits:
            yield hit.product_id, hit.evidence
        return
    known_product_ids = set()
    known_product_keys = set()
    for hit in lookup_product_identifiers(
        value,
        brand_id=brand_id,
        finding=finding,
    ):
        known_product_ids.add(hit.product_id)
        if hit.product_key is not None:
            known_product_keys.add(hit.product_key)
        yield hit.product_id, hit.evidence
    if "/" in value:
        return
    # When read-only (lookup_identifier), we only need resolved release claims, and if
    # lookup_product_identifiers already found product(s), only claims resolving to a
    # *different* product could change the outcome (matched -> conflict).
    exclude_product_ids = known_product_ids if (not apply_writers and known_product_ids) else None
    exclude_product_keys = known_product_keys if (not apply_writers and known_product_keys) else None
    seen_products = set(known_product_ids)
    for claim, packet in _selected_release_anchors(
        value,
        resolved_only=not apply_writers,
        exclude_product_ids=exclude_product_ids,
        exclude_product_keys=exclude_product_keys,
        max_posts=20 if not apply_writers else None,
    ):
        product_id = _resolved_anchor_product(
            claim, claim.event_dossier_source.event_dossier, packet=packet
        )
        if product_id:
            if exclude_product_ids and product_id in exclude_product_ids:
                continue
            seen_products.add(product_id)
            yield product_id, f"selected release claim {claim.pk}"
            if not apply_writers and len(seen_products) >= 2:
                return
        elif apply_writers:
            unresolved.append(claim)
            if len(unresolved) >= 2 and not seen_products:
                # _identify only triggers _identify_saved_release when len(unresolved) == 1.
                pass


def _source_still_supports(claim, packet):
    from core.models import Post

    post = claim.event_dossier_source.post
    excerpt, locator = claim.source_excerpt, claim.source_locator
    if not excerpt or not any(
        a["source_excerpt"] == excerpt and a["source_locator"] == locator
        for a in packet["finding"]["assertions"]
    ):
        return False

    def matches_source(row):
        return locator is None or locator in (
            row.tweet_url,
            row.tweet_twitter_url,
            f"https://x.com/i/status/{row.pk}",
        )

    if matches_source(post) and (
        excerpt in (post.text or "") or excerpt in (post.text_en or "")
    ):
        return True
    if post.is_quote and excerpt in (post.quoted_text or ""):
        quoted = post.quoted_status_id
        if locator is None or (quoted and matches_source(quoted)):
            return True
    if post.in_reply_to_id:
        parent = Post.objects.filter(pk=post.in_reply_to_id).first()
        return bool(
            parent and matches_source(parent) and excerpt in (parent.text or "")
        )
    return False


_SIBLING_HEURISTIC_ASSERTION_MARKER = ": observed alias of the one named "
_EXCLUDED_INTAKE_OUTCOMES = ("non_release", "scam", "superseded")


def _selected_release_anchors(
    value,
    *,
    resolved_only: bool = False,
    exclude_product_ids: set[int] | None = None,
    exclude_product_keys: set | None = None,
    max_posts: int | None = None,
):
    from django.db.models import Exists, OuterRef, Q, Subquery, Value
    from django.db.models.functions import MD5, Upper

    from core.classified_product_releases import read_publication_findings
    from core.models import EventDossierClaim, EventDossierIntakeDecision, ProductReleaseDetail

    latest_outcome = Subquery(
        EventDossierIntakeDecision.objects.filter(
            event_dossier_id=OuterRef("event_dossier_source__event_dossier_id"),
        )
        .order_by("-recorded_at", "-pk")
        .values("outcome")[:1]
    )
    sibling_guess_identity = EventDossierClaim.objects.filter(
        event_dossier_source_id=OuterRef("event_dossier_source_id"),
        source_archive_id=OuterRef("source_archive_id"),
        scope_key__startswith="pulse-self-identity-v1:",
        assertion_text__contains=_SIBLING_HEURISTIC_ASSERTION_MARKER,
    )
    claims = (
        EventDossierClaim.objects.alias(
            _assertion_hash=MD5(Upper("assertion_text")),
            _latest_intake_outcome=latest_outcome,
        )
        .filter(
            Q(scope_key__startswith="pulse-finding-v1:", claim_kind_reference__code="release_report")
            | Q(scope_key__startswith="pulse-name-v1:", claim_kind_reference__code="release_context"),
            Q(_latest_intake_outcome__isnull=True) | ~Q(_latest_intake_outcome__in=_EXCLUDED_INTAKE_OUTCOMES),
            ~Exists(sibling_guess_identity),
            _assertion_hash=MD5(Upper(Value(value))),
            assertion_text__iexact=value,
            extraction_version__startswith="pulse-classified-findings-v1:",
            event_dossier_source__post__isnull=False,
            event_dossier_source__event_dossier__merged_into__isnull=True,
        )
    )
    if resolved_only:
        self_identity_qs = EventDossierClaim.objects.filter(
            event_dossier_source_id=OuterRef("event_dossier_source_id"),
            source_archive_id=OuterRef("source_archive_id"),
            scope_key__startswith="pulse-self-identity-v1:",
            reported_product_id__isnull=False,
        ).exclude(assertion_text__contains=_SIBLING_HEURISTIC_ASSERTION_MARKER)
        review_detail_qs = ProductReleaseDetail.objects.filter(
            review_id=OuterRef("event_dossier_source__event_dossier__current_review_id"),
            review__review_state="confirmed",
            product_id__isnull=False,
        )
        if exclude_product_ids:
            self_identity_qs = self_identity_qs.exclude(reported_product_id__in=exclude_product_ids)
        if exclude_product_keys:
            # ProductReleaseDetail.product uses to_field="product_key" (UUID), not integer Product.pk.
            review_detail_qs = review_detail_qs.exclude(product_id__in=exclude_product_keys)
        elif exclude_product_ids:
            review_detail_qs = review_detail_qs.exclude(product__id__in=exclude_product_ids)
        claims = claims.filter(
            Exists(self_identity_qs) | Exists(review_detail_qs)
        )
    claims = claims.select_related(
        "event_dossier_source__post",
        "event_dossier_source__event_dossier",
        "event_dossier_source__event_dossier__current_review",
    ).order_by("-event_dossier_source__post_id", "pk")
    seen_anchors = set()
    posts_checked = 0
    for post_id, candidates in groupby(
        claims.iterator(chunk_size=50), key=lambda c: c.event_dossier_source.post_id
    ):
        if max_posts is not None and posts_checked >= max_posts:
            break
        posts_checked += 1
        selected_rows = list(read_publication_findings(post_id) or ())
        by_key = {row["finding"]["finding_key"]: row for row in selected_rows}
        for claim in candidates:
            finding_key = claim.scope_key.split(":", 1)[1]
            packet = by_key.get(finding_key)
            if not packet or packet["anchor_claim_id"] in seen_anchors:
                continue
            anchor = (
                claim
                if str(claim.pk) == packet["anchor_claim_id"]
                else EventDossierClaim.objects.select_related(
                    "event_dossier_source__post",
                    "event_dossier_source__event_dossier",
                    "event_dossier_source__event_dossier__current_review",
                ).filter(pk=packet["anchor_claim_id"]).first()
            )
            if anchor is not None and _source_still_supports(anchor, packet):
                seen_anchors.add(packet["anchor_claim_id"])
                yield anchor, packet


def _identify_saved_release(claim):
    """Apply the ordinary writer to the sole unresolved selected report."""
    from django.db import connection

    from core.classified_product_releases import selected_release_revision
    from core.product_identity import resolve_saved_release_finding
    from monitor.pulse_processing import (
        identity_application,
        identity_application_active,
        identity_control_selected,
    )

    def apply_selected():
        revision = selected_release_revision(claim.event_dossier_source.post_id)
        if (
            not revision
            or claim.extraction_version
            != "pulse-classified-findings-v1:" + revision["revision_id"]
        ):
            return None
        outcome = resolve_saved_release_finding(claim_id=claim.pk)
        if outcome["product_id"]:
            return outcome["product_id"], f"selected release claim {claim.pk}"
        return None

    if not identity_control_selected() or identity_application_active():
        return apply_selected()
    if connection.in_atomic_block:
        return None
    with identity_application() as boundary:
        return apply_selected() if boundary.status == "running" else None


def _register_accepted_organization(table, value):
    """Use the existing registration switch, stable X account and reviewed decision."""
    from django.db import transaction

    from core.models import BrandAccount, CompanyAccount, OfficialCompanyAccountState
    from core.official_company_accounts import (
        RegistrationIdentityConflict,
        register_account,
    )
    from x_monitor.config import load_config

    criteria = (
        Q(account__normalized_handle=value[1:].casefold())
        if value.startswith("@")
        else Q(decision__organization_name__iexact=value)
    )
    states = OfficialCompanyAccountState.objects.filter(
        criteria, status="accepted", account__data_source_id="x"
    )
    if not states.exists():
        return None
    cfg = load_config(Path(settings.BASE_DIR) / "config.yaml").official_company
    if not cfg.registration_enabled:
        return None
    with transaction.atomic():
        candidates = list(
            states.select_for_update()
            .order_by("pk")
            .values_list("pk", "account_id", "account__normalized_identifier")
        )
        if not candidates:
            return None
        if len(candidates) > 1:
            # Several official accounts can belong to one organization. Reuse
            # it only when each account independently names that same target.
            links = (
                BrandAccount.objects.filter(brand__is_sentinel=False)
                if table == "brand"
                else CompanyAccount.objects.filter(ownership_confirmed=True)
            )
            owners = defaultdict(set)
            for account_id, pk in links.filter(
                role_id="official", account_id__in=[row[1] for row in candidates]
            ).values_list("account_id", f"{table}_id"):
                owners[account_id].add(pk)
            ids = tuple(sorted(set().union(*owners.values())))
            evidence = tuple(
                f"accepted decision {pk} for X account {native}"
                for pk, _, native in candidates
            )
            if len(ids) == 1 and all(
                owners[account] == {ids[0]} for _, account, _ in candidates
            ):
                return Identification("matched", ids[0], evidence, ids)
            return Identification("conflict", None, evidence, ids)
        state_id, _, _ = candidates[0]
        try:
            registered = register_account(
                state_id,
                cfg=cfg,
                preserve_list_intents=True,
                propagate_conflicts=True,
            )
        except RegistrationIdentityConflict as exc:
            return Identification(
                "conflict", None, (f"official account decision {state_id}: {exc}",), ()
            )
        if registered is None:
            return None
        field = "registered_brand_id" if table == "brand" else "registered_company_id"
        pk = OfficialCompanyAccountState.objects.values_list(field, flat=True).get(
            pk=state_id
        )
        return Identification(
            "matched", pk, (f"official account decision {state_id}",), (pk,)
        )


def _company_evidence(value):
    from core.models import Company, CompanyAccount, CompanyLabel

    for pk in Company.objects.filter(pk=value).values_list("pk", flat=True):
        yield pk, "company nickname"
    if value.startswith("@"):
        accounts = CompanyAccount.objects.filter(
            role_id="official",
            ownership_confirmed=True,
            account__data_source_id="x",
            account__normalized_handle=value[1:].casefold(),
        )
        for pk, account_id in accounts.values_list("company_id", "account_id"):
            yield pk, f"confirmed official X account {account_id}"
    for pk, locale in CompanyLabel.objects.filter(label__iexact=value).values_list(
        "company_id", "locale_id"
    ):
        yield pk, f"company label ({locale})"


def _identify(
    table,
    string1,
    *,
    apply_writers,
    brand_id=None,
    finding=None,
):
    value = string1.strip()
    if table not in {"brand", "company", "product"}:
        raise ValueError("Expected brand, company, or product")
    evidence = defaultdict(set)
    unresolved = []
    if value:
        if table == "product":
            matches = _product_evidence(
                value,
                unresolved,
                apply_writers=apply_writers,
                brand_id=brand_id,
                finding=finding,
            )
        elif table == "company":
            matches = _company_evidence(value)
        else:
            matches = _brand_evidence(value)
        for pk, rule in matches:
            evidence[pk].add(rule)
    if value and not evidence and apply_writers:
        if table == "product":
            if len(unresolved) == 1:
                saved = _identify_saved_release(unresolved[0])
                if saved:
                    pk, rule = saved
                    evidence[pk].add(rule)
        else:
            registered = _register_accepted_organization(table, value)
            if registered:
                return registered
    ids = tuple(sorted(evidence))
    proof = tuple(f"{pk}: {rule}" for pk in ids for rule in sorted(evidence[pk]))
    if len(ids) == 1:
        return Identification("matched", ids[0], proof, ids)
    return Identification("conflict" if ids else "pending", None, proof, ids)


def lookup_identifier(
    table: str,
    string1: str,
    *,
    brand_id: str | None = None,
    finding: dict | None = None,
) -> Identification:
    """Read identity evidence without running a source-qualified writer."""
    return _identify(
        table,
        string1,
        apply_writers=False,
        brand_id=brand_id,
        finding=finding,
    )


def smartidentifier(
    table: str,
    string1: str,
    *,
    brand_id: str | None = None,
    finding: dict | None = None,
) -> Identification:
    """Resolve a typed literal and apply qualified local evidence when needed."""
    return _identify(
        table,
        string1,
        apply_writers=True,
        brand_id=brand_id,
        finding=finding,
    )
