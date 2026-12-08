from types import SimpleNamespace

import pytest

from core.product_release_access_pages import (
    MAX_BYTES,
    collect_cited_access_pages,
    read_access_page,
)

URL = "https://arcadia.test/tool/compose?utm_source=post"
SHORT = "https://t.co/explore"
TEXT = f"Arcadia Story Board may soon help authors. The related Atlas model is coming later.\nExplore the tool: {SHORT}"


def source(text=TEXT):
    return SimpleNamespace(text=text, is_retweet=False, author_handle="writer",
                           entities={"urls": [{"url": SHORT, "expanded_url": URL}]})


def markup(item='<span>Story Board</span><b>New</b>', *, nav_extra="", main_extra="", wrapper=""):
    nav = f'<nav><div aria-current="page" data-active="true">{item}</div>{nav_extra}</nav>'
    main = ('<main><h1>Compose</h1><form><button type="submit">Create</button></form>'
            f'{main_extra}</main>')
    content = wrapper.format(nav + main) if wrapper else nav + main
    return ('<html><head><title>Arcadia: Developer tools</title>'
            '<style>.current-badge{display:inline-flex;color:white}</style></head>'
            f'<body>{content}</body></html>').encode()


@pytest.mark.parametrize(("body", "text"), [
    (markup(nav_extra="<div>Neighbor <b>New</b></div>", item="<span>Story Board</span>"), TEXT),
    (markup(item="<span>Story Board</span><script>New</script>"), TEXT),
    (markup(item="<span>Story Board</span><span hidden>New</span>"), TEXT),
    (markup(wrapper="<template>{}</template>"), TEXT),
    (markup(wrapper='<section aria-hidden="true">{}</section>'), TEXT),
    (markup(wrapper='<div id="ssr-root" inert aria-hidden="true" style="display:none">{}</div>'), TEXT),
    (markup().replace(b'data-active="true"', b'data-active="false"'), TEXT),
    (markup().replace(b'<button type="submit">', b'<button disabled type="submit">'), TEXT),
    (markup().replace(b'</head>', b'<link rel="canonical" href="https://arcadia.test/another"></head>'), TEXT),
    (markup(), TEXT.replace("Explore the tool:", "Read the commentary:")),
    (markup(), TEXT.replace("Arcadia Story Board", "Arcadia Atlas")),
    (markup(), TEXT.replace("Arcadia", "An unrelated site")),
])
def test_page_and_post_must_name_the_same_visible_current_new_offering(body, text):
    assert read_access_page(source(text), body, URL) is None


def test_visible_inert_server_rendered_page_is_labeled_as_a_presentation():
    shell = '<div id="app-ssr" inert aria-hidden="true" style="position:fixed;width:100%;height:100%;z-index:15">{}</div>'
    body = markup('<span>Story Board</span><span class="current-badge" aria-hidden="true">New</span>', wrapper=shell)
    read = read_access_page(source(), body, URL)
    assert read and read.inert_shell and read.name == "Arcadia Story Board"
    assert read.excerpt == "Story Board New"
    assert read_access_page(source(), body.replace(b"display:inline-flex", b"display:none"), URL) is None


