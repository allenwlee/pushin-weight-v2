"""Deterministic, bounded Product identity corroboration.

This module never downloads repository files.  It reads only public Hub JSON
metadata and requires callers to provide explicit request/deadline budgets.
"""

from __future__ import annotations

import hashlib
import logging
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlparse

import httpx
from django.db import IntegrityError, models, transaction
from django.utils import timezone

from core.account_vocabulary import code_for
from core.models import (
    Account,
    Brand,
    BrandAccount,
    BrandCompany,
    BrandDiscoveryCandidate,
    Company,
    CompanyAccount,
    EventDossier,
    Post,
    PostBrandProduct,
    Product,
    ProductVerificationProposal,
    RareTypeCategoryAssignment,
)
from core.product_vocabulary import (
    metadata_references,
    product_type_choices,
    product_type_id,
)
from core.publisher_accounts import get_publisher, publisher_links
from x_monitor.hf_client import HF_API_BASE

POLICY_VERSION = "product-x-hf-v2"
logger = logging.getLogger(__name__)
_REPO_ID = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}/[A-Za-z0-9][A-Za-z0-9._-]{0,159}$"
)
_PUBLIC_HEADERS = {"Accept": "application/json"}


@dataclass(frozen=True)
class LegitimacyDecision:
    qualifies: bool
    reason: str
    trace: tuple[str, ...]


@dataclass(frozen=True)
class HFMetadataResult:
    outcome: str
    payload: dict[str, Any] | None


@dataclass(frozen=True)
class VerificationDrainResult:
    attempted: int
    resolved: int
    deferred: int


class ProductReviewError(ValueError):
    """A fail-closed owner review validation or stale-decision error."""


