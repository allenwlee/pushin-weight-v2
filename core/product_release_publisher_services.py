"""Recover one explicitly named service from an already authenticated publisher document and the service's public entry point."""

import re
from hashlib import sha256
from uuid import NAMESPACE_URL, uuid5

from django.db.models import Q

from core.event_dossiers import unbound_review_q
from core import models
from core.collection_capture import read_document
from core.github_metadata_client import API, NAME
from core.product_release_document_models import (
    VERSION as DOCUMENT_VERSION,
)
from core.product_release_document_models import (
    _root_site,
    verified_readme_text,
)
from core.product_release_github_readme import _ReadmeLinks
from core.product_release_service_home import _root_host, _ServicePage
from core.release_publisher_recovery import _fetch_publisher_html

_DOC_LABEL = re.compile(
    r"^(?:official\s+(?:docs?|documentation)|documentation|docs|官方(?:文档|文檔)|公式(?:ドキュメント|資料))\s*[:：]\s*$",
    re.IGNORECASE,
)


def reporting_citation(post, finding, links):
    """Return the author's one native documentation citation without treating its contents as observed."""
    if (
        not getattr(post, "pk", None)
        or not isinstance(post.text, str)
        or not isinstance(post.entities, dict)
        or len(links) != 1
    ):
        return None
    token, url = next(iter(links.items()))
    name = finding["observed_name"]
    if not isinstance(name, str) or not 3 <= len(name) <= 100 or len(name.split()) < 2:
        return None
    if not any(
        isinstance(row, dict)
        and row.get("url") == token
        and row.get("expanded_url") == url
        for row in post.entities.get("urls") or ()
    ):
        return None
    from core.classified_product_releases import _saved_locator

    anchored = any(
        isinstance(row, dict)
        and isinstance(excerpt := row.get("source_excerpt"), str)
        and row.get("source_locator") == _saved_locator(post)
        and excerpt in post.text
        and name.casefold() in excerpt.casefold()
        for row in finding.get("assertions") or ()
    )
    if not anchored:
        return None
    for line in post.text.splitlines():
        label, sep, rest = line.partition(token)
        if sep and not rest.strip() and _DOC_LABEL.fullmatch(label.strip()):
            return url, line.strip()
    return None


def readme_service_links(native, locator):
    match = re.fullmatch(
        rf"{re.escape(API)}/repos/({NAME}/{NAME})/contents/README\.md\?ref=({NAME})",
        locator,
    )
    text = verified_readme_text(native, *match.groups()) if match else None
    if not text:
        return set()
    page = _ReadmeLinks()
    page.feed(text)
    links = page.links + re.findall(r"\[([^]\n]+)\]\((https://[^\s()]+)\)", text)
    return {
        (name.strip(), url)
        for name, url in links
        if 3 <= len(name.strip()) <= 100 and _root_host(url)
    }


