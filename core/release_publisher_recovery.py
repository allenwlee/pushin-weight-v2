"""Recover the publisher of an active, model-specific release finding from its original source."""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from html.parser import HTMLParser
from urllib.parse import urlsplit

from core.product_identity_locks import hf_offering_key as _offering_key
from core.product_verification import _repo_from_hf_url


@dataclass(frozen=True)
class PublisherArticle:
    title: str
    day: date
    repo: str | None
    profile: str | None = None
    github_profile: str | None = None
    github_repo: str | None = None


class _ArticlePage(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []
        self.hf_profiles = set()
        self.github_socials = set()
        self.documents = []
        self._script = None
        self.headings = []
        self.byline_dates = []
        self._capture = None

    def handle_starttag(self, tag, attrs):
        attrs = {key: value or "" for key, value in attrs}
        classes = attrs.get("class", "").split()
        if tag == "h1" and "blog_header_title" in classes:
            self._capture = (tag, self.headings, [])
        elif tag == "div" and "resources_featured_meta-text" in classes:
            self._capture = (tag, self.byline_dates, [])
        if tag == "a" and attrs.get("href"):
            self.links.append(attrs["href"])
            if "me" in attrs.get("rel", "").casefold().split() or (
                "social-link" in classes
                and "github" in attrs.get("aria-label", "").casefold()
            ):
                self.github_socials.add(attrs["href"])
            if "me" in attrs.get("rel", "").casefold().split() or (
                "social-link" in classes
                and "hugging face" in attrs.get("aria-label", "").casefold()
            ):
                profile = _hf_profile(attrs["href"])
                if profile:
                    self.hf_profiles.add(profile)

        elif tag == "script" and attrs.get("type") == "application/ld+json":
            self._script = []

    def handle_data(self, data):
        if self._capture:
            self._capture[2].append(data)
        if self._script is not None:
            self._script.append(data)

    def handle_endtag(self, tag):
        if self._capture and self._capture[0] == tag:
            self._capture[1].append("".join(self._capture[2]).strip())
            self._capture = None
        if tag != "script" or self._script is None:
            return
        raw = "".join(self._script)
        self._script = None
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError):
            return
        entries = data if isinstance(data, list) else [data]
        for item in entries:
            if isinstance(item, dict):
                graph = item.get("@graph")
                self.documents.extend(graph if isinstance(graph, list) else [item])


def _hf_profile(url):
    """A publisher's social-profile link must point to the root of a Hub namespace."""
    from core.hf_metadata_client import NAMESPACE

    if not isinstance(url, str):
        return None
    match = re.fullmatch(r"https://huggingface\.co/([^/?#]+)/?", url, re.IGNORECASE)
    if not match or not NAMESPACE.fullmatch(match[1]):
        return None
    namespace = match[1].casefold()
    if namespace in {
        "api",
        "models",
        "datasets",
        "spaces",
        "collections",
        "docs",
        "papers",
        "organizations",
        "users",
        "settings",
        "join",
        "login",
        "pricing",
        "blog",
        "tasks",
        "learn",
        "enterprise",
        "chat",
        "buckets",
        "kernels",
    }:
        return None
    return namespace


PUBLISHER_IS_HERE = r"\s+is here(?:[!.]?$|,\s*new with\s+\w)"
_OPEN_SOURCE_VERB = r"(?:today,?\s+)?we\s+open[- ]source"


def _qualified_open_source_statement(title):
    if not re.match(_OPEN_SOURCE_VERB + r"\s", title, re.IGNORECASE):
        return True
    statement = re.split(r"(?<=[.!?])\s+", title, maxsplit=1)[0]
    return not re.search(
        r"\b(?:if|tomorrow|next (?:week|month|year)|soon|pending approval|"
        r"on (?:\d{4}-\d{2}-\d{2}|[a-z]+day|[a-z]+ \d+))\b|[?？]",
        statement, re.IGNORECASE,
    )


def _announcement_title(title, product):
    if not isinstance(title, str):
        return False
    title = unicodedata.normalize("NFKC", title).strip()
    if not _qualified_open_source_statement(title):
        return False
    product = unicodedata.normalize("NFKC", product)
    separator = r"[\s_-]+"
    literal = separator.join(
        re.escape(word) for word in re.split(separator, product) if word
    )
    verbs = r"(?:we(?:['’]re| are)?\s+)?(?:introduc(?:ing|e)|announc(?:ing|e)|releas(?:ing|ed)|launch(?:ing|ed))"
    end_of_name = r"(?=$|[,!:—]|\.(?:\s|$)|\s+(?:today|on |weights|model|is |a |[-—:]))"
    return bool(
        literal and re.match(
            rf"^(?:(?:{verbs}|{_OPEN_SOURCE_VERB})\s*[:—-]?\s+{literal}{end_of_name}"
            rf"|{literal}\s+(?:is (?:now )?(?:available|live)|launches)\b"
            rf"|{literal}{PUBLISHER_IS_HERE})",
            title, re.IGNORECASE,
        )
    )


def _model_repo(links, product, publisher_handle, *other_namespaces):
    matching = set()
    owners = {name.casefold() for name in (publisher_handle, *other_namespaces)}
    for url in links:
        repo = _repo_from_hf_url(url)
        if repo:
            owner, slug = repo.split("/")
            if owner.casefold() in owners and _offering_key(slug) == _offering_key(
                product
            ):
                matching.add(repo)
    return matching.pop() if len(matching) == 1 else None


def _confirmed_original_product(report, publisher_account, name):
    """The reporter's exact P2 edge and the original author's official Brand must agree."""
    from django.db.models import F

    from core.models import BrandAccount, PostBrandProduct

    if not publisher_account or publisher_account.data_source_id != "x":
        return None
    brands = BrandAccount.objects.filter(account=publisher_account, role_id="official").values("brand_id")
    edges = list(PostBrandProduct.objects.filter(
        post=report, product__display_name__iexact=name, brand_id=F("product__brand_id"), brand_id__in=brands
    ).select_related("product")[:2])
    return edges[0].product if len(edges) == 1 else None


def _publisher_model_repo(urls, name, handle, product):
    from core.release_provider_identity import known_hf_publisher

    namespaces = {
        repo.split("/")[0] for url in urls if (repo := _repo_from_hf_url(url))
        and _offering_key(repo.split("/")[1]) == _offering_key(name)
    }
    qualified = (
        [ns for ns in namespaces if known_hf_publisher(product, ns)]
        if product else []
    )
    return _model_repo(urls, name, handle, *qualified)


def publisher_article(body, product, handle):
    page = _ArticlePage()
    page.feed(body.decode("utf-8", errors="replace"))
    socials = {
        f"https://{host}/{handle.casefold()}" for host in ("x.com", "twitter.com")
    }
    if not any(url.rstrip("/").casefold() in socials for url in page.links):
        return None
    profile = next(iter(page.hf_profiles)) if len(page.hf_profiles) == 1 else None
    from core.release_github_identity import publisher_github_links

    repo = _model_repo(page.links, product, profile or handle)
    github_profile, github_repo = publisher_github_links(
        page.github_socials, page.links, product
    )
    if not (repo or github_profile):
        return None
    matches = set()
    for doc in page.documents:
        if not isinstance(doc, dict) or doc.get("@type") not in (
            "Article",
            "BlogPosting",
            "NewsArticle",
        ):
            continue
        title = doc.get("headline")
        if not _announcement_title(title, product):
            continue
        try:
            day = datetime.fromisoformat(doc["datePublished"]).date()
        except (ValueError, TypeError, KeyError):
            continue
        matches.add(
            PublisherArticle(title, day, repo, profile, github_profile, github_repo)
        )
    # CMS pages may put dates in the visible article byline instead of JSON-LD.
    if len(page.headings) == 1 and _announcement_title(page.headings[0], product):
        for byline in page.byline_dates:
            try:
                day = datetime.strptime(byline, "%B %d, %Y").date()  # noqa: DTZ007 - civil byline date
            except ValueError:
                continue
            matches.add(
                PublisherArticle(
                    page.headings[0], day, repo, profile, github_profile, github_repo
                )
            )
    return matches.pop() if len(matches) == 1 else None


