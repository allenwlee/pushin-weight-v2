"""Canonical software identity from an offering's exact merged change or project link."""

import json
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import quote, urlsplit
from uuid import NAMESPACE_URL, UUID, uuid5

import httpx
from django.db import transaction
from django.utils.dateparse import parse_datetime

from core.event_dossiers import binding_review
from core.collection_budgets import PlanningDeadline
from core.github_metadata_client import API, NAME, GitHubMetadataClient, SourceError
from core.measurement_taxonomy import digest
from core.product_release_findings import (
    source_reference_links,
    source_reference_supported,
)
from core.product_release_numbered_software import (
    NativeCreator,
    numbered_target,
    record_numbered_sources,
    record_saved_witness_install,
    verified_numbered_project,
)

VERSION = "pulse-primary-project-v1"


@dataclass(frozen=True)
class VerifiedProject:
    key: UUID
    name: str
    source_url: str
    excerpt: str
    response_body: bytes
    media_type: str = "application/json"
    native_id: int | None = None
    redirect: tuple[str, str, int] | None = None
    repository_evidence: tuple[str, bytes, str] | None = None
    publication_evidence: tuple[str, bytes, str] | None = None
    creator_evidence: NativeCreator | None = None
    certified_brand_id: str | None = None


def _scope(anchor):
    return "pulse-primary-project:" + digest(
        [anchor.scope_key, str(anchor.source_archive_id)]
    )


def _source_artifact(post, finding):
    if (
        finding.get("category") != "other"
        or not finding.get("observed_name")
        or finding.get("novelty")
        not in {"new_release", "historical_release", "availability_update"}
        or post.is_retweet
        or not post.created_at
    ):
        return None
    name = finding["observed_name"]
    if target := numbered_target(post, finding):
        return target
    links = source_reference_links(post.text, post.entities)
    from core.classified_product_releases import _saved_locator

    locator = _saved_locator(post)
    references = finding.get("reference_evidence") or ()
    if not references and len(links) == 1:
        # Earlier publications can still identify a report by its quoted title
        # and sole cited PDF. A filename is never a substitute for an unselected
        # release: this branch only runs on the already-selected document finding.
        url = next(iter(links.values()))
        if urlsplit(url).path.lower().endswith(".pdf") and _reported_document(
            name, post.text
        ):
            references = (
                {
                    "role": "publication",
                    "url": url,
                    "source_locator": locator,
                    "source_excerpt": post.text,
                },
            )
    choices = set()
    for reference in references:
        if (
            not isinstance(reference, dict)
            or reference.get("source_locator") != locator
            or not source_reference_supported(name, reference, post.text, links)
        ):
            continue
        url = urlsplit(reference["url"])
        if (
            url.scheme not in {"https", "http"}
            or url.query
            or url.fragment
            or url.username
            or url.password
            or url.port not in (None, 443 if url.scheme == "https" else 80)
        ):
            continue
        if reference["role"] == "access" and url.scheme == "https":
            provider = re.fullmatch(r"/providers/([A-Za-z0-9_-]{1,80})/?", url.path)
            if provider and _term(name) == _term(provider[1]):
                choices.add(("hosted", reference["url"], ""))
            continue
        if url.hostname not in {"github.com", "www.github.com"}:
            continue
        if reference["role"] == "publication":
            file = github_document_target(reference["url"])
            if (
                file
                and (
                    _term(name) == _term(file[2].rsplit("/", 1)[-1][:-4])
                    or _reported_document(name, reference["source_excerpt"])
                )
            ):
                choices.add(("document", file[0], file[1] + "/" + file[2]))
            continue
        path = re.fullmatch(
            rf"/({NAME})/({NAME})(?:/pull/([1-9][0-9]{{0,9}}))?/?", url.path
        )
        if not path:
            continue
        owner, project, number = path.groups()
        if number:
            # The cited change identifies its target software, not its contributor,
            # the issue's nickname or a neighboring unmerged change.
            change = (
                rf"(?<![\w-])(?:merged|landed|accepted)\s+(?:into|in|by)\s+(?:the\s+)?"
                rf"{re.escape(name)}\s*\(\s*#{number}\s*\)"
            )
            if reference["role"] != "change" or not re.search(
                change, reference["source_excerpt"], re.IGNORECASE
            ):
                continue
        elif reference["role"] != "project" or (
            _term(name) != _term(project)
            and not (
                name.casefold()
                in {"recipe", "project", "package", "toolkit", "library"}
                and re.search(
                    rf"\b(?:the\s+)?(?:whole|complete|full)\s+{re.escape(name)}\s+is\s+(?:open|available|published)\b",
                    reference["source_excerpt"],
                    re.IGNORECASE,
                )
            )
        ):
            continue
        choices.add(("repository", owner + "/" + project, number or ""))
    if not choices:
        from core.linked_release_reports import (
            preprint_software_passages,
            reported_preprint,
        )

        if preprint_software_passages(post.text or "", name):
            choices.add(("preprint", reported_preprint(post.text), ""))
    if not choices:
        from core.product_release_service_home import source_service_root

        if root := source_service_root(post, finding, links):
            choices.add(("service_home", root, ""))
    if not choices:
        from core.product_release_publisher_services import select_publisher_service

        return select_publisher_service(post, finding, links)
    return next(iter(choices)) if len(choices) == 1 else None