def _registered_home(proof, owner):
    """The saved certificate must still belong to this registered company and these specific native accounts."""
    from core.official_company_hf import ProfileLinks

    companies = list(
        models.BrandCompany.objects.filter(
            brand_id=proof.reported_brand_id
        ).values_list("company_id", flat=True)[:2]
    )
    if len(companies) != 1:
        return None
    hubs = list(
        models.CompanyAccount.objects.filter(
            company_id=companies[0], role_id="official", account__data_source_id="hf"
        )
        .exclude(ownership_confirmed=False)
        .values_list("account__external_identifier", flat=True)[:2]
    )
    if len(hubs) != 1 or not re.fullmatch(NAME, hubs[0] or ""):
        return None
    source = proof.event_dossier_source.claims.filter(
        extraction_version=DOCUMENT_VERSION, source_archive__isnull=False
    )
    prefix = (
        source.filter(
            scope_key__startswith="pulse-document-authority:",
            source_locator=proof.source_locator,
            source_archive_id=proof.source_archive_id,
        )
        .values_list("scope_key", flat=True)
        .first()
    )
    if not prefix:
        return None
    github_url = f"{API}/users/{owner}"
    profile_url = "https://huggingface.co/" + hubs[0]
    signed = {
        c.source_locator: c.source_archive
        for c in source.filter(
            scope_key=prefix, source_locator__in=(github_url, profile_url)
        ).select_related("source_archive")
    }
    if set(signed) != {github_url, profile_url}:
        return None
    github = read_document(signed[github_url])
    if (
        not isinstance(github, dict)
        or github.get("type") != "Organization"
        or github.get("login") != owner
        or github.get("url") != github_url
        or type(github.get("id")) is not int
        or github["id"] <= 0
    ):
        return None
    raw = bytes(signed[profile_url].body)
    if sha256(raw).hexdigest() != signed[profile_url].content_sha256:
        return None
    fields = ProfileLinks()
    try:
        fields.feed(raw.decode("utf-8"))
    except (UnicodeError, ValueError, AssertionError, RecursionError):
        return None
    github_home = _root_site(github.get("blog"))
    if f"https://github.com/{owner}".casefold() not in {
        value.rstrip("/").casefold() for value in fields.urls
    }:
        return None
    return (
        github_home
        if github_home and any(_root_site(link) == github_home for link in fields.urls)
        else None
    )


def authenticated_service_links(proof):
    if (
        not proof.reported_brand_id
        or proof.extraction_version != DOCUMENT_VERSION
        or not proof.scope_key.startswith("pulse-publisher-model-name:")
    ):
        return set()
    locator = proof.source_locator
    match = re.fullmatch(
        rf"{re.escape(API)}/repos/({NAME})/{NAME}/contents/README\.md\?ref={NAME}",
        locator or "",
    )
    if not match:
        return set()
    links = readme_service_links(read_document(proof.source_archive), locator)
    home = _registered_home(proof, match[1]) if links else None
    if not home:
        return set()
    return {
        (name, url)
        for name, url in links
        if _root_host(url) == home or _root_host(url).endswith("." + home)
    }


def select_publisher_service(post, finding, links):
    if not reporting_citation(post, finding, links):
        return None
    name = finding["observed_name"]
    labels = [
        (brand, label)
        for brand, label in models.PostBrand.objects.filter(
            post=post, brand__is_sentinel=False
        ).values_list("brand_id", "brand__display_name")
        if label and name.casefold().startswith(label.casefold() + " ")
    ]
    if len(labels) != 1:
        return None
    proofs = list(
        models.EventDossierClaim.objects.filter(
            reported_brand_id=labels[0][0],
            source_archive__isnull=False,
            extraction_version=DOCUMENT_VERSION,
            scope_key__startswith="pulse-publisher-model-name:",
            event_dossier_source__event_dossier__merged_into__isnull=True,
        )
        .select_related("source_archive", "event_dossier_source")
        .order_by("-recorded_at", "pk")[:9]
    )
    if len(proofs) > 8:
        return None
    matches = {}
    for proof in proofs:
        for label, url in authenticated_service_links(proof):
            if name.casefold() == label.casefold():
                matches.setdefault(url.rstrip("/") + "/", proof)
    if len(matches) == 1:
        url, proof = next(iter(matches.items()))
        return "publisher_service", url, str(proof.pk)
    return None


