"""Request-boundary checks that do not need a database."""

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID

import pytest
from django.test import RequestFactory

from monitor import single_brand_chart


@pytest.fixture(autouse=True)
def clear_chart_throttle(monkeypatch):
    from django.core.cache.backends.locmem import LocMemCache

    monkeypatch.setattr(single_brand_chart, "cache", LocMemCache(None, {}))
    single_brand_chart.cache.clear()
    monkeypatch.setattr(single_brand_chart, "_LAST_BUILD_FINISHED", float("-inf"))
    monkeypatch.setattr(single_brand_chart, "_CHART_BUILD_INTERVAL_SECONDS", 0)


def test_selected_product_is_passed_to_engine(monkeypatch):
    product = SimpleNamespace(product_key=UUID("d5278b36-2098-4648-a791-b4b696de0b6c"))
    filter_products = Mock(return_value=SimpleNamespace(first=lambda: product))
    monkeypatch.setattr(
        single_brand_chart,
        "_public_products",
        lambda: SimpleNamespace(filter=filter_products),
    )
    build = Mock(
        return_value={
            "product": {"key": str(product.product_key)},
            "lines": [],
            "notes": [],
        }
    )
    monkeypatch.setattr(single_brand_chart, "_calculate_chart", build)
    request = RequestFactory().get(
        "/general/chart/",
        {"product": str(product.product_key), "release_date": "2026-08-13"},
    )
    response = single_brand_chart.chart(request)
    assert response.status_code == 200
    assert build.call_args.args[0].target.date == date(2026, 8, 13)
    assert build.call_args.args[0].target.product_key == product.product_key


def test_chart_cache_reuses_result_but_update_recalculates(monkeypatch):
    product = SimpleNamespace(product_key=UUID("c3e65963-4a62-48be-8aef-d0d197abbc45"))
    monkeypatch.setattr(
        single_brand_chart,
        "_public_products",
        lambda: SimpleNamespace(
            filter=lambda **kwargs: SimpleNamespace(first=lambda: product)
        ),
    )
    store = {}
    monkeypatch.setattr(single_brand_chart.cache, "get", lambda key: store.get(key))
    monkeypatch.setattr(
        single_brand_chart.cache,
        "set",
        lambda key, value, timeout: store.update({key: value}),
    )
    build = Mock(return_value={"product": {}, "lines": [], "notes": []})
    monkeypatch.setattr(single_brand_chart, "_calculate_chart", build)
    params = {"product": str(product.product_key), "release_date": "2026-08-13"}
    assert (
        single_brand_chart.chart(
            RequestFactory().get("/general/chart/", params)
        ).status_code
        == 200
    )
    assert (
        single_brand_chart.chart(
            RequestFactory().get("/general/chart/", params)
        ).status_code
        == 200
    )
    assert build.call_count == 1
    # Anonymous ?refresh=1 must not bust cache (Finding #21).
    assert (
        single_brand_chart.chart(
            RequestFactory().get("/general/chart/", dict(params, refresh="1"))
        ).status_code
        == 200
    )
    assert build.call_count == 1
    refresh_req = RequestFactory().get("/general/chart/", dict(params, refresh="1"))
    refresh_req.user = SimpleNamespace(is_authenticated=True, is_staff=True)
    assert single_brand_chart.chart(refresh_req).status_code == 200
    assert build.call_count == 2


def test_cached_chart_translation_does_not_change_other_locales(monkeypatch):
    product = SimpleNamespace(product_key=UUID("bb7ca324-a8cb-4f09-a9d0-347c4caf9bc3"))
    monkeypatch.setattr(single_brand_chart, "_public_products", lambda: SimpleNamespace(filter=lambda **kwargs: SimpleNamespace(first=lambda: product)))
    store = {}
    monkeypatch.setattr(single_brand_chart.cache, "get", lambda key: store.get(key))
    monkeypatch.setattr(single_brand_chart.cache, "set", lambda key, value, timeout: store.update({key: value}))
    monkeypatch.setattr(single_brand_chart, "_calculate_chart", lambda request: {"product": {}, "lines": [{"label": "Brand posts", "unit": "posts"}], "notes": []})
    params = {"product": str(product.product_key), "release_date": "2026-08-13"}
    ja = single_brand_chart.chart(RequestFactory().get("/general/chart/", dict(params, lang="ja")))
    en = single_brand_chart.chart(RequestFactory().get("/general/chart/", dict(params, lang="en")))
    import json
    assert json.loads(ja.content)["lines"][0]["label"] != "Brand posts"
    assert json.loads(en.content)["lines"][0]["label"] == "Brand posts"


