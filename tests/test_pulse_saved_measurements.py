"""Replay frozen Pulse readings through the existing collectors and chart route."""

import json
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from django.core.cache.backends.locmem import LocMemCache
from django.utils import timezone

from core import models
from core.benchmark_attribution import USES
from core.benchmark_metric_identity import register_definitions
from core.benchmark_metric_store import persist_source
from core.collection_budgets import invocation_budget
from core.collection_capture import observation_object_documents, read_document
from core.measurement_taxonomy import digest
from core.product_release_acquisition import (
    execute_hf_name_search,
    queue_hf_name_search,
)
from core.product_release_dossiers import record_release_report
from core.release_chart_collection import collect_due_release_metrics
from core.release_provider_identity import bind_hf_model
from monitor import single_brand_chart
from scripts.benchmark_download_collector import sources
from tests.company_factory import company_with_label
from tests.product_factory import product_type_fields
from tests.test_benchmark_use_policy import decision
from tests.test_geolocation_access import (
    serving_login,  # noqa: F401 -- production-style PostgreSQL role
)
from tests.test_pulse_product_handoff_replay import (
    catalog as release_catalog,  # noqa: F401 (pytest fixture)
)
from tests.test_pulse_release_chart import pulse_live_server  # noqa: F401
from tests.test_release_chart_handoff import confirmed

pytestmark = [pytest.mark.requires_postgres, pytest.mark.django_db(transaction=True)]

# The extract contains only the provider fields replayed here, plus retrieval time.
ERNIE = {"id": "baidu/ERNIE-5.5-Flash-Preview", "downloads": 4711, "likes": 472}
DENSE = {"id": "LinzhouLi/RealDenseFace", "downloads": 0, "likes": 1}
KIMI = {"id": "moonshotai/Kimi-K3.1-Pro", "downloads": 127090, "likes": 2628}
HY4 = {"id": "tencent/Hy4", "downloads": 5077}
VELQORA = "Maxilicious20/Velqora-160M-Instruct"


@pytest.fixture
def replay_clock(monkeypatch):
    instant = datetime(2026, 11, 1, tzinfo=UTC)

    class ReplayDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz)

    def set_instant(value):
        nonlocal instant
        instant = datetime.fromisoformat(value) if isinstance(value, str) else value
        return instant

    monkeypatch.setattr(timezone, "now", lambda: instant)
    monkeypatch.setattr(sources, "datetime", ReplayDateTime)
    # These defaults hold the original timezone.now callable from model import.
    for model, field in (
        (models.EventDossier, "created_at"),
        (models.EventDossierSource, "linked_at"),
        (models.EventDossierClaim, "recorded_at"),
    ):
        monkeypatch.setitem(
            model._meta.get_field(field).__dict__, "_get_default", timezone.now
        )
    return set_instant


@pytest.fixture
def hf_source(settings):
    settings.BENCHMARK_COLLECTION_ENABLED = True
    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = False
    register_definitions()
    source = models.DataSource.objects.get(pk="hf")
    source.enabled = True
    source.metadata["use_policy"] = {use: decision() for use in USES}
    source.save(update_fields=["enabled", "metadata"])
    return source


@pytest.fixture
def chart(client, monkeypatch):
    monkeypatch.setattr(
        single_brand_chart, "cache", LocMemCache("saved-pulse-replay", {})
    )
    monkeypatch.setattr(single_brand_chart, "_CHART_BUILD_INTERVAL_SECONDS", 0)

    def request_chart(event):
        return client.get(
            "/general/chart/", {"release": event.pk, "refresh": 1}, secure=True
        )

    return request_chart


