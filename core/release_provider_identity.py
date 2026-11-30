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


def hf_model_metadata(repo, budget, *, publisher_cited=False):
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
            if publisher_cited and response.status_code in (301, 302, 307, 308):
                # The Hub can rename a publisher's model. Accept one native API hop
                # within that namespace; rebuild the request and charge it separately.
                prefix = "/api/models/"
                location = response.headers.get("location", "")
                if not location.startswith(prefix) or not budget.remaining:
                    return None
                destination = location[len(prefix):]
                if (not destination or _repo_from_hf_url("https://huggingface.co/" + destination) != destination
                        or destination.split("/")[0].casefold() != repo.split("/")[0].casefold()
                        or destination.casefold() == repo.casefold()):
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
    metadata = json.loads(raw)
    if not isinstance(metadata, dict):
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


def lookup_release_hf_model(raw, product_name, profile, cited_repo, budget):
    """Use a cited repo, a known namespace, or a corroborated public search result."""
    if not budget.remaining:
        return None
    try:
        repo = cited_repo
        if repo is None:
            slug = re.sub(r"\s+", "-", product_name.strip())
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,159}", slug):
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
    if require_existing_ownership or not product.brand_id:
        if product.brand_id:
            models.Brand.objects.select_for_update().get(pk=product.brand_id)
        account = models.Account.objects.select_for_update().filter(
            data_source_id="hf", normalized_identifier=namespace.casefold(),
        ).first()
        if account is None or not qualified_catalog_ownership(account, product=product):
            return False
    if product.brand_id:
        account = bind_hf_publisher(product.brand_id, namespace, evidence_url)
        if account is None:
            return False
    url = "https://huggingface.co/" + repo
    endpoint = "https://huggingface.co/api/models/" + repo
    product.repo_id = metadata["id"]
    product.publisher_account = account
    product.created_at = created
    product.hf_type = "model"
    product.save(update_fields=["repo_id", "publisher_account", "created_at", "hf_type"])
    aliases = [cited_repo] if cited_repo and cited_repo.casefold() != repo.casefold() else []
    if existing and (not aliases or cited_repo in existing.identifier_metadata.get("aliases", [])):
        return True
    subject = product_measurement_subject(product)
    archive = archive_document(raw, encoding="decoded-body-v1")
    review_catalog_mapping(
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
            **({"aliases": aliases} if aliases else {}),
            "release_endpoint": {
                "url": endpoint,
                "archive_sha256": archive.content_sha256,
                "selector": [],
            }
        },
    )
    return True


def bind_captured_hf_identity(product):
    """Complete the catalog mapping when P2 identifies a previously captured native Product."""
    from core.product_release_acquisition import hf_exact_observation_documents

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
    hf_exact_observation_documents(capture)
    archive = capture.inputs.select_related("input_request__archive").get().input_request.archive
    payload = validated_hf_model_payload(repo, bytes(archive.body))
    if payload is None or str(payload[1].get("author", "")).casefold() != repo.split("/")[0].casefold():
        return False
    return bind_hf_model(product, payload, "https://huggingface.co/" + repo, require_existing_ownership=True)


def reported_product_repo(release, product, source):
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
    for index, post in enumerate(posts):
        if index == 8:
            return None
        for url in _urls(post):
            if source == "hf":
                repo = _repo_from_hf_url(url.removesuffix("/tree/main"))
            else:
                parts = _path(url)
                repo = "/".join(parts) if parts and parts[1] else None
            if repo and _offering_key(repo.split("/", 1)[1]) == _offering_key(
                product.display_name or ""
            ):
                found[repo.casefold()] = repo
    return next(iter(found.values())) if len(found) == 1 else None


def known_hf_publisher(product, namespace):
    """Check the existing official account for this brand or its confirmed company."""
    account = models.Account.objects.filter(
        data_source_id="hf", normalized_identifier=namespace.casefold()
    ).first()
    return account is not None and qualified_catalog_ownership(account, product=product)


def discover_reported_hf_model(release, *, budget):
    """The reporter supplies a URL; established ownership and the Hub verify it."""
    product = release_product_query().get(product_key=release.product_key)
    if (
        product.brand_id != release.brand_id
        or product.product_type_code not in {"model-llm", "model-other"}
        or _model_mappings(product).exists()
    ):
        return False
    repo = reported_product_repo(release, product, "hf")
    if not repo:
        return False
    namespace = repo.split("/", 1)[0]
    if not known_hf_publisher(product, namespace):
        return False
    payload = hf_model_metadata(repo, budget)
    if (
        payload is None
        or str(payload[1].get("author")).casefold() != namespace.casefold()
    ):
        return False
    with transaction.atomic():
        lock_catalog_release(release)
        if reported_product_repo(
            release, product, "hf"
        ) != repo or not known_hf_publisher(product, namespace):
            return False
        return bind_hf_model(product, payload, "https://huggingface.co/" + repo)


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
        return (
            accounts.filter(
                account__data_source_id="hf",
                account__normalized_identifier=namespace.casefold(),
            ).exists()
            or accounts.filter(
                account__data_source_id="x",
                account__normalized_handle=namespace.casefold(),
            ).exists()
        )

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