def test_chart_rejects_concurrent_uncached_builds(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    product = SimpleNamespace(product_key=UUID("c3e65963-4a62-48be-8aef-d0d197abbc45"))
    monkeypatch.setattr(
        single_brand_chart,
        "_public_products",
        lambda: SimpleNamespace(
            filter=lambda **kwargs: SimpleNamespace(first=lambda: product)
        ),
    )
    monkeypatch.setattr(single_brand_chart.cache, "get", lambda key: None)
    monkeypatch.setattr(single_brand_chart.cache, "set", lambda *args, **kwargs: None)
    started, finish = Event(), Event()

    def build(_request):
        started.set()
        assert finish.wait(timeout=3)
        return {"product": {}, "lines": [], "notes": []}

    monkeypatch.setattr(single_brand_chart, "_calculate_chart", build)
    params = {"product": str(product.product_key), "release_date": "2026-08-13"}
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(
            single_brand_chart.chart, RequestFactory().get("/general/chart/", params)
        )
        try:
            assert started.wait(timeout=3)
            second = single_brand_chart.chart(
                RequestFactory().get("/general/chart/", params)
            )
            assert second.status_code == 429
            assert second["Retry-After"] == "0"
        finally:
            finish.set()
        assert first.result(timeout=3).status_code == 200


def test_chart_limits_repeated_uncached_requests(monkeypatch):
    product = SimpleNamespace(product_key=UUID("f71d6dc7-2dc1-408f-8e48-7f09c5163544"))
    monkeypatch.setattr(
        single_brand_chart,
        "_public_products",
        lambda: SimpleNamespace(
            filter=lambda **kwargs: SimpleNamespace(first=lambda: product)
        ),
    )
    monkeypatch.setattr(single_brand_chart.cache, "get", lambda key: None)
    monkeypatch.setattr(single_brand_chart.cache, "set", lambda *args, **kwargs: None)
    monkeypatch.setattr(single_brand_chart, "_CHART_BUILD_INTERVAL_SECONDS", 3)
    monkeypatch.setattr(single_brand_chart.clock, "monotonic", lambda: 100)
    build = Mock(return_value={"product": {}, "lines": [], "notes": []})
    monkeypatch.setattr(single_brand_chart, "_calculate_chart", build)
    params = {
        "product": str(product.product_key),
        "release_date": "2026-08-13",
        "refresh": "1",
    }
    assert (
        single_brand_chart.chart(
            RequestFactory().get("/general/chart/", params)
        ).status_code
        == 200
    )
    busy = single_brand_chart.chart(RequestFactory().get("/general/chart/", params))
    assert busy.status_code == 429
    assert busy["Retry-After"] == "3"
    assert build.call_count == 1


def test_compact_date_is_rejected_before_database(monkeypatch):
    access = Mock(side_effect=AssertionError("should not query the database"))
    monkeypatch.setattr(
        single_brand_chart, "_public_products", lambda: SimpleNamespace(filter=access)
    )
    request = RequestFactory().get(
        "/general/chart/",
        {"product": "d5278b36-2098-4648-a791-b4b696de0b6c", "release_date": "20260813"},
    )
    assert single_brand_chart.chart(request).status_code == 400


def test_single_product_chart_preserves_observed_zero_and_missing_metric(monkeypatch):
    from core import chart_engine

    anchor = date(2026, 8, 13)
    product = SimpleNamespace(
        product_key=UUID("d5278b36-2098-4648-a791-b4b696de0b6c"),
        display_name="Example",
        repo_id="lab/example",
        brand_id="lab",
    )
    mapping = SimpleNamespace(source_id="hf", external_identifier="lab/example")
    metric = SimpleNamespace(
        mapping=mapping, selection=SimpleNamespace(metric_key="downloads")
    )
    resolved = SimpleNamespace(
        target=SimpleNamespace(
            date=anchor, product=product, anchor_source="test", reviewed=False
        ),
        metrics=(metric,),
    )
    monkeypatch.setattr(
        chart_engine, "validate_request", lambda *args, **kwargs: resolved
    )
    monkeypatch.setattr(
        chart_engine,
        "_single_brand_discussion",
        lambda *args, **kwargs: {"daily": {}, "status": "stored_only"},
    )
    monkeypatch.setattr(chart_engine, "_unmapped_exact_values", lambda *args: {})
    points = [
        {"date": (anchor + timedelta(days=i)).isoformat(), "value": 10}
        for i in range(7)
    ]
    points.extend(
        [
            {"date": (anchor + timedelta(days=7)).isoformat(), "value": 0},
            {"date": (anchor + timedelta(days=8)).isoformat(), "value": None},
        ]
    )
    monkeypatch.setattr(
        chart_engine,
        "metric_series",
        lambda *args, **kwargs: {"status": "available", "points": points},
    )
    request = SimpleNamespace(
        comparison=None,
        history_mode="hindsight",
        start=datetime(2026, 8, 1, tzinfo=UTC),
        end=datetime(2026, 9, 1, tzinfo=UTC),
        cutoff=datetime(2026, 9, 2, tzinfo=UTC),
    )
    result = chart_engine.build_single_brand_chart(request)
    hf = next(line for line in result["lines"] if line["key"] == "hf:downloads")
    assert hf["points"][21]["raw"] == 0
    assert hf["points"][22]["raw"] is None
    assert (
        next(line for line in result["lines"] if line["key"] == "opencode:tokens")[
            "status"
        ]
        == "mapping_unavailable"
    )


def test_failed_mapped_read_does_not_show_partial_fallback(monkeypatch):
    from core import chart_engine

    anchor = date(2026, 8, 13)
    product = SimpleNamespace(
        product_key=UUID("d5278b36-2098-4648-a791-b4b696de0b6c"),
        display_name="Example",
        repo_id="lab/example",
        brand_id="lab",
    )
    mapping = SimpleNamespace(source_id="hf", external_identifier="lab/example")
    metric = SimpleNamespace(
        mapping=mapping, selection=SimpleNamespace(metric_key="downloads")
    )
    resolved = SimpleNamespace(
        target=SimpleNamespace(
            date=anchor, product=product, anchor_source="test", reviewed=False
        ),
        metrics=(metric,),
    )
    monkeypatch.setattr(
        chart_engine, "validate_request", lambda *args, **kwargs: resolved
    )
    monkeypatch.setattr(
        chart_engine, "_single_brand_discussion", lambda *args: {"daily": {}}
    )
    monkeypatch.setattr(
        chart_engine,
        "metric_series",
        lambda *args, **kwargs: {
            "status": "unavailable",
            "reason": "evidence_limit",
            "points": [],
        },
    )
    fallback = Mock(return_value={"2026-08-13": {"value": 7}})
    monkeypatch.setattr(chart_engine, "_unmapped_exact_values", fallback)
    request = SimpleNamespace(
        comparison=None,
        history_mode="hindsight",
        start=datetime(2026, 8, 1, tzinfo=UTC),
        end=datetime(2026, 9, 1, tzinfo=UTC),
        cutoff=datetime(2026, 9, 2, tzinfo=UTC),
    )
    result = chart_engine.build_single_brand_chart(request)
    hf = next(line for line in result["lines"] if line["key"] == "hf:downloads")
    assert hf["status"] == "evidence_limit"
    assert hf["observed_dates"] == 0
    fallback.assert_not_called()


def test_chart_cache_is_shared_across_processes_and_expires(tmp_path):
    """Independent workers reuse a chart, and old charts expire after five minutes."""
    import subprocess
    import sys

    from django.core.cache.backends.filebased import FileBasedCache

    store = FileBasedCache(str(tmp_path), {"TIMEOUT": 300})
    store.set("chart-example", {"points": [1, None, 0]}, timeout=300)
    code = (
        "import json,sys; from django.core.cache.backends.filebased import FileBasedCache; "
        "print(json.dumps(FileBasedCache(sys.argv[1], {}).get('chart-example')))"
    )
    observed = subprocess.check_output(
        [sys.executable, "-c", code, str(tmp_path)], text=True
    )
    import json

    assert json.loads(observed) == {"points": [1, None, 0]}
    store.set("expired-chart", {"points": [1]}, timeout=-1)
    assert FileBasedCache(str(tmp_path), {}).get("expired-chart") is None
    assert single_brand_chart._CHART_CACHE_SECONDS == 300


def test_cache_io_failure_does_not_break_chart(monkeypatch):
    product = SimpleNamespace(product_key=UUID("d42666c5-4ac1-4d7d-b818-51cb755191fd"))
    monkeypatch.setattr(
        single_brand_chart, "_public_products",
        lambda: SimpleNamespace(filter=lambda **kwargs: SimpleNamespace(first=lambda: product)),
    )
    monkeypatch.setattr(single_brand_chart.cache, "get", Mock(side_effect=OSError("unavailable")))
    monkeypatch.setattr(single_brand_chart.cache, "set", Mock(side_effect=OSError("unavailable")))
    build = Mock(return_value={"product": {}, "lines": [], "notes": []})
    monkeypatch.setattr(single_brand_chart, "_calculate_chart", build)
    request = RequestFactory().get(
        "/general/chart/", {"product": str(product.product_key), "release_date": "2026-08-13"}
    )
    assert single_brand_chart.chart(request).status_code == 200
    assert build.call_count == 1


def test_explicit_refresh_invalidates_default_example_cache(monkeypatch):
    import json

    product = SimpleNamespace(product_key=UUID("01e3dd37-c83a-46c5-9e96-c83ff651f5a8"))
    monkeypatch.setattr(
        single_brand_chart, "_public_products",
        lambda: SimpleNamespace(filter=lambda **kw: SimpleNamespace(first=lambda: product)),
    )
    count = 0

    def calculate(request):
        nonlocal count
        count += 1
        return {
            "product": {"anchor_source": request.target.source},
            "as_of": count,
            "lines": [],
            "notes": [],
        }

    monkeypatch.setattr(single_brand_chart, "_calculate_chart", calculate)
    factory = RequestFactory()
    first = json.loads(single_brand_chart.chart(factory.get("/general/chart/")).content)
    params = {"product": str(product.product_key), "release_date": "2026-08-13", "refresh": "1"}
    refresh_req = factory.get("/general/chart/", params)
    refresh_req.user = SimpleNamespace(is_authenticated=True, is_staff=True)
    refreshed = json.loads(single_brand_chart.chart(refresh_req).content)
    again = json.loads(single_brand_chart.chart(factory.get("/general/chart/")).content)
    assert (first["as_of"], refreshed["as_of"], again["as_of"]) == (1, 2, 3)
    assert again["product"]["anchor_source"] == "owner-confirmed"


def test_chart_build_lock_blocks_other_worker(monkeypatch, tmp_path):
    import subprocess
    import sys

    from django.core.cache.backends.filebased import FileBasedCache

    product = SimpleNamespace(product_key=UUID("db2ee0af-ea53-4d37-a99a-e601ca770c7f"))
    monkeypatch.setattr(
        single_brand_chart, "_public_products",
        lambda: SimpleNamespace(filter=lambda **kw: SimpleNamespace(first=lambda: product)),
    )
    monkeypatch.setattr(single_brand_chart, "cache", FileBasedCache(str(tmp_path), {}))
    build = Mock(return_value={"product": {}, "lines": [], "notes": []})
    monkeypatch.setattr(single_brand_chart, "_calculate_chart", build)
    code = (
        "import fcntl,sys; f=open(sys.argv[1],'a+'); "
        "fcntl.flock(f,fcntl.LOCK_EX); print('ready',flush=True); sys.stdin.read()"
    )
    process = subprocess.Popen(
        [sys.executable, "-u", "-c", code, str(tmp_path / single_brand_chart._build_lock_name(product.product_key, date(2026, 8, 13)))],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    try:
        assert process.stdout.readline().strip() == "ready"
        request = RequestFactory().get("/general/chart/", {
            "product": str(product.product_key), "release_date": "2026-08-13", "refresh": "1",
        })
        assert single_brand_chart.chart(request).status_code == 429
        build.assert_not_called()
    finally:
        process.stdin.close()
        assert process.wait(timeout=5) == 0
        process.stdout.close()
    assert single_brand_chart.chart(request).status_code == 200
    assert build.call_count == 1


def test_release_cache_distinguishes_evidence_and_refreshes_empty_result(monkeypatch):
    import json
    from uuid import uuid4

    from core import release_chart_handoff

    dossier_id, product_key, claim_id = uuid4(), uuid4(), uuid4()
    evidence = SimpleNamespace(
        dossier_id=dossier_id,
        product_key=product_key,
        date=date(2026, 8, 13),
        source="p2-qualified",
        review_id=None,
        claim_id=claim_id,
        fingerprint="a" * 64,
        update_date=None,
        milestone_kind="announcement",
    )
    resolve = Mock(return_value=evidence)
    monkeypatch.setattr(release_chart_handoff, "resolve_pulse_chart_release", resolve)
    monkeypatch.setattr(
        single_brand_chart, "_metric_cache_version", lambda *args, **kwargs: "0:0:0:0:0"
    )
    monkeypatch.setattr(single_brand_chart, "_RELEASE_META_CACHE_SECONDS", 0)
    values = []

    def calculate(request):
        assert request.target.dossier_id == dossier_id
        return {
            "product": {},
            "notes": [],
            "lines": [
                {"label": "Brand posts", "unit": "posts", "values": list(values)}
            ],
        }

    build = Mock(side_effect=calculate)
    monkeypatch.setattr(single_brand_chart, "_calculate_chart", build)
    factory = RequestFactory()

    def read(staff=False, **params):
        req = factory.get("/general/chart/", {"release": str(dossier_id), **params})
        if staff:
            req.user = SimpleNamespace(is_authenticated=True, is_staff=True)
        response = single_brand_chart.chart(req)
        assert response.status_code == 200
        return json.loads(response.content)["lines"][0]["values"]

    assert read() == []
    values.append(0)
    assert read() == []
    assert read(refresh="1") == []
    assert read(staff=True, refresh="1") == [0]
    assert read() == [0]
    evidence.fingerprint = "b" * 64
    values.append(18)
    assert read() == [0, 18]
    assert build.call_count == 3
    resolve.side_effect = ValueError("superseded release")
    assert (
        single_brand_chart.chart(
            factory.get("/general/chart/", {"release": str(dossier_id)})
        ).status_code
        == 400
    )
    assert build.call_count == 3


@pytest.mark.parametrize(
    "params",
    [
        {"release": "invalid"},
        {"release": ""},
        {
            "release": "e9a554f5-d5d7-4303-a92d-be8fcc80830b",
            "release_date": "2026-10-01",
        },
        {"release": "e9a554f5-d5d7-4303-a92d-be8fcc80830b", "product": ""},
    ],
)
def test_invalid_release_link_does_not_fall_back_to_manual(params):
    response = single_brand_chart.chart(RequestFactory().get("/general/chart/", params))
    assert response.status_code == 400

def test_template_discovery_bounds_each_source_without_dropping_other_sources(monkeypatch):
    from uuid import uuid4

    from core import chart_engine

    product = uuid4()
    config = {
        "arena": {"definitions": [{"metric_key": key} for key in ("rating", "rank")]}
    }
    mappings = [
        SimpleNamespace(
            pk=uuid4(),
            contract_id=uuid4(),
            source_id="arena",
            subject=SimpleNamespace(product_id=product),
            contract=SimpleNamespace(source_configuration=config),
        )
        for _ in range(51)
    ]
    query = Mock()
    query.select_related.return_value.order_by.return_value = query
    query.filter.side_effect = lambda source_id: {
        "arena": mappings,
        "github": list(range(101)),
    }.get(source_id, [])
    monkeypatch.setattr(
        chart_engine.SourceSubjectMapping.objects, "filter", lambda **_: query
    )
    selections, lookup, limited = chart_engine._discover_metrics(
        {product}, single_template=True
    )
    assert len(selections) == 102 and len(lookup) == 51
    assert limited == ("github",)