def _publisher_post(raw, handle):
    return (
        str(raw.get("author_id") or "").isdecimal()
        and (raw.get("author_handle") or "").casefold() == handle.casefold()
        and not any(
            raw.get(k)
            for k in (
                "is_retweet",
                "is_quote",
                "quoted_status_id",
                "retweeted_status_id",
            )
        )
    )


def _original_announcement_line(raw, handle, product):
    """Return the original quoted line, including its spelling and typography."""
    if not _publisher_post(raw, handle):
        return None
    lines = [line.strip() for line in (raw.get("text") or "").splitlines() if line.strip()]
    for index, line in enumerate(lines[:2]):
        heading = re.sub(
            r"^(?:it['’]s (?:here|official)|here (?:it is|we go))[!.]+\s+",
            "", line.lstrip("🚀🎉👋 "), flags=re.IGNORECASE,
        )
        if _announcement_title(heading, product):
            return line
        # One introductory sentence may precede the heading. A quotation or
        # attribution lead-in cannot turn the next speaker's words into the author's.
        if index == 0 and (
            not line.endswith((".", "!", "?", "。", "！", "？"))
            or re.search(
                r"\b(?:according to|reported(?:ly)?|says?|said|wrote|claimed?|rumou?r)\b",
                unicodedata.normalize("NFKC", line),
                re.IGNORECASE,
            )
        ):
            break
    return None


def _original_post(raw, handle, product):
    return bool(_original_announcement_line(raw, handle, product))


def _urls(raw):
    text = raw.get("text") or ""
    urls = re.findall(r"https://[^\s<>\"']+", text)
    text_urls = set(urls)
    entities = raw.get("entities") or {}
    for obj in entities.get("urls", ()) if isinstance(entities, dict) else ():
        if (
            isinstance(obj, dict)
            and obj.get("url") in text_urls
            and isinstance(obj.get("expanded_url"), str)
        ):
            urls.append(obj["expanded_url"])
    return list(dict.fromkeys(u.rstrip(".,;!?)]}") for u in urls))


def _host(url, *, profile=False):
    if not isinstance(url, str):
        return ""
    try:
        parsed = urlsplit(url or "")
        if (
            (parsed.scheme == "https" or profile and parsed.scheme == "http")
            and not parsed.username
            and not parsed.password
            and parsed.port in (None, 443 if parsed.scheme == "https" else 80)
        ):
            return (parsed.hostname or "").casefold().removeprefix("www.")
    except ValueError:
        pass
    return ""


def _cited_publisher_status(report, finding, handle):
    """Read a single native status citation from the attributed report."""
    from core.classified_product_releases import _saved_locator

    issuer = finding.get("issuer_evidence") or {}
    name = issuer.get("observed_name") or ""
    offering = finding.get("observed_name") or ""
    excerpt = issuer.get("source_excerpt") or ""
    if (
        issuer.get("relation") != "attributed_party"
        or not name or not offering or name not in excerpt or offering not in excerpt
        or excerpt not in report.text
        or not issuer.get("source_locator") or issuer["source_locator"] != _saved_locator(report)
    ):
        return None
    citations = set()
    for url in _urls({"text": report.text, "entities": report.entities}):
        if _host(url) not in {"x.com", "twitter.com"}:
            continue
        match = re.fullmatch(
            r"/([A-Za-z0-9_]{1,15})/status/([1-9][0-9]{0,19})(?:/(?:photo|video)/[1-9][0-9]*)?/?",
            urlsplit(url).path,
        )
        if match:
            cited_handle, status_id = match[1].casefold(), match[2]
            if status_id != report.pk and cited_handle != (report.author_handle or "").casefold():
                citations.add((cited_handle, status_id))
    if len(citations) != 1:
        return None
    cited_handle, status_id = citations.pop()
    return (cited_handle, status_id) if not handle or handle.casefold() == cited_handle else None


def _issuer_article(page, product, handle, publisher, url):
    """A publisher can announce a closed model without offering downloadable weights."""
    host = _host(url)

    def same_page(value):
        if not isinstance(value, str) or _host(value) != host:
            return False
        candidate, source = urlsplit(value), urlsplit(url)
        return (candidate.path.rstrip("/"), candidate.query) == (
            source.path.rstrip("/"),
            source.query,
        )

    owner_ids = {
        doc["@id"]
        for doc in page.documents
        if isinstance(doc, dict)
        and doc.get("@type") == "Organization"
        and isinstance(doc.get("@id"), str)
        and _host(doc["@id"]) == host
        and _host(doc.get("url")) == host
        and isinstance(doc.get("name"), str)
        and doc["name"].casefold() == publisher.casefold()
    }
    if len(owner_ids) != 1 or not any(
        link.rstrip("/").casefold()
        in {f"https://x.com/{handle}", f"https://twitter.com/{handle}"}
        for link in page.links
    ):
        return None

    owner_id = next(iter(owner_ids))
    matches = set()
    for doc in page.documents:
        if not isinstance(doc, dict) or doc.get("@type") not in (
            "Article",
            "BlogPosting",
            "NewsArticle",
        ):
            continue
        owner, topics, title = (
            doc.get("publisher"),
            doc.get("about"),
            doc.get("headline"),
        )
        if not (
            isinstance(owner, dict)
            and owner.get("@id") == owner_id
            and same_page(doc.get("mainEntityOfPage"))
            and isinstance(topics, list)
            and product in topics
            and isinstance(title, str)
        ):
            continue
        # Keep the exact offering at the start of a Chinese launch headline.
        # A comparison, benchmark result or review title cannot create a release.
        chinese_launch = re.fullmatch(
            re.escape(product)
            + r"\s*(?:本地\s*)?(?:Agent\s*)?(?:模型\s*)?(?:正式)?发布[！!]?",
            title.strip(),
            re.IGNORECASE,
        )
        if not (_announcement_title(title, product) or chinese_launch):
            continue
        try:
            day = datetime.fromisoformat(doc["datePublished"]).date()
        except (TypeError, ValueError, KeyError):
            continue
        profile = next(iter(page.hf_profiles)) if len(page.hf_profiles) == 1 else None
        from core.release_github_identity import publisher_github_links

        github_links = publisher_github_links(page.github_socials, page.links, product)
        matches.add(
            PublisherArticle(
                title,
                day,
                _model_repo(page.links, product, profile or handle),
                profile,
                *github_links,
            )
        )
    return matches.pop() if len(matches) == 1 else None