def _walk_strings(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for nested in value.values():
            yield from _walk_strings(nested)
    elif isinstance(value, (list, tuple)):
        for nested in value:
            yield from _walk_strings(nested)


def _repo_from_hf_url(value: str) -> str | None:
    candidate = value.strip().rstrip(".,;:!?)]}")
    # An expanded X link can spell the exact Hub page with HTTP. Extract its
    # native identifier only. Metadata clients construct their own HTTPS URL.
    if candidate.startswith("http://huggingface.co/"):
        candidate = "https://" + candidate.removeprefix("http://")
    if not candidate.startswith("https://"):
        return None
    try:
        parsed = urlparse(candidate)
        hostname = parsed.hostname
        port = parsed.port
        username = parsed.username
        password = parsed.password
    except (TypeError, ValueError):
        return None
    if (
        parsed.scheme != "https"
        or hostname is None
        or hostname.casefold() != "huggingface.co"
        or username
        or password
        or port not in (None, 443)
        or parsed.netloc.casefold() not in {"huggingface.co", "huggingface.co:443"}
        or parsed.query
        or parsed.fragment
    ):
        return None
    parts = [part for part in parsed.path.split("/") if part]
    repo_id = "/".join(parts)
    return repo_id if len(parts) == 2 and _REPO_ID.fullmatch(repo_id) else None


def source_repo_evidence(post: Post, candidate_repo_id: str) -> dict[str, Any]:
    """Prove an exact HF repository from stored source text/entities only."""
    repo_id = candidate_repo_id.strip()
    matched_urls: list[str] = []
    values = [str(post.text or ""), *_walk_strings(post.entities or {})]
    for value in values:
        for url in re.findall(r"https?://[^\s<>\"']+", value):
            source_repo = _repo_from_hf_url(url)
            if source_repo and source_repo.casefold() == repo_id.casefold():
                matched_urls.append(url.rstrip(".,;:!?)]}"))
    return {
        "candidate_repo_id": repo_id,
        "exact_hf_repo_link": bool(matched_urls),
        "matched_hf_urls": sorted(set(matched_urls)),
    }


def _lock_proposal_dossier(proposal_id: int):
    """Use the same dossier-before-proposal lock order as release intake."""
    source_id = ProductVerificationProposal.objects.filter(pk=proposal_id).values_list(
        "source_dossier_id", flat=True
    ).first()
    if source_id is not None:
        EventDossier.objects.select_for_update().get(pk=source_id)
    return source_id


def _prior_dossier_product(*, dossier_id, brand, observed_name, repo_id=None):
    """Do not treat a dossier/brand pair as a unique Product assertion."""
    proposals = list(ProductVerificationProposal.objects.filter(
        source_dossier_id=dossier_id, review_status="approved", proposed_brand=brand,
        resolved_product__isnull=False,
    ).values("resolved_product_id", "observed_name", "candidate_repo_id"))
    name = (observed_name or "").strip().casefold()
    repo = (repo_id or "").casefold()
    product_ids = {
        row["resolved_product_id"] for row in proposals
        if (name and (row["observed_name"] or "").strip().casefold() == name)
        or (repo and (row["candidate_repo_id"] or "").casefold() == repo)
    }
    from core.release_chart_handoff import selected_p2_product

    selected = selected_p2_product(dossier_id)
    if selected and selected.brand_id == brand.pk and (
        (name and (selected.display_name or "").strip().casefold() == name)
        or (repo and (selected.repo_id or "").casefold() == repo)
    ):
        product_ids.add(selected.pk)
    if len(product_ids) > 1:
        raise ValueError("dossier_product_identity_conflict")
    return next(iter(product_ids), None)


@transaction.atomic
def decide_product_proposal(
    *,
    proposal_id: int,
    action: str,
    reviewer: str,
    reason: str,
    brand_id: str = "",
    product_type: str = "",
    catalog_mode: str = "x_only",
    new_brand_id: str = "",
    company_id: str = "",
) -> ProductVerificationProposal:
    """Apply one owner decision without provider calls or harvest mutations."""
    reviewer = reviewer.strip()
    reason = reason.strip()
    if not reviewer or not reason:
        raise ProductReviewError("reviewer and reason are required")
    if action not in {"approve", "reject"}:
        raise ProductReviewError("invalid review action")
    locked_source_id = _lock_proposal_dossier(proposal_id)
    proposal = ProductVerificationProposal.objects.select_for_update().get(
        pk=proposal_id
    )
    if proposal.source_dossier_id != locked_source_id:
        raise ProductReviewError("proposal source changed; retry the decision")
    if proposal.review_status != "pending":
        if action == "reject" and proposal.review_status == "rejected":
            return proposal
        if action == "approve" and proposal.review_status == "approved":
            product = proposal.resolved_product
            submitted_brand = brand_id or new_brand_id
            submitted_mode = "hf" if product and product.repo_id else "x_only"
            if (
                product
                and product.brand_id == submitted_brand
                and product.product_type_code == product_type
                and submitted_mode == catalog_mode
            ):
                return proposal
        raise ProductReviewError("proposal already decided")

    # An explicit owner decision fences any in-flight automatic verifier. Its
    # finalizer rechecks both this state and the cleared token before writing.
    proposal.verification_claim_token = None
    proposal.verification_claim_expires_at = None
    proposal.reviewer = reviewer
    proposal.review_reason = reason
    proposal.reviewed_at = timezone.now()
    if action == "reject":
        proposal.review_status = "rejected"
        proposal.save()
        return proposal

    if product_type not in {value for value, _label in product_type_choices()}:
        raise ProductReviewError("invalid product type")
    new_brand_id = new_brand_id.strip()
    company_id = company_id.strip()
    if brand_id and new_brand_id:
        raise ProductReviewError("choose an existing or new Brand, not both")
    if new_brand_id:
        if proposal.proposed_candidate_id is None:
            raise ProductReviewError("only candidate proposals can create a Brand")
        if not re.fullmatch(r"[a-z0-9][a-z0-9_]{1,62}", new_brand_id):
            raise ProductReviewError("invalid new Brand nickname")
        try:
            with transaction.atomic():
                brand = Brand.objects.create(
                    nickname=new_brand_id,
                    display_name=proposal.proposed_candidate.observed_name,
                )
        except IntegrityError as exc:
            raise ProductReviewError(
                "new Brand nickname already exists; select the existing Brand instead"
            ) from exc
        if company_id:
            try:
                company = Company.objects.get(pk=company_id)
            except Company.DoesNotExist as exc:
                raise ProductReviewError("unknown Company") from exc
            from core.publisher_accounts import link_brand_company

            link_brand_company(brand=brand, company=company)
        candidate = BrandDiscoveryCandidate.objects.select_for_update().get(
            pk=proposal.proposed_candidate_id
        )
        if candidate.reviewed_brand_id not in (None, brand.pk):
            raise ProductReviewError("candidate already resolved to another Brand")
        candidate.reviewed_brand = brand
        candidate.verification_status = "confirmed"
        candidate.reviewer = reviewer
        candidate.review_note = reason
        candidate.reviewed_at = timezone.now()
        candidate.save()
    else:
        try:
            brand = Brand.objects.get(pk=brand_id, is_sentinel=False)
        except Brand.DoesNotExist as exc:
            raise ProductReviewError("unknown product brand") from exc
    if catalog_mode not in {"x_only", "hf"}:
        raise ProductReviewError("invalid catalog mode")
    repo_id = None
    if catalog_mode == "hf":
        if (
            proposal.hf_outcome != ProductVerificationProposal.HFOutcome.MATCHED
            or not _REPO_ID.fullmatch(proposal.candidate_repo_id)
        ):
            raise ProductReviewError("HF approval requires matched exact metadata")
        repo_id = proposal.candidate_repo_id

    product = None
    if proposal.source_dossier_id:
        EventDossier.objects.select_for_update().get(pk=proposal.source_dossier_id)
        try:
            prior_product_id = _prior_dossier_product(
                dossier_id=proposal.source_dossier_id, brand=brand,
                observed_name=proposal.observed_name, repo_id=repo_id,
            )
        except ValueError as exc:
            raise ProductReviewError(str(exc)) from exc
        if prior_product_id is not None:
            product = Product.objects.select_for_update().get(pk=prior_product_id)
    if repo_id:
        repo_product = (
            Product.objects.select_for_update().filter(repo_id=repo_id).first()
        )
        if product is not None:
            if repo_product is not None and repo_product.pk != product.pk:
                raise ProductReviewError(
                    "repository already resolves to another Product"
                )
            if product.repo_id not in (None, repo_id):
                raise ProductReviewError(
                    "release already resolves to another repository"
                )
            product.repo_id = repo_id
            product.raw = proposal.hf_evidence
            product.save(update_fields=["repo_id", "raw", "updated_at"])
        else:
            from core.product_identity import register_hf_product

            product, _created = register_hf_product(
                repo_id,
                defaults={
                    "brand": brand,
                    "display_name": proposal.observed_name,
                    "product_type_id": product_type_id(product_type),
                    "raw": proposal.hf_evidence,
                },
            )
            product = Product.objects.select_for_update().get(pk=product.pk)
        if product.brand_id not in (None, brand.pk):
            raise ProductReviewError("repository belongs to another Brand")
    if product is None:
        from core.product_identity import find_or_create_product

        product, _created = find_or_create_product(
            defaults={"repo_id": repo_id, "brand": brand, "display_name": proposal.observed_name,
                      "product_type_id": product_type_id(product_type),
                      "raw": proposal.hf_evidence if repo_id else None},
            allow_new=True,
        )
    else:
        product.brand = brand
        product.product_type_id = product_type_id(product_type)
        if not product.display_name:
            product.display_name = proposal.observed_name
        product.save(update_fields=["brand", "product_type", "display_name", "updated_at"])

    from core.product_identity_locks import lock_product_evidence_names

    lock_product_evidence_names([proposal.observed_name])
    PostBrandProduct.objects.get_or_create(
        post=proposal.source_post,
        brand=brand,
        product=product,
        defaults={
            "observed_name": proposal.observed_name,
            "source_evidence": {
                "proposal_key": proposal.proposal_key,
                "decision": "owner_approved",
            },
            "verification_policy_version": proposal.policy_version,
        },
    )
    proposal.proposed_brand = brand
    proposal.proposed_candidate = None
    proposal.resolved_product = product
    proposal.review_status = "approved"
    proposal.rule_trace = [*proposal.rule_trace, "owner_override:catalog_identity"]
    proposal.save()
    return proposal


def evaluate_known_publisher(
    *, account: Account, brand: Brand, namespace: str
) -> LegitimacyDecision:
    """Accept only a stable tracked official account and confirmed HF owner."""
    official = BrandAccount.objects.filter(account__data_source_id="x").filter(
        account_id=account.pk, brand_id=brand.pk, role_id="official"
    ).exists()
    company_ids = BrandCompany.objects.filter(brand_id=brand.pk).values_list(
        "company_id", flat=True
    )
    owned_namespace = publisher_links(source="hf", identifier=namespace, confirmed=True).filter(company_id__in=company_ids).exists()
    trace = (
        f"stable_account_id:{account.pk}",
        f"tracked_official:{str(official).lower()}",
        f"confirmed_hf_owner:{str(owned_namespace).lower()}",
        f"blue_subscription:{str(bool(account.is_blue_verified)).lower()}",
    )
    if not official:
        return LegitimacyDecision(False, "account_not_tracked_official", trace)
    if not owned_namespace:
        return LegitimacyDecision(False, "hf_namespace_not_confirmed_for_owner", trace)
    return LegitimacyDecision(True, "known_official_publisher", trace)


def _normalized_identity(value: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").casefold())


def _proposal_source_gate(
    proposal: ProductVerificationProposal, *, namespace: str
) -> LegitimacyDecision:
    """Evaluate immutable source evidence plus current stable Account identity."""
    from core.models import EventDossierClaim

    if proposal.source_dossier_id and EventDossierClaim.objects.filter(
        event_dossier_source__event_dossier_id=proposal.source_dossier_id,
        extraction_version__startswith="pulse-classified-findings-v1:",
        event_dossier_source__post_id=proposal.source_post_id,
    ).exists():
        from core.classified_product_releases import read_publication_findings

        selected = read_publication_findings(proposal.source_post_id)
        dossier = proposal.source_dossier
        visited = set()
        while dossier.merged_into_id and dossier.pk not in visited:
            visited.add(dossier.pk)
            dossier = dossier.merged_into
        if (dossier.pk in visited or selected is None
                or not any(row["dossier_id"] == str(dossier.pk) for row in selected)):
            return LegitimacyDecision(False, "release_evidence_stale", ("selected_release_evidence:stale",))
    evidence = proposal.account_evidence or {}
    current_handle = str(proposal.account.handle or "").removeprefix("@")
    source_handle = str(proposal.account_handle_snapshot or "").removeprefix("@")
    post_handle = str(proposal.source_post.author_handle or "").removeprefix("@")
    handles_stable = bool(current_handle and source_handle and post_handle) and (
        current_handle.casefold() == source_handle.casefold() == post_handle.casefold()
    )
    source_account_id = str(evidence.get("stable_account_id") or "")
    account_stable = source_account_id in {str(proposal.account_id), proposal.account.author_id} and str(
        proposal.source_post.author_id or ""
    ) == str(proposal.account_id)
    explicit_repo = bool(evidence.get("exact_hf_repo_link"))
    trace = (
        f"source_stable_account_id:{str(account_stable).lower()}",
        f"source_handle_unchanged:{str(handles_stable).lower()}",
        f"source_exact_hf_repo_link:{str(explicit_repo).lower()}",
    )
    if not account_stable:
        return LegitimacyDecision(False, "source_account_id_conflict", trace)
    if not handles_stable:
        return LegitimacyDecision(False, "source_handle_changed", trace)
    if not explicit_repo:
        return LegitimacyDecision(False, "source_exact_repo_link_missing", trace)
    if proposal.candidate_repo_id.split("/", 1)[0].casefold() != namespace.casefold():
        return LegitimacyDecision(False, "source_namespace_conflict", trace)
    return LegitimacyDecision(True, "source_identity_stable", trace)


def _evaluate_new_publisher_source(
    proposal: ProductVerificationProposal, *, namespace: str, allow_source_declaration: bool = False
) -> LegitimacyDecision:
    source = _proposal_source_gate(proposal, namespace=namespace)
    account_type = str(code_for(proposal.account, "verified_type") or "")
    post_type = str(code_for(proposal.source_post, "author_verified_type") or "")
    is_business = (
        account_type.casefold() == "business" and post_type.casefold() == "business"
    )
    candidate = proposal.proposed_candidate
    correlated = bool(candidate) and _normalized_identity(candidate.observed_name) in {
        _normalized_identity(namespace),
        _normalized_identity(proposal.account.handle),
    }
    declared = False
    if allow_source_declaration and proposal.observed_name and proposal.source_post.text:
        from core.product_release_intake import SourceRecord, TextEvidence, detect

        post = proposal.source_post
        detected = detect(SourceRecord(
            "post", str(post.pk), (TextEvidence("post-text", "raw", post.text),)
        ))
        name = re.escape(proposal.observed_name)
        pattern = (r"^\s*(?:we|i)(?:['’]ve)?\s+(?:(?:are|have|today|now)\s+){0,2}"
                   r"(?:announc(?:e|ed|ing)|releas(?:e|ed|ing)|launch(?:ed|ing)?)\s+"
                   r"(?:(?:our|the|new)\s+){0,2}" + name + r"(?![\w.-])")
        declared = bool(not post.is_retweet and detected
                        and not set(detected.cautions) & {"future_or_uncertain", "negated", "question", "reshare"}
                        and re.search(pattern, post.text, flags=re.IGNORECASE))
    trace = (
        *source.trace,
        f"x_business_gold:{str(is_business).lower()}",
        f"candidate_publisher_correlation:{str(correlated).lower()}",
        f"source_first_person_declaration:{str(declared).lower()}",
        f"blue_subscription:{str(bool(proposal.account.is_blue_verified)).lower()}",
    )
    if not source.qualifies:
        return LegitimacyDecision(False, source.reason, trace)
    if not is_business and not declared:
        return LegitimacyDecision(False, "x_business_gold_missing", trace)
    if not correlated:
        return LegitimacyDecision(False, "candidate_publisher_not_correlated", trace)
    return LegitimacyDecision(True, "new_publisher_source_qualified", trace)


def exact_model_metadata(
    repo_id: str,
    *,
    client: httpx.Client,
    deadline: datetime | None = None,
) -> HFMetadataResult:
    """Fetch one exact model metadata document, once, with explicit outcomes."""
    if not _REPO_ID.fullmatch(repo_id):
        return HFMetadataResult("malformed", None)
    if deadline is not None and timezone.now() >= deadline:
        return HFMetadataResult("deferred", None)
    try:
        response = client.get(
            f"{HF_API_BASE}/models/{repo_id}", headers=_PUBLIC_HEADERS, timeout=2.0
        )
    except httpx.TimeoutException:
        return HFMetadataResult("timeout", None)
    except httpx.HTTPError:
        return HFMetadataResult("error", None)
    if response.status_code == 404:
        return HFMetadataResult("missing", None)
    if response.status_code in (401, 403):
        return HFMetadataResult("private", None)
    if response.status_code == 429:
        return HFMetadataResult("throttled", None)
    if response.status_code != 200:
        return HFMetadataResult("error", None)
    try:
        payload = response.json()
    except ValueError:
        return HFMetadataResult("malformed", None)
    if not isinstance(payload, dict):
        return HFMetadataResult("malformed", None)
    returned_id = str(payload.get("id") or payload.get("modelId") or "")
    if returned_id.casefold() != repo_id.casefold():
        return HFMetadataResult("malformed", None)
    returned_author = payload.get("author")
    if (
        returned_author is not None
        and str(returned_author).casefold() != repo_id.split("/", 1)[0].casefold()
    ):
        return HFMetadataResult("malformed", payload)
    return HFMetadataResult("matched", payload)


def hf_org_socials(
    namespace: str,
    *,
    client: httpx.Client,
    deadline: datetime | None = None,
) -> HFMetadataResult:
    """Fetch the official organization social-handle document once."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}", namespace):
        return HFMetadataResult("malformed", None)
    if deadline is not None and timezone.now() >= deadline:
        return HFMetadataResult("deferred", None)
    try:
        response = client.get(
            f"{HF_API_BASE}/organizations/{namespace}/socials",
            headers=_PUBLIC_HEADERS,
            timeout=2.0,
        )
    except httpx.TimeoutException:
        return HFMetadataResult("timeout", None)
    except httpx.HTTPError:
        return HFMetadataResult("error", None)
    if response.status_code == 404:
        return HFMetadataResult("missing", None)
    if response.status_code in (401, 403):
        return HFMetadataResult("private", None)
    if response.status_code == 429:
        return HFMetadataResult("throttled", None)
    if response.status_code != 200:
        return HFMetadataResult("error", None)
    try:
        payload = response.json()
    except ValueError:
        return HFMetadataResult("malformed", None)
    if not isinstance(payload, dict):
        return HFMetadataResult("malformed", None)
    if str(payload.get("org") or "").casefold() != namespace.casefold():
        return HFMetadataResult("malformed", payload)
    handles = payload.get("socialHandles")
    if not isinstance(handles, dict):
        return HFMetadataResult("malformed", payload)
    return HFMetadataResult("matched", payload)


def _product_defaults(
    payload: dict[str, Any], *, brand: Brand, hf_org: CompanyAccount | None
) -> dict[str, Any]:
    values: dict[str, Any] = {
        "brand": brand,
        "publisher_account": hf_org.account if hf_org else None,
        "hf_type": "model",
        "display_name": str(payload.get("id") or "").split("/", 1)[-1],
        "raw": payload,
    }
    field_keys = {
        "author": ("author",),
        "sha": ("sha",),
        "private": ("private",),
        "gated": ("gated",),
        "disabled": ("disabled",),
        "pipeline_tag": ("pipeline_tag", "pipelineTag"),
        "library_name": ("library_name", "libraryName"),
        "downloads": ("downloads",),
        "downloads_all_time": ("downloads_all_time", "downloadsAllTime"),
        "likes": ("likes",),
        "trending_score": ("trending_score", "trendingScore"),
        "paperswithcode_id": ("paperswithcode_id", "paperswithcodeId"),
        "created_at": ("created_at", "createdAt"),
        "last_modified": ("last_modified", "lastModified"),
        "tags": ("tags",),
        "siblings": ("siblings",),
        "card_data": ("card_data", "cardData"),
        "config": ("config",),
        "spaces": ("spaces",),
    }
    for field, keys in field_keys.items():
        for key in keys:
            if key in payload:
                values[field] = payload[key]
                break
    return metadata_references(values, source_id="hf")


def _upsert_hf_product(
    *,
    repo_id: str,
    brand: Brand,
    hf_org: CompanyAccount | None,
    metadata: dict[str, Any],
    product_type: str,
    source_dossier: EventDossier | None = None,
    observed_name: str = "",
) -> Product:
    """Converge an exact repo with any approved X-only release Product."""
    product = None
    if source_dossier is not None:
        EventDossier.objects.select_for_update().get(pk=source_dossier.pk)
        prior_product_id = _prior_dossier_product(
            dossier_id=source_dossier.pk, brand=brand,
            observed_name=observed_name, repo_id=repo_id,
        )
        if prior_product_id is not None:
            product = Product.objects.select_for_update().get(pk=prior_product_id)

    repo_product = Product.objects.select_for_update().filter(repo_id=repo_id).first()
    if (
        product is not None
        and repo_product is not None
        and repo_product.pk != product.pk
    ):
        raise ValueError("repository_product_conflict")
    if product is None:
        product = repo_product

    defaults = _product_defaults(metadata, brand=brand, hf_org=hf_org)
    defaults["product_type_id"] = product_type_id(product_type)
    if product is None:
        from core.product_identity import register_hf_product

        product, _created = register_hf_product(repo_id, defaults=defaults)
        product = Product.objects.select_for_update().get(pk=product.pk)
    if product.brand_id not in (None, brand.pk):
        raise ValueError("product_owner_conflict")
    if product.publisher_account_id not in (None, hf_org.account_id if hf_org else None):
        raise ValueError("product_owner_conflict")
    if product.repo_id not in (None, repo_id):
        raise ValueError("product_repository_conflict")
    legacy_types = {"llm-model": "model-llm", "other-ai-model": "model-other"}
    existing_type = product.product_type_code
    if legacy_types.get(existing_type, existing_type) not in (None, product_type):
        raise ValueError("product_type_conflict")
    if existing_type in legacy_types:
        # Preserve the historical Product row while accepting its equivalent category.
        defaults.pop("product_type_id", None)
    product.repo_id = repo_id
    defaults["raw"] = {
        **(product.raw if isinstance(product.raw, dict) else {}),
        **metadata,
    }
    for field, value in defaults.items():
        setattr(product, field, value)
    if existing_type in legacy_types:
        # The database rejects even a no-op write of a retired category.
        product.save(update_fields=set(defaults) | {"repo_id", "updated_at"})
    else:
        product.save()
    return product


@transaction.atomic
def attach_verified_product(
    *,
    post: Post,
    brand: Brand,
    repo_id: str,
    observed_name: str,
    account: Account,
    metadata: dict[str, Any],
    evidence: dict[str, Any],
    product_type: str,
    policy_version: str = POLICY_VERSION,
    source_dossier: EventDossier | None = None,
) -> Product:
    if product_type not in {value for value, _label in product_type_choices()}:
        raise ValueError("invalid_product_type")
    if not _REPO_ID.fullmatch(repo_id):
        raise ValueError("malformed_repo_id")
    returned_id = str(metadata.get("id") or metadata.get("modelId") or "")
    if returned_id.casefold() != repo_id.casefold():
        raise ValueError("metadata_identity_mismatch")
    namespace = repo_id.split("/", 1)[0]
    decision = evaluate_known_publisher(
        account=account, brand=brand, namespace=namespace
    )
    if not decision.qualifies:
        raise ValueError(decision.reason)
    hf_org = get_publisher(source="hf", identifier=namespace, confirmed=True, lock=True)
    product = _upsert_hf_product(
        repo_id=repo_id,
        brand=brand,
        hf_org=hf_org,
        metadata=metadata,
        product_type=product_type,
        source_dossier=source_dossier,
        observed_name=observed_name,
    )
    from core.product_identity_locks import lock_product_evidence_names

    lock_product_evidence_names([observed_name])
    PostBrandProduct.objects.get_or_create(
        post=post,
        brand=brand,
        product=product,
        defaults={
            "observed_name": observed_name,
            "source_evidence": evidence,
            "verification_policy_version": policy_version,
        },
    )
    return product


def proposal_key(
    *, post_id: str, account_id: str, observed_name: str, repo_id: str
) -> str:
    material = f"{post_id}\0{account_id}\0{observed_name}\0{repo_id.casefold()}"
    return hashlib.sha256(material.encode()).hexdigest()


def _proposal_categories(proposal: ProductVerificationProposal) -> list[str]:
    filters: dict[str, Any] = {"post_id": proposal.source_post_id}
    if proposal.proposed_brand_id:
        filters["brand_id"] = proposal.proposed_brand_id
    else:
        filters["brand_discovery_candidate_id"] = proposal.proposed_candidate_id
    recorded = RareTypeCategoryAssignment.objects.filter(**filters).values_list("category", flat=True).distinct()
    translated = set()
    for code in recorded:
        if code == "agent-harness":
            translated.update(("agent", "harness"))
        else:
            translated.add({"llm-model": "model-llm", "other-ai-model": "model-other"}.get(code, code))
        if len(translated) > 1:
            break
    return sorted(translated)


def _release_claim(proposal: ProductVerificationProposal) -> None:
    proposal.verification_claim_token = None
    proposal.verification_claim_expires_at = None


def _transient_next_attempt(outcome: str):
    if outcome in {"timeout", "throttled", "error"}:
        return timezone.now() + timedelta(minutes=15)
    return None


@transaction.atomic
def _record_hf_outcome(
    proposal_id: int,
    claim_token: uuid.UUID,
    result: HFMetadataResult,
    *,
    evidence_key: str | None = None,
) -> bool:
    proposal = ProductVerificationProposal.objects.select_for_update().get(
        pk=proposal_id
    )
    if (
        proposal.verification_claim_token != claim_token
        or proposal.review_status != "pending"
    ):
        return False
    evidence = dict(proposal.hf_evidence or {})
    if evidence_key and result.payload is not None:
        evidence[evidence_key] = result.payload
    elif result.payload is not None:
        evidence = result.payload
    proposal.hf_evidence = evidence
    proposal.hf_outcome = result.outcome
    proposal.attempted_at = timezone.now()
    proposal.next_attempt_at = _transient_next_attempt(result.outcome)
    _release_claim(proposal)
    proposal.save()
    return True


@transaction.atomic
def _record_exact_for_socials(
    proposal_id: int, claim_token: uuid.UUID, payload: dict[str, Any]
) -> bool:
    proposal = ProductVerificationProposal.objects.select_for_update().get(
        pk=proposal_id
    )
    if (
        proposal.verification_claim_token != claim_token
        or proposal.review_status != "pending"
    ):
        return False
    proposal.hf_evidence = {
        **dict(proposal.hf_evidence or {}),
        "_exact_model": payload,
    }
    proposal.hf_outcome = ProductVerificationProposal.HFOutcome.DEFERRED
    proposal.attempted_at = timezone.now()
    proposal.next_attempt_at = None
    proposal.rule_trace = [
        *proposal.rule_trace,
        "exact_model_metadata_cached:awaiting_hf_org_socials",
    ]
    _release_claim(proposal)
    proposal.save()
    return True


@transaction.atomic
def _stop_automatic_verification(
    proposal_id: int,
    claim_token: uuid.UUID,
    decision: LegitimacyDecision,
) -> bool:
    proposal = ProductVerificationProposal.objects.select_for_update().get(
        pk=proposal_id
    )
    if (
        proposal.verification_claim_token != claim_token
        or proposal.review_status != "pending"
    ):
        return False
    proposal.hf_outcome = ProductVerificationProposal.HFOutcome.DEFERRED
    proposal.next_attempt_at = None
    proposal.rule_trace = [
        *decision.trace,
        "automatic_verification_stopped",
        f"automatic_verification_stopped:{decision.reason}",
    ]
    _release_claim(proposal)
    proposal.save()
    return True


def _brand_slug_for_namespace(namespace: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", namespace.casefold()).strip("_")[:63]


@transaction.atomic
def _finalize_new_publisher(
    proposal_id: int,
    claim_token: uuid.UUID,
    *,
    model_payload: dict[str, Any],
    socials_payload: dict[str, Any],
    allow_source_declaration: bool = False,
) -> bool:
    locked_source_id = _lock_proposal_dossier(proposal_id)
    proposal = (
        ProductVerificationProposal.objects.select_related(
            "proposed_candidate", "account", "source_post", "source_dossier"
        )
        .select_for_update(of=("self",))
        .get(pk=proposal_id)
    )
    if proposal.source_dossier_id != locked_source_id:
        return False
    if (
        proposal.verification_claim_token != claim_token
        or proposal.review_status != "pending"
    ):
        return False
    proposal.account = Account.x.select_for_update().get(pk=proposal.account_id)
    candidate = BrandDiscoveryCandidate.objects.select_for_update().get(
        pk=proposal.proposed_candidate_id
    )
    if candidate.verification_status in {"rejected", "needs_review"}:
        proposal.rule_trace = [*proposal.rule_trace, "automatic_verification_stopped:candidate_review"]
        _release_claim(proposal)
        proposal.save()
        return False
    namespace = proposal.candidate_repo_id.split("/", 1)[0]
    decision = _evaluate_new_publisher_source(
        proposal, namespace=namespace, allow_source_declaration=allow_source_declaration
    )
    if not decision.qualifies:
        proposal.hf_outcome = ProductVerificationProposal.HFOutcome.DEFERRED
        proposal.rule_trace = [
            *decision.trace,
            "automatic_verification_stopped",
            f"automatic_verification_stopped:{decision.reason}",
        ]
        _release_claim(proposal)
        proposal.save()
        return False
    twitter_handle = str(
        (socials_payload.get("socialHandles") or {}).get("twitter") or ""
    ).removeprefix("@")
    if (
        str(socials_payload.get("org") or socials_payload.get("user") or "").casefold() != namespace.casefold()
        or not twitter_handle
        or twitter_handle.casefold()
        != str(proposal.account.handle or "").removeprefix("@").casefold()
    ):
        _release_claim(proposal)
        proposal.hf_outcome = ProductVerificationProposal.HFOutcome.MATCHED
        proposal.hf_evidence = {
            **dict(proposal.hf_evidence or {}),
            "_hf_org_socials": socials_payload,
        }
        proposal.rule_trace = [
            *decision.trace,
            "automatic_verification_stopped",
            "automatic_verification_stopped:hf_social_handle_conflict",
        ]
        proposal.save()
        return False

    categories = _proposal_categories(proposal)
    if len(categories) != 1:
        raise ValueError("product_category_ambiguous")
    if candidate.reviewed_brand_id:
        brand = Brand.objects.select_for_update().get(pk=candidate.reviewed_brand_id)
    else:
        brand_id = _brand_slug_for_namespace(namespace)
        if not brand_id:
            raise ValueError("publisher_brand_id_invalid")
        if Brand.objects.filter(pk=brand_id).exists():
            raise ValueError("publisher_brand_collision")
        try:
            brand = Brand.objects.create(
                nickname=brand_id,
                display_name=candidate.observed_name,
            )
        except IntegrityError as exc:
            raise ValueError("publisher_brand_collision") from exc
        candidate.reviewed_brand = brand
        candidate.verification_status = "confirmed"
        candidate.reviewer = f"automatic:{POLICY_VERSION}"
        candidate.review_note = "Exact X/HF repository/social cross-links and source qualification"
        candidate.reviewed_at = timezone.now()
        candidate.save()

    hf_org = (
        publisher_links(source="hf", identifier=namespace, confirmed=True, lock=True)
        .first()
    )
    if hf_org:
        existing_company_ids = set(
            BrandCompany.objects.filter(brand=brand).values_list(
                "company_id", flat=True
            )
        )
        if existing_company_ids and hf_org.company_id not in existing_company_ids:
            raise ValueError("publisher_company_owner_conflict")
        from core.publisher_accounts import link_brand_company

        link_brand_company(brand=brand, company=hf_org.company)

    product = _upsert_hf_product(
        repo_id=proposal.candidate_repo_id,
        brand=brand,
        hf_org=hf_org,
        metadata=model_payload,
        product_type=categories[0],
        source_dossier=proposal.source_dossier,
        observed_name=proposal.observed_name,
    )
    from core.product_identity_locks import lock_product_evidence_names

    lock_product_evidence_names([proposal.observed_name])
    PostBrandProduct.objects.get_or_create(
        post=proposal.source_post,
        brand=brand,
        product=product,
        defaults={
            "observed_name": proposal.observed_name,
            "source_evidence": {"proposal_key": proposal.proposal_key},
            "verification_policy_version": proposal.policy_version,
        },
    )
    proposal.proposed_brand = brand
    proposal.proposed_candidate = None
    proposal.resolved_product = product
    proposal.hf_outcome = ProductVerificationProposal.HFOutcome.MATCHED
    proposal.hf_evidence = {
        **dict(proposal.hf_evidence or {}),
        "_exact_model": model_payload,
        "_hf_org_socials": socials_payload,
    }
    proposal.rule_trace = [*decision.trace, "hf_social_handle_match:true"]
    proposal.review_status = "approved"
    proposal.review_reason = "automatic_cross_platform_publisher"
    proposal.reviewed_at = timezone.now()
    _release_claim(proposal)
    proposal.save()
    return True


@transaction.atomic
def _finalize_known_publisher(
    proposal_id: int,
    claim_token: uuid.UUID,
    result: HFMetadataResult,
) -> bool:
    locked_source_id = _lock_proposal_dossier(proposal_id)
    proposal = (
        ProductVerificationProposal.objects.select_related(
            "account", "proposed_brand", "source_post"
        )
        .select_for_update(of=("self",))
        .get(pk=proposal_id)
    )
    if proposal.source_dossier_id != locked_source_id:
        return False
    if (
        proposal.verification_claim_token != claim_token
        or proposal.review_status != "pending"
    ):
        return False
    proposal.account = Account.x.select_for_update().get(pk=proposal.account_id)
    proposal.attempted_at = timezone.now()
    proposal.hf_outcome = result.outcome
    proposal.hf_evidence = result.payload or {}
    proposal.next_attempt_at = _transient_next_attempt(result.outcome)
    did_resolve = False
    try:
        if result.outcome == "matched" and proposal.proposed_brand_id:
            categories = _proposal_categories(proposal)
            namespace = proposal.candidate_repo_id.split("/", 1)[0]
            decision = evaluate_known_publisher(
                account=proposal.account,
                brand=proposal.proposed_brand,
                namespace=namespace,
            )
            trace = list(decision.trace)
            if proposal.policy_version == POLICY_VERSION:
                source = _proposal_source_gate(proposal, namespace=namespace)
                trace.extend(source.trace)
                if not source.qualifies:
                    decision = source
            proposal.rule_trace = trace
            if decision.qualifies and len(categories) == 1:
                proposal.resolved_product = attach_verified_product(
                    post=proposal.source_post,
                    brand=proposal.proposed_brand,
                    repo_id=proposal.candidate_repo_id,
                    observed_name=proposal.observed_name,
                    account=proposal.account,
                    metadata=result.payload or {},
                    evidence={"proposal_key": proposal.proposal_key},
                    product_type=categories[0],
                    policy_version=proposal.policy_version,
                    source_dossier=proposal.source_dossier,
                )
                proposal.review_status = "approved"
                proposal.review_reason = "automatic_known_publisher"
                proposal.reviewed_at = timezone.now()
                did_resolve = True
    except (IntegrityError, ValueError) as exc:
        logger.warning(
            "product verification proposal %s retained for review: %s",
            proposal.pk,
            type(exc).__name__,
        )
        proposal.rule_trace = [
            *proposal.rule_trace,
            f"resolution_error:{type(exc).__name__}",
        ]
    _release_claim(proposal)
    proposal.save()
    return did_resolve


def drain_pending_verifications(
    *, max_requests: int, deadline: Any, client: httpx.Client | None = None
) -> VerificationDrainResult:
    """Drain due proposals after critical post-fetch work, within caller limits."""
    if max_requests < 1:
        return VerificationDrainResult(0, 0, 0)
    from monitor.pulse_processing import identity_application, identity_control_selected

    controlled = identity_control_selected()
    if controlled:
        with identity_application() as boundary:
            if boundary.status != "running":
                return VerificationDrainResult(0, 0, 0)
    owned_client = client is None
    http = client or httpx.Client(timeout=2.0)
    attempted = resolved = deferred = 0
    try:
        for _slot in range(max_requests):
            if controlled:
                with identity_application() as boundary:
                    if boundary.status != "running":
                        break
            now = timezone.now()
            claim_token = uuid.uuid4()
            with transaction.atomic():
                proposal = (
                    ProductVerificationProposal.objects.select_for_update(
                        skip_locked=True
                    )
                    .filter(
                        review_status="pending",
                        hf_outcome__in=[
                            ProductVerificationProposal.HFOutcome.PENDING,
                            ProductVerificationProposal.HFOutcome.DEFERRED,
                            ProductVerificationProposal.HFOutcome.TIMEOUT,
                            ProductVerificationProposal.HFOutcome.THROTTLED,
                            ProductVerificationProposal.HFOutcome.ERROR,
                        ],
                    )
                    .exclude(candidate_repo_id="")
                    .exclude(rule_trace__contains=["automatic_verification_stopped"])
                    .filter(
                        models.Q(next_attempt_at__isnull=True)
                        | models.Q(next_attempt_at__lte=now),
                        models.Q(verification_claim_expires_at__isnull=True)
                        | models.Q(verification_claim_expires_at__lte=now),
                    )
                    .order_by("created_at", "id")
                    .first()
                )
                if proposal is None:
                    break
                proposal.verification_claim_token = claim_token
                proposal.verification_claim_expires_at = now + timedelta(minutes=2)
                proposal.save(
                    update_fields=[
                        "verification_claim_token",
                        "verification_claim_expires_at",
                        "updated_at",
                    ]
                )
            namespace = proposal.candidate_repo_id.split("/", 1)[0]
            if proposal.policy_version == POLICY_VERSION:
                if proposal.proposed_candidate_id:
                    source_decision = _evaluate_new_publisher_source(
                        proposal, namespace=namespace
                    )
                else:
                    source_decision = _proposal_source_gate(
                        proposal, namespace=namespace
                    )
                if not source_decision.qualifies:
                    _stop_automatic_verification(
                        proposal.pk, claim_token, source_decision
                    )
                    deferred += 1
                    continue
            if deadline is not None and not deadline.can_start(2.0):
                _record_hf_outcome(
                    proposal.pk,
                    claim_token,
                    HFMetadataResult("deferred", None),
                )
                deferred += 1
                break
            exact_payload = (proposal.hf_evidence or {}).get("_exact_model")
            if proposal.proposed_candidate_id and isinstance(exact_payload, dict):
                saved_socials = (proposal.hf_evidence or {}).get("_validated_hf_org_socials")
                if isinstance(saved_socials, dict):
                    result = HFMetadataResult("matched", saved_socials)
                else:
                    result = hf_org_socials(namespace, client=http)
                    attempted += 1
                if result.outcome != "matched":
                    _record_hf_outcome(
                        proposal.pk,
                        claim_token,
                        result,
                        evidence_key="_hf_org_socials",
                    )
                    continue
                try:
                    if controlled:
                        with identity_application() as boundary:
                            if boundary.status != "running":
                                _record_hf_outcome(proposal.pk, claim_token, HFMetadataResult("deferred", result.payload),
                                                   evidence_key="_validated_hf_org_socials")
                                deferred += 1
                                break
                            resolved += int(_finalize_new_publisher(
                                proposal.pk, claim_token, model_payload=exact_payload,
                                socials_payload=result.payload or {},
                            ))
                    else:
                        resolved += int(_finalize_new_publisher(
                            proposal.pk, claim_token, model_payload=exact_payload,
                            socials_payload=result.payload or {},
                        ))
                except (IntegrityError, ValueError) as exc:
                    logger.warning(
                        "product verification proposal %s retained for review: %s",
                        proposal.pk,
                        type(exc).__name__,
                    )
                    _stop_automatic_verification(
                        proposal.pk,
                        claim_token,
                        LegitimacyDecision(
                            False,
                            f"resolution_error:{type(exc).__name__}",
                            tuple(proposal.rule_trace),
                        ),
                    )
                continue

            if not proposal.proposed_candidate_id and isinstance(exact_payload, dict):
                result = HFMetadataResult("matched", exact_payload)
            else:
                result = exact_model_metadata(proposal.candidate_repo_id, client=http)
                attempted += 1
            if proposal.proposed_candidate_id and result.outcome == "matched":
                if _record_exact_for_socials(
                    proposal.pk, claim_token, result.payload or {}
                ):
                    deferred += 1
            else:
                if controlled:
                    with identity_application() as boundary:
                        if boundary.status != "running":
                            if result.outcome == "matched":
                                _record_exact_for_socials(proposal.pk, claim_token, result.payload or {})
                            else:
                                _record_hf_outcome(proposal.pk, claim_token, result, evidence_key="_rejected_model")
                            deferred += 1
                            break
                        resolved += int(_finalize_known_publisher(proposal.pk, claim_token, result))
                else:
                    resolved += int(_finalize_known_publisher(proposal.pk, claim_token, result))
    finally:
        if owned_client:
            http.close()
    return VerificationDrainResult(attempted, resolved, deferred)
