"""Resolve an offering from an exact, independently authenticated publisher article."""

import re
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit

from django.db import transaction

from core.event_dossiers import unbound_review_q
from core.measurement_taxonomy import digest
from core.product_release_findings import (
    MODEL_CATEGORIES,
    discussion_only_reason,
    source_reference_links,
)
from core.product_verification import _repo_from_hf_url

VERSION = "pulse-cited-publisher-article-v1"
_SCOPE = "pulse-cited-article:"
_WEB_PLATFORMS = {
    "github.com",
    "huggingface.co",
    "linkedin.com",
    "x.com",
    "twitter.com",
    "youtube.com",
}


class _Article(HTMLParser):
    """Keep prose blocks and the labels of their own links, excluding page chrome."""

    def __init__(self):
        super().__init__()
        self.rows = []
        self.canonical = []
        self.block = None
        self.text = []
        self.links = []
        self.link = None
        self.hidden = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if self.hidden or tag in {
            "script",
            "style",
            "template",
            "nav",
            "header",
            "footer",
            "aside",
            "noscript",
        }:
            if tag in {
                "script",
                "style",
                "template",
                "nav",
                "header",
                "footer",
                "aside",
                "noscript",
            }:
                self.hidden.append(tag)
            return
        if tag == "link" and "canonical" in (attrs.get("rel") or "").casefold().split():
            self.canonical.append(attrs.get("href"))
        if tag in {"p", "li"}:
            self.block, self.text, self.links, self.link = tag, [], [], None
        elif self.block and tag == "br":
            self.text.append(" ")
        elif self.block and tag == "a":
            self.link = (attrs.get("href") or "", [])

    def handle_data(self, data):
        if self.block and not self.hidden:
            self.text.append(data)
            if self.link is not None:
                self.link[1].append(data)

    def handle_endtag(self, tag):
        if self.hidden:
            if tag == self.hidden[-1]:
                self.hidden.pop()
            return
        if tag == "a" and self.link is not None:
            self.links.append((self.link[0], " ".join("".join(self.link[1]).split())))
            self.link = None
        if tag == self.block:
            text = " ".join("".join(self.text).split())
            if text and len(text) <= 2400:
                self.rows.append((text, self.links))
            self.block = None


def _host(url):
    from core.release_publisher_recovery import _host as checked_host

    return checked_host(url)


def official_home(profile_body, article_url, namespace):
    """A stored official account must explicitly list the publisher's own domain."""
    from core.official_company_hf import ProfileLinks

    profile = ProfileLinks()
    profile.feed(profile_body.decode("utf-8", errors="replace"))
    host = _host(article_url)
    for link in profile.urls:
        site = _host(link)
        if (
            site
            and site not in _WEB_PLATFORMS
            and namespace.casefold() in site.split(".")[:-1]
            and (host == site or host.endswith("." + site))
        ):
            return link
    return None


def _model_link(url):
    # A published tracking link can identify a target without following it.
    if _host(url) == "google.com" and urlsplit(url).path == "/url":
        values = parse_qs(urlsplit(url).query).get("q", [])
        if len(values) == 1:
            url = values[0]
    return _repo_from_hf_url(url)


def _article_action(line, publisher, name):
    literal = re.escape(name)
    owner = re.escape(publisher)
    # The publisher must be the grammatical subject of the launch, or explicitly
    # own the offering in a present-tense availability statement. Stop at this
    # clause so the neighboring variant can have an independent future date.
    action = re.compile(
        rf"^(?:(?P<announcement>{owner}\s+(?:(?:has|also|just|today)\s+){{0,2}}"
        rf"(?:introduced|launched|released|shipped|published)\s+(?:the\s+)?{literal}"
        rf"(?=$|[.,;:!?]|\s+(?:to|for|as|with|today)\b))|{owner}\s+{literal}\s+is\s+(?:now\s+(?:available|live)"
        rf"|(?:available|live)\s+now)(?=[\s.,;:!?]|$))",
        re.IGNORECASE,
    )
    first = re.split(r"[,;.!?](?:\s|$)|\s+and\s+", line, maxsplit=1)[0]
    match = action.match(first)
    if not match or re.search(r"\b(?:expected|planned|soon|tomorrow|next|will|if|later|previewed|not)\b", first, re.IGNORECASE):
        return None
    return ("announcement" if match["announcement"] else "availability", match[0])


