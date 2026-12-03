from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.core import signing
from django.test import override_settings

from core.models import PostBrandClassificationState
from monitor import general_readers, general_views
from monitor.general_budget import GeneralReadTimeout
from monitor.prepared_reader_components import MAX_AGE, PreparedRecord
from tests.general_helpers import NOW, classified_post, saved_commentary
from tests.test_general_timing import event

pytestmark = [pytest.mark.requires_postgres, pytest.mark.django_db]


def _build(section, locale="en"):
    key, data, earlier = general_readers.build_prepared_general(
        f"general-{section}", locale, NOW
    )
    return key, PreparedRecord(NOW, earlier or NOW + MAX_AGE, NOW, data)


def test_prepared_ranking_preserves_scope_cutoff_and_smaller_continuation():
    for index in range(25):
        classified_post(str(7100 + index), age=index + 1)
    classified_post("7200", brand="claude", age=0)
    key, record = _build("jobs", "zh_cn")
    assert key.locale == "zh-hans"
    assert "claude" not in key.brands
    expected = general_readers.general_feed("jobs", locale="zh-cn", brands=key.brands, as_of=NOW)

    first = general_readers.read_prepared_general(key, record, now=NOW)
    assert first["items"] == expected["items"]
    assert first["as_of"] == expected["as_of"]
    assert signing.loads(first["next_cursor"], salt=general_readers.CURSOR_SALT) == signing.loads(
        expected["next_cursor"], salt=general_readers.CURSOR_SALT
    )

    smaller = general_readers.read_prepared_general(
        key, record, now=NOW + timedelta(minutes=16), limit=3
    )
    assert [item["id"] for item in smaller["items"]] == ["7100", "7101", "7102"]
    assert smaller["items"][0]["age_seconds"] == 76 * 60
    assert smaller["as_of"] == NOW.isoformat()
    next_page = general_readers.general_feed(
        "jobs", locale="zh-cn", brands=key.brands, limit=2,
        as_of=NOW + timedelta(minutes=16), cursor=smaller["next_cursor"],
    )
    assert [item["id"] for item in next_page["items"]] == ["7103", "7104"]
    with pytest.raises(ValueError, match="continuation"):
        general_readers.general_feed("moving", cursor=smaller["next_cursor"])


def test_selected_post_revalidates_classification_and_commentary():
    post = classified_post("7300")
    artifact = saved_commentary(post)
    key, record = _build("jobs")
    artifact.review_state = "withdrawn"
    artifact.save(update_fields=["review_state"])
    article = general_readers.read_prepared_general(key, record, now=NOW)["items"][0]
    assert article["commentary"]["text"] == ""
    assert article["source"]["text"] == post.text
    PostBrandClassificationState.objects.filter(post=post).update(outcome="context_missing")
    assert general_readers.read_prepared_general(key, record, now=NOW) is None


def test_calendar_prepared_expiry_includes_off_page_transition():
    for index in range(21):
        event(classified_post(str(7400 + index), "events", age=index + 1), -2, 1)
    upcoming = classified_post("7500", "events")
    event(upcoming, 0.1, 1)
    event(classified_post("7501", "events", brand="claude"), 0.05, 1)
    key, record = _build("calendar")
    assert record.valid_until == NOW + timedelta(minutes=6)
    warm = general_readers.read_prepared_general(key, record, now=NOW)
    assert upcoming.pk not in [item["id"] for item in warm["items"]]
    assert general_readers.read_prepared_general(key, record, now=record.valid_until) is None


@override_settings(PREPARED_READER_GENERAL_ENABLED=True)
def test_general_page_hydrates_warm_panels_and_isolates_live_failure(client, monkeypatch):
    classified_post("7600")
    for section, category in [("free", "opportunities"), ("moving", "personnel_changes")]:
        classified_post(section, category)
    records = dict(_build(section) for section in ("free", "jobs", "moving"))
    live = Mock(side_effect=GeneralReadTimeout("delayed cold panel"))
    monkeypatch.setattr(general_views, "general_feed", live)
    monkeypatch.setattr(general_views, "reader_store", lambda: SimpleNamespace(
        read_many=lambda keys, now: {key: records[key] for key in keys if key in records}
    ))
    monkeypatch.setattr(general_views.timezone, "now", lambda: NOW + timedelta(minutes=5))

    response = client.get("/general/?lang=en", secure=True)
    assert response.status_code == 200
    assert response.context["panels"]["calendar"]["unavailable"]
    assert response.context["panels"]["jobs"]["items"][0]["id"] == "7600"
    assert response.context["panels"]["jobs"]["as_of"] == NOW.isoformat()
    assert b'data-feed-retry="calendar"' in response.content
    live.assert_called_once()
    assert live.call_args.args[0] == "calendar"