def reviewed_release(repo, launch):
    """Supply Product identity and launch date through the ordinary review API."""
    namespace, name = repo.split("/")
    brand = models.Brand.objects.create(
        nickname=namespace.lower(), display_name=namespace
    )
    company = company_with_label(namespace.lower(), namespace)
    models.BrandCompany.objects.create(brand=brand, company=company)
    product, _ = models.Product.objects.get_or_create(repo_id=repo)
    product.brand = brand
    product.display_name = name
    type_fields = product_type_fields(models.Product, "model-llm")
    for field, value in type_fields.items():
        setattr(product, field, value)
    product.save(update_fields=["brand", "display_name", *type_fields])

    _, event, _, _ = confirmed(launch, product=product)
    return product, event


def supply_catalog(product):
    repo = product.repo_id
    # Catalog creation fields are supplied fixture prerequisites, separate from
    # the observed fields returned by the measurement transport below.
    created = datetime(2026, 10, 1, tzinfo=UTC)
    metadata = {
        "id": repo,
        "_id": "0123456789abcdef01234567",
        "createdAt": created.isoformat(),
        "private": False,
    }
    assert bind_hf_model(
        product,
        (json.dumps(metadata).encode(), metadata, created),
        "https://huggingface.co/" + repo,
    )


def hf_transport(repo, *, payload=None, status=200):
    calls = []

    def respond(request):
        assert request.url.host == "huggingface.co"
        assert request.url.path == "/api/models/" + repo
        calls.append(request)
        return (
            httpx.Response(status, json=payload) if payload else httpx.Response(status)
        )

    return httpx.MockTransport(respond), calls


def acquire(repo, provider):
    url = "https://huggingface.co/" + repo
    name = repo.split("/")[1]
    post = models.Post.objects.create(
        tweet_id="saved-replay", text=f"Announcing {name} {url}"
    )
    event, _, _ = record_release_report(
        post=post,
        record={"model_name": name, "source_url": url},
        release_identity=repo,
        observed_name=name,
        source_url=url,
        maturity_code="unknown",
        release_value=None,
        release_precision="unknown",
        extraction_version="test",
    )
    claim = models.EventDossierClaim.objects.get(
        event_dossier_source__event_dossier=event,
        claim_kind_reference__code="release_report",
    )
    job = queue_hf_name_search(claim.pk, exact_only=True)
    return event, execute_hf_name_search(job.pk, client=provider)


def saved_downloads(product):
    return models.MetricValue.objects.filter(
        observation__mapping__subject__product=product,
        source_metric__source_id="hf",
        source_metric__metric_key="downloads",
    )


def download_line(response, product, launch):
    assert response.status_code == 200, response.content
    body = response.json()
    assert body["product"]["key"] == str(product.product_key)
    assert body["product"]["release_date"] == launch.isoformat()
    line = next(line for line in body["lines"] if line["key"] == "hf:downloads")
    assert line["source"] == "hf"
    return line


def assert_snapshot(point, value, observed_at, payload):
    assert value.integer_value == payload["downloads"]
    assert value.observation.observed_at == observed_at
    assert point["raw"] == str(payload["downloads"])
    assert point["date"] == point["source_date"] == observed_at.date().isoformat()
    assert point["coverage"] == "observed" and not point["carried"]
    assert point["evidence"] == {
        "value_id": value.pk,
        "observation_id": value.observation_id,
        "observed_at": observed_at.isoformat(),
    }
    request = value.observation.inputs.get().input_request
    assert request.http_status == 200
    assert read_document(request.archive) == payload
    print("chart evidence:", payload["id"], point["evidence"], "request", request.pk)


