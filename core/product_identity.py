"""Shared exact native Product registration for already-qualified callers.

A repository identity is not evidence that it is a particular announcement or
that its publisher owns it. Callers retain their source-specific qualification.
"""

import logging
import re

from django.db import connection, transaction

from core.event_dossiers import (
    binding_review,
    binding_review_id,
    binding_review_q,
    binding_reviews,
    unbound_review_q,
)
from core.models import Product
from core.product_release_findings import MODEL_CATEGORIES


def release_category_supports_product(product, category, *, post_id, name):
    """A publisher/name match alone cannot turn an unclassified offering into a model."""
    from core.models import PostBrandProduct

    if category in MODEL_CATEGORIES or product.product_type_code not in MODEL_CATEGORIES:
        return True
    if category is not None:
        return False
    return PostBrandProduct.objects.filter(
        post_id=post_id, product=product, observed_name__iexact=name,
    ).exclude(verification_policy_version__in=("", "pulse-product-identity-v1")).exclude(
        source_evidence={},
    ).exists()


@transaction.atomic
def find_or_create_product(
    *, defaults, repo_id=None, product_key=None, allow_new=False
):
    """Register an already-qualified identity through one Product boundary.

    A caller without a native/UUID key must explicitly qualify creation and
    hold its source-specific identity lock. Names alone are never lookup keys.
    """
    if not isinstance(defaults, dict) or (
        repo_id is not None and product_key is not None
    ):
        raise ValueError("Invalid Product registration")
    if repo_id is not None:
        if not isinstance(repo_id, str) or not repo_id.strip():
            raise ValueError("Exact HF repository identity required")
        product, created = Product.objects.get_or_create(repo_id=repo_id, defaults=defaults)
    elif product_key is not None:
        product, created = Product.objects.get_or_create(product_key=product_key, defaults=defaults)
    elif allow_new is not True:
        raise ValueError("Qualified Product identity required")
    else:
        product, created = Product.objects.create(**defaults), True
    if created:
        from core.smart_connector import schedule_identified_entity

        schedule_identified_entity(product)
    return product, created


def _same_company_brand_ids(owner: str | None) -> set[str]:
    """Return all Brand nicknames sharing the same owning company as `owner` (always including `owner`)."""
    if not owner:
        return set()
    from core.models import BrandCompany
    from core.publisher_accounts import resolve_company_brand_alias

    result = {owner}
    canonical = resolve_company_brand_alias(owner)
    if canonical:
        result.add(canonical)
    company_ids = list(
        BrandCompany.objects.filter(brand_id__in=result).values_list("company_id", flat=True)
    )
    if company_ids:
        result.update(
            BrandCompany.objects.filter(company_id__in=company_ids).values_list("brand_id", flat=True)
        )
    return result


def _acquire_product_create_lock(brand_id: str | None, name: str, *, cursor=None) -> bool:
    """Acquire a unified transaction-scoped advisory lock across all Product creation paths (U2)."""
    if connection.vendor != "postgresql":
        return True
    from core.measurement_taxonomy import digest
    from core.product_aliases import normalize_name_alias
    from core.publisher_accounts import resolve_company_brand_alias

    canonical_brand = (
        resolve_company_brand_alias(brand_id) or brand_id or "_unbranded"
    ).casefold()
    norm_name = normalize_name_alias(name or "") or (name or "").strip().casefold()
    lock_key = int(digest(["pulse-create-v2", canonical_brand, norm_name])[:15], 16)
    if cursor is not None:
        cursor.execute("SELECT pg_try_advisory_xact_lock(%s)", [lock_key])
        return bool(cursor.fetchone()[0])
    with connection.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_xact_lock(%s)", [lock_key])
        return bool(cur.fetchone()[0])


def register_hf_product(repo_id, *, defaults):
    """Reuse the existing case-insensitive HF repository identity or create it."""
    return find_or_create_product(repo_id=repo_id, defaults=defaults)


def _cited_model_repos(post, finding):
    from core.classified_product_releases import (
        finding_hf_repository_links,
        printed_hf_repositories,
    )

    repos = finding_hf_repository_links(post, finding) | printed_hf_repositories(post, finding)
    return {repo.casefold() for repo in repos}


def _locked_catalog_products():
    return Product.objects.select_for_update(of=("self",)).select_related("product_type").only(
        "product_key", "repo_id", "hf_type", "private", "disabled", "brand_id", "publisher_account_id", "product_type__code",
    )


def _compatible_hf_identity(product, repo, publisher_id):
    from django.db.models import Q

    from core.collection_identity import dedicated_product_mapping
    from core.models import SourceSubjectMapping

    if (product.publisher_account_id not in (None, publisher_id) or product.private or product.disabled
            or (product.repo_id and product.hf_type != "model")
            or product.product_type_code not in {None, "model-llm", "model-other"}):
        return False
    native = repo.casefold()
    mappings = SourceSubjectMapping.objects.select_related("subject").filter(
        purpose="catalog", source_id="hf", source_subject_kind="repository", identifier_scope__code="model",
    ).filter(Q(normalized_identifier=native) | Q(subject__product=product))
    return all(
        mapping.normalized_identifier == native and mapping.publisher_account_id == publisher_id
        and mapping.subject.product_id == product.product_key and dedicated_product_mapping(mapping)
        for mapping in mappings
    )


def _verified_cited_model(post, finding, claim):
    """Reuse an already owned exact mapping when the report omits the issuer."""
    from core.classified_product_releases import own_hf_repository_links, printed_hf_repositories
    from core.collection_identity import dedicated_product_mapping, qualified_catalog_ownership
    from core.models import SourceSubjectMapping
    from core.product_release_acquisition import _source_bound_hf_repo

    if (finding.get("issuer_evidence") or finding.get("brand_candidate_id")
            or finding["novelty"] == "unresolved" or post.is_retweet):
        return None
    repo = _source_bound_hf_repo(claim)
    cited = own_hf_repository_links(post, finding) | printed_hf_repositories(post, finding)
    if not repo or {name.casefold() for name in cited} != {repo.casefold()}:
        return None
    mappings = list(SourceSubjectMapping.objects.filter(
        purpose="catalog", source_id="hf", identifier_scope__code="model",
        source_subject_kind="repository", normalized_identifier=repo.casefold(),
    ).select_related("publisher_account", "subject")[:2])
    if len(mappings) != 1 or not dedicated_product_mapping(mappings[0]):
        return None
    mapping = mappings[0]
    account = mapping.publisher_account
    if (account is None or account.data_source_id != "hf"
            or account.normalized_identifier != repo.split("/", 1)[0].casefold()):
        return None
    product = _locked_catalog_products().filter(
        repo_id=repo, product_key=mapping.subject.product_id,
        product_type__code__in=MODEL_CATEGORIES,
    ).first()
    if (product is None or finding.get("brand_id") not in (None, product.brand_id)
            or not _compatible_hf_identity(product, repo, account.pk)
            or not qualified_catalog_ownership(account, product=product)
            or not release_category_supports_product(
                product, finding.get("category"), post_id=post.pk, name=finding["observed_name"],
            )):
        return None
    return product


def _cited_catalog_model(post, finding, *, claim):
    """Identify an existing model from its actual Hub link and independently recorded publisher."""
    from django.db.models import Q

    from core.collection_identity import qualified_catalog_ownership
    from core.models import Account, Brand
    from core.official_company_accounts import official_organization_links
    from core.publisher_accounts import cited_company_lines

    issuer = finding.get("issuer_evidence") or {}
    repo = finding.get("candidate_repo_id")
    name = finding["observed_name"]
    if (post.is_retweet or post.is_quote or post.quoted_status_id_id or finding.get("brand_candidate_id")
            or finding.get("novelty") == "unresolved"
            or issuer.get("source_locator") not in {post.tweet_url, post.tweet_twitter_url}
            or not issuer.get("source_locator") or not issuer.get("source_excerpt")
            or issuer["source_excerpt"] not in (post.text or "") or name not in issuer["source_excerpt"]):
        return None
    if not repo:
        from core.product_release_acquisition import _source_bound_hf_repo

        # Reuse the exact source-bound target the acquisition worker can select
        # when the selected classifier finding leaves its repository field empty.
        repo = _source_bound_hf_repo(claim)
    # Verify the expanded source link before checking the independent publisher.
    if not repo or _cited_model_repos(post, finding) != {repo.casefold()}:
        return None
    namespace, slug = repo.split("/")
    account = Account.objects.filter(data_source_id="hf", normalized_identifier=namespace.casefold()).first()
    if not account:
        return None
    products = _locked_catalog_products()
    product = products.filter(repo_id=repo).first()
    if product is None:
        from core.product_release_acquisition import publisher_model_candidates_for_hf

        ids = publisher_model_candidates_for_hf(account, slug)
        if len(ids) != 1:
            return None
        product = products.get(pk=ids[0])
        if product.repo_id:
            return None
    if not _compatible_hf_identity(product, repo, account.pk):
        return None
    observed_publisher = issuer.get("observed_name")
    cited_lines = (
        cited_company_lines(post, name, observed_publisher, issuer["source_excerpt"])
        if issuer.get("relation") == "attributed_party" else set()
    )
    if len(cited_lines) > 1:
        return None
    brands = Brand.objects.filter(is_sentinel=False).filter(
        Q(pk__in=post.brands.values("brand_id")) | Q(pk__in=cited_lines)
    )
    if product.brand_id:
        brands = brands.filter(pk=product.brand_id)
    if finding.get("brand_id"):
        brands = brands.filter(pk=finding["brand_id"])
    if issuer.get("relation") == "attributed_party" and issuer.get("observed_name"):
        publisher = issuer["observed_name"]
        brands = brands.filter(Q(pk__iexact=publisher) | Q(display_name__iexact=publisher)
                               | Q(display_name_en__iexact=publisher) | Q(display_name_zh_cn__iexact=publisher)
                               | Q(companies__company__nickname__iexact=publisher)
                               | Q(companies__company__labels__label__iexact=publisher)
                               | Q(pk__in=cited_lines)).distinct()
    elif issuer.get("relation") == "source_author" and finding.get("novelty") == "availability_update":
        # A delivery can identify the cited model without qualifying its author as a new official account.
        if not any(a["claim_kind"] == "availability" and a.get("access_channel") == "weights"
                   and a["source_locator"] == issuer["source_locator"] for a in finding["assertions"]):
            return None
        if not post.author_id or post.author.data_source_id != "x":
            return None
        official, company_links = official_organization_links(post.author)
        if company_links:
            if len(company_links) != 1 or not company_links[0].ownership_confirmed:
                return None
            brands = brands.filter(companies__company_id=company_links[0].company_id)
        if official:
            brands = brands.filter(pk__in=[link.brand_id for link in official])
        elif not company_links:
            profile = finding.get("publisher_profile") or {}
            publisher = issuer.get("observed_name")
            if (not publisher or publisher != profile.get("display_name") or publisher != post.author_name
                    or (profile.get("handle") or "").casefold() != (post.author_handle or "").casefold()):
                return None
            # A named research unit may issue a delivery on the parent company's registry.
            # Compare a complete company name at the start of the saved author label.
            words = publisher.split()
            prefixes = [" ".join(words[:end]) for end in range(1, len(words) + 1)]
            companies = account.companies.filter(role_id="official", ownership_confirmed=True)
            companies = companies.filter(Q(company_id__in=prefixes) | Q(company__labels__label__in=prefixes))
            brands = brands.filter(companies__company_id__in=companies.values("company_id")).distinct()
    else:
        return None
    owners = [brand.pk for brand in brands if qualified_catalog_ownership(account, product=Product(brand=brand))]
    return (product, owners[0]) if len(owners) == 1 else None


def _record_linked_weights_update(linked, claim, finding, product, post):
    """Record when an exact, source-qualified offering reports delivered weights."""
    from core.event_dossiers import add_claim

    if finding.get("novelty") != "availability_update" or not post.created_at:
        return
    name = re.escape(finding["observed_name"])
    present_delivery = re.compile(
        rf"(?:(?:a quick update on )?{name}[: —]+(?:model )?weights"
        rf"|(?:the )?(?:model )?weights for {name}) are now available\b",
        re.IGNORECASE,
    )
    source_url = post.tweet_url or post.tweet_twitter_url
    lines = {
        line.strip()
        for assertion in finding["assertions"]
        if (assertion["claim_kind"] == "availability" and assertion.get("access_channel") == "weights"
            and assertion["source_locator"] == source_url and assertion["source_excerpt"] in (post.text or ""))
        for line in assertion["source_excerpt"].splitlines()
        if present_delivery.match(line.strip())
    }
    if len(lines) != 1:
        return
    line = lines.pop()
    add_claim(
        linked.pk,
        claim_kind="availability",
        access_channel="weights",
        scope_key=f"pulse-weights-update-v1:{finding['finding_key']}",
        assertion_text=line,
        source_excerpt=line,
        source_locator=post.tweet_url or post.tweet_twitter_url,
        reported_product_id=product.pk,
        reported_brand_id=product.brand_id,
        source_archive_id=claim.source_archive_id,
        extraction_version="pulse-weights-update-v1",
        effective_precision="datetime",
        effective_at=post.created_at,
    )


def _publisher_native_candidates(owner, name):
    """Find exact model slugs in this brand's already attested registry namespaces."""
    from django.db.models import BooleanField, Func, Q, TextField
    from django.db.models.functions import Collate

    from core.collection_identity import qualified_catalog_ownership
    from core.models import Account, BrandAccount, BrandCompany, CompanyAccount
    from core.product_identity_locks import hf_offering_name_pattern

    class _RepoNotBlank(Func):
        # Exact partial-index predicate of idx_products_norm_repo_id (0255).
        template = r"""(btrim(%(expressions)s::text COLLATE "default", E' \t\r\n\f\v\u00a0\u3000') <> '')"""
        output_field = BooleanField()

    class _NormRepoIdC(Func):
        # Exact key expression of idx_products_norm_repo_id (0255).
        template = r"""(lower(btrim(%(expressions)s::text COLLATE "default", E' \t\r\n\f\v\u00a0\u3000')) COLLATE "C")"""
        output_field = TextField()

    brand_account_ids = set(
        BrandAccount.objects.filter(
            brand_id=owner, role_id="official", account__data_source_id="hf"
        ).values_list("account_id", flat=True)
    )
    company_ids = list(
        BrandCompany.objects.filter(brand_id=owner).values_list("company_id", flat=True)
    )
    if company_ids:
        brand_account_ids.update(
            CompanyAccount.objects.filter(
                company_id__in=company_ids, role_id="official", account__data_source_id="hf"
            ).values_list("account_id", flat=True)
        )
    if not brand_account_ids:
        return set()
    accounts = Account.objects.filter(pk__in=brand_account_ids, data_source_id="hf")
    by_namespace = {account.normalized_identifier: account for account in accounts if account.normalized_identifier}
    if not by_namespace:
        return set()
    # Prefilter via idx_products_norm_repo_id using exact C-collation prefix bounds
    # ('/' is 0x2F, '0' is 0x30) and matching partial predicate before FOR UPDATE locks.
    ns_filter = Q()
    for ns in sorted(by_namespace):
        ns_filter |= Q(_norm_repo__gte=f"{ns}/", _norm_repo__lt=f"{ns}0")
    namespaces = "|".join(re.escape(value) for value in by_namespace)
    pattern = "^(" + namespaces + ")/" + hf_offering_name_pattern(name).removeprefix("^")
    matches = (
        _locked_catalog_products()
        .alias(
            _repo_not_blank=_RepoNotBlank("repo_id"),
            _norm_repo=_NormRepoIdC("repo_id"),
        )
        .filter(ns_filter, repo_id__isnull=False, _repo_not_blank=True)
        .annotate(native=Collate("repo_id", "C"))
        .filter(native__iregex=pattern)
    )
    candidates = set()
    for product in matches.order_by("pk")[:2]:
        account = by_namespace[product.repo_id.split("/")[0].casefold()]
        if (product.brand_id not in (None, owner) or not qualified_catalog_ownership(account, product=Product(brand_id=owner))
                or not _compatible_hf_identity(product, product.repo_id, account.pk)):
            return None
        candidates.add(product.pk)
    return candidates


