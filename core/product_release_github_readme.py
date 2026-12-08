"""Recover an exact model link from the README of a captured implementation."""

import base64
import re
from datetime import date
from html import unescape
from html.parser import HTMLParser

from django.db import transaction
from django.db.models import Exists, Q

from core import models
from core.collection_capture import archive_document
from core.event_dossiers import add_claim, binding_review
from core.github_metadata_client import GitHubMetadataClient
from core.measurement_taxonomy import digest
from core.product_verification import _repo_from_hf_url

VERSION = "pulse-github-readme-v1"
LINKED_REPOSITORY_EVIDENCE = "pulse-linked-model-repositories-v1"
_MODEL_LABEL = re.compile(r"(?:hugging\s*face\s+|released\s+|pretrained\s+|model\s+)?(?:models?|weights|checkpoints?)", re.IGNORECASE)


class _ReadmeLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []
        self.url = None
        self.label = []

    def handle_starttag(self, tag, attrs):
        data = dict(attrs)
        if tag == "a":
            self.url = data.get("href")
            self.label = []
        if self.url and tag == "img":
            self.label.append(data.get("alt") or "")

    def handle_data(self, text):
        if self.url:
            self.label.append(text)

    def handle_endtag(self, tag):
        if self.url and tag == "a":
            self.links.append((" ".join(self.label), self.url))
            self.url = None


def readme_model(markdown, name):
    """Use a model/weights link naming this offering. Demos and datasets have different URLs."""
    markdown = re.sub(r"<!--.*?-->|\x60\x60\x60.*?\x60\x60\x60|\x60[^\x60\n]*\x60", "", markdown, flags=re.DOTALL)
    page = _ReadmeLinks()
    page.feed(markdown)
    links = page.links + re.findall(r"\[([^]\n]+)\]\((https://[^\s()]+)\)", markdown)
    repos = set()
    for label, url in links:
        repo = _repo_from_hf_url(url)
        if (repo and repo.split("/")[0].lower() not in {"spaces", "datasets", "collections"}
                and repo.split("/")[1].casefold() == name.casefold() and _MODEL_LABEL.fullmatch(label.strip())):
            repos.add(repo)
    return repos.pop() if len(repos) == 1 else None


def _claim_facts(markdown):
    # Institutional credits in the opening project byline belong to the source,
    # independently of the personal account which hosts the code.
    for line in markdown.splitlines()[:40]:
        if line.startswith("## "):
            break
        plain = unescape(re.sub(r"<[^>]+>", "", line)).strip()
        if 0 < len(plain) <= 250 and re.match(r"^(?:State Key Lab\b|Laboratory (?:of|for)\b|University of\b)", plain, re.IGNORECASE):
            yield "affiliation", plain, {}

    channels = (("hosted_app", r"\bdemo\b"), ("source_code", r"\b(?:inference|training|fitting) code\b"),
                ("weights", r"\b(?:model weights|checkpoints)\b"))
    for match in re.finditer(r"(?m)^[-*]\s+\*{0,2}(\d{4}-\d{2}-\d{2})\*{0,2}\s*:\s*([^\n]{1,350})$", markdown):
        line = match[2]
        if not re.search(r"\b(?:released|now available)\b", line, re.IGNORECASE) or re.search(r"\b(?:will|planned|soon|not|may)\b", line, re.IGNORECASE):
            continue
        try:
            day = date.fromisoformat(match[1])
        except ValueError:
            continue
        for channel, pattern in channels:
            if re.search(pattern, line, re.IGNORECASE):
                yield channel, match[0], {"access_channel": channel, "effective_precision": "day", "effective_date": day}
                break


def readme_claim_repo(claim):
    """Revalidate a queued lead against its immutable README and exact GitHub observation."""
    if claim.extraction_version != VERSION or not claim.source_archive_id:
        return None
    source = claim.event_dossier_source
    if not source.collection_observation_id:
        return None
    from core.product_release_acquisition import github_exact_observation_documents

    raw, _, _ = github_exact_observation_documents(source.collection_observation)
    repo = raw["full_name"]
    prefix = f"https://github.com/{repo}/blob/"
    locator = claim.source_locator or ""
    if not locator.startswith(prefix) or not re.fullmatch(r"[a-f0-9]{40,64}/README\.md", locator[len(prefix):]):
        return None
    ref = readme_model(bytes(claim.source_archive.body).decode(), repo.split("/")[1])
    if not ref or claim.scope_key != "hf_repo_lead:" + digest(ref.casefold()) or claim.source_excerpt != f"https://huggingface.co/{ref}":
        return None
    return ref