@pytest.mark.parametrize(
    ("payload", "timestamp", "launch"),
    [
        pytest.param(
            ERNIE,
            "2026-11-30T05:41:38.172431+00:00",
            date(2026, 11, 11),
            id="ernie-1638758",
        ),
        pytest.param(
            DENSE,
            "2026-11-30T05:28:06.595766+00:00",
            date(2026, 11, 3),
            id="dense-1638752",
        ),
        pytest.param(
            HY4, "2026-11-30T05:23:54.660371+00:00", date(2026, 11, 4), id="hy4-1638751"
        ),
    ],
)
def test_saved_rolling_measurement_reaches_selected_release(
    hf_source, chart, replay_clock, payload, timestamp, launch
):
    observed_at = replay_clock(timestamp)
    repo = payload["id"]
    if payload == DENSE:
        transport, calls = hf_transport(repo, payload=payload)
        with httpx.Client(transport=transport) as provider:
            pending, result = acquire(repo, provider)
            assert result["outcome"] == "found"
            capture = models.CollectionObservation.objects.get(
                run_id=result["run_id"],
                projection_kind="hf-release-exact-v1",
            )
            assert capture.observed_at == observed_at
            assert observation_object_documents(capture)[0] == payload
            assert (capture.product.downloads, capture.product.likes) == (0, 1)
            assert not models.SourceSubjectMapping.objects.filter(
                subject__product=capture.product
            ).exists()
            assert not models.MetricValue.objects.exists()
            advance = collect_due_release_metrics(
                client=provider, dossier_ids=[pending.pk]
            )
            assert advance["applied"] == advance["requests"] == 0
            response = chart(pending)
            assert response.status_code == 400
            assert response.json()["code"] == "release_pending"
            assert len(calls) == 1
            print(
                "pending capture:",
                capture.pk,
                "request",
                capture.inputs.get().input_request_id,
            )

    product, event = reviewed_release(repo, launch)
    transport, calls = hf_transport(repo, payload=payload)
    with httpx.Client(transport=transport) as provider:
        if payload == DENSE:
            # Even with a reviewed launch, catalog evidence needs its own approval.
            waiting = collect_due_release_metrics(
                client=provider, dossier_ids=[event.pk]
            )
            assert waiting["qualified"] == 1
            assert (
                waiting["linked_jobs"] == waiting["applied"] == waiting["requests"] == 0
            )
            assert not saved_downloads(product).exists()
        supply_catalog(product)
        first = collect_due_release_metrics(client=provider, dossier_ids=[event.pk])
        assert first["applied"] == first["requests"] == 1, first
        value = saved_downloads(product).get()
        replay_clock(observed_at + timedelta(seconds=1))
        second = collect_due_release_metrics(client=provider, dossier_ids=[event.pk])
        assert second["applied"] == second["requests"] == 0, second
    assert len(calls) == 1 and saved_downloads(product).get().pk == value.pk
    points = download_line(chart(event), product, launch)["points"]
    observed = [point for point in points if point["coverage"] == "observed"]
    assert len(observed) == 1
    assert_snapshot(observed[0], value, observed_at, payload)


def test_velqora_401_does_not_become_a_measurement(hf_source, chart, replay_clock):
    replay_clock("2026-11-30T05:34:00+00:00")
    transport, calls = hf_transport(VELQORA, status=401)
    with httpx.Client(transport=transport) as provider:
        event, result = acquire(VELQORA, provider)
    assert result["outcome"] == "unauthorized"
    request = models.CollectionRequest.objects.get(attempt__run_id=result["run_id"])
    assert request.http_status == 401 and len(calls) == 1
    assert not models.CollectionObservation.objects.filter(
        run_id=result["run_id"]
    ).exists()
    assert not models.MetricValue.objects.exists()
    response = chart(event)
    assert response.status_code == 400 and response.json()["code"] == "release_pending"
    print("Velqora acquisition 401 request:", request.pk)

    # Also exercise the numeric collector with a supplied contract. An access
    # error still yields no measured point when identity and launch are known.
    launch = date(2026, 11, 25)
    product, qualified = reviewed_release(VELQORA, launch)
    supply_catalog(product)
    with httpx.Client(transport=transport) as provider:
        attempt = collect_due_release_metrics(
            client=provider, dossier_ids=[qualified.pk]
        )
    assert attempt["requests"] == 1 and len(calls) == 2
    rejected = models.CollectionRequest.objects.get(attempt__run__job__purpose="metric")
    assert rejected.http_status == 401
    assert not saved_downloads(product).exists()
    line = download_line(chart(qualified), product, launch)
    assert all(point["raw"] is None for point in line["points"])
    print("Velqora numeric 401 request:", rejected.pk)