def _ensure_model_family(product, finding, claim):
    """Give a confirmed model a stable family until stronger evidence arrives."""
    import re

    from django.db.models import F

    from core.measurement_taxonomy import configure_taxonomy
    from core.models import ProductGroup, ProductGroupMembership

    product = Product.objects.select_for_update(of=("self",)).select_related("product_type").get(pk=product.pk)
    qualification = None
    if product.product_type:
        if product.product_type.code not in {"model-llm", "model-other"}:
            return None
    elif product.repo_id and product.hf_type == "model":
        from core.model_kind_qualification import qualify_model_kind

        qualification = qualify_model_kind(product)
        if qualification is None:
            return None
    else:
        return None
    memberships = list(
        ProductGroupMembership.objects.filter(
            product=product,
            group__group_kind="family",
            membership_status="included",
            taxonomy_version_id=F("group__rule_taxonomy_version_id"),
        ).values_list("group_id", flat=True)[:2]
    )
    if memberships:
        return memberships[0] if len(memberships) == 1 else None
    name = product.display_name or finding.get("observed_name")
    if not name:
        return None
    # Remove only version and variant values actually supplied for this Product.
    # This keeps meaningful names intact when the source gives no such detail.
    for field in ("variant", "version"):
        value = finding.get(field)
        if value:
            shortened = re.sub(r"(?:[\s._-]+|(?<=\D))" + re.escape(value) + r"$", "", name, flags=re.IGNORECASE).strip(" ._-")
            if shortened:
                name = shortened
    # These suffixes identify model size or ordinary variants, not a publisher's
    # explicit family name. The result is provisional and never joins groups.
    while True:
        shortened = re.sub(
            r"[\s._-]+(?:base|instruct|chat|one|two|three|four|five|six|seven|eight|nine|ten|\d+(?:\.\d+)?[bmk])$",
            "", name, flags=re.IGNORECASE,
        ).strip(" ._-")
        if not shortened or shortened == name:
            break
        name = shortened
    product_key = str(product.product_key)
    group_key = "pulse-family:" + product_key
    configure_taxonomy({
        "reviewed_by": "pulse-classification",
        "subjects": [{"kind": "product", "key": product_key,
                      **({"model_kind_qualification": qualification} if qualification else {})}],
        "groups": [{
            "key": group_key,
            "name": name,
            "group_kind": "family",
            "include": [product_key],
            "evidence": {
                "method": "single_model_fallback",
                "finding_claim_id": str(claim.pk),
                "observed_name": finding.get("observed_name"),
                "version": finding.get("version"),
                "variant": finding.get("variant"),
            },
        }],
    })
    return ProductGroup.objects.get(group_key=group_key).pk


def _alternate_release_conflicts(product, *, post, alternate, finding):
    """Keep known prior versions and variants distinct when matching a new alias."""
    from django.db.models import F

    from core.classified_product_releases import read_publication_findings
    from core.models import EventDossierClaim, PostBrandProduct, ProductReleaseDetail

    details = ProductReleaseDetail.objects.filter(
        product=product, observed_name__iexact=alternate, review__review_state="confirmed",
        review__event_dossier__current_review_id=F("review_id"),
    ).values_list("version_label", "variant")
    expected = tuple((finding.get(field) or "").casefold() for field in ("version", "variant"))

    def conflicts(version, variant):
        return any(
            value and value.casefold() != label
            for value, label in zip((version, variant), expected, strict=True)
        )

    if any(conflicts(version, variant) for version, variant in details):
        return True
    prior_edges = PostBrandProduct.objects.filter(
        brand_id=product.brand_id, product=product, observed_name__iexact=alternate,
    ).exclude(post_id=post.pk).select_related("post")
    for edge in prior_edges.iterator():
        prior = edge.post
        locators = {prior.tweet_url, prior.tweet_twitter_url} - {None, ""}
        for row in read_publication_findings(prior.pk) or ():
            previous = row["finding"]
            if (
                previous["observed_name"].casefold() != alternate.casefold()
                or not conflicts(previous.get("version"), previous.get("variant"))
                or not any(
                    assertion["source_locator"] in locators and assertion["source_excerpt"] in (prior.text or "")
                    for assertion in previous["assertions"]
                )
            ):
                continue
            anchor = EventDossierClaim.objects.select_related("event_dossier_source__event_dossier").get(
                pk=row["anchor_claim_id"],
            )
            if _resolved_anchor_product(anchor, anchor.event_dossier_source.event_dossier, packet=row) == product.pk:
                return True
    return False


_NAME_STOPWORDS = frozenset({
    "a", "an", "the", "for", "of", "on", "in", "to", "and", "with", "by", "from", "at", "de", "la", "le",
})


def _distinctive_token(token):
    """A token a product name is built from: capitalized, numbered, or in a non-Latin script."""
    core = token.strip("'\"()[]{},.:;!?")
    if not core:
        return False
    return (
        any(ch.isdigit() for ch in core)
        or core[:1].isupper()
        or any(not ch.isascii() and ch.isalpha() for ch in core)
    )


def looks_like_product_name(name, finding):
    """Whether a finding's observed name may create a Product (owner decision 2026-12-07).

    The classifier copies subjects literally, so a post that never names its product yields a
    description (“new AI model for car crash simulation”) or a bare word (“recipe”). Creating
    a Product from such a string persists an interpretation as fact. A name qualifies when its
    first token is distinctive, at least half of its non-stopword tokens are distinctive, it
    has at most six tokens, and the finding carries a brand or a category other than ``other``.
    Matching to existing Products and creation from a repository identifier are unaffected.
    """
    tokens = (name or "").split()
    if not tokens or len(tokens) > 6:
        return False
    if not (finding.get("brand_id") or finding.get("category") not in (None, "", "other")):
        return False
    if not _distinctive_token(tokens[0]):
        return False
    content = [t for t in tokens if t.lower().strip("'\"()[]{},.:;!?") not in _NAME_STOPWORDS]
    return sum(_distinctive_token(t) for t in content) * 2 >= len(content)


def _resolve_hosted_publisher_product(anchor, finding):
    from core.event_dossiers import add_claim
    from core.models import EventDossierClaim, ProductType
    from core.release_publisher_recovery import _HOSTED_ANNOUNCEMENT_VERSION, _hosted_evidence_scope

    # The recovery writer pins the exact publisher article to the selected anchor.
    scope = _hosted_evidence_scope(anchor)
    sources = EventDossierClaim.objects.filter(
        event_dossier_source_id=anchor.event_dossier_source_id, scope_key=scope,
        extraction_version=_HOSTED_ANNOUNCEMENT_VERSION,
        effective_precision="day", effective_date__isnull=False,
    )
    articles = list(sources[:2])
    if len(articles) != 1:
        return None, False, None
    article = articles[0]
    name = finding["observed_name"]
    category = ProductType.objects.filter(code=finding["category"]).first()
    if category is None:
        return None, False, None

    qualification = "Publisher article identifies the exact hosted offering"
    proven_ids = set(EventDossierClaim.objects.filter(
        source_locator=article.source_locator,
        assertion_text=qualification,
        extraction_version="pulse-product-identity-v1",
        reported_product__display_name__iexact=name,
    ).values_list("reported_product_id", flat=True).distinct()[:2])
    from core.product_aliases import lookup_product_identifiers

    name_cf = name.casefold()
    exact_named_ids = [
        hit.product_id
        for hit in lookup_product_identifiers(
            name,
            min_trust="confirmed",
            match_mode="name",
            include_inactive=True,
            entry_sources=("product_display_name",),
        )
        if hit.raw_value.casefold() == name_cf
    ]
    named = Product.objects.filter(pk__in=exact_named_ids) if exact_named_ids else Product.objects.none()
    if len(proven_ids) == 1:
        product = named.select_for_update().filter(pk=next(iter(proven_ids))).first()
        if not product or not release_category_supports_product(
            product, category.code, post_id=anchor.event_dossier_source.post_id, name=name,
        ):
            return None, False, None
        created = False
    elif proven_ids or named.exists():
        # An existing name is a lead until evidence connects it to this offering.
        return None, False, None
    elif not looks_like_product_name(name, finding):
        # Owner decision 2026-12-07: a description or bare word is evidence of what the post
        # said, never a Product. The review keeps the observed name; the link stays empty for
        # Smart-Matcher's Product-link gap filler.
        return None, False, None
    else:
        if not _acquire_product_create_lock(None, name):
            return None, False, None
        from core.product_aliases import normalize_name_alias

        norm_name = normalize_name_alias(name)
        existing_unbranded = (
            Product.objects.select_for_update()
            .filter(display_name__iexact=name)
            .exclude(disabled=True)
            .first()
        )
        if existing_unbranded is None and norm_name:
            for cand in Product.objects.filter(display_name__icontains=name.split()[0]).exclude(disabled=True)[:20]:
                if normalize_name_alias(cand.display_name or "") == norm_name:
                    existing_unbranded = cand
                    break
        if existing_unbranded is not None:
            return None, False, None
        product, created = find_or_create_product(
            allow_new=True, defaults={"display_name": name, "product_type": category, "hf_type": ""},
        )

    common = {
        "source_excerpt": article.source_excerpt,
        "source_locator": article.source_locator,
        "reported_product_id": product.pk,
        "reported_brand_id": product.brand_id,
    }
    identity = add_claim(
        anchor.event_dossier_source_id,
        claim_kind="release_context",
        scope_key="pulse-self-identity-v1:" + finding["finding_key"],
        assertion_text=qualification,
        extraction_version="pulse-product-identity-v1",
        source_archive_id=anchor.source_archive_id,
        **common,
    )
    add_claim(
        anchor.event_dossier_source_id,
        claim_kind="announcement",
        scope_key=f"pulse-history-v1:{product.product_key}",
        assertion_text=article.assertion_text,
        extraction_version="pulse-historical-announcement-v1",
        effective_precision="day",
        effective_date=article.effective_date,
        **common,
    )
    return product, created, identity


def _product_from_repository_followup(post, finding):
    """Allow an explicit same-author reply to supply the original release's repo."""
    from core.classified_product_releases import read_publication_findings
    from core.models import EventDossierClaim
    from core.product_release_pipeline import canonical_dossier
    from core.publisher_accounts import saved_self_replies

    if finding["novelty"] != "new_release":
        return None
    fields = ("observed_name", "version", "variant", "category", "novelty")
    products = set()
    for reply in saved_self_replies(post):
        for row in read_publication_findings(reply.pk) or ():
            other = row["finding"]
            if any(finding.get(field) != other.get(field) for field in fields):
                continue
            anchor = EventDossierClaim.objects.get(pk=row["anchor_claim_id"])
            product = _resolved_anchor_product(anchor, canonical_dossier(anchor.event_dossier_source.event_dossier_id))
            if product:
                products.add(product)
    if len(products) != 1:
        return None
    return _locked_catalog_products().filter(pk=products.pop(), repo_id__isnull=False).first()


