"""Read the current, newly marked offering on a cited public application page."""

import hashlib
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from time import monotonic
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid5

from urllib3.exceptions import HTTPError

from core.product_release_findings import finding_identity, source_reference_links

VERSION = "pulse-current-app-page-v1"
MAX_BYTES = 4 * 1024 * 1024
_INVITATION = re.compile(
    r"(?:\b(?:try|explore|open|visit|launch|access|use|check out|get started)\b|"
    r"体验|試用|试用|アクセス|試す)[^.!?\n]{0,64}[:：→]?\s*$", re.IGNORECASE,
)
_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
_HIDDEN = {"script", "style", "noscript", "template", "head", "svg"}


def _target(post):
    from core.product_release_findings import excluded_release_promotion

    if post.is_retweet or not post.text or excluded_release_promotion(post):
        return None
    links = source_reference_links(post.text, post.entities)
    if len(links) != 1:
        return None
    token, url = next(iter(links.items()))
    rows = post.entities.get("urls", ()) if isinstance(post.entities, dict) else ()
    if not isinstance(rows, list) or not any(isinstance(row, dict) and row.get("url") == token
            and (row.get("expanded_url") or row.get("unwound_url")) == url for row in rows):
        return None
    parsed = urlsplit(url)
    prefix = post.text.partition(token)[0].rpartition("\n")[2]
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.port not in (None, 443) or parsed.fragment or not parsed.path.strip("/")
            or not _INVITATION.search(prefix)):
        return None
    # An invitation to an unidentified third-party site is not a product access target.
    labels = [s for s in parsed.hostname.split(".")[:-1] if len(s) >= 3 and s not in {"www", "app"}]
    if not any(re.search(r"(?<![\w-])" + re.escape(label) + r"(?![\w-])", post.text, re.IGNORECASE) for label in labels):
        return None
    return token, url


@dataclass
class _Workspace:
    heading: bool = False
    form: bool = False
    active_tab: bool = False
    action: bool = False


@dataclass
class _Element:
    tag: str
    hidden: bool = False
    navigation: bool = False
    item: list | None = None
    main: _Workspace | None = None
    visible_shell: bool = False


class _AppPage(HTMLParser):
    """Read semantic landmarks and only the visible text of the current nav item."""

    def __init__(self):
        super().__init__()
        self.stack = []
        self.titles = []
        self.sites = set()
        self.canonicals = set()
        self.items = []
        self.workspaces = []
        self.shell_item = False
        self.styles = []
        self.decorative_badges = set()

    def handle_starttag(self, tag, attrs):
        if len(self.stack) >= 128:
            raise ValueError("Application page exceeds the markup depth bound")
        a = dict(attrs)
        parent = self.stack[-1] if self.stack else _Element("")
        style = re.sub(r"\s+", "", a.get("style") or "").lower()
        # A visible, positioned server-rendered shell can be inert while the client hydrates.
        # Its selected label is presentation evidence only. A hidden preview or template is not.
        shell = parent.visible_shell or bool(
            re.search(r"(?:^|[-_])ssr(?:[-_]|$)", a.get("id") or "", re.IGNORECASE)
            and "inert" in a and a.get("aria-hidden") == "true"
            and re.search(r"(?:^|;)position:(?:absolute|fixed)(?:;|$)", style)
            and {"width:100%", "height:100%"} <= set(style.split(";"))
            and re.search(r"(?:^|;)z-index:[1-9]\d*(?:;|$)", style)
        )
        classes = (a.get("class") or "").split()
        badge = shell and parent.item is not None and a.get("aria-hidden") == "true" and [
            label for label in classes if re.search(r"(?:^|[-_])badge(?:[-_]|$)", label, re.IGNORECASE)
        ]
        hidden = (parent.hidden or tag in _HIDDEN or "hidden" in a or {"hidden", "invisible", "sr-only"}.intersection(classes)
                  or (("inert" in a or a.get("aria-hidden") == "true") and not (shell and "inert" in a or badge))
                  or re.search(r"(?:display:none|visibility:(?:hidden|collapse)|(?:^|;)opacity:0(?:;|$))", style))
        row = _Element(tag, bool(hidden), parent.navigation or tag == "nav" or a.get("role") == "navigation",
                       parent.item, parent.main, shell)
        if tag == "title" and parent.tag == "head":
            self.titles.append([])
        if tag == "meta" and parent.tag == "head" and (a.get("property") or a.get("name")) in {"og:site_name", "application-name"}:
            self.sites.add(a.get("content") or "")
        if tag == "link" and parent.tag == "head" and "canonical" in (a.get("rel") or "").lower().split():
            self.canonicals.add(a.get("href") or "")
        if not hidden:
            if badge:
                self.decorative_badges.update(badge)
            if row.navigation and a.get("aria-current") == "page" and a.get("data-active") == "true":
                row.item = []
                self.items.append(row.item)
                self.shell_item = shell
            if tag == "main" or a.get("role") == "main":
                row.main = _Workspace()
                self.workspaces.append(row.main)
            if row.main is not None:
                if tag in {"h1", "h2"}:
                    row.main.heading = True
                if tag == "form":
                    row.main.form = True
                if tag == "button" and "disabled" not in a and a.get("aria-disabled") != "true":
                    if a.get("role") == "tab":
                        row.main.active_tab |= a.get("aria-selected") == "true" or a.get("data-state") == "active"
                    else:
                        row.main.action |= bool(a.get("aria-label") or a.get("type") == "submit")
        if tag not in _VOID:
            self.stack.append(row)

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                break

    def handle_data(self, value):
        if not self.stack:
            return
        row = self.stack[-1]
        if row.tag == "style":
            self.styles.append(value)
            return
        if not (value := " ".join(value.split())):
            return
        if row.tag == "title" and self.titles:
            self.titles[-1].append(value)
        if not row.hidden and row.item is not None:
            row.item.append(value)


