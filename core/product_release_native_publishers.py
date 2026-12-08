"""Verify a reporter's open-weight model against the publisher's site and a native model repository."""

import json
import re
from datetime import date, datetime
from html.parser import HTMLParser
from urllib.parse import urlsplit

import httpx
from django.db import transaction
from django.utils.dateparse import parse_datetime

from core.event_dossiers import binding_review
from core import models
from core.collection_capture import archive_document
from core.hf_metadata_client import REPO_ID
from core.measurement_taxonomy import digest
from core.product_release_findings import MODEL_CATEGORIES
from core.product_release_github_readme import _ReadmeLinks
from core.release_provider_identity import hf_model_metadata, validated_hf_model_payload
from core.release_publisher_recovery import _fetch_publisher_html
from scripts.benchmark_download_collector.sources import OPENROUTER_MODELS_URL

VERSION = "pulse-native-publisher-model-v1"
HUB = "https://huggingface.co"
MAX = 1024 * 1024
OPEN = re.compile(
    r"open[- ](?:source|weights?)|开源|開源|オープンウェイト|オープンソース", re.IGNORECASE
)


def reported_open_model(post, finding):
    """A split name is a search lead, only if the author named the particular open-weight release."""
    from core.classified_product_releases import _saved_locator

    if (
        not post
        or post.is_retweet
        or not post.created_at
        or finding.get("category") not in MODEL_CATEGORIES
        or finding.get("novelty") != "new_release"
        or finding.get("candidate_repo_id")
        or finding.get("variant")
        or finding.get("brand_id")
        or finding.get("brand_candidate_id")
    ):
        return None
    name = finding.get("observed_name") or ""
    match = re.fullmatch(
        r"([A-Za-z][A-Za-z0-9-]{1,35}) ([A-Za-z][A-Za-z0-9.-]{2,48})", name
    )
    locator = _saved_locator(post)
    issuer = (finding.get("issuer_evidence") or {}).get("observed_name")
    if (
        not match
        or not locator
        or (issuer and issuer.casefold() != match[1].casefold())
    ):
        return None
    if any(
        row.get("source_locator") == locator
        and row.get("access_channel") == "weights"
        and row.get("claim_kind") in {"announcement", "release_report", "availability"}
        and isinstance(excerpt := row.get("source_excerpt"), str)
        and excerpt in (post.text or "")
        and name.casefold() in excerpt.casefold()
        and OPEN.search(excerpt)
        for row in finding.get("assertions", ())
    ):
        return match.groups()
    return None


def _secure_url(value):
    if not isinstance(value, str) or len(value) > 2048:
        return None
    try:
        u = urlsplit(value)
        if (
            u.scheme == "https"
            and u.hostname
            and not u.username
            and not u.password
            and u.port in (None, 443)
            and not u.fragment
        ):
            return u
    except ValueError:
        pass
    return None


