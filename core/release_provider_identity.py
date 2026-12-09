"""Bind an explicitly publisher-linked HF model to the same catalog Product."""

import json
import re
from contextlib import closing

import httpx
from django.db import IntegrityError, transaction
from django.utils.dateparse import parse_datetime
from django.utils.timezone import is_aware

from core import models
from core.account_identity import upsert_account
from core.collection_capture import archive_document
from core.collection_identity import (
    HF_REPOSITORY_OWNERSHIP,
    dedicated_product_mapping,
    qualified_catalog_ownership,
    review_catalog_mapping,
)
from core.measurement_taxonomy import product_measurement_subject
from core.product_verification import _repo_from_hf_url
from core.publisher_accounts import register_publisher
from core.release_chart_handoff import lock_catalog_release, lock_qualified_release


def release_product_query():
    """Avoid loading full HF cards, configuration and file lists for identity checks."""
    return models.Product.objects.select_related("brand", "product_type").only(
        "product_key",
        "display_name",
        "repo_id",
        "publisher_account_id",
        "brand__display_name",
        "brand__display_name_en",
        "brand__display_name_zh_cn",
        "product_type__code",
    )


def bind_hf_publisher(brand_id, namespace, evidence_url):
    return bind_release_publisher(brand_id, "hf", namespace, namespace, evidence_url)


@transaction.atomic
def bind_release_publisher(brand_id, source, identifier, handle, evidence_url):
    """Share one native publisher account between its brand and established company."""
    brand = models.Brand.objects.select_for_update().get(pk=brand_id)
    account_q = models.Account.objects.select_for_update().filter(
        data_source_id=source, normalized_identifier=identifier.casefold()
    )
    account = account_q.first()
    if account is None:
        try:
            with transaction.atomic():
                account = upsert_account(
                    source=source,
                    external_identifier=identifier,
                    handle=handle,
                    account_kind="organization" if source == "github" else "unknown",
                    provider_metadata={"discovered_via": evidence_url},
                )
        except IntegrityError:
            account = account_q.first()
            if account is None:
                # The verified login already belongs to another stored native ID.
                return None
    if source == "github" and (
        account.handle != handle or account.account_kind != "organization"
    ):
        try:
            with transaction.atomic():
                account.handle = handle
                account.account_kind = "organization"
                account.save(update_fields=["handle", "account_kind"])
        except IntegrityError:
            return None
    companies = list(
        models.BrandCompany.objects.filter(brand=brand).values_list(
            "company_id", flat=True
        )[:2]
    )
    owners = models.BrandAccount.objects.filter(account=account)
    if owners.exclude(role_id="official").exists():
        return None
    siblings = owners.exclude(brand=brand)
    if siblings.exists():
        # A company may publish several verified brand lines under one publisher account.
        if len(companies) != 1:
            return None
        related = models.BrandCompany.objects.filter(
            brand_id__in=siblings.values("brand_id")
        )
        if (
            siblings.exclude(brand_id__in=related.values("brand_id")).exists()
            or related.exclude(company_id=companies[0]).exists()
            or not models.CompanyAccount.objects.filter(
                account=account,
                company_id=companies[0],
                role_id="official",
                ownership_confirmed=True,
            ).exists()
        ):
            return None
    if len(companies) == 1:
        if (
            models.CompanyAccount.objects.filter(account=account)
            .exclude(company_id=companies[0], role_id="official")
            .exists()
        ):
            return None
        register_publisher(
            source=source,
            identifier=identifier,
            company_id=companies[0],
            confirmed=True,
        )
    role, _ = models.Role.objects.get_or_create(pk="official")
    models.BrandAccount.objects.get_or_create(
        brand=brand, account=account, defaults={"role": role}
    )
    return account