def test_transport_is_bounded_and_rejects_non_native_links_and_redirects(monkeypatch):
    from core.staff_assets import public_fetch

    def fetch(url, *, max_bytes, max_requests, deadline):
        assert url == URL and max_bytes == MAX_BYTES and max_requests == 1
        requested.append(url)
        return markup(), URL + "&other=location", "text/html"

    requested = []
    monkeypatch.setattr(public_fetch, "fetch_before_deadline", fetch)
    tweets = [{"tweet_id": str(i)} for i in range(5)]
    posts = {t["tweet_id"]: source() for t in tweets}
    posts["0"].entities = {}
    collect_cited_access_pages(tweets, posts, max_requests=12)
    assert len(requested) == 2
    assert all("_cited_access_page" not in tweet for tweet in tweets)


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
def test_normal_enrichment_publishes_page_without_changing_feed_or_inventing_date(monkeypatch):
    from django.db import connection

    from core import models
    from core.classified_product_releases import read_publication_findings
    from core.product_identity import resolve_saved_release_finding
    from core.product_release_access_pages import VERSION
    from core.staff_assets import public_fetch
    from tests.test_classified_product_releases import setup_cycle

    state, runner, _ = setup_cycle(monkeypatch, empty=True)
    post = state.post
    post.text += "\n" + TEXT
    post.entities = source().entities
    post.tweet_url = "https://x.com/writer/status/123"
    post.save(update_fields=["text", "tweet_url", "entities"])
    original = post.text, post.entities, post.author_id
    body = markup()

    def fetch(url, *, max_bytes, max_requests, deadline):
        assert not connection.in_atomic_block and url == URL and max_requests == 1
        return body, url, "text/html; charset=utf-8"

    monkeypatch.setattr(public_fetch, "fetch_before_deadline", fetch)
    runner._run_post_fetch([], run_id="cited-access")
    saved = read_publication_findings(post.pk)
    assert saved and len(saved) == 1
    assert saved[0]["finding"]["observed_name"] == "Arcadia Story Board"
    fact = models.EventDossierClaim.objects.select_related("source_archive", "reported_product").get(extraction_version=VERSION)
    assert fact.claim_kind_reference.code == "availability" and fact.source_locator == URL
    assert bytes(fact.source_archive.body) == body and fact.source_excerpt == "Story Board New"
    assert fact.release_access_channel_reference.code == "hosted_app"
    assert fact.effective_precision == "unknown"
    assert fact.effective_at is None and fact.effective_date is None and fact.not_before is None and fact.not_after is None
    assert not models.Product.objects.filter(display_name="Arcadia Story Board").exists()
    resolved = resolve_saved_release_finding(claim_id=saved[0]["anchor_claim_id"])
    product = models.Product.objects.get(pk=resolved["product_id"])
    assert product.display_name == "Arcadia Story Board" and product.product_type.code == "other"
    identity = models.EventDossierClaim.objects.get(pk=resolved["identity_claim_id"])
    assert identity.reported_product_id == product.pk and identity.source_locator == URL
    feed_id = models.PostBrandClassificationState.objects.get(post=post).selected_final_judgment_id
    state.refresh_from_db()
    state.classification_status = "pending"
    state.classification_next_attempt_at = None
    state.save(update_fields=["classification_status", "classification_next_attempt_at"])
    runner._run_post_fetch([], run_id="cited-access-retry")
    assert models.PostBrandClassificationState.objects.get(post=post).selected_final_judgment_id == feed_id
    assert models.EventDossierClaim.objects.filter(extraction_version=VERSION).count() == 1
    post.refresh_from_db()
    assert (post.text, post.entities, post.author_id) == original


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
def test_new_page_observation_preserves_the_selected_feed_and_previous_release(monkeypatch):
    from core import models
    from core.classified_product_releases import read_publication_findings
    from core.staff_assets import public_fetch
    from tests.test_classified_product_releases import setup_cycle

    state, runner, _ = setup_cycle(monkeypatch)
    post = state.post
    post.text += "\n" + TEXT
    post.entities = source().entities
    post.tweet_url = "https://x.com/writer/status/123"
    post.save(update_fields=["text", "tweet_url", "entities"])
    body = markup(item="<span>Story Board</span>")
    monkeypatch.setattr(public_fetch, "fetch_before_deadline", lambda url, **kwargs: (body, url, "text/html"))
    runner._run_post_fetch([], run_id="old-page")
    before = read_publication_findings(post.pk)
    assert before and [row["finding"]["observed_name"] for row in before] == ["Qwen4"]
    prior = before[0]["finding"]
    feed = models.PostBrandClassificationState.objects.get(post=post).selected_final_judgment_id
    body = markup()
    state.refresh_from_db()
    state.classification_status = "pending"
    state.classification_next_attempt_at = None
    state.save(update_fields=["classification_status", "classification_next_attempt_at"])
    runner._run_post_fetch([], run_id="now-listed-page")
    by_name = {row["finding"]["observed_name"]: row["finding"] for row in read_publication_findings(post.pk)}
    assert set(by_name) == {"Qwen4", "Arcadia Story Board"} and by_name["Qwen4"] == prior
    assert models.PostBrandClassificationState.objects.get(post=post).selected_final_judgment_id == feed