def test_november_kimi_measurement_stays_outside_october_release(
    hf_source, chart, replay_clock
):
    replay_clock("2026-11-19T12:00:00+00:00")
    launch = date(2026, 10, 23)
    product, event = reviewed_release(KIMI["id"], launch)
    supply_catalog(product)
    earlier_payload = {"id": KIMI["id"], "downloads": 123}  # Supplied positive control.
    transport, _ = hf_transport(KIMI["id"], payload=earlier_payload)
    with httpx.Client(transport=transport) as provider:
        result = collect_due_release_metrics(
            client=provider, dossier_ids=[event.pk], cutoff=timezone.now()
        )
    assert result["applied"] == 1, result
    earlier = saved_downloads(product).get()

    observed_at = replay_clock("2026-11-30T05:34:52.302668+00:00")
    transport, calls = hf_transport(KIMI["id"], payload=KIMI)
    with httpx.Client(transport=transport) as provider:
        result = collect_due_release_metrics(client=provider, dossier_ids=[event.pk])
        assert result["applied"] == result["requests"] == 0 and not calls
        # The release scheduler has closed the window. Use the existing manual
        # measurement writer to independently store the late provider reading.
        budget = invocation_budget(provider)
        run = persist_source(
            earlier.observation.mapping.contract,
            "hf",
            digest(["loop4", 1638753]),
            fetch=lambda: sources.hf(
                budget,
                [{"product_key": str(product.product_key), "repo_id": KIMI["id"]}],
            ),
            transport_budget=budget,
            source_metadata={"ingestion_mode": "direct"},
        )
    assert run.status == "success" and len(calls) == 1, run.error_code
    late = saved_downloads(product).get(integer_value=127090)
    assert late.observation.observed_at == observed_at
    assert late.period_label_date == observed_at.date()
    request = late.observation.inputs.get().input_request
    assert read_document(request.archive) == KIMI
    print("Kimi late:", late.pk, late.observation_id, request.pk)
    replay_clock(observed_at + timedelta(seconds=1))
    response = chart(event)
    points = download_line(response, product, launch)["points"]
    [recent] = [row for row in response.json()["latest_observations"] if row["value_id"] == late.pk]
    assert recent["value"] == "127090"
    assert recent["source_date"] == "2026-11-30"
    assert recent["observed_at"] == observed_at.isoformat()
    assert max(point["date"] for point in points) == "2026-11-20"
    assert all(
        point["raw"] != "127090" and point["date"] != "2026-11-30" for point in points
    )
    in_window = next(point for point in points if point["date"] == "2026-11-19")
    assert in_window["coverage"] == "observed" and in_window["raw"] == "123"
    assert in_window["evidence"]["value_id"] == earlier.pk
    print("Kimi in-window:", in_window["evidence"])