def hf_model_metadata(repo, budget, *, publisher_cited=False, allow_case_redirect=False):
    """Only a matching public Hub model detail response can supply a native model ID."""
    if _repo_from_hf_url("https://huggingface.co/" + repo) != repo:
        return None
    endpoint = "https://huggingface.co/api/models/" + repo
    # An exact, reviewed native response can be reused by another announcement.
    mapping = models.SourceSubjectMapping.objects.filter(
        purpose="catalog",
        source_id="hf",
        identifier_scope__code="model",
        source_subject_kind="repository",
        external_identifier__iexact=repo,
        subject__product__repo_id__iexact=repo,
        publisher_account__data_source_id="hf",
        publisher_account__normalized_identifier=repo.split("/")[0].casefold(),
    ).first()
    raw = None
    if mapping and dedicated_product_mapping(mapping):
        capture = mapping.identifier_metadata.get("release_endpoint") or {}
        if capture.get("url", "").casefold() == endpoint.casefold() and capture.get(
            "archive_sha256"
        ):
            body = (
                models.CollectionEvidenceArchive.objects.filter(
                    content_sha256=capture["archive_sha256"],
                    encoding="decoded-body-v1",
                    capture_kind="response",
                    byte_count__lte=1024 * 1024,
                )
                .values_list("body", flat=True)
                .first()
            )
            if body is not None:
                raw = bytes(body)
    if raw is None:
        request = budget.public_request(endpoint)
        with closing(
            budget.client.send(request, stream=True, follow_redirects=False)
        ) as response:
            if (publisher_cited or allow_case_redirect) and response.status_code in (301, 302, 307, 308):
                # A publisher citation can survive a rename. A publisher-owned
                # coordinate without such a citation allows only a spelling-case change.
                prefix = "/api/models/"
                location = response.headers.get("location", "")
                if not location.startswith(prefix) or not budget.remaining:
                    return None
                destination = location[len(prefix):]
                if (not destination or _repo_from_hf_url("https://huggingface.co/" + destination) != destination
                        or destination.split("/")[0].casefold() != repo.split("/")[0].casefold()
                        or destination == repo
                        or (not publisher_cited and destination.casefold() != repo.casefold())):
                    return None
                return hf_model_metadata(destination, budget)
            if response.status_code != 200:
                return None
            raw = budget.response_bytes(response)
    return validated_hf_model_payload(repo, raw)


def validated_hf_model_payload(repo, raw):
    """Read a native public model identity from a bounded exact response body."""
    if len(raw) > 1024 * 1024:
        return None
    return _public_hf_payload(repo, raw, json.loads(raw))


def _public_hf_payload(repo, raw, metadata):
    if not isinstance(metadata, dict) or len(raw) > 1024 * 1024:
        return None
    try:
        created = parse_datetime(str(metadata.get("createdAt", "")))
    except ValueError:
        return None
    if (
        str(metadata.get("id", "")).casefold() != repo.casefold()
        or not re.fullmatch("[0-9a-f]{24}", str(metadata.get("_id")))
        or not created
        or not is_aware(created)
        or metadata.get("private") is not False
        or metadata.get("disabled") is True
    ):
        return None

    return raw, metadata, created


def _known_namespace(raw):
    brands = list(
        models.BrandAccount.objects.filter(
            role_id="official",
            account__data_source_id="x",
            account__normalized_identifier=str(raw.get("author_id") or ""),
        )
        .values_list("brand_id", flat=True)
        .distinct()[:2]
    )
    if len(brands) != 1:
        return None
    namespaces = list(
        models.BrandAccount.objects.filter(
            brand_id=brands[0], role_id="official", account__data_source_id="hf"
        ).values_list("account__external_identifier", flat=True)[:2]
    )
    return namespaces[0] if len(namespaces) == 1 else None


def _hub_json(budget, url, params=None):
    request = budget.public_request(url, params)
    with closing(
        budget.client.send(request, stream=True, follow_redirects=False)
    ) as response:
        if response.status_code == 200 and "next" not in response.links:
            return json.loads(budget.response_bytes(response))
    return None