@pytest.mark.django_db(transaction=True)
@override_settings(
    PREPARED_READER_GENERAL_ENABLED=True,
    SECURE_SSL_REDIRECT=False,
    ALLOWED_HOSTS=["localhost", "127.0.0.1", "testserver"],
)
def test_prepared_general_recovers_only_the_unavailable_panel_in_browser(live_server, monkeypatch):
    from playwright.sync_api import expect, sync_playwright

    classified_post("7700", "events")
    for index in range(21):
        classified_post(str(7710 + index), age=index + 1)
    classified_post("7740", "personnel_changes")
    records = dict(
        _build(section, locale)
        for section in ("free", "jobs", "moving")
        for locale in ("en", "ja", "zh_cn")
    )
    monkeypatch.setattr(general_views, "reader_store", lambda: SimpleNamespace(
        read_many=lambda keys, now: {key: records[key] for key in keys if key in records}
    ))
    monkeypatch.setattr(general_views.timezone, "now", lambda: NOW + timedelta(minutes=5))

    source_live = general_views.general_feed

    def delayed_calendar(section, **options):
        if section == "calendar" and "as_of" in options:
            raise GeneralReadTimeout("initial Calendar rank exceeded its budget")
        return source_live(section, **options)

    monkeypatch.setattr(general_views, "general_feed", delayed_calendar)
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            for locale, retry_label in (("en", "Retry"), ("ja", "再試行"), ("zh_hans", "重试")):
                page = browser.new_page(viewport={"width": 1440, "height": 900})
                page.route("**/*", lambda route: route.continue_() if route.request.url.startswith(
                    live_server.url + "/"
                ) else route.abort())
                feed_requests = []
                page.on("request", lambda req: feed_requests.append(req.url) if "/general/feed/" in req.url else None)
                response = page.goto(f"{live_server.url}/general/?lang={locale}")
                assert response.status == 200
                job_cards = page.locator('#jobs [data-post-id]')
                expect(job_cards).to_have_count(20)
                before = job_cards.evaluate_all("rows => rows.map(row => row.dataset.postId)")
                expect(page.locator("#jobs [data-feed-cutoff]")).to_have_attribute("datetime", NOW.isoformat())
                retry = page.locator('#calendar [data-feed-retry="calendar"]')
                expect(retry).to_have_text(retry_label)
                expect(retry).to_be_visible()
                retry.click()
                expect(page.locator('#calendar [data-post-id="7700"]')).to_be_visible()
                expect(page.locator("#calendar [data-feed-status]")).to_be_hidden()
                assert len(feed_requests) == 1 and "section=calendar" in feed_requests[0]
                assert job_cards.evaluate_all("rows => rows.map(row => row.dataset.postId)") == before

                if locale == "en":
                    more = page.locator("#jobs [data-more]")
                    expect(more).to_be_visible()

                    def fail_deselected_jobs(route):
                        if "section=jobs" in route.request.url and "weights=none" in route.request.url:
                            route.fulfill(status=503)
                        else:
                            route.fallback()

                    page.route("**/general/feed/**", fail_deselected_jobs)
                    open_weights = page.locator('.primary-settings [data-pref="weights"][data-value="open"]')
                    open_weights.click()
                    expect(page.locator("#jobs [data-feed-status]")).to_contain_text("Could not refresh")
                    expect(more).to_be_hidden()
                    assert job_cards.evaluate_all("rows => rows.map(row => row.dataset.postId)") == before
                    open_weights.click()
                    expect(page.locator("#jobs [data-feed-status]")).to_be_hidden()
                    expect(more).to_be_visible()
                page.close()
        finally:
            browser.close()


@override_settings(PREPARED_READER_GENERAL_ENABLED=True)
def test_prepared_general_retains_panels_when_live_editorial_times_out(client, monkeypatch):
    classified_post("7800")
    records = dict(_build(section) for section in general_views.SECTIONS)
    monkeypatch.setattr(general_views, "reader_store", lambda: SimpleNamespace(
        read_many=lambda keys, now: {key: records[key] for key in keys}
    ))
    monkeypatch.setattr(general_views.timezone, "now", lambda: NOW)
    monkeypatch.setattr(general_views, "editorial_access", lambda request: SimpleNamespace(chatter=SimpleNamespace(enabled=False)))

    def editorial(config, *, track, **options):
        if track == "chatter":
            raise GeneralReadTimeout("delayed published editorial read")
        return {"items": [], "locale": "en", "requested_locale": "en"}

    monkeypatch.setattr(general_views, "editorial_feed", editorial)
    response = client.get("/general/?lang=en", secure=True)
    assert response.status_code == 200
    assert response.context["panels"]["jobs"]["items"][0]["id"] == "7800"
    assert response.context["editorial"]["chatter"]["status"] == "unavailable"
    assert response.context["editorial"]["pulse"]["status"] == "empty"