@transaction.atomic
def resolve_saved_release_finding(*, claim_id):
    """Resolve only a Product already accepted for this exact evidence.

    Unresolved is a durable domain outcome; a queue must not treat it as a
    failed classifier request or create a Product from a name alone.
    """
    from core.models import (
        EventDossierClaim,
        EventDossierReviewClaim,
        ProductReleaseDetail,
    )
    from core.product_release_dossiers import _read_pulse_packet
    from core.product_release_pipeline import canonical_dossier

    claim = EventDossierClaim.objects.select_related(
        "source_archive", "claim_kind_reference", "event_dossier_source"
    ).get(pk=claim_id)
    if (
        not claim.scope_key.startswith("pulse-finding-v1:")
        or not claim.extraction_version.startswith("pulse-classified-findings-v1:")
        or claim.claim_kind_reference.code not in {"release_report", "release_signal"}
        or claim.source_archive_id is None
    ):
        raise ValueError("Invalid saved finding anchor")
    packet = _read_pulse_packet(claim)
    dossier = canonical_dossier(claim.event_dossier_source.event_dossier_id)
    from core.models import EventDossier

    dossier = EventDossier.objects.select_for_update().get(pk=dossier.pk)
    # A machine provisional review records a conclusion without authority; the
    # ordinary identity paths below run exactly as they would with no review.
    unbound = binding_review(dossier) is None
    if dossier.merged_into_id:
        raise ValueError("Dossier changed while resolving; retry")
    accepted = (
        EventDossierReviewClaim.objects.filter(
            review_id=dossier.current_review_id,
            claim__event_dossier_source__event_dossier=dossier,
            claim__scope_key=claim.scope_key,
            claim__source_archive=claim.source_archive,
            disposition="accepted",
        ).exists()
        if dossier.current_review_id
        and dossier.current_review.review_state == "confirmed"
        else False
    )
    detail = (
        ProductReleaseDetail.objects.select_related("product")
        .filter(review_id=dossier.current_review_id)
        .first()
        if accepted
        else None
    )
    product = detail.product if detail else None
    identity_claim = None
    disclosed_product = None
    identity_conflict = False
    resolved_by_cited_url_only = False
    resolved_by_preview = False
    # A previously verified Post/Product edge identifies this exact spelling;
    # it does not establish a release by itself. Never override a saved review.
    finding = packet["finding"]
    # A correction belongs to this source finding. A consolidated or reviewed
    # event can have independent launch evidence that this post cannot veto.
    from core.product_release_dossiers import project_finding_novelty
    from core.product_release_findings import discussion_only_reason
    from core.product_release_pipeline import record_intake_decision
    from core.product_release_reviews import non_release_intake_reason

    # Old publications acquire the scalar projection on their ordinary P2 visit.
    project_finding_novelty(claim, finding)
    reason = discussion_only_reason(finding)
    method = "pulse-discussion-evidence-v1"
    if not reason:
        guardrail_reason = non_release_intake_reason(claim, finding, product=product)
        if guardrail_reason:
            reason = guardrail_reason
            method = "pulse-non-release-guardrail-v1"
    auto_non_release_methods = {"pulse-discussion-evidence-v1", "pulse-non-release-guardrail-v1"}
    if (unbound and claim.event_dossier_source.event_dossier_id == dossier.pk
            and not dossier.sources.exclude(pk=claim.event_dossier_source_id).exists()):
        latest = dossier.intake_decisions.order_by("-recorded_at", "-pk").first()
        if reason:
            newest_anchor = EventDossierClaim.objects.filter(
                event_dossier_source_id=claim.event_dossier_source_id,
                scope_key=claim.scope_key,
            ).order_by("-recorded_at", "-pk").values_list("pk", flat=True).first()
            if newest_anchor == claim.pk and (latest is None or latest.outcome == "pending" or latest.method_version in auto_non_release_methods):
                record_intake_decision(dossier.pk, claim_id=claim.pk, outcome="non_release",
                                       actor="pulse-identity", reason=reason, method_version=method)
        elif (latest and latest.method_version in auto_non_release_methods and latest.outcome == "non_release"
              and latest.supporting_claim_id != claim.pk and latest.supporting_claim.recorded_at < claim.recorded_at):
            record_intake_decision(dossier.pk, claim_id=claim.pk, outcome="pending", actor="pulse-identity",
                                   reason="Newer source evidence supersedes the non-release finding.", method_version=latest.method_version)
    if reason and not accepted:
        return {"status": "unresolved", "product_id": None, "product_key": None, "dossier_id": str(dossier.pk),
                "anchor_claim_id": str(claim.pk), "identity_claim_id": None}

    name, brand_id = finding.get("observed_name"), finding.get("brand_id")
    model_finding = finding.get("category") in MODEL_CATEGORIES
    if name and model_finding:
        from core.product_identity_locks import lock_hf_offering_name

        lock_hf_offering_name(name)
    if detail and any(
        getattr(detail, reviewed) and finding.get(reported)
        and getattr(detail, reviewed).casefold() != finding[reported].casefold()
        for reviewed, reported in (("version_label", "version"), ("variant", "variant"))
    ):
        product = None
    identity_is_specific = bool(name) and all(
        not finding.get(field) or finding[field].casefold() in name.casefold()
        for field in ("version", "variant")
    )
    if (
        product is None
        and unbound
        and claim.event_dossier_source.post_id
        and bool(name)
    ):
        from django.db.models import F, Q

        from core.event_dossiers import add_claim
        from core.models import PostBrandProduct

        edges = PostBrandProduct.objects.select_for_update().filter(
            post_id=claim.event_dossier_source.post_id,
            observed_name__iexact=name,
        ).filter(Q(product__brand_id__isnull=True) | Q(product__brand_id=F("brand_id")))
        if brand_id:
            edges = edges.filter(brand_id=brand_id)
        candidates = list(edges.select_related("product")[:2])
        if len(candidates) == 1:
            edge = candidates[0]
            chosen = edge.product
            if (
                not chosen.repo_id
                and edge.brand_id != "_unattributed"
                and chosen.display_name
                and chosen.display_name.casefold() == name.casefold()
            ):
                from core.product_preview_names import resolve_preview_candidates

                ids = resolve_preview_candidates(edge.brand_id, name, {chosen.pk})
                if len(ids) != 1:
                    identity_conflict = True
                elif chosen.pk not in ids:
                    chosen = Product.objects.get(pk=next(iter(ids)))
                    resolved_by_preview = True
            identity_conflict = identity_conflict or not release_category_supports_product(
                chosen, finding.get("category"), post_id=claim.event_dossier_source.post_id, name=name,
            )
        if len(candidates) == 1 and not identity_conflict:
            linked = dossier.sources.get(post_id=claim.event_dossier_source.post_id)
            prior = EventDossierClaim.objects.filter(
                event_dossier_source=linked,
                scope_key="pulse-self-identity-v1:" + finding["finding_key"],
                extraction_version="pulse-product-identity-v1",
                source_archive_id=claim.source_archive_id,
            )
            prior_ids = set(prior.values_list("reported_product_id", flat=True).distinct()[:2])
            # Keep already issued identity claims bound to their original evidence.
            # Chart and catalog readers apply the later, dated publisher disclosure.
            if prior_ids == {edge.product_id} and chosen.pk != edge.product_id:
                disclosed_product = chosen
                chosen = edge.product
                resolved_by_preview = True
            if not prior_ids or prior_ids == {chosen.pk}:
                product = chosen
                # The verified edge names the exact Product even when a source
                # reports its version separately or in quoted context.
                identity_is_specific = True
                identity_claim = prior.order_by("pk").first() if prior_ids else add_claim(
                    linked.pk,
                    claim_kind="release_context",
                    scope_key="pulse-self-identity-v1:" + finding["finding_key"],
                    assertion_text="Existing verified post/product association identifies the named offering",
                    source_excerpt=claim.source_excerpt,
                    source_locator=claim.source_locator,
                    extraction_version="pulse-product-identity-v1",
                    source_archive_id=claim.source_archive_id,
                    reported_brand_id=(
                        None if candidates[0].brand_id == "_unattributed" else candidates[0].brand_id
                    ),
                    reported_product_id=product.pk,
                )
            else:
                identity_conflict = True
    created = False
    issuer = finding.get("issuer_evidence")
    post = (
        claim.event_dossier_source.post if claim.event_dossier_source.post_id else None
    )
    # A selected v2 publication already contains P1's release and publisher
    # judgment. Archived older packets keep their original qualification path.
    trusted_finding = False
    trusted_publisher = False
    from core.classified_product_releases import TARGETED_RELEASE_REVISION

    if post and name and packet["extraction_version"] in {
        "compressed8-pulse-content-v2", TARGETED_RELEASE_REVISION,
    }:
        from core.classified_product_releases import (
            read_publication_findings,
            selected_release_revision,
        )

        selected = selected_release_revision(post.pk)
        if selected and selected["revision_id"] == packet["revision_id"]:
            published = read_publication_findings(post.pk)
            trusted_finding = bool(published and any(
                row["anchor_claim_id"] == str(claim.pk) for row in published
            ))
    if trusted_finding:
        from core.classified_product_releases import replay_compressed_publisher, replay_saved_publisher

        if packet["extraction_version"] == TARGETED_RELEASE_REVISION:
            finding = replay_saved_publisher(finding, post)
        else:
            finding = replay_compressed_publisher(finding, post)
        issuer = finding.get("issuer_evidence")
    if (
        product is None and trusted_finding and model_finding and identity_is_specific
        and not identity_conflict and unbound
        and finding["novelty"] in {"new_release", "historical_release", "availability_update"}
    ):
        product, created, identity_claim = _resolve_hosted_publisher_product(claim, finding)
    if (product is None and trusted_finding and identity_is_specific and not identity_conflict
            and unbound and finding.get("category") == "other"):
        from core.event_dossiers import add_claim
        from core.product_release_project_evidence import saved_project_identity

        project = saved_project_identity(claim, finding)
        if project:
            product = project.reported_product
        elif finding.get("access_page"):
            from core.product_release_access_pages import resolve_access_page_product

            product, project = resolve_access_page_product(claim, finding)
        if product and project:
            identity_claim = add_claim(
                claim.event_dossier_source_id, claim_kind="release_context",
                scope_key="pulse-self-identity-v1:" + finding["finding_key"],
                assertion_text="Exact source-linked change or project identifies the software",
                source_excerpt=project.source_excerpt, source_locator=project.source_locator,
                extraction_version="pulse-product-identity-v1", source_archive_id=claim.source_archive_id,
                reported_product_id=product.pk,
            )
    software_update = False
    if (trusted_finding and finding.get("category") == "other" and finding.get("version")
            and not finding.get("variant") and issuer and issuer.get("relation") == "attributed_party"
            and (issuer.get("observed_name") or "").casefold() == name.casefold()):
        from core.classified_product_releases import cited_release_sentence

        passage = cited_release_sentence(
            post.text or "", name, issuer["observed_name"], issuer.get("observed_handle"), finding["version"],
        )
        software_update = bool(passage and passage == issuer.get("source_excerpt"))
        identity_is_specific = identity_is_specific or software_update
    quoted_original = None
    if (product is None and trusted_finding and model_finding and identity_is_specific and not identity_conflict
            and unbound and not issuer and post.is_quote and finding["novelty"] != "unresolved"):
        from core.release_publisher_recovery import saved_quoted_announcement

        verified_quote = saved_quoted_announcement(post, finding)
        if verified_quote:
            quoted_original, brand_id, statement = verified_quote
            issuer = {
                "relation": "attributed_party",
                "source_excerpt": statement,
                "source_locator": quoted_original.tweet_url,
            }
            trusted_publisher = True
    publisher_article = document_model = publisher_evidence = None
    if (product is None and trusted_finding and identity_is_specific and not identity_conflict
            and unbound and not quoted_original):
        from core.product_release_document_models import saved_document_model
        from core.product_release_publisher_articles import saved_publisher_article

        publisher_article = saved_publisher_article(claim, finding)
        document_model = None if publisher_article else saved_document_model(post, finding)
        publisher_evidence = publisher_article or document_model
        if publisher_evidence:
            brand_id = publisher_evidence.reported_brand_id
            issuer = {
                "relation": "attributed_party", "source_locator": publisher_evidence.source_locator,
                "source_excerpt": publisher_evidence.source_excerpt,
            }
            trusted_publisher = True
    upload_source = None
    catalog_offer = None
    cited_model = None
    if (product is None and trusted_finding and model_finding
            and not identity_conflict and unbound):
        from core.classified_product_releases import named_weights_passages
        from core.release_provider_identity import bind_corroborated_hf_capture

        if identity_is_specific:
            cited_only = _verified_cited_model(post, finding, claim)
            if cited_only is not None:
                product = cited_only
                resolved_by_cited_url_only = True
            else:
                product = bind_corroborated_hf_capture(claim, finding, dossier)
            if product is None and not _cited_model_repos(post, finding):
                product = _product_from_repository_followup(post, finding)
        elif (finding["novelty"] == "availability_update" and finding.get("candidate_repo_id")
              and any(named_weights_passages(post, finding))):
            # A size in parentheses can qualify the source's name independently
            # of the Hub slug. Require the reciprocal model and project documents.
            product = bind_corroborated_hf_capture(claim, finding, dossier, require_parameter_variant=True)
            identity_is_specific = product is not None
        if product is not None:
            from core.event_dossiers import add_claim

            linked = dossier.sources.get(post_id=post.pk)
            identity_claim = add_claim(
                linked.pk,
                claim_kind="release_context",
                scope_key="pulse-self-identity-v1:" + finding["finding_key"],
                assertion_text="The report or its source-linked follow-up identifies the exact repository Product",
                source_excerpt=claim.source_excerpt,
                source_locator=claim.source_locator,
                extraction_version="pulse-product-identity-v1",
                source_archive_id=claim.source_archive_id,
                reported_product_id=product.pk,
            )
    if (product is None and not quoted_original and not publisher_evidence and trusted_finding and identity_is_specific
            and not identity_conflict and unbound):
        from core.product_availability_identity import (
            reported_existing_offer,
            saved_upload_source,
        )

        upload_source = saved_upload_source(post, finding, claim.pk, dossier)
        if upload_source:
            brand_id, issuer, original_claim_id = upload_source
        else:
            cited_model = _cited_catalog_model(post, finding, claim=claim) if model_finding else None
            if cited_model:
                known_product, brand_id = cited_model
                catalog_offer = (known_product, issuer)
            else:
                catalog_offer = reported_existing_offer(post, finding)
                if catalog_offer:
                    known_product, issuer = catalog_offer
                    brand_id = known_product.brand_id
    if (trusted_finding and product is None and not quoted_original and not publisher_evidence and not identity_conflict and identity_is_specific
            and unbound and (
                upload_source or catalog_offer or software_update or finding.get("novelty") in {"new_release", "historical_release"}
            )):
        from core.publisher_accounts import resolve_release_publisher

        brand_id = (brand_id if upload_source or catalog_offer else resolve_release_publisher(post=post, finding=finding))
        trusted_publisher = bool(brand_id and issuer)
    if (
        product is None
        and not identity_conflict
        and unbound
        and post
        and (publisher_evidence or quoted_original or upload_source or catalog_offer or (software_update and trusted_publisher) or finding.get("novelty") == "new_release"
             or (trusted_publisher and finding.get("novelty") == "historical_release"))
        and (trusted_publisher or (
        not trusted_finding and identity_is_specific
        and isinstance(issuer, dict)
        and issuer.get("relation") == "source_author"
        and isinstance(issuer.get("source_excerpt"), str)
        and issuer["source_excerpt"] in (post.text or "")
        and name.casefold() in issuer["source_excerpt"].casefold()
        and not post.is_retweet
        and not post.is_quote
        and post.author_id
        and post.author.data_source_id == "x"
        ))
    ):
        import re

        from django.db import connection
        from django.db.models import F, Q

        from core.classified_product_releases import source_release_names
        from core.measurement_taxonomy import digest, resolve_subject_id
        from core.models import (
            BrandAccount,
            MeasurementSubject,
            PostBrandProduct,
            PostSubjectAttribution,
            ProductReleaseDetail,
            ProductType,
        )
        from core.product_release_intake import _FUTURE, _NEGATED

        # Preserve the historical fallback for older saved generations. New
        # selected generations use P1's saved publisher decision directly.
        statement = issuer["source_excerpt"]
        post_text = post.text or ""
        prefix = post_text[:post_text.find(statement)]
        direct_launch = re.search(
            r"\b(?:we|i|our\s+team)\s+(?:(?:have|just|are|had)\s+)*"
            r"(?:release[ds]?|releasing|launch(?:ed|ing)?|introduc(?:e|ed|ing))\b"
            r"\s+(?:our\s+|the\s+|new\s+)*" + re.escape(name) + r"(?!\w)",
            statement,
            re.IGNORECASE,
        )
        lead = prefix + (statement[:direct_launch.start()] if direct_launch else "")
        quoted = bool(re.search(r'["“”]', lead)) or bool(
            re.search(r"(?:says?|said|wrote|quot(?:e|ed))\s*:?\s*$", lead, re.IGNORECASE)
        )
        owners = [brand_id] if trusted_publisher else list(
            BrandAccount.objects.filter(
                account_id=post.author_id,
                role_id="official",
                brand__is_sentinel=False,
            ).values_list("brand_id", flat=True)[:2]
        )
        category = finding.get("category")
        category_row = (
            ProductType.objects.filter(code=category).first() if category else None
        )
        if (trusted_publisher and (not upload_source or category_row)) or (
            direct_launch
            and not _FUTURE.search(statement)
            and not _NEGATED.search(statement)
            and not quoted
            and post.text.count(statement) == 1
            and len(owners) == 1
            and (not brand_id or brand_id == owners[0])
            and not finding.get("brand_candidate_id")
            and (category is None or category_row)
        ):
            owner = owners[0]
            alternates = source_release_names(post, finding)[1:] if trusted_finding else ()
            if document_model and document_model.assertion_text != name:
                alternates = (*alternates, document_model.assertion_text)
            names = (name, *(
                value for value in alternates if all(
                    not finding.get(field) or finding[field].casefold() in value.casefold()
                    for field in ("version", "variant")
                )
            ))
            if model_finding and len(names) > 1:
                from core.product_identity_locks import (
                    hf_offering_key,
                    lock_product_evidence_names,
                )

                lock_product_evidence_names(hf_offering_key(value) for value in names)
            from core.product_aliases import normalize_name_alias
            from core.smart_matcher import same_company_brands

            with connection.cursor() as cursor:
                for observed_name in sorted({normalize_name_alias(value) or value.casefold() for value in names}):
                    if not _acquire_product_create_lock(owner, observed_name, cursor=cursor):
                        raise ValueError("Product identity is busy; retry")
            company_brands = _same_company_brand_ids(owner)
            exact_names = Q(observed_name__iexact=name)
            display_names = Q(display_name__iexact=name)
            norm_names = {normalize_name_alias(v) for v in names if normalize_name_alias(v)}
            if catalog_offer and not cited_model:
                # The hosted-offer reader already checked spelling, variant and named publisher.
                display_names |= Q(pk=known_product.pk)
            for alternate in names[1:]:
                exact_names |= Q(observed_name__iexact=alternate)
                display_names |= Q(display_name__iexact=alternate)
            # Existing source-backed exact names can resolve only when all
            # candidate records point to one Product. A display name alone is
            # a lead and cannot justify a match or creation.
            edge_ids = set(
                PostBrandProduct.objects.filter(
                    exact_names, brand_id__in=company_brands,
                )
                .exclude(product__disabled=True)
                .values_list("product_id", flat=True)
                .distinct()[:5]
            )
            named_qs = Product.objects.filter(
                brand_id__in=company_brands,
            ).exclude(disabled=True)
            named_ids = set(
                named_qs.filter(display_names).values_list("pk", flat=True)[:5]
            )
            if not named_ids and norm_names:
                for pid, dname in named_qs.values_list("pk", "display_name")[:200]:
                    if normalize_name_alias(dname or "") in norm_names:
                        named_ids.add(pid)
            # Only the current confirmed conclusion of an unmerged dossier names a
            # Product. Provisional intake details are immutable and may later be
            # superseded or rejected, so they must not seed identity candidates.
            reviewed_ids = set(
                ProductReleaseDetail.objects.filter(
                    exact_names, product__brand_id__in=company_brands,
                    review__review_state="confirmed",
                    review__event_dossier__current_review_id=F("review_id"),
                    review__event_dossier__merged_into__isnull=True,
                )
                .exclude(product__disabled=True)
                .values_list("product__id", flat=True)
                .distinct()[:5]
            )
            attributed_ids = set(
                PostSubjectAttribution.objects.filter(
                    exact_names, subject__subject_kind="product",
                    subject__product__brand_id__in=company_brands,
                ).exclude(policy_version="pulse-publisher-preview-v1")
                .exclude(subject__product__disabled=True)
                .values_list("subject__product__id", flat=True)
                .distinct()[:5]
            )
            native_ids = set()
            if trusted_publisher and model_finding:
                for observed_name in names:
                    native_candidates = _publisher_native_candidates(owner, observed_name)
                    if native_candidates is None:
                        native_ids = None
                        break
                    native_ids.update(native_candidates)
                if native_ids is not None and cited_model and known_product.repo_id:
                    native_ids.add(known_product.pk)
            from core.product_aliases import lookup_product_identifiers

            alias_ids = {
                hit.product_id
                for value in names
                for hit in lookup_product_identifiers(
                    value,
                    min_trust="confirmed",
                    alias_kinds=("release_claim", "manual_alias"),
                    match_mode="name",
                    brand_id=owner,
                    finding=finding,
                    strict_owner_brand_id=owner,
                    strict_finding=finding,
                    entry_sources=("product_alias",),
                )
                if hit.brand_id and same_company_brands(hit.brand_id, owner)
            }
            candidate_ids = edge_ids | named_ids | reviewed_ids | attributed_ids | alias_ids | (native_ids or set())
            # Also check active unbranded exact-name Product rows so we reuse instead of duplicating.
            if not candidate_ids and norm_names:
                unbranded_exact = list(
                    Product.objects.filter(brand_id__isnull=True, display_name__iexact=name)
                    .exclude(disabled=True)
                    .order_by("pk")[:2]
                )
                if len(unbranded_exact) == 1:
                    candidate_ids.add(unbranded_exact[0].pk)
            from core.product_preview_names import resolve_preview_candidates

            # A preview disclosure for one spelling cannot hide conflicting evidence for the other.
            raw_candidate_ids = set(candidate_ids)
            candidate_ids = set().union(*(
                resolve_preview_candidates(owner, value, candidate_ids) for value in names
            ))
            if candidate_ids != raw_candidate_ids:
                resolved_by_preview = True
            # Collapse legacy same-company, same-normalized-name duplicate Products deterministically
            # toward the canonical repo-backed row so historical duplicates never block linking (U2).
            if len(candidate_ids) > 1:
                cand_rows = list(
                    Product.objects.filter(pk__in=candidate_ids)
                    .exclude(disabled=True)
                    .order_by("pk")
                )
                same_name_keys = {normalize_name_alias(p.display_name or "") for p in cand_rows}
                if (
                    cand_rows
                    and len(same_name_keys) == 1
                    and all(
                        not p.brand_id or same_company_brands(p.brand_id, owner)
                        for p in cand_rows
                    )
                ):
                    cand_rows.sort(
                        key=lambda p: (
                            not bool((p.repo_id or "").strip()),
                            p.brand_id is None,
                            p.pk,
                        )
                    )
                    winner_id = cand_rows[0].pk
                    candidate_ids = {winner_id}
                    if edge_ids:
                        edge_ids = {winner_id}
                    if alias_ids:
                        alias_ids = {winner_id}
            if native_ids is None:
                identity_conflict = True
            elif len(candidate_ids) == 1 and (trusted_publisher or (edge_ids | alias_ids) == candidate_ids):
                candidates = Product.objects.select_for_update().filter(pk=next(iter(candidate_ids)))
                if catalog_offer:
                    candidates = candidates.filter(pk=known_product.pk)
                if upload_source or publisher_evidence:
                    candidates = candidates.filter(product_type=category_row)
                product = candidates.first()
                if product and not release_category_supports_product(product, category, post_id=post.pk, name=name):
                    product = None
                if product and any(
                    _alternate_release_conflicts(product, post=post, alternate=alternate, finding=finding)
                    for alternate in names[1:]
                ):
                    product = None
                if product and product.repo_id and trusted_publisher and model_finding:
                    cited_repos = _cited_model_repos(post, finding)
                    if cited_repos and (cited_repos != {product.repo_id.casefold()} or product.pk not in native_ids):
                        product = None
            elif not candidate_ids and not catalog_offer and (
                document_model or looks_like_product_name(name, {**finding, "brand_id": owner})
            ):
                # Owner decision 2026-12-07: a brand-attributed description ("new AI model for car
                # crash simulation") is evidence, not a Product; a verified project document's name is.
                product, created = find_or_create_product(
                    defaults={
                        "brand_id": owner,
                        "display_name": document_model.assertion_text if document_model else name,
                        "product_type": category_row,
                        "hf_type": "",
                    },
                    allow_new=True,
                )
            if product is not None:
                if product.pk in native_ids and (product.brand_id is None or (not product.product_type_id and category_row)):
                    product.brand_id = owner
                    if not product.product_type_id:
                        product.product_type = category_row
                    product.save(update_fields=["brand", "product_type"])
                    from core.smart_connector import schedule_identified_entity

                    schedule_identified_entity(product)
                if model_finding or (product.product_type_id and product.product_type.code in MODEL_CATEGORIES):
                    subject_id = resolve_subject_id("product", str(product.product_key))
                    subject, _ = MeasurementSubject.objects.get_or_create(
                        pk=subject_id,
                        defaults={"subject_kind": "product", "product": product},
                    )
                    if (
                        subject.subject_kind != "product"
                        or subject.product_id != product.product_key
                    ):
                        raise ValueError("Product subject identity conflict")
                from core.product_identity_locks import lock_product_evidence_names

                lock_product_evidence_names(names)
                cited_repo = finding.get("candidate_repo_id")
                PostBrandProduct.objects.get_or_create(
                    post=post,
                    brand_id=owner,
                    product=product,
                    defaults={
                        "observed_name": name,
                        "source_evidence": {
                            "finding_claim_id": str(claim.pk),
                            **({"publisher_finding_claim_id": original_claim_id}
                               if upload_source and original_claim_id != str(claim.pk)
                               else {
                                   "issuer_claim": issuer["relation"],
                                   **({"publisher_article_claim_id": str(publisher_article.pk)} if publisher_article else {}),
                                   **({"publisher_document_model_claim_id": str(document_model.pk)} if document_model else {}),
                                   **({"publisher_post_id": quoted_original.pk} if quoted_original else {}),
                                   **({"cited_repo_id": cited_repo}
                                      if cited_repo and _cited_model_repos(post, finding)
                                      == {cited_repo.casefold()} else {}),
                               }),
                        },
                        "verification_policy_version": "pulse-product-identity-v1",
                    },
                )
                if product.pk in native_ids:
                    from core.release_provider_identity import bind_captured_hf_identity

                    bind_captured_hf_identity(product)
                from core.event_dossiers import add_claim

                linked = dossier.sources.get(post_id=post.pk)
                identity_claim = add_claim(
                    linked.pk,
                    claim_kind="release_context",
                    scope_key="pulse-self-identity-v1:" + finding["finding_key"],
                    assertion_text=("Publisher lists this model in its saved upload post" if upload_source else
                                    "Source cites the exact model repository of its catalogued publisher" if cited_model else
                                    "Source names the existing model and its catalogued publisher" if catalog_offer else
                                    "Cited publisher article identifies its named offering" if publisher_article else
                                    "The publisher's verified project document identifies this model" if document_model else
                                    "Verified quoted original identifies the offering's publisher" if quoted_original else
                                    "Classifier identified the offering's publisher" if trusted_publisher
                                    else "Official source identifies its named offering"),
                    source_excerpt=issuer["source_excerpt"],
                    source_locator=issuer.get("source_locator"),
                    extraction_version="pulse-product-identity-v1",
                    source_archive_id=claim.source_archive_id,
                    reported_brand_id=owner,
                    reported_product_id=product.pk,
                )
    if product is not None and document_model and product.brand_id == document_model.reported_brand_id:
        from core.product_release_document_models import retain_weights_status

        retain_weights_status(document_model, claim, product)
    if product is not None and (identity_is_specific or trusted_publisher) and finding["novelty"] != "unresolved":
        from core.event_dossiers import add_claim

        if trusted_finding and product.brand_id:
            from core.product_release_publisher_articles import record_article_action

            record_article_action(claim, finding, product)
        if quoted_original:
            from core.product_release_pipeline import (
                recover_prior_publisher_announcement,
            )

            recover_prior_publisher_announcement(
                dossier=dossier, product=product, finding=finding, post=post, original_post_id=quoted_original.pk,
            )

        linked = dossier.sources.get(
            post_id=claim.event_dossier_source.post_id,
            collection_observation_id=claim.event_dossier_source.collection_observation_id,
        )
        add_claim(
            linked.pk, claim_kind="release_context",
            scope_key=f"pulse-event-member-v1:{finding['finding_key']}:{_event_identity_hash(product, finding)}",
            assertion_text="Finding has an exact source-qualified Product and version identity",
            source_excerpt=claim.source_excerpt, source_locator=claim.source_locator,
            extraction_version="pulse-event-identity-v1", source_archive_id=claim.source_archive_id,
            reported_product_id=product.pk,
        )
        if trusted_finding and post and product.brand_id and finding.get("alias_evidence"):
            from core.classified_product_releases import source_release_names
            from core.product_aliases import normalize_name_alias, record_release_claim_alias

            release_names = source_release_names(linked.post, finding)
            if len(release_names) == 2:
                canonical_key = normalize_name_alias(product.display_name)
                for spelling in release_names:
                    if normalize_name_alias(spelling) != canonical_key:
                        record_release_claim_alias(
                            product,
                            spelling,
                            post=linked.post,
                            anchor_claim=claim,
                        )
        if (trusted_finding and post and issuer and issuer["relation"] == "source_author"
                and model_finding and product.repo_id and finding["novelty"] == "availability_update"
                and unbound):
            cited_model = cited_model or _cited_catalog_model(post, finding, claim=claim)
            if cited_model and (cited_model[0].pk, cited_model[1]) == (product.pk, product.brand_id):
                _record_linked_weights_update(linked, claim, finding, product, post)
        from core.product_identity_locks import lock_product_evidence_names
        from core.product_release_lineage_recovery import (
            WAKEUP_BUDGETS,
            register_lineage_wakeup,
        )

        lock_product_evidence_names([name])
        if _resolved_anchor_product(claim, dossier, packet=packet) == product.pk:
            register_lineage_wakeup(parent_claim_id=claim.pk, cause_review_id=binding_review_id(dossier),
                                    budgets=WAKEUP_BUDGETS, only_if_dependents=True)
    if product is not None:
        from core.product_preview_names import register_publisher_preview

        register_publisher_preview(post, product, claim, finding)
        if trusted_finding:
            _join_reported_successor_family(product, finding, claim)
        _ensure_model_family(product, finding, claim)
        if trusted_finding and finding.get("family_evidence"):
            _apply_reported_family_name(product, finding["family_evidence"], claim)
        if (trusted_finding and post and product.brand_id
                and packet["extraction_version"] == TARGETED_RELEASE_REVISION):
            from core.targeted_extraction import persist_pulse_release_projections

            persist_pulse_release_projections(
                post, [{**finding, "brand_id": product.brand_id, "brand_candidate_id": None}],
                TARGETED_RELEASE_REVISION,
            )
    # The stored identity claim describes what the source established at the time.
    # Return today's publisher-supported identity to callers replaying that claim.
    if product is not None and disclosed_product is not None:
        product = disclosed_product
    smart_or_corroborated = False
    if product is None and unbound and not identity_conflict and finding.get("observed_name"):
        # Smart-Matcher stage 5a: the ordinary paths left a Product-link gap; fill it from
        # our own records (confirmed or corroborated alias, or the one named sibling on the
        # same brand) without creating anything or calling a provider.
        from celery.exceptions import SoftTimeLimitExceeded
        from core.smart_matcher import resolve_product_link

        try:
            matched = resolve_product_link(dossier, claim, finding)
        except SoftTimeLimitExceeded:
            raise
        except Exception:  # noqa: BLE001 - identity must not fail because a lookup did
            logging.getLogger(__name__).exception("Smart-Matcher identify failed for claim %s", claim.pk)
            matched = None
        if matched is not None:
            product, identity_claim = matched
            created = False
            smart_or_corroborated = True
    if (
        product is None
        and unbound
        and not identity_conflict
        and finding.get("observed_name")
        and finding.get("novelty") == "new_release"
    ):
        promoted = _resolve_corroborated_or_repo_product(dossier, claim, finding)
        if promoted is not None:
            product, identity_claim, created = promoted
            smart_or_corroborated = True
    if smart_or_corroborated and product is not None:
        # Record the event-membership claim so reconcile_product_release_events can merge
        # Smart-Matcher and corroborated resolutions into the canonical EventDossier.
        linked = dossier.sources.get(
            post_id=claim.event_dossier_source.post_id,
            collection_observation_id=claim.event_dossier_source.collection_observation_id,
        )
        add_claim(
            linked.pk,
            claim_kind="release_context",
            scope_key=f"pulse-event-member-v1:{finding['finding_key']}:{_event_identity_hash(product, finding)}",
            assertion_text="Finding has an exact source-qualified Product and version identity",
            source_excerpt=claim.source_excerpt,
            source_locator=claim.source_locator,
            extraction_version="pulse-event-identity-v1",
            source_archive_id=claim.source_archive_id,
            reported_product_id=product.pk,
        )
    from core.product_release_reviews import ensure_post_product_edge, record_intake_conclusion

    if product is not None and post is not None:
        ensure_post_product_edge(
            post=post, product=product, finding=packet["finding"], anchor=claim,
        )
        if (
            not resolved_by_cited_url_only
            and not resolved_by_preview
            and not finding.get("alias_evidence")
            and not smart_or_corroborated
        ):
            from core.product_aliases import record_runtime_observed_alias

            record_runtime_observed_alias(
                product,
                finding.get("observed_name"),
                post=post,
                anchor_claim=claim,
                finding=finding,
            )
    if product is not None:
        _materialize_reported_relationships(claim, product, packet["finding"])
    record_intake_conclusion(
        dossier=dossier, anchor=claim, finding=packet["finding"], product=product,
        identity_claim=identity_claim, identity_conflict=bool(identity_conflict),
    )
    return {
        "status": "created" if created else "matched" if product else "unresolved",
        "product_id": product.pk if product else None,
        "product_key": str(product.product_key) if product else None,
        "dossier_id": str(dossier.pk),
        "anchor_claim_id": str(claim.pk),
        "identity_claim_id": str(identity_claim.pk) if identity_claim else None,
    }