def recover_model_link(dossier, name, budget):
    """Schedule normal HF acquisition for an unresolved model with a unique captured repository."""
    from core.product_release_acquisition import (
        _dispatch_if_enabled,
        github_exact_observation_documents,
        queue_hf_name_search,
    )

    sources = list(dossier.sources.filter(
        collection_observation__projection_kind="github-release-exact-v1",
        claims__scope_key__startswith="github_capture:",
        claims__source_excerpt__iendswith="/" + name,
    ).select_related("collection_observation").distinct()[:2])
    if len(sources) != 1 or budget.remaining < 2:
        return False
    source = sources[0]
    if source.claims.filter(extraction_version=VERSION).exists():
        return False
    captured, _, _ = github_exact_observation_documents(source.collection_observation)
    full_name = captured["full_name"]
    if full_name.split("/")[1].casefold() != name.casefold():
        return False
    client = GitHubMetadataClient(budget)
    commits = client.events(full_name, "commits", repository_id=captured["id"], per_page=1)
    if commits.status != 200 or not isinstance(commits.payload, list) or len(commits.payload) != 1 or not isinstance(commits.payload[0], dict):
        return False
    revision = commits.payload[0].get("sha")
    client.revision(revision)
    reply = client.file(full_name, "README.md", revision)
    if reply.status != 200:
        return False
    body = base64.b64decode(reply.payload["content"])
    markdown = body.decode("utf-8")
    repo = readme_model(markdown, name)
    if not repo:
        return False
    with transaction.atomic():
        current = models.EventDossier.objects.select_for_update().get(pk=dossier.pk)
        if current.merged_into_id or binding_review(current) or source.claims.filter(extraction_version=VERSION).exists():
            return False
        archive = archive_document(body, media_type="text/markdown", encoding="decoded-body-v1")
        common = {"source_archive_id": archive.pk, "source_locator": f"https://github.com/{full_name}/blob/{revision}/README.md",
                  "extraction_version": VERSION}
        url = f"https://huggingface.co/{repo}"
        lead = add_claim(source.pk, claim_kind="release_context", scope_key="hf_repo_lead:" + digest(repo.casefold()),
                         assertion_text=f"{full_name} links the model repository {repo}", source_excerpt=url, **common)
        for kind, excerpt, fields in _claim_facts(markdown):
            add_claim(source.pk, claim_kind="release_context", scope_key="github-readme:" + digest([kind, excerpt]),
                      assertion_text=excerpt, source_excerpt=excerpt, **fields, **common)
        job = queue_hf_name_search(lead.pk, exact_only=True)
        transaction.on_commit(lambda: _dispatch_if_enabled(job))
    return True


def _clone_urls(markdown):
    """Read authors' literal checkout examples without interpreting shell text."""
    markdown = re.sub(r"<!--.*?-->", "", markdown, flags=re.DOTALL)
    return {
        match.casefold()
        for match in re.findall(
            r"(?m)^[ \t]*git clone[ \t]+(?:--depth[ \t]+[0-9]+[ \t]+)?"
            r"(https://[^\s<>\x60\x27\x22]+)[ \t]*$",
            markdown,
        )
    }


def linked_model_repository_evidence(anchor, *, card_locator=None):
    """Read the reciprocal pair for one finding and, when supplied, one pinned card."""
    prefix = f"{anchor.source_archive_id}:"
    pairs = anchor.event_dossier_source.claims.filter(
        extraction_version=LINKED_REPOSITORY_EVIDENCE, scope_key__startswith=prefix,
    )
    if card_locator is None:
        return pairs
    # The original writer allowed exactly one pair per finding. Its card's
    # actual locator establishes which revision owns both legacy rows.
    legacy = pairs.filter(scope_key=prefix + "model-card", source_locator=card_locator)
    return pairs.filter(
        Q(scope_key__startswith=f"{prefix}{digest(card_locator)}:")
        | (Q(scope_key__in=[prefix + "model-card", prefix + "project-readme"]) & Q(Exists(legacy)))
    )


def recover_linked_model_repositories(anchor, finding, report, repo, card_locator, card, budget):
    """Retain reciprocal project and model references without attributing a Brand."""
    from core.classified_product_releases import read_publication_findings
    from core.release_github_identity import _path
    from core.release_publisher_recovery import _urls

    code_urls = _clone_urls(card)
    cited_code = {
        "/".join(parts).casefold()
        for url in _urls({"text": report.text, "entities": report.entities})
        if url.rstrip("/").casefold() in code_urls and (parts := _path(url)) and parts[1]
    }
    if len(cited_code) != 1 or budget.remaining < 2:
        return False
    github = cited_code.pop()
    client = GitHubMetadataClient(budget)
    revision = client.latest_commit(github)
    if revision is None:
        return False
    reply = client.file(github, "README.md", revision)
    if reply.status != 200:
        return False
    readme = base64.b64decode(reply.payload["content"])
    markdown = readme.decode("utf-8")
    model_url = f"https://huggingface.co/{repo}"
    if model_url.casefold() not in _clone_urls(markdown) and (
        (readme_model(markdown, finding["observed_name"]) or "").casefold() != repo.casefold()
    ):
        return False

    with transaction.atomic():
        dossier = models.EventDossier.objects.select_for_update().get(pk=anchor.event_dossier_source.event_dossier_id)
        if (
            dossier.merged_into_id or binding_review(dossier)
            or linked_model_repository_evidence(anchor, card_locator=card_locator).exists()
            or not any(
                row["anchor_claim_id"] == str(anchor.pk) and row["finding"] == finding
                for row in read_publication_findings(report.pk) or ()
            )
        ):
            return False
        for side, body, locator, url in (
            ("model-card", card.encode(), card_locator, f"https://github.com/{github}"),
            ("project-readme", readme, f"https://github.com/{github}/blob/{revision}/README.md", model_url),
        ):
            archive = archive_document(body, media_type="text/markdown", encoding="decoded-body-v1")
            add_claim(
                anchor.event_dossier_source_id,
                claim_kind="release_context", scope_key=f"{anchor.source_archive_id}:{digest(card_locator)}:{side}",
                assertion_text=f"Source links {url}", source_excerpt=url, source_locator=locator,
                source_archive_id=archive.pk, extraction_version=LINKED_REPOSITORY_EVIDENCE,
            )
    return True