def _term(value):
    return "".join(c for c in value.casefold() if c.isalnum())


def _reported_document(name, passage):
    return bool(
        re.search(
            rf"\b(?:report|paper|document)\b[^.!?]{{0,180}}[\"“]{re.escape(name)}[\"”]",
            passage,
            re.IGNORECASE,
        )
    )


def _merged_target(data, number, as_of):
    if not isinstance(data, dict) or not isinstance(data.get("base"), dict):
        return None
    merged = parse_datetime(str(data.get("merged_at", "")))
    if (data.get("merged") is not True or data.get("state") != "closed"
            or data.get("number") != int(number) or type(data.get("id")) is not int
            or data["id"] < 1 or merged is None or not merged.tzinfo or merged > as_of):
        return None
    return data["base"].get("repo")


def github_project(selected, post, budget, *, finding=None):
    _, full_name, number = selected
    api = GitHubMetadataClient(budget)
    endpoint = api.repo_url(full_name) + ("/pulls/" + number if number else "")
    response = api.get(endpoint, retain_body=True, read_pagination=False)
    redirect = None
    stable = None
    if response.location and number and budget.remaining:
        # GitHub can rename or transfer a repository; only its canonical numeric
        # endpoint for the very same PR can authorize the second bounded request.
        moved = re.fullmatch(
            rf"{re.escape(API)}/repositories/([1-9][0-9]*)/pulls/{number}",
            response.location,
        )
        if not moved:
            return None
        stable = int(moved[1])
        redirect = (endpoint, response.location, response.status)
        response = api.get(response.location, retain_body=True, read_pagination=False)
    data = response.payload
    if response.status != 200 or not isinstance(data, dict) or not response.body:
        return None
    repo = _merged_target(data, number, post.created_at) if number else data
    if (
        not isinstance(repo, dict)
        or type(repo.get("id")) is not int
        or repo["id"] < 1
        or repo.get("private") is not False
        or repo.get("fork") is not False
        or not isinstance(repo.get("language"), str)
        or not repo["language"].strip()
    ):
        return None
    name, owner = repo.get("name"), repo.get("owner")
    if (
        not isinstance(name, str)
        or not re.fullmatch(NAME, name)
        or not isinstance(owner, dict)
        or not isinstance(owner.get("login"), str)
        or type(owner.get("id")) is not int
        or owner["id"] < 1
        or not re.fullmatch(NAME, owner["login"])
    ):
        return None
    current = f"{owner['login']}/{name}"
    web_url = f"https://github.com/{current}"
    if (
        repo.get("full_name") != current
        or repo.get("html_url") != web_url
        or (
            stable != repo["id"]
            if stable is not None
            else current.casefold() != full_name.casefold()
        )
        or number
        and data.get("html_url") != web_url + "/pull/" + number
    ):
        return None
    if not number and finding and _term(finding["observed_name"]) != _term(name):
        label = finding["observed_name"]
        if not re.search(
            rf"\b{re.escape(label)}s?\b", repo.get("description") or "", re.IGNORECASE
        ):
            return None
    from core.product_release_github_identity import github_product_key

    return VerifiedProject(
        github_product_key(repo["id"]),
        name,
        response.url,
        data["title"] if isinstance(data.get("title"), str) and data["title"].strip() else current,
        response.body,
        native_id=repo["id"],
        redirect=redirect,
    )