def _materialize_reported_relationships(claim, product, finding):
    """Materialize source-reported ``pulse-relationship-v1:`` claims into ``ProductRelationship``
    whenever the related offering uniquely matches an existing catalog Product."""
    from django.db.models import F, Q

    from core.measurement_taxonomy import configure_taxonomy
    from core.models import EventDossierClaim, Product, ProductRelationship
    from core.product_aliases import (
        lookup_product_identifiers,
        product_aliases_for_product,
    )

    key = finding.get("finding_key")
    if not key:
        return
    rel_claims = list(
        EventDossierClaim.objects.filter(
            event_dossier_source_id=claim.event_dossier_source_id,
            scope_key__startswith=f"pulse-relationship-v1:{key}:",
            reported_relationship_type_id__isnull=False,
            related_offering_name__isnull=False,
        ).select_related("reported_relationship_type")[:10]
    )
    if not rel_claims:
        return
    for rel_claim in rel_claims:
        target_name = (rel_claim.related_offering_name or "").strip()
        if not target_name:
            continue
        target_ids = sorted(
            {
                hit.product_id
                for hit in lookup_product_identifiers(target_name, min_trust="confirmed")
                if hit.product_id != product.pk
            }
        )
        if len(target_ids) != 1:
            continue
        parent = Product.objects.filter(pk=target_ids[0]).first()
        if parent is None:
            continue
        if parent.product_type_id is None or product.product_type_id is None:
            continue
        role_code = rel_claim.reported_relationship_type.code
        if ProductRelationship.objects.filter(
            parent_product_id=parent.product_key,
            child_product_id=product.product_key,
            product_relationship_type_id=rel_claim.reported_relationship_type_id,
        ).exists():
            continue
        spec = {
            "reviewed_by": "pulse-reported-relationship-v1",
            "subjects": [
                {"kind": "product", "key": str(parent.product_key)},
                {"kind": "product", "key": str(product.product_key)},
            ],
            "relationships": [{
                "parent": str(parent.product_key),
                "child": str(product.product_key),
                "type": role_code,
                "evidence_method": "source_reported",
                "evidence": {
                    "finding_claim_id": str(claim.pk),
                    "relationship_claim_id": str(rel_claim.pk),
                    "source_excerpt": rel_claim.source_excerpt,
                    "source_locator": rel_claim.source_locator,
                },
            }],
            "groups": [],
            "affiliations": [],
        }
        try:
            with transaction.atomic():
                configure_taxonomy(spec)
        except Exception:  # noqa: BLE001 - optional relationship materialization must not fail identity
            logging.getLogger(__name__).warning(
                "Could not materialize reported relationship %s -> %s (%s)",
                parent.product_key, product.product_key, role_code, exc_info=True,
            )

    # Reverse pass: if an earlier resolved offering reported a relationship pointing to this
    # newly resolved Product by display_name or confirmed alias, materialize that edge regardless of arrival order.
    reverse_names = [product.display_name] if product.display_name else []
    reverse_names.extend(
        row.alias
        for row in product_aliases_for_product(
            product.pk,
            min_trust="confirmed",
            alias_kinds=("release_claim", "manual_alias"),
        )
    )
    if reverse_names:
        from django.db.models import Value
        from django.db.models.functions import MD5, Upper

        deduped_names = list({label.casefold(): label for label in reverse_names if label}.values())
        name_filter = Q()
        hash_values = []
        for label in deduped_names:
            name_filter |= Q(related_offering_name__iexact=label)
            hash_values.append(MD5(Upper(Value(label))))
        incoming = list(
            EventDossierClaim.objects.annotate(_rel_hash=MD5(Upper("related_offering_name")))
            .filter(
                name_filter,
                _rel_hash__in=hash_values,
                scope_key__startswith="pulse-relationship-v1:",
                reported_relationship_type_id__isnull=False,
            )
            .exclude(event_dossier_source_id=claim.event_dossier_source_id)
            .select_related("reported_relationship_type")[:10]
        )
        for rel_claim in incoming:
            parts = rel_claim.scope_key.split(":")
            if len(parts) < 3:
                continue
            rel_key = parts[1]
            child_ids = list(
                EventDossierClaim.objects.filter(
                    event_dossier_source_id=rel_claim.event_dossier_source_id,
                    scope_key=f"pulse-self-identity-v1:{rel_key}",
                    reported_product_id__isnull=False,
                ).values_list("reported_product_id", flat=True).distinct()[:2]
            )
            if not child_ids:
                from core.models import ProductReleaseDetail

                dossier_id = rel_claim.event_dossier_source.event_dossier_id
                child_ids = list(
                    ProductReleaseDetail.objects.filter(
                        review__event_dossier_id=dossier_id,
                        review__event_dossier__current_review_id=F("review_id"),
                        product__isnull=False,
                    ).values_list("product__id", flat=True).distinct()[:2]
                )
            if len(child_ids) != 1 or child_ids[0] == product.pk:
                continue
            child = Product.objects.filter(pk=child_ids[0]).first()
            if child is None or child.product_type_id is None or product.product_type_id is None:
                continue
            resolved_parents = {
                hit.product_id
                for hit in lookup_product_identifiers(
                    rel_claim.related_offering_name,
                    min_trust="confirmed",
                    brand_id=child.brand_id,
                )
                if hit.product_id != child.pk
            }
            if resolved_parents != {product.pk}:
                continue
            if ProductRelationship.objects.filter(
                parent_product_id=product.product_key,
                child_product_id=child.product_key,
                product_relationship_type_id=rel_claim.reported_relationship_type_id,
            ).exists():
                continue
            spec = {
                "reviewed_by": "pulse-reported-relationship-v1",
                "subjects": [
                    {"kind": "product", "key": str(product.product_key)},
                    {"kind": "product", "key": str(child.product_key)},
                ],
                "relationships": [{
                    "parent": str(product.product_key),
                    "child": str(child.product_key),
                    "type": rel_claim.reported_relationship_type.code,
                    "evidence_method": "source_reported",
                    "evidence": {
                        "finding_claim_id": str(claim.pk),
                        "relationship_claim_id": str(rel_claim.pk),
                        "source_excerpt": rel_claim.source_excerpt,
                        "source_locator": rel_claim.source_locator,
                    },
                }],
                "groups": [],
                "affiliations": [],
            }
            try:
                with transaction.atomic():
                    configure_taxonomy(spec)
            except Exception:  # noqa: BLE001
                logging.getLogger(__name__).warning(
                    "Could not materialize reverse reported relationship %s -> %s",
                    product.product_key, child.product_key, exc_info=True,
                )


