"""Exercise the same public readers in the page and in a smaller test widget."""

import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.db import close_old_connections
from django.http import Http404, HttpResponse
from django.template import engines
from django.test.testcases import LiveServerThread, _StaticFilesHandler
from django.urls import include, path
from playwright.sync_api import sync_playwright

from core.models import OriginalContentCall
from monitor.editorial.readers import feed_payload
from monitor.editorial.views import access, pool_options
from tests.test_chatter_chain import chain_config
from tests.test_chatter_pool_readers import published

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.requires_postgres]


def _widget_response(request, markup, context):
    template = engines["django"].from_string(markup)
    return HttpResponse(template.render(context, request))


def _chatter_widget(request):
    try:
        config = access(request)
    except Http404:
        stories = []
    else:
        options = {"locale": "en"} | pool_options(request, config, "chatter", "en")
        stories = feed_payload(config, track="chatter", stable_locale=True, **options)["items"]
    return _widget_response(
        request,
        """<aside id="chatter-widget">{% for item in items %}
          {% include 'monitor/general/_editorial_story.html' %}
        {% endfor %}</aside>""",
        {"items": stories[:2]},
    )


def _general_widget(request):
    from django.utils import timezone

    from monitor.general_readers import read_prepared_general
    from monitor.general_views import present_feed, selection
    from monitor.prepared_reader_components import ComponentKey, reader_store

    state = selection(request)
    key = ComponentKey("general-jobs", state["locale"], tuple(state["brands"]))
    now = timezone.now()
    record = reader_store().read_many([key], now)[key]
    feed = present_feed(read_prepared_general(key, record, now=now, limit=2))
    return _widget_response(
        request, """<aside id="jobs-widget">{% include 'monitor/general/_cards.html' %}</aside>
            {{ cursor|json_script:"widget-cursor" }}""",
        {"feed": feed, "cursor": feed["next_cursor"]},
    )


urlpatterns = [
    path("test-widget/chatter/", _chatter_widget),
    path("test-widget/jobs/", _general_widget),
    path("", include("project.urls")),
]


@pytest.fixture
def placements(settings, live_server):
    settings.ROOT_URLCONF = __name__
    settings.SECURE_SSL_REDIRECT = False
    settings.ALLOWED_HOSTS = ["localhost", "127.0.0.1", "testserver"]
    second = LiveServerThread("127.0.0.1", _StaticFilesHandler, port=0)
    second.daemon = True
    second.start()
    second.is_ready.wait(timeout=10)
    if second.error:
        raise second.error
    try:
        assert second.is_ready.is_set()
        yield live_server.url, f"http://127.0.0.1:{second.port}"
    finally:
        second.terminate()
        close_old_connections()


def _pages(browser, origins):
    pages = []
    for origin in origins:
        context = browser.new_context(service_workers="block")
        context.route("**/*", lambda route, request, *, url=origin: (
            route.continue_() if request.url.startswith(url + "/") else route.abort()
        ))
        pages.append(context.new_page())
    return pages


def _attribute(page, selector, key):
    return page.locator(selector).evaluate_all(
        "(elements, key) => elements.map(element => element.getAttribute(key))", key,
    )


def test_chatter_widget_reuses_order_and_access_on_another_server(placements, monkeypatch):
    monkeypatch.setenv("ORIGINAL_CONTENT_STORAGE", "shared")
    config = chain_config().model_copy(update={"public_enabled": True})
    monkeypatch.setattr("monitor.editorial.views.load_editorial_config", lambda: config)
    expected = {str(published("rest", str(885100 + i)).public_id) for i in range(3)}
    giant = published("giant", "885200")
    before = OriginalContentCall.objects.count()
    options = "?lang=en&source_lang=en&edition_lang=en&group=rest"

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        main, widget = _pages(browser, placements)
        assert main.goto(placements[0] + "/chatter/" + options).ok
        assert widget.goto(placements[1] + "/test-widget/chatter/" + options).ok
        full = _attribute(main, ".archive-list [data-edition-id]", "data-edition-id")
        subset = _attribute(widget, "#chatter-widget [data-edition-id]", "data-edition-id")
        assert set(full) == expected and str(giant.public_id) not in full
        assert subset == full[:2]

        config = config.model_copy(update={"public_enabled": False})
        assert main.reload().ok and widget.reload().ok
        assert _attribute(main, ".archive-list [data-edition-id]", "data-edition-id") == []
        assert _attribute(widget, "#chatter-widget [data-edition-id]", "data-edition-id") == []
        browser.close()

    assert OriginalContentCall.objects.count() == before


def test_prepared_jobs_widget_reuses_order_and_continues_after_visible_rows(
    placements, monkeypatch, settings,
):
    from django.utils import timezone

    from monitor import general_readers, general_views
    from monitor.prepared_reader_components import PreparedRecord
    from tests.general_helpers import classified_post

    settings.PREPARED_READER_GENERAL_ENABLED = True
    cutoff = timezone.now()
    for offset in range(4):
        post = classified_post(str(885300 + offset))
        type(post).objects.filter(pk=post.pk).update(fetched_at=cutoff - timedelta(minutes=offset + 1))
    key, payload, validity = general_readers.build_prepared_general("general-jobs", "en", cutoff)
    record = PreparedRecord(cutoff, validity or cutoff + timedelta(minutes=30), cutoff, payload)
    store = SimpleNamespace(read_many=lambda keys, now: {key: record} if key in keys else {})
    monkeypatch.setattr("monitor.prepared_reader_components.reader_store", lambda: store)
    monkeypatch.setattr(general_views, "reader_store", lambda: store)
    original = general_views.general_feed
    live_jobs = Mock(side_effect=lambda section, **options: (
        pytest.fail("prepared jobs selection reran the source builder")
        if section == "jobs" else original(section, **options)
    ))
    monkeypatch.setattr(general_views, "general_feed", live_jobs)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        main, widget = _pages(browser, placements)
        assert main.goto(placements[0] + "/general/?lang=en").ok
        assert widget.goto(placements[1] + "/test-widget/jobs/?lang=en").ok
        full = _attribute(main, "#jobs [data-post-id]", "data-post-id")
        subset = _attribute(widget, "#jobs-widget [data-post-id]", "data-post-id")
        assert len(full) == 4 and subset == full[:2]
        cursor = json.loads(widget.locator("#widget-cursor").text_content())
        browser.close()

    following = original("jobs", locale="en", brands=list(key.brands), cursor=cursor, as_of=cutoff)
    assert [item["id"] for item in following["items"]] == full[2:]
