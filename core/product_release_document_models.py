"""Verify a model declared by the publisher of an independently cited project document."""

import base64
import hashlib
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx
from django.db import transaction
from django.db.models import Q

from core.event_dossiers import binding_review, unbound_review_q
from core import models
from core.collection_budgets import PlanningDeadline
from core.github_metadata_client import API, NAME, GitHubMetadataClient, SourceError
from core.measurement_taxonomy import digest
from core.product_identity_locks import hf_offering_key
from core.product_release_findings import MODEL_CATEGORIES

VERSION = "pulse-publisher-document-model-v1"
PENDING_WEIGHTS = "pulse-document-future-weights:"


@dataclass(frozen=True)
class Declaration:
    name: str
    quote: str
    websites: frozenset[str]
    future_weights: str | None
    document_caption: str | None


def _name_scope(name):
    return "pulse-publisher-model-name:" + digest(hf_offering_key(name))


def _root_site(url):
    from core.product_release_publisher_articles import _WEB_PLATFORMS
    from core.release_publisher_recovery import _host

    host = _host(url)
    if not host or host in _WEB_PLATFORMS:
        return None
    parsed = urlsplit(url)
    return (
        host
        if parsed.path in {"", "/"} and not parsed.query and not parsed.fragment
        else None
    )


def verified_readme_text(native, repo, branch):
    """Read only the linked default-branch README with a validated Git blob identity."""
    url = f"{API}/repos/{repo}/contents/README.md?ref={branch}"
    if (
        not isinstance(native, dict)
        or native.get("type") != "file"
        or native.get("encoding") != "base64"
        or native.get("name") != "README.md"
        or native.get("path") != "README.md"
        or native.get("url") != url
        or native.get("html_url")
        != f"https://github.com/{repo}/blob/{branch}/README.md"
        or type(native.get("size")) is not int
        or not 0 < native["size"] <= 256 * 1024
    ):
        return None
    try:
        body = base64.b64decode("".join(native["content"].split()), validate=True)
        text = body.decode()
    except (ValueError, TypeError, AttributeError, KeyError):
        return None
    sha = hashlib.sha1(
        f"blob {len(body)}\0".encode() + body, usedforsecurity=False
    ).hexdigest()
    if (
        len(body) != native["size"]
        or native.get("sha") != sha
        or native.get("git_url") != f"{API}/repos/{repo}/git/blobs/{sha}"
    ):
        return None
    return re.sub(
        r"<!--.*?-->|[~]{3}.*?[~]{3}|[\x60]{3}.*?[\x60]{3}", "", text, flags=re.DOTALL
    )


def _declaration(native, repo, branch, document_path):
    """Check the project title, its model declaration and link to this PDF."""
    from core.product_release_github_readme import _ReadmeLinks

    text = verified_readme_text(native, repo, branch)
    if text is None:
        return None
    headings = re.findall(
        r"(?im)^#\s+([^\n<>]{1,100})\s*$|<h1\b[^>]*>([^<\n]{1,100})</h1>", text
    )
    names = {one.strip() or two.strip() for one, two in headings}
    if len(names) != 1:
        return None
    name = names.pop()
    if hf_offering_key(name) != hf_offering_key(repo.split("/")[1]):
        return None
    title = r"[\s_-]+".join(map(re.escape, re.split(r"[\s_-]+", name)))
    label = re.search(rf"(?im)^##\s+Introducing\s+({title})[.!]?\s*$", text)
    if label:
        name = label[1]
    links = _ReadmeLinks()
    links.feed(text)
    references = links.links + re.findall(r"\[([^\]\n]{1,160})\]\(([^)\s]+)\)", text)
    targets = {
        document_path,
        "./" + document_path,
        f"https://github.com/{repo}/blob/{branch}/{document_path}",
    }
    captions = {
        caption
        for caption, href in references
        if href in targets
        and re.search(title, caption, re.IGNORECASE)
        and re.search(r"\b(?:report|paper)\b", caption, re.IGNORECASE)
    }
    if not captions:
        return None
    direct_titles = {
        caption
        for caption in captions
        if caption in text
        and re.fullmatch(
            rf"{title}\s+(?:technical\s+|research\s+|model\s+)?(?:report|paper)(?:\s*\(PDF\))?",
            caption,
            re.IGNORECASE,
        )
    }
    model = re.search(
        rf"(?im)^(?:we\s+(?:present|introduce|release)|introducing)\s+{title}\s*,"
        rf"\s+(?:an?|our|the)\s+[^.;!?\n]{{0,200}}?\bmodel\b",
        text,
    )
    if not model or re.search(
        r"\b(?:benchmark|wrapper|demo|paper|dataset|plugin|tutorial|evaluation|implementation)\b",
        model[0],
        re.IGNORECASE,
    ):
        return None
    sites = frozenset(
        site
        for caption, href in references
        if re.search(r"\b(?:website|homepage|official site)\b", caption, re.IGNORECASE)
        and (site := _root_site(href))
    )
    pending = re.search(
        r"(?im)^we\s+will\s+release\s+(?:the\s+|our\s+)?(?:model\s+)?weights\b[^.!?\n]{0,75}[.!]?",
        text,
    )
    return Declaration(
        name,
        model[0],
        sites,
        pending[0] if pending else None,
        next(iter(direct_titles)) if len(direct_titles) == 1 else None,
    )


