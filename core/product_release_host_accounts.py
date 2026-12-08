"""Affiliation of a provider integration with the host's independently identified publishing account."""

from core.event_dossiers import binding_review
import json
import re
from html.parser import HTMLParser

from django.db import IntegrityError, transaction


class HostProfiles(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_footer = False
        self.profiles = {}

    def handle_starttag(self, tag, attrs):
        if tag == "footer":
            self.in_footer = True
        if self.in_footer and tag == "a":
            href = dict(attrs).get("href") or ""
            profile = re.fullmatch(
                r"https://(?:x|twitter)\.com/([A-Za-z0-9_]{1,15})/?", href
            )
            if profile:
                self.profiles[profile[1].casefold()] = href

    def handle_endtag(self, tag):
        if tag == "footer":
            self.in_footer = False


def _read_host_status(post, handle, name, budget):
    """One original status by native ID through the existing paid-source guard."""
    from core.release_publisher_recovery import _metered_publisher_lookup

    return _metered_publisher_lookup(
        handle, name, budget, post.pk, status_id=str(post.pk)
    )


def recover_host_account(anchor, finding, budget):
    from core import models
    from core.account_identity import upsert_account
    from core.classified_product_releases import (
        _saved_locator,
        read_publication_findings,
    )
    from core.collection_capture import archive_document
    from core.event_dossiers import add_claim
    from core.product_release_project_evidence import (
        VERSION,
        _source_artifact,
        saved_project_identity,
    )
    from core.release_publisher_recovery import _status_citation

    post = anchor.event_dossier_source.post
    target = _source_artifact(post, finding) if post else None
    if not target or target[0] != "hosted":
        return False
    project = saved_project_identity(anchor, finding)
    if (
        not project
        or project.reported_product.publisher_account_id
        or project.source_locator != target[1]
    ):
        return False
    handle = (post.author_handle or "").lstrip("@").casefold()
    if (
        not handle
        or _status_citation(_saved_locator(post)) != (handle, str(post.pk))
        or post.is_retweet
    ):
        return False
    host = HostProfiles()
    host.feed(bytes(project.source_archive.body).decode("utf-8", errors="replace"))
    if set(host.profiles) != {handle}:
        return False
    source = {
        "id": str(post.pk),
        "author_handle": handle,
        "tweet_url": _saved_locator(post),
    }
    native = post.native_author_id
    if native and post.author_id:
        if (
            post.author.data_source_id != "x"
            or post.author.external_identifier != native
            or post.author.normalized_handle != handle
        ):
            return False
    else:
        if not budget.remaining:
            return False
        rows = _read_host_status(post, handle, finding["observed_name"], budget)
        if len(rows) != 1 or not isinstance(rows[0], dict):
            return False
        row = rows[0]
        if (
            str(row.get("id")) != str(post.pk)
            or _status_citation(row.get("tweet_url")) != (handle, str(post.pk))
            or (row.get("author_handle") or "").lstrip("@").casefold() != handle
            or row.get("text") != post.text
            or row.get("is_retweet") is not False
            or (native and native != row.get("author_id"))
        ):
            return False
        native = row.get("author_id")
    if not isinstance(native, str) or not re.fullmatch(r"[1-9][0-9]{0,19}", native):
        return False
    source["author_id"] = native
    with transaction.atomic():
        dossier = models.EventDossier.objects.select_for_update().get(
            pk=anchor.event_dossier_source.event_dossier_id
        )
        product = models.Product.objects.select_for_update().get(
            pk=project.reported_product_id
        )
        if (
            product.publisher_account_id
            or binding_review(dossier)
            or dossier.merged_into_id
            or not any(
                r["anchor_claim_id"] == str(anchor.pk)
                for r in read_publication_findings(post.pk) or ()
            )
        ):
            return False
        accounts = models.Account.objects.select_for_update().filter(data_source_id="x")
        account = accounts.filter(normalized_identifier=native).first()
        if (account and account.normalized_handle != handle) or accounts.filter(
            normalized_handle=handle
        ).exclude(normalized_identifier=native).exists():
            return False
        try:
            with transaction.atomic():
                account = account or upsert_account(
                    source="x", external_identifier=native, handle=post.author_handle
                )
        except IntegrityError:
            return False
        product.publisher_account = account
        product.save(update_fields=["publisher_account"])
        archive = archive_document(
            json.dumps(source, sort_keys=True).encode(),
            encoding="selected-json-canonical-v1",
        )
        for locator, evidence, excerpt in (
            (project.source_locator, project.source_archive, host.profiles[handle]),
            (source["tweet_url"], archive, native),
        ):
            add_claim(
                anchor.event_dossier_source_id,
                claim_kind="release_context",
                scope_key="pulse-project-host:" + str(project.pk),
                assertion_text="The integration host identifies the original native publishing account",
                source_excerpt=excerpt,
                source_locator=locator,
                source_archive_id=evidence.pk,
                extraction_version=VERSION,
                reported_product_id=product.pk,
            )
    return True