def verified_publisher_service(selected, name, budget):
    from core.product_release_project_evidence import VerifiedProject

    _, url, proof_id = selected
    proof = (
        models.EventDossierClaim.objects.select_related("source_archive")
        .filter(pk=proof_id, source_archive__isnull=False)
        .first()
    )
    if not proof:
        return None
    response = _fetch_publisher_html(url, budget, 1)
    if (
        not response
        or _root_host(response[1]) != _root_host(url)
        or response[2].partition(";")[0].strip().lower() != "text/html"
    ):
        return None
    page = _ServicePage()
    try:
        page.feed(response[0].decode("utf-8-sig"))
        page.close()
    except (UnicodeError, ValueError, AssertionError, RecursionError):
        return None
    for key in ("canonical", "og:url"):
        if len(page.fields.get(key, ())) != 1 or _root_host(
            next(iter(page.fields[key]))
        ) != _root_host(url):
            return None
    if (
        page.fields.get("og:site_name") != {name}
        or len(page.fields.get("og:description", ())) != 1
    ):
        return None
    websites = [
        q
        for q in page.documents
        if isinstance(q, dict)
        and q.get("@type") in {"WebSite", "WebApplication", "SoftwareApplication"}
    ]
    if (
        len(websites) != 1
        or websites[0].get("name") != name
        or _root_host(websites[0].get("url")) != _root_host(url)
    ):
        return None
    description = next(iter(page.fields["og:description"]))
    if (
        not isinstance(description, str)
        or not 1 <= len(description) <= 1200
        or name.casefold() not in description.casefold()
    ):
        return None
    return VerifiedProject(
        uuid5(NAMESPACE_URL, url),
        name,
        url,
        description,
        response[0],
        "text/html",
        repository_evidence=(
            proof.source_locator,
            bytes(proof.source_archive.body),
            name,
        ),
        certified_brand_id=proof.reported_brand_id,
    )


def register_reported_citation(identity, anchor, selected, post, finding):
    from core.event_dossiers import add_claim
    from core.product_release_findings import source_reference_links

    citation = reporting_citation(
        post, finding, source_reference_links(post.text, post.entities)
    )
    if not citation:
        return False
    locator, excerpt = citation
    scope = "service-reported-document:" + str(anchor.pk)
    claims = anchor.event_dossier_source.claims
    if claims.filter(scope_key=scope).exists():
        return False
    add_claim(
        anchor.event_dossier_source_id,
        claim_kind="release_context",
        scope_key=scope,
        assertion_text="Reporting source cites documentation at " + locator,
        source_excerpt=excerpt,
        source_locator=post.tweet_url or post.tweet_twitter_url,
        extraction_version="pulse-publisher-linked-service-v1",
        source_archive_id=anchor.source_archive_id,
        reported_brand_id=identity.reported_brand_id,
        reported_product_id=identity.reported_product_id,
    )
    return True


def wake_previously_reported_services(proof):
    """A later verified document may identify an offered service already reported in the feed."""
    from core.classified_product_releases import read_publication_findings
    from core.product_release_acquisition import dispatch_due_recovery
    from core.product_release_findings import source_reference_links

    brand = proof.reported_brand.display_name if proof.reported_brand_id else None
    if not brand:
        return
    names = {
        label
        for label, _ in authenticated_service_links(proof)
        if label.casefold().startswith(brand.casefold() + " ")
    }
    if not names or len(names) > 12:
        return
    claims = (
        models.EventDossierClaim.objects.filter(
            Q(scope_key__startswith="pulse-finding-v1:")
            | Q(scope_key__startswith="pulse-name-v1:"),
            assertion_text__in=names,
            extraction_version__startswith="pulse-classified-findings-v1:",
            event_dossier_source__post__isnull=False,
            event_dossier_source__event_dossier__merged_into__isnull=True,
        ).filter(unbound_review_q("event_dossier_source__event_dossier__current_review"))
        .exclude(event_dossier_source_id=proof.event_dossier_source_id)
        .select_related("event_dossier_source__post")
        .order_by("-recorded_at", "pk")[:25]
    )
    dossiers = set()
    for claim in claims:
        post = claim.event_dossier_source.post
        claim_key = claim.scope_key.split(":", 1)[1]
        for row in read_publication_findings(post.pk) or ():
            finding = row["finding"]
            if (
                finding.get("finding_key") != claim_key
                or finding.get("category") != "other"
            ):
                continue
            links = source_reference_links(post.text, post.entities)
            if select_publisher_service(post, finding, links):
                dossiers.add(str(claim.event_dossier_source.event_dossier_id))
    if dossiers:
        dispatch_due_recovery(dossier_ids=sorted(dossiers))