def record_article_action(anchor, finding, product):
    from core.event_dossiers import add_claim

    proof = saved_publisher_article(anchor, finding)
    if proof and proof.reported_brand_id == product.brand_id:
        action = _article_action(proof.source_excerpt, proof.reported_brand.display_name, finding["observed_name"])
        if action:
            kind, statement = action
            add_claim(anchor.event_dossier_source_id, claim_kind=kind, scope_key="pulse-publisher-action:" + _scope(anchor),
                      assertion_text=statement, source_excerpt=statement, source_locator=proof.source_locator,
                      extraction_version=VERSION, source_archive_id=proof.source_archive_id,
                      reported_brand_id=product.brand_id, reported_product_id=product.pk)


def article_offering(page, publisher, namespace, finding):
    name = finding.get("observed_name")
    if (
        not name
        or finding.get("category") not in (*MODEL_CATEGORIES, "agent", "harness", "other")
        or finding.get("novelty")
        not in {"new_release", "historical_release", "availability_update"}
        or discussion_only_reason(finding)
    ):
        return None
    literal = re.escape(name)
    model = finding["category"] in MODEL_CATEGORIES
    exact = re.compile(rf"(?<![\w-]){literal}(?![\w-])", re.IGNORECASE)
    named_rows = [(line, links) for line, links in page.rows if exact.search(line)]
    for line, _ in named_rows:
        if not _article_action(line, publisher, name):
            continue
        # Exact link labels, not all links in a multi-offering press release.
        repos = {
            repo
            for _, links in named_rows
            for href, label in links
            if label.casefold() == name.casefold()
            and (repo := _model_link(href))
            and repo.split("/", 1)[0].casefold() == namespace.casefold()
        }
        if len(repos) > 1:
            return None
        # Generic "other" needs its own product-type evidence; a publisher can
        # also introduce people, organizations and partnerships in the same page.
        if model:
            model_type = rf"{literal}(?:\s+is|,)?\s+(?:an?\s+)?(?:(?:new|open|open-weight|language|foundation)\s+){{0,3}}model\b"
            typed = bool(repos) or any(
                re.search(model_type, row, re.IGNORECASE) for row, _ in named_rows
            )
        else:
            kind = r"(?:framework|harness|software|toolkit|benchmark suite|library|application)"
            software_type = (
                rf"(?:^|\b){literal}(?:, [^,]{{1,140}},)?\s+"
                rf"(?:(?:is|offers|provides)\s+|equips [^,.!?]{{1,60}} with\s+)"
                rf"(?:an?\s+|the\s+)?(?:new\s+)?{kind}\b"
            )
            typed = any(
                re.search(software_type, row, re.IGNORECASE) for row, _ in named_rows
            )
        if typed and (model or not repos):
            return line, next(iter(repos), None) if model else None
    return None