@pytest.mark.usefixtures("release_catalog")
@pytest.mark.parametrize("repository_first", [False, True], ids=["announcement-first", "repository-first"])
def test_saved_ernie_posts_reach_chart_without_review(hf_source, chart, client, replay_clock, repository_first):
    from core.classified_product_releases import read_publication_findings
    from tests import test_pulse_product_handoff_replay as replay

    observed_at = replay_clock("2026-11-30T05:41:38.172431+00:00")
    if not repository_first:
        replay.publish(replay.DATA["sources"][replay.ANNOUNCEMENT])
        replay.resolve_post(replay.ANNOUNCEMENT)
    replay.publish(replay.DATA["sources"][replay.WEIGHTS])
    if not repository_first:
        replay.resolve_post(replay.WEIGHTS)
    replay.acquire(replay.WEIGHTS, replay.PREVIEW, parents=True)
    if repository_first:
        replay.resolve_post(replay.WEIGHTS)
        replay.publish(replay.DATA["sources"][replay.ANNOUNCEMENT])
        replay.resolve_post(replay.ANNOUNCEMENT)

    [update] = read_publication_findings(replay.WEIGHTS)
    claim = models.EventDossierClaim.objects.get(pk=update["anchor_claim_id"])
    event = claim.event_dossier_source.event_dossier
    # Ordinary intake records its conclusion as a non-binding review; the chart
    # must still be reached without any binding (study or human) review.
    from core.event_dossiers import binding_review
    assert binding_review(event) is None
    product = models.Product.objects.get(repo_id=replay.PREVIEW)
    replay.assert_catalog_mappings({
        repo: models.Product.objects.get(repo_id=repo).pk
        for repo in (replay.PREVIEW, replay.BASE)
    })
    assert models.PostBrandProduct.objects.filter(post_id=replay.WEIGHTS, product=product).exists()
    transport, calls = hf_transport(replay.PREVIEW, payload=ERNIE)
    with httpx.Client(transport=transport) as provider:
        result = collect_due_release_metrics(client=provider, dossier_ids=[event.pk])
        assert result["qualified"] == result["linked_jobs"] == result["applied"] == 1, result
        repeat = collect_due_release_metrics(client=provider, dossier_ids=[event.pk])
        assert repeat["requests"] == repeat["applied"] == 0, repeat
    assert len(calls) == 1
    page = client.get("/pulse", {"release": event.pk, "locale": "en"}, secure=True)
    assert page.status_code == 200
    assert page.context["chart_release_id"] == str(event.pk)
    [card] = [entry for entry in page.context["entries"] if entry["id"] == str(event.pk)]
    assert card["can_open_chart"] and card["product_key"] == str(product.product_key), card
    assert card["name"] == "ERNIE 5.5 Flash Preview", card
    assert b' id="release-chart"' in page.content
    points = download_line(chart(event), product, date(2026, 11, 11))["points"]
    [point] = [row for row in points if row["coverage"] == "observed"]
    assert_snapshot(point, saved_downloads(product).get(), observed_at, ERNIE)
    print("Preview product and dossier:", product.pk, event.pk)



def test_pending_launch_card_shows_new_zero_after_an_empty_cached_response(
    hf_source, replay_clock, settings, request, monkeypatch,
):
    import json
    from concurrent.futures import ThreadPoolExecutor
    from urllib.parse import urlsplit

    from django.db import connections
    from playwright.sync_api import sync_playwright

    from core.event_dossiers import ProductReleaseInput
    from tests.test_event_dossiers import claim, dossier, review

    settings.SECURE_SSL_REDIRECT = False
    server = request.getfixturevalue("live_server")
    monkeypatch.setattr(single_brand_chart, "cache", LocMemCache("pulse-zero-cache", {}))
    monkeypatch.setattr(single_brand_chart, "_CHART_BUILD_INTERVAL_SECONDS", 0)
    replay_clock("2026-11-30T05:26:01+00:00")

    product, _ = reviewed_release(DENSE["id"], date(2026, 11, 3))
    pending = dossier("date-pending-model")
    evidence = claim(pending, "certified-unknown-launch", effective_precision="unknown")
    review(
        pending, evidence,
        review_state="confirmed",
        product_release=ProductReleaseInput(
            observed_name=product.display_name,
            product_key=product.product_key,
            disclosure_state="announced",
        ),
    )
    supply_catalog(product)
    with sync_playwright() as driver:
        browser = driver.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.route("**/*", lambda route: route.continue_() if (
            urlsplit(route.request.url).netloc == urlsplit(server.url).netloc
        ) else route.abort())

        def open_chart(locale):
            page.goto(f"{server.url}/pulse?locale={locale}")
            card = page.locator(f'[data-pulse-event="{pending.pk}"]')
            with page.expect_response(lambda response: "/general/chart/?" in response.url) as chart_result:
                card.locator('a[href*="#release-chart"]').click()
            assert "refresh=" not in chart_result.value.url
            assert chart_result.value.status == 200, chart_result.value.text()
            page.locator("#ce-content").wait_for(state="visible")
            return chart_result.value.json()

        before = open_chart("en")
        assert before["product"]["release_date"] is None
        assert before["latest_observations"] == []
        assert page.locator("#ce-pending-launch").inner_text() == "Launch date pending"
        assert not page.evaluate("Chart.getChart('ce-chart').isPluginEnabled('pulseReleaseDay')")

        observed_at = replay_clock("2026-11-30T05:28:06.595766+00:00")
        transport, calls = hf_transport(DENSE["id"], payload=DENSE)
        def collect():
            try:
                with httpx.Client(transport=transport) as provider:
                    collected = collect_due_release_metrics(client=provider, dossier_ids=[pending.pk])
                assert collected["applied"] == len(calls) == 1
                return saved_downloads(product).get().pk
            finally:
                connections.close_all()

        # Sync Playwright runs a loop on this thread. Use the live caller's own
        # DB connection to commit the measurement while the browser is open.
        with ThreadPoolExecutor(max_workers=1) as pool:
            value_id = pool.submit(collect).result()
        replay_clock(observed_at + timedelta(seconds=1))

        for locale, pending_text in (
            ("en", "Launch date pending"), ("ja", "発売日未確定"), ("zh-cn", "发布日期待定"),
        ):
            body = open_chart(locale)
            assert body["product"]["key"] == str(product.product_key)
            assert body["product"]["release_date"] is None
            [reading] = [item for item in body["latest_observations"] if item["value_id"] == value_id]
            assert reading["value"] == "0" and reading["observed_at"] == observed_at.isoformat()
            assert page.locator("#ce-pending-launch").inner_text() == pending_text
            assert page.locator("#ce-latest").is_visible()
            item = page.locator("#ce-latest-values li")
            assert "0" in item.inner_text()
            assert json.loads(item.get_attribute("data-observation")) == reading
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        browser.close()