def _publisher_page(raw, product, handle, budget, *, publisher_name=None):
    from urllib3.exceptions import HTTPError

    from core.product_verification import _walk_strings
    from core.staff_assets.public_fetch import fetch_before_deadline

    profile = raw.get("author_profile_bio") or {}
    profile_entities = profile.get("entities") if isinstance(profile, dict) else None
    hosts = {_host(raw.get("author_url"), profile=True)}
    for entities in (profile_entities, raw.get("author_entities")):
        if isinstance(entities, dict):
            hosts.update(
                _host(url, profile=True) for url in _walk_strings(entities.get("url"))
            )
    platforms = {
        "",
        "t.co",
        "bit.ly",
        "tinyurl.com",
        "ow.ly",
        "lnkd.in",
        "twitter.com",
        "x.com",
        "huggingface.co",
        "hf.co",
        "github.com",
        "linkedin.com",
    }
    hosts -= platforms
    publisher_label = re.sub(r"[^a-z0-9]", "", (publisher_name or "").casefold())
    articles = []
    for url in _urls(raw):
        host = _host(url)
        if host in platforms:
            continue
        if hosts:
            if host not in hosts:
                continue
        else:
            # Without a profile website, require a link from the genuine issuer
            # naming this product on a domain bearing the independently cited
            # publisher name. Only the target's own title, date, social backlink
            # and exact model link can complete the proof.
            if not (
                _original_post(raw, handle, product)
                and publisher_label
                and re.fullmatch(re.escape(publisher_label) + r"\.[a-z]{2,63}", host)
                and re.search(
                    r"(?<![a-z0-9])"
                    + re.escape(_offering_key(product))
                    + r"(?![a-z0-9])",
                    _offering_key(urlsplit(url).path),
                )
            ):
                continue
        articles.append(url)
    verify_issuer_article = False
    request_count = 1
    if not articles and publisher_label and _original_post(raw, handle, product):
        # An old post can have only its original t.co URL. Fetch a single cited
        # link with the existing bounded public reader, then verify the final
        # domain, the article's declared owner and its link back to this account.
        posted = _urls({"text": raw.get("text", "")})
        if len(posted) != 1:
            return None
        expanded = [link for link in _urls(raw) if link != posted[0]]
        if len(expanded) > 1:
            return None
        url = expanded[0] if expanded else posted[0]
        if _host(url) != "t.co" and not re.fullmatch(
            re.escape(publisher_label) + r"\.[a-z]{2,63}", _host(url)
        ):
            return None
        request_count = 3 if _host(url) == "t.co" else 1
        verify_issuer_article = True
    elif len(articles) == 1:
        url = articles[0]
    else:
        return None
    host = _host(url)
    budget.check()
    if budget.remaining < request_count:
        return None
    budget.remaining -= request_count
    cap = min(1024 * 1024, budget.max_bytes - budget.total_bytes_read)
    if cap <= 0:
        return None
    try:
        body, final, mime = fetch_before_deadline(
            url, max_bytes=cap, deadline=budget.deadline, max_requests=request_count
        )
    except (ValueError, OSError, HTTPError):
        return None
    budget.total_bytes_read += len(body)
    if _host(final) == host and "html" in mime and not verify_issuer_article:
        page = publisher_article(body, product, handle)
        if page:
            return final, page
    if publisher_label and "html" in mime:
        final_host = _host(final)
        if (hosts and final_host not in hosts) or not re.fullmatch(
            re.escape(publisher_label) + r"\.[a-z]{2,63}", final_host
        ):
            return None
        document = _ArticlePage()
        document.feed(body.decode("utf-8", errors="replace"))
        proof = _issuer_article(
            document, product, handle.casefold(), publisher_name, final
        )
        return (final, proof) if proof else None
    return None


def _metered_publisher_lookup(handle, product, budget, report_id=None, *, profile=False, period=None, status_id=None):
    """A single separately reserved X lookup in the explicitly guarded pilot window."""
    import hashlib
    import os
    from decimal import Decimal
    from pathlib import Path

    from django.db import transaction
    from requests import RequestException

    from core.models import SearchQuery
    from monitor.enrichment_budget import config_fingerprint, reserve_charge
    from monitor.staging_acceptance import MAX_RARE_TYPE_SEARCH_CREDITS
    from x_monitor.attribution import LLMCallBudgetExhausted
    from x_monitor.config import load_config
    from x_monitor.twitterapi_credentials import (
        TwitterApiCredentialPurpose,
        get_twitterapi_api_key,
    )
    from x_monitor.x_client import (
        XClient,
        XClientAuthError,
        XClientRateLimitError,
        XClientServerError,
    )

    window = os.environ.get("PULSE_STAGING_BUDGET_WINDOW_ID")
    key = get_twitterapi_api_key(TwitterApiCredentialPurpose.ON_DEMAND)
    if (
        not key
        or not window
        or os.environ.get("X_MONITOR_DEPLOYMENT_ENVIRONMENT") != "staging"
        or not re.fullmatch(r"[\w .-]{2,100}", product)
        or not re.fullmatch(r"[A-Za-z0-9_]{1,15}", handle)
    ):
        return []
    budget.check()
    timeout = min(8, budget.deadline - budget.clock())
    cfg = load_config(Path("config.yaml"))

    # Reserve a named search instruction and its cost together. A timeout or
    # process exit after dispatch still consumes the same single pilot slot.
    query = f'profile:{handle}' if profile else f'from:{handle} "{product}"'
    if status_id is not None:
        if profile or period or not re.fullmatch(r"[1-9][0-9]{0,19}", status_id):
            raise ValueError("invalid publisher status lookup")
        query = f"status:{status_id}"
    if period:
        start, end = period
        if profile or not (0 < end - start <= 7 * 86400):
            raise ValueError("invalid publisher search window")
        query = f"from:{handle} since_time:{start} until_time:{end}"
    digest = hashlib.sha256(query.casefold().encode()).hexdigest()
    query_id = f"pulse-publisher-search-v1:{window}:{digest}"
    # One deliberately selected source can retry the changed article parser
    # within this same pilot budget. The retry has its own single-use slot.
    if (
        report_id
        and os.environ.get("PULSE_STAGING_PUBLISHER_RETRY_POST_ID") == str(report_id)
        and SearchQuery.objects.filter(query_id=query_id).exists()
    ):
        query_id += ":article-v2"
    if SearchQuery.objects.filter(query_id=query_id).exists():
        return []

    @transaction.atomic
    def charge(_timeout):
        budget.check()
        _, created = SearchQuery.objects.get_or_create(
            query_id=query_id,
            defaults={"query_text": query, "plan_calls_run_id": window},
        )
        if not created:
            raise ValueError("publisher_lookup_already_reserved")
        reserve_charge(
            window_id=window,
            fingerprint=config_fingerprint(cfg),
            scope="pilot",
            cost=Decimal(MAX_RARE_TYPE_SEARCH_CREDITS) / 100_000,
            window_ceiling=Decimal(20),
        )
        budget.remaining -= 1

    cap = min(512 * 1024, budget.max_bytes - budget.total_bytes_read)
    if cap <= 0:
        return []
    api = XClient(
        api_key=key,
        provider_order=("twitterapi",),
        timeout_s=timeout,
        search_timeout_s=timeout,
        max_retries=0,
        search_max_retries=0,
        max_response_bytes=cap,
        before_request=charge,
    )
    # Charge the full allowed response allowance, including an interrupted response.
    try:
        if profile:
            return api.user_info(handle)
        if status_id is not None:
            try:
                row = api.get_posts_by_ids([status_id]).get(status_id)
            except (TypeError, ValueError):
                return []
            return [row] if row else []
        rows, _ = api.run_search(
            query, max_results=20, max_pages=1
        )
    except LLMCallBudgetExhausted as exc:
        logging.getLogger(__name__).info("Publisher lookup deferred for report %s: %s", report_id, exc)
        return []
    except (
        RequestException,
        TimeoutError,
        XClientServerError,
        XClientRateLimitError,
        XClientAuthError,
    ):
        return []
    finally:
        if api.exchanges_started:
            budget.total_bytes_read += cap
    return rows


