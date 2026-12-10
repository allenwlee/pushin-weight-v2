"""Reviewed catalog crosswalks reuse native accounts and canonical subjects.

Candidates remain evidence until an operator admits their qualified relation.
Catalog mappings never become numeric mappings by changing their purpose.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from django.db import OperationalError, connection, transaction
from django.db.models import F, Q
from django.utils import timezone

from core.benchmark_metric_identity import validate_evidence_url
from core.benchmark_metric_store import safe_payload
from core.identifier_namespaces import namespace_id
from core.measurement_taxonomy import digest, require
from core.models import (
    Account,
    BrandAccount,
    BrandCompany,
    CollectionObservation,
    CompanyAccount,
    DataSource,
    MeasurementSubject,
    SourceSubjectMapping,
)

RELEASE_IDENTIFIER_SCOPES = {
    "hf": "model", "github": "repository_id", "openrouter": "rankings_permaslug",
    "arena": "arena_model_name", "opencode": "model_id",
}

RELATION_ROLES = {
    "dedicated_model",
    "dedicated_product",
    "family_repository",
    "implementation",
    "recipe",
    "agent_harness",
}
DEDICATED_ROLES = frozenset({"dedicated_model", "dedicated_product"})
HF_REPOSITORY_OWNERSHIP = "pulse-hf-repository-owner-v1"


def dedicated_product_mapping(mapping):
    roles = {getattr(mapping, "identity_snapshot", {}).get("role"), getattr(mapping, "identifier_metadata", {}).get("role")} - {None, ""}
    return bool(roles) and roles <= DEDICATED_ROLES


class MappingBusy(ValueError):
    """Another transaction is reviewing this exact native identity."""


class MappingConflict(ValueError):
    """The dedicated native identity is already linked to another product."""


def current_claim_support(unreviewed):
    """Before review use the writer's qualified evidence; thereafter use its current decision."""
    from core.event_dossiers import unbound_review_q

    # A machine provisional review is not a decision; the writer's own evidence
    # keeps counting until a binding review disposes of each claim.
    return (
        unbound_review_q("event_dossier_source__event_dossier__current_review") & unreviewed
        | Q(review_decisions__disposition="accepted",
            review_decisions__review_id=F("event_dossier_source__event_dossier__current_review_id"),
            event_dossier_source__event_dossier__current_review__review_state="confirmed")
    )


def exact_hf_publisher_claims(account, product):
    """Source-backed repository ownership retained by the exact capture writer."""
    from core.models import EventDossierClaim

    return EventDossierClaim.objects.filter(
        current_claim_support(Q()), reported_product=product,
        claim_kind_reference__code="release_context",
        source_archive_id__isnull=False,
        extraction_version=HF_REPOSITORY_OWNERSHIP,
        scope_key=f"{HF_REPOSITORY_OWNERSHIP}:{account.pk}",
        source_locator=f"https://huggingface.co/{product.repo_id}",
        event_dossier_source__collection_observation__product=product,
        event_dossier_source__collection_observation__projection_kind="hf-release-exact-v1",
        event_dossier_source__collection_observation__status="ok",
        event_dossier_source__collection_observation__source_identifier__iexact=product.repo_id,
    )