def _find_publisher_model(slug, raw, budget):
    from core.release_publisher_recovery import _offering_key, _urls

    handle = (raw.get("author_handle") or "").casefold()

    if not handle or budget.remaining < 3:
        return None
    rows = _hub_json(
        budget, "https://huggingface.co/api/models", {"search": slug, "limit": 10}
    )
    if not isinstance(rows, list):
        return None
    candidates = set()
    for row in rows:
        model = row.get("id") if isinstance(row, dict) else None
        if (
            not isinstance(model, str)
            or _repo_from_hf_url("https://huggingface.co/" + model) != model
        ):
            continue
        _, name = model.split("/")
        if _offering_key(name) == _offering_key(slug):
            candidates.add(model)
    if len(candidates) != 1:
        return None
    repo = candidates.pop()
    namespace = repo.split("/")[0]
    if namespace.casefold() != handle and not any(
        (_repo_from_hf_url(url) or "").casefold() == repo.casefold()
        for url in _urls(raw)
    ):
        return None
    socials = _hub_json(
        budget, f"https://huggingface.co/api/organizations/{namespace}/socials"
    )
    if (
        not isinstance(socials, dict)
        or str(socials.get("org", "")).casefold() != namespace.casefold()
    ):
        return None
    accounts = socials.get("socialHandles")
    if (
        isinstance(accounts, dict)
        and str(accounts.get("twitter", "")).lstrip("@").casefold() == handle
    ):
        return repo
    return None


def _hf_offering_slug(name):
    slug = re.sub(r"\s+", "-", name.strip())
    return slug if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,159}", slug) else None


def lookup_release_hf_model(raw, product_name, profile, cited_repo, budget):
    """Use a cited repo, a known namespace, or a corroborated public search result."""
    if not budget.remaining:
        return None
    try:
        repo = cited_repo
        if repo is None:
            slug = _hf_offering_slug(product_name)
            if slug is None:
                return None
            namespace = profile or _known_namespace(raw)
            repo = (
                f"{namespace}/{slug}"
                if namespace
                else _find_publisher_model(slug, raw, budget)
            )
        return hf_model_metadata(repo, budget, publisher_cited=bool(cited_repo)) if repo else None
    except (ValueError, TimeoutError, httpx.HTTPError):
        # Unavailable model metadata leaves the launch and publisher evidence usable.
        return None


def _model_mappings(product):
    return models.SourceSubjectMapping.objects.filter(
        purpose="catalog",
        source_id="hf",
        subject__product=product,
        identifier_scope__code="model",
        source_subject_kind="repository",
    )