def _search_publisher(handle, product, budget, report_id=None):
    return _metered_publisher_lookup(handle, product, budget, report_id)


def _card_account_evidence(handle, name, namespace, report, issuer, budget):
    from core.publisher_accounts import cited_x_account

    for saved, raw in _originals(handle, name.replace("-", " "), report, issuer, budget):
        if not _publisher_post(raw, handle):
            continue
        author = (saved.author_name if saved else None) or raw.get("author_name") or raw.get("author_display_name")
        repo = _model_repo(_urls(raw), name, handle, namespace)
        if author and author.casefold() == namespace.casefold() and repo:
            yield saved, raw, None

    # The publisher explicitly linked this account on its own exact model card.
    # A matching stable X profile confirms the account independently of whether
    # the historical announcement can still be found in X search.
    account = cited_x_account(report, handle)
    profile = ({"id": account.author_id, "handle": account.handle, "name": account.display_name}
               if account and account.display_name else _metered_publisher_lookup(handle, name, budget, profile=True))
    if (isinstance(profile, dict) and str(profile.get("id") or "").isascii()
            and str(profile.get("id") or "").isdigit()
            and (profile.get("handle") or "").casefold() == handle
            and _offering_key(profile.get("name") or "") == _offering_key(namespace)):
        yield None, None, profile


def _saved_publisher_post(row):
    return {
        **{
            key: getattr(row, key)
            for key in (
                "author_handle", "text", "entities", "author_url", "author_profile_bio",
                "author_entities", "is_quote", "is_retweet",
            )
        },
        "id": row.pk,
        "author_id": row.author.author_id,
        "author_display_name": row.author.display_name,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "quoted_status_id": row.quoted_status_id_id,
    }


def _cited_original(handle, status_id, product, report, issuer, now, budget):
    from django.db import transaction

    from core.models import BrandAccount, Post
    from core.publisher_accounts import _release_brand_candidates
    from monitor.cycle import _item_created_epoch, persist_x_post

    issuer_name = issuer["observed_name"]
    official_ids = list(BrandAccount.objects.filter(
        brand__in=_release_brand_candidates(issuer_name), role_id="official",
        account__data_source_id="x", account__normalized_handle=handle,
        account__author_id__isnull=False,
    ).values_list("account__author_id", flat=True).distinct()[:2])
    saved = Post.objects.filter(pk=status_id).select_related("author").first()
    if saved is not None:
        rows = [_saved_publisher_post(saved)] if saved.author_id else []
    else:
        rows = _metered_publisher_lookup(handle, product, budget, report.pk, status_id=status_id)
    cutoff = min(report.created_at, now)
    for raw in rows:
        display_name = raw.get("author_display_name") or raw.get("author_name") or ""
        # A reviewed stable account can change its display label. Attributed
        # publishers without that account evidence still need the literal label.
        issuer_matches = (
            official_ids == [str(raw.get("author_id"))] if official_ids
            else isinstance(display_name, str) and _offering_key(display_name) == _offering_key(issuer_name)
        )
        published = _item_created_epoch(raw)
        if (
            str(raw.get("id")) == status_id and _publisher_post(raw, handle)
            and issuer_matches
            and published is not None and published <= cutoff.timestamp()
        ):
            if saved is None:
                # The by-ID reservation survives this wake. Retain the source
                # before article retrieval and the publisher integration transaction.
                with transaction.atomic():
                    saved, _ = persist_x_post(raw)
                    if (
                        not saved or not saved.author_id
                        or str(saved.author.author_id) != str(raw["author_id"])
                        or not saved.created_at or saved.created_at > cutoff
                    ):
                        transaction.set_rollback(True)
                        return
            yield saved, raw
            return


def _saved_originals(handle, product, report, *, github_only=False):
    from django.db.models import F, Func, Q, TextField

    from core.models import Post
    from core.publisher_accounts import cited_x_account

    if (
        report.author_id
        and (report.author_handle or "").casefold() == handle.casefold()
    ):
        account_id = report.author_id
    else:
        account = cited_x_account(report, handle)
        if account is None:
            return
        account_id = account.pk
    # Keep the older literal search. Compare styled Unicode spellings against
    # the same account's recent posts only; the stored text remains evidence.
    rows = Post.objects.filter(author_id=account_id, created_at__lte=report.created_at).alias(
        normalized_text=Func(
            F("text"), template="NORMALIZE(%(expressions)s, NFKC)", output_field=TextField()
        )
    ).filter(
        Q(text__icontains=product)
        | Q(
            created_at__gte=report.created_at - timedelta(days=30),
            normalized_text__icontains=unicodedata.normalize("NFKC", product),
        )
    )
    if github_only:
        rows = rows.filter(
            Q(text__icontains="github.com/")
            | Q(entities__icontains="github.com/")
            | Q(author_url__icontains="github.com/")
            | Q(author_entities__icontains="github.com/")
            | Q(author_profile_bio__icontains="github.com/")
        )
    rows = rows.order_by("created_at", "pk")
    originals = {row.pk: row for row in rows.select_related("author")[:24]}
    if not github_only:
        # A publisher may quote its original launch after many earlier posts
        # already mentioned the product. Follow the native ID to the actual
        # author and timestamp. The quoting account cannot vouch for a third party.
        quotes = rows.filter(
            is_quote=True, quoted_status_id__author_id=account_id,
            quoted_status_id__created_at__lte=F("created_at"),
        ).select_related("quoted_status_id__author")[:4]
        for quote in quotes:
            parent = quote.quoted_status_id
            originals[parent.pk] = parent
    for row in sorted(originals.values(), key=lambda row: (row.created_at, row.pk)):
        raw = _saved_publisher_post(row)
        if product.casefold() in row.text.casefold() or _original_post(raw, handle, product):
            yield row, raw


def _originals(handle, product, report, issuer, budget):
    yield from _saved_originals(handle, product, report)
    if issuer.get("relation") == "attributed_party":
        yield from (
            (None, row) for row in _search_publisher(handle, product, budget, report.pk)
        )


def _announcement_effective(text, published_at):
    from core.product_release_milestones import extract_milestones

    text = unicodedata.normalize("NFKC", text)
    if not _qualified_open_source_statement(text):
        return None
    dates = {
        row.effective_date
        for row in extract_milestones(text, published_at=published_at)
        if row.kind == "source_stated_release" and row.effective_date
    }
    if len(dates) == 1 and next(iter(dates)) <= published_at.date():
        return {"effective_precision": "day", "effective_date": next(iter(dates))}
    # The time of a retrospective post cannot supply an unstated launch day.
    if dates or re.search(
        r"\b(?:on\s+(?:[A-Z][a-z]+\s+\d+|\d+)|last|yesterday|ago|previously|back in|earlier)\b",
        text,
        re.IGNORECASE,
    ):
        return None
    return {"effective_precision": "datetime", "effective_at": published_at}


def _profile_urls(raw):
    from core.product_verification import _walk_strings

    urls = [raw.get("author_url") or ""]
    profile_bio = raw.get("author_profile_bio")
    for fields in (
        raw.get("author_entities"),
        profile_bio.get("entities") if isinstance(profile_bio, dict) else None,
    ):
        if isinstance(fields, dict):
            urls.extend(_walk_strings(fields.get("url")))
    return urls