def qualified_catalog_ownership(account, subject=None, *, product=None):
    """Catalog-only publisher fallback; numeric qualification stays unchanged."""
    if product is None and subject is not None and subject.subject_kind == "product":
        product = subject.product
    if product is not None:
        official = list(
            CompanyAccount.objects.filter(account=account, role_id="official").values(
                "company_id", "ownership_confirmed"
            )
        )
        owners = {row["company_id"] for row in official}
        if len(owners) > 1 or (
            account.data_source_id == "hf"
            and any(row["ownership_confirmed"] is not True for row in official)
        ):
            return False
        companies = (
            set(
                BrandCompany.objects.filter(brand_id=product.brand_id).values_list(
                    "company_id", flat=True
                )
            )
            if product.brand_id
            else set()
        )
        if owners and companies and not owners <= companies:
            return False
    if subject is not None and qualified_ownership(account, subject):
        return True
    if product is None:
        return False
    if product.brand_id:
        if BrandAccount.objects.filter(
            account=account, brand_id=product.brand_id, role_id="official"
        ).exists():
            return True
        return len(owners) == 1 and owners <= companies
    if not product.publisher_account_id:
        return False
    if (
        account.data_source_id == "hf"
        and product.publisher_account_id == account.pk
        and product.hf_type == "model"
        and product.repo_id
        and product.repo_id.partition("/")[0].casefold() == account.normalized_identifier
        and exact_hf_publisher_claims(account, product).exists()
    ):
        return True
    owner_links = list(
        CompanyAccount.objects.filter(account=product.publisher_account).values(
            "company_id", "role_id", "ownership_confirmed"
        )
    )
    target_links = list(
        CompanyAccount.objects.filter(account=account).values(
            "company_id", "role_id", "ownership_confirmed"
        )
    )
    return (
        len(owner_links) == len(target_links) == 1
        and owner_links[0]["role_id"] == target_links[0]["role_id"] == "official"
        and owner_links[0]["ownership_confirmed"] is True
        and target_links[0]["ownership_confirmed"] is True
        and owner_links[0]["company_id"] == target_links[0]["company_id"]
    )


def _catalog_identity_hash(
    source, kind, scope, native, subject, publisher, role, version_selector
):
    return digest(
        {
            "source": source,
            "kind": kind,
            "scope": scope,
            "native_id": native,
            "subject": str(subject),
            "publisher": str(publisher),
            "role": role,
            "version_selector": version_selector,
        }
    )


def release_metric_catalog_state(mapping):
    """Return None for an independent review, an empty string for a lost release match, or its current identity digest."""

    marker = mapping.identifier_metadata.get("release_catalog")
    if marker is None and not (
        mapping.reviewed_by.startswith("pulse release ")
        or mapping.contract.reviewed_by.startswith("pulse release ")
    ):
        return None

    scope = RELEASE_IDENTIFIER_SCOPES.get(mapping.source_id)
    if not (
        scope
        and dedicated_product_mapping(mapping)
        and mapping.reviewed_by.strip()
        and mapping.contract.reviewed_by.strip()
        and mapping.evidence_url.strip()
    ):
        return ""
    native = (
        mapping.external_identifier.casefold()
        if mapping.source_id == "hf"
        else mapping.external_identifier
    )
    if native != mapping.normalized_identifier:
        return ""
    catalog = (
        SourceSubjectMapping.objects.filter(
            purpose="catalog",
            source_id=mapping.source_id,
            subject_id=mapping.subject_id,
            source_subject_kind=mapping.source_subject_kind,
            identifier_scope__code=scope,
            normalized_identifier=native,
        )
        .select_related("publisher_account", "subject__product")
        .only("publisher_account__data_source_id", "subject__subject_kind", "subject__product__brand_id",
              "subject__product__publisher_account_id", "external_identifier", "identifier_metadata",
              "identity_snapshot", "source_id", "source_subject_kind", "mapping_hash", "reviewed_by",
              "reviewed_at", "evidence_url")
        .first()
    )
    if (
        catalog is None
        or not catalog.publisher_account_id
        or not dedicated_product_mapping(catalog)
    ):
        return ""
    catalog_native = (
        catalog.external_identifier.casefold()
        if mapping.source_id == "hf"
        else catalog.external_identifier
    )
    numeric_role = mapping.identifier_metadata.get(
        "role"
    ) or mapping.identity_snapshot.get("role")
    expected_hash = _catalog_identity_hash(
        catalog.source_id,
        catalog.source_subject_kind,
        scope,
        native,
        catalog.subject_id,
        catalog.publisher_account_id,
        numeric_role,
        catalog.identity_snapshot.get("version_selector"),
    )
    if (
        not catalog.reviewed_by.strip()
        or not catalog.evidence_url.strip()
        or catalog_native != native
        or catalog.mapping_hash != expected_hash
        or catalog.identity_snapshot.get("role") != numeric_role
        or catalog.identity_snapshot.get("publisher_account_key")
        != str(catalog.publisher_account_id)
        or (
            mapping.publisher_account_id
            and mapping.publisher_account_id != catalog.publisher_account_id
        )
        or not qualified_catalog_ownership(catalog.publisher_account, catalog.subject)
    ):
        return ""
    if marker is not None:
        if not isinstance(marker, dict):
            return ""
        # Catalog and archive row IDs can differ across PostgreSQL stores.
        # The catalog hash uses the stable native, subject and publisher identity.
        if (marker.get("mapping_hash") != catalog.mapping_hash
            or marker.get("publisher_account_key") != str(catalog.publisher_account_id)):
            return ""
    elif catalog.reviewed_at > mapping.reviewed_at:
        # Older release-generated contracts have no hash pin. A newer catalog
        # review or transfer cannot retroactively qualify their measurements.
        return ""
    if mapping.source_id == "hf":
        # Only the collector reads the archived document. A serving-role reader
        # can recheck the immutable capture and selector used to admit this row.
        reference = catalog.identifier_metadata.get("release_endpoint") or {}
        pin = marker.get("hf_receipt") if isinstance(marker, dict) else None
        if not pin or pin != digest([reference.get("archive_sha256"), reference.get("selector"), reference.get("url")]):
            return ""
    return digest([mapping.mapping_hash, catalog.mapping_hash, native, numeric_role])