@dataclass(frozen=True)
class AccessPage:
    url: str
    name: str
    excerpt: str
    inert_shell: bool
    sha256: str
    body: bytes = field(repr=False)


def read_access_page(post, body, url):
    target = _target(post)
    if not target or url != target[1] or not isinstance(body, bytes) or not (0 < len(body) <= MAX_BYTES):
        return None
    parsed = urlsplit(url)
    page = _AppPage()
    try:
        page.feed(body.decode("utf-8-sig"))
        page.close()
    except (UnicodeError, ValueError, AssertionError):
        return None
    if (len(page.items) != 1 or len(page.items[0]) != 2 or page.items[0][1].casefold() != "new"
            or len(page.workspaces) != 1 or not page.workspaces[0].heading or not page.workspaces[0].action
            or not (page.workspaces[0].form or page.workspaces[0].active_tab)):
        return None
    if len(page.decorative_badges) > 8:
        return None
    if page.decorative_badges:
        css = "\n".join(page.styles)
        rules = [rule for token in page.decorative_badges
                 for rule in re.findall(r"\." + re.escape(token) + r"\s*\{([^{}]{1,600})\}", css)]
        if (any(re.search(r"display\s*:\s*none|visibility\s*:\s*hidden", rule) for rule in rules)
                or not any(re.search(r"\b(?:background(?:-color)?\s*:|display\s*:\s*(?:inline-)?flex)", rule) for rule in rules)):
            return None
    # A canonical identifying a different tool, even on the same site, contradicts this page.
    if any(urlsplit(candidate)._replace(query="", fragment="") != parsed._replace(query="", fragment="")
           for candidate in page.canonicals):
        return None
    sites = {value.strip() for value in page.sites if value.strip()}
    if not sites and len(page.titles) == 1:
        sites.add(re.split(r"\s*[:|]\s*|\s+[–—-]\s+", " ".join(page.titles[0]), maxsplit=1)[0].strip())
    if len(sites) != 1:
        return None
    site = sites.pop()
    feature, badge = page.items[0]
    host_parts = parsed.hostname.split(".")[:-1]
    if (not site or not feature or len(site) > 80 or len(feature) > 100 or feature.casefold() == site.casefold()
            or re.sub(r"[\s-]+", "", site).casefold() not in [label.replace("-", "") for label in host_parts]):
        return None
    qualified = site + " " + feature
    match = re.search(r"(?<![\w-])" + re.escape(qualified) + r"(?![\w-])", post.text, re.IGNORECASE)
    if not match:
        return None
    return AccessPage(url, match[0], feature + " " + badge, page.shell_item, hashlib.sha256(body).hexdigest(), body)


def collect_cited_access_pages(tweets, posts, *, seconds=8, max_requests=2):
    from core.staff_assets.public_fetch import fetch_before_deadline

    deadline = monotonic() + min(seconds, 8)
    remaining = min(max_requests, 2)
    for tweet in tweets:
        if remaining <= 0 or monotonic() >= deadline:
            break
        post = posts[tweet["tweet_id"]]
        if not (target := _target(post)):
            continue
        remaining -= 1
        _, url = target
        try:
            body, final, mime = fetch_before_deadline(url, max_bytes=MAX_BYTES, max_requests=1, deadline=deadline)
            if (final == url and mime.partition(";")[0].strip().lower() == "text/html"
                    and (page := read_access_page(post, body, final))):
                tweet["_cited_access_page"] = page
        except (ValueError, OSError, HTTPError):
            continue