def _source_publisher(post):
    from core.models import BrandAccount, BrandCompany, CompanyAccount
    from core.smart_identifier import brand_label_candidates

    links = set(source_reference_links(post.text, post.entities).values())
    if len(links) != 1:
        return None
    article = links.pop()
    host = _host(article)
    if not host or host in _WEB_PLATFORMS or urlsplit(article).path in ("", "/"):
        return None
    # Host labels are discovery hints only. Require the independent site's
    # explicit profile link before accepting the article or resolving any Product.
    ownership = list(
        CompanyAccount.objects.filter(
            role_id="official",
            account__data_source_id="hf",
            account__normalized_identifier__in=host.split(".")[:-1],
        ).select_related("account")[:2]
    )
    if len(ownership) != 1 or ownership[0].ownership_confirmed is False:
        return None
    account = ownership[0].account
    if (
        CompanyAccount.objects.filter(account=account)
        .exclude(company_id=ownership[0].company_id, role_id="official")
        .exists()
    ):
        return None
    namespace = account.external_identifier
    brands = list(brand_label_candidates(ownership[0].company_id)[:2])
    if (
        len(brands) != 1
        or not brands[0].display_name
        or not namespace
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", namespace)
        or BrandCompany.objects.filter(brand=brands[0])
        .exclude(company_id=ownership[0].company_id)
        .exists()
    ):
        return None
    brand = brands[0]
    if (
        BrandAccount.objects.filter(account=account)
        .exclude(brand=brand, role_id="official")
        .exists()
    ):
        return None
    if brand.display_name.casefold() not in (post.text or "").casefold():
        return None
    return article, brand, ownership[0]


def _scope(anchor):
    return _SCOPE + digest([anchor.scope_key, str(anchor.source_archive_id)])


def saved_publisher_article(anchor, finding):
    from core.models import EventDossierClaim

    rows = list(
        EventDossierClaim.objects.filter(
            event_dossier_source=anchor.event_dossier_source,
            extraction_version=VERSION,
            scope_key=_scope(anchor),
            reported_brand__isnull=False,
            source_archive__isnull=False,
            assertion_text=finding["observed_name"],
        ).select_related("reported_brand")[:2]
    )
    return rows[0] if len(rows) == 1 else None


