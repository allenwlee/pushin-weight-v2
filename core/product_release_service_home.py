"""Identify a selected network or service through its own website and an independently verified publisher repository."""

import re
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid5

from django.utils.dateparse import parse_datetime

from core.github_metadata_client import NAME, GitHubMetadataClient
from core.release_publisher_recovery import _ArticlePage, _fetch_publisher_html


def _same_text(left, right):
    return isinstance(left, str) and left.casefold() == right.casefold()


def _root_host(value, *, insecure=False):
    if not isinstance(value, str) or len(value) > 2048:
        return None
    try:
        url = urlsplit(value)
        if (url.scheme not in ({"http", "https"} if insecure else {"https"}) or not url.hostname
                or url.username or url.password or url.port not in (None, 80 if url.scheme == "http" else 443)
                or url.path not in ("", "/") or url.query or url.fragment):
            return None
        return url.hostname
    except ValueError:
        return None


def source_service_root(post, finding, links):
    """A root URL must occur in this source and refer to the particular selected name."""
    if len(links) != 1:
        return None
    token, url = next(iter(links.items()))
    name = finding["observed_name"]
    host = _root_host(url, insecure=True)
    if not isinstance(name, str) or not name or not host or name.casefold() != host.removeprefix("www.").partition(".")[0]:
        return None
    entities = post.entities if isinstance(post.entities, dict) else {}
    if not any(isinstance(link, dict) and link.get("url") == token and
               (link.get("expanded_url") or link.get("unwound_url")) == url for link in entities.get("urls") or ()):
        return None
    from core.classified_product_releases import _saved_locator

    locator = _saved_locator(post)
    for assertion in finding.get("assertions") or ():
        excerpt = assertion.get("source_excerpt") if isinstance(assertion, dict) else None
        if (isinstance(excerpt, str) and excerpt and assertion.get("source_locator") == locator and excerpt in post.text
                and re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", excerpt, re.IGNORECASE)):
            return url
    return None


class _ServicePage(_ArticlePage):
    def __init__(self):
        super().__init__()
        self.fields = {}

    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        a = dict(attrs)
        if tag == "link" and "canonical" in (a.get("rel") or "").casefold().split():
            self.fields.setdefault("canonical", set()).add(a.get("href"))
        if tag == "meta" and (key := a.get("property")) in {"og:site_name", "og:url", "og:description"}:
            self.fields.setdefault(key, set()).add(a.get("content"))


def _creator_repository(body, name, host):
    page = _ServicePage()
    try:
        page.feed(body.decode("utf-8-sig"))
        page.close()
    except (UnicodeError, ValueError, AssertionError, RecursionError):
        return None
    if any(len(page.fields.get(k, ())) != 1 for k in ("canonical", "og:url", "og:site_name", "og:description")):
        return None
    fields = {k: next(iter(v)) for k, v in page.fields.items()}
    if not all(isinstance(value, str) for value in fields.values()):
        return None
    apps = [row for row in page.documents if isinstance(row, dict) and row.get("@type") == "SoftwareApplication"]
    if (len(apps) != 1 or _root_host(fields["canonical"]) != host or _root_host(fields["og:url"]) != host
            or fields["og:site_name"].casefold() != name.casefold()):
        return None
    app = apps[0]
    creator = app.get("creator")
    if (not isinstance(app.get("name"), str) or app["name"].casefold() != name.casefold()
            or _root_host(app.get("url")) != host or not isinstance(creator, dict)
            or creator.get("@type") != "Organization" or _root_host(creator.get("url")) != host
            or not isinstance(creator.get("name"), str) or not isinstance(creator.get("sameAs"), list)):
        return None
    repositories = set()
    for link in creator["sameAs"]:
        if not isinstance(link, str) or link not in page.links:
            continue
        match = re.fullmatch(rf"https://github\.com/({NAME})/({NAME})/?", link)
        if match and match[1].casefold() == creator["name"].casefold() and match[2].casefold() == name.casefold():
            repositories.add((match[1], match[2]))
    description = fields["og:description"].strip()
    if len(repositories) != 1 or not 0 < len(description) <= 1200 or not re.search(
        rf"(?<![\w-]){re.escape(name)}(?![\w-])", description, re.IGNORECASE
    ):
        return None
    return next(iter(repositories)), description


def verified_service_home(url, finding, budget, *, source_time):
    from core.product_release_project_evidence import VerifiedProject

    host = _root_host(url, insecure=True)
    if not host or not source_time:
        return None
    requests = 2 if urlsplit(url).scheme == "http" else 1
    if budget.remaining < requests + 1 or not budget.client:
        return None
    response = _fetch_publisher_html(url, budget, requests)
    if (not response or _root_host(response[1]) != host
            or response[2].partition(";")[0].strip().lower() != "text/html"):
        return None
    name = finding["observed_name"]
    declaration = _creator_repository(response[0], name, host)
    if not declaration:
        return None
    (owner, slug), description = declaration
    client = GitHubMetadataClient(budget)
    locator = client.repo_url(owner + "/" + slug)
    detail = client.get(locator, retain_body=True, read_pagination=False)
    if detail.status != 200 or detail.url != locator or not detail.body or not isinstance(detail.payload, dict):
        return None
    repo = detail.payload
    publisher = repo.get("owner")
    full_name = repo.get("full_name")
    website = "https://" + host + "/"
    try:
        created = parse_datetime(repo["created_at"]) if isinstance(repo.get("created_at"), str) else None
    except ValueError:
        return None
    if not created or created.tzinfo is None or created > source_time:
        return None
    if (not isinstance(publisher, dict) or publisher.get("type") != "Organization"
            or type(publisher.get("id")) is not int or publisher["id"] <= 0
            or not _same_text(publisher.get("login"), owner)
            or not _same_text(publisher.get("html_url"), f"https://github.com/{owner}")
            or type(repo.get("id")) is not int or repo["id"] <= 0 or not isinstance(full_name, str)
            or full_name.casefold() != f"{owner}/{slug}".casefold() or repo.get("url") != locator
            or not _same_text(repo.get("html_url"), f"https://github.com/{full_name}")
            or repo.get("fork") is not False or repo.get("private") is not False
            or repo.get("archived") is not False or _root_host(repo.get("homepage")) != host
            or not isinstance(repo.get("description"), str) or not 0 < len(repo["description"]) <= 1200
            or not re.match(rf"^{re.escape(name)}(?![\w-])", repo["description"], re.IGNORECASE)):
        return None
    # The deployed service has a canonical homepage. Its publisher's source repository
    # corroborates identity and must not turn a desktop client or code package into the service.
    return VerifiedProject(uuid5(NAMESPACE_URL, website), name, website, description,
                           response[0], "text/html", repository_evidence=(locator, detail.body, repo["description"]))