def test_pending_date_chart_serves_the_same_day_exact_capture_projection(client, monkeypatch, request):
    from unittest.mock import patch

    from django.db import connections

    from core.event_dossiers import ProductReleaseInput
    from tests.test_event_dossiers import claim, dossier, review
    from tests.test_source_metric_projection import configured, project

    contract, _, product, _ = configured("hf", product_type="model-llm", mapped=True)
    transport, calls = hf_transport(product.repo_id, payload={
        "id": product.repo_id, "author": "lab", "downloads": 0, "likes": 4,
    })
    with httpx.Client(transport=transport) as provider:
        _, acquired = acquire(product.repo_id, provider)
    capture = models.CollectionObservation.objects.get(run_id=acquired["run_id"])
    assert len(calls) == 1
    run = project(contract, "hf", [capture], key="pulse-pending-exact-projection")
    assert run.status == "success" and not run.direct_ingestion
    measured = saved_downloads(product).get(observation__run=run)
    pending = dossier("pending-projected-pulse")
    evidence = claim(pending, "confirmed-model-launch-day-unknown", effective_precision="unknown")
    review(
        pending, evidence,
        review_state="confirmed",
        product_release=ProductReleaseInput(
            observed_name=product.repo_id.split("/")[-1],
            product_key=product.product_key,
            disclosure_state="announced",
        ),
    )
    monkeypatch.setattr(single_brand_chart, "cache", LocMemCache("pulse-projection", {}))
    monkeypatch.setattr(single_brand_chart, "_CHART_BUILD_INTERVAL_SECONDS", 0)
    # Fixture capture timestamps use the real clock so projection import and
    # chart read occur on the same UTC day under the actual guard.
    assert capture.observed_at.date() == timezone.now().date()
    serving, *_ = request.getfixturevalue("serving_login")
    with patch.object(connections["default"], "connection", serving):
        assert not serving.execute(
            "SELECT has_column_privilege(current_user, 'collection_evidence_archives', 'body', 'SELECT')"
        ).fetchone()[0]
        response = client.get("/general/chart/", {"release": pending.pk}, secure=True)
    assert response.status_code == 200, response.content
    assert response.json()["product"]["release_date"] is None
    [reading] = [item for item in response.json()["latest_observations"] if item["value_id"] == measured.pk]
    assert reading["value"] == "0" and reading["observed_at"] == capture.observed_at.isoformat()

    from core.release_chart_collection import _metric_mappings
    from core.release_chart_handoff import resolve_pulse_chart_release

    supply_catalog(product)
    direct = next(
        mapping for mapping in _metric_mappings(resolve_pulse_chart_release(pending.pk))
        if mapping.contract_id != contract.pk
    )
    payload = {"id": product.repo_id, "downloads": 13}
    transport, calls = hf_transport(product.repo_id, payload=payload)
    with httpx.Client(transport=transport) as provider:
        budget = invocation_budget(provider)
        second = persist_source(
            direct.contract, "hf", digest(["pulse-projection-then-direct", product.repo_id]),
            fetch=lambda: sources.hf(budget, [
                {"product_key": str(product.product_key), "repo_id": product.repo_id},
            ]),
            transport_budget=budget,
            source_metadata={"ingestion_mode": "direct"},
        )
    assert second.status == "success" and len(calls) == 1
    newer = saved_downloads(product).get(observation__run=second)
    with patch.object(connections["default"], "connection", serving):
        response = client.get("/general/chart/", {"release": pending.pk}, secure=True)
    assert response.status_code == 200, response.content
    [reading] = [item for item in response.json()["latest_observations"] if item["value_id"] == newer.pk]
    assert reading["value"] == "13" and reading["observed_at"] == newer.observation.observed_at.isoformat()