def _record_github_claim(linked, kind, path, common):
    from core.event_dossiers import add_claim
    from core.release_github_identity import GITHUB_SOURCE_VERSION

    url = "https://github.com/" + path
    add_claim(
        linked.pk,
        claim_kind="release_context",
        scope_key=f"github-{kind}:{path.casefold()}",
        assertion_text=url,
        source_excerpt=url,
        extraction_version=GITHUB_SOURCE_VERSION,
        **common,
    )


def _retain_official_github_post(
    anchor, dossier, finding, handle, now, existing_scopes
):
    """Read saved originals for this confirmed Product, independently of its HF proof or date."""
    from django.db import transaction

    from core.event_dossiers import attach_source
    from core.models import BrandAccount, EventDossier, Product
    from core.product_identity import _resolved_anchor_product
    from core.release_github_identity import publisher_github_links

    product_id = _resolved_anchor_product(anchor, dossier)
    if not product_id:
        return False
    product = Product.objects.get(pk=product_id)
    name = finding["observed_name"]
    if not product.brand_id or _offering_key(
        product.display_name or ""
    ) != _offering_key(name):
        return False
    report = anchor.event_dossier_source.post
    for saved, raw in _saved_originals(handle, name, report, github_only=True):
        if not (
            _publisher_post(raw, handle)
            and saved.created_at <= now
            and (
                _original_post(raw, handle, name)
                or (
                    saved.pk == report.pk
                    and finding["issuer_evidence"]["relation"] == "source_author"
                )
            )
        ):
            continue
        official = BrandAccount.objects.filter(
            brand_id=product.brand_id, account_id=saved.author_id, role_id="official"
        )
        if not official.exists():
            continue
        profile, repo = publisher_github_links(_profile_urls(raw), _urls(raw), name)
        candidates = [
            (kind, path)
            for kind, path in (("publisher", profile), ("repository", repo))
            if path and f"github-{kind}:{path.casefold()}" not in existing_scopes
        ]
        if not candidates:
            continue
        # A known owner for this login must be consistent with the announcing Brand.
        github_owners = BrandAccount.objects.filter(
            role_id="official",
            account__data_source_id="github",
            account__normalized_handle=(profile or repo.split("/")[0]).casefold(),
        )
        if (
            github_owners.exists()
            and not github_owners.filter(brand_id=product.brand_id).exists()
        ):
            continue
        with transaction.atomic():
            current = EventDossier.objects.select_for_update().get(pk=dossier.pk)
            if (
                current.merged_into_id
                or _resolved_anchor_product(anchor, current) != product.pk
                or not official.exists()
            ):
                return False
            if current.current_review_id:
                from core.release_chart_handoff import resolve_catalog_release

                try:
                    selected = resolve_catalog_release(current.pk, cutoff=now)
                except ValueError:
                    return False
                if (selected.product_key, selected.brand_id) != (
                    product.product_key,
                    product.brand_id,
                ):
                    return False
            linked = attach_source(dossier.pk, post_id=saved.pk)
            common = {
                "source_locator": saved.tweet_url
                or f"https://x.com/{handle}/status/{saved.pk}",
                "reported_product_id": product.pk,
                "reported_brand_id": product.brand_id,
            }
            for kind, path in candidates:
                _record_github_claim(linked, kind, path, common)
            return True
    return False


def _record_source(
    anchor, finding, source_post, raw, article, repo, now, *, budget=None, cited_status=False
):
    from django.db import transaction

    from core.classified_product_releases import (
        read_publication_findings,
        replay_saved_publisher,
    )
    from core.event_dossiers import add_claim, attach_source
    from core.models import EventDossier, EventDossierClaim, Product
    from core.product_identity import resolve_saved_release_finding
    from core.publisher_accounts import resolve_release_publisher
    from core.release_provider_identity import (
        bind_hf_model,
        bind_hf_publisher,
        lookup_release_hf_model,
    )
    from monitor.cycle import persist_x_post

    report = anchor.event_dossier_source.post
    profile_urls = _profile_urls(raw)
    profiles = {name for url in profile_urls if (name := _hf_profile(url))}
    if article and article[1].profile:
        profiles.add(article[1].profile)
    profile = next(iter(profiles)) if len(profiles) == 1 else None
    if profile and repo and profile.casefold() != repo.split("/")[0].casefold():
        # The post and the publisher article point to different owners. Keep
        # the verified profile and require fresh proof for the model repository.
        repo = None
    source_repo = repo
    payload = None
    if budget is not None and len(profiles) <= 1:
        payload = lookup_release_hf_model(
            raw, finding["observed_name"], profile, repo, budget
        )
    if payload:
        repo = payload[1]["id"]
    with transaction.atomic():
        dossier = EventDossier.objects.select_for_update().get(
            pk=anchor.event_dossier_source.event_dossier_id
        )
        if (
            dossier.merged_into_id
            or dossier.current_review_id
            or not any(
                row["anchor_claim_id"] == str(anchor.pk)
                and replay_saved_publisher(row["finding"], report) == finding
                for row in read_publication_findings(report.pk) or ()
            )
        ):
            return False
        if source_post is None:
            source_post, _ = persist_x_post(raw)
        if (
            not source_post
            or not source_post.author_id
            or not source_post.created_at
            or source_post.created_at > min(report.created_at, now)
            or (article and article[1].day > min(report.created_at, now).date())
            or (cited_status and str(source_post.author.author_id) != str(raw.get("author_id")))
        ):
            transaction.set_rollback(True)
            return False
        # An independent reporter need not know the official handle. P2 already
        # bound this announcement to one Product and its Brand; authenticate the
        # original author's native X account and its differently named HF namespace.
        linked_product = None
        if source_repo and _original_post(raw, source_post.author_handle, finding["observed_name"]):
            candidate = _confirmed_original_product(report, source_post.author, finding["observed_name"])
            if candidate and _publisher_model_repo(
                _urls(raw), finding["observed_name"], source_post.author_handle, candidate
            ) == source_repo:
                linked_product = candidate
        proof = finding
        if cited_status:
            issuer = finding["issuer_evidence"]
            proof = {**finding, "issuer_evidence": {
                **issuer, "observed_handle": source_post.author_handle,
            }}
        owner = linked_product.brand_id if linked_product else resolve_release_publisher(
            post=report,
            finding=proof,
            verified_account=source_post.author if article or repo else None,
        )
        if not owner:
            transaction.set_rollback(True)
            return False
        result = resolve_saved_release_finding(claim_id=anchor.pk)
        if not result["product_id"]:
            transaction.set_rollback(True)
            return False
        product = Product.objects.get(pk=result["product_id"])
        if product.brand_id != owner or (linked_product and product.pk != linked_product.pk):
            transaction.set_rollback(True)
            return False
        linked = attach_source(result["dossier_id"], post_id=source_post.pk)
        url = (
            source_post.tweet_url
            or f"https://x.com/{source_post.author_handle}/status/{source_post.pk}"
        )
        original_line = _original_announcement_line(raw, source_post.author_handle, finding["observed_name"])
        title = (original_line or (raw["text"] or "").strip().splitlines()[0])[:512]
        if article:
            url, page = article
            title = page.title
        common = {
            "source_locator": url,
            "reported_product_id": product.pk,
            "reported_brand_id": owner,
        }
        effective = (
            {"effective_precision": "day", "effective_date": article[1].day}
            if article
            else _announcement_effective(original_line, source_post.created_at)
            if original_line
            else None
        )
        existing_date = EventDossierClaim.objects.filter(
            event_dossier_source__event_dossier_id=result["dossier_id"],
            scope_key=f"pulse-history-v1:{product.product_key}",
            reported_product=product,
            extraction_version="pulse-historical-announcement-v1",
        )
        # A later X announcement can add a repository without establishing
        # another launch timestamp. Explicit publisher-stated days retain provenance.
        if effective and (
            article or effective.get("effective_date") or not existing_date.exists()
        ):
            add_claim(
                linked.pk,
                claim_kind="announcement",
                scope_key=f"pulse-history-v1:{product.product_key}",
                assertion_text=title,
                source_excerpt=title,
                extraction_version="pulse-historical-announcement-v1",
                **effective,
                **common,
            )
        from core.release_github_identity import publisher_github_links

        # Preserve what the authenticated publisher actually linked, even when
        # the shared HTTP budget will verify the GitHub native IDs on a later wake.
        github_profiles = list(profile_urls)
        github_repos = _urls(raw)
        if article:
            if page.github_profile:
                github_profiles.append("https://github.com/" + page.github_profile)
            if page.github_repo:
                github_repos.append("https://github.com/" + page.github_repo)
        github_profile, github_repo = publisher_github_links(
            github_profiles, github_repos, finding["observed_name"]
        )
        for kind, path in (("publisher", github_profile), ("repository", github_repo)):
            if path:
                from_article = article and path in (
                    page.github_profile,
                    page.github_repo,
                )
                source_locator = (
                    url
                    if from_article
                    else source_post.tweet_url
                    or f"https://x.com/{source_post.author_handle}/status/{source_post.pk}"
                )
                _record_github_claim(
                    linked, kind, path, {**common, "source_locator": source_locator}
                )
        profile_account = bind_hf_publisher(owner, profile, url) if profile else None
        bound = False
        if payload and (not profile or profile_account is not None):
            try:
                bound = bind_hf_model(product, payload, url, cited_repo=source_repo)
            except ValueError as exc:
                # bind_hf_model rolls back just the disputed mapping.
                logging.getLogger(__name__).info(
                    "HF model mapping deferred for product %s: %s", product.pk, exc
                )
        if repo and (source_repo or bound):
            # Preserve the publisher’s literal link when its repository has since moved.
            repo = source_repo or repo
            repo_url = f"https://huggingface.co/{repo}"
            add_claim(
                linked.pk,
                claim_kind="release_context",
                scope_key=f"official-hf-model:{repo}",
                assertion_text=repo_url,
                source_excerpt=repo_url if source_repo else repo,
                extraction_version="pulse-publisher-source-v1",
                **(
                    common
                    if source_repo
                    else {
                        **common,
                        "source_locator": "https://huggingface.co/api/models/" + repo,
                    }
                ),
            )
        return True