def _event_identity_hash(product, finding):
    from core.measurement_taxonomy import digest

    return digest([str(product.product_key), *(
        (finding.get(field) or "").casefold() for field in ("version", "variant")
    )])


_EVENT_COMPATIBILITY_REVISION = "pulse-event-compatibility-v1"


def _event_membership_binding(anchor, membership_hash):
    # These values survive copying claims onto the canonical dossier. The
    # verified archive checksum includes the source and the exact finding.
    return (anchor.source_archive.content_sha256, anchor.extraction_version, anchor.scope_key, membership_hash)


def _event_compatibility_scope(product, bindings):
    from core.measurement_taxonomy import digest

    checksum = digest([_EVENT_COMPATIBILITY_REVISION, str(product.product_key), sorted(bindings)])
    return f"{_EVENT_COMPATIBILITY_REVISION}:{checksum}"


def _resolved_anchor_product(anchor, dossier, *, packet=None):
    """Use only this finding's current review or its exact saved identity claim."""
    from core.models import (
        EventDossierClaim,
        EventDossierReviewClaim,
        ProductReleaseDetail,
    )

    reviewed_product = None
    review = binding_review(dossier)
    if review:
        if review.review_state != "confirmed":
            return None
        detail = ProductReleaseDetail.objects.filter(review_id=review.pk).values(
            "product__id", "version_label", "variant"
        ).first()
        if detail is None:
            return None
        from core.product_release_dossiers import _read_pulse_packet

        finding = (packet or _read_pulse_packet(anchor))["finding"]
        if any(
            detail[field] and finding.get(source)
            and detail[field].casefold() != finding[source].casefold()
            for field, source in (("version_label", "version"), ("variant", "variant"))
        ):
            return None
        reviewed_product = detail["product__id"]
        disposition = EventDossierReviewClaim.objects.filter(
            review_id=review.pk, claim=anchor,
        ).values_list("disposition", flat=True).first()
        if disposition == "accepted":
            return reviewed_product
        if disposition is not None:
            return None
    key = anchor.scope_key.removeprefix("pulse-finding-v1:")
    ids = set(EventDossierClaim.objects.filter(
        event_dossier_source_id=anchor.event_dossier_source_id,
        source_archive_id=anchor.source_archive_id,
        scope_key="pulse-self-identity-v1:" + key,
        extraction_version="pulse-product-identity-v1", reported_product__isnull=False,
    ).values_list("reported_product_id", flat=True)[:2])
    result = next(iter(ids)) if len(ids) == 1 else None
    if review and result != reviewed_product:
        return None
    return result


def _qualified_anchor_name(anchor, dossier, *, packet):
    """Use the current accepted review's name, preserving the source packet."""
    from core.models import EventDossierReviewClaim, ProductReleaseDetail

    if (dossier.current_review_id and dossier.current_review.review_state == "confirmed"
            and EventDossierReviewClaim.objects.filter(review_id=dossier.current_review_id,
                                                       claim=anchor, disposition="accepted").exists()
            and _resolved_anchor_product(anchor, dossier, packet=packet)):
        name = ProductReleaseDetail.objects.filter(review_id=dossier.current_review_id).values_list("observed_name", flat=True).first()
        if name:
            return name
    return packet["finding"].get("observed_name")


@transaction.atomic
def reconcile_product_release_events(*, claim_id, candidate_limit, claim_limit, max_merges, max_seconds):
    """Bound reconciliation work and preserve the caller's stricter SQL timeouts."""
    from time import monotonic

    from django.db import connection

    if type(max_seconds) not in (int, float) or not 0 < max_seconds <= 3600:
        raise ValueError("Explicit reconciliation time budget required")
    deadline = monotonic() + max_seconds
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT current_setting('statement_timeout'), current_setting('lock_timeout'), "
            "(SELECT setting::bigint FROM pg_settings WHERE name='statement_timeout'), "
            "(SELECT setting::bigint FROM pg_settings WHERE name='lock_timeout')"
        )
        statement_before, lock_before, statement_ms, lock_ms = cursor.fetchone()
        budget_ms = max(1, int(max_seconds * 1000))
        cursor.execute("SELECT set_config('statement_timeout', %s, true), set_config('lock_timeout', %s, true)",
                       [f"{min(statement_ms or budget_ms, budget_ms)}ms", f"{min(lock_ms or budget_ms, budget_ms)}ms"])
    result = _reconcile_product_release_events(
        claim_id=claim_id, candidate_limit=candidate_limit, claim_limit=claim_limit, max_merges=max_merges, deadline=deadline,
        statement_ms=statement_ms, lock_ms=lock_ms,
    )
    if result["status"] in {"matched", "merged", "conflict"} and not result.get("more_remaining") and not result.get("stop"):
        remaining_merges = max_merges - len(result["merged_ids"])
        if remaining_merges > 0:
            compatible = _reconcile_missing_release_metadata(
                claim_id=claim_id, candidate_limit=candidate_limit, claim_limit=claim_limit,
                max_merges=remaining_merges, deadline=deadline,
            )
            if compatible["merged_ids"] or compatible["more_remaining"]:
                result = {**compatible, "merged_ids": result["merged_ids"] + compatible["merged_ids"]}
    if result["status"] in {"unresolved", "matched", "merged"} and not result.get("more_remaining") and not result.get("stop"):
        remaining_merges = max_merges - len(result["merged_ids"])
        if remaining_merges > 0 and monotonic() < deadline:
            same_name = _reconcile_same_name_dossiers(
                claim_id=claim_id, candidate_limit=candidate_limit,
                max_merges=remaining_merges, deadline=deadline,
            )
            if same_name["merged_ids"] or same_name["more_remaining"]:
                result = {
                    **same_name,
                    "status": "merged" if (result["merged_ids"] or same_name["merged_ids"]) else same_name["status"],
                    "merged_ids": result["merged_ids"] + same_name["merged_ids"],
                }
    if result["status"] in {"matched", "merged"} and not result.get("more_remaining") and monotonic() < deadline:
        from core.models import EventDossierClaim
        from core.product_release_dossiers import _read_pulse_packet
        from core.product_release_pipeline import (
            canonical_dossier,
            recover_prior_publisher_announcement,
        )

        anchor = EventDossierClaim.objects.select_related(
            "event_dossier_source__post", "source_archive"
        ).get(pk=claim_id)
        post = anchor.event_dossier_source.post
        if post and post.created_at:
            event = canonical_dossier(anchor.event_dossier_source.event_dossier_id)
            packet = _read_pulse_packet(anchor)
            product_id = _resolved_anchor_product(anchor, event, packet=packet)
            if product_id:
                recover_prior_publisher_announcement(
                    dossier=event, product=Product.objects.get(pk=product_id), finding=packet["finding"], post=post,
                )
    if monotonic() >= deadline:
        raise TimeoutError("Release reconciliation time budget exceeded")
    with connection.cursor() as cursor:
        cursor.execute("SELECT set_config('statement_timeout', %s, true), set_config('lock_timeout', %s, true)",
                       [statement_before, lock_before])
    return result


def _release_event_candidate_ids(product, *, identity_hash=None):
    """Start from the indexed Product claims and reviews, then inspect their events."""
    from core.models import EventDossier, EventDossierClaim

    members = EventDossierClaim.objects.filter(
        reported_product_id=product.pk,
        scope_key__startswith="pulse-event-member-v1:",
        extraction_version="pulse-event-identity-v1",
    )
    if identity_hash:
        members = members.filter(scope_key__endswith=":" + identity_hash)
    reviewed = EventDossier.objects.filter(
        current_review__review_state="confirmed",
        current_review__product_release__product_id=product.product_key,
    )
    return members.order_by().values_list("event_dossier_source__event_dossier_id", flat=True).union(
        reviewed.order_by().values_list("pk", flat=True), all=True
    )


def _publisher_launch_post(anchor, finding):
    """Identify a direct publisher launch quoted from its actual source."""
    from core.classified_product_releases import _own_model_selector_launch, replay_official_selector_publisher
    from core.release_publisher_recovery import _announcement_title

    post = anchor.event_dossier_source.post
    name = finding.get("observed_name")
    if not post or not name or finding.get("novelty") not in {"new_release", "historical_release"}:
        return None
    issuer = finding.get("issuer_evidence") or replay_official_selector_publisher(finding, post).get("issuer_evidence") or {}
    excerpt = issuer.get("source_excerpt")
    if (issuer.get("relation") == "source_author"
            and issuer.get("source_locator") in {post.tweet_url, post.tweet_twitter_url}
            and excerpt and excerpt in (post.text or "")
            and (_announcement_title(excerpt, name) or _own_model_selector_launch(name, excerpt))):
        return post
    return None


def _publisher_launch_time(anchor, finding):
    """Rank an actual publisher announcement by its source time, independent of ingestion."""
    if finding.get("novelty") == "new_release" and (post := _publisher_launch_post(anchor, finding)):
        return post.created_at
    return None


def _original_launch_target(dossiers, launch_times, *, reviewed, consolidated, update_posts):
    if reviewed:
        return reviewed
    if consolidated and not update_posts:
        return consolidated
    if launch_times:
        return min(launch_times, key=lambda event: (launch_times[event], event.pk))
    return consolidated or dossiers[0]


def _same_post_second_launch(anchor, packet):
    """Another variant of this offering already has a launch dossier on the post."""
    from core.models import EventDossierClaim
    from core.product_release_dossiers import _read_pulse_packet

    post_id = anchor.event_dossier_source.post_id
    name = packet["finding"].get("observed_name")
    variant = packet["finding"].get("variant")
    if not post_id or not name:
        return False
    others = EventDossierClaim.objects.filter(
        event_dossier_source__post_id=post_id,
        scope_key__startswith="pulse-finding-v1:",
        claim_kind_reference__code__in=("release_report", "release_signal"),
    ).exclude(pk=anchor.pk).select_related("source_archive")
    for other in others:
        finding = _read_pulse_packet(other)["finding"]
        if finding.get("novelty") not in {None, "new_release", "historical_release"}:
            continue
        other_name = finding.get("observed_name") or ""
        if finding.get("variant") == variant and other_name == name:
            continue
        if other_name == name or (name and other_name and (name in other_name or other_name in name)):
            return True
    return False


def _link_existing_repo_product(anchor, packet):
    """Store the Product row that already has this finding's exact repository."""
    from core.event_dossiers import add_claim
    from core.models import Product

    repo = packet["finding"].get("candidate_repo_id")
    if not repo:
        return None
    products = list(Product.objects.filter(repo_id=repo)[:2])
    if len(products) != 1:
        return None
    product = products[0]
    source = anchor.event_dossier_source
    if source.claims.filter(reported_product_id=product.pk).exists():
        return product.pk
    add_claim(
        source.pk,
        claim_kind="release_context",
        scope_key="pulse-self-identity-v1:" + packet["finding"]["finding_key"],
        assertion_text="The saved finding keeps the exact repository Product",
        source_excerpt=anchor.source_excerpt,
        source_locator=anchor.source_locator,
        extraction_version="pulse-product-identity-v1",
        source_archive_id=anchor.source_archive_id,
        reported_product_id=product.pk,
    )
    return product.pk


def _stored_finding_novelty(dossier_id):
    from core.models import EventDossierClaim
    from core.product_release_dossiers import _read_pulse_packet

    anchor = EventDossierClaim.objects.filter(
        event_dossier_source__event_dossier_id=dossier_id,
        scope_key__startswith="pulse-finding-v1:",
        claim_kind_reference__code__in=("release_report", "release_signal"),
    ).select_related("source_archive").first()
    if anchor is None:
        return None
    return _read_pulse_packet(anchor)["finding"].get("novelty")


def _reconcile_unarchived_members(product, current, anchor, finding, *, candidate_limit, claim_limit, max_merges):
    """Handle single-post Product memberships saved without a finding archive."""
    from core.models import EventDossier, EventDossierClaim
    from core.product_release_pipeline import merge_dossiers

    members = EventDossierClaim.objects.filter(
        reported_product=product, scope_key__startswith="pulse-event-member-v1:",
        extraction_version="pulse-event-identity-v1", source_archive_id__isnull=True,
        event_dossier_source__event_dossier__merged_into__isnull=True,
    ).exclude(event_dossier_source__event_dossier=current)
    if not members.exists():
        return None
    others = list(EventDossier.objects.select_for_update().filter(
        pk__in=_release_event_candidate_ids(product), merged_into__isnull=True,
    ).exclude(pk=current.pk).order_by("pk")[:candidate_limit + 1])
    if len(others) >= candidate_limit:
        return {"status": "candidate_limit", "merged_ids": [], "more_remaining": True}
    marker_ids = set(members.values_list("event_dossier_source__event_dossier_id", flat=True))
    posts = {}
    for dossier in [current, *others]:
        # Reviewed, consolidated and archive-backed dossiers require the regular
        # source-by-source checks, including compatible version and variant proof.
        if dossier != current and dossier.pk not in marker_ids:
            return None
        if binding_review(dossier) or binding_reviews(dossier).exists():
            return None
        sources = list(dossier.sources.filter(post__isnull=False).select_related("post")[:2])
        if len(sources) != 1 or not sources[0].post.created_at:
            return None
        claims = EventDossierClaim.objects.filter(event_dossier_source__event_dossier=dossier)
        if claims.count() > claim_limit:
            return {"status": "candidate_limit", "merged_ids": [], "more_remaining": True}
        if claims.filter(reported_product__isnull=False).exclude(reported_product=product).exists():
            return None
        if dossier.intake_decisions.order_by("-recorded_at", "-pk").values_list("outcome", flat=True).first() in {
            "non_release", "scam", "superseded",
        }:
            return None
        posts[dossier.pk] = sources[0].post
    launches = [d for d in others if _stored_finding_novelty(d.pk) in {None, "new_release", "historical_release"}]
    if len(launches) > 1:
        return {"status": "conflict", "merged_ids": [], "more_remaining": False, "stop": "multiple_launch_dossiers"}
    if launches:
        target, = launches
        if len(others) != 1 or posts[target.pk].created_at >= posts[current.pk].created_at:
            return None
        pending = [current]
    else:
        if finding["novelty"] not in {"new_release", "historical_release"} or not _publisher_launch_post(anchor, finding):
            return None
        if any(_stored_finding_novelty(d.pk) != "availability_update" for d in others):
            return None
        target, pending = current, others
    merged = []
    for source in pending[:max_merges]:
        merge_dossiers(source.pk, target.pk, actor="pulse-later-report",
                       reason="Single-post release evidence for the same Product",
                       guard_unreviewed_post=posts[source.pk].pk, guard_target_review_id=None)
        merged.append(str(source.pk))
    return {"status": "merged", "dossier_id": str(target.pk), "merged_ids": merged,
            "more_remaining": len(merged) < len(pending)}


def _confirmed_original_launch(dossier, product):
    from core.models import EventDossierClaim
    from core.product_release_dossiers import _read_pulse_packet
    from core.release_chart_handoff import resolve_pulse_chart_release

    try:
        launch = resolve_pulse_chart_release(dossier.pk)
    except ValueError:
        return False
    if launch.review_id != dossier.current_review_id or launch.product_key != product.product_key:
        return False
    if launch.date is not None:
        return True
    # The review can accept the original publisher announcement while leaving
    # the launch date pending. Keep the dossier without dating that announcement.
    anchors = EventDossierClaim.objects.filter(
        event_dossier_source__event_dossier=dossier,
        review_decisions__review_id=launch.review_id,
        review_decisions__disposition="accepted",
        scope_key__startswith="pulse-finding-v1:",
        claim_kind_reference__code__in=("release_report", "release_signal"),
    ).select_related("event_dossier_source__post", "source_archive")
    return any(
        _publisher_launch_post(anchor, _read_pulse_packet(anchor)["finding"])
        for anchor in anchors
    )