def _title_prefixes(value):
    words = hf_offering_key(value).split("-")
    return [" ".join(words[:count]) for count in range(1, min(len(words), 4))]


def _catalog_publisher(repo_name):
    from core.smart_identifier import brand_label_candidates

    # The title supplies candidate names only. The registered company account and
    # the independently checked project and site establish the actual ownership.
    brands = {
        b.pk: b
        for prefix in _title_prefixes(repo_name)
        for b in brand_label_candidates(prefix)[:2]
    }
    if len(brands) != 1:
        return None
    brand = next(iter(brands.values()))
    companies = list(
        models.BrandCompany.objects.filter(brand=brand).values_list(
            "company_id", flat=True
        )[:2]
    )
    if len(companies) != 1:
        return None
    rows = list(
        models.CompanyAccount.objects.filter(
            role_id="official",
            company_id=companies[0],
            account__data_source_id="hf",
            account__brands__brand=brand,
            account__brands__role_id="official",
        )
        .exclude(ownership_confirmed=False)
        .select_related("account")[:2]
    )
    if (
        len(rows) != 1
        or models.CompanyAccount.objects.filter(account=rows[0].account)
        .exclude(company_id=companies[0], role_id="official")
        .exists()
    ):
        return None
    return brand, rows[0]


def _publisher_agrees(profile, owner, github, sites):
    from core.official_company_hf import ProfileLinks

    if (
        not isinstance(github, dict)
        or github.get("id") != owner["id"]
        or github.get("login") != owner["login"]
        or github.get("type") != "Organization"
        or github.get("html_url") != owner["html_url"]
    ):
        return False
    fields = ProfileLinks()
    fields.feed(profile.decode("utf-8", errors="replace"))
    websites = {value for url in fields.urls if (value := _root_site(url))}
    links = {url.rstrip("/").casefold() for url in fields.urls}
    # The verified publisher must link out to this exact GitHub organization.
    # An unrelated repository can freely link back to the publisher's site.
    return (
        owner["html_url"].casefold() in links
        and _root_site(github.get("blog")) in websites & sites
    )


def _source_matches(post, finding, proof):
    if finding.get("brand_id") not in {None, proof.reported_brand_id} or finding.get(
        "brand_candidate_id"
    ):
        return False
    canonical, observed = (
        hf_offering_key(proof.assertion_text),
        hf_offering_key(finding["observed_name"]),
    )
    name_pattern = r"[\s_-]+".join(re.escape(part) for part in canonical.split("-"))
    passage = post.text or ""
    qualifiers = r"preview|mini|lite|pro|max|ultra|instruct|thinking|base|[\d.]+[bm]"
    qualified = re.compile(
        rf"(?<![A-Za-z0-9_-]){name_pattern}(?![A-Za-z0-9_-]|\s+(?:{qualifiers})\b)",
        re.IGNORECASE,
    )
    if not qualified.search(passage):
        return False
    if canonical == observed:
        return True
    if canonical != hf_offering_key(proof.reported_brand.display_name) + "-" + observed:
        return False
    # A bare suffix can refer to another offering. All occurrences in the primary
    # report must belong to the fully qualified spelling, independently of its quote.
    return not re.search(
        rf"(?<![A-Za-z0-9_-]){re.escape(observed)}(?![A-Za-z0-9_-])",
        qualified.sub("", passage),
        re.IGNORECASE,
    )