@transaction.atomic
def bind_hf_model(product, payload, evidence_url, *, cited_repo=None, require_existing_ownership=False):
    raw, metadata, created = payload
    repo = metadata["id"]
    namespace = repo.split("/")[0]
    product = models.Product.objects.select_for_update().get(
        pk=product.pk, brand_id=product.brand_id
    )
    if (
        (not product.brand_id and (not product.repo_id or not product.publisher_account_id))
        or product.hf_type not in {"", "model"}
        or product.product_type_code not in {"model-other", "model-llm"}
        or product.repo_id
        and product.repo_id.casefold() != repo.casefold()
        or product.created_at
        and product.created_at != created
        or product.publisher_account_id
        and (
            product.publisher_account.data_source_id != "hf"
            or product.publisher_account.normalized_identifier != namespace.casefold()
        )
        or _model_mappings(product).exclude(external_identifier__iexact=repo).exists()
        or models.Product.objects.filter(repo_id__iexact=repo)
        .exclude(pk=product.pk)
        .exists()
    ):
        return False
    mappings = models.SourceSubjectMapping.objects.filter(
        purpose="catalog", source_id="hf", source_subject_kind="repository",
        identifier_scope__code="model", normalized_identifier=repo.casefold(),
    )
    if mappings.exclude(subject__product=product).exists():
        return False
    existing = mappings.select_related("publisher_account").first()
    if existing and (
        not dedicated_product_mapping(existing)
        or not existing.publisher_account_id
        or existing.publisher_account.data_source_id != "hf"
        or existing.publisher_account.normalized_identifier != namespace.casefold()
    ):
        return False
    from core.smart_connector import connector_assigned_brand

    inferred_brand = connector_assigned_brand(product)
    if require_existing_ownership or not product.brand_id or inferred_brand:
        if product.brand_id:
            models.Brand.objects.select_for_update().get(pk=product.brand_id)
        account = models.Account.objects.select_for_update().filter(
            data_source_id="hf", normalized_identifier=namespace.casefold(),
        ).first()
        if account is None or not qualified_catalog_ownership(account, product=product):
            return False
    if product.brand_id and not inferred_brand:
        account = bind_hf_publisher(product.brand_id, namespace, evidence_url)
        if account is None:
            return False
    url = "https://huggingface.co/" + repo
    endpoint = "https://huggingface.co/api/models/" + repo
    native_changed = (product.repo_id, product.publisher_account_id, product.hf_type) != (
        metadata["id"], account.pk, "model",
    )
    if native_changed or product.created_at != created:
        product.repo_id = metadata["id"]
        product.publisher_account = account
        product.created_at = created
        product.hf_type = "model"
        product.save(update_fields=["repo_id", "publisher_account", "created_at", "hf_type"])
    if native_changed:
        from core.smart_connector import schedule_identified_entity

        schedule_identified_entity(product)
    from core.product_aliases import (
        normalize_native_slug,
        record_mapping_alias,
    )

    redirect_alias = cited_repo if cited_repo and cited_repo.casefold() != repo.casefold() else None
    if existing:
        if redirect_alias is None:
            return True
        norm_redirect = normalize_native_slug(redirect_alias)
        if models.ProductAlias.objects.filter(
            product_id=product.pk,
            normalized_alias=norm_redirect,
            alias_kind=models.ProductAlias.AliasKind.PROVIDER_SLUG,
            trust_status=models.ProductAlias.TrustStatus.CONFIRMED,
            source_id="hf",
        ).exists():
            return True
    subject = product_measurement_subject(product)
    archive = archive_document(raw, encoding="decoded-body-v1")
    mapping = review_catalog_mapping(
        source=models.DataSource.objects.get(pk="hf"),
        subject=subject,
        external_identifier=metadata["id"],
        source_subject_kind="repository",
        identifier_scope="model",
        publisher_account=account,
        role="dedicated_model",
        version_selector=None,
        evidence_url=url,
        reviewed_by="pulse-publisher-source-v1",
        identity_snapshot={},
        identifier_metadata={
            "release_endpoint": {
                "url": endpoint,
                "archive_sha256": archive.content_sha256,
                "selector": [],
            }
        },
    )
    if redirect_alias:
        record_mapping_alias(
            product,
            mapping,
            redirect_alias,
            policy_version="hf-redirect-v1",
        )
    return True


def _matches_parameter_variant(metadata, variant):
    """Check a rounded parameter label against the native tensor count."""
    from decimal import Decimal

    match = re.fullmatch(r"([1-9][0-9]*(?:\.[0-9]+)?)([KMBT])", variant or "", re.IGNORECASE)
    tensors = metadata.get("safetensors")
    total = tensors.get("total") if isinstance(tensors, dict) else None
    if not match or type(total) is not int or total <= 0:
        return False
    size = Decimal(match[1])
    unit = 1000 ** ("KMBT".index(match[2].upper()) + 1)
    half_step = Decimal(1).scaleb(size.as_tuple().exponent) * unit / 2
    return size * unit - half_step <= total < size * unit + half_step