def _consolidated_update_posts(anchor_findings, post_count):
    """Only source-backed updates covering every Post can move as a group."""
    if post_count < 2:
        return None
    post_ids = set()
    for anchor, finding in anchor_findings:
        post_id = anchor.event_dossier_source.post_id
        if not post_id or finding["novelty"] != "availability_update":
            return None
        post_ids.add(post_id)
    return frozenset(post_ids) if len(post_ids) == post_count else None


def _reconcile_product_release_events(*, claim_id, candidate_limit, claim_limit, max_merges, deadline, statement_ms, lock_ms):
    """Join compatible findings for one exact Product, keeping all source evidence."""
    from time import monotonic

    from django.db import connection
    from django.db.models import (
        Count,
        Exists,
        IntegerField,
        OuterRef,
        Q,
        Subquery,
        Value,
    )
    from django.db.models.functions import Coalesce, Concat, Substr

    from core.models import (
        EventDossier,
        EventDossierClaim,
        EventDossierIntakeDecision,
        EventDossierReviewClaim,
        EventDossierSource,
    )
    from core.product_release_dossiers import _read_pulse_packet
    from core.product_release_pipeline import canonical_dossier, merge_dossiers

    if any(type(value) is not int or value <= 0 for value in (candidate_limit, claim_limit, max_merges)):
        raise ValueError("Explicit positive reconciliation budgets required")
    # Match the existing graph mutation lock order before taking dossier locks.
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_xact_lock(64382061)")
        if not cursor.fetchone()[0]:
            return {"status": "busy", "merged_ids": [], "more_remaining": True}
    original = EventDossierClaim.objects.select_related(
        "source_archive", "claim_kind_reference", "event_dossier_source__event_dossier"
    ).get(pk=claim_id)
    if original.claim_kind_reference.code not in {"release_report", "release_signal"}:
        raise ValueError("Invalid saved finding anchor")
    packet = _read_pulse_packet(original)
    current = canonical_dossier(original.event_dossier_source.event_dossier_id)
    anchor = EventDossierClaim.objects.select_related("source_archive", "event_dossier_source").filter(
        event_dossier_source__event_dossier=current,
        event_dossier_source__post_id=original.event_dossier_source.post_id,
        event_dossier_source__collection_observation_id=original.event_dossier_source.collection_observation_id,
        scope_key=original.scope_key, source_archive_id=original.source_archive_id,
    ).first()
    if anchor is None:
        return {"status": "unresolved", "merged_ids": [], "more_remaining": False}
    if _same_post_second_launch(anchor, packet):
        _link_existing_repo_product(anchor, packet)
        return {
            "status": "conflict", "merged_ids": [], "more_remaining": False,
            "stop": "multiple_launch_dossiers",
        }
    product_id = _resolved_anchor_product(anchor, current)
    if product_id is None:
        return {"status": "unresolved", "merged_ids": [], "more_remaining": False}
    product = Product.objects.only("product_key").get(pk=product_id)
    unarchived = _reconcile_unarchived_members(
        product, current, anchor, packet["finding"], candidate_limit=candidate_limit,
        claim_limit=claim_limit, max_merges=max_merges,
    )
    if unarchived is not None:
        return unarchived
    wanted_hash = _event_identity_hash(product, packet["finding"])
    anchors = EventDossierClaim.objects.filter(
        event_dossier_source__event_dossier_id=OuterRef("pk"),
        scope_key__startswith="pulse-finding-v1:",
        claim_kind_reference__code__in=("release_report", "release_signal"),
    )
    marker_base = Concat(Value("pulse-event-member-v1:"),
                         Substr(OuterRef("scope_key"), len("pulse-finding-v1:") + 1), Value(":"))
    marker = EventDossierClaim.objects.filter(
        event_dossier_source_id=OuterRef("event_dossier_source_id"),
        source_archive_id=OuterRef("source_archive_id"),
        scope_key=Concat(marker_base, Value(wanted_hash)),
        extraction_version="pulse-event-identity-v1", reported_product_id=product_id,
    )
    other_marker = EventDossierClaim.objects.filter(
        event_dossier_source_id=OuterRef("event_dossier_source_id"),
        source_archive_id=OuterRef("source_archive_id"), scope_key__startswith=marker_base,
        extraction_version="pulse-event-identity-v1",
    ).exclude(scope_key=Concat(marker_base, Value(wanted_hash)))
    bad_anchors = anchors.annotate(qualified=Exists(marker), conflicting=Exists(other_marker)).filter(
        Q(qualified=False) | Q(conflicting=True)
    )
    bad_review = EventDossierReviewClaim.objects.filter(
        review_id=OuterRef("current_review_id"), claim__event_dossier_source__event_dossier_id=OuterRef("pk"),
        claim__scope_key__startswith="pulse-finding-v1:", disposition__in=("rejected", "uncertain"),
    )
    latest = EventDossierIntakeDecision.objects.filter(event_dossier_id=OuterRef("pk")).order_by(
        "-recorded_at", "-pk"
    ).values("outcome")[:1]
    source_count = EventDossierSource.objects.filter(
        event_dossier_id=OuterRef("pk"), post_id__isnull=False,
    ).order_by().values("event_dossier_id").annotate(total=Count("pk")).values("total")[:1]
    claim_count = EventDossierClaim.objects.filter(event_dossier_source__event_dossier_id=OuterRef("pk")).order_by().values(
        "event_dossier_source__event_dossier_id"
    ).annotate(total=Count("pk")).values("total")[:1]
    version = packet["finding"].get("version") or ""
    variant = packet["finding"].get("variant") or ""
    review_version = Q(current_review__product_release__version_label__iexact=version)
    review_variant = Q(current_review__product_release__variant__iexact=variant)
    if not version:
        review_version |= Q(current_review__product_release__version_label__isnull=True)
    if not variant:
        review_variant |= Q(current_review__product_release__variant__isnull=True)
    valid_review = (
        unbound_review_q()
        | (Q(current_review__review_state="confirmed", current_review__product_release__product_id=product.product_key)
           & review_version & review_variant
           & Q(bad_review=False))
    )
    candidates = EventDossier.objects.filter(
        pk__in=_release_event_candidate_ids(product, identity_hash=wanted_hash),
        merged_into__isnull=True,
    ).annotate(
        bad_anchors=Exists(bad_anchors), has_anchor=Exists(anchors), bad_review=Exists(bad_review),
        latest_outcome=Subquery(latest), source_count=Coalesce(Subquery(source_count), Value(0), output_field=IntegerField()),
        claim_count=Coalesce(Subquery(claim_count), Value(0), output_field=IntegerField()),
    ).filter(valid_review, bad_anchors=False).filter(Q(has_anchor=True) | binding_review_q()).filter(
        Q(latest_outcome__isnull=True) | ~Q(latest_outcome__in=("non_release", "scam", "superseded"))
    ).order_by("first_seen_at", "pk").distinct()
    # Evaluate the 5-subquery candidate set ONCE instead of 6-7 separate SQL round-trips.
    from django.db.models import BooleanField, ExpressionWrapper

    candidate_rows = list(
        candidates.annotate(
            _has_binding_review=ExpressionWrapper(binding_review_q(), output_field=BooleanField())
        ).values_list("pk", "source_count", "claim_count", "_has_binding_review")
    )
    by_pk = {pk: (src_cnt, clm_cnt, has_rev) for pk, src_cnt, clm_cnt, has_rev in candidate_rows}
    if current.pk not in by_pk:
        return {"status": "conflict", "merged_ids": [], "more_remaining": False}
    cur_src, cur_clm, cur_rev = by_pk[current.pk]
    if not cur_rev and cur_src <= 1 and cur_clm > claim_limit:
        return {"status": "candidate_limit", "merged_ids": [], "more_remaining": True}
    oversized_exists = any(
        (not has_rev) and src_cnt <= 1 and clm_cnt > claim_limit
        for _pk, src_cnt, clm_cnt, has_rev in candidate_rows
    )
    filtered_rows = [
        row for row in candidate_rows
        if row[1] > 1 or row[3] or row[2] <= claim_limit
    ]
    reviewed_ids = [pk for pk, _s, _c, has_rev in filtered_rows if has_rev][:2]
    if len(reviewed_ids) > 1:
        return {"status": "review_conflict", "merged_ids": [], "more_remaining": False}
    consolidated_ids = [pk for pk, src_cnt, _c, has_rev in filtered_rows if (not has_rev) and src_cnt > 1]
    # Deterministically keep the single canonical unreviewed consolidated dossier
    # (highest source_count, earliest first_seen_at, lowest PK) so duplicate clusters
    # merge instead of deadlocking forever on status='conflict' (U3).
    canonical_consolidated = consolidated_ids[:1]
    more_candidates = len(filtered_rows) > candidate_limit
    ids = [pk for pk, _s, _c, _r in filtered_rows[:candidate_limit]]
    required_ids = {current.pk, *reviewed_ids, *canonical_consolidated}
    if len(required_ids) > candidate_limit:
        return {"status": "candidate_limit", "merged_ids": [], "more_remaining": True}
    for required in required_ids:
        if required not in ids:
            replace = next((index for index in range(len(ids) - 1, -1, -1) if ids[index] not in required_ids), None)
            if replace is None:
                return {"status": "candidate_limit", "merged_ids": [], "more_remaining": True}
            ids[replace] = required
    dossiers = list(EventDossier.objects.select_for_update(of=("self",)).filter(pk__in=ids).select_related("current_review").order_by("pk"))
    # Re-verify eligibility and live counts AFTER acquiring row locks so concurrent
    # complete_review / attach_source / record_intake_decision writes under READ COMMITTED
    # cannot slip an incompatible reviewed or rejected dossier into the merge set.
    locked_candidates = candidates.filter(
        Q(source_count__gt=1) | binding_review_q() | Q(claim_count__lte=claim_limit),
        pk__in=ids,
    )
    counts = {
        pk: (post_count, claim_count)
        for pk, post_count, claim_count in locked_candidates.values_list("pk", "source_count", "claim_count")
    }
    eligible = []
    for dossier in dossiers:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("Release reconciliation time budget exceeded")
        remaining_ms = max(1, int(remaining * 1000))
        with connection.cursor() as cursor:
            cursor.execute("SELECT set_config('statement_timeout', %s, true), set_config('lock_timeout', %s, true)",
                           [f"{min(statement_ms or remaining_ms, remaining_ms)}ms", f"{min(lock_ms or remaining_ms, remaining_ms)}ms"])
        if dossier.pk not in counts:
            continue
        anchors = EventDossierClaim.objects.filter(
            event_dossier_source__event_dossier=dossier,
            scope_key__startswith="pulse-finding-v1:",
            claim_kind_reference__code__in=("release_report", "release_signal"),
        )
        first_anchor = anchors.select_related("event_dossier_source__post", "source_archive").first()
        if first_anchor or binding_review(dossier):
            eligible.append((dossier, first_anchor))
    reviewed = [(dossier, anchors) for dossier, anchors in eligible if binding_review(dossier)]
    if len(reviewed) > 1:
        return {"status": "review_conflict", "merged_ids": [], "more_remaining": False}
    if not any(dossier.pk == current.pk for dossier, _ in eligible):
        return {"status": "conflict", "merged_ids": [], "more_remaining": False}
    eligible.sort(key=lambda pair: (pair[0].first_seen_at, str(pair[0].pk)))
    if not eligible:
        return {"status": "unresolved", "merged_ids": [], "more_remaining": False}
    consolidated = [dossier for dossier, _ in eligible if not binding_review(dossier) and counts[dossier.pk][0] > 1]
    consolidated.sort(key=lambda d: (-counts[d.pk][0], d.first_seen_at, str(d.pk)))
    reviewed_target = reviewed[0][0] if reviewed else None
    consolidated_target = consolidated[0] if consolidated else None
    launch_times = {}
    update_posts = None
    if not reviewed_target:
        launch_times = {
            dossier: source_time
            for dossier, anchor in eligible
            if dossier != consolidated_target and anchor
            and (source_time := _publisher_launch_time(anchor, _read_pulse_packet(anchor)["finding"]))
        }
    if consolidated_target and (reviewed_target or launch_times):
        post_count, total_claims = counts[consolidated_target.pk]
        if total_claims > claim_limit:
            return {"status": "candidate_limit", "merged_ids": [], "more_remaining": True}
        anchors = EventDossierClaim.objects.filter(
            event_dossier_source__event_dossier=consolidated_target,
            scope_key__startswith="pulse-finding-v1:",
            claim_kind_reference__code__in=("release_report", "release_signal"),
        ).select_related("event_dossier_source", "source_archive")
        validated = []
        for update in anchors:
            saved = _read_pulse_packet(update)
            if _resolved_anchor_product(update, consolidated_target, packet=saved) != product.pk:
                break
            validated.append((update, saved["finding"]))
        else:
            update_posts = _consolidated_update_posts(validated, post_count)
    if reviewed_target and consolidated_target and (
        not update_posts or not _confirmed_original_launch(reviewed_target, product)
    ):
        return {"status": "conflict", "merged_ids": [], "more_remaining": False}
    target = _original_launch_target(
        [dossier for dossier, _ in eligible], launch_times, reviewed=reviewed_target,
        consolidated=consolidated_target, update_posts=update_posts,
    )
    merged_ids = []
    pending = []
    conflicts = False
    for source, source_anchor in eligible:
        if source.pk == target.pk:
            continue
        if source == consolidated_target and update_posts:
            pending.append((source, {"guard_consolidated_update_posts": update_posts}))
            continue
        post_id = source_anchor.event_dossier_source.post_id
        if post_id is None or source.sources.filter(post_id__isnull=False).exclude(post_id=post_id).exists():
            conflicts = True
            continue
        pending.append((source, {"guard_unreviewed_post": post_id}))
    # The ordinary P2 caller allows one merge per finding. Redirect the previously
    # consolidated event before draining any unrelated, compatible duplicates.
    pending.sort(key=lambda item: item[0] != consolidated_target)
    for source, guard in pending[:max_merges]:
        if EventDossierClaim.objects.filter(event_dossier_source__event_dossier=source).count() > claim_limit:
            return {"status": "candidate_limit", "merged_ids": merged_ids, "more_remaining": True,
                    "dossier_id": str(target.pk)}
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("Release reconciliation time budget exceeded")
        remaining_ms = max(1, int(remaining * 1000))
        with connection.cursor() as cursor:
            cursor.execute("SELECT set_config('statement_timeout', %s, true), set_config('lock_timeout', %s, true)",
                           [f"{min(statement_ms or remaining_ms, remaining_ms)}ms", f"{min(lock_ms or remaining_ms, remaining_ms)}ms"])
        try:
            merge_dossiers(source.pk, target.pk, actor="pulse-product-identity-v1",
                           reason="Same source-qualified Product and compatible version and variant",
                           guard_target_review_id=binding_review_id(target), **guard)
        except ValueError as error:
            if str(error) != "source dossier is not safe for automatic reconciliation":
                raise
            conflicts = True
            continue
        merged_ids.append(str(source.pk))
    return {"status": "candidate_limit" if oversized_exists else "merged" if merged_ids else "conflict" if conflicts else "matched",
            "dossier_id": str(target.pk), "merged_ids": merged_ids,
            "more_remaining": oversized_exists or len(pending) > max_merges or (more_candidates and bool(merged_ids))}


