"""The released software identified by an author's code link, separate from the preprint."""

import json
import re
from dataclasses import replace
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser

from core.github_metadata_client import NAME
from core.linked_release_reports import preprint_software_passages


def record_plugin_host(identity, anchor, finding, post, identifier):
    from core.collection_capture import read_document
    from core.event_dossiers import add_claim
    from core.measurement_taxonomy import digest
    from core.product_release_project_evidence import VERSION, _scope
    from core.product_vocabulary import relationship_type_id

    source = anchor.event_dossier_source
    if not source.claims.filter(scope_key="project-publication:" + _scope(anchor),
                                reported_product_id=identity.reported_product_id,
                                source_locator="https://arxiv.org/abs/" + identifier).exists():
        return False
    scope = f"pulse-relationship-v1:{finding['finding_key']}:{digest(['native-plugin-host', str(identity.pk)])}"
    if source.claims.filter(scope_key=scope).exists():
        return False
    description = read_document(identity.source_archive).get("description")
    if not isinstance(description, str):
        return False
    # A project can list many supported tools. Only the native project's
    # explicit self-description and the reporting source can name this host.
    match = re.match(r"^(?:an?\s+)?([A-Za-z][A-Za-z0-9_.+-]{1,60})\s+plug-?in\s*[:—-]", description, re.IGNORECASE)
    if not match:
        return False
    host = match[1]
    if not re.search(r"(?<![A-Za-z0-9_-])" + re.escape(host) + r"(?:\s+plug-?in\b|\s*(?:插件|プラグイン))", post.text, re.IGNORECASE):
        return False
    add_claim(source.pk, claim_kind="release_context", scope_key=scope,
              assertion_text=f"The released software integrates with {host} through its plugin",
              source_excerpt=description, source_locator=identity.source_locator, source_archive_id=identity.source_archive_id,
              extraction_version=VERSION, reported_product_id=identity.reported_product_id,
              reported_relationship_type_id=relationship_type_id("integrates_with"), related_offering_name=host)
    return True


class AuthorMetadata(HTMLParser):
    def __init__(self):
        super().__init__()
        self.fields = {}
        self.canonical = set()
        self.projects = set()
        self.comment = None
        self.history = []
        self.in_history = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "div" and "submission-history" in attrs.get("class", "").split():
            self.in_history = True
        if tag == "meta":
            k = attrs.get("name") or attrs.get("property")
            if k in {
                "citation_arxiv_id",
                "citation_title",
                "citation_abstract",
                "citation_author",
                "og:url",
            } and attrs.get("content"):
                self.fields.setdefault(k, set()).add(attrs["content"])
        if tag == "link" and attrs.get("rel") == "canonical":
            self.canonical.add(attrs.get("href"))
        if tag == "td" and "comments" in attrs.get("class", "").split():
            self.comment = ""
        if tag == "a" and self.comment is not None:
            # Comments belong to the authors. A GitHub comparison or citation in
            # the abstract or bibliography cannot substitute for their Code link.
            label = re.search(
                r"(?:^|[.;]\s+)(?:source\s+code|code|implementation)\s*:\s*$",
                self.comment,
                re.IGNORECASE,
            )
            if label:
                self.projects.add(attrs.get("href") or "")
            self.comment = ""

    def handle_data(self, text):
        if self.comment is not None:
            self.comment += text
        if self.in_history:
            self.history.append(text)

    def handle_endtag(self, tag):
        if tag == "td":
            self.comment = None
        if tag == "div":
            self.in_history = False

    def project(self, identifier, as_of):
        base = re.sub(r"v[1-9][0-9]*$", "", identifier)
        origin = "https://arxiv.org/abs/" + base
        versions = self.fields.get("og:url", ())
        if (
            self.canonical != {origin}
            or self.fields.get("citation_arxiv_id") != {base}
            or len(self.fields.get("citation_title", ())) != 1
            or not self.fields.get("citation_author")
            or len(self.fields.get("citation_abstract", ())) != 1
            or len(versions) != 1
            or len(self.projects) != 1
        ):
            return None
        version = next(iter(versions))
        if not re.fullmatch(re.escape(origin) + r"(?:v[1-9][0-9]*)?", version) or (
            identifier != base and version != "https://arxiv.org/abs/" + identifier
        ):
            return None
        history = "".join(self.history)
        revision = version.removeprefix(origin)
        if not revision:
            revisions = set(re.findall(r"\[(v[1-9][0-9]*)\]", history))
            if len(revisions) != 1:
                return None
            revision = revisions.pop()
        dates = re.findall(
            rf"\[{revision}\]\s*(\w{{3}}, \d{{1,2}} \w{{3}} \d{{4}} \d{{2}}:\d{{2}}:\d{{2}} UTC)",
            history,
        )
        if len(dates) != 1:
            return None
        try:
            if parsedate_to_datetime(dates[0]) > as_of:
                return None
        except (TypeError, ValueError, OverflowError):
            return None
        target = re.fullmatch(
            rf"https://github\.com/({NAME})/({NAME})/?", next(iter(self.projects))
        )
        if not target or any(s in {".", ".."} for s in target.groups()):
            return None
        return "/".join(target.groups())


def _terms(text):
    # The author and the repository owner must agree about the implementation,
    # independently of an incidental tool/model named in the reporting Post.
    generic = {
        "a",
        "an",
        "the",
        "for",
        "from",
        "with",
        "and",
        "code",
        "source",
        "open",
        "native",
        "kernel",
        "plugin",
        "compiler",
        "implementation",
        "driver",
        "package",
        "model",
        "library",
        "project",
        "toolkit",
    }
    return {
        x.casefold()
        for x in re.findall(
            r"[A-Za-z][A-Za-z0-9]{1,24}|[0-9]+[- ]bit", text, re.IGNORECASE
        )
    } - generic


def verified_preprint_project(selected, post, finding, budget):
    from django.utils.dateparse import parse_datetime

    from core.product_release_project_evidence import github_project
    from core.release_publisher_recovery import _fetch_publisher_html

    _, identifier, _ = selected
    name = finding["observed_name"]
    if budget.remaining < 2 or not preprint_software_passages(post.text, name):
        return None
    url = "https://arxiv.org/abs/" + identifier
    response = _fetch_publisher_html(url, budget, 1, max_bytes=256 * 1024)
    if (
        not response
        or response[1] != url
        or response[2].partition(";")[0].lower() != "text/html"
    ):
        return None
    paper = AuthorMetadata()
    paper.feed(response[0].decode("utf-8", errors="replace"))
    repo = paper.project(identifier, post.created_at)
    if not repo:
        return None
    project = github_project(("repository", repo, ""), post, budget)
    if not project:
        return None
    native = json.loads(project.response_body)
    description = native.get("description")
    created = parse_datetime(str(native.get("created_at", "")))
    if (
        not isinstance(description, str)
        or not description
        or not created
        or not created.tzinfo
        or created > post.created_at
    ):
        return None
    paper_terms = _terms(
        " ".join(
            next(iter(paper.fields[k])) for k in ("citation_title", "citation_abstract")
        )
    )
    matching = (
        paper_terms & _terms(description + " " + native["name"]) & _terms(post.text)
    )
    if not (_terms(name) & matching) or len(matching) < 3:
        return None
    return replace(
        project, publication_evidence=(url, response[0], next(iter(paper.projects)))
    )