def _card_publisher_contact(markdown):
    """Read an explicitly self-described contact. Credits and bare links do not qualify."""
    lines = markdown.splitlines()
    contact = re.compile(
        r"\s*(?:follow us on|our (?:official )?(?:X|Twitter)(?: account)?\s*:)\s*"
        r"(?:\*\*)?\[(?:X|Twitter|@\w+)\]\(https://(?:x|twitter)\.com/([A-Za-z0-9_]{1,15})/?\)(?:\*\*)?[.!]?\s*",
        re.IGNORECASE,
    )
    handles = {
        match[1].casefold() for line in lines if (match := contact.fullmatch(line))
    }
    if len(handles) != 1:
        return None
    media = any(
        re.match(
            r"^\s*(?:an? |our |this is an? )?(?:[\w-]+ ){0,3}"
            r"(?:video|image|audio) generation model (?:based on|trained|for)\b",
            line,
            re.IGNORECASE,
        )
        and not re.match(r"^\s*(?:we |they |their |we evaluated)", line, re.IGNORECASE)
        for line in lines
    )
    return handles.pop(), "model-other" if media else None


def _reported_card_contact(anchor, report, name, budget):
    """Use the reported model URL and its publisher's pinned card before looking up X."""
    from contextlib import closing

    from core import models
    from core.product_release_hf_card import card_documents
    from core.release_provider_identity import hf_model_metadata

    urls = _urls({"text": report.text, "entities": report.entities})
    repos = {
        repo
        for url in urls
        if (repo := _repo_from_hf_url(url))
        and _offering_key(repo.split("/")[1]) == _offering_key(name)
    }
    if len(repos) != 1:
        return None
    repo = repos.pop()
    dossier_id = anchor.event_dossier_source.event_dossier_id
    from django.utils.dateparse import parse_datetime

    from core.product_release_acquisition import hf_exact_observation_documents

    captures = models.CollectionObservation.objects.filter(
        source_identifier__iexact=repo,
        run__job__dossier_claim_links__claim__event_dossier_source__event_dossier_id=dossier_id,
    )
    exact = (
        captures.filter(projection_kind="hf-release-exact-v1")
        .order_by("-observed_at")
        .first()
    )
    if exact:
        metadata, _, _ = hf_exact_observation_documents(exact)
        created = parse_datetime(str(metadata.get("createdAt", "")))
        if (
            not created
            or created.tzinfo is None
            or metadata.get("private") is not False
            or metadata.get("disabled")
        ):
            return None
        native = bytes(exact.inputs.get().input_request.archive.body), metadata, created
    else:
        native = hf_model_metadata(repo, budget)
    if (
        not native
        or str(native[1].get("author", "")).casefold()
        != repo.partition("/")[0].casefold()
    ):
        return None
    retained = (
        captures.filter(
            projection_kind="hf-release-card-v1",
            run__job__dossier_claim_links__claim__event_dossier_source__event_dossier_id=dossier_id,
        )
        .order_by("-observed_at")
        .first()
    )
    if retained:
        card, _, _ = card_documents(retained)
        markdown, revision = card["text"], card["revision"]
    else:
        revision = native[1].get("sha")
        if not isinstance(revision, str) or not re.fullmatch("[a-f0-9]{40}", revision):
            return None
        url = f"https://huggingface.co/{repo}/raw/{revision}/README.md"
        request = budget.public_request(url)
        with closing(
            budget.client.send(request, stream=True, follow_redirects=False, auth=None)
        ) as response:
            if response.status_code != 200:
                return None
            markdown = budget.response_bytes(response).decode("utf-8-sig")
    contact = _card_publisher_contact(markdown)
    if contact is None:
        return None
    handle, category = contact
    return (
        repo,
        handle,
        category,
        f"https://huggingface.co/{repo}/blob/{revision}/README.md",
        native,
        markdown,
    )