def release_metric_mapping_is_current(mapping):
    """Can the current source identity still support this numeric mapping?"""
    return release_metric_catalog_state(mapping) != ""


def catalog_fallback_state(mapping):
    """Return a deterministic state digest for a read-only hindsight catalog fallback, or '' if invalid."""
    if (
        mapping is None
        or mapping.purpose != "catalog"
        or not mapping.publisher_account_id
        or not dedicated_product_mapping(mapping)
        or not mapping.reviewed_by.strip()
        or not mapping.evidence_url.strip()
    ):
        return ""
    native = (
        mapping.external_identifier.casefold()
        if mapping.source_id == "hf"
        else mapping.external_identifier
    )
    if native != mapping.normalized_identifier:
        return ""
    if not qualified_catalog_ownership(mapping.publisher_account, mapping.subject):
        return ""
    role = (
        mapping.identity_snapshot.get("role")
        or mapping.identifier_metadata.get("role")
        or ""
    )
    return digest([
        "catalog-fallback-v1",
        str(mapping.pk),
        mapping.mapping_hash,
        str(mapping.publisher_account_id),
        native,
        role,
    ])


def unapproved_release_metric_draft(mapping):
    """Recognize an unused automatic contract with no collection decision."""
    contract = mapping.contract
    if not (
        mapping.identifier_metadata.get("release_catalog")
        and mapping.reviewed_by.startswith("pulse release ")
        and mapping.reviewed_by == contract.reviewed_by
    ):
        return False
    policy = contract.source_configuration[mapping.source_id].get("use_policy") or (
        contract.methodology.get("source_use_policy", {}).get(mapping.source_id, {})
    )
    return (
        isinstance(policy, dict) and "collection" not in policy and "retention" not in policy
        and not CollectionObservation.objects.filter(mapping_id=mapping.pk).exists()
    )


def qualified_ownership(account, subject):
    if subject.subject_kind == "account":
        return subject.account_id == account.pk
    if subject.subject_kind == "company":
        return CompanyAccount.objects.filter(
            account=account, company_id=subject.company_id, role_id="official"
        ).exists()
    if subject.subject_kind == "brand":
        brand_id = subject.brand_id
    elif subject.subject_kind == "product":
        brand_id = subject.product.brand_id
    else:
        brand_id = None
    if not brand_id:
        return False
    if BrandAccount.objects.filter(
        account=account, brand_id=brand_id, role_id="official"
    ).exists():
        return True
    companies = BrandCompany.objects.filter(brand_id=brand_id).values_list(
        "company_id", flat=True
    )
    return CompanyAccount.objects.filter(
        account=account, company_id__in=companies, role_id="official"
    ).exists()