@transaction.atomic
def bind_corroborated_hf_capture(claim, finding, dossier, *, require_parameter_variant=False):
    """Bind the exact captured repository and its native owner, with Brand pending."""
    from core.event_dossiers import add_claim
    from core.product_release_acquisition import (
        _source_bound_hf_repo,
        read_exact_hf_capture,
    )
    from core.product_release_github_readme import linked_model_repository_evidence

    if finding.get("brand_id") or finding.get("brand_candidate_id"):
        return None
    repo = _source_bound_hf_repo(claim)
    if not repo:
        return None
    model_url = f"https://huggingface.co/{repo}"
    post = claim.event_dossier_source.post
    from core.product_identity_locks import hf_offering_key

    # A release report can identify the repository's offering without
    # establishing that its named publisher owns the repository account.
    offering = hf_offering_key(repo.split("/", 1)[1])
    if require_parameter_variant and hf_offering_key(finding["observed_name"]) != offering:
        return None
    direct = (
        post is not None and not post.is_retweet
        and finding["novelty"] == "new_release"
        and hf_offering_key(finding["observed_name"]) == offering
        and all(
            not finding.get(field) or f"-{hf_offering_key(finding[field])}-" in f"-{offering}-"
            for field in ("version", "variant")
        )
    )
    captured = dossier.sources.filter(
        collection_observation__projection_kind="hf-release-exact-v1",
        collection_observation__source_identifier__iexact=repo,
        collection_observation__product__isnull=False,
    ).select_related("collection_observation").order_by("-collection_observation__observed_at").first()
    if captured is None:
        return None
    observation = captured.collection_observation
    metadata, archive = read_exact_hf_capture(observation)
    if require_parameter_variant and not _matches_parameter_variant(metadata, finding.get("variant")):
        return None
    revision = metadata.get("sha")
    card_url = f"https://huggingface.co/{observation.source_identifier}/blob/{revision}/README.md"
    namespace = observation.source_identifier.split("/", 1)[0]
    if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision):
        return None
    if not direct and not require_parameter_variant:
        from core.reported_hosted_model_versions import saved_hosted_repository

        direct = saved_hosted_repository(claim, finding) == observation.source_identifier
    if not direct:
        documents = list(linked_model_repository_evidence(claim, card_locator=card_url).filter(source_archive_id__isnull=False)[:3])
        evidence = {row.scope_key.rsplit(":", 1)[-1]: row for row in documents}
        if len(documents) != 2 or set(evidence) != {"model-card", "project-readme"}:
            return None
        if evidence["project-readme"].source_excerpt.casefold() != model_url.casefold():
            return None
        if evidence["model-card"].source_locator != card_url:
            return None
    owner = metadata.get("author")
    owner_archive_id = archive.pk
    if not owner:
        expanded = dossier.sources.filter(
            collection_observation__projection_kind="hf-release-expanded-v1",
            collection_observation__source_identifier__iexact=repo,
        ).select_related("collection_observation").order_by("-collection_observation__observed_at").first()
        if expanded is None:
            return None
        evidence_row, expanded_archive = read_exact_hf_capture(expanded.collection_observation)
        if evidence_row.get("sha") != revision:
            return None
        owner = evidence_row.get("author")
        owner_archive_id = expanded_archive.pk
    if not isinstance(owner, str) or owner.casefold() != namespace.casefold():
        return None
    payload = _public_hf_payload(repo, bytes(archive.body), metadata)
    if payload is None:
        return None

    product = models.Product.objects.select_for_update().get(pk=observation.product_id)
    if (
        product.brand_id or product.hf_type != "model"
        or product.repo_id != observation.source_identifier
        or product.product_type_code not in (None, finding["category"])
    ):
        return None
    account = models.Account.objects.filter(data_source_id="hf", normalized_identifier=namespace.casefold()).first()
    if product.publisher_account_id and (not account or product.publisher_account_id != account.pk):
        return None
    account = account or upsert_account(source="hf", external_identifier=namespace)
    changed = []
    if product.publisher_account_id != account.pk:
        product.publisher_account = account
        changed.append("publisher_account")
    if product.product_type_code != finding["category"]:
        product.product_type = models.ProductType.objects.get(code=finding["category"])
        changed.append("product_type")
    if changed:
        product.save(update_fields=changed)
    add_claim(
        captured.pk,
        claim_kind="release_context",
        scope_key=f"{HF_REPOSITORY_OWNERSHIP}:{account.pk}",
        assertion_text="Corroborated public model capture identifies its native repository publisher",
        source_excerpt=observation.source_identifier,
        source_locator=f"https://huggingface.co/{observation.source_identifier}",
        source_archive_id=owner_archive_id,
        extraction_version=HF_REPOSITORY_OWNERSHIP,
        reported_product_id=product.pk,
    )
    if not bind_hf_model(product, payload, model_url, require_existing_ownership=True):
        transaction.set_rollback(True)
        return None
    return product