def saved_document_model(post, finding):
    if (
        not post
        or post.is_retweet
        or finding.get("category") not in MODEL_CATEGORIES
        or not finding.get("observed_name")
        or finding.get("novelty")
        not in {"new_release", "historical_release", "availability_update"}
    ):
        return None
    observed = finding["observed_name"]
    patterns = {observed}
    for prefix in re.findall(
        rf"(?i)([a-z][a-z0-9._-]{{1,50}})[ -]+{re.escape(observed)}(?![A-Za-z0-9_-])",
        post.text or "",
    )[:6]:
        patterns.add(prefix + " " + observed)
    from core.smart_identifier import brand_label_candidates

    # The publisher was nominated from the title's literal prefix when this
    # evidence was recorded. Restrict the read to those indexed Brand FKs.
    prefixes = {prefix for value in patterns for prefix in _title_prefixes(value)}
    if not prefixes:
        return None
    owners = models.Brand.objects.none()
    for prefix in prefixes:
        owners |= brand_label_candidates(prefix)
    proofs = list(
        models.EventDossierClaim.objects.filter(
            extraction_version=VERSION,
            scope_key__in=[_name_scope(value) for value in patterns],
            reported_brand_id__in=owners.values("pk"),
            source_archive__isnull=False,
        )
        .select_related("reported_brand")
        .order_by("scope_key", "reported_brand_id", "-recorded_at", "pk")
        .distinct("scope_key", "reported_brand_id")[: len(patterns) + 1]
    )
    matches = [p for p in proofs if _source_matches(post, finding, p)]
    if (
        len(proofs) > len(patterns)
        or len(
            {(hf_offering_key(p.assertion_text), p.reported_brand_id) for p in matches}
        )
        != 1
    ):
        return None
    return matches[0]


def _record_documented_model(anchor, finding, document, proof, declaration):
    from core.event_dossiers import add_claim
    from core.product_vocabulary import relationship_type_id

    if (
        not declaration
        or not declaration.document_caption
        or declaration.name != proof.assertion_text
        or document.reported_product.brand_id != proof.reported_brand_id
    ):
        return False
    scope = f"pulse-relationship-v1:{finding['finding_key']}:{digest(['documents', str(proof.pk), str(document.pk)])}"
    if anchor.event_dossier_source.claims.filter(
        scope_key=scope, source_archive_id=proof.source_archive_id
    ).exists():
        return False
    add_claim(
        anchor.event_dossier_source_id,
        claim_kind="release_context",
        scope_key=scope,
        assertion_text=declaration.document_caption,
        source_excerpt=declaration.document_caption,
        source_locator=proof.source_locator,
        source_archive_id=proof.source_archive_id,
        extraction_version=VERSION,
        reported_product_id=document.reported_product_id,
        reported_brand_id=proof.reported_brand_id,
        reported_relationship_type_id=relationship_type_id("documents"),
        related_offering_name=declaration.name,
    )
    return True