@transaction.atomic
def review_catalog_mapping(
    *,
    source,
    subject,
    external_identifier,
    source_subject_kind,
    identifier_scope,
    publisher_account,
    role,
    version_selector,
    evidence_url,
    reviewed_by,
    identity_snapshot,
    identifier_metadata=None,
    allow_owner_transfer=False,
):
    require(
        role in RELATION_ROLES,
        "dependency or unqualified relation cannot establish identity",
    )
    require(isinstance(reviewed_by, str) and reviewed_by.strip(), "reviewer required")
    validate_evidence_url(evidence_url)
    require(
        isinstance(external_identifier, str)
        and external_identifier.strip() == external_identifier
        and 0 < len(external_identifier) <= 256,
        "exact native identifier required",
    )
    require(
        source_subject_kind in {"repository", "model", "lab", "account"},
        "unsupported subject kind",
    )
    require(
        publisher_account is not None
        and qualified_catalog_ownership(publisher_account, subject),
        "reviewed publisher ownership required",
    )
    if role == "family_repository":
        require(
            isinstance(version_selector, str) and version_selector.strip(),
            "family version selector required",
        )
    safe_payload(identity_snapshot)
    safe_payload(identifier_metadata or {})
    if identifier_metadata and "aliases" in identifier_metadata:
        raise ValueError(
            "identifier_metadata['aliases'] is retired; record provider slugs in product_aliases"
        )
    native = (
        external_identifier.casefold() if source.pk == "hf" else external_identifier
    )
    # Native lock first, then subject: manual reviews and the matcher share this
    # order. Family links remain many-to-many; dedicated identities are exclusive.
    lock_key = int(
        digest(
            [
                "catalog-native-v1",
                source.pk,
                source_subject_kind,
                identifier_scope,
                native,
            ]
        )[:15],
        16,
    )
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_xact_lock(%s)", [lock_key])
        if not cursor.fetchone()[0]:
            raise MappingBusy("native identity review is busy")
    try:
        subject = MeasurementSubject.objects.select_for_update(nowait=True).get(
            pk=subject.pk
        )
    except OperationalError as exc:
        if getattr(exc.__cause__, "sqlstate", None) == "55P03":
            raise MappingBusy("subject identity review is busy") from exc
        raise
    require(
        qualified_catalog_ownership(publisher_account, subject),
        "reviewed publisher ownership changed",
    )
    competing = SourceSubjectMapping.objects.filter(
        source=source,
        source_subject_kind=source_subject_kind,
        identifier_scope__code=identifier_scope,
        normalized_identifier=native,
        subject__subject_kind="product",
    ).exclude(subject=subject)
    if (
        competing.exists()
        if role in DEDICATED_ROLES
        else competing.filter(identity_snapshot__role__in=DEDICATED_ROLES).exists()
    ):
        raise MappingConflict("native dedicated identity conflict")
    snapshot = {
        **identity_snapshot,
        "role": role,
        "version_selector": version_selector,
        "publisher_account_key": str(publisher_account.pk),
        "subject_id": str(subject.pk),
    }
    # Labels and URLs can change without changing native repository identity.
    identity_hash = _catalog_identity_hash(
        source.pk, source_subject_kind, identifier_scope, native, subject.pk,
        publisher_account.pk, role, version_selector,
    )
    key = {
        "purpose": "catalog",
        "source": source,
        "source_subject_kind": source_subject_kind,
        "identifier_scope_id": namespace_id(source.pk, source_subject_kind, identifier_scope),
        "normalized_identifier": native,
        "subject": subject,
    }
    mapping = SourceSubjectMapping.objects.select_for_update().filter(**key).first()
    previous_identity = mapping.mapping_hash if mapping else None
    if mapping is None:
        mapping = SourceSubjectMapping(
            **key,
            external_identifier=external_identifier,
            publisher_account=publisher_account,
            identity_snapshot=snapshot,
            mapping_hash=identity_hash,
            evidence_url=evidence_url,
            reviewed_by=reviewed_by,
            identifier_metadata=identifier_metadata or {},
        )
    else:
        require(
            mapping.identity_snapshot.get("role") == role
            and mapping.identity_snapshot.get("version_selector") == version_selector,
            "relation changed; requires separate adjudication",
        )
        if mapping.publisher_account_id != publisher_account.pk:
            require(allow_owner_transfer, "ownership transfer requires explicit review")
            history = mapping.identifier_metadata.get("ownership_history", [])
            mapping.identifier_metadata = {
                **mapping.identifier_metadata,
                "ownership_history": [
                    *history,
                    {
                        "identity_snapshot": mapping.identity_snapshot,
                        "mapping_hash": mapping.mapping_hash,
                        "evidence_url": mapping.evidence_url,
                        "replaced_at": timezone.now().isoformat(),
                    },
                ],
            }
            mapping.publisher_account = publisher_account
            mapping.identity_snapshot = snapshot
            mapping.mapping_hash = identity_hash
            mapping.evidence_url = evidence_url
            mapping.reviewed_by, mapping.reviewed_at = reviewed_by, timezone.now()
        additions = identifier_metadata or {}
        mapping.identifier_metadata = {
            **mapping.identifier_metadata,
            **additions,
        }
    mapping.save()
    if (source.pk == "hf" and subject.subject_kind == "product" and dedicated_product_mapping(mapping)
            and previous_identity != mapping.mapping_hash):
        from core.smart_connector import schedule_identified_entity

        schedule_identified_entity(subject.product)
    return mapping