def bind_captured_hf_identity(product):
    """Complete the catalog mapping when P2 identifies a previously captured native Product."""
    from core.product_release_acquisition import read_exact_hf_capture

    repo = product.repo_id
    if not repo or _model_mappings(product).exists():
        return False
    capture = models.CollectionObservation.objects.filter(
        product=product, source_identifier__iexact=repo, run__status="success",
        projection_kind__in=("hf-release-exact-v1", "hf-release-parent-v1"),
    ).order_by("-observed_at", "-pk").first()
    if capture is None:
        return False
    # Reuse the archive only after the receipt, target, HTTP status and checksum agree.
    metadata, archive = read_exact_hf_capture(capture)
    payload = _public_hf_payload(repo, bytes(archive.body), metadata)
    if payload is None or str(payload[1].get("author", "")).casefold() != repo.split("/")[0].casefold():
        return False
    return bind_hf_model(product, payload, "https://huggingface.co/" + repo, require_existing_ownership=True)


def _owned_hf_coordinate(product):
    from django.db.models import Q

    if not product.brand_id or not product.display_name:
        return None
    accounts = list(models.Account.objects.filter(data_source_id="hf").filter(
        Q(brands__brand_id=product.brand_id, brands__role_id="official")
        | Q(companies__company__brands__brand_id=product.brand_id,
            companies__role_id="official", companies__ownership_confirmed=True),
    ).distinct().order_by("pk")[:2])
    if len(accounts) != 1 or not qualified_catalog_ownership(accounts[0], product=product):
        return None
    slug = _hf_offering_slug(product.display_name)
    return f"{accounts[0].external_identifier}/{slug}" if slug else None