class _LandingPage(HTMLParser):
    def __init__(self):
        super().__init__()
        self.fields = {}
        self.headline = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "link" and attrs.get("rel") == "canonical":
            self.fields.setdefault("canonical", set()).add(attrs.get("href"))
        if tag == "meta":
            key = attrs.get("property") or attrs.get("name")
            if key in {"og:title", "og:description", "og:url"} and attrs.get("content"):
                self.fields.setdefault(key, set()).add(attrs["content"])
        if tag == "h1":
            self.headline = []

    def handle_data(self, text):
        if self.headline is not None:
            self.headline.append(text)

    def handle_endtag(self, tag):
        if tag == "h1" and self.headline is not None:
            self.fields.setdefault("h1", set()).add(
                " ".join("".join(self.headline).split())
            )
            self.headline = None


def hosted_service(url, post, finding, budget):
    from core.release_publisher_recovery import _fetch_publisher_html

    response = _fetch_publisher_html(url, budget, 1)
    if (
        not response
        or response[1] != url
        or response[2].partition(";")[0] != "text/html"
    ):
        return None
    page = _LandingPage()
    page.feed(response[0].decode("utf-8", errors="replace"))
    if any(
        len(page.fields.get(k, ())) != 1
        for k in ("h1", "og:title", "og:description", "og:url", "canonical")
    ):
        return None
    fields = {k: next(iter(v)) for k, v in page.fields.items()}
    name = finding["observed_name"]
    site = fields["og:title"].rpartition("|")[2].strip()
    if (
        fields["canonical"] != url
        or fields["og:url"] != url
        or not site
        or len(site) > 100
        or _term(site) not in urlsplit(url).hostname.split(".")[:-1]
        or fields["h1"].casefold() != name.casefold() + " api"
    ):
        return None
    # The host itself advertises this named integration. A list of supported
    # models on the same page cannot qualify any of those models as its Product.
    description = fields["og:description"]
    if not (
        re.search(
            rf"\b{re.escape(name)}\b[^.!?]{{0,100}}?\b(?:through|via|on)\s+{re.escape(site)}\b",
            description,
            re.IGNORECASE,
        )
        and re.search(
            rf"(?<![\w-]){re.escape(name)}\s+is\s+(?:now\s+)?on\s+{re.escape(site)}(?![\w-])",
            post.text,
            re.IGNORECASE,
        )
    ):
        return None
    return VerifiedProject(
        uuid5(NAMESPACE_URL, url),
        fields["h1"],
        url,
        description,
        response[0],
        "text/html",
    )


def github_document_target(url):
    """Return only an exact public GitHub PDF URL and its repository coordinates."""
    if not isinstance(url, str) or len(url) > 2048:
        return None
    try:
        parsed = urlsplit(url)
        if (parsed.scheme not in {"http", "https"} or parsed.hostname not in {"github.com", "www.github.com"}
                or parsed.port not in {None, 443 if parsed.scheme == "https" else 80}
                or parsed.username or parsed.password or parsed.query or parsed.fragment):
            return None
    except ValueError:
        return None
    match = re.fullmatch(
        rf"/({NAME})/({NAME})/blob/({NAME})/((?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.pdf)", parsed.path
    )
    if not match or any(s in {".", ".."} for s in parsed.path.split("/")):
        return None
    return match[1] + "/" + match[2], match[3], match[4]