@transaction.atomic
def register_github_mapping(
    *,
    subject,
    repo,
    role,
    version_selector=None,
    evidence_url,
    reviewed_by,
    allow_owner_transfer=False,
    identifier_metadata=None,
):
    safe_payload(repo)
    require(
        isinstance(repo, dict) and type(repo.get("id")) is int and repo["id"] > 0,
        "native repository ID required",
    )
    require(repo.get("private") is False, "public repository evidence required")
    owner = repo.get("owner", {})
    require(
        type(owner.get("id")) is int and owner["id"] > 0, "native publisher ID required"
    )
    full_name = repo.get("full_name", "")
    require(
        isinstance(full_name, str)
        and full_name.count("/") == 1
        and full_name.split("/")[0].casefold()
        == str(owner.get("login", "")).casefold(),
        "native owner/full-name mismatch",
    )
    parsed = urlsplit(validate_evidence_url(evidence_url))
    require(
        parsed.hostname in {"github.com", "api.github.com"}
        and parsed.port in (None, 443),
        "GitHub evidence URL required",
    )
    account = Account.objects.filter(
        data_source_id="github", normalized_identifier=str(owner["id"])
    ).first()
    require(
        account is not None and qualified_catalog_ownership(account, subject),
        "reviewed GitHub publisher ownership required",
    )
    product = None
    if subject.subject_kind == "product":
        from core.models import Product

        product = Product.objects.select_for_update().get(product_key=subject.product_id)
    mapping = review_catalog_mapping(
        source=DataSource.objects.get(pk="github"),
        subject=subject,
        external_identifier=str(repo["id"]),
        source_subject_kind="repository",
        identifier_scope="repository_id",
        publisher_account=account,
        role=role,
        version_selector=version_selector,
        evidence_url=evidence_url,
        reviewed_by=reviewed_by,
        allow_owner_transfer=allow_owner_transfer,
        identity_snapshot={
            "provider": "github",
            "repository_id": repo["id"],
            "owner_id": owner["id"],
            "observed_full_name": full_name,
        },
        identifier_metadata={
            **(identifier_metadata or {}),
            "current_full_name": full_name,
        },
    )
    if product is not None:
        from core.product_aliases import record_mapping_alias

        record_mapping_alias(
            product,
            mapping,
            full_name,
            policy_version="github-mapping-v1",
        )
    return mapping


@transaction.atomic
def review_github_mapping(
    *, subject, repo, role, version_selector=None, evidence_url, reviewed_by,
    allow_owner_transfer=False, identifier_metadata=None,
):
    """Register a reviewed mapping and reconcile previously saved releases."""
    mapping = register_github_mapping(
        subject=subject, repo=repo, role=role, version_selector=version_selector,
        evidence_url=evidence_url, reviewed_by=reviewed_by,
        allow_owner_transfer=allow_owner_transfer, identifier_metadata=identifier_metadata,
    )
    from core.product_release_source_queue import queue_reviewed_mapping

    queue_reviewed_mapping(mapping)
    return mapping