def reported_product_repo(release, product, source, *, allow_owned_coordinate=False):
    """Read exact offerings from posts independently attached to this Product and dossier."""
    from django.db.models import Q

    from core.product_availability_identity import WEIGHTS_DELIVERY_VERSION
    from core.release_github_identity import _path
    from core.release_publisher_recovery import _offering_key, _urls

    delivery_sources = models.EventDossierClaim.objects.filter(
        event_dossier_source__event_dossier_id=release.dossier_id,
        reported_product=product,
        reported_brand_id=release.brand_id,
        extraction_version=WEIGHTS_DELIVERY_VERSION,
        claim_kind_reference__code="availability",
        release_access_channel_reference__code="weights",
    ).values("event_dossier_source__post_id")
    posts = (
        models.Post.objects.filter(
            event_dossier_sources__event_dossier_id=release.dossier_id,
        )
        .filter(
            Q(product_edges__product=product, product_edges__brand_id=release.brand_id)
            | Q(pk__in=delivery_sources)
        )
        .order_by("pk")
        .values("pk", "text", "entities")
        .distinct()[:9]
    )
    found = {}
    cited_hf = False
    has_source = False
    for index, post in enumerate(posts):
        has_source = True
        if index == 8:
            return None
        for url in _urls(post):
            if source == "hf":
                repo = _repo_from_hf_url(url.removesuffix("/tree/main"))
                cited_hf |= repo is not None
            else:
                parts = _path(url)
                repo = "/".join(parts) if parts and parts[1] else None
            if repo and _offering_key(repo.split("/", 1)[1]) == _offering_key(
                product.display_name or ""
            ):
                found[repo.casefold()] = repo
    if source == "hf":
        # A first-party press release can link an offering name to a differently
        # spelled Hub repository. Its checked article bytes and exact Product are
        # independent of the reporting Post and do not require a known launch day.
        from django.db.models import Exists, OuterRef

        from core.product_release_publisher_articles import VERSION

        article = models.EventDossierClaim.objects.filter(
            event_dossier_source_id=OuterRef("event_dossier_source_id"), source_locator=OuterRef("source_locator"),
            source_archive_id=OuterRef("source_archive_id"), reported_brand_id=release.brand_id,
            assertion_text=product.display_name, extraction_version=VERSION,
        )
        native = models.EventDossierClaim.objects.filter(
            Exists(article), event_dossier_source__event_dossier_id=release.dossier_id,
            scope_key__startswith="official-hf-model:", extraction_version="pulse-publisher-source-v1",
            source_archive__capture_kind="release_document", reported_product=product, reported_brand_id=release.brand_id,
        ).order_by().values_list("scope_key", flat=True).distinct()[:2]
        for scope in native:
            repo = scope.removeprefix("official-hf-model:")
            if _repo_from_hf_url("https://huggingface.co/" + repo) == repo:
                found[repo.casefold()] = repo
                cited_hf = True
    if len(found) == 1:
        return next(iter(found.values()))
    if source == "hf" and allow_owned_coordinate and has_source and not cited_hf:
        from core.product_release_document_models import PENDING_WEIGHTS
        from core.product_release_document_models import VERSION as document_version

        if models.EventDossierClaim.objects.filter(
            event_dossier_source__event_dossier_id=release.dossier_id, reported_product=product,
            extraction_version=document_version, scope_key__startswith=PENDING_WEIGHTS,
        ).exists():
            return None
        if models.EventDossierClaim.objects.filter(
            event_dossier_source__event_dossier_id=release.dossier_id,
            reported_product=product,
            extraction_version="pulse-publisher-source-v1",
            scope_key__startswith="official-hf-model:",
        ).exists():
            return None
        return _owned_hf_coordinate(product)
    return None


def known_hf_publisher(product, namespace):
    """Check the existing official account for this brand or its confirmed company."""
    account = models.Account.objects.filter(
        data_source_id="hf", normalized_identifier=namespace.casefold()
    ).first()
    return account is not None and qualified_catalog_ownership(account, product=product)


def discover_reported_hf_model(release, *, budget):
    """Verify the exact cited or publisher-owned model coordinate."""
    product = release_product_query().get(product_key=release.product_key)
    if (
        product.brand_id != release.brand_id
        or product.product_type_code not in {"model-llm", "model-other"}
        or _model_mappings(product).exists()
    ):
        return False
    repo = reported_product_repo(release, product, "hf", allow_owned_coordinate=True)
    if not repo:
        return False
    namespace = repo.split("/", 1)[0]
    if not known_hf_publisher(product, namespace):
        return False
    payload = hf_model_metadata(repo, budget, allow_case_redirect=True)
    if (
        payload is None
        or str(payload[1].get("author")).casefold() != namespace.casefold()
    ):
        return False
    with transaction.atomic():
        lock_catalog_release(release)
        product = models.Product.objects.select_for_update().get(pk=product.pk)
        if (
            product.brand_id != release.brand_id
            or reported_product_repo(release, product, "hf", allow_owned_coordinate=True) != repo
            or not known_hf_publisher(product, namespace)
        ):
            return False
        return bind_hf_model(
            product, payload, "https://huggingface.co/" + repo, require_existing_ownership=True,
        )


