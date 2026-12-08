"""Separate a publisher's currently available model preview from its announced weights release."""

import calendar
import re
from urllib.parse import urlsplit

from django.db import transaction

from core.event_dossiers import binding_review
from core.product_release_findings import (
    MODEL_CATEGORIES,
    release_source_sentences,
    source_reference_links,
)
from core.product_release_host_accounts import HostProfiles
from core.product_release_publisher_articles import _WEB_PLATFORMS, _Article
from core.release_publisher_recovery import _fetch_publisher_html, _host

VERSION = "pulse-model-preview-article-v1"
_MONTHS = {month.casefold(): n for n, month in enumerate(calendar.month_name) if month}
_WEIGHTS = re.compile(
    r"\b(?:open[- ]weights|(?:model )?weights)\b[^.!?]{0,40}?\b(?:planned for|will be released in|will (?:be )?(?:available|published) in)\s+("
    + "|".join(_MONTHS)
    + r")\s+(20[0-9]{2})\b",
    re.IGNORECASE,
)


def preview_statement(body, name, source_month, as_of):
    """The same paragraph must identify this model, affirm its preview and date its separate weights."""
    article = _Article()
    article.feed(body.decode("utf-8", errors="replace"))
    model = re.compile(r"(?<![\w-])" + re.escape(name) + r"(?![\w-])", re.IGNORECASE)
    matches = set()
    month, year = source_month
    for line, _ in article.rows:
        if not model.search(line) or not re.search(r"\bmodel\b", line, re.IGNORECASE):
            continue
        preview = [
            s
            for s in release_source_sentences(line)
            if model.search(s)
            and re.search(
                r"\bis (?:now |currently )?available (?:as|in) (?:an? )?(?:early |public |limited )?preview\b",
                s,
                re.IGNORECASE,
            )
        ]
        future = [
            (m, s) for s in release_source_sentences(line) for m in _WEIGHTS.finditer(s)
        ]
        if len(preview) != 1 or len(future) != 1:
            continue
        match, weights = future[0]
        if (_MONTHS[match[1].casefold()], int(match[2])) == (month, year) and (
            year,
            month,
        ) > (as_of.year, as_of.month):
            matches.add((preview[0], weights, year, month))
    if len(matches) != 1 or len(set(article.canonical)) != 1:
        return None
    return next(iter(article.canonical)), next(iter(matches))


def _publisher_accounts(brand):
    from core.models import BrandAccount, BrandCompany, CompanyAccount

    companies = list(
        BrandCompany.objects.filter(brand=brand).values_list("company_id", flat=True)[
            :2
        ]
    )
    if len(companies) != 1:
        return None
    accounts = CompanyAccount.objects.filter(
        company_id=companies[0], role_id="official"
    ).exclude(ownership_confirmed=False)
    hubs = list(
        accounts.filter(account__data_source_id="hf").select_related("account")[:2]
    )
    social = list(
        accounts.filter(
            account__data_source_id="x",
            account_id__in=BrandAccount.objects.filter(
                brand=brand, role_id="official"
            ).values("account_id"),
        ).select_related("account")[:2]
    )
    if len(hubs) != 1 or len(social) != 1:
        return None
    hub, account = hubs[0].account, social[0].account
    if (
        not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", hub.external_identifier or ""
        )
        or not (account.external_identifier or "").isdecimal()
        or not account.normalized_handle
        or CompanyAccount.objects.filter(account__in=[hub, account])
        .exclude(company_id=companies[0], role_id="official")
        .exists()
        or BrandAccount.objects.filter(account=account)
        .exclude(brand=brand, role_id="official")
        .exists()
    ):
        return None
    return hub, account