class _PrimaryPage(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = set()
        self.canon = set()
        self.meta = {}
        self.titles = []
        self._title = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "a" and a.get("href"):
            self.links.add(a["href"])
        if tag == "link" and "canonical" in (a.get("rel") or "").split():
            self.canon.add(a.get("href"))
        if tag == "meta" and a.get("property") and a.get("content"):
            self.meta.setdefault(a["property"], set()).add(a["content"])
        if tag == "title":
            self._title = True

    def handle_data(self, text):
        if self._title:
            self.titles.append(text)

    def handle_endtag(self, tag):
        if tag == "title":
            self._title = False


def card_publications(markdown, issuer, name):
    # The article and the corporate documentation must be separate source documents.
    page = _ReadmeLinks()
    page.feed(markdown)
    lines = [
        s
        for s in markdown.splitlines()
        if re.match(rf"^{re.escape(name)} is (?:a|an)\b", s, re.IGNORECASE)
    ]
    if len(lines) != 1 or not OPEN.search(lines[0]):
        return None
    links = page.links + re.findall(r"\[([^]\n]+)\]\((https://[^\s()]+)\)", markdown)
    launches = {
        url
        for label, url in links
        if _secure_url(url)
        and re.fullmatch(
            r"launch(?: blog| announcement)?|announcement|release announcement",
            label.strip(),
            re.IGNORECASE,
        )
    }
    docs = set()
    for _, url in links:
        site = _secure_url(url)
        if not site or site.path in {"", "/"}:
            continue
        # Constrain the supporting documentation link. Publisher ownership is never inferred here.
        host = site.hostname.split(".")
        if (
            len(host) >= 3
            and host[-2] == issuer.casefold()
            and host[-1] in {"com", "org", "ai", "io"}
            and host[0] in {"docs", "developer", "developers"}
        ):
            docs.add(url)
    if len(launches) == len(docs) == 1 and launches.isdisjoint(docs):
        return docs.pop(), launches.pop()
    return None


def _page(body):
    try:
        p = _PrimaryPage()
        p.feed(body.decode("utf-8-sig"))
        p.close()
        return p
    except (ValueError, UnicodeError, AssertionError, RecursionError):
        return None


def _native_links(page, repo):
    slug = repo.split("/", 1)[1]
    return {
        u.path.strip("/")
        for link in page.links
        if (u := _secure_url(link))
        and u.hostname == "huggingface.co"
        and REPO_ID.fullmatch(u.path.strip("/"))
        and u.path.split("/")[-1].casefold() == slug.casefold()
    }


def documentation_agrees(body, url, name, repo, article):
    p = _page(body)
    return bool(
        p
        and p.canon == {url}
        and _native_links(p, repo) == {repo}
        and article in p.links
        and any(
            re.search(rf"(?<![\w-]){re.escape(name)}(?![A-Za-z])", title, re.IGNORECASE)
            for title in p.titles
        )
    )


def published_release(body, url, name, repo, article_cutoff):
    p = _page(body)
    if not p or p.canon != {url} or _native_links(p, repo) != {repo}:
        return None
    titles = p.meta.get("og:title", set())
    dates = p.meta.get("article:published_time", set())
    if len(titles) != 1 or len(dates) != 1:
        return None
    title = next(iter(titles))
    stamp = next(iter(dates))
    if not re.search(
        rf"(?:\bintroducing|\bannouncing|\breleasing)\s+{re.escape(name)}(?![\w.-])",
        title,
        re.IGNORECASE,
    ):
        return None
    try:
        published = parse_datetime(stamp)
    except ValueError:
        return None
    return (
        (title, published)
        if isinstance(published, datetime)
        and published.tzinfo
        and published <= article_cutoff
        else None
    )


def _scope(anchor):
    return "native-publisher-model:" + digest(
        [anchor.scope_key, str(anchor.source_archive_id)]
    )


def catalog_named_repository(document, lead, cutoff):
    """Identify the exact printed offering in a complete, independent provider catalog."""
    from core.release_usage_catalogs import _native_id, openrouter_catalog_pair
    from core.reported_hosted_model_versions import complete_catalog_rows

    rows = complete_catalog_rows(document, cutoff)
    if rows is None:
        return None
    issuer, model = lead
    names = [
        row
        for row in rows
        if isinstance(row, dict)
        and str(row.get("name", "")).strip().casefold()
        == f"{issuer} {model}".casefold()
    ]
    if len(names) != 1:
        return None
    row = names[0]
    identifier = row.get("id")
    listing = _native_id(identifier)
    canonical = row.get("canonical_slug")
    repo = row.get("hugging_face_id")
    if (
        not listing
        or ":" in identifier
        or listing[1].casefold() != issuer.casefold()
        or not re.fullmatch(
            re.escape(model) + r"[-_.]v?\d+(?:\.\d+){1,3}", listing[2], re.IGNORECASE
        )
        or not openrouter_catalog_pair(identifier, canonical)
        or not isinstance(canonical, str)
        or not canonical.startswith(identifier + "-")
        or not isinstance(repo, str)
        or not REPO_ID.fullmatch(repo)
        or repo.rpartition("/")[2].casefold() != model.casefold()
        or type(row.get("created")) is not int
        or not 0 < row["created"] <= cutoff.timestamp()
        or sum(isinstance(r, dict) and r.get("id") == identifier for r in rows) != 1
    ):
        return None
    try:
        revision_day = date.fromisoformat(canonical[len(identifier) + 1 :])
    except ValueError:
        return None
    if revision_day > cutoff.date():
        return None
    return repo


def saved_named_repository(anchor, finding):
    post = anchor.event_dossier_source.post
    lead = reported_open_model(post, finding)
    if not lead:
        return None
    marker = (
        anchor.event_dossier_source.claims.filter(
            scope_key=_scope(anchor),
            extraction_version=VERSION,
            source_locator=OPENROUTER_MODELS_URL,
            assertion_text=finding["observed_name"],
            source_archive__isnull=False,
        )
        .select_related("source_archive")
        .first()
    )
    if marker:
        from core.collection_capture import read_document

        repo = catalog_named_repository(
            read_document(marker.source_archive), lead, post.created_at
        )
        if marker.source_excerpt == repo:
            return repo
    return None


def _document(url, budget, cap, allowed):
    if not budget.remaining:
        return None
    value = _fetch_publisher_html(url, budget, 1, max_bytes=cap)
    return (
        value[0]
        if value
        and value[1] == url
        and value[2].partition(";")[0].lower().strip() in allowed
        else None
    )


class _PrimaryEvidence:
    def __init__(self, anchor):
        self.anchor = anchor
        self.progress = False
        self.archives = {}
        self.scope = (
            "native-model-publisher-document:" + _scope(anchor).split(":", 1)[1]
        )
        self.claims = anchor.event_dossier_source.claims.filter(
            scope_key=self.scope,
            extraction_version=VERSION,
            source_archive__isnull=False,
        )

    def continue_after_progress(self):
        if self.progress:
            from core.product_release_acquisition import dispatch_due_recovery

            dispatch_due_recovery(
                dossier_ids=[str(self.anchor.event_dossier_source.event_dossier_id)]
            )
        return self.progress

    def fetch(self, url, kind, read, qualifies):
        from core.event_dossiers import add_claim

        stored = (
            self.claims.filter(source_locator=url)
            .select_related("source_archive")
            .first()
        )
        try:
            body = bytes(stored.source_archive.body) if stored else read()
            if not body:
                return None
            result = qualifies(body)
        except (
            TypeError,
            ValueError,
            UnicodeError,
            KeyError,
            httpx.HTTPError,
            TimeoutError,
        ):
            return None
        if not result:
            return None
        if stored:
            archive = stored.source_archive
        else:
            with transaction.atomic():
                # Evidence is immutable once written: take the dossier row lock and
                # confirm it is still unmerged and unbound before adding a claim.
                dossier = models.EventDossier.objects.select_for_update().get(
                    pk=self.anchor.event_dossier_source.event_dossier_id
                )
                if dossier.merged_into_id or binding_review(dossier):
                    return None
                archive = archive_document(
                    body, encoding="decoded-body-v1", media_type=kind
                )
                add_claim(
                    self.anchor.event_dossier_source_id,
                    claim_kind="release_context",
                    scope_key=self.scope,
                    assertion_text="Source document retained for model publisher verification",
                    source_excerpt=url,
                    source_locator=url,
                    source_archive_id=archive.pk,
                    extraction_version=VERSION,
                )
            self.progress = True
        self.archives[url] = archive.pk
        return result


def recover_native_publisher_model(anchor, finding, budget):
    from core.classified_product_releases import read_publication_findings
    from core.event_dossiers import add_claim
    from core.product_release_acquisition import queue_after_commit
    from core.release_catalog_discovery import catalog_document

    post = anchor.event_dossier_source.post
    lead = reported_open_model(post, finding)
    if not lead or not budget.remaining or saved_named_repository(anchor, finding):
        return False
    issuer, _ = lead
    name = finding["observed_name"]
    proof = _PrimaryEvidence(anchor)
    catalog = OPENROUTER_MODELS_URL
    repo = proof.fetch(
        catalog,
        "application/json",
        lambda: catalog_document(budget, catalog, {"offset": 0, "limit": 1000}),
        lambda raw: catalog_named_repository(json.loads(raw), lead, post.created_at),
    )
    if not repo:
        return proof.continue_after_progress()

    def native():
        result = hf_model_metadata(repo, budget) if budget.remaining else None
        return result[0] if result else None

    payload = proof.fetch(
        HUB + "/api/models/" + repo,
        "application/json",
        native,
        lambda b: validated_hf_model_payload(repo, b),
    )
    if not payload:
        return proof.continue_after_progress()
    _, record, created = payload
    if (
        record.get("author") != repo.partition("/")[0]
        or record.get("id") != repo
        or record.get("pipeline_tag") != "text-generation"
        or record.get("gated") not in (None, False)
        or created > post.created_at
        or not re.fullmatch("[0-9a-f]{40}", str(record.get("sha", "")))
    ):
        return False
    card_url = f"{HUB}/{repo}/raw/{record['sha']}/README.md"
    urls = proof.fetch(
        card_url,
        "text/plain",
        lambda: _document(card_url, budget, MAX, {"text/plain", "text/markdown"}),
        lambda b: card_publications(b.decode("utf-8-sig"), issuer, name),
    )
    if not urls:
        return proof.continue_after_progress()
    docs, article = urls
    if not proof.fetch(
        docs,
        "text/html",
        lambda: _document(docs, budget, MAX, {"text/html"}),
        lambda b: documentation_agrees(b, docs, name, repo, article),
    ):
        return proof.continue_after_progress()
    release = proof.fetch(
        article,
        "text/html",
        lambda: _document(article, budget, 4 * MAX, {"text/html"}),
        lambda b: published_release(b, article, name, repo, post.created_at),
    )
    if not release:
        return proof.continue_after_progress()
    title, published = release
    with transaction.atomic():
        dossier = models.EventDossier.objects.select_for_update().get(
            pk=anchor.event_dossier_source.event_dossier_id
        )
        current = models.Post.objects.select_for_update().get(pk=post.pk)
        if (
            binding_review(dossier)
            or dossier.merged_into_id
            or reported_open_model(current, finding) != lead
            or not any(
                row["anchor_claim_id"] == str(anchor.pk) and row["finding"] == finding
                for row in read_publication_findings(current.pk) or ()
            )
        ):
            return False
        if saved_named_repository(anchor, finding):
            return False
        add_claim(
            anchor.event_dossier_source_id,
            claim_kind="release_context",
            scope_key=_scope(anchor),
            assertion_text=name,
            source_excerpt=repo,
            source_locator=catalog,
            source_archive_id=proof.archives[catalog],
            extraction_version=VERSION,
        )
        add_claim(
            anchor.event_dossier_source_id,
            claim_kind="announcement",
            scope_key="native-model-launch:" + finding["finding_key"],
            assertion_text=title,
            source_excerpt=title,
            source_locator=article,
            source_archive_id=proof.archives[article],
            extraction_version=VERSION,
            effective_at=published,
            effective_precision="datetime",
        )
        queue_after_commit(anchor.pk, exact_only=True)
    return True