def _reconcile_missing_release_metadata(*, claim_id, candidate_limit, claim_limit, max_merges, deadline):
    """Merge the same named Product when a source omitted version metadata.

    Conflicting explicit values, multiple reviewed or consolidated dossiers, and
    over-budget candidate sets are left untouched. Exact archive-backed claims
    and the existing graph lock are required for every participating dossier.
    """
    from time import monotonic

    from core.event_dossiers import add_claim
    from core.models import (
        EventDossier,
        EventDossierClaim,
        EventDossierIntakeDecision,
        ProductReleaseDetail,
    )
    from core.product_release_dossiers import _read_pulse_packet
    from core.product_release_pipeline import canonical_dossier, merge_dossiers

    empty = {"status": "matched", "merged_ids": [], "more_remaining": False}
    original = EventDossierClaim.objects.select_related(
        "source_archive", "event_dossier_source__event_dossier"
    ).get(pk=claim_id)
    current = canonical_dossier(original.event_dossier_source.event_dossier_id)
    current_anchor = EventDossierClaim.objects.select_related("source_archive", "event_dossier_source").filter(
        event_dossier_source__event_dossier=current,
        event_dossier_source__post_id=original.event_dossier_source.post_id,
        scope_key=original.scope_key, source_archive_id=original.source_archive_id,
    ).first()
    if current_anchor is None:
        return empty
    packet = _read_pulse_packet(current_anchor)
    product_id = _resolved_anchor_product(current_anchor, current, packet=packet)
    if not product_id or not packet["finding"].get("observed_name"):
        return empty
    product = Product.objects.only("product_key").get(pk=product_id)
    target_name = packet["finding"]["observed_name"].casefold()
    ids = list(EventDossier.objects.filter(
        pk__in=_release_event_candidate_ids(product),
        merged_into__isnull=True,
    ).order_by("first_seen_at", "pk").values_list("pk", flat=True).distinct()[:candidate_limit + 1])
    if len(ids) > candidate_limit:
        return {"status": "candidate_limit", "merged_ids": [], "more_remaining": True}
    if current.pk not in ids:
        return empty
    dossiers = list(EventDossier.objects.select_for_update(of=("self",)).filter(pk__in=ids).order_by("first_seen_at", "pk"))
    eligible = []
    verified_memberships = {}
    had_identical_retry = False
    for dossier in dossiers:
        if monotonic() >= deadline:
            raise TimeoutError("Release reconciliation time budget exceeded")
        if dossier.merged_into_id:
            continue
        review_detail = None
        review = binding_review(dossier)
        if review:
            if review.review_state != "confirmed":
                continue
            review_detail = ProductReleaseDetail.objects.filter(review_id=review.pk,
                product_id=product.product_key, observed_name__iexact=packet["finding"]["observed_name"]).first()
            if review_detail is None:
                continue
        latest = EventDossierIntakeDecision.objects.filter(event_dossier=dossier).order_by("-recorded_at", "-pk").first()
        if latest and latest.outcome in {"non_release", "scam", "superseded"}:
            continue
        claims = list(EventDossierClaim.objects.filter(event_dossier_source__event_dossier=dossier)
                      .select_related("source_archive", "event_dossier_source", "claim_kind_reference")[:claim_limit + 1])
        if len(claims) > claim_limit:
            return empty
        anchors = [claim for claim in claims if claim.scope_key.startswith("pulse-finding-v1:")
                   and claim.claim_kind_reference.code in {"release_report", "release_signal"}]
        if not anchors and not review_detail:
            continue
        values = []
        if review_detail:
            values.append(tuple((value or "").casefold() for value in (review_detail.version_label, review_detail.variant)))
        qualified_packets = {}
        qualified_anchors = []
        memberships = {}
        launch_times = []
        repeated = False
        for anchor in sorted(anchors, key=lambda row: (row.recorded_at, row.pk), reverse=True):
            saved = _read_pulse_packet(anchor)
            finding = saved["finding"]
            identity = (anchor.event_dossier_source_id, anchor.scope_key, saved["content_fingerprint"],
                        saved["extraction_version"])
            if (not binding_review(dossier) and qualified_packets.get(identity) == finding
                    and not any(c.source_archive_id == anchor.source_archive_id and c.reported_product_id
                                for c in claims)):
                # The same unchanged answer was unresolved before its later exact
                # Product binding. Keep the archive and all historical decisions.
                repeated = True
                continue
            if (finding.get("novelty") == "unresolved"
                    or (finding.get("observed_name") or "").casefold() != target_name
                    or _resolved_anchor_product(anchor, dossier, packet=saved) != product_id):
                break
            membership_hash = _event_identity_hash(product, finding)
            expected = f"pulse-event-member-v1:{finding['finding_key']}:{membership_hash}"
            if not any(c.scope_key == expected and c.reported_product_id == product_id
                       and c.source_archive_id == anchor.source_archive_id
                       and c.event_dossier_source_id == anchor.event_dossier_source_id
                       and c.extraction_version == "pulse-event-identity-v1" for c in claims):
                break
            qualified_packets[identity] = finding
            qualified_anchors.append((anchor, finding))
            source = anchor.event_dossier_source
            memberships.setdefault((source.post_id, source.collection_observation_id, anchor.scope_key),
                                   (anchor, membership_hash))
            if launch_time := _publisher_launch_time(anchor, finding):
                launch_times.append(launch_time)
            values.append(tuple((finding.get(field) or "").casefold() for field in ("version", "variant")))
        else:
            sources = list(dossier.sources.filter(post_id__isnull=False)[:candidate_limit + 1])
            if len(sources) > candidate_limit:
                return empty
            update_posts = _consolidated_update_posts(qualified_anchors, len(sources))
            eligible.append((dossier, sources, values, min(launch_times, default=None), update_posts))
            verified_memberships[dossier.pk] = memberships
            had_identical_retry |= repeated
    if not any(item[0].pk == current.pk for item in eligible):
        return empty
    versions = [value for _, _, values, _, _ in eligible for value in values]
    if any(len({value[i] for value in versions if value[i]}) > 1 for i in (0, 1)):
        return empty
    if not had_identical_retry and not any(
        any(value[i] for value in versions) and any(not value[i] for value in versions) for i in (0, 1)
    ):
        return empty
    reviewed = [item for item in eligible if binding_review(item[0])]
    consolidated = [item for item in eligible if not binding_review(item[0]) and len(item[1]) > 1]
    if len(reviewed) > 1:
        return empty
    consolidated.sort(key=lambda item: (-len(item[1]), item[0].first_seen_at, str(item[0].pk)))
    reviewed_target = reviewed[0][0] if reviewed else None
    consolidated_target = consolidated[0][0] if consolidated else None
    consolidated_posts = consolidated[0][4] if consolidated else None
    if reviewed_target and consolidated_target and (
        not consolidated_posts or not _confirmed_original_launch(reviewed_target, product)
    ):
        return empty
    target = _original_launch_target(
        [item[0] for item in eligible], {dossier: launch_time for dossier, _, _, launch_time, _ in eligible if launch_time},
        reviewed=reviewed_target, consolidated=consolidated_target, update_posts=consolidated_posts,
    )
    target_memberships = verified_memberships[target.pk].copy()
    proof_anchor = next((anchor for anchor, _ in target_memberships.values()), None)
    merged = []
    # Redirect the update group first when the original just arrived. Otherwise
    # attach this report before draining older duplicates.
    for dossier, sources, _, _, update_posts in sorted(
        eligible, key=lambda item: (item[0] != consolidated_target, item[0].pk != current.pk),
    ):
        if dossier == target:
            continue
        if len(merged) >= max_merges:
            break
        if dossier == consolidated_target and update_posts:
            guard = {"guard_consolidated_update_posts": update_posts}
        elif len(sources) == 1 and sources[0].post_id:
            guard = {"guard_unreviewed_post": sources[0].post_id}
        else:
            continue
        try:
            merge_dossiers(dossier.pk, target.pk, actor="pulse-product-identity-v1",
                           reason="Same source-qualified Product with compatible missing version metadata",
                           guard_target_review_id=binding_review_id(target), **guard)
        except ValueError as error:
            if str(error) != "source dossier is not safe for automatic reconciliation":
                raise
            continue
        merged.append(str(dossier.pk))
        target_memberships.update(verified_memberships[dossier.pk])
    # The serving login can verify this exact combination using claim and
    # archive metadata. A later source or revision needs its own proof.
    if not binding_review(target) and proof_anchor and len({value for _, value in target_memberships.values()}) > 1:
        proof_scope = _event_compatibility_scope(product, [
            _event_membership_binding(anchor, value) for anchor, value in target_memberships.values()
        ])
        if not EventDossierClaim.objects.filter(
            event_dossier_source__event_dossier=target, scope_key=proof_scope,
            claim_kind_reference__code="release_context", extraction_version=_EVENT_COMPATIBILITY_REVISION,
            reported_product_id=product_id,
        ).exists():
            add_claim(
                proof_anchor.event_dossier_source_id, claim_kind="release_context", scope_key=proof_scope,
                assertion_text="Source-qualified Product memberships have compatible version and variant evidence",
                source_excerpt=proof_anchor.source_excerpt, source_locator=proof_anchor.source_locator,
                extraction_version=_EVENT_COMPATIBILITY_REVISION, source_archive_id=proof_anchor.source_archive_id,
                reported_product_id=product_id,
            )
    return {"status": "merged" if merged else "matched", "dossier_id": str(target.pk),
            "merged_ids": merged, "more_remaining": len(eligible) - 1 > len(merged)}


_PRIMARY_GITHUB_REPO_URL_RE = re.compile(
    r"https?://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)",
    re.IGNORECASE,
)


def _matching_primary_github_repo(post, wanted_key):
    """Return a unique GitHub repo slug in ``post`` whose repo name matches ``wanted_key``.

    Hugging Face repositories stay owned by the exact HF acquisition path (R8).
    """
    if post is None or not wanted_key:
        return None
    urls = [u.get("expanded_url", "") for u in ((post.entities or {}).get("urls") or []) if isinstance(u, dict)]
    matched = set()
    for blob in [post.text or "", *urls]:
        for m in _PRIMARY_GITHUB_REPO_URL_RE.finditer(blob):
            owner_slug, repo_slug = m.group(1), m.group(2)
            if owner_slug.lower() in {"topics", "orgs", "features", "marketplace", "sponsors"}:
                continue
            repo_key = re.sub(r"[^0-9a-z]+", "", repo_slug.lower())
            if repo_key and (repo_key == wanted_key or (len(repo_key) >= 4 and (repo_key in wanted_key or wanted_key in repo_key))):
                matched.add(f"{owner_slug}/{repo_slug}")
    return next(iter(matched)) if len(matched) == 1 else None


def _resolve_corroborated_or_repo_product(dossier, claim, finding):
    """Link or create a canonical Product when two independent origins corroborate a
    concrete offering name or the post cites its matching primary GitHub repository.

    Honors R8: if the source names a Hugging Face repository, leaves repository-backed
    identity binding to the exact HF acquisition path.
    """
    from django.db import connection

    from core.event_dossiers import add_claim
    from core.measurement_taxonomy import digest
    from core.models import ProductType
    from core.product_release_reviews import _is_sentence_like_name
    from core.smart_matcher import graded_names, is_bare_token, source_names_a_repository

    name = " ".join((finding.get("observed_name") or "").split())
    if not name or is_bare_token(name) or _is_sentence_like_name(name):
        return None
    if source_names_a_repository(claim, finding):
        return None
    owner_brand = finding.get("brand_id") or claim.reported_brand_id or None
    wanted_key = _norm_offering_key(name, brand_id=owner_brand)
    if not wanted_key:
        return None
    post = claim.event_dossier_source.post
    primary_repo = _matching_primary_github_repo(post, wanted_key)
    corroborated = (
        looks_like_product_name(name, {**finding, "brand_id": owner_brand})
        and graded_names(name, finding={**finding, "brand_id": owner_brand})[0].grade == "corroborated"
    )
    if not primary_repo and not corroborated:
        return None

    category = finding.get("category")
    category_row = ProductType.objects.filter(code=category).first() if category else None
    if not _acquire_product_create_lock(owner_brand, name):
        return None

    # Check for an existing compatible active Product via unified lookup before creating.
    from core.product_aliases import lookup_product_identifiers, normalize_name_alias
    from core.smart_matcher import same_company_brands

    hit_ids = sorted(
        {
            hit.product_id
            for hit in lookup_product_identifiers(
                name,
                min_trust="confirmed",
                brand_id=owner_brand,
                finding=finding,
                include_inactive=False,
            )
        }
    )
    existing = (
        list(
            Product.objects.select_for_update(of=("self",))
            .filter(pk__in=hit_ids)
            .exclude(disabled=True)
            .select_related("product_type")
            .order_by("pk")[:10]
        )
        if hit_ids
        else []
    )
    compatible = [
        p for p in existing
        if (not owner_brand or not p.brand_id or same_company_brands(p.brand_id, owner_brand))
        and release_category_supports_product(p, category, post_id=post.pk if post else None, name=name)
    ]
    if len(compatible) > 1:
        same_keys = {normalize_name_alias(p.display_name or "") for p in compatible}
        if len(same_keys) == 1:
            compatible.sort(
                key=lambda p: (
                    not bool((p.repo_id or "").strip()),
                    p.brand_id is None,
                    p.pk,
                )
            )
            compatible = [compatible[0]]
        else:
            return None
    if existing and not compatible:
        return None
    if len(compatible) == 1:
        product, created = compatible[0], False
        if owner_brand and not product.brand_id:
            product.brand_id = owner_brand
            product.save(update_fields=["brand"])
    else:
        product, created = find_or_create_product(
            defaults={
                "brand_id": owner_brand,
                "display_name": name,
                "product_type": category_row,
                "hf_type": "",
            },
            allow_new=True,
        )
    reason = (
        f"Source cites matching primary repository {primary_repo}"
        if primary_repo
        else "Multiple independent post authors corroborate this named offering"
    )
    identity_claim = add_claim(
        claim.event_dossier_source_id,
        claim_kind="release_context",
        scope_key="pulse-self-identity-v1:" + finding["finding_key"],
        assertion_text=reason,
        source_excerpt=claim.source_excerpt,
        source_locator=claim.source_locator,
        extraction_version="pulse-product-identity-v1",
        source_archive_id=claim.source_archive_id,
        reported_brand_id=product.brand_id or owner_brand,
        reported_product_id=product.pk,
    )
    return product, identity_claim, created


def _norm_offering_key(name, *, brand_id=None):
    """Canonical alphanumeric offering key for bounded same-name continuity reconciliation."""
    import unicodedata

    from core.smart_matcher import brand_label, is_bare_token

    raw = " ".join((name or "").split())
    if not raw or len(raw) > 64:
        return None
    if is_bare_token(raw):
        label = brand_label(brand_id) if brand_id else None
        if not label:
            return None
        raw = f"{label} {raw}"
    key = re.sub(r"[^0-9a-z\u3040-\u30ff\u4e00-\u9fff]+", "", unicodedata.normalize("NFKC", raw).lower())
    return key if len(key) >= 4 else None