def _recover_card_owner(anchor, finding, report, budget, now):
    """An exact model card identifies a contact; the contact must independently identify the publisher."""
    from django.db import transaction

    from core import models
    from core.classified_product_releases import read_publication_findings
    from core.event_dossiers import add_claim
    from core.product_identity import register_hf_product, resolve_saved_release_finding
    from core.publisher_accounts import resolve_release_publisher
    from core.release_provider_identity import bind_hf_model
    from monitor.cycle import persist_x_post

    name = finding["observed_name"]
    lead = _reported_card_contact(anchor, report, name, budget)
    if not lead:
        return False
    repo, handle, category, locator, native, markdown = lead
    namespace = repo.partition("/")[0]
    # Record the specific card and its declared public contact, even if the X
    # search is unavailable. Do not infer a Brand or launch date from that link.
    contact_line = next(
        line
        for line in markdown.splitlines()
        if (_card_publisher_contact(line) or (None,))[0] == handle
    )
    add_claim(
        anchor.event_dossier_source_id,
        claim_kind="release_context",
        scope_key=f"hf-card-publisher:{repo.casefold()}:{handle}",
        assertion_text=f"{repo} lists @{handle} as its X contact",
        source_excerpt=contact_line,
        source_locator=locator,
        extraction_version="pulse-hf-card-publisher-v1",
    )
    issuer = {
        "relation": "attributed_party",
        "observed_name": namespace,
        "observed_handle": handle,
        "source_excerpt": name,
        "source_locator": locator,
    }
    for saved, raw, profile in _card_account_evidence(handle, name, namespace, report, issuer, budget):
        if raw and (_model_repo(_urls(raw), name, handle, namespace) or "").casefold() != repo.casefold():
            continue
        with transaction.atomic():
            d = models.EventDossier.objects.select_for_update().get(
                pk=anchor.event_dossier_source.event_dossier_id
            )
            if (
                d.current_review_id
                or d.merged_into_id
                or not any(
                    row["anchor_claim_id"] == str(anchor.pk)
                    and row["finding"] == finding
                    for row in read_publication_findings(report.pk) or ()
                )
            ):
                return False
            if profile:
                from core.account_identity import upsert_account
                from core.publisher_accounts import cited_x_account
                existing = cited_x_account(report, handle, lock=True)
                if existing and str(existing.author_id) != str(profile["id"]):
                    return False
                account = existing or upsert_account(source="x", external_identifier=str(profile["id"]), handle=profile["handle"])
                if not account.display_name:
                    account.display_name = profile["name"]
                    account.save(update_fields=["display_name"])
                original = None
            else:
                original = saved or persist_x_post(raw)[0]
                if not original.author_id or not original.created_at or original.created_at > min(report.created_at, now):
                    transaction.set_rollback(True)
                    continue
                account = original.author
            proof = {**finding, "brand_id": None, "issuer_evidence": issuer}
            owner = resolve_release_publisher(
                post=report, finding=proof, verified_account=account
            )
            if not owner:
                transaction.set_rollback(True)
                return False
            candidates = models.Product.objects.select_for_update().filter(
                brand_id=owner, display_name__iexact=name
            )
            if candidates.exclude(repo_id__iexact=repo).exists():
                transaction.set_rollback(True)
                return False
            product, _ = register_hf_product(
                repo, defaults={"display_name": name, "hf_type": "model"}
            )
            product = models.Product.objects.select_for_update().get(pk=product.pk)
            kind = category or finding["category"]
            if product.brand_id not in (
                None,
                owner,
            ) or product.product_type_code not in (None, kind):
                transaction.set_rollback(True)
                return False
            product.brand_id = owner
            product.product_type = models.ProductType.objects.get(code=kind)
            product.save(update_fields=["brand", "product_type"])
            if not bind_hf_model(product, native, locator, cited_repo=repo):
                transaction.set_rollback(True)
                return False
            models.PostBrandProduct.objects.get_or_create(
                post=report,
                brand_id=owner,
                product=product,
                defaults={
                    "observed_name": name,
                    "verification_policy_version": "pulse-hf-card-publisher-v1",
                    "source_evidence": {"card": locator, **({"publisher_post": original.pk} if original else {"publisher_account_id": str(account.author_id)})},
                },
            )
            linked = resolve_saved_release_finding(claim_id=anchor.pk)
            if linked["product_id"] != product.pk:
                transaction.set_rollback(True)
                return False
            add_claim(anchor.event_dossier_source_id, claim_kind="release_context",
                      scope_key=f"official-hf-model:{repo}", assertion_text=f"https://huggingface.co/{repo}",
                      source_excerpt=contact_line, source_locator=locator, extraction_version="pulse-publisher-source-v1",
                      reported_brand_id=owner, reported_product_id=product.pk)
            if original is None:
                return True
            from core.event_dossiers import attach_source

            source = attach_source(d.pk, post_id=original.pk)
            line = _original_announcement_line(raw, handle, name)
            if line:
                effective = _announcement_effective(line, original.created_at)
                if effective:
                    add_claim(
                        source.pk,
                        claim_kind="announcement",
                        scope_key=f"pulse-history-v1:{product.product_key}",
                        assertion_text=line,
                        source_excerpt=line,
                        source_locator=original.tweet_url,
                        extraction_version="pulse-historical-announcement-v1",
                        reported_brand_id=owner,
                        reported_product_id=product.pk,
                        **effective,
                    )
            return True
    return False


def _confirmed_card_announcement(anchor, report, finding, budget, now):
    """Recover launch timing separately from a card-confirmed Product and account."""
    from django.db import transaction

    from core import models
    from core.event_dossiers import add_claim, attach_source
    from core.publisher_accounts import only_official_x_handle
    from monitor.cycle import persist_x_post

    links = list(models.PostBrandProduct.objects.select_related("product").filter(
        post=report, observed_name=finding["observed_name"], verification_policy_version="pulse-hf-card-publisher-v1"
    )[:2])
    if len(links) != 1 or not links[0].product.repo_id:
        return False
    edge = links[0]
    product = edge.product
    handle = only_official_x_handle(edge.brand_id)
    if not handle:
        return False
    account = models.Account.objects.get(data_source_id="x", normalized_handle=handle)
    history = f"pulse-history-v1:{product.product_key}"
    dossier_id = anchor.event_dossier_source.event_dossier_id
    if models.EventDossierClaim.objects.filter(event_dossier_source__event_dossier_id=dossier_id,
                                               scope_key=history).exists():
        return False
    # Search the issuer's product stem when the punctuation or spacing of a version varies.
    # The returned announcement must still identify the exact version and stable account.
    name = finding["observed_name"]
    stem = re.sub(r"[ _-]+v?\d+(?:\.\d+)*$", "", name, flags=re.IGNORECASE)
    term = stem if len(stem) >= 4 else name
    def originals():
        yield from _originals(handle, term, report, {"relation":"attributed_party"}, budget)
        # A publisher can name the model only in a link or media, so a keyword query
        # alone misses announcements even on the verified account.
        end = int(min(report.created_at, now).timestamp()) + 1
        for raw in _metered_publisher_lookup(handle, term, budget, period=(end - 7 * 86400, end)):
            yield None, raw

    for saved, raw in originals():
        if not _publisher_post(raw, handle) or str(raw["author_id"]) != str(account.author_id):
            continue
        cited_repos = {repo.casefold() for url in _urls(raw) if (repo := _repo_from_hf_url(url))}
        if cited_repos and product.repo_id.casefold() not in cited_repos:
            continue
        line = _original_announcement_line(raw, handle, name)
        if not line:
            continue
        with transaction.atomic():
            dossier = models.EventDossier.objects.select_for_update().get(pk=dossier_id)
            if dossier.current_review_id or dossier.merged_into_id or not models.PostBrandProduct.objects.filter(
                pk=edge.pk, product=product, brand_id=edge.brand_id).exists():
                return False
            original = saved or persist_x_post(raw)[0]
            if not original.created_at or original.created_at > min(report.created_at, now):
                transaction.set_rollback(True)
                continue
            effective = _announcement_effective(line, original.created_at)
            if not effective:
                transaction.set_rollback(True)
                continue
            source = attach_source(dossier.pk, post_id=original.pk)
            add_claim(source.pk, claim_kind="announcement", scope_key=history, assertion_text=line, source_excerpt=line,
                      source_locator=original.tweet_url, reported_product_id=product.pk, reported_brand_id=edge.brand_id,
                      extraction_version="pulse-historical-announcement-v1", **effective)
            return True
    return False