def read_cited_github_document(url, budget):
    """Read metadata for a cited default-branch PDF, without making an offering or release judgment."""
    target = github_document_target(url)
    if not target or budget.remaining < 2 or not getattr(budget, "client", None):
        return None
    repository, branch, path = target
    api = GitHubMetadataClient(budget)
    repository_response = api.get(api.repo_url(repository), retain_body=True, read_pagination=False)
    repo = repository_response.payload
    if (
        repository_response.status != 200 or not isinstance(repo, dict)
        or not repository_response.body
        or repo.get("private") is not False
        or type(repo.get("id")) is not int
        or repo["id"] < 1
        or repo.get("default_branch") != branch
        or str(repo.get("full_name")).casefold() != repository.casefold()
    ):
        return None
    endpoint = api.repo_url(repository) + "/contents/" + path
    response = api.get(
        endpoint, params={"ref": branch}, retain_body=True, read_pagination=False
    )
    doc = response.payload
    if response.status != 200 or not response.body or not isinstance(doc, dict):
        return None
    filename = path.rsplit("/", 1)[-1]
    native = f"https://github.com/{repository}/blob/{branch}/{path}"
    sha = doc.get("sha") or ""
    if (
        doc.get("type") != "file"
        or doc.get("name") != filename
        or doc.get("path") != path
        or doc.get("url") != response.url
        or doc.get("html_url") != native
        or type(doc.get("size")) is not int
        or doc["size"] <= 0
        or not re.fullmatch(r"[a-f0-9]{40}", sha)
        or doc.get("git_url") != api.repo_url(repository) + "/git/blobs/" + sha
    ):
        return None
    title = re.sub(r"[_-]+", " ", filename[:-4]).strip()
    if not title or not any(c.isalpha() for c in title):
        return None
    stable = f"{API}/repositories/{repo['id']}/contents/{quote(path)}"
    return VerifiedProject(
        uuid5(NAMESPACE_URL, stable), title, response.url, filename, response.body,
        repository_evidence=(repository_response.url, repository_response.body, repository),
    )


def github_document(selected, post, finding, budget):
    _, repository, file = selected
    project = read_cited_github_document(f"https://github.com/{repository}/blob/{file}", budget)
    displayed = finding["observed_name"]
    if project and (_term(displayed) == _term(project.name) or _reported_document(displayed, post.text)):
        return project
    return None


def _qualified_product(project, kind):
    from core import models
    from core.collection_identity import dedicated_product_mapping
    from core.product_identity import find_or_create_product

    key = project.key
    mappings = (
        list(
            models.SourceSubjectMapping.objects.filter(
                source_id="github",
                purpose="catalog",
                identifier_scope__code="repository_id",
                source_subject_kind="repository",
                normalized_identifier=str(project.native_id),
            ).select_related("subject__product")[:2]
        )
        if project.native_id
        else []
    )
    if mappings:
        if (
            len(mappings) != 1
            or not dedicated_product_mapping(mappings[0])
            or not mappings[0].subject.product_id
        ):
            return None
        product = models.Product.objects.select_for_update().get(
            product_key=mappings[0].subject.product_id
        )
        if (
            product.product_type_id != kind.pk
            or models.Product.objects.filter(product_key=key)
            .exclude(pk=product.pk)
            .exists()
        ):
            return None
        return product
    existing = (
        models.Product.objects.select_for_update().filter(product_key=key).first()
    )
    if existing and (
        existing.product_type_id not in {None, kind.pk} or existing.repo_id
        or (project.certified_brand_id and existing.brand_id not in {None, project.certified_brand_id})
    ):
        return None
    if (
        not existing
        and models.Product.objects.filter(display_name__iexact=project.name)
        .exclude(product_key=key)
        .exists()
    ):
        return None
    product, _ = find_or_create_product(
        product_key=key,
        defaults={"display_name": project.name, "product_type": kind, "hf_type": "", "brand_id": project.certified_brand_id},
    )
    updated = []
    if product.product_type_id is None:
        product.product_type = kind
        updated.append("product_type")
    if project.certified_brand_id and product.brand_id is None:
        product.brand_id = project.certified_brand_id
        updated.append("brand")
    if updated:
        product.save(update_fields=updated)
    return product