def _reconcile_same_name_dossiers(*, claim_id, candidate_limit, max_merges, deadline):
    """Merge recent unmerged provisional dossiers naming the exact same offering.

    Closes the continuity gap when secondary reports arrive without a resolved Product
    or with spacing/hyphen variants ('HappyWan' vs 'Happy wan', 'Ling-3.2-flash' vs
    'Ling 3.2 Flash'). Strict guards keep distinct categories (e.g. NVIDIA STRATA model
    vs Niko1221/Strata software), conflicting brands/issuers, conflicting Products,
    conflicting versions/variants, same-post dossiers, and binding reviews separate.
    """
    from datetime import timedelta
    from time import monotonic

    from django.db import connection
    from django.db.models import Q

    from core.models import (
        EventDossier,
        EventDossierClaim,
        EventDossierIntakeDecision,
        ProductReleaseDetail,
    )
    from core.product_release_dossiers import _read_pulse_packet
    from core.product_release_pipeline import canonical_dossier, merge_dossiers
    from core.product_release_reviews import _is_sentence_like_name, ensure_post_product_edge

    empty = {"status": "unresolved", "merged_ids": [], "more_remaining": False}
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_xact_lock(64382061)")
        if not cursor.fetchone()[0]:
            return {"status": "busy", "merged_ids": [], "more_remaining": True}

    original = EventDossierClaim.objects.select_related(
        "source_archive", "event_dossier_source__event_dossier"
    ).get(pk=claim_id)
    current = canonical_dossier(original.event_dossier_source.event_dossier_id)
    if current.merged_into_id or binding_review(current):
        return empty
    current_anchor = EventDossierClaim.objects.select_related("source_archive", "event_dossier_source").filter(
        event_dossier_source__event_dossier=current,
        event_dossier_source__post_id=original.event_dossier_source.post_id,
        scope_key=original.scope_key, source_archive_id=original.source_archive_id,
    ).first()
    if current_anchor is None:
        return empty
    packet = _read_pulse_packet(current_anchor)
    finding = packet["finding"]
    cur_name = (finding.get("observed_name") or "").strip()
    if not cur_name or _is_sentence_like_name(cur_name) or not looks_like_product_name(cur_name, finding):
        return empty
    cur_brand = finding.get("brand_id") or current_anchor.reported_brand_id or None
    wanted_key = _norm_offering_key(cur_name, brand_id=cur_brand)
    if not wanted_key:
        return empty

    window_start = current.first_seen_at - timedelta(days=14)
    window_end = current.first_seen_at + timedelta(days=14)
    # Candidate pool: recent unmerged product_release dossiers sharing a leading token
    # via pulse-name-v1 or current provisional detail (prefix-bounded so 'HappyWan'
    # matches 'Happy wan' and 'M4' matches 'MiniMax M4').
    first_token = re.split(r"[\s\-/:]+", cur_name, maxsplit=1)[0]
    probe = first_token[:5] if len(first_token) >= 5 else first_token
    name_q = Q(sources__claims__scope_key__startswith="pulse-name-v1:", sources__claims__assertion_text__icontains=probe)
    detail_q = Q(current_review__product_release__observed_name__icontains=probe)
    cand_ids = list(
        EventDossier.objects.filter(
            event_kind_reference_id=current.event_kind_reference_id,
            merged_into__isnull=True,
            first_seen_at__range=(window_start, window_end),
        )
        .filter(name_q | detail_q)
        .order_by("first_seen_at", "pk")
        .values_list("pk", flat=True)
        .distinct()[:candidate_limit + 1]
    )
    if current.pk not in cand_ids:
        cand_ids.append(current.pk)
    if len(cand_ids) < 2:
        return empty

    def _dossier_profile(dossier):
        if dossier.merged_into_id or binding_review(dossier):
            return None
        latest = EventDossierIntakeDecision.objects.filter(event_dossier=dossier).order_by("-recorded_at", "-pk").first()
        if latest and latest.outcome in {"non_release", "scam", "superseded"}:
            return None
        anchors = list(
            EventDossierClaim.objects.filter(
                event_dossier_source__event_dossier=dossier,
                scope_key__startswith="pulse-finding-v1:",
                claim_kind_reference__code__in=("release_report", "release_signal"),
            ).select_related("source_archive", "event_dossier_source")[:20]
        )
        if not anchors:
            return None
        # Reject dossiers carrying conflicting pulse-event-member-v1: markers for the same finding
        # using 1 batch query per dossier instead of 1 query per anchor.
        fkeys = [anc.scope_key.split(":", 1)[1] for anc in anchors if anc.scope_key.startswith("pulse-finding-v1:")]
        if fkeys:
            member_by_fkey: dict[str, set[str]] = {}
            for sk in EventDossierClaim.objects.filter(
                event_dossier_source__event_dossier=dossier,
                scope_key__startswith="pulse-event-member-v1:",
                extraction_version="pulse-event-identity-v1",
            ).values_list("scope_key", flat=True):
                parts = sk.split(":", 2)
                if len(parts) >= 3:
                    member_by_fkey.setdefault(parts[1], set()).add(sk)
            if any(len(member_by_fkey.get(fk, ())) > 1 for fk in fkeys):
                return None
        # Batch-resolve pulse-self-identity-v1: product IDs for this dossier's anchors in 1 query.
        self_id_scopes = {"pulse-self-identity-v1:" + fk for fk in fkeys}
        self_id_map: dict[tuple, set[int]] = {}
        if self_id_scopes:
            for src_id, arch_id, sk, pid in EventDossierClaim.objects.filter(
                event_dossier_source_id__in={anc.event_dossier_source_id for anc in anchors},
                scope_key__in=self_id_scopes,
                extraction_version="pulse-product-identity-v1",
                reported_product__isnull=False,
            ).values_list("event_dossier_source_id", "source_archive_id", "scope_key", "reported_product_id"):
                self_id_map.setdefault((src_id, arch_id, sk), set()).add(pid)
        keys, categories, brands, products, versions, variants, posts = set(), set(), set(), set(), set(), set(), set()
        for anc in anchors:
            try:
                f = _read_pulse_packet(anc)["finding"]
            except ValueError:
                continue
            b = f.get("brand_id") or anc.reported_brand_id or None
            k = _norm_offering_key(f.get("observed_name"), brand_id=b)
            if not k:
                return None
            keys.add(k)
            if f.get("category"):
                categories.add(f["category"])
            if b:
                brands.add(b)
            if f.get("version"):
                versions.add(f["version"].casefold())
            if f.get("variant"):
                variants.add(f["variant"].casefold())
            if anc.event_dossier_source.post_id:
                posts.add(anc.event_dossier_source.post_id)
            id_scope = "pulse-self-identity-v1:" + anc.scope_key.removeprefix("pulse-finding-v1:")
            pids = self_id_map.get((anc.event_dossier_source_id, anc.source_archive_id, id_scope), set())
            if len(pids) == 1:
                products.add(next(iter(pids)))
        if dossier.current_review_id:
            det = ProductReleaseDetail.objects.filter(review_id=dossier.current_review_id).select_related("product").first()
            if det:
                if det.product_id:
                    products.add(det.product.pk)
                    if det.product.brand_id:
                        brands.add(det.product.brand_id)
        if keys != {wanted_key}:
            return None
        from core.smart_matcher import same_company_brands

        brand_list = list(brands)
        if len(brand_list) > 1 and not all(same_company_brands(brand_list[0], b) for b in brand_list[1:]):
            return None
        if len(products) > 1 or len(versions) > 1 or len(variants) > 1 or len(categories) > 1:
            return None
        return {
            "dossier": dossier,
            "product_id": next(iter(products), None),
            "brand_id": next(iter(brands), None),
            "category": next(iter(categories), None),
            "version": next(iter(versions), None),
            "variant": next(iter(variants), None),
            "posts": frozenset(posts),
            "anchors": anchors,
        }

    dossiers = list(
        EventDossier.objects.select_for_update(of=("self",))
        .filter(pk__in=cand_ids)
        .select_related("current_review")
        .order_by("first_seen_at", "pk")
    )
    profiles = []
    for d in dossiers:
        if monotonic() >= deadline:
            raise TimeoutError("Release reconciliation time budget exceeded")
        prof = _dossier_profile(d)
        if prof is not None:
            profiles.append(prof)
    cur_prof = next((p for p in profiles if p["dossier"].pk == current.pk), None)
    if cur_prof is None or len(profiles) < 2:
        return empty

    from core.smart_matcher import same_company_brands

    def _compatible(a, b):
        if a["posts"] & b["posts"]:
            return False
        # When BOTH dossiers already carry a resolved Product, product-level reconciliation
        # (_reconcile_product_release_events / _reconcile_missing_release_metadata) owns
        # merging and enforces full marker and version-bridge checks.
        if a["product_id"] and b["product_id"]:
            return False
        if a["category"] and b["category"] and a["category"] != b["category"]:
            return False
        if a["brand_id"] and b["brand_id"] and not same_company_brands(a["brand_id"], b["brand_id"]):
            return False
        if a["product_id"] and b["product_id"] and a["product_id"] != b["product_id"]:
            return False
        if a["version"] and b["version"] and a["version"] != b["version"]:
            return False
        if a["variant"] and b["variant"] and a["variant"] != b["variant"]:
            return False
        return True

    compatible = [p for p in profiles if p["dossier"].pk == current.pk or _compatible(cur_prof, p)]
    if len(compatible) < 2:
        return empty
    # Require pairwise compatibility among the selected group before merging.
    for i, pa in enumerate(compatible):
        for pb in compatible[i + 1:]:
            if not _compatible(pa, pb):
                return empty

    # Choose canonical target: Product-linked first, then brand-attributed, then earliest first_seen_at.
    compatible.sort(key=lambda p: (
        p["product_id"] is None,
        p["brand_id"] is None,
        p["dossier"].first_seen_at,
        p["dossier"].pk,
    ))
    target_prof = compatible[0]
    target = target_prof["dossier"]
    target_product = Product.objects.filter(pk=target_prof["product_id"]).first() if target_prof["product_id"] else None
    merged = []
    for prof in compatible[1:]:
        if len(merged) >= max_merges:
            break
        src = prof["dossier"]
        merge_dossiers(
            src.pk, target.pk,
            actor="pulse-product-identity-v1",
            reason="Same named product release report within bounded continuity window",
        )
        merged.append(str(src.pk))
        if target_product is not None:
            for anc in prof["anchors"]:
                post = anc.event_dossier_source.post
                if post is not None:
                    ensure_post_product_edge(
                        post=post, product=target_product,
                        finding=_read_pulse_packet(anc)["finding"], anchor=anc,
                    )
    return {
        "status": "merged" if merged else "matched",
        "dossier_id": str(target.pk),
        "merged_ids": merged,
        "more_remaining": len(compatible) - 1 > len(merged),
    }


def _family_subjects(keys, groups):
    """Reuse pinned model-kind evidence when a family has an untyped HF model."""
    from core.model_kind_qualification import qualify_model_kind

    keys = set(keys)
    products = list(Product.objects.filter(product_key__in=keys).select_related("product_type"))
    if len(products) != len(keys):
        return None
    snapshots = [group.rule_taxonomy_version.snapshot.get("products", {}) for group in groups]
    subjects = []
    for product in products:
        key = str(product.product_key)
        subject = {"kind": "product", "key": key}
        if product.product_type_id is None:
            qualification = next((snapshot.get(key, {}).get("model_kind_qualification")
                                  for snapshot in snapshots
                                  if snapshot.get(key, {}).get("model_kind_qualification")), None)
            qualification = qualification or qualify_model_kind(product)
            if not qualification:
                return None
            subject["model_kind_qualification"] = qualification
        subjects.append(subject)
    return sorted(subjects, key=lambda item: item["key"])


def _join_reported_successor_family(product, finding, claim):
    """Join an explicitly reported same-publisher successor to its predecessor's family."""
    import re
    from os.path import commonprefix

    from django.db import connection
    from django.db.models import F

    from core.measurement_taxonomy import configure_taxonomy
    from core.models import ProductGroupMembership

    relations = [item for item in finding.get("lineage_evidence", [])
                 if item.get("relationship_kind") == "new_version"]
    if len(relations) != 1 or not product.brand_id:
        return None
    from core.product_aliases import lookup_product_identifiers

    relation = relations[0]
    parent_ids = sorted(
        {
            hit.product_id
            for hit in lookup_product_identifiers(
                relation["parent_observed_name"],
                min_trust="confirmed",
                brand_id=product.brand_id,
                include_inactive=True,
            )
            if hit.brand_id == product.brand_id and hit.product_id != product.pk
        }
    )
    if len(parent_ids) != 1:
        return None
    parent = Product.objects.filter(pk=parent_ids[0]).first()
    if parent is None:
        return None
    if not product.product_type_id or not parent.product_type_id:
        return None
    if product.product_type.code not in {"model-llm", "model-other"} or parent.product_type.code not in {"model-llm", "model-other"}:
        return None
    # Serialize family graph writes before locking the participating Products.
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_xact_lock(64382064)")
        if not cursor.fetchone()[0]:
            raise ValueError("Family identity is busy; retry")
    list(Product.objects.select_for_update(of=("self",)).filter(pk__in=[product.pk, parent.pk]).order_by("pk"))

    def families(subject):
        return list(ProductGroupMembership.objects.filter(
            product=subject, group__group_kind="family", membership_status="included",
            taxonomy_version_id=F("group__rule_taxonomy_version_id"),
        ).select_related("group__rule_taxonomy_version")[:2])

    parent_memberships = families(parent)
    if not parent_memberships:
        _ensure_model_family(parent, {"observed_name": parent.display_name, "version": None, "variant": None}, claim)
        parent_memberships = families(parent)
    child_memberships = families(product)
    if len(parent_memberships) != 1 or len(child_memberships) > 1:
        return None
    parent_group = parent_memberships[0].group
    child_group = child_memberships[0].group if child_memberships else None
    if child_group and child_group.pk == parent_group.pk:
        return parent_group.pk
    groups = [parent_group] + ([child_group] if child_group else [])
    if any(group.rule_kind != "manual" for group in groups):
        return None

    def group_data(group):
        return group.rule_taxonomy_version.snapshot.get("groups", {}).get(group.group_key, {})

    def is_explicit(group):
        return group_data(group).get("evidence", {}).get("method") not in {
            "single_model_fallback", "same_line_new_version",
        }

    if child_group and is_explicit(parent_group) and is_explicit(child_group) and parent_group.name != child_group.name:
        return None
    target = child_group if child_group and is_explicit(child_group) and not is_explicit(parent_group) else parent_group
    retired = next((group for group in groups if group.pk != target.pk), None)
    memberships = list(ProductGroupMembership.objects.filter(
        group__in=groups, taxonomy_version_id=F("group__rule_taxonomy_version_id"),
    ).values_list("group_id", "product_id", "membership_status")[:1001])
    if len(memberships) > 1000:
        return None
    included = {str(key) for _, key, status in memberships if status == "included"}
    excluded = {str(key) for _, key, status in memberships if status == "excluded"}
    included.add(str(product.product_key))
    if included & excluded:
        return None
    name = target.name
    if not is_explicit(target):
        parent_name, child_name = parent.display_name or "", product.display_name or ""
        shared = commonprefix([parent_name, child_name])
        if (shared and shared[-1].isalnum() and len(shared) < min(len(parent_name), len(child_name))
                and parent_name[len(shared)].isalnum() and child_name[len(shared)].isalnum()):
            shared = re.sub(r"[\w]+$", "", shared)
        prefix = shared.rstrip(" ._-/")
        if prefix and len(prefix) < min(len(parent_name), len(child_name)):
            name = prefix
    relation_evidence = {"finding_claim_id": str(claim.pk), "parent_name": parent.display_name,
                         "child_name": product.display_name, "source_excerpt": relation["source_excerpt"]}
    if is_explicit(target):
        evidence = {**group_data(target).get("evidence", {}), "successor_evidence": relation_evidence}
    else:
        evidence = {"method": "same_line_new_version", **relation_evidence}
    target_spec = {**group_data(target), "key": target.group_key, "name": name, "group_kind": "family",
                   "include": sorted(included), "exclude": sorted(excluded), "evidence": evidence}
    specs = [target_spec]
    if retired:
        specs.append({**group_data(retired), "key": retired.group_key, "name": retired.name,
                      "group_kind": "family", "include": [], "exclude": [],
                      "evidence": {"method": "merged_into_family", "target_key": target.group_key,
                                   "finding_claim_id": str(claim.pk)}})
    subjects = _family_subjects(included | excluded, groups)
    if subjects is None:
        return None
    configure_taxonomy({"reviewed_by": "pulse-classification", "subjects": subjects, "groups": specs})
    return target.pk


def _apply_reported_family_name(product, family, claim):
    """Apply a source-confirmed name to a stable family or an existing named line."""
    from django.db import connection
    from django.db.models import F

    from core.measurement_taxonomy import configure_taxonomy
    from core.models import ProductGroup, ProductGroupMembership

    if not product.brand_id or not family.get("name"):
        return None
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_xact_lock(64382064)")
        if not cursor.fetchone()[0]:
            raise ValueError("Family identity is busy; retry")
    current = list(ProductGroupMembership.objects.filter(
        product=product, group__group_kind="family", membership_status="included",
        taxonomy_version_id=F("group__rule_taxonomy_version_id"),
    ).select_related("group__rule_taxonomy_version")[:2])
    if len(current) != 1:
        return None
    previous = current[0].group
    candidates = list(ProductGroup.objects.filter(
        group_kind="family", name__iexact=family["name"],
        productgroupmembership__product__brand_id=product.brand_id,
        productgroupmembership__membership_status="included",
        productgroupmembership__taxonomy_version_id=F("rule_taxonomy_version_id"),
    ).select_related("rule_taxonomy_version").distinct()[:101])
    if len(candidates) > 100:
        return None
    named = [group for group in candidates if group.pk != previous.pk and
             group.rule_taxonomy_version.snapshot.get("groups", {}).get(group.group_key, {})
             .get("evidence", {}).get("method") not in {"single_model_fallback", "same_line_new_version"}]
    previous_evidence = previous.rule_taxonomy_version.snapshot.get("groups", {}).get(previous.group_key, {}).get("evidence", {})
    if len(named) > 1 or (named and previous_evidence.get("method") not in {"single_model_fallback", "same_line_new_version"}):
        return None
    target = named[0] if named else previous
    groups = [previous] if target.pk == previous.pk else [previous, target]
    if any(group.rule_kind != "manual" for group in groups):
        return None
    list(ProductGroup.objects.select_for_update().filter(pk__in=[g.pk for g in groups]).order_by("pk"))

    def group_data(group):
        return group.rule_taxonomy_version.snapshot.get("groups", {}).get(group.group_key, {})

    prior = group_data(previous).get("evidence", {})
    if (prior.get("method") not in {"single_model_fallback", "same_line_new_version"}
            and previous.name.casefold() != family["name"].casefold()):
        return None
    rows = list(ProductGroupMembership.objects.filter(
        group__in=groups, taxonomy_version_id=F("group__rule_taxonomy_version_id"),
    ).values_list("product_id", "membership_status")[:1001])
    if len(rows) > 1000:
        return None
    included = {str(key) for key, status in rows if status == "included"}
    excluded = {str(key) for key, status in rows if status == "excluded"}
    if included & excluded:
        return None
    evidence = {"method": "publisher_named", "finding_claim_id": str(claim.pk),
                "source_excerpt": family["source_excerpt"], "source_locator": family["source_locator"]}
    data = group_data(target)
    if (target.pk == previous.pk and target.name == family["name"]
            and data.get("evidence", {}).get("method") == "publisher_named"):
        return target.pk
    specs = [{**data, "key": target.group_key, "name": family["name"], "group_kind": "family",
              "include": sorted(included), "exclude": sorted(excluded), "evidence": evidence}]
    if target.pk != previous.pk:
        specs.append({**group_data(previous), "key": previous.group_key, "name": previous.name,
                      "group_kind": "family", "include": [], "exclude": [],
                      "evidence": {"method": "merged_into_family", "target_key": target.group_key,
                                   "finding_claim_id": str(claim.pk)}})
    subjects = _family_subjects(included | excluded, groups)
    if subjects is None:
        return None
    configure_taxonomy({"reviewed_by": "pulse-classification", "subjects": subjects, "groups": specs})
    return target.pk