def with_access_finding(post, page, findings, *, limit):
    """Add source-side context and identify the separate first-party certificate."""
    from core.classified_product_releases import _saved_locator

    target = _target(post) if isinstance(page, AccessPage) else None
    if not target or target[1] != page.url or not (locator := _saved_locator(post)):
        return findings
    existing = [f for f in findings if (f.get("observed_name") or "").casefold() == page.name.casefold()]
    marker = {"url": page.url, "sha256": page.sha256}
    if existing:
        if (len(existing) != 1 or existing[0]["category"] != "other"
                or existing[0]["novelty"] not in {"new_release", "historical_release", "availability_update"}):
            return findings
        return [{**f, "access_page": marker} if f is existing[0] else f for f in findings]
    if len(findings) >= limit:
        return findings
    # The reporter cites the tool. Its newly-available state comes from the actual HTML.
    lines = [line.strip() for line in post.text.splitlines() if page.name in line]
    if not lines:
        return findings
    excerpt = min(lines, key=len)
    if len(excerpt) > 1000:
        return findings
    assertion = {
        "claim_kind": "release_context", "assertion_text": page.name, "source_excerpt": excerpt,
        "source_locator": locator, "access_channel": None, "effective_precision": "unknown", "event_timezone": None,
        **dict.fromkeys(("effective_at", "effective_date", "effective_year", "effective_month", "not_before", "not_after")),
    }
    key = finding_identity({"kind": "post", "id": post.pk}, observed_name=page.name, version=None, variant=None,
                           assertions=[{**assertion, "source_locator": "post"}])
    finding = {
        "finding_key": key, "observed_name": page.name, "novelty": "availability_update", "category": "other",
        **dict.fromkeys(("version", "variant", "brand_id", "brand_candidate_id", "candidate_repo_id")),
        "assertions": [assertion], "access_page": marker,
    }
    return [*findings, finding]


def _stored_page(anchor, marker):
    return anchor.event_dossier_source.claims.filter(
        extraction_version=VERSION, scope_key="current-app-page:" + anchor.scope_key,
        claim_kind_reference__code="availability", source_locator=marker["url"],
        source_archive__content_sha256=marker["sha256"], source_archive__media_type="text/html",
    ).select_related("reported_product", "source_archive").first()


def record_access_page(anchor, finding, capture):
    """Write the first-party evidence once, only from a bound capture or a prior source receipt."""
    from core.collection_capture import archive_document
    from core.event_dossiers import add_claim

    post = anchor.event_dossier_source.post
    marker = finding["access_page"]
    if (not post or not isinstance(marker, dict) or set(marker) != {"url", "sha256"}
            or not isinstance(marker["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", marker["sha256"])
            or not isinstance(marker["url"], str) or not (target := _target(post)) or target[1] != marker["url"]):
        raise ValueError("Invalid cited access page")
    prior = _stored_page(anchor, marker)
    if prior and (not isinstance(capture, AccessPage) or capture.sha256 != marker["sha256"]):
        capture = read_access_page(post, bytes(prior.source_archive.body), prior.source_locator)
    if (not isinstance(capture, AccessPage) or marker != {"url": capture.url, "sha256": capture.sha256}):
        raise ValueError("No captured response for this cited access page")
    page = read_access_page(post, capture.body, capture.url)
    if not page or page != capture or page.name.casefold() != finding["observed_name"].casefold() or finding["category"] != "other":
        raise ValueError("Cited access page does not identify the named application")
    if prior:
        return prior
    archive = archive_document(page.body, encoding="decoded-body-v1", capture_kind="release_document", media_type="text/html")
    presentation = " The served view is a visually displayed, inert server-rendered presentation." if page.inert_shell else ""
    return add_claim(anchor.event_dossier_source_id, claim_kind="availability", access_channel="hosted_app",
                     scope_key="current-app-page:" + anchor.scope_key, extraction_version=VERSION,
                     assertion_text=f"The hosted access page for {page.name} displays its current entry as new." + presentation,
                     source_excerpt=page.excerpt, source_locator=page.url, source_archive_id=archive.pk)


def resolve_access_page_product(anchor, finding):
    """Materialize identity only under the resolver's reviewed/controlled identity boundary."""
    from core import models
    from core.product_release_project_evidence import (
        VerifiedProject,
        _qualified_product,
    )

    proof = _stored_page(anchor, finding["access_page"])
    if not proof:
        return None, None
    page = read_access_page(anchor.event_dossier_source.post, bytes(proof.source_archive.body), proof.source_locator)
    if not page or page.sha256 != finding["access_page"]["sha256"] or page.name.casefold() != finding["observed_name"].casefold():
        return None, None
    parsed = urlsplit(page.url)
    key = uuid5(NAMESPACE_URL, f"{parsed.scheme}://{parsed.netloc.lower()}{parsed.path}#current-app:{page.name.casefold()}")
    project = VerifiedProject(key, page.name, page.url, page.excerpt, page.body, "text/html")
    return _qualified_product(project, models.ProductType.objects.get(code="other")), proof