def recover_document_model(anchor, finding, budget):
    """Acquire primary evidence for a model only through its already verified cited document."""
    from core.classified_product_releases import read_publication_findings
    from core.collection_capture import archive_document, read_document
    from core.event_dossiers import add_claim
    from core.product_release_detection_queue import enqueue_saved_post
    from core.product_release_project_evidence import (
        _scope,
        _source_artifact,
        saved_project_identity,
    )
    from core.release_provider_identity import bind_release_publisher
    from core.release_publisher_recovery import _fetch_publisher_html

    post = anchor.event_dossier_source.post
    selected = (
        _source_artifact(post, finding)
        if post and getattr(budget, "client", None)
        else None
    )
    if not selected or selected[0] != "document":
        return False
    _, repository, file = selected
    slug = repository.split("/")[1]
    catalog = _catalog_publisher(slug)
    document = saved_project_identity(anchor, finding)
    if not catalog or not document:
        return False
    brand, publisher = catalog
    claims = anchor.event_dossier_source.claims
    prior = (
        claims.filter(extraction_version=VERSION, scope_key=_name_scope(slug))
        .select_related("source_archive")
        .first()
    )
    if prior:
        # Older complete captures can supply the newly typed relationship without another request.
        branch, _, path = file.partition("/")
        declaration = _declaration(
            read_document(prior.source_archive), repository, branch, path
        )
        with transaction.atomic():
            dossier = models.EventDossier.objects.select_for_update().get(
                pk=anchor.event_dossier_source.event_dossier_id
            )
            if (
                dossier.merged_into_id
                or binding_review(dossier)
                or not any(
                    row["anchor_claim_id"] == str(anchor.pk)
                    for row in read_publication_findings(post.pk) or ()
                )
            ):
                return False
            return _record_documented_model(
                anchor, finding, document, prior, declaration
            )
    container = claims.filter(
        scope_key="project-container:" + _scope(anchor), source_archive__isnull=False
    ).first()
    if not container:
        return False
    repo = read_document(container.source_archive)
    owner = repo.get("owner")
    if (
        repo.get("private") is not False
        or repo.get("fork") is not False
        or not isinstance(owner, dict)
        or owner.get("type") != "Organization"
        or type(owner.get("id")) is not int
        or owner["id"] < 1
        or owner.get("login") != repository.split("/")[0]
        or owner.get("html_url") != "https://github.com/" + owner["login"]
        or owner.get("url") != API + "/users/" + owner["login"]
    ):
        return False
    branch, _, path = file.partition("/")
    prefix = "pulse-document-authority:" + str(document.source_archive_id)
    api = GitHubMetadataClient(budget)
    readme_url = api.repo_url(repository) + "/contents/README.md?ref=" + branch
    namespace = publisher.account.external_identifier
    if not isinstance(namespace, str) or not re.fullmatch(NAME, namespace):
        return False
    profile_url = "https://huggingface.co/" + namespace
    changed = False

    def capture(url, mime):
        nonlocal changed
        saved = (
            claims.filter(
                extraction_version=VERSION, scope_key=prefix, source_locator=url
            )
            .select_related("source_archive")
            .first()
        )
        if saved:
            return saved.source_archive
        if not budget.remaining:
            return None
        try:
            if mime == "text/html":
                response = _fetch_publisher_html(url, budget, 1, max_bytes=2_000_000)
                if (
                    not response
                    or response[1] != url
                    or response[2].partition(";")[0].lower() != mime
                ):
                    return None
                body = response[0]
            else:
                result = api.get(url, retain_body=True, read_pagination=False)
                if (
                    result.status != 200
                    or not result.body
                    or not isinstance(result.payload, dict)
                ):
                    return None
                body = result.body
        except PlanningDeadline:
            raise
        except (SourceError, httpx.HTTPError, TimeoutError):
            # One failed fetch ends this strategy only; sibling strategies and the
            # progress already recorded on the dossier still count.
            return None
        with transaction.atomic():
            dossier = models.EventDossier.objects.select_for_update().get(
                pk=anchor.event_dossier_source.event_dossier_id
            )
            if dossier.merged_into_id or binding_review(dossier):
                return None
            archive = archive_document(
                body,
                encoding="decoded-body-v1",
                media_type=mime,
                capture_kind="release_document",
            )
            add_claim(
                anchor.event_dossier_source_id,
                claim_kind="release_context",
                scope_key=prefix,
                assertion_text="Source document for publisher and project verification",
                source_excerpt=url,
                source_locator=url,
                source_archive_id=archive.pk,
                extraction_version=VERSION,
            )
        changed = True
        return archive

    readme = capture(readme_url, "application/json")
    declaration = (
        _declaration(read_document(readme), repository, branch, path)
        if readme
        else None
    )
    if not declaration or not declaration.websites:
        return changed
    profile = capture(profile_url, "text/html")
    github = capture(owner["url"], "application/json") if profile else None
    if not github or not _publisher_agrees(
        bytes(profile.body), owner, read_document(github), declaration.websites
    ):
        return changed
    with transaction.atomic():
        dossier = models.EventDossier.objects.select_for_update().get(
            pk=anchor.event_dossier_source.event_dossier_id
        )
        if (
            binding_review(dossier)
            or dossier.merged_into_id
            or _catalog_publisher(slug) != catalog
            or not any(
                r["anchor_claim_id"] == str(anchor.pk)
                for r in read_publication_findings(post.pk) or ()
            )
        ):
            return changed
        product = models.Product.objects.select_for_update().get(
            pk=document.reported_product_id
        )
        if product.brand_id not in {None, brand.pk}:
            return changed
        account = bind_release_publisher(
            brand.pk, "github", str(owner["id"]), owner["login"], profile_url
        )
        if not account or product.publisher_account_id not in {None, account.pk}:
            return changed
        product.brand = brand
        product.publisher_account = account
        product.save(update_fields=["brand", "publisher_account"])
        common = {
            "claim_kind": "release_context",
            "extraction_version": VERSION,
            "source_locator": readme_url,
            "reported_brand_id": brand.pk,
            "source_archive_id": readme.pk,
        }
        proof = add_claim(
            anchor.event_dossier_source_id,
            scope_key=_name_scope(declaration.name),
            assertion_text=declaration.name,
            source_excerpt=declaration.quote,
            **common,
        )
        document.reported_product = product
        _record_documented_model(anchor, finding, document, proof, declaration)
        if declaration.future_weights:
            add_claim(
                anchor.event_dossier_source_id,
                scope_key=PENDING_WEIGHTS + str(proof.pk),
                assertion_text=declaration.future_weights,
                source_excerpt=declaration.future_weights,
                **common,
            )
        # Already processed model reports can now be resolved by their normal outbox.
        # Later reports read the same source evidence on their first identity pass.
        from core.product_identity_locks import hf_offering_name_pattern

        suffix = hf_offering_key(declaration.name).removeprefix(
            hf_offering_key(brand.display_name) + "-"
        )
        spellings = [
            hf_offering_name_pattern(x) for x in {declaration.name, suffix} if x
        ]
        pending = (
            models.EventDossierClaim.objects.filter(
                Q(scope_key__startswith="pulse-finding-v1:")
                | Q(scope_key__startswith="pulse-name-v1:"),
                extraction_version__startswith="pulse-classified-findings-v1:",
                assertion_text__iregex="|".join(spellings),
                event_dossier_source__post__isnull=False,
                event_dossier_source__event_dossier__merged_into__isnull=True,
            )
            .filter(unbound_review_q("event_dossier_source__event_dossier__current_review"))
            .order_by("-recorded_at")
            .values_list("event_dossier_source__post_id", flat=True)[:24]
        )
        for post_id in sorted(set(pending)):
            enqueue_saved_post(post_id, evidence_ready=True)
        from core.product_release_publisher_services import (
            wake_previously_reported_services,
        )

        transaction.on_commit(lambda: wake_previously_reported_services(proof), robust=True)
    return True


def retain_weights_status(proof, anchor, product):
    """Keep an explicitly future weights statement separate from the model announcement."""
    if not proof:
        return
    from core.event_dossiers import add_claim

    pending = proof.event_dossier_source.claims.filter(
        scope_key=PENDING_WEIGHTS + str(proof.pk),
        extraction_version=VERSION,
        source_archive_id=proof.source_archive_id,
    ).first()
    if pending:
        add_claim(
            anchor.event_dossier_source_id,
            claim_kind="release_context",
            scope_key=PENDING_WEIGHTS + str(proof.pk),
            assertion_text=pending.assertion_text,
            source_excerpt=pending.source_excerpt,
            source_locator=pending.source_locator,
            extraction_version=VERSION,
            source_archive_id=pending.source_archive_id,
            reported_brand_id=product.brand_id,
            reported_product_id=product.pk,
        )