def recover_cited_article(anchor, finding, budget):
    from core.classified_product_releases import (
        _saved_locator,
        read_publication_findings,
    )
    from core.collection_capture import archive_document
    from core.event_dossiers import add_claim
    from core.models import EventDossier, EventDossierClaim, Product
    from core.product_identity import resolve_saved_release_finding
    from core.release_publisher_recovery import _fetch_publisher_html

    post = anchor.event_dossier_source.post
    if not post or not post.text or post.is_retweet or not finding.get("observed_name"):
        return False
    source = _source_publisher(post)
    if source is None:
        return False
    url, brand, ownership = source
    namespace = ownership.account.external_identifier
    profile_url = "https://huggingface.co/" + namespace
    evidence_key = "pulse-publisher-doc:" + digest([post.pk, url, namespace])
    if saved_publisher_article(anchor, finding):
        return False
    saved = EventDossierClaim.objects.filter(
        event_dossier_source__post=post,
        extraction_version=VERSION,
        scope_key=evidence_key,
        source_locator__in=(profile_url, url),
        source_archive__isnull=False,
    ).values_list("source_locator", "source_archive__body")
    bodies = {locator: bytes(body) for locator, body in saved}
    if budget.remaining < 2 - len(bodies):
        return False

    def html(endpoint, cap):
        if endpoint in bodies:
            return bodies[endpoint]
        if not budget.remaining:
            return None
        response = _fetch_publisher_html(endpoint, budget, 1, max_bytes=cap)
        if (
            response
            and response[1] == endpoint
            and response[2].partition(";")[0].lower() == "text/html"
        ):
            return response[0]
        return None

    profile = html(profile_url, 2_000_000)
    homepage = official_home(profile, url, namespace) if profile else None
    if not homepage:
        return False
    article = html(url, 1_048_576)
    if not article:
        return False
    page = _Article()
    page.feed(article.decode("utf-8", errors="replace"))
    if set(page.canonical) != {url}:
        return False
    rows = read_publication_findings(post.pk) or ()
    proofs = []
    for row in rows:
        candidate = row["finding"]
        if (
            candidate.get("brand_id") not in (None, brand.pk)
            or candidate.get("brand_candidate_id")
            or not any(
                a["source_excerpt"] in post.text
                and (candidate.get("observed_name") or "").casefold()
                in a["source_excerpt"].casefold()
                for a in candidate["assertions"]
                if a["source_locator"] == _saved_locator(post)
            )
        ):
            continue
        result = article_offering(page, brand.display_name, namespace, candidate)
        if result:
            proofs.append((row, *result))
    if not proofs:
        return False
    with transaction.atomic():
        current = {
            row["anchor_claim_id"] for row in read_publication_findings(post.pk) or ()
        }
        relevant = {row["anchor_claim_id"] for row, _, _ in proofs}
        if not relevant.issubset(current):
            return False
        targets = {
            str(row.pk): row
            for row in EventDossierClaim.objects.filter(pk__in=relevant).select_related(
                "event_dossier_source"
            )
        }
        available = set(
            EventDossier.objects.select_for_update()
            .filter(
                pk__in=[row["dossier_id"] for row, _, _ in proofs],
                merged_into__isnull=True,
            )
            .filter(unbound_review_q())
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        pending = [
            (row, line, repo)
            for row, line, repo in proofs
            if targets[row["anchor_claim_id"]].event_dossier_source.event_dossier_id
            in available
        ]
        if not pending:
            return False
        first_id = targets[pending[0][0]["anchor_claim_id"]].event_dossier_source_id
        archives = {}
        for locator, body, excerpt in (
            (profile_url, profile, homepage),
            (url, article, url),
        ):
            archived = archive_document(
                body,
                encoding="decoded-body-v1",
                media_type="text/html",
                capture_kind="release_document",
            )
            archives[locator] = archived
            if locator not in bodies:
                add_claim(
                    first_id,
                    claim_kind="release_context",
                    scope_key=evidence_key,
                    assertion_text="Cited publisher evidence",
                    source_excerpt=excerpt,
                    source_locator=locator,
                    extraction_version=VERSION,
                    source_archive_id=archived.pk,
                )
        changed = False
        for row, line, repo in pending:
            target = targets[row["anchor_claim_id"]]
            if saved_publisher_article(target, row["finding"]):
                continue
            add_claim(
                target.event_dossier_source_id,
                claim_kind="release_context",
                scope_key=_scope(target),
                assertion_text=row["finding"]["observed_name"],
                source_excerpt=line,
                source_locator=url,
                source_archive_id=archives[url].pk,
                reported_brand_id=brand.pk,
                extraction_version=VERSION,
            )
            resolved = resolve_saved_release_finding(claim_id=target.pk)
            if resolved["product_id"] and repo:
                from core.models import BrandCompany, CompanyAccount
                from core.publisher_accounts import (
                    link_brand_company,
                    register_publisher,
                )
                from core.release_provider_identity import bind_hf_publisher

                # The organization links to its site and that site links back to
                # the very same Hub owner for its own explicitly branded release.
                product = Product.objects.get(pk=resolved["product_id"])
                current_owner = CompanyAccount.objects.select_for_update().get(
                    pk=ownership.pk
                )
                if (
                    product.brand_id != brand.pk
                    or current_owner.ownership_confirmed is False
                    or current_owner.role_id != "official"
                    or BrandCompany.objects.filter(brand=brand)
                    .exclude(company_id=ownership.company_id)
                    .exists()
                ):
                    continue
                register_publisher(
                    source="hf",
                    identifier=namespace,
                    company_id=ownership.company_id,
                    confirmed=True,
                    discovered_via=url,
                )
                link_brand_company(brand=brand, company=ownership.company)
                if bind_hf_publisher(brand.pk, namespace, profile_url):
                    add_claim(
                        target.event_dossier_source_id,
                        claim_kind="release_context",
                        scope_key="official-hf-model:" + repo,
                        assertion_text=repo,
                        source_excerpt=line,
                        source_locator=url,
                        extraction_version="pulse-publisher-source-v1",
                        reported_brand_id=brand.pk,
                        reported_product_id=product.pk,
                        source_archive_id=archives[url].pk,
                    )
            changed = True
    return changed