def _active_recovery_anchors(dossier, claims):
    from django.db.models import Exists, OuterRef

    from core.classified_product_releases import read_publication_findings

    anchors = claims.filter(scope_key__startswith="pulse-finding-v1:")
    post_ids = dossier.sources.filter(
        Exists(anchors.filter(event_dossier_source_id=OuterRef("pk"))),
        post_id__isnull=False,
    ).values_list("post_id", flat=True)
    dossier_id = str(dossier.pk)
    active = {
        row["anchor_claim_id"]: row["finding"]
        for post_id in post_ids
        for row in read_publication_findings(post_id) or ()
        if row["dossier_id"] == dossier_id
    }
    return [
        (anchor, active[str(anchor.pk)])
        for anchor in anchors.filter(pk__in=active)
        .select_related("event_dossier_source__post").order_by("pk")[:4]
    ]


def recover_release_publisher(
    dossier, *, client, now, budget, revisit_saved_articles=False
):
    from core.classified_product_releases import replay_saved_publisher
    from core.collection_budgets import PlanningDeadline, bounded_planning
    from core.models import EventDossierClaim
    from core.product_release_findings import discussion_only_reason

    if dossier.merged_into_id or (dossier.current_review_id and revisit_saved_articles):
        return False
    claims = EventDossierClaim.objects.filter(
        event_dossier_source__event_dossier=dossier
    )
    proven_hf = claims.filter(extraction_version="pulse-publisher-source-v1").exists()
    try:
        with bounded_planning(budget) if client is not None else nullcontext():
            anchors = _active_recovery_anchors(dossier, claims)
    except PlanningDeadline:
        return False
    for anchor, finding in anchors:
        report = anchor.event_dossier_source.post
        if (
            finding["category"] not in {"model-llm", "model-other"}
            or finding["novelty"]
            not in {"new_release", "historical_release", "availability_update"}
            or discussion_only_reason(finding)
            or not report.created_at
        ):
            continue
        finding = replay_saved_publisher(finding, report)
        issuer = finding.get("issuer_evidence") or {}
        from core.product_availability_identity import reported_existing_offer
        from core.publisher_accounts import cited_company_lines, only_official_x_handle

        catalog_offer = reported_existing_offer(report, finding)
        if catalog_offer:
            catalog_product, issuer = catalog_offer
            handle = only_official_x_handle(catalog_product.brand_id)
        elif issuer.get("relation") == "source_author":
            handle = report.author_handle
        elif issuer.get("relation") == "attributed_party":
            handle = issuer.get("observed_handle")
            if not handle and finding.get("brand_id") and cited_company_lines(
                report, finding.get("observed_name"), issuer.get("observed_name"), issuer.get("source_excerpt")
            ) == {finding["brand_id"]}:
                handle = only_official_x_handle(finding["brand_id"])
        else:
            handle = None
        product = finding.get("observed_name")
        citation = _cited_publisher_status(report, finding, handle)
        if citation:
            handle, _ = citation
        if not handle and not issuer and not dossier.current_review_id and product and len(product) >= 2:
            owner_saved = not proven_hf and _recover_card_owner(anchor, finding, report, budget, now)
            if owner_saved or proven_hf:
                # A newly qualified account can supply its own announcement in
                # this pass. Preserve its identity even if the date is unavailable.
                date_saved = _confirmed_card_announcement(anchor, report, finding, budget, now)
                if date_saved or owner_saved:
                    return True
        if not handle or not product or len(product) < 2:
            if product and not handle and not dossier.current_review_id:
                from core.product_release_github_readme import recover_model_link

                if recover_model_link(dossier, product, budget):
                    return True
            continue

        histories = claims.filter(
            extraction_version="pulse-historical-announcement-v1",
            reported_product__isnull=False,
        )
        dated_sources = list(
            histories.values_list("event_dossier_source__post_id", "source_locator")
        )
        existing_dates = {post_id for post_id, _ in dated_sources}
        if not existing_dates and issuer.get("relation") == "source_author":
            from core.product_availability_identity import _weights_delivery_excerpt
            from core.product_release_pipeline import recover_prior_publisher_announcement

            if "weights" in (report.text or "").partition("\n")[0].casefold():
                confirmed = _confirmed_original_product(report, report.author, product)
                if (confirmed and _weights_delivery_excerpt(report, product, repo_id=confirmed.repo_id)
                        and recover_prior_publisher_announcement(
                            dossier=dossier, product=confirmed, finding=finding, post=report,
                        )):
                    return True
        github_scopes = set()
        if not revisit_saved_articles:
            # When another source already confirmed the Product the original may
            # still supply a later GitHub link. This path never searches X or changes dates.
            from core.release_github_identity import GITHUB_SOURCE_VERSION

            github_scopes = set(
                claims.filter(
                    extraction_version=GITHUB_SOURCE_VERSION,
                    reported_product__display_name__iexact=product,
                ).values_list("scope_key", flat=True)
            )
            if not any(
                key.startswith("github-repository:") for key in github_scopes
            ) and (
                _retain_official_github_post(
                    anchor, dossier, finding, handle, now, github_scopes
                )
            ):
                return True
            if proven_hf or dossier.current_review_id:
                continue
        verified_articles = {
            post_id
            for post_id, url in dated_sources
            if _host(url) not in ("", "x.com", "twitter.com")
        }
        fallback = None
        if citation:
            originals = _cited_original(handle, citation[1], product, report, issuer, now, budget)
        elif (existing_dates or github_scopes) and not revisit_saved_articles:
            originals = _saved_originals(handle, product, report)
        else:
            originals = _originals(handle, product, report, issuer, budget)
        for saved, raw in originals:
            if not _publisher_post(raw, handle):
                continue
            original = _original_announcement_line(raw, handle, product)
            article = None
            if revisit_saved_articles or not saved or saved.pk not in verified_articles:
                article = _publisher_page(
                    raw,
                    product,
                    handle,
                    budget,
                    publisher_name=issuer.get("observed_name"),
                )
            urls = _urls(raw)
            repo = None
            if any(_repo_from_hf_url(url) for url in urls):
                confirmed = _confirmed_original_product(report, saved.author, product) if saved else None
                if original or (
                    confirmed and saved.pk == report.pk and issuer.get("relation") == "source_author"
                ):
                    repo = _publisher_model_repo(urls, product, handle, confirmed)
            if not (original or article or repo):
                continue
            if article and article[1].repo and repo and repo != article[1].repo:
                continue
            if issuer.get("relation") == "attributed_party" and not (article or repo):
                continue
            if not (article or repo):
                if (
                    fallback is None
                    and not existing_dates
                    and saved
                    and saved.created_at
                    and original
                    and _announcement_effective(original, saved.created_at)
                ):
                    fallback = (saved, raw)
                continue
            if _record_source(
                anchor,
                finding,
                saved,
                raw,
                article,
                (article[1].repo or repo) if article else repo,
                now,
                budget=budget if client is not None else None,
                cited_status=citation is not None,
            ):
                return True
        if fallback and _record_source(
            anchor,
            finding,
            *fallback,
            None,
            None,
            now,
            budget=budget if client is not None else None,
        ):
            return True
    return False