def saved_project_identity(anchor, finding):
    from core.models import EventDossierClaim

    rows = list(
        EventDossierClaim.objects.filter(
            event_dossier_source=anchor.event_dossier_source,
            scope_key=_scope(anchor),
            extraction_version=VERSION,
            assertion_text=finding["observed_name"],
            reported_product__product_type__code="other",
            source_archive__isnull=False,
        ).select_related("reported_product")[:2]
    )
    return rows[0] if len(rows) == 1 else None


def _current_project_source(anchor, finding, post, selected):
    from core import models
    from core.classified_product_releases import read_publication_findings

    dossier = models.EventDossier.objects.select_for_update().get(pk=anchor.event_dossier_source.event_dossier_id)
    current = models.Post.objects.select_for_update().get(pk=post.pk)
    if (not dossier.merged_into_id and not binding_review(dossier) and _source_artifact(current, finding) == selected
            and any(row["anchor_claim_id"] == str(anchor.pk) for row in read_publication_findings(post.pk) or ())):
        return current
    return None


def _record_merged_change(identity, selected, post):
    from core.collection_capture import read_document
    from core.event_dossiers import add_claim

    kind, full_name, number = selected
    if kind != "repository" or not number:
        return False
    scope = "project-merged-change:" + str(identity.pk)
    if identity.event_dossier_source.claims.filter(scope_key=scope).exists():
        return False
    document = read_document(identity.source_archive)
    repo = _merged_target(document, number, post.created_at)
    if not isinstance(repo, dict):
        return False
    title = document.get("title")
    origin = f"{API}/repos/{full_name}/pulls/{number}"
    canonical = f"{API}/repositories/{repo.get('id')}/pulls/{number}"
    if (identity.source_locator not in {origin, canonical} or document.get("html_url") != f"{repo.get('html_url')}/pull/{number}"
            or not isinstance(title, str) or not title.strip() or len(title) > 1024 or title != identity.source_excerpt):
        return False
    add_claim(
        identity.event_dossier_source_id, claim_kind="attributed_statement", scope_key=scope,
        assertion_text=f"Pull request #{number} merged. {title}", source_excerpt=title,
        source_locator=identity.source_locator, extraction_version=VERSION,
        reported_product_id=identity.reported_product_id, source_archive_id=identity.source_archive_id,
    )
    return True


def _record_project_details(identity, anchor, finding, post, selected):
    if selected[0] == "numbered":
        return record_saved_witness_install(identity, finding, post)
    if selected[0] == "publisher_service":
        from core.product_release_publisher_services import register_reported_citation

        return register_reported_citation(identity, anchor, selected, post, finding)
    if selected[0] == "preprint":
        from core.product_release_preprint_projects import record_plugin_host

        return record_plugin_host(identity, anchor, finding, post, selected[1])
    return _record_merged_change(identity, selected, post)