def test_release_card_displays_exact_opencode_integer(request, replay_clock, monkeypatch):
    from urllib.parse import urlsplit

    from playwright.sync_api import expect, sync_playwright

    from tests.test_benchmark_download_sources import budget
    from tests.test_benchmark_opencode import SELECTED, configured, endpoint

    server = request.getfixturevalue("pulse_live_server")

    monkeypatch.setattr(single_brand_chart, "cache", LocMemCache("pulse-exact-number", {}))
    monkeypatch.setattr(single_brand_chart, "_CHART_BUILD_INTERVAL_SECONDS", 0)
    captured_at = replay_clock("2026-11-30T05:28:06+00:00")
    contract = configured()
    product = contract.mappings.get(source_id="opencode").subject.product
    _, event, _, _ = confirmed(date(2026, 11, 10), product=product)
    payload = endpoint(tokens=100, updated=captured_at.isoformat())
    payload["usage"]["daily"] = [
        {**row, "date": day}
        for row, day in zip(payload["usage"]["daily"], ["2026-11-28", "2026-11-29"], strict=True)
    ]
    payload["usage"]["daily"][-1]["tokens"] = 9007199254740993123
    transport = budget(lambda request: httpx.Response(200, json=payload))
    run = persist_source(
        contract, "opencode", digest(["browser-exact-count", str(event.pk)]),
        fetch=lambda: sources.opencode(transport, SELECTED, now=captured_at),
        transport_budget=transport, source_metadata={"ingestion_mode": "direct"},
    )
    assert run.status == "success"
    replay_clock(captured_at + timedelta(seconds=1))

    with sync_playwright() as driver:
        browser = driver.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.route("**/*", lambda route: route.continue_() if (
            urlsplit(route.request.url).netloc == urlsplit(server.url).netloc
        ) else route.abort())
        page.goto(f"{server.url}/pulse?locale=en")
        card = page.locator(f'[data-pulse-event="{event.pk}"]')
        with page.expect_response(lambda response: "/general/chart/?" in response.url) as chart:
            card.locator('a[href*="#release-chart"]').click()
        reading, = [value for value in chart.value.json()["latest_observations"] if value["key"] == "opencode:tokens"]
        assert reading["source_date"] == "2026-11-29" and reading["value"] == "9007199254740993123"
        expect(page.locator("#ce-latest-values")).to_contain_text("9,007,199,254,740,993,123")
        browser.close()