def recover_preview_article(anchor, finding, budget):
    from core import models
    from core.classified_product_releases import read_publication_findings
    from core.collection_capture import archive_document
    from core.event_dossiers import add_claim
    from core.official_company_hf import ProfileLinks
    from core.product_identity import _resolved_anchor_product

    source = anchor.event_dossier_source
    post = source.post
    name = finding.get("observed_name")
    if (
        not post
        or post.is_retweet
        or not post.created_at
        or not finding.get("brand_id")
        or finding.get("category") not in MODEL_CATEGORIES
        or not name
        or name.casefold() not in post.text.casefold()
        or "preview" not in post.text.casefold()
        or not (matched := _WEIGHTS.search(post.text))
    ):
        return False
    links = set(source_reference_links(post.text, post.entities).values())
    if len(links) != 1:
        return False
    url = links.pop()
    host = _host(url)
    if (
        not host
        or host in _WEB_PLATFORMS
        or urlsplit(url).scheme != "https"
        or urlsplit(url).path in ("", "/")
    ):
        return False
    scope = "pulse-preview-article:" + finding["finding_key"]
    if source.claims.filter(scope_key=scope).exists():
        return False
    if budget.remaining < 3:
        return False
    product_id = _resolved_anchor_product(anchor, source.event_dossier)
    product = models.Product.objects.filter(
        pk=product_id,
        brand_id=finding["brand_id"],
        product_type__code__in=MODEL_CATEGORIES,
    ).first()
    if not product or not (accounts := _publisher_accounts(product.brand)):
        return False
    hub, account = accounts
    if product.publisher_account_id not in (None, account.pk):
        return False
    profile_url = "https://huggingface.co/" + hub.external_identifier
    profile = _fetch_publisher_html(profile_url, budget, 1, max_bytes=2_000_000)
    if (
        not profile
        or profile[1] != profile_url
        or profile[2].partition(";")[0] != "text/html"
    ):
        return False
    declared = ProfileLinks()
    declared.feed(profile[0].decode("utf-8", errors="replace"))
    websites = {
        link
        for link in declared.urls
        if _host(link) == host and urlsplit(link).path in ("", "/")
    }
    if len(websites) != 1:
        return False
    article = _fetch_publisher_html(url, budget, 2, max_bytes=1_048_576)
    if (
        not article
        or article[1].rstrip("/") != url.rstrip("/")
        or article[2].partition(";")[0] != "text/html"
    ):
        return False
    body, canonical, _ = article
    reported_month = (_MONTHS[matched[1].casefold()], int(matched[2]))
    facts = preview_statement(body, name, reported_month, post.created_at)
    footer = HostProfiles()
    footer.feed(body.decode("utf-8", errors="replace"))
    if (
        not facts
        or facts[0] != canonical
        or set(footer.profiles) != {account.normalized_handle}
    ):
        return False
    preview, future, year, month = facts[1]
    with transaction.atomic():
        event = models.EventDossier.objects.select_for_update().get(
            pk=source.event_dossier_id
        )
        product = models.Product.objects.select_for_update().get(pk=product.pk)
        if (
            binding_review(event)
            or event.merged_into_id
            or product.brand_id != finding["brand_id"]
            or product.publisher_account_id not in (None, account.pk)
            or source.claims.filter(scope_key=scope).exists()
            or _resolved_anchor_product(anchor, event) != product.pk
            or _publisher_accounts(product.brand) != accounts
            or not any(
                r["anchor_claim_id"] == str(anchor.pk)
                for r in read_publication_findings(post.pk) or ()
            )
        ):
            return False
        stored = archive_document(
            body,
            encoding="decoded-body-v1",
            media_type="text/html",
            capture_kind="release_document",
        )
        profile_archive = archive_document(
            profile[0],
            encoding="decoded-body-v1",
            media_type="text/html",
            capture_kind="release_document",
        )
        common = {
            "source_locator": canonical,
            "source_archive_id": stored.pk,
            "extraction_version": VERSION,
            "reported_product_id": product.pk,
            "reported_brand_id": product.brand_id,
        }
        add_claim(
            source.pk,
            claim_kind="availability",
            scope_key=scope,
            assertion_text=preview,
            source_excerpt=preview,
            release_maturity_id=models.ReleaseMaturity.objects.get(code="preview").pk,
            **common,
        )
        add_claim(
            source.pk,
            claim_kind="announcement",
            scope_key=scope + ":weights",
            assertion_text=future,
            source_excerpt=future,
            access_channel="weights",
            effective_precision="month",
            effective_year=year,
            effective_month=month,
            **common,
        )
        add_claim(
            source.pk,
            claim_kind="source_ownership",
            scope_key=scope + ":publisher",
            assertion_text="The model publisher lists the cited website",
            source_excerpt=next(iter(websites)),
            source_locator=profile_url,
            source_archive_id=profile_archive.pk,
            reported_brand_id=product.brand_id,
            extraction_version=VERSION,
        )
        add_claim(
            source.pk,
            claim_kind="source_ownership",
            scope_key=scope + ":account",
            assertion_text="The publisher links its registered native account",
            source_excerpt=footer.profiles[account.normalized_handle],
            **common,
        )
        if not product.publisher_account_id:
            product.publisher_account = account
            product.save(update_fields=["publisher_account"])
    return True
