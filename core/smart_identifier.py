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

from core.product_identity_locks import hf_offering_key, hf_offering_name_pattern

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


def _product_evidence(value, unresolved):
    from core.collection_identity import (
        dedicated_product_mapping,
        release_metric_mapping_is_current,
    )
    from core.models import Product, SourceSubjectMapping
    from core.product_identity import _resolved_anchor_product, source_alias_products

    # Provider-qualified native IDs carry the source and its namespace.
    source, separator, rest = value.partition(":")
    scope, separator2, native = rest.partition(":")
    if separator and separator2 and source and scope and native:
        native = native.casefold() if source == "hf" else native
        mappings = SourceSubjectMapping.objects.filter(
            source_id=source,
            identifier_scope__code=scope,
            normalized_identifier=native,
            subject__subject_kind="product",
        ).select_related("subject__product", "contract")
        for mapping in mappings:
            if not dedicated_product_mapping(mapping):
                continue
            if mapping.purpose == "metric" and (
                not mapping.reviewed_by.strip()
                or not mapping.contract.reviewed_by.strip()
                or not mapping.evidence_url.strip()
                or not release_metric_mapping_is_current(mapping)
            ):
                continue
            yield mapping.subject.product.pk, f"{mapping.purpose} mapping {mapping.pk}"
        return
    if "/" in value:
        for pk in Product.objects.filter(repo_id=value).values_list("pk", flat=True):
            yield pk, "HF repository ID"
        mappings = SourceSubjectMapping.objects.filter(
            purpose="catalog",
            source_subject_kind="repository",
            subject__subject_kind="product",
        ).filter(
            Q(
                source_id="hf",
                identifier_scope__code="model",
                normalized_identifier=value.casefold(),
            )
            | Q(
                source_id__in=("github", "hf"),
                identifier_metadata__aliases__contains=[value],
            )
        )
        for mapping in mappings.select_related("subject__product"):
            if dedicated_product_mapping(mapping):
                yield mapping.subject.product.pk, f"catalog mapping {mapping.pk}"
        return
    pattern = hf_offering_name_pattern(value)
    for pk in Product.objects.filter(display_name__iregex=pattern).values_list(
        "pk", flat=True
    ):
        yield pk, "catalog display name"
    for pk, claim_id in source_alias_products(value).items():
        yield pk, f"selected release alias claim {claim_id}"
    for claim, packet in _selected_release_anchors(value):
        product_id = _resolved_anchor_product(
            claim, claim.event_dossier_source.event_dossier, packet=packet
        )
        if product_id:
            yield product_id, f"selected release claim {claim.pk}"
        else:
            unresolved.append(claim)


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


def _selected_release_anchors(value):
    from django.db.models import Q
    from core.classified_product_releases import read_publication_findings
    from core.models import EventDossierClaim

    claims = (
        EventDossierClaim.objects.filter(
            Q(scope_key__startswith="pulse-finding-v1:", claim_kind_reference__code="release_report")
            | Q(scope_key__startswith="pulse-name-v1:", claim_kind_reference__code="release_context"),
            assertion_text__iexact=value,
            extraction_version__startswith="pulse-classified-findings-v1:",
            event_dossier_source__post__isnull=False,
            event_dossier_source__event_dossier__merged_into__isnull=True,
        )
        .select_related(
            "event_dossier_source__post", "event_dossier_source__event_dossier"
        )
        .order_by("event_dossier_source__post_id", "pk")
    )
    seen_anchors = set()
    for post_id, candidates in groupby(
        claims.iterator(), key=lambda c: c.event_dossier_source.post_id
    ):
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
                    "event_dossier_source__post", "event_dossier_source__event_dossier"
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


def _identify(table, string1, *, apply_writers):
    value = string1.strip()
    if table not in {"brand", "company", "product"}:
        raise ValueError("Expected brand, company, or product")
    evidence = defaultdict(set)
    unresolved = []
    if value:
        if table == "product":
            matches = _product_evidence(value, unresolved)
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


def lookup_identifier(table: str, string1: str) -> Identification:
    """Read identity evidence without running a source-qualified writer."""
    return _identify(table, string1, apply_writers=False)


def smartidentifier(table: str, string1: str) -> Identification:
    """Resolve a typed literal and apply qualified local evidence when needed."""
    return _identify(table, string1, apply_writers=True)