def recover_source_project(anchor, finding, budget):
    from core import models
    from core.collection_capture import archive_document
    from core.event_dossiers import add_claim
    from core.product_identity import resolve_saved_release_finding

    post = anchor.event_dossier_source.post
    if not post or not (selected := _source_artifact(post, finding)):
        return False
    identity = saved_project_identity(anchor, finding)
    if identity:
        if (selected[0] in {"preprint", "publisher_service"} or selected[0] == "repository" and selected[2]
                or selected[0] == "numbered" and finding.get("relationship_evidence")):
            with transaction.atomic():
                current = _current_project_source(anchor, finding, post, selected)
                return bool(current and _record_project_details(identity, anchor, finding, current, selected))
        return False
    if not budget.remaining or not getattr(budget, "client", None):
        return False
    try:
        if selected[0] == "numbered":
            project = verified_numbered_project(selected, post, finding, budget)
        elif selected[0] == "hosted":
            project = hosted_service(selected[1], post, finding, budget)
        elif selected[0] == "service_home":
            from core.product_release_service_home import verified_service_home

            project = verified_service_home(selected[1], finding, budget, source_time=post.created_at)
        elif selected[0] == "publisher_service":
            from core.product_release_publisher_services import verified_publisher_service

            project = verified_publisher_service(selected, finding["observed_name"], budget)
        elif selected[0] == "document":
            project = github_document(selected, post, finding, budget)
        elif selected[0] == "preprint":
            from core.product_release_preprint_projects import verified_preprint_project

            project = verified_preprint_project(selected, post, finding, budget)
        else:
            project = github_project(selected, post, budget, finding=finding)
    except PlanningDeadline:
        raise
    except (SourceError, httpx.HTTPError, TimeoutError):
        # A GitHub error, network failure or budget cap ends this strategy only; the
        # sibling recovery strategies on the dossier still run this turn.
        return False
    if project is None:
        return False
    with transaction.atomic():
        current_post = _current_project_source(anchor, finding, post, selected)
        if not current_post:
            return False
        kind = models.ProductType.objects.get(code="other")
        product = _qualified_product(project, kind)
        if product is None:
            return False
        archive = archive_document(
            project.response_body,
            encoding="decoded-body-v1",
            media_type=project.media_type,
        )
        if project.repository_evidence:
            locator, body, repository = project.repository_evidence
            catalog = archive_document(body, encoding="decoded-body-v1")
            service = selected[0] in {"service_home", "publisher_service"}
            scope = "service-publisher-repository:" if service else "project-container:"
            description = ("The service publisher’s repository identifies its canonical homepage" if service
                           else "Public repository containing the cited file")
            if selected[0] == "publisher_service":
                scope = "service-publisher-link:"
                description = "The registered publisher’s document links this named service"
            add_claim(anchor.event_dossier_source_id, claim_kind="release_context", scope_key=scope + _scope(anchor),
                      assertion_text=description, source_excerpt=repository, source_locator=locator,
                      extraction_version=VERSION, source_archive_id=catalog.pk,
                      reported_product_id=product.pk if service else None, reported_brand_id=project.certified_brand_id)
        if project.publication_evidence:
            locator, body, declaration = project.publication_evidence
            publication = archive_document(body, encoding="decoded-body-v1", media_type="text/html", capture_kind="release_document")
            add_claim(anchor.event_dossier_source_id, claim_kind="release_context", scope_key="project-publication:" + _scope(anchor),
                      assertion_text="The cited preprint's author identifies this software implementation", source_excerpt=declaration,
                      source_locator=locator, extraction_version=VERSION, source_archive_id=publication.pk, reported_product_id=product.pk)
        if project.redirect:
            old, new, status = project.redirect
            # The origin's Location header proves the historical locator maps to
            # this numeric repository, including after an owner transfer.
            proof = archive_document(
                json.dumps(
                    {"from": old, "location": new, "status": status}, sort_keys=True
                ).encode(),
                encoding="selected-json-canonical-v1",
                capture_kind="response",
            )
            add_claim(
                anchor.event_dossier_source_id,
                claim_kind="release_context",
                scope_key="project-redirect:" + _scope(anchor),
                assertion_text="GitHub redirected the cited repository",
                source_excerpt=new,
                source_locator=old,
                extraction_version=VERSION,
                source_archive_id=proof.pk,
            )
        identity = add_claim(
            anchor.event_dossier_source_id,
            claim_kind="release_context",
            scope_key=_scope(anchor),
            assertion_text=finding["observed_name"],
            source_excerpt=project.excerpt,
            source_locator=project.source_url,
            extraction_version=VERSION,
            source_archive_id=archive.pk,
            reported_product_id=product.pk,
            reported_brand_id=project.certified_brand_id,
        )
        if project.creator_evidence:
            record_numbered_sources(identity, project.creator_evidence)
        _record_project_details(identity, anchor, finding, current_post, selected)
        if resolve_saved_release_finding(claim_id=anchor.pk)["product_id"] != product.pk:
            # Identity did not accept this project as the finding's exact Product (for
            # example a version or variant its name does not carry). Leave no Product
            # or project claim that no finding points to; the dossier stays recoverable.
            transaction.set_rollback(True)
            return False
        return True