def verified_hf_card_github_link(product, full_name, budget):
    """An owned model card may independently identify its publisher's GitHub repository."""
    repo = product.repo_id
    if not repo or not known_hf_publisher(product, repo.split("/", 1)[0]):
        return None
    mapping = (
        _model_mappings(product)
        .filter(
            external_identifier__iexact=repo,
            publisher_account_id=product.publisher_account_id,
        )
        .first()
    )
    if not mapping or not dedicated_product_mapping(mapping):
        return None
    native = hf_model_metadata(repo, budget)
    if native is None:
        return None
    sha = native[1].get("sha")
    revision = (
        sha if isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha) else "main"
    )
    url = f"https://huggingface.co/{repo}/raw/{revision}/README.md"
    request = budget.public_request(url)
    with closing(
        budget.client.send(request, stream=True, auth=None, follow_redirects=False)
    ) as response:
        if response.status_code != 200:
            return None
        markdown = budget.response_bytes(response).decode("utf-8")
    # A matching URL in a bibliography or a dependency list cannot establish ownership.
    # The publisher labels this destination as the project's code or official repository.
    labels = r"(?:official |our )?(?:github(?: repo(?:sitory)?)?|code(?: repository)?|source code)"
    links = re.findall(rf"\[{labels}\]\((https://[^\s)]+)\)", markdown, re.IGNORECASE)
    target = f"https://github.com/{full_name}".casefold()
    return url if any(link.rstrip("/").casefold() == target for link in links) else None


def discover_verified_hf_model(release, *, budget):
    product = models.Product.objects.get(product_key=release.product_key)
    if product.product_type_code not in {"model-other", "model-llm"}:
        return False
    proofs = models.EventDossierClaim.objects.filter(
        event_dossier_source__event_dossier_id=release.dossier_id,
        claim_kind_reference__code="release_context",
        extraction_version="pulse-publisher-source-v1",
        reported_product=product,
        scope_key__startswith="official-hf-model:",
    )
    scope_keys = proofs.order_by().values_list("scope_key", flat=True).distinct()[:2]
    repos = list(scope_keys)
    if len(repos) != 1:
        return False
    repo = repos[0].removeprefix("official-hf-model:")
    url = "https://huggingface.co/" + repo
    if _repo_from_hf_url(url) != repo:
        return False
    namespace = repo.split("/", 1)[0]
    mappings = _model_mappings(product)
    if product.repo_id and product.repo_id.casefold() != repo.casefold():
        return False
    if mappings.exists():
        from core.smart_connector import connector_assigned_brand

        if not product.brand_id or connector_assigned_brand(product):
            return False
        # Existing native evidence also supplies missing publisher ownership on replay.
        existing = mappings.filter(
            external_identifier__iexact=repo,
            publisher_account__normalized_identifier=namespace.casefold(),
            publisher_account__data_source_id="hf",
        ).first()
        if existing and product.publisher_account_id == existing.publisher_account_id:
            bind_hf_publisher(product.brand_id, namespace, existing.evidence_url)
        return False
    accounts = models.BrandAccount.objects.filter(
        brand_id=product.brand_id, role_id="official"
    )

    def publisher_matches():
        if (
            accounts.filter(
                account__data_source_id="hf",
                account__normalized_identifier=namespace.casefold(),
            ).exists()
            or accounts.filter(
                account__data_source_id="x",
                account__normalized_handle=namespace.casefold(),
            ).exists()
        ):
            return True
        # An official X account can publish weights under a differently named HF namespace.
        # Recheck the literal delivery and the account that owns its source post.
        from django.db.models import F
        from core.product_availability_identity import linked_weights_delivery

        deliveries = proofs.filter(
            event_dossier_source__post__author_id__in=accounts.filter(
                account__data_source_id="x"
            ).values("account_id"),
            source_locator=F("event_dossier_source__post__tweet_url"),
        ).select_related("event_dossier_source__post")
        for proof in deliveries:
            delivery = linked_weights_delivery(proof.event_dossier_source.post, product.display_name)
            if delivery and delivery[1].casefold() == repo.casefold():
                return True
        return False

    if not publisher_matches():
        return False

    payload = hf_model_metadata(repo, budget, publisher_cited=True)
    if payload is None:
        return False
    with transaction.atomic():
        lock_qualified_release(release.dossier_id, fingerprint=release.fingerprint)
        if (
            list(scope_keys.all()) != repos
            or not publisher_matches()
            or product.brand_id != release.brand_id
        ):
            return False
        return bind_hf_model(product, payload, url, cited_repo=repo)
