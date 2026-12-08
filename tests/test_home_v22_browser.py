"""Browser fidelity net for the fixture-backed public root route.

This is deliberately not a screenshot baseline: the canonical mockup is served
over HTTP beside Django's static live server and remains the comparison source.
Reports and paired PNGs are retained outside the checkout for review.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlparse

import pytest
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.db import connection
from django.test import Client, override_settings
from django.test.utils import CaptureQueriesContext
from playwright.sync_api import BrowserContext, Page, expect, sync_playwright

from core.models import Brand, Post, PostBrand, PostUnsanctionedFlag
from monitor.views import _build_brand_chart_payload, _clear_home_pulse_cache
from tests.mockup_spec import DEFAULT_SOURCE, MockupSpec, load_spec
from tests.shell_diff import AUTHORED_REGIONS, parse_rendered_html, select_one
from tests.v22_support import (
    V22_TEST_USER_EMAIL,
    fixture_from_oracle,
    seed_real_home_orm,
    seed_v22_metadata_regression_orm,
)

pytestmark = pytest.mark.requires_postgres

_HOME_CHART_BRAND_PRIORITY = (
    "llama",
    "deepseek",
    "qwen",
    "nemo_megatron",
    "minimax",
    "glm",
    "mimo",
    "moonshot_kimi",
    "inclusionai",
    "mistral",
    "stepfun",
    "ernie",
    "hunyuan",
    "doubao",
    "yi",
    "sensechat",
    "exaone",
    "kuaishou",
    "sakana_ai",
    "upstage",
    "chatglm",
    "gemma",
    "kwaiyii",
    "seed",
    "sensenova",
    "wenxin",
    "gemini",
    "gpt",
    "claude",
    "grok",
)
_HOME_CHART_BRAND_RANK = {
    nickname: index for index, nickname in enumerate(_HOME_CHART_BRAND_PRIORITY)
}


def _live_brand_nicknames() -> list[str]:
    nicknames = list(
        Brand.objects.filter(is_sentinel=False)
        .values_list("nickname", flat=True)
    )
    return sorted(
        nicknames,
        key=lambda nickname: (
            _HOME_CHART_BRAND_RANK.get(nickname, len(_HOME_CHART_BRAND_RANK)),
            nickname,
        ),
    )

VIEWPORTS = {
    "desktop": {"width": 1440, "height": 960},
    "mobile": {"width": 390, "height": 844},
}
# The authored visual oracle is bilingual. Product-locale tests separately
# cover the complete three-locale selector.
LOCALES = ("zh_cn", "en")
PRODUCT_LOCALES = ("zh_cn", "en", "ja")
REGION_SELECTORS = dict(AUTHORED_REGIONS)
STYLE_PROPERTIES = ("display", "boxSizing", "fontFamily", "lineHeight")
# Paired captures and a changed-pixel report are kept for review.  The former
# 0.45 changed-pixel ceiling against the dark v22 mockup is retired: the
# approved General-style target
# (docs/iterations/2026-10-28-183433-general-style-bridgewright-target.md)
# replaces the mockup as the homepage's visual oracle, so a light re-skin
# differs on nearly every pixel.  Structure, regions and geometry are still
# asserted; the reviewed Cyber-Quan candidate goldens are the pixel check.
PIXEL_DELTA = 32
DEFAULT_BROWSER_ARTIFACT_RETENTION = 10
DEFAULT_BROWSER_REPORT_ROOT = Path(__file__).resolve().parents[1] / ".pytest-tmp" / "browser-artifacts"
V22_BROWSER_TEST_STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}


class _QuietStaticHandler(SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass


@contextmanager
def serve_mockup_over_http() -> Iterator[str]:
    """Expose the authored source to Chromium without a ``file://`` escape."""
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        partial(_QuietStaticHandler, directory=str(DEFAULT_SOURCE.parent)),
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/{DEFAULT_SOURCE.name}"
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def _prune_default_artifact_runs(root: Path, *, keep: int) -> None:
    """Best-effort cleanup that never removes the report being written."""
    runs = sorted(
        (path for path in root.iterdir() if path.is_dir() and not path.is_symlink()),
        key=lambda path: (path.stat().st_mtime, path.name),
    )
    stale_runs = runs[:-keep] if keep else runs
    for run in stale_runs:
        shutil.rmtree(run, ignore_errors=True)


def _artifact_dir() -> Path:
    configured = os.environ.get("V22_BROWSER_REPORT_DIR")
    root = Path(configured) if configured else DEFAULT_BROWSER_REPORT_ROOT
    root.mkdir(parents=True, exist_ok=True)
    if not configured:
        _prune_default_artifact_runs(root, keep=DEFAULT_BROWSER_ARTIFACT_RETENTION - 1)
    path = root / datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    path.mkdir(exist_ok=True)
    return path


def test_default_browser_artifact_retention_is_bounded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The default report root remains inspectable without growing forever."""
    monkeypatch.delenv("V22_BROWSER_REPORT_DIR", raising=False)
    root = tmp_path / "browser-artifacts"
    monkeypatch.setitem(globals(), "DEFAULT_BROWSER_REPORT_ROOT", root)
    for index in range(10):
        (root / f"old-{index}").mkdir(parents=True)

    artifact_dir = _artifact_dir()

    assert artifact_dir.is_dir()
    assert len([path for path in root.iterdir() if path.is_dir()]) <= DEFAULT_BROWSER_ARTIFACT_RETENTION


def test_configured_browser_artifact_dir_is_not_pruned(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An explicit report directory retains every artifact for its owner."""
    root = tmp_path / "operator-reports"
    for index in range(DEFAULT_BROWSER_ARTIFACT_RETENTION):
        (root / f"old-{index}").mkdir(parents=True)
    monkeypatch.setenv("V22_BROWSER_REPORT_DIR", str(root))

    artifact_dir = _artifact_dir()

    assert artifact_dir.is_dir()
    assert len([path for path in root.iterdir() if path.is_dir()]) == DEFAULT_BROWSER_ARTIFACT_RETENTION + 1


def _freeze_clock(context: BrowserContext) -> None:
    """Make the initial timezone widget value deterministic and non-placeholder."""
    context.add_init_script(
        """
        (() => {
          const NativeDate = Date;
          const fixed = Date.UTC(2026, 7, 10, 12, 34, 0);
          class FixedDate extends NativeDate {
            constructor(...args) { super(...(args.length ? args : [fixed])); }
            static now() { return fixed; }
          }
          FixedDate.parse = NativeDate.parse;
          FixedDate.UTC = NativeDate.UTC;
          window.Date = FixedDate;
        })();
        """
    )


def _record_current_harvest() -> None:
    """Certify scheduled coverage through now; the 1-day chart ends at coverage."""
    from tests.test_chart_harvest_coverage import record_harvest

    now = datetime.now(UTC)
    record_harvest(now, finished_at=now, staggered=False)


def _cookie_payload(client: Client, base_url: str) -> list[dict[str, str]]:
    return [
        {"name": name, "value": morsel.value, "url": base_url}
        for name, morsel in client.cookies.items()
    ]


def _computed_styles(page: Page) -> dict[str, dict[str, str]]:
    return page.evaluate(
        """({selectors, properties}) => Object.fromEntries(
          Object.entries(selectors).map(([region, selector]) => {
            const element = document.querySelector(selector);
            if (!element) return [region, null];
            const style = getComputedStyle(element);
            return [region, Object.fromEntries(properties.map((name) => [name, style[name]]))];
          })
        )""",
        {"selectors": REGION_SELECTORS, "properties": STYLE_PROPERTIES},
    )


def _relative_geometry(page: Page, root_selector: str) -> dict[str, dict[str, float]]:
    return page.evaluate(
        """({rootSelector, selectors}) => {
          const root = document.querySelector(rootSelector)?.getBoundingClientRect();
          if (!root || !root.width || !root.height) return {__root_missing__: true};
          const normal = (value) => Math.round(value * 10000) / 10000;
          const entry = (selector) => {
            const rect = document.querySelector(selector)?.getBoundingClientRect();
            if (!rect) return null;
            return {
              x: normal((rect.left - root.left) / root.width),
              y: normal((rect.top - root.top) / root.height),
              width: normal(rect.width / root.width),
              height: normal(rect.height / root.height),
            };
          };
          return Object.fromEntries(Object.entries(selectors).map(([region, selector]) => [region, entry(selector)]));
        }""",
        {"rootSelector": root_selector, "selectors": REGION_SELECTORS},
    )


def _pixel_report(page: Page, actual: bytes, reference: bytes) -> dict[str, float | int]:
    """Compare PNGs in Chromium, avoiding a Pillow/ImageMagick test dependency."""
    return page.evaluate(
        """async ({actual, reference, delta}) => {
          const decode = (source) => new Promise((resolve, reject) => {
            const image = new Image();
            image.onload = () => resolve(image);
            image.onerror = reject;
            image.src = source;
          });
          const [left, right] = await Promise.all([decode(actual), decode(reference)]);
          if (left.width !== right.width || left.height !== right.height) {
            return {width: left.width, height: left.height, reference_width: right.width,
                    reference_height: right.height, changed_fraction: 1, mean_channel_delta: 255};
          }
          const canvas = document.createElement('canvas');
          canvas.width = left.width;
          canvas.height = left.height;
          const context = canvas.getContext('2d', {willReadFrequently: true});
          context.drawImage(left, 0, 0);
          const leftPixels = context.getImageData(0, 0, canvas.width, canvas.height).data;
          context.clearRect(0, 0, canvas.width, canvas.height);
          context.drawImage(right, 0, 0);
          const rightPixels = context.getImageData(0, 0, canvas.width, canvas.height).data;
          let changed = 0;
          let sum = 0;
          for (let index = 0; index < leftPixels.length; index += 4) {
            const distance = Math.max(
              Math.abs(leftPixels[index] - rightPixels[index]),
              Math.abs(leftPixels[index + 1] - rightPixels[index + 1]),
              Math.abs(leftPixels[index + 2] - rightPixels[index + 2])
            );
            sum += distance;
            if (distance > delta) changed += 1;
          }
          const pixels = leftPixels.length / 4;
          return {width: canvas.width, height: canvas.height, reference_width: canvas.width,
                  reference_height: canvas.height, changed_fraction: changed / pixels,
                  mean_channel_delta: sum / pixels};
        }""",
        {
            "actual": "data:image/png;base64," + base64.b64encode(actual).decode("ascii"),
            "reference": "data:image/png;base64," + base64.b64encode(reference).decode("ascii"),
            "delta": PIXEL_DELTA,
        },
    )


def _assert_parser_regions(page: Page, spec: MockupSpec, *, locale: str, viewport: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    rendered = parse_rendered_html(page.content())
    for region, selector in REGION_SELECTORS.items():
        count = page.locator(selector).count()
        counts[region] = count
        assert count == 1, (
            "v22 browser DOM mismatch: "
            f"region={region!r}; selector={selector!r}; count={count}; "
            f"locale={locale!r}; viewport={viewport!r}; oracle_source={str(spec.source)!r}"
        )
        # Reuse the oracle-aware parser diagnostic rather than treating a
        # browser selector alone as proof that the authored node is valid.
        select_one(
            rendered,
            selector=selector,
            locale=locale,
            viewport=viewport,
            oracle_source=str(spec.source),
        )
    return counts


def _why_first_browser_snapshot(
    *,
    window_days: int,
    brand_key: str,
    display_name: str,
    volume_change: str,
    selected_posts: int,
    prior_posts: int,
    include_mix: bool,
    as_of: datetime,
) -> dict[str, object]:
    """Closed synthetic facts for rendered schema-three browser proof."""
    evidence = [
        {
            "evidence_id": f"{brand_key}_{window_days}_downloads",
            "source_cluster_id": f"{brand_key}_{window_days}_source_one",
            "theme_cluster_id": "downloads_and_intelligence",
            "author_group_id": f"{brand_key}_{window_days}_author_one",
            "excerpt": (
                f"A user reported downloading {display_name} more often and "
                "described improved intelligence in hands-on work."
            ),
            "roles": ["recurring_theme"],
            "source_flags": {
                "official": False,
                "post_kind": "source_post",
                "metrics_observed": True,
                "occurrence_source": "original_post",
            },
            "post_type_keys": ["hands_on"],
            "discourse_keys": ["technical_analysis"],
            "sentiment_keys": ["positive"],
        },
        {
            "evidence_id": f"{brand_key}_{window_days}_release",
            "source_cluster_id": f"{brand_key}_{window_days}_source_two",
            "theme_cluster_id": "downloads_and_intelligence",
            "author_group_id": f"{brand_key}_{window_days}_author_two",
            "excerpt": (
                f"A separate post discussed {display_name}'s latest model release "
                "and reported more downloads after trying it."
            ),
            "roles": ["recurring_theme"],
            "source_flags": {
                "official": False,
                "post_kind": "source_post",
                "metrics_observed": True,
                "occurrence_source": "original_post",
            },
            "post_type_keys": ["hands_on"],
            "discourse_keys": ["technical_analysis"],
            "sentiment_keys": ["positive"],
        },
    ]
    metadata = {
        "selected_coverage_ratio": "1.000000",
        "prior_coverage_ratio": "1.000000",
        "labels": [],
    }
    post_type = dict(metadata)
    sentiment = dict(metadata)
    if include_mix:
        post_type["labels"] = [
            {
                "key": "hands_on",
                "selected_count": 16,
                "prior_count": 10,
                "selected_basis_count": selected_posts,
                "prior_basis_count": prior_posts,
                "brand_change_pp": "6.000000",
            }
        ]
        sentiment["labels"] = [
            {
                "key": "positive",
                "selected_count": 30,
                "prior_count": 20,
                "selected_basis_count": selected_posts,
                "prior_basis_count": prior_posts,
                "brand_change_pp": "10.000000",
            }
        ]
    candidate_id = f"{brand_key}:full_window"
    candidate = {
        "candidate_id": candidate_id,
        "brand_key": brand_key,
        "display_name_en": display_name,
        "display_name_zh_cn": display_name,
        "kind": "full_window",
        "start_at": (as_of - timedelta(days=window_days)).isoformat(),
        "end_at": as_of.isoformat(),
        "signals": [{"family": "post_type" if include_mix else "volume", "rank": 1}],
        "family_facts": {
            "volume": {
                "selected_count": selected_posts,
                "selected_authors": 40,
                "prior_count": prior_posts,
                "prior_authors": 35,
                "change_pct": volume_change,
                "comparison_state": "available",
            },
            "engagement": {
                "selected": {"eligible_count": selected_posts, "intensity": "5.0"},
                "prior": {"eligible_count": prior_posts, "intensity": "5.0"},
                "intensity_change_pct": "0.000000",
            },
            "post_type": post_type,
            "discourse": metadata,
            "sentiment": sentiment,
            "china_nationalism": metadata,
            "us_nationalism": metadata,
        },
        "metadata_trajectories": {},
        "episodes": [],
        "series": {
            "coarse": {
                "post_counts": [selected_posts // 2, selected_posts - selected_posts // 2],
                "author_counts": [20, 20],
                "engagement": {
                    "eligible_counts": [selected_posts // 2, selected_posts - selected_posts // 2],
                    "missing_counts": [0, 0],
                    "coverage_ratios": ["1.000000", "1.000000"],
                    "interactions": [100, 100],
                    "intensities": ["5.000000", "5.000000"],
                    "concentrations": ["0.200000", "0.200000"],
                    "post_kinds": {},
                },
            }
        },
        "evidence_allocation": {"role": "lead", "selected_count": 2},
        "evidence_support": {
            "official_source_count": 0,
            "distinct_author_group_count": 2,
            "distinct_source_cluster_count": 2,
            "event_claim_may_be_supported": True,
            "evidence_only_entity_may_be_supported": False,
        },
        "evidence": evidence,
    }
    return {
        "snapshot_schema_version": 1,
        "window_days": window_days,
        "as_of": as_of.isoformat(),
        "coverage": {
            "selected": {"state": "sufficient", "ratio": "1.000000"},
            "prior": {"state": "sufficient", "ratio": "1.000000"},
        },
        "unresolved_backlog_intervals": [],
        "comparison_suppressed_reasons": [],
        "comparison_allowed": True,
        "thresholds": {"minimum_coverage": "0.750000"},
        "evidence_policy": {"version": "browser-why-first-v1"},
        "series_axis": {"coarse": {"bucket_count": 2, "bucket_seconds": 3600}},
        "selection": {"candidate_count": 1},
        "candidates": [candidate],
    }


@override_settings(STORAGES=V22_BROWSER_TEST_STORAGES, SECURE_SSL_REDIRECT=False)
class PublicTrackedBrandsBrowserTests(StaticLiveServerTestCase):
    """Real configuration and collected company rows through anonymous controls."""

    def setUp(self) -> None:
        super().setUp()
        from django.utils import timezone

        from x_monitor.config import load_config

        self.tracked = set(load_config(Path("config.yaml")).enabled_models)
        for nickname in self.tracked:
            Brand.objects.get_or_create(nickname=nickname, defaults={"display_name": nickname})
        self.companies = [f"call-a-browser-company-{index:03d}" for index in range(119)]
        Brand.objects.bulk_create([
            Brand(nickname=nickname, display_name=nickname) for nickname in self.companies
        ])
        for nickname in ("deepseek", self.companies[0]):
            post = Post.objects.create(
                tweet_id=f"public-tracked-{nickname}",
                text="A stored source post",
                created_at=timezone.now() - timedelta(hours=1),
            )
            PostBrand.objects.create(post=post, brand_id=nickname)
        _clear_home_pulse_cache()

    def test_trend_summary_follows_the_visible_pills_and_preserves_default_scope(self):
        from x_monitor.config import HeadlineNarrativeConfig

        serving = patch(
            "monitor.trend_narrative_projection._load_config",
            return_value=HeadlineNarrativeConfig(
                serving_enabled=True, activation_state="owner_override",
            ),
        )
        serving.start()
        self.addCleanup(serving.stop)
        _record_current_harvest()
        expected = [key for key in _live_brand_nicknames() if key in self.tracked]
        if "stepfun" in expected and "step" in expected:
            expected.remove("step")
        assert len(expected) == 21

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            page = browser.new_page(viewport=VIEWPORTS["mobile"], timezone_id="Asia/Tokyo")
            try:
                page.goto(f"{self.live_server_url}/?locale=en", wait_until="networkidle")
                cards = page.locator("[data-pw-headline-item]")
                expect(cards).to_have_count(21)
                assert cards.evaluate_all("nodes => nodes.map(n => n.dataset.pwBrandKey)") == expected

                cards.last.scroll_into_view_if_needed()
                box = cards.last.bounding_box()
                assert box and box["height"] > 0 and 0 <= box["y"] < VIEWPORTS["mobile"]["height"]

                with page.expect_response(lambda r: "/chart.html?" in r.url):
                    page.locator('[data-pw-window-btn="7"]').click()
                expect(page.locator("[data-pw-headline]")).to_have_attribute("data-pw-window", "7")
                expect(cards).to_have_count(21)

                last = page.locator(f'[data-pw-pulse-entry="{expected[-1]}"]')
                first = page.locator(f'[data-pw-pulse-entry="{expected[0]}"]')
                last.click()
                expect(cards).to_have_count(1)
                expect(cards.first).to_have_attribute("data-pw-brand-key", expected[-1])
                first.click()
                expect(cards).to_have_count(2)
                assert cards.evaluate_all("nodes => nodes.map(n => n.dataset.pwBrandKey)") == [
                    expected[0], expected[-1],
                ]
            finally:
                browser.close()

    def test_one_meta_deselection_recovers_from_script_and_chart_gateway_errors(self):
        _record_current_harvest()
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                page = browser.new_page(viewport=VIEWPORTS["desktop"], timezone_id="Asia/Tokyo")
                store_requests = []
                chart_script_requests = []
                charts = []
                documents = []

                def first_gateway_error(route, attempts):
                    attempts.append(route.request.url)
                    if len(attempts) == 1:
                        route.fulfill(status=502, body="Bad Gateway")
                    else:
                        route.continue_()

                held_store = []
                def delay_recovered_store(route):
                    store_requests.append(route.request.url)
                    if len(store_requests) == 1:
                        route.fulfill(status=502, body="Bad Gateway")
                    else:
                        held_store.append(route)

                page.on("request", lambda req: documents.append(req.url)
                        if req.resource_type == "document" else None)
                page.route("**/pw-filter-store*.js*", delay_recovered_store)
                page.route("**/pw-chart*.js*", lambda route: first_gateway_error(route, chart_script_requests))
                page.goto(f"{self.live_server_url}/?window=7&locale=en", wait_until="domcontentloaded")
                page.wait_for_function("() => document.querySelector('script[data-reader-retry][src*=pw-filter-store]')")
                series = page.locator("canvas[data-home]").evaluate("c => JSON.parse(c.dataset.home).series")
                self.assertIn("llama", series)
                page.route("**/chart.html?**", lambda route: first_gateway_error(route, charts))
                page.locator('[data-group="brands"]').press("Enter")
                page.locator('.is-portaled input[data-pw-filter-group="brands"][value="llama"]').uncheck()
                self.assertIsNone(page.evaluate("window.pwFilter"))
                self.assertEqual(len(held_store), 1)
                held_store[0].continue_()
                page.wait_for_function("""() => {
                    const chart = Chart.getChart(document.querySelector('canvas[data-home]'));
                    const labels = chart?.data.datasets.map(dataset => dataset.label) || [];
                    return labels.includes('qwen (total)') && !labels.includes('llama (total)');
                }""", timeout=6000)
                self.assertEqual(len(store_requests), 2)
                self.assertEqual(len(chart_script_requests), 2)
                self.assertEqual(len(charts), 2)
                self.assertEqual(charts[0], charts[1])
                self.assertEqual(len(documents), 1)
            finally:
                browser.close()

    def test_general_can_open_while_home_chart_recount_times_out(self):
        from threading import Event
        from time import monotonic

        from django.db import connection

        from monitor.each_request_budget import current_budget
        from monitor.views import _build_home_chart_payload

        started, recover = Event(), Event()

        def slow_source(execute, sql, params, many, context):
            if 'COUNT(' in sql and 'FROM "posts_brands"' in sql:
                started.set()
                return execute("SELECT pg_sleep(4)", None, False, context)
            return execute(sql, params, many, context)

        def trace_payload(window_days, *args, **kwargs):
            if window_days != 30 or recover.is_set():
                return _build_home_chart_payload(window_days, *args, **kwargs)
            budget = current_budget()
            budget.deadline = min(budget.deadline, monotonic() + 2)
            with connection.execute_wrapper(slow_source):
                return _build_home_chart_payload(window_days, *args, **kwargs)

        with (
            patch("monitor.views._build_home_chart_payload", side_effect=trace_payload),
            patch("monitor.home_count_summary.read_home_counts", return_value=None),
            sync_playwright() as playwright,
        ):
            browser = playwright.chromium.launch()
            try:
                page = browser.new_page(viewport=VIEWPORTS["desktop"], timezone_id="Asia/Tokyo")
                response = page.goto(f"{self.live_server_url}/?window=7&locale=en")
                self.assertEqual(response.status, 200)
                with page.expect_response(lambda r: "/chart.html?" in r.url and r.status == 503) as failed:
                    page.locator('[data-pw-window-btn="30"]').click()
                    self.assertTrue(started.wait(timeout=5), "30-day source recount never reached PostgreSQL")
                    general = browser.new_page()
                    general_response = general.goto(f"{self.live_server_url}/general/?lang=en")
                    self.assertEqual(general_response.status, 200)
                    self.assertEqual(general.locator("[data-panel]").count(), 4)
                self.assertEqual(failed.value.status, 503)
                page.wait_for_function(
                    "() => document.querySelector('[data-pw-chart]').dataset.pwRefreshFailed === 'true'",
                    timeout=10000,
                )
                self.assertEqual(
                    page.locator("canvas[data-home]").evaluate("c => JSON.parse(c.dataset.home).window_days"),
                    7,
                )
                recover.set()
                page.locator('[data-pw-window-btn="30"]').click()
                page.wait_for_function(
                    "() => JSON.parse(document.querySelector('canvas[data-home]').dataset.home).window_days === 30",
                )
            finally:
                browser.close()

    def test_descending_windows_and_timeout_feedback_use_one_click(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                page = browser.new_page(viewport=VIEWPORTS["desktop"], timezone_id="Asia/Tokyo")
                page.goto(f"{self.live_server_url}/?window=365&locale=en", wait_until="networkidle")
                for days in (365, 30, 7):
                    if days != 365:
                        page.locator(f'[data-pw-window-btn="{days}"]').click()
                    page.wait_for_function(
                        "days => JSON.parse(document.querySelector('canvas[data-home]').dataset.home).window_days === days && Number(document.querySelector('[data-pw-pulse]').dataset.pwWindow) === days",
                        arg=days,
                    )
                page.evaluate("""() => {
                  const realFetch = window.fetch.bind(window);
                  const realTimeout = window.setTimeout.bind(window);
                  window.__restoreChartTimeout = () => { window.setTimeout = realTimeout; };
                  window.__holdChart = true;
                  window.setTimeout = (fn, ms, ...args) => realTimeout(fn, ms === 12000 ? 30 : ms, ...args);
                  window.fetch = (input, options) => {
                    if (window.__holdChart && new URL(String(input), location.href).pathname === '/chart.html') {
                      return new Promise((resolve, reject) => options.signal.addEventListener('abort',
                        () => reject(new DOMException('Request timed out', 'AbortError')), {once: true}));
                    }
                    return realFetch(input, options);
                  };
                }""")
                page.locator('[data-pw-window-btn="30"]').click()
                page.wait_for_function(
                    "() => document.querySelector('[data-pw-chart]').dataset.pwRefreshFailed === 'true'",
                    timeout=2000,
                )
                self.assertEqual(page.locator('canvas[data-home]').evaluate("c => JSON.parse(c.dataset.home).window_days"), 7)
                status = page.locator('[data-pw-chart-status]')
                self.assertTrue(status.is_visible())
                self.assertGreater(status.bounding_box()["height"], 0)
                page.evaluate("window.__holdChart = false; window.__restoreChartTimeout()")
                page.locator('[data-pw-window-btn="30"]').click()
                page.wait_for_function(
                    "() => JSON.parse(document.querySelector('canvas[data-home]').dataset.home).window_days === 30",
                )
                self.assertEqual(page.locator('[data-pw-chart]').get_attribute('data-pw-refresh-failed'), 'false')
            finally:
                browser.close()

    def test_anonymous_menus_pulse_and_window_switches_use_configured_subjects(self):
        _record_current_harvest()
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                for viewport in (VIEWPORTS["desktop"], VIEWPORTS["mobile"]):
                    for locale in ("en", "zh_cn", "ja"):
                        with self.subTest(viewport=viewport, locale=locale):
                            context = browser.new_context(viewport=viewport, timezone_id="Asia/Tokyo")
                            try:
                                page = context.new_page()
                                page.goto(f"{self.live_server_url}/?locale={locale}", wait_until="networkidle")
                                page.wait_for_function("() => window.pwFilter && window.Chart")
                                self.assertEqual(page.locator("body").get_attribute("data-pw-locale"), locale)
                                self.assertEqual(set(page.locator('[data-pw-filter-group="brands"]').evaluate_all(
                                    "nodes => nodes.map(node => node.value)"
                                )), self.tracked)
                                page.locator('.filter-pill[data-group="brands"]').click()
                                self.assertTrue(page.locator('[data-pw-filter-group="brands"][value="deepseek"]').is_visible())
                                page.locator('.filter-pill[data-group="brands"]').click()
                                for window in (1, 7, 30, 365):
                                    if window != 1:
                                        page.locator(f'[data-pw-window-btn="{window}"]').click()
                                    page.wait_for_function(
                                        "window => JSON.parse(document.querySelector('canvas[data-home]').dataset.home).window_days === window",
                                        arg=window, timeout=12000,
                                    )
                                    payload = page.locator("canvas[data-home]").evaluate(
                                        "canvas => JSON.parse(canvas.dataset.home)"
                                    )
                                    self.assertEqual(set(payload["series"]), self.tracked)
                                    self.assertEqual({row["nickname"] for row in payload["pulse"]["entries"]}, self.tracked)
                                    self.assertEqual(payload["totals"]["deepseek"], 1)
                                    self.assertEqual(set(page.locator("[data-pw-pulse-entry]").evaluate_all(
                                        "nodes => nodes.map(node => node.dataset.pwPulseEntry)"
                                    )), self.tracked)
                                    self.assertEqual(page.locator("body").get_attribute("data-pw-locale"), locale)
                                    self.assertEqual(page.locator("[data-pw-chart]").get_attribute("data-pw-refresh-failed"), "false")
                                    page.locator("canvas[data-home]").wait_for(state="visible")
                                    box = page.locator("canvas[data-home]").bounding_box()
                                    self.assertIsNotNone(box)
                                    self.assertGreater(box["width"], 0)
                                    self.assertGreater(box["height"], 0)
                            finally:
                                context.close()
            finally:
                browser.close()
        self.assertEqual(Brand.objects.filter(nickname__in=self.companies).count(), 119)
        self.assertTrue(PostBrand.objects.filter(brand_id=self.companies[0]).exists())


@override_settings(STORAGES=V22_BROWSER_TEST_STORAGES, SECURE_SSL_REDIRECT=False)
class HomeV22BrowserTests(StaticLiveServerTestCase):
    """Root-route, real-PostgreSQL browser proof for the visible shell."""

    def setUp(self) -> None:
        """Rebuild browser-visible fixtures after TransactionTestCase flushes."""
        super().setUp()
        self.fixture = fixture_from_oracle()
        seed_real_home_orm(self.fixture)
        # The authored shell fixture deliberately includes a configured closed tier.
        tracking = patch(
            "monitor.views._tracked_home_brand_nicknames",
            return_value=_HOME_CHART_BRAND_PRIORITY + ("dots",),
        )
        tracking.start()
        self.addCleanup(tracking.stop)
        _clear_home_pulse_cache()
        from django.contrib.auth import get_user_model

        self.browser_user = get_user_model().objects.create_user(
            username="v22-browser-verifier",
            email=V22_TEST_USER_EMAIL,
            password="v22-browser-test-only-password",
        )

    def _authenticated_cookies(self, locale: str) -> list[dict[str, str]]:
        client = Client(HTTP_HOST="localhost")
        client.force_login(self.browser_user)
        response = client.post(f"/locale/{locale}/", HTTP_REFERER="/")
        self.assertEqual(response.status_code, 302)
        return _cookie_payload(client, self.live_server_url)

    def _anonymous_cookies(self, locale: str) -> list[dict[str, str]]:
        client = Client(HTTP_HOST="localhost")
        response = client.post(f"/locale/{locale}/", HTTP_REFERER="/")
        self.assertEqual(response.status_code, 302)
        self.assertNotIn("_auth_user_id", client.session)
        self.assertEqual(client.get("/internal/").status_code, 302)
        return _cookie_payload(client, self.live_server_url)

    def _context_with_cookies(
        self, browser, cookies: list[dict[str, str]], viewport: dict[str, int]
    ) -> BrowserContext:
        context = browser.new_context(viewport=viewport, timezone_id="Asia/Tokyo")
        _freeze_clock(context)
        context.add_cookies(cookies)
        return context

    @override_settings(
        OLLIJA_STAGING_MODE=True,
        OLLIJA_STAGING_ALLOWED_EMAILS=frozenset({V22_TEST_USER_EMAIL}),
        # StaticLiveServerTestCase serves HTTP; hosted staging still redirects
        # to HTTPS under its normal Render settings.
        SECURE_SSL_REDIRECT=False,
    )
    def test_staging_one_day_feed_survives_locale_reload_at_dataset_cutoff(self) -> None:
        anchor = datetime(2026, 9, 18, 14, 45, 49, tzinfo=UTC)
        Post.objects.update(created_at=anchor - timedelta(hours=2))
        newest = Post.objects.order_by("tweet_id").first()
        self.assertIsNotNone(newest)
        Post.objects.filter(pk=newest.pk).update(created_at=anchor)
        _clear_home_pulse_cache()

        cookies = self._authenticated_cookies("en")
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = self._context_with_cookies(
                    browser,
                    cookies,
                    VIEWPORTS["desktop"],
                )
                context.route(
                    "https://unpkg.com/**",
                    lambda route: route.fulfill(
                        status=200,
                        content_type="application/javascript",
                        body="window.htmx = window.htmx || {};",
                    ),
                )
                page = context.new_page()
                try:
                    response = page.goto(
                        f"{self.live_server_url}/?window=1&locale=en",
                        wait_until="commit",
                    )
                    self.assertIsNotNone(response)
                    self.assertEqual(response.status, 200)
                    page.locator("[data-pw-feed-row]").first.wait_for()
                    before = page.locator("[data-pw-feed-row]").evaluate_all(
                        "rows => rows.map(row => row.dataset.tweetId)"
                    )
                    self.assertIn(newest.tweet_id, before)
                    self.assertEqual(
                        page.locator("body").get_attribute("data-pw-feed-now"),
                        (anchor + timedelta(microseconds=1)).isoformat(),
                    )
                    self.assertIn(
                        "just now",
                        page.locator(
                            f'[data-pw-feed-row][data-tweet-id="{newest.tweet_id}"] '
                            ".meta"
                        ).inner_text(),
                    )

                    with page.expect_navigation(wait_until="commit"):
                        page.locator('[data-pw-locale-btn="ja"]').click()
                    page.locator("[data-pw-feed-row]").first.wait_for()
                    after = page.locator("[data-pw-feed-row]").evaluate_all(
                        "rows => rows.map(row => row.dataset.tweetId)"
                    )
                    self.assertEqual(after, before)
                    self.assertEqual(
                        page.locator("body").get_attribute("data-pw-locale"),
                        "ja",
                    )
                finally:
                    context.close()
            finally:
                browser.close()

    def test_single_brand_chart_has_valid_htmx_refresh_trigger(self) -> None:
        cookies = self._authenticated_cookies("en")
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = self._context_with_cookies(
                    browser,
                    cookies,
                    VIEWPORTS["desktop"],
                )
                context.add_init_script(
                    """
                    window.__pwHtmxSyntaxErrors = [];
                    document.addEventListener('htmx:syntax:error', (event) => {
                      const detail = event.detail || {};
                      window.__pwHtmxSyntaxErrors.push({
                        token: detail.token || null,
                        source: detail.source || null,
                        message: detail.error ? detail.error.message : null,
                      });
                    }, true);
                    """
                )
                page = context.new_page()
                try:
                    response = page.goto(
                        f"{self.live_server_url}/brands/minimax/?locale=en",
                        wait_until="networkidle",
                    )
                    self.assertIsNotNone(response)
                    self.assertEqual(response.status, 200)
                    page.wait_for_function(
                        "() => window.htmx && window.htmx.version === '1.9.10'"
                    )
                    chart = page.locator("#brand-chart")
                    self.assertEqual(chart.count(), 1)
                    self.assertEqual(
                        chart.get_attribute("hx-trigger"),
                        "load, every 60s",
                    )
                    self.assertEqual(
                        page.locator("#api-spend").get_attribute("hx-trigger"),
                        "load, every 60s",
                    )
                    geometry = chart.bounding_box()
                    self.assertIsNotNone(geometry)
                    self.assertGreater(geometry["width"], 0)
                    self.assertGreater(geometry["height"], 0)
                    self.assertEqual(
                        page.evaluate("() => window.__pwHtmxSyntaxErrors"),
                        [],
                    )
                finally:
                    context.close()
            finally:
                browser.close()

    def _publish_why_first_browser_narrative(
        self,
        *,
        snapshot: dict[str, object],
        body_en: str,
        body_zh_cn: str,
        families: list[str],
        quantitative_fact_keys: list[tuple[str, str]],
        explanation_type: str,
        evidence_ids: list[str],
    ) -> None:
        from core.models import Brand
        from monitor.trend_narrative_candidates import project_provider_packet
        from monitor.trend_narrative_lifecycle import (
            mark_transport_completed,
            mark_transport_started,
            publish_generation,
            reserve_generation,
        )

        candidate = snapshot["candidates"][0]
        brand_key = candidate["brand_key"]
        display_name = candidate["display_name_en"]
        Brand.objects.update_or_create(
            nickname=brand_key,
            defaults={
                "display_name": display_name,
                "display_name_en": display_name,
                "display_name_zh_cn": display_name,
            },
        )
        facts = {
            (fact["family"], fact["metric"]): fact["fact_id"]
            for fact in project_provider_packet(snapshot)["candidates"][0][
                "quantitative_facts"
            ]
        }
        fact_ids = [facts[key] for key in quantitative_fact_keys]
        as_of = datetime.fromisoformat(snapshot["as_of"])
        window_days = snapshot["window_days"]
        candidate_id = candidate["candidate_id"]
        owner = f"browser-why-first-{window_days}"
        row = reserve_generation(
            source_cycle_id=owner,
            window_days=window_days,
            facts_as_of=as_of,
            semantic_fingerprint=f"{window_days:064x}",
            generation_facts=snapshot,
            publication_epoch=10,
            prompt_version="headline-v10-why-first-quantitative-color",
            provider="deepseek",
            provider_host="api.deepseek.com",
            llm_model_name="deepseek-v4-pro",
            owner=owner,
            now=as_of,
            lease_seconds=90,
            output_schema_version=3,
        )
        self.assertIsNotNone(row)
        self.assertTrue(
            mark_transport_started(
                row.pk,
                owner=owner,
                fence=row.claim_fence,
                now=as_of,
            )
        )
        self.assertTrue(
            mark_transport_completed(
                row.pk,
                owner=owner,
                fence=row.claim_fence,
                now=as_of + timedelta(milliseconds=250),
            )
        )
        claim = {
            "observation_index": -1,
            "candidate_ids": [candidate_id],
            "families": families,
            "evidence_ids": evidence_ids,
            "quantitative_fact_ids": fact_ids,
            "event_anchor": "latest model release" if window_days == 1 else "",
            "explanation_type": explanation_type,
            "evidence_confidence": (
                "recurring_independent" if evidence_ids else "aggregate_only"
            ),
        }
        self.assertTrue(
            publish_generation(
                row.pk,
                owner=owner,
                fence=row.claim_fence,
                body_en=body_en,
                body_zh_cn=body_zh_cn,
                output_hash=(str(window_days)[-1] or "0") * 64,
                input_tokens=500,
                output_tokens=120,
                latency_ms=250,
                now=as_of + timedelta(seconds=1),
                observations_en=[],
                observations_zh_cn=[],
                selected_candidate_ids=[candidate_id],
                claims=[claim],
                subjects=[
                    {
                        "position": 0,
                        "support_type": "measured_candidate",
                        "entity_type": "brand",
                        "identity_type": "brand",
                        "canonical_key_snapshot": brand_key,
                        "name_en_snapshot": display_name,
                        "name_zh_cn_snapshot": display_name,
                        "candidate_id": candidate_id,
                        "evidence_ids": [],
                    }
                ],
            )
        )

    def test_translation_requires_explicit_click_in_public_feed(self) -> None:
        from concurrent.futures import ThreadPoolExecutor

        from core.models import PostEnrichmentState, PostTranslationArtifact
        from monitor.post_artifacts import publish_literal_translation, source_content_fingerprint

        PostTranslationArtifact.objects.all().delete()
        Post.objects.update(text_en=None, text_zh_cn=None, lang_detected=None)
        cookies = self._anonymous_cookies("en")
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = self._context_with_cookies(browser, cookies, VIEWPORTS["desktop"])
                page = context.new_page()
                requests = []
                page.on("request", lambda request: requests.append(request.post_data_json) if "/api/v2/post-translation-demands/" in request.url else None)
                page.goto(f"{self.live_server_url}/?locale=en", wait_until="networkidle")
                row = page.locator(".feed-row[data-tweet-id]").first
                self.assertTrue(row.is_visible())
                post_id = row.get_attribute("data-tweet-id")
                self.assertFalse(requests)
                with page.expect_response(lambda response: "/api/v2/post-translation-demands/" in response.url) as received:
                    row.locator("[data-post-translate]").evaluate("button => { button.click(); button.click(); }")
                self.assertEqual(received.value.status, 200)
                row.locator("[data-text-cycle]").click()
                row.locator("[data-post-translate]").click()
                row.locator("[data-text-cycle]").click()
                row.locator("[data-post-translate]").click()
                page.wait_for_timeout(2500)
                self.assertEqual(sum(bool(r.get("poll_only")) for r in requests), 2)
                with page.expect_response(lambda response: "/feed/" in response.url):
                    page.evaluate("document.dispatchEvent(new CustomEvent('pw:filter-change'))")
                row = page.locator(f'.feed-row[data-tweet-id="{post_id}"]')
                row.wait_for(state="visible")
                page.wait_for_timeout(2500)
                self.assertEqual(sum(not r.get("poll_only") for r in requests), 1)
                self.assertTrue(any(r.get("poll_only") for r in requests))
                def publish_result():
                    self.assertTrue(PostEnrichmentState.objects.get(pk=post_id).translation_requested)
                    post = Post.objects.get(pk=post_id)
                    self.assertIsNotNone(publish_literal_translation(
                        post=post,
                        row={"lang_detected": "ja", "text_en": "Requested translation result", "text_zh_cn": "请求的翻译", "text_ja": post.text},
                        expected_source_fingerprint=source_content_fingerprint(post),
                        prompt_version="browser-test", model="browser-test",
                    ))
                with ThreadPoolExecutor(max_workers=1) as executor:
                    executor.submit(publish_result).result()
                page.wait_for_function("""id => {
                    const row = document.querySelector('[data-tweet-id="' + id + '"]');
                    return row && row.querySelector('[data-text-cycle]').textContent.includes('Requested translation result');
                }""", arg=post_id, timeout=10000)
                self.assertTrue(row.locator("[data-post-translate]").is_visible())
                context.close()
            finally:
                browser.close()

    def test_translation_keeps_manual_source_selection_when_result_arrives(self) -> None:
        from core.models import PostTranslationArtifact

        PostTranslationArtifact.objects.all().delete()
        Post.objects.update(text_en=None, text_zh_cn=None, lang_detected=None)
        cookies = self._anonymous_cookies("en")
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = self._context_with_cookies(browser, cookies, VIEWPORTS["desktop"])
                page = context.new_page()
                def answer(route):
                    body = route.request.post_data_json
                    status = "ready" if body["poll_only"] else "pending"
                    literal = {"en": "Delivered translation"} if status == "ready" else {}
                    route.fulfill(json={"results": [{"post_id": body["post_ids"][0], "status": status, "literal": literal}]})
                page.route("**/api/v2/post-translation-demands/", answer)
                page.route("**/api/v2/post-synthesis-demands/", lambda route: route.fulfill(json={"results": []}))
                page.goto(f"{self.live_server_url}/?locale=en", wait_until="networkidle")
                row = page.locator(".feed-row[data-tweet-id]").first
                text = row.locator("[data-text-cycle]")
                text.evaluate("""el => {
                    el.setAttribute('data-commentary-en', 'Distinct commentary');
                    el.setAttribute('data-text-source', 'Distinct source');
                    el.setAttribute('data-layer-idx', '0');
                    el.setAttribute('data-layer-key', 'synthesis');
                }""")
                row.locator("[data-post-translate]").click()
                text.click()
                self.assertEqual(text.get_attribute("data-layer-key"), "source")
                page.wait_for_function("el => el.getAttribute('data-translation-status') === 'ready'", arg=row.element_handle())
                self.assertEqual(text.get_attribute("data-layer-key"), "source")
                self.assertIn("Distinct source", text.inner_text())
                context.close()
            finally:
                browser.close()

    def test_translation_intent_survives_feed_replacement(self) -> None:
        from core.models import PostTranslationArtifact

        PostTranslationArtifact.objects.all().delete()
        Post.objects.update(text_en=None, text_zh_cn=None, lang_detected=None)
        cookies = self._anonymous_cookies("en")
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = self._context_with_cookies(browser, cookies, VIEWPORTS["desktop"])
                page = context.new_page()
                requests = []
                def answer(route):
                    body = route.request.post_data_json
                    requests.append(body)
                    polls = sum(request["poll_only"] for request in requests)
                    status = ("not_requested" if polls == 1 else "ready") if body["poll_only"] else "pending"
                    literal = {"en": "Remounted translation"} if status == "ready" else {}
                    route.fulfill(json={"results": [{"post_id": body["post_ids"][0], "status": status, "literal": literal}]})
                page.route("**/api/v2/post-translation-demands/", answer)
                page.goto(f"{self.live_server_url}/?locale=en", wait_until="networkidle")
                row = page.locator(".feed-row[data-tweet-id]").first
                post_id = row.get_attribute("data-tweet-id")
                row.locator("[data-post-translate]").click()
                page.wait_for_function("el => el.getAttribute('data-translation-status') === 'pending'", arg=row.element_handle())
                with page.expect_response(lambda response: "/feed/" in response.url):
                    page.evaluate("document.dispatchEvent(new CustomEvent('pw:filter-change'))")
                replacement = page.locator(f'.feed-row[data-tweet-id="{post_id}"]')
                replacement.wait_for(state="visible")
                page.wait_for_function("el => el.textContent.includes('Remounted translation')", arg=replacement.element_handle(), timeout=6000)
                self.assertEqual(sum(not request["poll_only"] for request in requests), 1)
                self.assertTrue(any(request["poll_only"] for request in requests))
                context.close()
            finally:
                browser.close()

    def test_translation_intent_survives_succeeded_feed_replacement(self) -> None:
        from core.models import PostTranslationArtifact

        PostTranslationArtifact.objects.all().delete()
        Post.objects.update(text_en=None, text_zh_cn=None, lang_detected=None)
        cookies = self._anonymous_cookies("en")
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = self._context_with_cookies(browser, cookies, VIEWPORTS["desktop"])
                page = context.new_page()
                requests = []
                def answer(route):
                    body = route.request.post_data_json
                    requests.append(body)
                    status = "ready" if body["poll_only"] else "pending"
                    route.fulfill(json={"results": [{"post_id": body["post_ids"][0], "status": status, "literal": {"en": "Remounted translation"}}]})
                page.route("**/api/v2/post-translation-demands/", answer)
                page.goto(f"{self.live_server_url}/?locale=en", wait_until="networkidle")
                row = page.locator(".feed-row[data-tweet-id]").first
                post_id = row.get_attribute("data-tweet-id")
                row.locator("[data-post-translate]").click()
                page.wait_for_function("el => el.getAttribute('data-translation-status') === 'pending'", arg=row.element_handle())
                def succeeded_snapshot(route):
                    response = route.fetch()
                    payload = response.json()
                    for item in payload["rows"]:
                        if item.get("tweet_id") == post_id:
                            item["translation_status"] = "succeeded"
                    route.fulfill(response=response, json=payload)
                page.route("**/feed/**", succeeded_snapshot)
                with page.expect_response(lambda response: "/feed/" in response.url):
                    page.evaluate("document.dispatchEvent(new CustomEvent('pw:filter-change'))")
                replacement = page.locator(f'.feed-row[data-tweet-id="{post_id}"]')
                replacement.wait_for(state="visible")
                page.wait_for_function("el => el.textContent.includes('Remounted translation')", arg=replacement.element_handle(), timeout=6000)
                self.assertEqual(sum(not request["poll_only"] for request in requests), 1)
                self.assertTrue(any(request["poll_only"] for request in requests))
                context.close()
            finally:
                browser.close()

    def test_translation_polling_stops_and_unsupported_cannot_retry(self) -> None:
        from core.models import PostTranslationArtifact

        PostTranslationArtifact.objects.all().delete()
        Post.objects.update(text_en=None, text_zh_cn=None, lang_detected=None)
        cookies = self._anonymous_cookies("en")
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = self._context_with_cookies(browser, cookies, VIEWPORTS["desktop"])
                page = context.new_page()
                page.add_init_script("""(() => {
                    const original = window.setTimeout;
                    window.setTimeout = (fn, delay, ...args) => original(fn, delay >= 2000 ? 5 : delay, ...args);
                })()""")
                requests = []
                response_status = ["pending"]
                def answer(route):
                    body = route.request.post_data_json
                    requests.append(body)
                    route.fulfill(json={"results": [{"post_id": body["post_ids"][0], "status": response_status[0], "literal": {}}]})
                page.route("**/api/v2/post-translation-demands/", answer)
                page.goto(f"{self.live_server_url}/?locale=en", wait_until="networkidle")
                row = page.locator(".feed-row[data-tweet-id]").first
                button = row.locator("[data-post-translate]")
                button.click()
                page.wait_for_function("el => el.getAttribute('data-translation-status') === 'deferred'", arg=row.element_handle())
                page.wait_for_timeout(100)
                self.assertEqual(len(requests), 7)
                self.assertEqual(sum(not request["poll_only"] for request in requests), 1)
                response_status[0] = "deferred"
                button.click()
                page.wait_for_timeout(100)
                self.assertEqual(len(requests), 8)
                response_status[0] = "unsupported"
                button.click()
                page.wait_for_function("el => el.disabled", arg=button.element_handle())
                self.assertEqual(button.inner_text(), "Translation unavailable")
                page.wait_for_timeout(100)
                self.assertEqual(len(requests), 9)
                context.close()
            finally:
                browser.close()

    def test_commentary_update_preserves_manual_source_selection(self) -> None:
        cookies = self._anonymous_cookies("en")
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = self._context_with_cookies(browser, cookies, VIEWPORTS["desktop"])
                page = context.new_page()
                captured = []
                def hold_synthesis(route):
                    captured.append(route)
                page.route("**/api/v2/post-synthesis-demands/", hold_synthesis)
                page.goto(f"{self.live_server_url}/?locale=en", wait_until="domcontentloaded")
                page.wait_for_timeout(500)
                row = page.locator(".feed-row[data-tweet-id]").first
                text = row.locator("[data-text-cycle]")
                post_id = row.get_attribute("data-tweet-id")
                text.evaluate("""el => {
                    el.setAttribute('data-commentary-en', 'Original commentary');
                    el.setAttribute('data-text-en', '');
                    el.setAttribute('data-text-source', 'Distinct source');
                    el.setAttribute('data-layer-idx', '0');
                    el.setAttribute('data-layer-key', 'synthesis');
                }""")
                text.click()
                self.assertEqual(text.get_attribute("data-layer-key"), "source")
                self.assertTrue(captured, "expected real synthesis request")
                for route in captured:
                    route.fulfill(json={"results": [{"post_id": post_id, "status": "ready", "synthesis": {"en": "Fresh commentary"}}]})
                page.wait_for_timeout(300)
                self.assertEqual(text.get_attribute("data-layer-key"), "source")
                self.assertIn("Distinct source", text.inner_text())
                context.close()
            finally:
                browser.close()

    def test_failed_filter_refresh_does_not_stop_translation_poll(self) -> None:
        from core.models import PostTranslationArtifact

        PostTranslationArtifact.objects.all().delete()
        Post.objects.update(text_en=None, text_zh_cn=None, lang_detected=None, lang=None)
        cookies = self._anonymous_cookies("en")
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = self._context_with_cookies(browser, cookies, VIEWPORTS["desktop"])
                page = context.new_page()
                requests = []
                def answer(route):
                    body = route.request.post_data_json
                    requests.append(body)
                    status = "ready" if body["poll_only"] else "pending"
                    literal = {"en": "Result after failed refresh"} if status == "ready" else {}
                    route.fulfill(json={"results": [{"post_id": body["post_ids"][0], "status": status, "literal": literal}]})
                page.route("**/api/v2/post-translation-demands/", answer)
                page.goto(f"{self.live_server_url}/?locale=en", wait_until="networkidle")
                row = page.locator(".feed-row[data-tweet-id]").first
                row.locator("[data-post-translate]").click()
                page.wait_for_function("el => el.getAttribute('data-translation-status') === 'pending'", arg=row.element_handle())
                page.route("**/feed/**", lambda route: route.abort())
                page.evaluate("document.dispatchEvent(new CustomEvent('pw:filter-change'))")
                page.wait_for_function("el => el.getAttribute('data-translation-status') === 'ready'", arg=row.element_handle(), timeout=6000)
                self.assertIn("Result after failed refresh", row.locator("[data-text-cycle]").inner_text())
                self.assertEqual(sum(not request["poll_only"] for request in requests), 1)
                self.assertTrue(any(request["poll_only"] for request in requests))
                context.close()
            finally:
                browser.close()

    def test_translation_poll_resumes_after_page_visibility_change(self) -> None:
        from core.models import PostTranslationArtifact

        PostTranslationArtifact.objects.all().delete()
        Post.objects.update(text_en=None, text_zh_cn=None, lang_detected=None)
        cookies = self._anonymous_cookies("en")
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = self._context_with_cookies(browser, cookies, VIEWPORTS["desktop"])
                page = context.new_page()
                requests = []
                def answer(route):
                    body = route.request.post_data_json
                    requests.append(body)
                    status = "ready" if body["poll_only"] else "pending"
                    route.fulfill(json={"results": [{"post_id": body["post_ids"][0], "status": status, "literal": {"en": "Visible again"}}]})
                page.route("**/api/v2/post-translation-demands/", answer)
                page.goto(f"{self.live_server_url}/?locale=en", wait_until="networkidle")
                row = page.locator(".feed-row[data-tweet-id]").first
                row.locator("[data-post-translate]").click()
                page.wait_for_function("el => el.getAttribute('data-translation-status') === 'pending'", arg=row.element_handle())
                page.evaluate("""() => {
                    Object.defineProperty(document, 'hidden', {configurable: true, value: true});
                    document.dispatchEvent(new Event('visibilitychange'));
                    Object.defineProperty(document, 'hidden', {configurable: true, value: false});
                    document.dispatchEvent(new Event('visibilitychange'));
                }""")
                page.wait_for_function("el => el.getAttribute('data-translation-status') === 'ready'", arg=row.element_handle())
                self.assertEqual(sum(not request["poll_only"] for request in requests), 1)
                self.assertTrue(any(request["poll_only"] for request in requests))
                context.close()
            finally:
                browser.close()

    def test_commentary_still_appears_automatically_without_translation(self) -> None:
        from core.models import PostSynthesisArtifact

        PostSynthesisArtifact.objects.all().delete()
        Post.objects.update(text_en=None, text_zh_cn=None, commentary_en=None, commentary_zh_cn=None)
        cookies = self._anonymous_cookies("en")
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = self._context_with_cookies(browser, cookies, VIEWPORTS["desktop"])
                page = context.new_page()
                def commentary_response(route):
                    ids = route.request.post_data_json["post_ids"]
                    route.fulfill(json={"results": [{
                        "post_id": post_id, "status": "ready",
                        "synthesis": {"en": "Automatically available commentary"},
                        "literal": {}, "processing_badges": [],
                    } for post_id in ids]})
                page.route("**/api/v2/post-synthesis-demands/", commentary_response)
                page.goto(f"{self.live_server_url}/?locale=en", wait_until="networkidle")
                row = page.locator(".feed-row[data-tweet-id]").first
                row.locator("[data-text-cycle]").get_by_text("Automatically available commentary").wait_for()
                context.close()
            finally:
                browser.close()

    def test_zh_hans_renders_chinese_chrome_in_browser(self) -> None:
        """The Django ``zh_hans`` alias keeps v22 chrome Chinese after JS initializes."""
        cookies = self._anonymous_cookies("zh_hans")
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = self._context_with_cookies(browser, cookies, VIEWPORTS["desktop"])
                page = context.new_page()
                try:
                    page.goto(f"{self.live_server_url}/", wait_until="networkidle")
                    page.wait_for_function("() => window.__pwTz && window.pwApplyChrome")
                    self.assertEqual(page.locator("body").get_attribute("data-pw-locale"), "zh_hans")
                    self.assertEqual(page.locator("nav.locale-toggle").get_attribute("aria-label"), "显示语言")
                    self.assertEqual(page.locator("[data-pw-locale-btn='zh_cn']").inner_text(), "中文")
                    self.assertEqual(page.locator("[data-pw-locale-btn='zh_cn']").get_attribute("class"), "is-active")
                    self.assertEqual(page.locator("[data-tz-zone]").inner_text(), "本地")
                finally:
                    context.close()
            finally:
                browser.close()

    def test_stage1_taxonomy_filters_round_trip_without_cross_brand_product_matches(self) -> None:
        """Real root route exposes Stage 1 controls and keeps product labels per brand."""
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                for locale, product_title in (
                    ("en", "Product"),
                    ("zh_hans", "产品"),
                ):
                    with self.subTest(locale=locale):
                        context = browser.new_context(
                            viewport=VIEWPORTS["desktop"], timezone_id="Asia/Tokyo"
                        )
                        _freeze_clock(context)
                        page = context.new_page()
                        try:
                            response = page.goto(
                                f"{self.live_server_url}/?locale={locale}",
                                wait_until="networkidle",
                            )
                            self.assertIsNotNone(response)
                            self.assertEqual(response.status, 200)
                            page.wait_for_function("() => window.pwFilter")
                            self.assertEqual(page.locator('[data-group="discourse"]').count(), 0)
                            product_pill = page.locator('[data-group="product_labels"]')
                            self.assertEqual(product_pill.count(), 1)
                            self.assertEqual(product_pill.get_attribute("aria-expanded"), "false")
                            box = product_pill.bounding_box()
                            self.assertIsNotNone(box)
                            self.assertGreater(box["width"], 0)
                            self.assertGreater(box["height"], 0)
                            self.assertEqual(
                                product_pill.locator(".title").inner_text(), product_title
                            )
                            product_pill.click()
                            self.assertEqual(product_pill.get_attribute("aria-expanded"), "true")
                            self.assertEqual(
                                page.locator(
                                    '[data-pw-filter-group="product_labels"]'
                                ).count(),
                                6,
                            )
                            self.assertEqual(
                                page.locator('[data-pw-filter-group="post_types"]').count(),
                                14,
                            )
                            self.assertGreater(
                                page.locator('[data-group="audience_topics"]').count(), 0
                            )

                            page.evaluate(
                                """() => {
                                  window.pwFilter.set('brands', ['moonshot_kimi']);
                                  window.pwFilter.set('product_labels', ['bug']);
                                }"""
                            )
                            page.wait_for_function(
                                """() => Boolean(document.querySelector(
                                  '[data-pw-feed-row][data-tweet-id="u3-post-0"]'
                                ))"""
                            )
                            page.evaluate(
                                "() => window.pwFilter.set('brands', ['deepseek'])"
                            )
                            page.wait_for_function(
                                """() => !document.querySelector(
                                  '[data-pw-feed-row][data-tweet-id="u3-post-0"]'
                                )"""
                            )
                            state = page.evaluate("() => window.pwFilter.get()")
                            self.assertEqual(state["product_labels"], ["bug"])
                            self.assertNotIn("discourse", state)
                            page.evaluate(
                                "() => window.pwFilter.set('brands', ['moonshot_kimi'])"
                            )
                            page.wait_for_function(
                                """() => Boolean(document.querySelector(
                                  '[data-pw-feed-row][data-tweet-id="u3-post-0"]'
                                ))"""
                            )
                            self.assertEqual(page.locator('[data-sig-product]').count(), 1)
                        finally:
                            context.close()
            finally:
                browser.close()

    def test_all_audience_topics_are_visible_and_localized(self) -> None:
        """The real root dropdown exposes every active topic in all product locales."""
        expected = {
            "en": (
                "Local Inference", "Cost & Performance", "Model Distillation",
                "Evaluations & Benchmarks", "Openness & Licensing", "Agents & Tools",
                "API & Developer Surface",
            ),
            "zh_hans": (
                "本地推理", "成本与性能", "模型蒸馏", "评测与基准", "开放性与许可证",
                "智能体与工具", "API 与开发者平台",
            ),
            "ja": (
                "ローカル推論", "コスト・性能", "モデル蒸留", "評価・ベンチマーク",
                "オープン性・ライセンス", "エージェント・ツール", "API・開発者向け機能",
            ),
        }
        expected_keys = [
            "local_inference", "cost_performance", "model_distillation",
            "evals_benchmarks", "openness_license", "agents_tools",
            "api_developer_surface",
        ]

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                for locale, expected_labels in expected.items():
                    with self.subTest(locale=locale):
                        context = browser.new_context(
                            viewport=VIEWPORTS["desktop"], timezone_id="Asia/Tokyo"
                        )
                        _freeze_clock(context)
                        page = context.new_page()
                        try:
                            response = page.goto(
                                f"{self.live_server_url}/?locale={locale}",
                                wait_until="networkidle",
                            )
                            self.assertIsNotNone(response)
                            self.assertEqual(response.status, 200)
                            page.wait_for_function("() => window.pwFilter")
                            pill = page.locator('[data-group="audience_topics"]')
                            self.assertEqual(pill.count(), 1)
                            pill.click()
                            dropdown = page.locator("body > .filter-dropdown.is-portaled")
                            self.assertTrue(dropdown.is_visible())
                            box = dropdown.bounding_box()
                            self.assertIsNotNone(box)
                            self.assertGreater(box["width"], 0)
                            self.assertGreater(box["height"], 0)
                            controls = dropdown.locator(
                                '[data-pw-filter-group="audience_topics"]:not([data-pw-residual])'
                            )
                            self.assertEqual(controls.count(), 7)
                            self.assertEqual(
                                controls.evaluate_all("nodes => nodes.map(node => node.value)"),
                                expected_keys,
                            )
                            self.assertEqual(
                                controls.evaluate_all(
                                    "nodes => nodes.map(node => node.parentElement.querySelector('.filter-option-text').textContent.trim())"
                                ),
                                list(expected_labels),
                            )
                        finally:
                            context.close()
            finally:
                browser.close()

    def test_locale_autonyms_footer_and_legacy_original_normalization(self) -> None:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                for viewport in (VIEWPORTS["desktop"], VIEWPORTS["mobile"]):
                    for locale in ("en", "zh_hans", "ja", "original"):
                        with self.subTest(viewport=viewport, locale=locale):
                            context = browser.new_context(
                                viewport=viewport, timezone_id="Asia/Tokyo"
                            )
                            _freeze_clock(context)
                            page = context.new_page()
                            try:
                                page.goto(
                                    f"{self.live_server_url}/?locale={locale}",
                                    wait_until="networkidle",
                                )
                                buttons = page.locator("[data-pw-locale-btn]")
                                self.assertEqual(buttons.count(), 3)
                                self.assertEqual(
                                    buttons.all_inner_texts(), ["en", "中文", "日本語"]
                                )
                                expected_active = "en" if locale == "original" else (
                                    "zh_cn" if locale == "zh_hans" else locale
                                )
                                self.assertEqual(
                                    page.locator("[data-pw-locale-btn].is-active").get_attribute(
                                        "data-pw-locale-btn"
                                    ),
                                    expected_active,
                                )
                                self.assertEqual(
                                    page.locator("body").get_attribute("data-pw-locale"),
                                    "en" if locale == "original" else locale,
                                )
                                footer = page.locator(".site-footer")
                                self.assertEqual(
                                    footer.inner_text(),
                                    "Made with ❤️ in Yokohama. v1.0.0b1 (0.2.0b1).",
                                )
                                footer.scroll_into_view_if_needed()
                                box = footer.bounding_box()
                                self.assertIsNotNone(box)
                                self.assertGreater(box["width"], 0)
                                self.assertGreater(box["height"], 0)
                                self.assertEqual(
                                    footer.evaluate("node => getComputedStyle(node).position"),
                                    "static",
                                )
                            finally:
                                context.close()
            finally:
                browser.close()

    def test_classification_bulk_actions_are_atomic_and_residual_specific(self) -> None:
        expected = {
            "sentiment": ["__unclassified__"],
            "post_types": ["other", "__unclassified__"],
            "role": ["other"],
            "audience_topics": ["__no_audience_topic__", "__unclassified__"],
            "product_labels": ["__no_product_signal__", "__unclassified__"],
        }
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                for viewport in (VIEWPORTS["desktop"], VIEWPORTS["mobile"]):
                    context = browser.new_context(
                        viewport=viewport, timezone_id="Asia/Tokyo"
                    )
                    _freeze_clock(context)
                    page = context.new_page()
                    try:
                        page.goto(
                            f"{self.live_server_url}/?locale=en",
                            wait_until="networkidle",
                        )
                        page.wait_for_function("() => window.pwFilter")
                        page.evaluate(
                            """() => {
                              window.__pwFilterEventCount = 0;
                              document.addEventListener('pw:filter-change', () => {
                                window.__pwFilterEventCount += 1;
                              });
                            }"""
                        )
                        for group, residuals in expected.items():
                            with self.subTest(viewport=viewport, group=group):
                                page.locator(f'[data-group="{group}"]').click()
                                dropdown = page.locator("body > .filter-dropdown.is-portaled")
                                self.assertTrue(dropdown.is_visible())
                                page.evaluate("window.__pwFilterEventCount = 0")
                                dropdown.locator('[data-dd-action="other-only"]').click()
                                checked = dropdown.locator(
                                    f'[data-pw-filter-group="{group}"]:checked'
                                ).evaluate_all("nodes => nodes.map(node => node.value)")
                                self.assertEqual(checked, residuals)
                                self.assertEqual(
                                    page.evaluate("window.__pwFilterEventCount"), 1
                                )
                                page.evaluate("window.__pwFilterEventCount = 0")
                                dropdown.locator('[data-dd-action="all"]').click()
                                self.assertEqual(
                                    dropdown.locator(
                                        f'[data-pw-filter-group="{group}"]:not(:checked)'
                                    ).count(),
                                    0,
                                )
                                self.assertEqual(
                                    page.evaluate("window.__pwFilterEventCount"), 1
                                )
                                page.evaluate("window.__pwFilterEventCount = 0")
                                dropdown.locator('[data-dd-action="clear"]').click()
                                self.assertEqual(
                                    dropdown.locator(
                                        f'[data-pw-filter-group="{group}"]:checked'
                                    ).count(),
                                    0,
                                )
                                self.assertEqual(
                                    page.evaluate("window.__pwFilterEventCount"), 1
                                )
                    finally:
                        context.close()
            finally:
                browser.close()

    def test_multi_day_chart_dots_only_the_segment_entering_today(self) -> None:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            context = browser.new_context(
                viewport=VIEWPORTS["desktop"], timezone_id="Asia/Tokyo"
            )
            _freeze_clock(context)
            page = context.new_page()
            try:
                page.goto(f"{self.live_server_url}/?locale=en", wait_until="networkidle")
                page.wait_for_function(
                    "() => Chart.getChart(document.querySelector('canvas.home-chart'))"
                )
                self.assertTrue(page.evaluate(
                    """() => Chart.getChart(document.querySelector('canvas.home-chart'))
                      .data.datasets.filter(dataset => dataset._isTotalLine)
                      .every(dataset => !dataset.segment ||
                        dataset.segment.borderDash({p1DataIndex: dataset.data.length - 1}) === undefined)"""
                ))
                with page.expect_response(lambda response: "/chart.html?" in response.url) as response_info:
                    page.locator('[data-pw-window-btn="7"]').click()
                self.assertEqual(
                    parse_qs(urlparse(response_info.value.url).query)["timezone"],
                    ["Asia/Tokyo"],
                )
                page.wait_for_function(
                    "() => JSON.parse(document.querySelector('canvas.home-chart').dataset.home).window_days === 7"
                )
                result = page.evaluate(
                    """() => {
                      const chart = Chart.getChart(document.querySelector('canvas.home-chart'));
                      const last = chart.data.labels.length - 1;
                      const parts = new Intl.DateTimeFormat('en-US', {
                        timeZone: 'Asia/Tokyo', year: 'numeric', month: '2-digit', day: '2-digit'
                      }).formatToParts(new Date(chart.canvas.dataset.home
                        ? JSON.parse(chart.canvas.dataset.home).computed_at
                        : Date.now()));
                      const values = Object.fromEntries(parts.map(part => [part.type, part.value]));
                      return {
                        timezone: JSON.parse(chart.canvas.dataset.home).bucket_timezone,
                        finalLabel: chart.data.labels[last],
                        expectedToday: `${values.year}-${values.month}-${values.day}`,
                        segments: chart.data.datasets.filter(dataset => dataset._isTotalLine).map(dataset => ({
                          solid: !dataset.borderDash || dataset.borderDash.length === 0,
                          final: dataset.segment.borderDash({p1DataIndex: last}) || null,
                          prior: dataset.segment.borderDash({p1DataIndex: last - 1}) || null,
                        })),
                      };
                    }"""
                )
                self.assertEqual(result["timezone"], "Asia/Tokyo")
                self.assertEqual(result["finalLabel"], result["expectedToday"])
                self.assertGreater(len(result["segments"]), 0)
                # Owner item 25: the partial-day dash stays only on solid-pattern lines.
                self.assertTrue(any(row["solid"] for row in result["segments"]))
                self.assertTrue(any(not row["solid"] for row in result["segments"]))
                self.assertTrue(all(
                    row["final"] == ([4, 4] if row["solid"] else None)
                    for row in result["segments"]
                ))
                self.assertTrue(all(row["prior"] is None for row in result["segments"]))
            finally:
                context.close()
                browser.close()

    def test_mobile_touchend_fallback_opens_brand_dropdown(self) -> None:
        """An iOS touch with no synthetic click still opens Brands."""
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = browser.new_context(
                    **playwright.devices["iPhone 13"],
                    timezone_id="Asia/Tokyo",
                )
                _freeze_clock(context)
                page = context.new_page()
                console_errors: list[str] = []
                page_errors: list[str] = []
                page.on(
                    "console",
                    lambda message: console_errors.append(message.text)
                    if message.type == "error"
                    else None,
                )
                page.on("pageerror", lambda error: page_errors.append(str(error)))
                try:
                    page.goto(f"{self.live_server_url}/?locale=en", wait_until="networkidle")
                    page.wait_for_function("() => window.pwFilter")
                    pill = page.locator('[data-group="brands"]')

                    pill.dispatch_event("touchend")
                    page.wait_for_timeout(150)

                    self.assertEqual(pill.get_attribute("aria-expanded"), "true")
                    dropdown = page.locator("body > .filter-dropdown.is-portaled")
                    self.assertEqual(dropdown.count(), 1)
                    self.assertTrue(dropdown.is_visible())
                    box = dropdown.bounding_box()
                    self.assertIsNotNone(box)
                    self.assertGreater(box["width"], 0)
                    self.assertGreater(box["height"], 0)
                    self.assertGreaterEqual(box["x"], 0)
                    self.assertLessEqual(box["x"] + box["width"], VIEWPORTS["mobile"]["width"] + 1)

                    # A physical iOS tap may activate through the fallback and
                    # still deliver a delayed synthetic click. That click must
                    # not close the menu that the fallback just opened.
                    pill.dispatch_event("click")
                    self.assertEqual(pill.get_attribute("aria-expanded"), "true")
                    self.assertTrue(dropdown.is_visible())

                    dropdown.locator('[data-lens="closed"]').click()
                    self.assertEqual(pill.get_attribute("aria-expanded"), "true")
                    self.assertTrue(dropdown.is_visible())

                    page.locator("h1.app-name").dispatch_event("pointerdown")
                    self.assertEqual(pill.get_attribute("aria-expanded"), "false")
                    self.assertFalse(dropdown.is_visible())

                    pill.dispatch_event("click")
                    self.assertEqual(pill.get_attribute("aria-expanded"), "true")
                    self.assertTrue(dropdown.is_visible())
                    self.assertEqual(console_errors, [])
                    self.assertEqual(page_errors, [])
                finally:
                    context.close()
            finally:
                browser.close()

    def test_mobile_locale_toggle_stays_inside_title_row(self) -> None:
        """Locale controls stay within their containing title row on mobile."""
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                for locale in ("en", "zh_hans"):
                    with self.subTest(locale=locale):
                        device = {
                            **playwright.devices["iPhone 13"],
                            "viewport": {"width": 320, "height": 844},
                        }
                        context = browser.new_context(
                            **device,
                            timezone_id="Asia/Tokyo",
                        )
                        _freeze_clock(context)
                        page = context.new_page()
                        try:
                            page.goto(
                                f"{self.live_server_url}/?locale={locale}",
                                wait_until="networkidle",
                            )
                            page.add_style_tag(
                                content="""
                                  body.desktop-shell .topbar-title-row .locale-toggle button {
                                    font-size: 26px !important;
                                  }
                                """
                            )
                            boxes = page.evaluate(
                                """() => {
                                  const rectFor = (element) => {
                                    const rect = element.getBoundingClientRect();
                                    return {left: rect.left, right: rect.right, width: rect.width, height: rect.height};
                                  };
                                  // General-style masthead: the title row is display:contents, so the
                                  // topbar is the box the logo and locale toggle must stay inside.
                                  const row = document.querySelector('.topbar').getBoundingClientRect();
                                  const appName = document.querySelector('h1.app-name').getBoundingClientRect();
                                  const locale = document.querySelector('.locale-toggle').getBoundingClientRect();
                                  const topbar = document.querySelector('.topbar').getBoundingClientRect();
                                  const controls = document.querySelector('.topbar-controls');
                                  const timeWindow = controls.querySelector('.window-toggle');
                                  const timezone = controls.querySelector('.tz-pill');
                                  return {
                                    row: {left: row.left, right: row.right, width: row.width},
                                    appName: {left: appName.left, right: appName.right, width: appName.width},
                                    locale: {left: locale.left, right: locale.right, width: locale.width},
                                    topbar: {left: topbar.left, right: topbar.right},
                                    controls: rectFor(controls),
                                    timeWindow: rectFor(timeWindow),
                                    timezone: rectFor(timezone),
                                    localeLabels: [...document.querySelectorAll('.locale-toggle button')].map((button) => ({
                                      button: rectFor(button),
                                      overflow: getComputedStyle(button).overflow,
                                      textOverflow: getComputedStyle(button).textOverflow,
                                    })),
                                    viewport: innerWidth,
                                  };
                                }"""
                            )
                            self.assertGreater(boxes["appName"]["width"], 0)
                            self.assertGreaterEqual(
                                boxes["appName"]["left"],
                                boxes["row"]["left"] - 0.5,
                            )
                            self.assertGreater(boxes["locale"]["width"], 0)
                            self.assertGreaterEqual(
                                boxes["locale"]["left"],
                                boxes["row"]["left"] - 0.5,
                            )
                            self.assertLessEqual(
                                boxes["locale"]["right"],
                                boxes["row"]["right"] + 0.5,
                            )
                            self.assertLessEqual(
                                boxes["locale"]["right"],
                                boxes["viewport"] + 0.5,
                            )
                            # The controls row is display:contents in the General-style
                            # masthead, so only its two controls have boxes.
                            for control_name in ("timeWindow", "timezone"):
                                self.assertGreater(boxes[control_name]["width"], 0)
                                self.assertGreaterEqual(
                                    boxes[control_name]["left"],
                                    boxes["topbar"]["left"] - 0.5,
                                )
                                self.assertLessEqual(
                                    boxes[control_name]["right"],
                                    boxes["topbar"]["right"] + 0.5,
                                )
                                self.assertLessEqual(
                                    boxes[control_name]["right"],
                                    boxes["viewport"] + 0.5,
                                )
                            for label in boxes["localeLabels"]:
                                self.assertGreater(label["button"]["width"], 0)
                                self.assertEqual(label["overflow"], "hidden")
                                self.assertEqual(label["textOverflow"], "ellipsis")
                        finally:
                            context.close()
            finally:
                browser.close()

    def test_anonymous_chart_is_live_canvas_and_window_refetch_is_atomic(self) -> None:
        expected_brand_count = len(_live_brand_nicknames())
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = browser.new_context(viewport=VIEWPORTS["desktop"], timezone_id="Asia/Tokyo")
                _freeze_clock(context)
                page = context.new_page()
                try:
                    page.goto(f"{self.live_server_url}/", wait_until="networkidle")
                    page.wait_for_function(
                        "() => { const c = document.querySelector('canvas.home-chart'); return c && window.Chart?.getChart(c); }"
                    )
                    self.assertEqual(page.locator("svg.home-chart").count(), 0)
                    canvas = page.locator("canvas.home-chart")
                    self.assertEqual(canvas.count(), 1)
                    box = canvas.bounding_box()
                    self.assertIsNotNone(box)
                    self.assertGreater(box["width"], 0)
                    self.assertGreater(box["height"], 0)
                    runtime = page.evaluate(
                        """() => {
                          const canvas = document.querySelector('canvas.home-chart');
                          const chart = Chart.getChart(canvas);
                          const context = canvas.getContext('2d', {willReadFrequently: true});
                          const pixels = context.getImageData(0, 0, canvas.width, canvas.height).data;
                          let painted = 0;
                          for (let index = 3; index < pixels.length; index += 4) painted += pixels[index] > 0 ? 1 : 0;
                          return {
                            datasets: chart.data.datasets.filter((dataset) => dataset._isTotalLine).length,
                            payloadSeries: Object.keys(JSON.parse(canvas.dataset.home).series).length,
                            painted,
                            hidden: chart.data.datasets.map((dataset) => Boolean(dataset.hidden)),
                          };
                        }"""
                    )
                    self.assertEqual(runtime["datasets"], runtime["payloadSeries"])
                    self.assertGreater(runtime["painted"], 0)
                    initial_legend = page.locator("[data-pw-chart-legend]")
                    self.assertEqual(initial_legend.count(), 1)
                    self.assertEqual(initial_legend.locator("span").count(), runtime["payloadSeries"])

                    canvas.hover(position={"x": box["width"] / 2, "y": box["height"] / 2})
                    after_hover = page.evaluate(
                        "() => Chart.getChart(document.querySelector('canvas.home-chart')).data.datasets.map((dataset) => Boolean(dataset.hidden))"
                    )
                    self.assertEqual(after_hover, runtime["hidden"], "hover must not hide a series")

                    with page.expect_response(lambda response: "/chart.html?" in response.url) as response_info:
                        page.locator("[data-pw-window-btn='7']").click()
                    response = response_info.value
                    self.assertEqual(response.status, 200)
                    self.assertNotIn("renderer=", response.url)
                    page.wait_for_function(
                        "() => JSON.parse(document.querySelector('canvas.home-chart').dataset.home).window_days === 7 && document.querySelector('[data-pw-pulse]').dataset.pwWindow === '7'"
                    )
                    projection = page.evaluate(
                        """() => ({
                          chart: JSON.parse(document.querySelector('canvas.home-chart').dataset.home),
                          pulseWindow: Number(document.querySelector('[data-pw-pulse]').dataset.pwWindow),
                          pulseComputedAt: document.querySelector('[data-pw-pulse]').dataset.pwComputedAt,
                          pulseCount: document.querySelectorAll('[data-pw-pulse-entry]').length,
                        })"""
                    )
                    self.assertEqual(projection["chart"]["window_days"], projection["pulseWindow"])
                    self.assertEqual(projection["chart"]["computed_at"], projection["pulseComputedAt"])
                    self.assertEqual(
                        projection["pulseCount"],
                        expected_brand_count,
                    )
                    refreshed_legend = page.locator("[data-pw-chart-legend]")
                    self.assertEqual(
                        refreshed_legend.count(),
                        1,
                        "the payload-backed V22 legend must survive an atomic chart refresh",
                    )
                    self.assertEqual(
                        refreshed_legend.locator("span").count(),
                        len(projection["chart"]["series"]),
                    )
                    self.assertEqual(page.locator('[data-pw-headline-voices]').count(), 0)
                finally:
                    context.close()
            finally:
                browser.close()

    def test_one_day_chart_uses_dual_time_axes_and_full_width(self) -> None:
        """The production canvas exposes the owner-approved 1d geometry contract."""
        _record_current_harvest()
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                for viewport in (
                    VIEWPORTS["desktop"],
                    VIEWPORTS["mobile"],
                    {"width": 320, "height": 844},
                ):
                    with self.subTest(viewport=viewport):
                        context = browser.new_context(
                            viewport=viewport,
                            timezone_id="Asia/Tokyo",
                        )
                        page = context.new_page()
                        console_errors: list[str] = []
                        page_errors: list[str] = []
                        page.on(
                            "console",
                            lambda message, errors=console_errors: errors.append(
                                message.text
                            )
                            if message.type == "error"
                            else None,
                        )
                        page.on(
                            "pageerror",
                            lambda error, errors=page_errors: errors.append(str(error)),
                        )
                        try:
                            page.goto(f"{self.live_server_url}/?locale=en", wait_until="networkidle")
                            page.wait_for_function(
                                "() => { const c = document.querySelector('canvas.home-chart'); return c && window.Chart?.getChart(c); }"
                            )
                            runtime = page.evaluate(
                                """() => {
                                  const region = document.querySelector('section.home-chart-wrap');
                                  const canvas = region.querySelector('canvas.home-chart');
                                  const chart = Chart.getChart(canvas);
                                  const payload = JSON.parse(canvas.dataset.home);
                                  const regionBox = region.getBoundingClientRect();
                                  const canvasBox = canvas.getBoundingClientRect();
                                  const totals = chart.data.datasets.filter((dataset) => dataset._isTotalLine);
                                  const totalMeta = chart.getDatasetMeta(chart.data.datasets.indexOf(totals[0]));
                                  const pulseOrder = payload.pulse.entries
                                    .map((entry) => entry.nickname)
                                    .filter((nickname) => Object.hasOwn(payload.series, nickname));
                                  const chartOnly = Object.keys(payload.series)
                                    .filter((nickname) => !pulseOrder.includes(nickname));
                                  // General style: ticks end at the last harvested bucket and step
                                  // back whole hours (owner items 19 and 29).
                                  const bucketMs = Date.parse(payload.days[1]) - Date.parse(payload.days[0]);
                                  const coverageEnd = Date.parse(payload.days.at(-1)) + bucketMs;
                                  const instants = window.pwTime.oneDayTicks(payload.days, chart.scales.x.width)
                                    .map((tick) => tick.instant);
                                  const tickLabels = (scale) => scale.ticks.map((tick) => String(tick.label));
                                  const tickPixels = chart.scales.x.ticks.map((_, index) => chart.scales.x.getPixelForTick(index));
                                  return {
                                    scaleKeys: Object.keys(chart.scales).sort(),
                                    localPosition: chart.scales.x?.position,
                                    comparisonPosition: chart.scales.xComparison?.position,
                                    localTop: chart.scales.x?.top,
                                    localBottom: chart.scales.x?.bottom,
                                    comparisonTop: chart.scales.xComparison?.top,
                                    localLabels: chart.scales.x ? tickLabels(chart.scales.x) : [],
                                    comparisonLabels: chart.scales.xComparison
                                      ? tickLabels(chart.scales.xComparison)
                                      : [],
                                    expectedLocal: instants.map((instant) => window.pwTime.clockText(instant, 'en')),
                                    expectedCalifornia: instants.map(
                                      (instant) => window.pwTime.clockText(instant, 'en', 'America/Los_Angeles')
                                    ),
                                    tickOffsetsFromEnd: instants.map((instant) => (coverageEnd - Number(instant)) / 3600000),
                                    minTickGap: Math.min(...tickPixels.slice(1).map((pixel, index) => pixel - tickPixels[index])),
                                    localColor: chart.scales.x?.options.ticks.color,
                                    defaultColor: Chart.defaults.color,
                                    comparisonColor: chart.scales.xComparison?.options.ticks.color,
                                    localTitle: chart.scales.x?.options.title.text,
                                    comparisonTitle: chart.scales.xComparison?.options.title.text,
                                    localTitleDisplay: chart.scales.x?.options.title.display,
                                    comparisonTitleDisplay: chart.scales.xComparison?.options.title.display,
                                    localDrawTicks: chart.scales.x?.options.grid.drawTicks,
                                    comparisonDrawTicks: chart.scales.xComparison?.options.grid.drawTicks,
                                    comparisonGridDisplay: chart.scales.xComparison?.options.grid.display,
                                    timezoneLabelPlugin: chart.config.plugins.some(
                                      (plugin) => plugin.id === 'pwTimezoneRowLabels'
                                    ),
                                    alignedTickPixels: chart.scales.x.ticks.every(
                                      (_, index) => Math.abs(
                                        chart.scales.x.getPixelForTick(index) -
                                        chart.scales.xComparison.getPixelForTick(index)
                                      ) <= 0.5
                                    ),
                                    localBorder: chart.scales.x?.options.border.display,
                                    comparisonBorder: chart.scales.xComparison?.options.border.display,
                                    legendOrder: [...region.querySelectorAll('[data-pw-chart-legend] [data-pw-chart-brand]')]
                                      .map((node) => node.dataset.pwChartBrand),
                                    expectedLegendOrder: pulseOrder.concat(chartOnly),
                                    plotWidthRatio: (chart.chartArea.right - chart.chartArea.left) / canvasBox.width,
                                    firstPointOffset: Math.abs(totalMeta.data[0].x - chart.chartArea.left),
                                    lastPointOffset: Math.abs(totalMeta.data.at(-1).x - chart.chartArea.right),
                                    canvasLeftInset: canvasBox.left - regionBox.left,
                                    yTitle: chart.scales.y?.options.title.text,
                                    overflow: document.documentElement.scrollWidth > innerWidth,
                                  };
                                }"""
                            )
                            self.assertEqual(runtime["scaleKeys"], ["x", "xComparison", "y"])
                            self.assertEqual(runtime["localPosition"], "bottom")
                            self.assertEqual(runtime["comparisonPosition"], "bottom")
                            self.assertLess(runtime["localTop"], runtime["comparisonTop"])
                            self.assertLessEqual(
                                abs(runtime["localBottom"] - runtime["comparisonTop"]),
                                1,
                            )
                            self.assertEqual(runtime["localLabels"], runtime["expectedLocal"])
                            self.assertEqual(
                                runtime["comparisonLabels"],
                                runtime["expectedCalifornia"],
                            )
                            self.assertGreaterEqual(len(runtime["localLabels"]), 4)
                            self.assertTrue(
                                all(re.fullmatch(r"\d{1,2}:\d{2}[ap]m", label) for label in runtime["localLabels"]),
                                runtime["localLabels"],
                            )
                            self.assertEqual(runtime["tickOffsetsFromEnd"][-1], 0)
                            self.assertTrue(
                                all(float(offset).is_integer() for offset in runtime["tickOffsetsFromEnd"]),
                                runtime["tickOffsetsFromEnd"],
                            )
                            self.assertGreaterEqual(runtime["minTickGap"], 42)
                            self.assertEqual(runtime["localColor"].lower(), "#687589")
                            self.assertEqual(
                                runtime["comparisonColor"].replace(" ", ""),
                                "rgba(104,117,137,0.55)",
                            )
                            self.assertEqual(runtime["localTitle"], "local")
                            self.assertEqual(runtime["comparisonTitle"], "CA")
                            self.assertFalse(runtime["localTitleDisplay"])
                            self.assertFalse(runtime["comparisonTitleDisplay"])
                            self.assertTrue(runtime["timezoneLabelPlugin"])
                            self.assertTrue(runtime["localDrawTicks"])
                            self.assertFalse(runtime["comparisonDrawTicks"])
                            self.assertFalse(runtime["comparisonGridDisplay"])
                            self.assertTrue(runtime["alignedTickPixels"])
                            self.assertTrue(runtime["localBorder"])
                            self.assertFalse(runtime["comparisonBorder"])
                            self.assertEqual(
                                runtime["legendOrder"],
                                runtime["expectedLegendOrder"],
                            )
                            self.assertGreaterEqual(runtime["plotWidthRatio"], 0.85)
                            self.assertLessEqual(runtime["firstPointOffset"], 1)
                            # The latest point stops 16px before the right-hand y axis.
                            self.assertAlmostEqual(runtime["lastPointOffset"], 16, delta=1)
                            self.assertLessEqual(runtime["canvasLeftInset"], 2)
                            self.assertEqual(runtime["yTitle"], "posts / 5min")
                            self.assertFalse(runtime["overflow"])
                            self.assertEqual(console_errors, [])
                            self.assertEqual(page_errors, [])

                            with page.expect_response(
                                lambda response: "/chart.html?" in response.url
                            ) as response_info:
                                page.locator("[data-pw-window-btn='7']").click()
                            self.assertEqual(response_info.value.status, 200)
                            page.wait_for_function(
                                "() => JSON.parse(document.querySelector('canvas.home-chart').dataset.home).window_days === 7"
                            )
                            self.assertEqual(
                                page.evaluate(
                                    "() => Object.keys(Chart.getChart(document.querySelector('canvas.home-chart')).scales).sort()"
                                ),
                                ["x", "y"],
                            )
                        finally:
                            context.close()
            finally:
                browser.close()

    def test_long_window_switches_commit_before_the_client_timeout(self) -> None:
        """7d → 365d and warm long-window switches survive a historical correction."""
        from monitor.home_count_summary import refresh_home_counts

        day = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        brand = Brand.objects.get(pk="deepseek")
        for key, at in (
            ("browser-count-prefix", day - timedelta(days=5)),
            ("browser-count-existing", day - timedelta(days=2) + timedelta(hours=13, minutes=27)),
        ):
            PostBrand.objects.create(
                post=Post.objects.create(tweet_id=key, created_at=at), brand=brand,
            )
        self.assertEqual(refresh_home_counts()["status"], "refreshed")
        PostBrand.objects.create(
            post=Post.objects.create(
                tweet_id="browser-count-correction",
                created_at=day - timedelta(days=2) + timedelta(hours=13, minutes=24),
            ),
            brand=brand,
        )
        _clear_home_pulse_cache()
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = browser.new_context(
                    viewport=VIEWPORTS["desktop"],
                    timezone_id="Asia/Tokyo",
                )
                page = context.new_page()
                console_errors: list[str] = []
                page_errors: list[str] = []
                page.on(
                    "console",
                    lambda message: console_errors.append(message.text)
                    if message.type == "error"
                    else None,
                )
                page.on("pageerror", lambda error: page_errors.append(str(error)))
                try:
                    page.goto(f"{self.live_server_url}/?locale=en", wait_until="networkidle")
                    page.wait_for_function("() => window.pwFilter")
                    timings: dict[int, list[float]] = {7: [], 30: [], 365: []}
                    for window_days in (7, 365, 30, 365, 30, 365):
                        started_at = page.evaluate("performance.now()")
                        with page.expect_response(
                            lambda response: "/chart.html?" in response.url
                        ) as response_info:
                            page.locator(
                                f"[data-pw-window-btn='{window_days}']"
                            ).click()
                        self.assertEqual(response_info.value.status, 200)
                        page.wait_for_function(
                            "windowDays => { const canvas = document.querySelector('canvas.home-chart'); const payload = JSON.parse(canvas.dataset.home); return payload.window_days === windowDays && document.querySelector('[data-pw-pulse]').dataset.pwWindow === String(windowDays); }",
                            arg=window_days,
                        )
                        elapsed_seconds = (
                            page.evaluate("performance.now()") - started_at
                        ) / 1000
                        timings[window_days].append(elapsed_seconds)
                        self.assertLess(elapsed_seconds, 12)
                        self.assertEqual(
                            page.locator("section.home-chart-wrap").get_attribute(
                                "data-pw-refresh-failed"
                            ),
                            "false",
                        )

                    self.assertLess(timings[30][1], 2)
                    self.assertLess(timings[365][1], 2)
                    self.assertEqual(console_errors, [])
                    self.assertEqual(page_errors, [])
                finally:
                    context.close()
            finally:
                browser.close()

    def test_one_day_california_axis_keeps_fall_back_hours_in_browser(self) -> None:
        """The production refresh path renders 24 real instants across CA DST."""
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = browser.new_context(
                    viewport=VIEWPORTS["desktop"],
                    timezone_id="Asia/Tokyo",
                )
                page = context.new_page()
                console_errors: list[str] = []
                page_errors: list[str] = []
                page.on(
                    "console",
                    lambda message: console_errors.append(message.text)
                    if message.type == "error"
                    else None,
                )
                page.on("pageerror", lambda error: page_errors.append(str(error)))
                try:
                    page.goto(f"{self.live_server_url}/?locale=en", wait_until="networkidle")
                    page.wait_for_function("() => window.pwFilter")
                    fixture_computed_at = "2026-11-01T12:34:00+00:00"
                    page.evaluate(
                        """fixtureComputedAt => {
                          const canvas = document.querySelector('canvas.home-chart');
                          const payload = JSON.parse(canvas.dataset.home);
                          const end = Date.parse(fixtureComputedAt);
                          payload.days = Array.from(
                            {length: 288},
                            (_, index) => new Date(end - (288 - index) * 5 * 60 * 1000).toISOString()
                          );
                          Object.keys(payload.series).forEach((brand) => {
                            payload.series[brand] = payload.days.map(() => 1);
                          });
                          payload.computed_at = fixtureComputedAt;
                          payload.fetched_at = fixtureComputedAt;
                          [payload.pulse, payload.trend_narrative, payload.top_voices]
                            .forEach((projection) => { projection.computed_at = fixtureComputedAt; });
                          const replacement = document.createElement('canvas');
                          replacement.className = 'home-chart';
                          replacement.setAttribute('data-home', JSON.stringify(payload));
                          const html = replacement.outerHTML +
                            '<p class="chart-state" data-pw-chart-status hidden></p>';
                          window.fetch = () => Promise.resolve({
                            ok: true,
                            text: () => Promise.resolve(html),
                          });
                          document.dispatchEvent(new CustomEvent('pw:filter-change', {
                            detail: {filters: {window: 1}},
                          }));
                        }""",
                        fixture_computed_at,
                    )
                    page.wait_for_function(
                        "computedAt => JSON.parse(document.querySelector('canvas.home-chart').dataset.home).computed_at === computedAt",
                        arg=fixture_computed_at,
                    )
                    # General-style axis (owner items 19, 25): ticks are real instants that
                    # step back whole hours from the last bucket's end, labelled on the
                    # English 12-hour clock in each row's own zone, so the CA fall-back
                    # repeats a wall-clock hour instead of dropping an instant.
                    california_axis = page.evaluate(
                        """() => {
                          const canvas = document.querySelector('canvas.home-chart');
                          const chart = Chart.getChart(canvas);
                          const start = Date.parse(chart.data.labels[0]);
                          const step = Date.parse(chart.data.labels[1]) - start;
                          const ticks = chart.scales.xComparison.ticks;
                          const instants = ticks.map((tick) => start + (tick.value + 1) * step);
                          return {
                            labels: ticks.map((tick) => String(tick.label)),
                            expected: instants.map((instant) =>
                              window.pwTime.clockText(new Date(instant), 'en', 'America/Los_Angeles')),
                            gaps: instants.slice(1).map((instant, index) => instant - instants[index]),
                            lastEnd: instants[instants.length - 1],
                            payloadEnd: Date.parse(chart.data.labels[chart.data.labels.length - 1]) + step,
                          };
                        }"""
                    )
                    self.assertGreaterEqual(len(california_axis["labels"]), 6)
                    self.assertEqual(california_axis["labels"], california_axis["expected"])
                    self.assertEqual(len(set(california_axis["gaps"])), 1)
                    self.assertEqual(california_axis["gaps"][0] % (60 * 60 * 1000), 0)
                    self.assertEqual(california_axis["lastEnd"], california_axis["payloadEnd"])
                    self.assertEqual(console_errors, [])
                    self.assertEqual(page_errors, [])
                finally:
                    context.close()
            finally:
                browser.close()

    def test_headline_refresh_preserves_narrative_without_voices_on_mobile(self) -> None:
        """A window refresh retains the narrative without restoring removed voices."""
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = browser.new_context(viewport=VIEWPORTS["mobile"], timezone_id="Asia/Tokyo")
                _freeze_clock(context)
                page = context.new_page()
                try:
                    page.goto(f"{self.live_server_url}/?locale=en", wait_until="networkidle")
                    page.wait_for_function("() => window.pwFilter")
                    with page.expect_response(lambda response: "/chart.html?" in response.url) as response_info:
                        page.locator("[data-pw-window-btn='7']").click()
                    self.assertEqual(response_info.value.status, 200)
                    page.wait_for_function("() => document.querySelector('[data-pw-headline]').dataset.pwWindow === '7'")
                    self.assertEqual(page.locator('[data-pw-headline-voices]').count(), 0)
                    narrative = page.locator('[data-pw-headline]')
                    self.assertTrue(narrative.is_visible())
                    self.assertGreater(narrative.bounding_box()['height'], 0)
                    self.assertFalse(page.evaluate('document.documentElement.scrollWidth > innerWidth'))
                finally:
                    context.close()
            finally:
                browser.close()

    def test_schema_two_headline_renders_two_subjects_without_duplicate_anchor(
        self,
    ) -> None:
        """The real V22 template composes its anchor and body exactly once."""
        from core.models import Brand
        from monitor.trend_narrative_lifecycle import (
            mark_transport_completed,
            mark_transport_started,
            publish_generation,
            reserve_generation,
        )
        from x_monitor.config import HeadlineNarrativeConfig

        as_of = datetime.now(UTC)
        for key, name in (("minimax", "MiniMax"), ("deepseek", "DeepSeek")):
            Brand.objects.update_or_create(
                nickname=key,
                defaults={
                    "display_name": name,
                    "display_name_en": name,
                    "display_name_zh_cn": name,
                },
            )
        candidate_ids = ["minimax:full_window", "deepseek:episode:one"]
        snapshot = {
            "snapshot_schema_version": 1,
            "window_days": 1,
            "as_of": as_of.isoformat(),
            "coverage": {"state": "sufficient", "ratio": "1.000000"},
            "candidates": [
                {"candidate_id": candidate_id, "evidence": []}
                for candidate_id in candidate_ids
            ],
        }
        row = reserve_generation(
            source_cycle_id="browser-schema-two",
            window_days=1,
            facts_as_of=as_of,
            semantic_fingerprint="e" * 64,
            generation_facts=snapshot,
            publication_epoch=5,
            prompt_version="headline-v5-analytical",
            provider="deepseek",
            provider_host="api.deepseek.com",
            llm_model_name="deepseek-v4-pro",
            owner="browser-worker",
            now=as_of,
            lease_seconds=90,
            output_schema_version=2,
        )
        self.assertIsNotNone(row)
        self.assertTrue(
            mark_transport_started(
                row.pk,
                owner="browser-worker",
                fence=row.claim_fence,
                now=as_of,
            )
        )
        self.assertTrue(
            mark_transport_completed(
                row.pk,
                owner="browser-worker",
                fence=row.claim_fence,
                now=as_of + timedelta(milliseconds=500),
            )
        )
        subjects = [
            {
                "position": position,
                "support_type": "measured_candidate",
                "entity_type": "brand",
                "identity_type": "brand",
                "canonical_key_snapshot": key,
                "name_en_snapshot": name,
                "name_zh_cn_snapshot": name,
                "candidate_id": candidate_ids[position],
                "evidence_ids": [],
            }
            for position, (key, name) in enumerate(
                (("minimax", "MiniMax"), ("deepseek", "DeepSeek"))
            )
        ]
        self.assertTrue(
            publish_generation(
                row.pk,
                owner="browser-worker",
                fence=row.claim_fence,
                body_en=(
                    "MiniMax and DeepSeek both break into unusually sustained attention."
                ),
                body_zh_cn="MiniMax 与 DeepSeek 均进入异常且持续的高关注状态。",
                output_hash="f" * 64,
                input_tokens=100,
                output_tokens=40,
                latency_ms=200,
                now=as_of + timedelta(seconds=1),
                observations_en=["Both trajectories rise and then hold."],
                observations_zh_cn=["两条走势均在上升后保持稳定。"],
                selected_candidate_ids=candidate_ids,
                claims=[
                    {
                        "observation_index": -1,
                        "candidate_ids": candidate_ids,
                        "families": ["volume"],
                        "evidence_ids": [],
                    },
                    {
                        "observation_index": 0,
                        "candidate_ids": candidate_ids,
                        "families": ["volume"],
                        "evidence_ids": [],
                    }
                ],
                subjects=subjects,
            )
        )

        config = HeadlineNarrativeConfig(
            serving_enabled=True,
            activation_state="owner_override",
            publication_source="legacy_only",
        )
        unscoped_query = urlencode(
            {"filters": json.dumps({"brands": "__all__"})}
        )
        with (
            patch(
                "monitor.trend_narrative_projection._load_config",
                return_value=config,
            ),
            sync_playwright() as playwright,
        ):
            browser = playwright.chromium.launch()
            try:
                context = browser.new_context(
                    viewport=VIEWPORTS["desktop"],
                    timezone_id="Asia/Tokyo",
                )
                _freeze_clock(context)
                page = context.new_page()
                try:
                    page.goto(
                        f"{self.live_server_url}/?locale=en&{unscoped_query}",
                        wait_until="networkidle",
                    )
                    headline_body = page.locator("[data-pw-headline] .body")
                    rendered = " ".join(headline_body.inner_text().split())
                    self.assertEqual(rendered.count("MiniMax"), 1)
                    self.assertEqual(rendered.count("DeepSeek"), 1)
                    self.assertEqual(
                        headline_body.locator("[data-pw-headline-brand]").count(),
                        1,
                    )
                    self.assertEqual(
                        headline_body.locator("[data-pw-headline-brand]").get_attribute(
                            "href"
                        ),
                        "/brands/minimax/",
                    )
                    observations = page.locator(
                        "[data-pw-headline-observations] > li"
                    )
                    self.assertEqual(observations.count(), 1)
                    self.assertEqual(
                        observations.first.inner_text(),
                        "Both trajectories rise and then hold.",
                    )
                    observation_shape = observations.first.bounding_box()
                    self.assertIsNotNone(observation_shape)
                    self.assertGreater(observation_shape["width"], 0)
                    self.assertGreater(observation_shape["height"], 0)
                    payload = page.evaluate(
                        """() => JSON.parse(
                          document.querySelector('canvas.home-chart').dataset.home
                        ).trend_narrative"""
                    )
                    self.assertEqual(payload["schema_version"], 2)
                    self.assertEqual(len(payload["subjects"]), 2)
                    self.assertEqual(
                        payload["observations"],
                        ["Both trajectories rise and then hold."],
                    )
                    self.assertNotIn("claims", payload)
                    self.assertNotIn("evidence_ids", json.dumps(payload))
                    page.evaluate(
                        """() => {
                          const list = document.querySelector('[data-pw-headline-observations]');
                          list.firstElementChild.textContent = 'stale browser copy';
                        }"""
                    )
                    page.locator('[data-group="sentiment"]').press("Enter")
                    with page.expect_response(
                        lambda response: "/chart.html?" in response.url
                    ) as chart_info:
                        page.locator(
                            'body > .filter-dropdown.is-portaled input[value="positive"]'
                        ).uncheck()
                    self.assertIn(
                        "Both trajectories rise and then hold.",
                        chart_info.value.text(),
                    )
                    page.wait_for_function(
                        """() => document.querySelector(
                          '[data-pw-headline-observations] > li'
                        ).textContent === 'Both trajectories rise and then hold.'"""
                    )

                    page.goto(
                        f"{self.live_server_url}/?locale=zh_hans&{unscoped_query}",
                        wait_until="networkidle",
                    )
                    zh_observations = page.locator(
                        "[data-pw-headline-observations] > li"
                    )
                    self.assertEqual(zh_observations.count(), 1)
                    self.assertEqual(
                        zh_observations.first.inner_text(),
                        "两条走势均在上升后保持稳定。",
                    )
                    zh_shape = zh_observations.first.bounding_box()
                    self.assertIsNotNone(zh_shape)
                    self.assertGreater(zh_shape["width"], 0)
                    self.assertGreater(zh_shape["height"], 0)
                finally:
                    context.close()
            finally:
                browser.close()

    def test_no_story_headline_is_bilingual_after_atomic_dom_replacement(
        self,
    ) -> None:
        """A newer empty check replaces stale story DOM in both locales."""
        from monitor.trend_narrative_lifecycle import record_no_call_check
        from x_monitor.config import HeadlineNarrativeConfig

        checked_at = datetime.now(UTC)
        for window_days in (1, 7):
            facts = {
                "snapshot_schema_version": 1,
                "window_days": window_days,
                "as_of": checked_at.isoformat(),
                "coverage": {
                    "selected": {
                        "state": "sufficient",
                        "ratio": "1.000000",
                    },
                    "prior": {
                        "state": "sufficient",
                        "ratio": "1.000000",
                    },
                },
                "candidates": [],
            }
            self.assertIsNotNone(
                record_no_call_check(
                    source_cycle_id=f"browser-no-story-{window_days}",
                    window_days=window_days,
                    facts_as_of=checked_at,
                    semantic_fingerprint=str(window_days) * 64,
                    facts=facts,
                    checked_at=checked_at,
                    status="checked",
                    reason_code="insufficient_data",
                )
            )

        config = HeadlineNarrativeConfig(
            serving_enabled=True,
            activation_state="owner_override",
            publication_source="legacy_only",
        )
        unscoped_query = urlencode(
            {"filters": json.dumps({"brands": "__all__"})}
        )
        with (
            patch(
                "monitor.trend_narrative_projection._load_config",
                return_value=config,
            ),
            sync_playwright() as playwright,
        ):
            browser = playwright.chromium.launch()
            try:
                context = browser.new_context(
                    viewport=VIEWPORTS["desktop"],
                    timezone_id="Asia/Tokyo",
                )
                _freeze_clock(context)
                page = context.new_page()
                try:
                    expected_en = (
                        "No clear conversation story emerged in this window."
                    )
                    page.goto(
                        f"{self.live_server_url}/?locale=en&{unscoped_query}",
                        wait_until="networkidle",
                    )
                    headline = page.locator("[data-pw-headline]")
                    body = headline.locator("[data-pw-headline-body]")
                    self.assertEqual(body.inner_text(), expected_en)
                    self.assertEqual(
                        headline.locator("[data-pw-headline-brand]").count(),
                        0,
                    )
                    shape = body.bounding_box()
                    self.assertIsNotNone(shape)
                    self.assertGreater(shape["width"], 0)
                    self.assertGreater(shape["height"], 0)

                    body.evaluate(
                        "node => { node.textContent = 'stale browser story'; }"
                    )
                    with page.expect_response(
                        lambda response: "/chart.html?" in response.url
                    ):
                        page.locator("[data-pw-window-btn='7']").click()
                    page.wait_for_function(
                        """expected => document.querySelector(
                          '[data-pw-headline-body]'
                        )?.textContent === expected""",
                        arg=expected_en,
                    )
                    self.assertTrue(
                        headline.locator(
                            "[data-pw-headline-observations]"
                        ).is_hidden()
                    )
                    payload = page.evaluate(
                        """() => JSON.parse(
                          document.querySelector('canvas.home-chart').dataset.home
                        ).trend_narrative"""
                    )
                    self.assertEqual(payload["schema_version"], 2)
                    self.assertEqual(payload["window_days"], 7)
                    self.assertEqual(payload["body"], expected_en)
                    self.assertEqual(payload["subjects"], [])

                    page.goto(
                        f"{self.live_server_url}/?locale=zh_hans&{unscoped_query}",
                        wait_until="networkidle",
                    )
                    expected_zh = "这一时间段内没有出现明确的讨论主题。"
                    zh_body = page.locator("[data-pw-headline-body]")
                    self.assertEqual(zh_body.inner_text(), expected_zh)
                    zh_shape = zh_body.bounding_box()
                    self.assertIsNotNone(zh_shape)
                    self.assertGreater(zh_shape["width"], 0)
                    self.assertGreater(zh_shape["height"], 0)
                finally:
                    context.close()
            finally:
                browser.close()

    def test_why_first_flat_mix_and_quiet_leader_render_after_replacement(
        self,
    ) -> None:
        """Readers see grounded why, numeric color, and candid quiet wording."""
        from x_monitor.config import HeadlineNarrativeConfig

        as_of = datetime.now(UTC)
        release_en = (
            "DeepSeek users reported more downloads and improved intelligence "
            "after its latest model release; hands-on posts increased 60%, "
            "positive sentiment increased 50%, and post volume rose 50%."
        )
        release_zh = (
            "DeepSeek 最新模型发布后，用户称下载次数增加且智能表现提升；"
            "实际使用类帖子增加60%，正面情绪增加50%，帖子量增加50%。"
        )
        flat_en = (
            "DeepSeek users reported more downloads and improved intelligence; "
            "hands-on posts increased 60%, while overall post volume remained "
            "flat at 0% and positive sentiment increased 50%."
        )
        flat_zh = (
            "DeepSeek 用户称下载更频繁且智能表现提升；实际使用类帖子增加60%，"
            "总体帖子量保持在0%，正面情绪增加50%。"
        )
        quiet_en = (
            "In a mostly unremarkable week, MiniMax led with a small 0.1% rise "
            "in post volume."
        )
        quiet_zh = "在整体平淡的一周中，MiniMax 以帖子量小幅增加0.1%居首。"

        self._publish_why_first_browser_narrative(
            snapshot=_why_first_browser_snapshot(
                window_days=1,
                brand_key="deepseek",
                display_name="DeepSeek",
                volume_change="50.000000",
                selected_posts=150,
                prior_posts=100,
                include_mix=True,
                as_of=as_of,
            ),
            body_en=release_en,
            body_zh_cn=release_zh,
            families=["evidence", "post_type", "sentiment", "volume"],
            quantitative_fact_keys=[
                ("post_type", "count_change_pct"),
                ("sentiment", "count_change_pct"),
                ("volume", "change_pct"),
            ],
            explanation_type="recurring_content",
            evidence_ids=["deepseek_1_downloads", "deepseek_1_release"],
        )
        self._publish_why_first_browser_narrative(
            snapshot=_why_first_browser_snapshot(
                window_days=7,
                brand_key="deepseek",
                display_name="DeepSeek",
                volume_change="0.000000",
                selected_posts=100,
                prior_posts=100,
                include_mix=True,
                as_of=as_of,
            ),
            body_en=flat_en,
            body_zh_cn=flat_zh,
            families=["evidence", "post_type", "sentiment", "volume"],
            quantitative_fact_keys=[
                ("post_type", "count_change_pct"),
                ("volume", "change_pct"),
                ("sentiment", "count_change_pct"),
            ],
            explanation_type="structured_mix",
            evidence_ids=["deepseek_7_downloads", "deepseek_7_release"],
        )
        self._publish_why_first_browser_narrative(
            snapshot=_why_first_browser_snapshot(
                window_days=30,
                brand_key="minimax",
                display_name="MiniMax",
                volume_change="0.100000",
                selected_posts=1_001,
                prior_posts=1_000,
                include_mix=False,
                as_of=as_of,
            ),
            body_en=quiet_en,
            body_zh_cn=quiet_zh,
            families=["volume"],
            quantitative_fact_keys=[("volume", "change_pct")],
            explanation_type="quiet_relative_leader",
            evidence_ids=[],
        )

        def normalized(page, selector="[data-pw-headline] .body"):
            return " ".join(page.locator(selector).inner_text().split())

        config = HeadlineNarrativeConfig(
            serving_enabled=True,
            activation_state="owner_override",
            publication_source="legacy_only",
        )
        unscoped_query = urlencode(
            {"filters": json.dumps({"brands": "__all__"})}
        )
        cookies = self._authenticated_cookies("en")
        with (
            patch(
                "monitor.trend_narrative_projection._load_config",
                return_value=config,
            ),
            sync_playwright() as playwright,
        ):
            browser = playwright.chromium.launch()
            try:
                context = self._context_with_cookies(
                    browser,
                    cookies,
                    VIEWPORTS["desktop"],
                )
                page = context.new_page()
                try:
                    response = page.goto(
                        f"{self.live_server_url}/?{unscoped_query}",
                        wait_until="networkidle",
                    )
                    self.assertIsNotNone(response)
                    self.assertTrue(
                        response.headers.get("content-language", "en").startswith("en")
                    )
                    self.assertEqual(normalized(page), release_en)
                    self.assertGreater(
                        page.locator("[data-pw-headline-body]").bounding_box()["height"],
                        0,
                    )

                    for window_days, expected in ((7, flat_en), (30, quiet_en)):
                        page.locator("[data-pw-headline-body]").evaluate(
                            "node => { node.textContent = 'stale headline'; }"
                        )
                        with page.expect_response(
                            lambda result: "/chart.html?" in result.url
                        ):
                            page.locator(
                                f"[data-pw-window-btn='{window_days}']"
                            ).click()
                        page.wait_for_function(
                            """() => !document.querySelector(
                              '[data-pw-headline] .body'
                            )?.innerText.includes('stale headline')""",
                        )
                        self.assertEqual(normalized(page), expected)
                        if window_days == 7:
                            rendered_flat = normalized(page)
                            self.assertNotIn("release", rendered_flat.casefold())
                            self.assertLess(
                                rendered_flat.index("downloads"),
                                rendered_flat.index("60%"),
                            )

                    self.assertNotRegex(
                        normalized(page).casefold(),
                        r"surge|soar|momentum|breakout|remarkable rise",
                    )
                    payload = page.evaluate(
                        """() => JSON.parse(
                          document.querySelector('canvas.home-chart').dataset.home
                        ).trend_narrative"""
                    )
                    self.assertEqual(payload["schema_version"], 2)
                    self.assertNotIn("claims", payload)
                    self.assertNotIn("evidence_ids", json.dumps(payload))

                    with page.expect_navigation(wait_until="networkidle") as navigation:
                        page.locator("[data-pw-locale-btn='zh_cn']").click()
                    self.assertTrue(
                        navigation.value.headers.get("content-language", "").startswith(
                            "zh"
                        )
                    )
                    self.assertEqual(normalized(page), release_zh)
                    zh_window_query = urlencode(
                        {
                            "locale": "zh_hans",
                            "filters": json.dumps(
                                {"brands": "__all__", "window": 30}
                            ),
                        }
                    )
                    page.goto(
                        f"{self.live_server_url}/?{zh_window_query}",
                        wait_until="networkidle",
                    )
                    self.assertEqual(normalized(page), quiet_zh)
                    self.assertEqual(
                        page.locator("[data-pw-window-btn].is-active").get_attribute(
                            "data-pw-window-btn"
                        ),
                        "30",
                    )

                    for window_days, expected in ((7, flat_zh), (30, quiet_zh)):
                        with page.expect_response(
                            lambda result: "/chart.html?" in result.url
                        ):
                            page.locator(
                                f"[data-pw-window-btn='{window_days}']"
                            ).click()
                        page.wait_for_function(
                            """windowDays => document.querySelector(
                              '[data-pw-headline]'
                            )?.getAttribute('data-pw-window') === String(windowDays)""",
                            arg=window_days,
                        )
                        self.assertEqual(normalized(page), expected)
                        if window_days == 7:
                            rendered_flat = normalized(page)
                            self.assertNotIn("发布", rendered_flat)
                            self.assertLess(
                                rendered_flat.index("下载"),
                                rendered_flat.index("60%"),
                            )
                finally:
                    context.close()
            finally:
                browser.close()

    def test_pending_activation_blocks_raw_enabled_headline_in_browser(
        self,
    ) -> None:
        """Requested serving stays visibly disabled until activation resolves."""
        from x_monitor.config import HeadlineNarrativeConfig

        config = HeadlineNarrativeConfig(
            serving_enabled=True,
            activation_state="pending",
        )
        cookies = self._authenticated_cookies("en")
        with (
            patch(
                "monitor.trend_narrative_projection._load_config",
                return_value=config,
            ),
            sync_playwright() as playwright,
        ):
            browser = playwright.chromium.launch()
            try:
                context = self._context_with_cookies(
                    browser,
                    cookies,
                    VIEWPORTS["desktop"],
                )
                page = context.new_page()
                try:
                    response = page.goto(
                        self.live_server_url,
                        wait_until="networkidle",
                    )
                    self.assertIsNotNone(response)
                    self.assertEqual(response.status, 200)
                    state = page.locator("[data-pw-headline-state]")
                    body = page.locator("[data-pw-headline-body]")
                    fallback = page.locator("[data-pw-headline-empty]")
                    # General style keeps the state label in sentence case (no uppercase transform).
                    self.assertEqual(state.inner_text(), "Disabled")
                    self.assertEqual(body.inner_text(), "Trend summary is unavailable.")
                    self.assertFalse(body.is_visible())
                    self.assertEqual(
                        fallback.inner_text(), "Trend summary is unavailable."
                    )
                    self.assertEqual(
                        page.locator("[data-pw-headline-item-title]:visible").count(),
                        0,
                    )
                    for visible in (state, fallback):
                        shape = visible.bounding_box()
                        self.assertIsNotNone(shape)
                        self.assertGreater(shape["width"], 0)
                        self.assertGreater(shape["height"], 0)
                finally:
                    context.close()
            finally:
                browser.close()

    def test_per_brand_narratives_render_bilingually_as_semantic_cards(self) -> None:
        """An explicit two-brand filter reads hourly cards on desktop and mobile."""
        from core.models import Brand, BrandTrendNarrative, TrendNarrativeRun
        from monitor.trend_narrative_constants import HOURLY_WORKFLOW
        from monitor.trend_narrative_lifecycle import (
            activate_trend_narrative_run,
            prepare_brand_trend_narrative,
        )
        from x_monitor.config import HeadlineNarrativeConfig

        now = datetime.now(UTC)
        brands = []
        for key, name in (("deepseek", "DeepSeek"), ("minimax", "MiniMax")):
            brand, _ = Brand.objects.update_or_create(
                nickname=key,
                defaults={
                    "display_name": name,
                    "display_name_en": name,
                    "display_name_zh_cn": name,
                },
            )
            brands.append(brand)
        run = TrendNarrativeRun.objects.create(
            source_cycle_id="browser-u6-per-brand",
            workflow_key=HOURLY_WORKFLOW,
            window_days=1,
            facts_as_of=now,
            packet_schema_version=3,
            snapshot={"private": True},
            brand_manifest=[brand.nickname for brand in brands],
            batch_manifest=[[brand.nickname for brand in brands]],
            internal_order=[brand.nickname for brand in brands],
        )
        copy = (
            (
                brands[0],
                now - timedelta(minutes=5),
                "DeepSeek discussion rose after developers shared hands-on tests.",
                "Users highlighted faster local inference and steadier coding output.",
                "开发者分享上手测试后，DeepSeek讨论量上升。",
                "用户重点提到更快的本地推理和更稳定的代码输出。",
            ),
            (
                brands[1],
                now - timedelta(hours=2),
                "MiniMax conversation stayed flat while usage questions gained share.",
                "Posts focused on deployment setup rather than a new release.",
                "MiniMax讨论量基本持平，但使用问题的占比上升。",
                "帖子主要讨论部署设置，而非新版本发布。",
            ),
        )
        for brand, verified_at, headline_en, secondary_en, headline_zh, secondary_zh in copy:
            prepare_brand_trend_narrative(
                run=run,
                brand_key=brand.nickname,
                brand_name_en=brand.display_name_en,
                brand_name_zh_cn=brand.display_name_zh_cn,
                status=BrandTrendNarrative.Status.APPROVED,
                attempted_at=verified_at,
                verified_at=verified_at,
                headline_en=headline_en,
                headline_zh_cn=headline_zh,
                secondary_en=secondary_en,
                secondary_zh_cn=secondary_zh,
                critic_decision=BrandTrendNarrative.CriticDecision.APPROVE,
                narrative_kind=BrandTrendNarrative.NarrativeKind.CONTENT_SHIFT,
                confidence=BrandTrendNarrative.Confidence.HIGH,
            )
        self.assertTrue(activate_trend_narrative_run(run.pk, now=now))
        _clear_home_pulse_cache()

        config = HeadlineNarrativeConfig(
            serving_enabled=True,
            activation_state="owner_override",
            publication_source="prefer_per_brand",
            legacy_fallback_enabled=False,
        )
        artifact_dir = _artifact_dir()
        cases = (
            (
                "en",
                self._anonymous_cookies("en"),
                VIEWPORTS["desktop"],
                "DeepSeek discussion rose after developers shared hands-on tests.",
                "Stale · last verified 2 hr ago",
            ),
            (
                "zh_hans",
                self._anonymous_cookies("zh_hans"),
                VIEWPORTS["mobile"],
                "开发者分享上手测试后，DeepSeek讨论量上升。",
                "过期 · 上次验证于2小时前",
            ),
        )
        with (
            patch(
                "monitor.trend_narrative_projection._load_config",
                return_value=config,
            ),
            sync_playwright() as playwright,
        ):
            browser = playwright.chromium.launch()
            try:
                for locale, cookies, viewport, first_headline, stale_label in cases:
                    with self.subTest(locale=locale, viewport=viewport):
                        context = self._context_with_cookies(
                            browser,
                            cookies,
                            viewport,
                        )
                        page = context.new_page()
                        try:
                            response = page.goto(
                                f"{self.live_server_url}/?brands=minimax,deepseek",
                                wait_until="networkidle",
                            )
                            self.assertIsNotNone(response)
                            self.assertEqual(response.status, 200)
                            cards = page.locator("article[data-pw-headline-item]")
                            self.assertEqual(cards.count(), 2)
                            self.assertEqual(
                                cards.nth(0).locator("h2").evaluate(
                                    """element => Array.from(element.childNodes)
                                      .filter(node => node.nodeType === Node.TEXT_NODE)
                                      .map(node => node.textContent).join('').trim()"""
                                ),
                                first_headline,
                            )
                            self.assertEqual(
                                cards.nth(1)
                                .locator("[data-pw-headline-item-state]")
                                .inner_text(),
                                stale_label,
                            )
                            stale_state = cards.nth(1).locator(
                                "[data-pw-headline-item-state]"
                            )
                            absolute = stale_state.get_attribute("title")
                            self.assertIsNotNone(absolute)
                            self.assertIn("UTC", absolute)
                            self.assertIn(
                                absolute,
                                stale_state.get_attribute("aria-label"),
                            )
                            self.assertTrue(
                                page.locator("[data-pw-headline-legacy]").is_hidden()
                            )
                            detail = cards.nth(0).locator("[data-pw-headline-detail]")
                            sibling_detail = cards.nth(1).locator(
                                "[data-pw-headline-detail]"
                            )
                            secondary = cards.nth(0).locator(
                                "[data-pw-headline-item-secondary]"
                            )
                            secondary_copy = secondary.locator(
                                "[data-pw-headline-secondary-copy]"
                            )
                            self.assertTrue(secondary.is_hidden())
                            self.assertEqual(detail.get_attribute("aria-expanded"), "false")
                            expected_more = "更多" if locale == "zh_hans" else "more"
                            expected_less = "收起" if locale == "zh_hans" else "less"
                            self.assertEqual(detail.inner_text(), expected_more)
                            self.assertEqual(
                                page.locator("[data-pw-headline-hide]").count(), 0
                            )
                            self.assertIsNone(secondary_copy.get_attribute("role"))
                            self.assertIsNone(secondary_copy.get_attribute("tabindex"))
                            self.assertNotEqual(
                                secondary_copy.evaluate(
                                    "node => getComputedStyle(node).userSelect"
                                ),
                                "none",
                            )
                            detail.click()
                            self.assertTrue(secondary.is_visible())
                            self.assertEqual(detail.get_attribute("aria-expanded"), "true")
                            self.assertEqual(detail.inner_text(), expected_less)
                            self.assertTrue(
                                detail.evaluate("node => document.activeElement === node")
                            )
                            self.assertEqual(
                                sibling_detail.get_attribute("aria-expanded"), "false"
                            )
                            page.locator("[data-pw-headline]").screenshot(
                                path=str(
                                    artifact_dir
                                    / f"per-brand-expanded-{locale}.png"
                                )
                            )
                            secondary_copy.click()
                            self.assertTrue(secondary.is_visible())
                            self.assertEqual(detail.get_attribute("aria-expanded"), "true")
                            detail.click()
                            self.assertTrue(secondary.is_hidden())
                            self.assertEqual(detail.get_attribute("aria-expanded"), "false")
                            self.assertEqual(detail.inner_text(), expected_more)
                            self.assertTrue(
                                detail.evaluate("node => document.activeElement === node")
                            )
                            detail.press("Enter")
                            self.assertTrue(secondary.is_visible())
                            self.assertEqual(detail.inner_text(), expected_less)
                            detail.press("Space")
                            self.assertTrue(secondary.is_hidden())
                            self.assertEqual(detail.inner_text(), expected_more)
                            detail.click()
                            old_card = cards.nth(0).element_handle()
                            with page.expect_response(
                                lambda response: "/chart.html" in response.url
                                and response.status == 200
                            ):
                                page.evaluate(
                                    "() => document.dispatchEvent(new CustomEvent('pw:filter-change'))"
                                )
                            page.wait_for_function(
                                "card => !card.isConnected", arg=old_card
                            )
                            refreshed_secondary = cards.nth(0).locator(
                                "[data-pw-headline-item-secondary]"
                            )
                            self.assertTrue(refreshed_secondary.is_visible())
                            refreshed_detail = cards.nth(0).locator("[data-pw-headline-detail]")
                            self.assertEqual(refreshed_detail.get_attribute("aria-expanded"), "true")
                            self.assertEqual(refreshed_detail.inner_text(), expected_less)
                            self.assertTrue(
                                refreshed_detail.evaluate("node => document.activeElement === node")
                            )
                            self.assertEqual(sibling_detail.get_attribute("aria-expanded"), "false")
                            for index in range(2):
                                bounds = cards.nth(index).bounding_box()
                                self.assertIsNotNone(bounds)
                                self.assertGreater(bounds["width"], 0)
                                self.assertGreater(bounds["height"], 0)
                                self.assertLessEqual(
                                    bounds["x"] + bounds["width"],
                                    viewport["width"] + 1,
                                )
                            page.locator("[data-pw-headline]").screenshot(
                                path=str(artifact_dir / f"per-brand-{locale}.png")
                            )
                        finally:
                            context.close()
            finally:
                browser.close()

    def test_anonymous_filters_window_and_pulse_share_one_request_state(self) -> None:
        """One V22 action emits one immutable state to feed and chart."""
        from core.materializations import refresh_materialization
        from monitor.each_chart_facts import EACH_FACTS
        from monitor.home_sentiment_counts import (
            HOME_CLASSIFICATION, HOME_SENTIMENT, read_home_multibrand_sentiment_counts, read_home_sentiment_counts,
        )
        from tests.test_chart_harvest_coverage import record_harvest

        now = datetime.now(UTC)
        record_harvest(now, finished_at=now, staggered=False)
        self.assertEqual(refresh_materialization(EACH_FACTS, force=True)["status"], "refreshed")
        self.assertEqual(refresh_materialization(HOME_SENTIMENT, force=True)["status"], "refreshed")
        self.assertEqual(refresh_materialization(HOME_CLASSIFICATION, force=True)["status"], "refreshed")
        saved_reads = []
        multibrand_reads = []

        def capture_multibrand_read(**kwargs):
            result = read_home_multibrand_sentiment_counts(**kwargs)
            if result is not None:
                multibrand_reads.append(kwargs)
            return result

        multibrand_patch = patch("monitor.home_sentiment_counts.read_home_multibrand_sentiment_counts", side_effect=capture_multibrand_read)
        multibrand_patch.start()
        self.addCleanup(multibrand_patch.stop)

        def capture_saved_read(**kwargs):
            result = read_home_sentiment_counts(**kwargs)
            if result is not None:
                saved_reads.append(kwargs)
            return result

        reader_patch = patch("monitor.home_sentiment_counts.read_home_sentiment_counts", side_effect=capture_saved_read)
        reader_patch.start()
        self.addCleanup(reader_patch.stop)

        def request_state(url: str) -> tuple[dict[str, object], int]:
            query = parse_qs(urlparse(url).query)
            self.assertEqual(len(query.get("filters", [])), 1, f"missing filters query: {url}")
            self.assertEqual(len(query.get("window", [])), 1, f"missing explicit window query: {url}")
            return json.loads(query["filters"][0]), int(query["window"][0])

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = browser.new_context(viewport=VIEWPORTS["desktop"], timezone_id="Asia/Tokyo")
                _freeze_clock(context)
                page = context.new_page()
                # Synthesis polls are unrelated to this filter-state test and
                # may otherwise outlive the page while its database is flushed.
                page.route(
                    "**/api/v2/post-synthesis-demands/",
                    lambda route: route.fulfill(json={"results": []}),
                )
                requests: list[str] = []
                page.on(
                    "request",
                    lambda request: requests.append(request.url)
                    if "/feed/?" in request.url or "/chart.html?" in request.url
                    else None,
                )

                def act(action) -> tuple[object, object]:
                    before_feed = len([url for url in requests if "/feed/?" in url])
                    before_chart = len([url for url in requests if "/chart.html?" in url])
                    with page.expect_response(lambda response: "/feed/?" in response.url) as feed_info:
                        with page.expect_response(lambda response: "/chart.html?" in response.url) as chart_info:
                            action()
                    feed_response = feed_info.value
                    chart_response = chart_info.value
                    self.assertEqual(feed_response.status, 200)
                    self.assertEqual(chart_response.status, 200)
                    page.wait_for_timeout(75)
                    self.assertEqual(
                        len([url for url in requests if "/feed/?" in url]) - before_feed,
                        1,
                        "one store event must start one feed request",
                    )
                    self.assertEqual(
                        len([url for url in requests if "/chart.html?" in url]) - before_chart,
                        1,
                        "one store event must start one chart request",
                    )
                    feed_state = request_state(feed_response.url)
                    chart_state = request_state(chart_response.url)
                    self.assertEqual(feed_state, chart_state)
                    return feed_response, chart_response

                try:
                    page.goto(f"{self.live_server_url}/?locale=en", wait_until="networkidle")
                    page.wait_for_function(
                        "() => window.pwFilter && document.querySelector('[data-pw-pulse-entry]')"
                    )

                    for selector in (
                        '[data-tier-grid="open"] input[data-pw-filter-group="brands"]',
                        '[data-tier-grid="closed"] input[data-pw-filter-group="brands"]',
                        '[data-group="post_types"] input[data-pw-filter-group="post_types"]',
                        '[data-group="product_labels"] input[data-pw-filter-group="product_labels"]',
                        '[data-group="role"] input[data-pw-filter-group="role"]',
                        '[data-group="lang"] input[data-pw-filter-group="lang"]',
                        '[data-group="sentiment"] input[data-pw-filter-group="sentiment"]',
                        '[data-group="audience_topics"] input[data-pw-filter-group="audience_topics"]',
                    ):
                        self.assertGreater(page.locator(selector).count(), 0, f"selector matched zero controls: {selector}")

                    dropdown = page.locator("body > .filter-dropdown.is-portaled")
                    brands_pill = page.locator('[data-group="brands"]')
                    brands_pill.press("Enter")
                    self.assertTrue(dropdown.is_visible())
                    box = dropdown.bounding_box()
                    self.assertIsNotNone(box)
                    self.assertGreater(box["width"], 0)
                    self.assertGreater(box["height"], 0)
                    self.assertGreaterEqual(box["x"], 0)
                    self.assertLessEqual(box["x"] + box["width"], VIEWPORTS["desktop"]["width"] + 1)

                    open_grid = dropdown.locator('[data-tier-grid="open"]')
                    act(dropdown.locator('[data-dd-action="clear"][data-dd-scope="visible"]').click)
                    self.assertEqual(page.evaluate("() => window.pwFilter.get().brands"), [])
                    self.assertEqual(open_grid.locator('input:checked').count(), 0)
                    act(dropdown.locator('[data-dd-action="all"][data-dd-scope="visible"]').click)
                    open_selection = page.evaluate("() => window.pwFilter.get().brands")
                    self.assertIsInstance(open_selection, list)
                    self.assertIn("qwen", open_selection)
                    self.assertNotIn("anthropic", open_selection)
                    dropdown.locator('[data-lens="closed"]').click()
                    act(dropdown.locator('[data-dd-action="all"][data-dd-scope="visible"]').click)
                    self.assertEqual(
                        page.evaluate("() => window.pwFilter.get().brands"),
                        "__all__",
                    )
                    self.assertEqual(
                        dropdown.locator('input[data-pw-filter-group="brands"]:checked').count(),
                        dropdown.locator('input[data-pw-filter-group="brands"]').count(),
                    )
                    self.assertFalse(
                        brands_pill.locator(".status-dot").evaluate(
                            "element => element.classList.contains('is-changed')"
                        )
                    )
                    brands_pill.press("Escape")

                    sentiment_pill = page.locator('[data-group="sentiment"]')
                    sentiment_pill.press("Enter")
                    positive = dropdown.locator('input[value="positive"]')
                    self.assertTrue(positive.is_checked())
                    feed_response, _ = act(positive.uncheck)
                    filters, window = request_state(feed_response.url)
                    self.assertEqual(window, 1)
                    self.assertNotEqual(filters.get("sentiment"), "__all__")
                    self.assertNotIn("positive", filters["sentiment"])
                    feed_payload = feed_response.json()
                    page.wait_for_function(
                        "() => JSON.parse(document.querySelector('canvas.home-chart').dataset.home).applied_filters.sentiment"
                    )
                    chart_payload = page.evaluate(
                        "() => JSON.parse(document.querySelector('canvas.home-chart').dataset.home)"
                    )
                    self.assertEqual(
                        sum(chart_payload["totals"].values()),
                        len(feed_payload["rows"]),
                        "fixture feed IDs and chart totals must change together",
                    )

                    feed_response, _ = act(page.locator("[data-pw-window-btn='7']").click)
                    filters, window = request_state(feed_response.url)
                    self.assertEqual(window, 7)
                    self.assertNotIn("positive", filters["sentiment"])
                    for selected_window in (7, 30, 365):
                        if selected_window != 7:
                            feed_response, _ = act(
                                page.locator(f"[data-pw-window-btn='{selected_window}']").click
                            )
                        page.wait_for_function(
                            """days => { const chart = JSON.parse(document.querySelector('canvas.home-chart').dataset.home);
                              return chart.window_days === days && Array.isArray(chart.applied_filters.sentiment)
                                && !chart.applied_filters.sentiment.includes('positive')
                                && Number(document.querySelector('[data-pw-pulse]').dataset.pwWindow) === days; }""",
                            arg=selected_window,
                        )
                        chart_payload = page.evaluate(
                            "() => JSON.parse(document.querySelector('canvas.home-chart').dataset.home)"
                        )
                        self.assertEqual(
                            sum(chart_payload["totals"].values()), len(feed_response.json()["rows"])
                        )
                    self.assertTrue(any(
                        read['brands'] is None and 'positive' not in read['sentiments']
                        and read['end'] - read['start'] >= timedelta(days=364)
                        for read in multibrand_reads
                    ))
                    type_pill = page.locator('[data-group="post_types"]')
                    type_pill.press("Enter")
                    type_choice = dropdown.locator('input[data-pw-filter-group="post_types"]:checked').first
                    self.assertEqual(type_choice.count(), 1)
                    before_type_reads = len(multibrand_reads)
                    feed_response, _ = act(type_choice.uncheck)
                    type_state, window = request_state(feed_response.url)
                    self.assertEqual(window, 365)
                    self.assertIsInstance(type_state['post_types'], list)
                    page.wait_for_function(
                        "() => Array.isArray(JSON.parse(document.querySelector('canvas.home-chart').dataset.home).applied_filters.post_types)"
                    )
                    chart_payload = page.evaluate(
                        "() => JSON.parse(document.querySelector('canvas.home-chart').dataset.home)"
                    )
                    self.assertEqual(sum(chart_payload['totals'].values()), len(feed_response.json()['rows']))
                    self.assertTrue(any(read.get('post_types') is not None for read in multibrand_reads[before_type_reads:]))
                    type_pill.press("Escape")
                    product_pill = page.locator('[data-group="product_labels"]')
                    product_pill.press("Enter")
                    product_choice = dropdown.locator('input[data-pw-filter-group="product_labels"]:checked').first
                    self.assertEqual(product_choice.count(), 1)
                    before_product_reads = len(multibrand_reads)
                    feed_response, _ = act(product_choice.uncheck)
                    product_state, window = request_state(feed_response.url)
                    self.assertEqual(window, 365)
                    self.assertIsInstance(product_state['product_labels'], list)
                    self.assertIsInstance(product_state['post_types'], list)
                    self.assertIsInstance(product_state['sentiment'], list)
                    self.assertNotIn('positive', product_state['sentiment'])
                    page.wait_for_function(
                        "() => Array.isArray(JSON.parse(document.querySelector('canvas.home-chart').dataset.home).applied_filters.product_labels)"
                    )
                    chart_payload = page.evaluate(
                        "() => JSON.parse(document.querySelector('canvas.home-chart').dataset.home)"
                    )
                    self.assertEqual(sum(chart_payload['totals'].values()), len(feed_response.json()['rows']))
                    self.assertTrue(any(
                        read.get('product_labels') is not None and read.get('post_types') is not None
                        and read.get('sentiments') is not None
                        for read in multibrand_reads[before_product_reads:]
                    ))
                    act(dropdown.locator('[data-dd-action="all"]').click)
                    product_pill.press("Escape")
                    type_pill.press("Enter")
                    act(dropdown.locator('[data-dd-action="all"]').click)
                    type_pill.press("Escape")
                    sentiment_pill.press("Enter")
                    act(dropdown.locator('[data-dd-action="all"]').click)
                    sentiment_pill.press("Escape")
                    act(page.locator("[data-pw-window-btn='1']").click)
                    residuals_by_group = {
                        "sentiment": ["__unclassified__"],
                        "post_types": ["other", "__unclassified__"],
                        "role": ["other"],
                        "audience_topics": [
                            "__no_audience_topic__",
                            "__unclassified__",
                        ],
                        "product_labels": [
                            "__no_product_signal__",
                            "__unclassified__",
                        ],
                    }
                    for group, residuals in residuals_by_group.items():
                        page.locator(f'[data-group="{group}"]').press("Enter")
                        self.assertTrue(dropdown.is_visible())
                        feed_response, _ = act(
                            dropdown.locator('[data-dd-action="other-only"]').click
                        )
                        selected, _ = request_state(feed_response.url)
                        self.assertEqual(selected[group], residuals)
                        feed_response, _ = act(
                            dropdown.locator('[data-dd-action="all"]').click
                        )
                        selected, _ = request_state(feed_response.url)
                        self.assertEqual(selected[group], "__all__")
                        feed_response, _ = act(
                            dropdown.locator('[data-dd-action="clear"]').click
                        )
                        selected, _ = request_state(feed_response.url)
                        self.assertEqual(selected[group], [])
                        page.locator(f'[data-group="{group}"]').press("Escape")

                    for group in residuals_by_group:
                        page.locator(f'[data-group="{group}"]').press("Enter")
                        act(dropdown.locator('[data-dd-action="all"]').click)
                        page.locator(f'[data-group="{group}"]').press("Escape")

                    pulse = page.locator("[data-pw-pulse-entry]").first
                    self.assertEqual(pulse.evaluate("element => element.parentElement.tagName"), "LI")
                    self.assertEqual(pulse.get_attribute("aria-pressed"), "false")
                    self.assertRegex(pulse.get_attribute("aria-label") or "", r".+, (up|down|flat) \d+ percent|.+, NEW")
                    nickname = pulse.get_attribute("data-pw-pulse-entry")

                    act(pulse.click)
                    page.wait_for_function(
                        "nickname => JSON.stringify(window.pwFilter.get().brands) === JSON.stringify([nickname])",
                        arg=nickname,
                    )
                    self.assertEqual(page.locator(f'[data-pw-pulse-entry="{nickname}"]').get_attribute("aria-pressed"), "true")
                    checked_brands = page.locator('[data-pw-filter-group="brands"]:checked')
                    self.assertEqual(checked_brands.count(), 1)
                    self.assertEqual(checked_brands.first.get_attribute("value"), nickname)

                    sentiment_pill.press("Enter")
                    positive = dropdown.locator('input[value="positive"]')
                    act(positive.uncheck)
                    sentiment_pill.press("Escape")
                    feed_response, _ = act(page.locator("[data-pw-window-btn='7']").click)
                    filters, window = request_state(feed_response.url)
                    self.assertEqual(window, 7)
                    self.assertEqual(filters["brands"], [nickname])
                    for selected_window in (7, 30, 365):
                        if selected_window != 7:
                            feed_response, _ = act(
                                page.locator(f"[data-pw-window-btn='{selected_window}']").click
                            )
                        page.wait_for_function(
                            """([nickname, days]) => { const chart = JSON.parse(document.querySelector('canvas.home-chart').dataset.home);
                              return chart.window_days === days && chart.applied_filters.brands.includes(nickname)
                                && Array.isArray(chart.applied_filters.sentiment) && !chart.applied_filters.sentiment.includes('positive')
                                && Number(document.querySelector('[data-pw-pulse]').dataset.pwWindow) === days; }""",
                            arg=[nickname, selected_window],
                        )
                        chart_payload = page.evaluate(
                            "() => JSON.parse(document.querySelector('canvas.home-chart').dataset.home)"
                        )
                        self.assertGreater(sum(chart_payload["totals"].values()), 0)
                        self.assertEqual(
                            sum(chart_payload["totals"].values()), len(feed_response.json()["rows"])
                        )
                    self.assertGreaterEqual(len(saved_reads), 3)
                    act(page.locator("[data-pw-window-btn='1']").click)

                    act(lambda: page.locator(f'[data-pw-pulse-entry="{nickname}"]').press("Enter"))
                    self.assertEqual(page.evaluate("() => window.pwFilter.get().brands"), "__all__")
                    self.assertEqual(page.locator(f'[data-pw-pulse-entry="{nickname}"]').get_attribute("aria-pressed"), "false")
                    self.assertEqual(
                        page.locator('[data-pw-filter-group="brands"]:checked').count(),
                        page.locator('[data-pw-filter-group="brands"]').count(),
                    )

                    act(lambda: page.locator(f'[data-pw-pulse-entry="{nickname}"]').press("Space"))
                    self.assertEqual(page.evaluate("() => window.pwFilter.get().brands"), [nickname])
                    act(lambda: page.locator(f'[data-pw-pulse-entry="{nickname}"]').click())
                    self.assertEqual(page.evaluate("() => window.pwFilter.get().brands"), "__all__")

                    feed_response, _ = act(page.locator("[data-pw-window-btn='7']").click)
                    filters, window = request_state(feed_response.url)
                    self.assertEqual(filters["window"], 7)
                    self.assertEqual(window, 7)
                    page.wait_for_function(
                        "() => JSON.parse(document.querySelector('canvas.home-chart').dataset.home).window_days === 7"
                    )
                    page.wait_for_load_state("networkidle")
                finally:
                    context.close()
            finally:
                browser.close()

    def test_v24_locale_and_window_controls_keep_geometry_and_copy(self) -> None:
        """Control labels change per language without moving the controls.

        The General-style segmented controls size each button to its label (the
        approved prototype's ``width: auto``), so widths are no longer equal; the
        buttons keep one height in every language and stay inside the masthead.
        """
        cookies_by_locale = {
            locale: self._anonymous_cookies(locale) for locale in PRODUCT_LOCALES
        }
        expected_labels = {
            "en": ["1d", "7d", "30d", "365d"],
            "zh_cn": ["1天", "7天", "30天", "365天"],
            "ja": ["1日", "7日", "30日", "365日"],
        }
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                for viewport_name, viewport in {
                    "desktop": VIEWPORTS["desktop"],
                    "compressed-520": {"width": 520, "height": 844},
                    "mobile-393": {"width": 393, "height": 852},
                    "mobile-320": {"width": 320, "height": 844},
                }.items():
                    baseline = None
                    for locale in PRODUCT_LOCALES:
                        with self.subTest(viewport=viewport_name, locale=locale):
                            context = self._context_with_cookies(
                                browser, cookies_by_locale[locale], viewport
                            )
                            page = context.new_page()
                            try:
                                page.goto(
                                    f"{self.live_server_url}/",
                                    wait_until="networkidle",
                                )
                                page.wait_for_function("() => window.__pwTz")
                                geometry = page.evaluate(
                                    """() => {
                                      const rect = (element) => {
                                        const box = element.getBoundingClientRect();
                                        return {x: box.x, y: box.y, top: box.top, left: box.left, width: box.width, height: box.height, right: box.right, bottom: box.bottom};
                                      };
                                      // General-style masthead: the controls row is display:contents,
                                      // so the topbar is the container; the wordmark replaces the
                                      // two-line Pushin' Weight title.
                                      const controls = document.querySelector('.topbar');
                                      const appName = document.querySelector('.app-name');
                                      const wordmark = appName.querySelector('.pw-wordmark');
                                      return {
                                        controls: rect(controls),
                                        locale: [...document.querySelectorAll('[data-pw-locale-btn]')].map(rect),
                                        windows: [...document.querySelectorAll('[data-pw-window-btn]')].map(rect),
                                        timezone: rect(document.querySelector('[data-tz-widget]')),
                                        title: {
                                          app: rect(appName),
                                          wordmark: rect(wordmark),
                                          text: wordmark.innerText,
                                          legacyLettering: appName.querySelectorAll('.zh, .en').length,
                                        },
                                      };
                                    }"""
                                )
                                for group in ("locale", "windows"):
                                    heights = [item["height"] for item in geometry[group]]
                                    self.assertLessEqual(max(heights) - min(heights), 0.5)
                                    self.assertTrue(all(item["width"] > 0 for item in geometry[group]))
                                self.assertLessEqual(
                                    geometry["timezone"]["right"],
                                    geometry["controls"]["right"] + 0.5,
                                )
                                self.assertGreaterEqual(
                                    geometry["windows"][0]["left"],
                                    geometry["controls"]["left"] - 0.5,
                                )
                                if geometry["timezone"]["top"] >= geometry["windows"][-1]["bottom"] - 0.5:
                                    # Phone widths: the clock pill takes its own row (prototype).
                                    self.assertGreaterEqual(
                                        geometry["timezone"]["left"], geometry["controls"]["left"] - 0.5
                                    )
                                else:
                                    self.assertLessEqual(
                                        geometry["windows"][-1]["right"],
                                        geometry["timezone"]["left"] + 0.5,
                                    )
                                self.assertEqual(
                                    page.locator("[data-pw-window-btn]").all_inner_texts(),
                                    expected_labels[locale],
                                )
                                self.assertEqual(page.locator(".pulse-bar-head").count(), 0)
                                self.assertGreater(
                                    page.locator("[data-pw-pulse-entry]").count(), 0
                                )
                                self.assertEqual(geometry["title"]["text"], "PUSHINWEIGHT")
                                self.assertEqual(geometry["title"]["legacyLettering"], 0)
                                self.assertLessEqual(geometry["title"]["wordmark"]["height"], 20)
                                self.assertGreaterEqual(
                                    geometry["title"]["wordmark"]["left"],
                                    geometry["title"]["app"]["left"] - 0.5,
                                )
                                self.assertLessEqual(
                                    geometry["title"]["wordmark"]["right"],
                                    geometry["title"]["app"]["right"] + 0.5,
                                )
                                signature = {
                                    "controls": geometry["controls"],
                                    "locale": geometry["locale"],
                                    "windows": geometry["windows"],
                                    "timezone": geometry["timezone"],
                                }
                                if baseline is None:
                                    baseline = signature
                                else:
                                    for group in ("locale", "windows"):
                                        for actual, expected in zip(
                                            signature[group], baseline[group], strict=True
                                        ):
                                            self.assertAlmostEqual(
                                                actual["top"], expected["top"], delta=0.5
                                            )
                                            self.assertAlmostEqual(
                                                actual["height"], expected["height"], delta=0.5
                                            )
                                    self.assertAlmostEqual(
                                        signature["timezone"]["height"],
                                        baseline["timezone"]["height"],
                                        delta=0.5,
                                    )
                            finally:
                                context.close()
            finally:
                browser.close()

    def test_home_preferences_migrate_safe_fields_without_restoring_expensive_state(self) -> None:
        """v1 storage migrates only safe preferences and never restores filters."""
        cookies = self._anonymous_cookies("en")
        cookies.append(
            {"name": "home_window", "value": "365", "url": self.live_server_url}
        )
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = self._context_with_cookies(
                    browser,
                    cookies,
                    VIEWPORTS["desktop"],
                )
                legacy = {
                    "version": 1,
                    "locale": "en",
                    "timezone": "ca",
                    "lens": {"brands": "closed", "nationalism": "cn"},
                    "window": 365,
                    "filters": {"brands": ["qwen"], "window": 365},
                    "pulseBrands": ["qwen"],
                }
                context.add_init_script(
                    f"localStorage.setItem({json.dumps('pushinweight.home.preferences.v1:anonymous')}, "
                    f"JSON.stringify({json.dumps(legacy)})); "
                    "window.__pwPreferenceEvents = []; "
                    "document.addEventListener('pw:filter-change', event => "
                    "window.__pwPreferenceEvents.push(event.detail.key));"
                )
                page = context.new_page()
                runtime_requests: list[str] = []
                page.on(
                    "request",
                    lambda request: runtime_requests.append(request.url)
                    if "/chart.html?" in request.url or "/feed/?" in request.url
                    else None,
                )
                try:
                    page.goto(f"{self.live_server_url}/", wait_until="networkidle")
                    page.wait_for_function("() => window.pwFilter && window.__pwTz")
                    state = page.evaluate(
                        """() => ({
                          filters: window.pwFilter.get(),
                          preferences: window.pwFilter.getPreferences(),
                          storage: Object.fromEntries(Object.keys(localStorage).map(key => [key, localStorage.getItem(key)])),
                          pressed: [...document.querySelectorAll('[data-pw-pulse-entry][aria-pressed="true"]')].map(node => node.dataset.pwPulseEntry),
                          events: window.__pwPreferenceEvents,
                        })"""
                    )
                    self.assertEqual(state["filters"]["window"], 1)
                    self.assertEqual(state["preferences"]["version"], 2)
                    self.assertEqual(state["preferences"]["timezone"], "ca")
                    self.assertEqual(state["preferences"]["lens"], {"brands": "closed", "nationalism": "cn"})
                    self.assertNotIn("filters", state["preferences"])
                    self.assertNotIn("window", state["preferences"])
                    self.assertNotIn("pulseBrands", state["preferences"])
                    self.assertEqual(state["pressed"], [])
                    self.assertIn("pushinweight.home.preferences.v2:anonymous", state["storage"])
                    self.assertNotIn("pushinweight.home.preferences.v1:anonymous", state["storage"])
                    self.assertNotIn("restore", state["events"])
                    cookie_values = {
                        cookie["name"]: cookie["value"]
                        for cookie in context.cookies()
                    }
                    self.assertEqual(
                        cookie_values["home_window"],
                        "365",
                        "public home must ignore shared non-public window state without erasing it",
                    )
                    startup_requests = list(runtime_requests)
                    self.assertEqual(
                        startup_requests,
                        [],
                        "migrating v1 expensive state must not trigger startup data requests",
                    )

                    page.evaluate(
                        "() => { window.pwFilter.set('window', 30); window.pwFilter.set('brands', ['qwen']); }"
                    )
                    page.wait_for_timeout(100)
                    page.reload(wait_until="networkidle")
                    reloaded = page.evaluate(
                        "() => ({filters: window.pwFilter.get(), preferences: window.pwFilter.getPreferences()})"
                    )
                    self.assertEqual(reloaded["filters"]["window"], 1)
                    self.assertNotEqual(reloaded["filters"]["window"], 30)
                    self.assertEqual(reloaded["preferences"]["version"], 2)
                    self.assertEqual(reloaded["preferences"]["timezone"], "ca")

                    page.evaluate(
                        "() => { window.pwFilter.setPreference('locale', 'zh_cn'); window.pwFilter.setLens('brands', 'closed'); window.pwFilter.setLens('nationalism', 'cn'); }"
                    )
                    with page.expect_navigation(wait_until="networkidle"):
                        page.locator('[data-pw-locale-btn="zh_cn"]').click()
                    self.assertEqual(page.locator('[data-pw-locale-btn].is-active').inner_text(), "中文")
                    page.reload(wait_until="networkidle")
                    safe_reload = page.evaluate(
                        "() => ({preferences: window.pwFilter.getPreferences(), locale: document.body.dataset.pwLocale})"
                    )
                    self.assertEqual(safe_reload["locale"], "zh_cn")
                    self.assertEqual(safe_reload["preferences"]["timezone"], "ca")
                    self.assertEqual(safe_reload["preferences"]["lens"], {"brands": "closed", "nationalism": "cn"})

                    override = json.dumps({"brands": ["minimax"], "window": 7})
                    page.goto(
                        f"{self.live_server_url}/?{urlencode({'filters': override})}",
                        wait_until="networkidle",
                    )
                    self.assertEqual(page.evaluate("() => window.pwFilter.get().window"), 7)
                    self.assertEqual(page.evaluate("() => window.pwFilter.get().brands"), ["minimax"])
                    page.goto(f"{self.live_server_url}/", wait_until="networkidle")
                    self.assertEqual(page.evaluate("() => window.pwFilter.get().window"), 1)
                    next_page = context.new_page()
                    try:
                        next_page.goto(f"{self.live_server_url}/", wait_until="networkidle")
                        self.assertEqual(next_page.evaluate("() => window.pwFilter.get().window"), 1)
                        self.assertEqual(next_page.evaluate("() => window.pwFilter.getPreferences().timezone"), "ca")
                    finally:
                        next_page.close()
                finally:
                    context.close()
            finally:
                browser.close()

    def test_saved_original_locale_migrates_to_english_for_v1_and_v2_storage(self) -> None:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                for version in (1, 2):
                    with self.subTest(version=version):
                        context = browser.new_context(
                            viewport=VIEWPORTS["desktop"], timezone_id="Asia/Tokyo"
                        )
                        _freeze_clock(context)
                        storage_key = (
                            f"pushinweight.home.preferences.v{version}:anonymous"
                        )
                        stored = {
                            "version": version,
                            "locale": "original",
                            "timezone": "ca",
                            "lens": {"brands": "closed", "nationalism": "cn"},
                        }
                        context.add_init_script(
                            "if (!sessionStorage.getItem('original-locale-seeded')) {"
                            f"localStorage.setItem({json.dumps(storage_key)}, "
                            f"JSON.stringify({json.dumps(stored)}));"
                            "sessionStorage.setItem('original-locale-seeded', '1');"
                            "}"
                        )
                        page = context.new_page()
                        locale_posts: list[str] = []
                        page.on(
                            "request",
                            lambda request, posts=locale_posts: posts.append(request.url)
                            if request.method == "POST" and "/locale/en/" in request.url
                            else None,
                        )
                        try:
                            page.goto(
                                f"{self.live_server_url}/", wait_until="networkidle"
                            )
                            page.wait_for_function(
                                "() => document.body.dataset.pwLocale === 'en' && "
                                "window.pwFilter?.getPreferences().locale === 'en'"
                            )
                            state = page.evaluate(
                                """() => ({
                                  locale: document.body.dataset.pwLocale,
                                  active: document.querySelector('[data-pw-locale-btn].is-active')?.dataset.pwLocaleBtn,
                                  preferences: window.pwFilter.getPreferences(),
                                  storage: Object.fromEntries(Object.keys(localStorage).map(key => [key, JSON.parse(localStorage.getItem(key))])),
                                })"""
                            )
                            self.assertEqual(state["locale"], "en")
                            self.assertEqual(state["active"], "en")
                            self.assertEqual(state["preferences"]["locale"], "en")
                            self.assertEqual(state["preferences"]["timezone"], "ca")
                            self.assertEqual(
                                state["preferences"]["lens"],
                                {"brands": "closed", "nationalism": "cn"},
                            )
                            self.assertEqual(
                                state["storage"][
                                    "pushinweight.home.preferences.v2:anonymous"
                                ]["locale"],
                                "en",
                            )
                            self.assertEqual(len(locale_posts), 1)
                            self.assertEqual(
                                {cookie["name"]: cookie["value"] for cookie in context.cookies()}[
                                    "locale"
                                ],
                                "en",
                            )
                        finally:
                            context.close()
            finally:
                browser.close()

    def test_home_response_binds_the_deployed_revision_header(self) -> None:
        candidate = "d" * 40
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("RENDER_GIT_COMMIT", None)
            os.environ["BRIDGEWRIGHT_TARGET_REVISION"] = candidate
            response = Client(HTTP_HOST="localhost").get("/", secure=True)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response["X-Bridgewright-Revision"], candidate)
            cookies = self._anonymous_cookies("en")

            with sync_playwright() as playwright:
                browser = playwright.chromium.launch()
                try:
                    context = self._context_with_cookies(
                        browser,
                        cookies,
                        VIEWPORTS["desktop"],
                    )
                    page = context.new_page()
                    try:
                        navigation = page.goto(
                            f"{self.live_server_url}/",
                            wait_until="domcontentloaded",
                        )
                        self.assertIsNotNone(navigation)
                        self.assertEqual(navigation.status, 200)
                        self.assertEqual(
                            navigation.headers.get("x-bridgewright-revision"),
                            candidate,
                        )
                    finally:
                        context.close()
                finally:
                    browser.close()

    def test_safe_preferences_and_invalid_storage_fall_back(self) -> None:
        cookies: list[dict[str, str]] = []
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = self._context_with_cookies(
                    browser, cookies, VIEWPORTS["desktop"]
                )
                context.add_init_script(
                    "window.__pwLocaleChanges = []; "
                    "document.addEventListener('pw:locale-change', event => "
                    "window.__pwLocaleChanges.push(event.detail.locale));"
                )
                page = context.new_page()
                errors: list[str] = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                try:
                    page.goto(f"{self.live_server_url}/", wait_until="networkidle")
                    storage_key = page.evaluate("() => window.pwFilter.storageKey")
                    preferences = page.evaluate("() => window.pwFilter.getPreferences()")
                    preferences["locale"] = "en"
                    preferences["timezone"] = "ca"
                    preferences["lens"] = {"brands": "closed", "nationalism": "cn"}
                    page.evaluate(
                        "([key, value]) => localStorage.setItem(key, JSON.stringify(value))",
                        [storage_key, preferences],
                    )

                    runtime_requests: list[str] = []
                    page.on(
                        "request",
                        lambda request: runtime_requests.append(request.url)
                        if "/chart.html?" in request.url or "/feed/?" in request.url
                        else None,
                    )
                    page.reload(wait_until="networkidle")
                    synchronized = page.evaluate(
                        "() => ({locale: document.body.dataset.pwLocale, "
                        "preferences: window.pwFilter.getPreferences(), "
                        "localeChanges: window.__pwLocaleChanges})"
                    )
                    self.assertEqual(synchronized["locale"], "zh_hans")
                    self.assertEqual(synchronized["preferences"]["locale"], "zh_hans")
                    self.assertEqual(synchronized["localeChanges"], [])
                    self.assertEqual(
                        runtime_requests,
                        [],
                        "server-authored startup locale must not refetch chart or feed",
                    )

                    legacy = {
                        "version": 1,
                        "locale": "en",
                        "timezone": "local",
                        "lens": {"brands": "open", "nationalism": "us"},
                        "window": 365,
                        "filters": {"window": 365, "brands": ["qwen"]},
                        "pulseBrands": ["qwen"],
                    }
                    page.evaluate(
                        "([key, value]) => localStorage.setItem(key, JSON.stringify(value))",
                        ["pushinweight.home.preferences.v1:anonymous", legacy],
                    )
                    page.reload(wait_until="networkidle")
                    coexistence = page.evaluate(
                        "() => ({keys: Object.keys(localStorage), preferences: window.pwFilter.getPreferences()})"
                    )
                    self.assertIn(storage_key, coexistence["keys"])
                    self.assertNotIn("pushinweight.home.preferences.v1:anonymous", coexistence["keys"])
                    self.assertEqual(coexistence["preferences"]["timezone"], "ca")

                    page.evaluate(
                        "([key, legacyKey, value]) => { localStorage.setItem(key, '{malformed'); localStorage.setItem(legacyKey, JSON.stringify(value)); }",
                        [storage_key, "pushinweight.home.preferences.v1:anonymous", legacy],
                    )
                    page.reload(wait_until="networkidle")
                    migrated = page.evaluate(
                        "() => ({keys: Object.keys(localStorage), preferences: window.pwFilter.getPreferences()})"
                    )
                    self.assertNotIn("pushinweight.home.preferences.v1:anonymous", migrated["keys"])
                    self.assertEqual(migrated["preferences"]["version"], 2)
                    self.assertEqual(migrated["preferences"]["timezone"], "local")
                    self.assertNotIn("filters", migrated["preferences"])

                    invalid = {
                        **preferences,
                        "locale": "not-a-locale",
                        "timezone": "mars",
                    }
                    page.evaluate(
                        "([key, value]) => localStorage.setItem(key, JSON.stringify(value))",
                        [storage_key, invalid],
                    )
                    page.reload(wait_until="networkidle")
                    fallback = page.evaluate(
                        "() => ({filters: window.pwFilter.get(), preferences: window.pwFilter.getPreferences(), locale: document.body.dataset.pwLocale, timezone: window.__pwTz.mode})"
                    )
                    self.assertEqual(fallback["filters"]["window"], 1)
                    self.assertIn("qwen", fallback["filters"]["brands"])
                    self.assertEqual(fallback["locale"], "zh_hans")
                    self.assertEqual(fallback["timezone"], "local")

                    page.evaluate(
                        "key => localStorage.setItem(key, '{malformed')", storage_key
                    )
                    page.reload(wait_until="networkidle")
                    self.assertEqual(page.evaluate("() => window.pwFilter.get().window"), 1)

                    stale = {**preferences, "version": 0}
                    page.evaluate(
                        "([key, value]) => localStorage.setItem(key, JSON.stringify(value))",
                        [storage_key, stale],
                    )
                    page.reload(wait_until="networkidle")
                    self.assertEqual(page.evaluate("() => window.pwFilter.get().window"), 1)

                    page.add_init_script(
                        "Storage.prototype.getItem = function () { throw new Error('storage unavailable'); }; "
                        "Storage.prototype.setItem = function () { throw new Error('storage unavailable'); };"
                    )
                    page.reload(wait_until="networkidle")
                    self.assertEqual(page.evaluate("() => window.pwFilter.get().window"), 1)
                    self.assertEqual(errors, [])
                finally:
                    context.close()
            finally:
                browser.close()

    def test_v24_pulse_chips_multiselect_the_live_chart_and_feed(self) -> None:
        """Pulse toggles send one shared brand union without replacing renderers."""

        def response_filters(response) -> dict[str, object]:
            query = parse_qs(urlparse(response.url).query)
            return json.loads(query["filters"][0])

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = browser.new_context(
                    viewport=VIEWPORTS["desktop"], timezone_id="Asia/Tokyo"
                )
                _freeze_clock(context)
                page = context.new_page()
                try:
                    page.goto(
                        f"{self.live_server_url}/?locale=en",
                        wait_until="networkidle",
                    )
                    page.wait_for_function(
                        "() => window.pwFilter && document.querySelectorAll('[data-pw-pulse-entry]').length >= 2"
                    )
                    nicknames = page.locator(
                        "[data-pw-pulse-entry]"
                    ).evaluate_all(
                        "buttons => buttons.slice(0, 2).map(button => button.dataset.pwPulseEntry)"
                    )
                    self.assertEqual(len(nicknames), 2)

                    def toggle(nickname: str) -> tuple[dict[str, object], dict[str, object]]:
                        with page.expect_response(
                            lambda response: "/feed/?" in response.url
                        ) as feed_info, page.expect_response(
                            lambda response: "/chart.html?" in response.url
                        ) as chart_info:
                            page.locator(
                                f'[data-pw-pulse-entry="{nickname}"]'
                            ).click()
                        self.assertEqual(feed_info.value.status, 200)
                        self.assertEqual(chart_info.value.status, 200)
                        return (
                            response_filters(feed_info.value),
                            response_filters(chart_info.value),
                        )

                    first_feed, first_chart = toggle(nicknames[0])
                    self.assertEqual(first_feed, first_chart)
                    self.assertEqual(first_feed["brands"], [nicknames[0]])

                    second_feed, second_chart = toggle(nicknames[1])
                    self.assertEqual(second_feed, second_chart)
                    self.assertEqual(
                        set(second_feed["brands"]), set(nicknames)
                    )
                    for nickname in nicknames:
                        self.assertEqual(
                            page.locator(
                                f'[data-pw-pulse-entry="{nickname}"]'
                            ).get_attribute("aria-pressed"),
                            "true",
                        )
                    selected_background = page.locator(
                        f'[data-pw-pulse-entry="{nicknames[0]}"]'
                    ).evaluate("element => getComputedStyle(element).backgroundColor")
                    active_window_background = page.locator(
                        "[data-pw-window-btn].is-active"
                    ).evaluate("element => getComputedStyle(element).backgroundColor")
                    self.assertEqual(selected_background, active_window_background)
                    selected_edge = page.locator(
                        f'[data-pw-pulse-entry="{nicknames[1]}"]'
                    ).evaluate(
                        """element => {
                          const probe = document.createElement('span');
                          probe.style.color = getComputedStyle(element).getPropertyValue('--chip-color');
                          document.body.appendChild(probe);
                          const expected = getComputedStyle(probe).color;
                          probe.remove();
                          return {
                            expected,
                            // General style: the brand color is the chip's leading dot; a
                            // selected chip takes the General blue outline.
                            actual: getComputedStyle(element, '::before').backgroundColor,
                            border: getComputedStyle(element).borderLeftColor,
                          };
                        }"""
                    )
                    self.assertEqual(selected_edge["actual"], selected_edge["expected"])
                    self.assertEqual(selected_edge["border"], "rgb(67, 120, 255)")

                    chart_runtime = page.evaluate(
                        """() => {
                          const canvas = document.querySelector('canvas.home-chart');
                          const chart = window.Chart && Chart.getChart(canvas);
                          return {
                            canvasCount: document.querySelectorAll('canvas.home-chart').length,
                            mockupSvgCount: document.querySelectorAll('svg.home-chart').length,
                            liveDatasetCount: chart ? chart.data.datasets.length : 0,
                            payloadSeriesCount: Object.keys(JSON.parse(canvas.dataset.home).series).length,
                            feedRegionCount: document.querySelectorAll('[data-pw-feed]').length,
                          };
                        }"""
                    )
                    self.assertEqual(chart_runtime["canvasCount"], 1)
                    self.assertEqual(chart_runtime["mockupSvgCount"], 0)
                    self.assertGreater(chart_runtime["liveDatasetCount"], 0)
                    self.assertEqual(chart_runtime["payloadSeriesCount"], 2)
                    self.assertEqual(chart_runtime["feedRegionCount"], 1)

                    remaining_feed, remaining_chart = toggle(nicknames[0])
                    self.assertEqual(remaining_feed, remaining_chart)
                    self.assertEqual(remaining_feed["brands"], [nicknames[1]])
                    all_feed, all_chart = toggle(nicknames[1])
                    self.assertEqual(all_feed, all_chart)
                    self.assertEqual(all_feed["brands"], "__all__")
                finally:
                    context.close()
            finally:
                browser.close()

    def test_v24_timezone_pill_keeps_both_clocks_and_geometry(self) -> None:
        """The split pill toggles selection while feed timestamps follow it."""
        _record_current_harvest()
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                for viewport_name, viewport in {
                    "desktop": VIEWPORTS["desktop"],
                    "mobile-320": {"width": 320, "height": 844},
                }.items():
                    with self.subTest(viewport=viewport_name):
                        context = browser.new_context(
                            viewport=viewport, timezone_id="Asia/Tokyo"
                        )
                        _freeze_clock(context)
                        page = context.new_page()
                        try:
                            page.goto(
                                f"{self.live_server_url}/?locale=en",
                                wait_until="networkidle",
                            )
                            page.wait_for_function("() => window.__pwTz")
                            pill = page.locator("[data-tz-widget]")
                            local_choice = pill.locator(
                                '[data-tz-choice="local"]'
                            )
                            ca_choice = pill.locator('[data-tz-choice="ca"]')
                            self.assertEqual(local_choice.count(), 1)
                            self.assertEqual(ca_choice.count(), 1)
                            # English clocks use the 12-hour lowercase form (owner item 19).
                            self.assertRegex(
                                pill.locator("[data-tz-local-time]").inner_text(),
                                r"^\d{1,2}:\d{2}[ap]m$",
                            )
                            self.assertRegex(
                                pill.locator("[data-tz-ca-time]").inner_text(),
                                r"^\d{1,2}:\d{2}[ap]m$",
                            )
                            self.assertTrue(local_choice.evaluate("element => element.classList.contains('is-selected')"))
                            self.assertFalse(ca_choice.evaluate("element => element.classList.contains('is-selected')"))
                            initial_pill = pill.bounding_box()
                            initial_controls = page.locator(
                                ".topbar-controls"
                            ).bounding_box()
                            initial_stamp = page.locator(
                                ".feed-row[data-created-at-iso] .ts-abs"
                            ).first.inner_text()
                            self.assertIn(" local)", initial_stamp)

                            pill.click()
                            page.wait_for_function(
                                "() => window.__pwTz?.mode === 'ca'"
                            )
                            self.assertFalse(local_choice.evaluate("element => element.classList.contains('is-selected')"))
                            self.assertTrue(ca_choice.evaluate("element => element.classList.contains('is-selected')"))
                            self.assertEqual(pill.bounding_box(), initial_pill)
                            self.assertEqual(
                                page.locator(".topbar-controls").bounding_box(),
                                initial_controls,
                            )
                            self.assertNotEqual(
                                page.locator(
                                    ".feed-row[data-created-at-iso] .ts-abs"
                                ).first.inner_text(),
                                initial_stamp,
                            )
                            with page.expect_response(lambda response: '/feed/?' in response.url and response.status == 200):
                                page.evaluate("""() => document.dispatchEvent(new CustomEvent('pw:filter-change',
                                  {detail: {filters: window.pwFilter.get()}}))""")
                            self.assertEqual(
                                page.locator(".feed-row[data-created-at-iso] .ts-abs .tz-ca-icon").first.count(),
                                1,
                            )
                            axis_colors = page.evaluate(
                                """() => {
                                  const chart = Chart.getChart(document.querySelector('canvas.home-chart'));
                                  return {
                                    local: chart.scales.x.options.ticks.color,
                                    comparison: chart.scales.xComparison.options.ticks.color,
                                  };
                                }"""
                            )
                            # General style: the active clock's row uses the axis text color
                            # and the other row dims it, with no amber accent.
                            self.assertEqual(
                                axis_colors["local"].replace(" ", ""),
                                "rgba(104,117,137,0.55)",
                            )
                            self.assertEqual(axis_colors["comparison"].lower(), "#687589")
                        finally:
                            context.close()
            finally:
                browser.close()

    def test_mobile_filter_bar_native_swipe_does_not_activate_a_pill(self) -> None:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                for width in (320, 390):
                    with self.subTest(width=width):
                        context = browser.new_context(
                            viewport={"width": width, "height": 844},
                            is_mobile=True, has_touch=True, timezone_id="Asia/Tokyo",
                        )
                        page = context.new_page()
                        try:
                            page.goto(f"{self.live_server_url}/?locale=en", wait_until="networkidle")
                            scroller = page.locator(".filter-bar-scroller")
                            pulse = page.locator(".pulse-bar")
                            self.assertGreater(scroller.evaluate("el => el.scrollWidth - el.clientWidth"), 0)
                            self.assertEqual(scroller.evaluate("el => getComputedStyle(el).touchAction"), "auto")
                            self.assertEqual(pulse.evaluate("el => getComputedStyle(el).overflowX"), "auto")
                            first = scroller.locator(".filter-pill").first
                            rect = first.bounding_box()
                            self.assertIsNotNone(rect)
                            x = rect["x"] + rect["width"] / 2
                            y = rect["y"] + rect["height"] / 2
                            session = context.new_cdp_session(page)
                            session.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": x, "y": y}]})
                            for distance in (25, 55, 90, 130, 170):
                                session.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [{"x": x - distance, "y": y}]})
                            session.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
                            page.wait_for_timeout(250)
                            self.assertGreater(scroller.evaluate("el => el.scrollLeft"), 0)
                            self.assertEqual(page.locator(".filter-pill.is-open").count(), 0)
                            first.tap()
                            self.assertEqual(first.get_attribute("aria-expanded"), "true")
                            dropdown = page.locator('.filter-dropdown:visible').first
                            box = dropdown.bounding_box()
                            self.assertIsNotNone(box)
                            self.assertGreaterEqual(box['x'], 0)
                            self.assertLessEqual(box['x'] + box['width'], width + 1)
                            first.press("Escape")

                            before_y = page.evaluate('window.scrollY')
                            rect = first.bounding_box()
                            x = rect['x'] + rect['width'] / 2
                            y = rect['y'] + rect['height'] / 2
                            session.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": x, "y": y}]})
                            for distance in (25, 65, 105, 145):
                                session.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [{"x": x, "y": y - distance}]})
                                page.wait_for_timeout(30)
                            session.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
                            page.wait_for_timeout(250)
                            self.assertGreater(page.evaluate('window.scrollY'), before_y)
                            self.assertEqual(page.locator('.filter-pill.is-open').count(), 0)

                            pulse.scroll_into_view_if_needed()
                            pulse_chip = pulse.locator('[data-pw-pulse-entry]').first
                            pulse_chip.tap()
                            self.assertEqual(pulse_chip.get_attribute('aria-pressed'), 'true')
                        finally:
                            context.close()
            finally:
                browser.close()

    def test_california_browser_compares_against_localized_beijing_time(self) -> None:
        """California-local browsers get the Beijing comparison contract."""
        _record_current_harvest()
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                for locale, expected_local, expected_title in (
                    ("en", "local", "Beijing"),
                    ("zh_hans", "本地", "北京"),
                ):
                    with self.subTest(locale=locale):
                        context = browser.new_context(
                            viewport=VIEWPORTS["desktop"],
                            timezone_id="America/Los_Angeles",
                        )
                        page = context.new_page()
                        try:
                            page.goto(
                                f"{self.live_server_url}/?locale={locale}",
                                wait_until="networkidle",
                            )
                            page.wait_for_function("() => window.__pwTz")
                            pill = page.locator("[data-tz-widget]")
                            icon = pill.locator("[data-tz-comparison-icon]")
                            self.assertEqual(
                                pill.get_attribute("data-tz-comparison"),
                                "beijing",
                            )
                            self.assertTrue(
                                icon.evaluate("element => element.classList.contains('tz-bj-icon')")
                            )
                            self.assertEqual(
                                icon.locator("use").get_attribute("href"),
                                "#icon-beijing",
                            )
                            self.assertEqual(icon.get_attribute("aria-label"), expected_title)
                            chart_state = page.evaluate(
                                """() => {
                                  const canvas = document.querySelector('canvas.home-chart');
                                  const chart = Chart.getChart(canvas);
                                  const payload = JSON.parse(canvas.dataset.home);
                                  const locale = document.body.dataset.pwLocale;
                                  // The Beijing row labels the same hour-stepped ticks as the local row.
                                  const expected = window.pwTime.oneDayTicks(payload.days, chart.scales.x.width)
                                    .map((tick) => window.pwTime.clockText(tick.instant, locale, 'Asia/Shanghai'));
                                  return {
                                    timezone: window.__pwTz.getComparison().timezone,
                                    localTitle: chart.scales.x.options.title.text,
                                    title: chart.scales.xComparison.options.title.text,
                                    labels: chart.scales.xComparison.ticks.map((tick) => String(tick.label)),
                                    expected,
                                  };
                                }"""
                            )
                            self.assertEqual(chart_state["timezone"], "Asia/Shanghai")
                            self.assertEqual(chart_state["localTitle"], expected_local)
                            self.assertEqual(chart_state["title"], expected_title)
                            self.assertGreaterEqual(len(chart_state["labels"]), 4)
                            self.assertEqual(chart_state["labels"], chart_state["expected"])
                            self.assertTrue(
                                all(
                                    re.fullmatch(
                                        r"\d{1,2}:\d{2}[ap]m" if locale == "en" else r"\d{2}:\d{2}", label
                                    )
                                    for label in chart_state["labels"]
                                ),
                                chart_state["labels"],
                            )
                        finally:
                            context.close()
            finally:
                browser.close()

    def test_internal_window_button_retains_legacy_post_and_reload(self) -> None:
        cookies = self._authenticated_cookies("en")
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = self._context_with_cookies(browser, cookies, VIEWPORTS["desktop"])
                page = context.new_page()
                try:
                    page.goto(f"{self.live_server_url}/internal/", wait_until="networkidle")
                    self.assertEqual(page.locator("#control-panel").count(), 1)
                    with page.expect_navigation(wait_until="networkidle"):
                        page.locator("[data-pw-window-btn='7']").click()
                    self.assertEqual(page.locator("body").get_attribute("data-pw-window"), "7")
                    self.assertEqual(page.locator("#control-panel").count(), 1)
                finally:
                    context.close()
            finally:
                browser.close()

    def test_fixture_root_route_matches_mockup_in_browser(self) -> None:
        spec = load_spec()
        artifacts = _artifact_dir()
        reports: list[dict[str, object]] = []
        # Django's synchronous test client cannot run inside Playwright's sync
        # bridge event loop, so mint anonymous locale/CSRF cookies first. The
        # helper proves the session has no authenticated user and /internal/
        # still redirects before this visual flow exercises the public root.
        cookies_by_locale = {locale: self._anonymous_cookies(locale) for locale in LOCALES}

        with serve_mockup_over_http() as mockup_url, sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                for viewport_name, viewport in VIEWPORTS.items():
                    for locale in LOCALES:
                        context = self._context_with_cookies(browser, cookies_by_locale[locale], viewport)
                        page = context.new_page()
                        reference = context.new_page()
                        console_errors: list[str] = []
                        page_errors: list[str] = []
                        local_asset_responses: dict[str, int] = {}
                        page.on(
                            "console",
                            lambda message: console_errors.append(message.text)
                            if message.type == "error"
                            else None,
                        )
                        page.on("pageerror", lambda error: page_errors.append(str(error)))
                        page.on(
                            "response",
                            lambda response: local_asset_responses.__setitem__(response.url, response.status)
                            if urlparse(response.url).path.startswith("/static/")
                            else None,
                        )
                        try:
                            page.goto(f"{self.live_server_url}/", wait_until="networkidle")
                            reference.goto(mockup_url, wait_until="networkidle")
                            reference.evaluate(
                                """({locale, chrome}) => {
                                  const dict = chrome[locale];
                                  const useZh = locale === 'zh_cn';
                                  document.body.setAttribute('data-pw-locale', locale);
                                  document.querySelectorAll('[data-i18n]').forEach((element) => {
                                    const value = dict[element.getAttribute('data-i18n')];
                                    if (value != null) element.textContent = value;
                                  });
                                  const localeNav = document.querySelector('.locale-toggle');
                                  if (localeNav) {
                                    localeNav.setAttribute('aria-label', dict.locale_aria);
                                    localeNav.querySelectorAll('[data-pw-locale-btn]').forEach((button) => {
                                      button.textContent = button.getAttribute(useZh ? 'data-label-zh' : 'data-label-en') || button.textContent;
                                    });
                                  }
                                  document.querySelectorAll('.window-toggle:not(.locale-toggle)').forEach((nav) => {
                                    nav.setAttribute('aria-label', dict.window_aria);
                                    nav.querySelectorAll('button').forEach((button) => {
                                      button.textContent = button.getAttribute(useZh ? 'data-label-zh' : 'data-label-en') || button.textContent;
                                    });
                                  });
                                  const timezone = document.querySelector('[data-tz-widget]');
                                  if (timezone) timezone.setAttribute('title', dict.tz_title);
                                }""",
                                {"locale": locale, "chrome": spec.chrome},
                            )
                            page.wait_for_function(
                                """() => window.__pwTz && document.querySelector('[data-tz-time]')?.textContent !== '00:00'"""
                            )

                            dom_counts = _assert_parser_regions(page, spec, locale=locale, viewport=viewport_name)
                            actual_styles = _computed_styles(page)
                            reference_styles = _computed_styles(reference)
                            self.assertEqual(
                                actual_styles["topbar"]["display"], reference_styles["topbar"]["display"],
                                f"v22 computed-style mismatch: region='topbar'; property='display'; locale={locale!r}; viewport={viewport_name!r}; oracle_source={str(spec.source)!r}",
                            )
                            self.assertEqual(
                                actual_styles["timezone"]["display"],
                                "grid",
                                f"V24 split-timezone layout missing: locale={locale!r}; viewport={viewport_name!r}",
                            )

                            actual_geometry = _relative_geometry(page, ".app-shell")
                            reference_geometry = _relative_geometry(reference, ".phone")
                            self.assertFalse(actual_geometry.get("__root_missing__"), "Django app-shell landmark missing")
                            self.assertFalse(reference_geometry.get("__root_missing__"), "Mockup phone landmark missing")
                            # These relationships survive changing fixture copy and catch
                            # shell layout regressions more reliably than absolute pixels.
                            # General style (docs/iterations/2026-10-28-183433-general-style-bridgewright-target.md):
                            # the masthead spans the page and the sections keep an equal inset on both sides.
                            self.assertAlmostEqual(actual_geometry["topbar"]["x"], 0, delta=0.02)
                            self.assertAlmostEqual(actual_geometry["topbar"]["width"], 1, delta=0.02)
                            self.assertAlmostEqual(
                                actual_geometry["filters"]["x"] * 2 + actual_geometry["filters"]["width"], 1, delta=0.02
                            )
                            # The General-style feed is a card grid below the chart at every width.
                            self.assertLess(actual_geometry["chart"]["y"], actual_geometry["feed"]["y"])

                            tz = page.locator("[data-tz-widget]")
                            feed_stamp = page.locator(".feed-row[data-created-at-iso] .ts-abs").first
                            feed_rows = page.locator(".feed-row")
                            self.assertEqual(
                                page.locator(".feed-row .processing-armillary").count(),
                                feed_rows.count(),
                            )
                            initial_feed_stamp = feed_stamp.text_content()
                            initial_time = tz.locator("[data-tz-time]").text_content()
                            self.assertRegex(
                                initial_time or "",
                                r"^\d{1,2}:\d{2}[ap]m$" if locale == "en" else r"^\d{2}:\d{2}$",
                            )
                            self.assertNotEqual(initial_time, "00:00", "timezone runtime left its authored placeholder unchanged")
                            tz.click()
                            page.wait_for_function("() => window.__pwTz?.mode === 'ca'")
                            self.assertEqual(tz.get_attribute("data-tz-active"), "ca")
                            self.assertTrue(tz.get_attribute("aria-label"))
                            self.assertEqual(
                                tz.locator("[data-tz-comparison-icon] use").get_attribute("href"),
                                "#icon-california",
                            )
                            self.assertNotEqual(feed_stamp.text_content(), initial_feed_stamp)

                            local_assets = page.evaluate(
                                """() => [...document.querySelectorAll('link[href], script[src]')]
                                  .map((node) => new URL(node.href || node.src, location.href).href)
                                  .filter((url) => new URL(url).origin === location.origin)"""
                            )
                            self.assertGreater(len(local_assets), 0, "anonymous root referenced zero local assets")
                            for asset_url in local_assets:
                                if asset_url not in local_asset_responses:
                                    explicit_status = page.evaluate(
                                        """async url => {
                                          const response = await fetch(url, {
                                            credentials: 'same-origin',
                                            redirect: 'error'
                                          });
                                          return response.status;
                                        }""",
                                        asset_url,
                                    )
                                    self.assertGreaterEqual(
                                        explicit_status,
                                        200,
                                        f"declared local asset fetch failed: url={asset_url}; status={explicit_status}",
                                    )
                                    self.assertLess(
                                        explicit_status,
                                        300,
                                        f"declared local asset fetch failed: url={asset_url}; status={explicit_status}",
                                    )
                                self.assertIn(asset_url, local_asset_responses, f"local asset emitted no response: {asset_url}")
                                self.assertLess(
                                    local_asset_responses[asset_url],
                                    400,
                                    f"local asset failed: url={asset_url}; status={local_asset_responses[asset_url]}",
                                )
                            self.assertEqual(page_errors, [], f"candidate page errors: {page_errors}")
                            self.assertEqual(console_errors, [], f"candidate console errors: {console_errors}")

                            actual_png = page.screenshot()
                            reference_png = reference.screenshot()
                            stem = f"{viewport_name}-{locale}"
                            (artifacts / f"{stem}-django.png").write_bytes(actual_png)
                            (artifacts / f"{stem}-mockup.png").write_bytes(reference_png)
                            pixels = _pixel_report(page, actual_png, reference_png)
                            report = {
                                "locale": locale,
                                "viewport": viewport_name,
                                "django_url": self.live_server_url,
                                "mockup_url": mockup_url,
                                "dom_counts": dom_counts,
                                "computed_styles": {"django": actual_styles, "mockup": reference_styles},
                                "geometry": {"django": actual_geometry, "mockup": reference_geometry},
                                "timezone": {"initial": initial_time, "after_toggle": tz.inner_text()},
                                "screenshot": pixels,
                            }
                            (artifacts / f"{stem}.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
                            reports.append(report)
                            self.assertEqual(
                                (pixels["width"], pixels["height"]),
                                (pixels["reference_width"], pixels["reference_height"]),
                                f"paired captures differ in size; report={artifacts / f'{stem}.json'}",
                            )
                        finally:
                            context.close()
            finally:
                browser.close()

        summary = artifacts / "summary.json"
        summary.write_text(json.dumps(reports, indent=2, ensure_ascii=False), encoding="utf-8")
        self.assertEqual(len(reports), len(VIEWPORTS) * len(LOCALES), f"missing browser reports; artifacts={artifacts}")


@override_settings(STORAGES=V22_BROWSER_TEST_STORAGES, SECURE_SSL_REDIRECT=False)
class HomeV22MetadataParityBrowserTests(StaticLiveServerTestCase):
    """Anonymous, real-ORM proof for metadata received after feed hydration."""

    def setUp(self) -> None:
        super().setUp()
        self.fixture = seed_v22_metadata_regression_orm()
        _clear_home_pulse_cache()

    def _anonymous_context(self, browser: object) -> BrowserContext:
        context = browser.new_context(viewport=VIEWPORTS["desktop"], timezone_id="Asia/Tokyo")
        _freeze_clock(context)
        return context

    def _feed_payload(self, **query: object) -> dict[str, object]:
        response = Client(HTTP_HOST="localhost").get(
            "/feed/?" + urlencode(query), secure=True
        )
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_localized_followers_match_initial_page_and_real_feed_refresh(self) -> None:
        from core.models import Account

        Account.objects.filter(author_id="v22-metadata-account-000").update(followers_count=29_799)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                for locale, expected in (("en", "29.8k"), ("zh_cn", "2.9万"), ("zh_hans", "2.9万"), ("ja", "2.9万")):
                    with self.subTest(locale=locale):
                        context = self._anonymous_context(browser)
                        try:
                            page = context.new_page()
                            errors = []
                            page.on("pageerror", lambda error, errors=errors: errors.append(str(error)))
                            page.goto(f"{self.live_server_url}/?locale={locale}", wait_until="networkidle")
                            count = page.locator(f"[data-tweet-id='{self.fixture['replacement_id']}'] .follower-count")
                            self.assertEqual(count.count(), 1)
                            self.assertTrue(count.is_visible())
                            self.assertEqual(count.inner_text(), expected)
                            count.evaluate("node => node.dataset.initialCount = 'true'")
                            with page.expect_response(lambda response: "/feed/?" in response.url and response.status == 200) as refreshed:
                                page.evaluate("() => window.pwFilter.set('window', 7)")
                            rows = refreshed.value.json()["rows"]
                            row = next(row for row in rows if row["tweet_id"] == self.fixture["replacement_id"])
                            self.assertEqual(row["engagement_pretty"]["followers"], expected)
                            self.assertEqual(row["account"]["followers_pretty"], expected)
                            page.wait_for_function("() => !document.querySelector('[data-initial-count]')")
                            self.assertEqual(count.inner_text(), expected)
                            self.assertEqual(errors, [])
                        finally:
                            context.close()
            finally:
                browser.close()

    def test_chart_initial_and_refresh_share_current_closed_boundary_tail(self) -> None:
        from django.utils import timezone

        from monitor.harvest_coverage import closed_five_minute_boundary
        from tests.test_chart_harvest_coverage import record_harvest

        searched_through = timezone.now() - timedelta(minutes=10)
        run = record_harvest(searched_through)
        stale_last = closed_five_minute_boundary(searched_through) - timedelta(minutes=5)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = self._anonymous_context(browser)
                try:
                    page = context.new_page()
                    errors = []
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    page.goto(f"{self.live_server_url}/?locale=en", wait_until="networkidle")
                    chart = page.locator("canvas.home-chart")
                    self.assertTrue(chart.is_visible())
                    initial = chart.evaluate("node => JSON.parse(node.dataset.home)")
                    last_start = (
                        closed_five_minute_boundary(timezone.now()) - timedelta(minutes=5)
                    )
                    self.assertEqual(initial["days"][-1], last_start.isoformat())
                    self.assertNotEqual(initial["days"][-1], stale_last.isoformat())
                    self.assertEqual(initial["harvest_coverage"]["run_id"], str(run.pk))
                    with page.expect_response(lambda response: "/chart.html?" in response.url and response.status == 200) as response:
                        page.evaluate("() => window.pwFilter.set('brands', ['moonshot_kimi'])")
                    refreshed = page.evaluate("html => JSON.parse(new DOMParser().parseFromString(html, 'text/html').querySelector('canvas[data-home]').dataset.home)", response.value.text())
                    self.assertEqual(refreshed["days"][-1], last_start.isoformat())
                    page.wait_for_function("() => Object.keys(JSON.parse(document.querySelector('canvas[data-home]').dataset.home).series).join(',') === 'moonshot_kimi'")
                    self.assertEqual(errors, [])
                finally:
                    context.close()
            finally:
                browser.close()

    def test_stepfun_is_single_nonempty_browser_identity(self) -> None:
        _record_current_harvest()
        from django.utils import timezone
        from core.models import SearchQuery

        step = Brand.objects.create(nickname="step", display_name="Step")
        legacy_query = SearchQuery.objects.create(query_id="step-browser-history", brand=step)
        brand = Brand.objects.create(
            nickname="stepfun", display_name="StepFun", display_name_en="StepFun"
        )
        post = Post.objects.create(
            tweet_id="stepfun-browser-row",
            text="StepFun browser evidence",
            text_en="StepFun browser evidence",
            lang_detected="en",
            # Before the latest closed five-minute harvest boundary.
            created_at=timezone.now() - timedelta(minutes=10),
        )
        PostBrand.objects.create(post=post, brand=brand)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = self._anonymous_context(browser)
                page = context.new_page()
                try:
                    page.goto(f"{self.live_server_url}/?locale=en", wait_until="networkidle")
                    self.assertEqual(page.locator('[data-pw-pulse-entry="stepfun"]').count(), 1)
                    self.assertEqual(page.locator('[data-pw-pulse-entry="step"]').count(), 0)
                    self.assertEqual(page.locator('input[data-pw-filter-group="brands"][value="stepfun"]').count(), 1)
                    self.assertEqual(page.locator('input[data-pw-filter-group="brands"][value="step"]').count(), 0)
                    self.assertEqual(page.locator('.feed-row[data-tweet-id="stepfun-browser-row"]').count(), 1)
                    initial = page.evaluate("JSON.parse(document.querySelector('canvas.home-chart').dataset.home)")
                    self.assertGreater(initial['totals']['stepfun'], 0)
                    with page.expect_response(lambda response: '/feed/?' in response.url and response.status == 200) as feed_info:
                        page.locator('[data-pw-pulse-entry="stepfun"]').click()
                    response = feed_info.value
                    self.assertEqual(json.loads(parse_qs(urlparse(response.url).query)['filters'][0])['brands'], ['stepfun'])
                    self.assertEqual(page.evaluate('window.pwFilter.get().brands'), ['stepfun'])
                    self.assertIn('stepfun-browser-row', [row['tweet_id'] for row in response.json()['rows']])
                    page.wait_for_function("JSON.parse(document.querySelector('canvas.home-chart').dataset.home).applied_filters.brands?.[0] === 'stepfun'")
                    chart = page.evaluate("JSON.parse(document.querySelector('canvas.home-chart').dataset.home)")
                    self.assertGreater(chart['totals']['stepfun'], 0)
                    self.assertEqual(page.locator('.feed-row[data-tweet-id="stepfun-browser-row"]').count(), 1)
                    stale = urlencode({'locale': 'en', 'filters': json.dumps({'brands': ['step', 'stepfun']})})
                    page.goto(f"{self.live_server_url}/?{stale}", wait_until="networkidle")
                    self.assertEqual(page.evaluate('window.pwFilter.get().brands'), ['stepfun'])
                    self.assertEqual(page.locator('input[data-pw-filter-group="brands"][value="step"]').count(), 0)
                finally:
                    context.close()
            finally:
                browser.close()
        self.assertTrue(Brand.objects.filter(nickname="step").exists())
        legacy_query.refresh_from_db()
        self.assertEqual(legacy_query.brand_id, "step")

    def test_activated_geopolitical_and_promotion_controls_round_trip_in_browser(self) -> None:
        from django.core.management import call_command
        from django.utils import timezone

        from core.classification_contract import CONTRACT_VERSION
        from core.models import (
            GeopoliticalModeKey,
            NationalStanceKey,
            PostBrandClassificationState,
            PostBrandGeopoliticalMode,
        )

        brand = Brand.objects.create(nickname="geo-browser", display_name="Geo Browser")
        post = Post.objects.create(
            tweet_id="geo-browser-row", text="Geopolitical evidence",
            text_en="Geopolitical evidence", lang_detected="en",
            created_at=timezone.now() - timedelta(minutes=3),
        )
        PostBrand.objects.create(post=post, brand=brand)
        GeopoliticalModeKey.objects.get_or_create(key="framework")
        NationalStanceKey.objects.get_or_create(key="pro")
        NationalStanceKey.objects.get_or_create(key="constructive_critical")
        PostBrandClassificationState.objects.create(
            post=post, brand=brand, contract_version=CONTRACT_VERSION,
            taxonomy_version="stage1-taxonomy-v4", prompt_version="browser-test",
            model="browser-test", source_language="en",
            input_context_fingerprint="g" * 64, outcome="classified",
            china_national_stance_id="pro",
            us_national_stance_id="constructive_critical",
        )
        PostBrandGeopoliticalMode.objects.create(
            post=post, brand=brand, geopolitical_mode_id="framework",
            taxonomy_version="stage1-taxonomy-v4", prompt_version="browser-test",
            model="browser-test", provider_role="primary",
        )
        call_command('seed_i18n_labels', verbosity=0)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = self._anonymous_context(browser)
                page = context.new_page()
                try:
                    page.goto(f"{self.live_server_url}/?locale=en", wait_until="networkidle")
                    geopolitical = page.locator('.filter-pill[data-group="geopolitical_modes"]')
                    promotions = page.locator('.filter-pill[data-group="untracked_brand_promotions"]')
                    self.assertEqual(geopolitical.count(), 1)
                    self.assertEqual(promotions.count(), 1)
                    self.assertEqual(page.locator('.filter-pill[data-group="nationalism"]').count(), 0)
                    glyph = page.locator('[data-tweet-id="geo-browser-row"] [data-sig-geopolitical] .signal-inspection-trigger').first
                    self.assertEqual(glyph.count(), 1)
                    glyph.hover()
                    evidence = page.locator('#pw-feed-inspection-popover .inspection-words').inner_text()
                    self.assertIn('Geopolitical mode', evidence)
                    self.assertIn('Framework', evidence)
                    self.assertIn('China:', evidence)
                    self.assertIn('U.S.:', evidence)
                    help_trigger = geopolitical.locator('.filter-help-trigger')
                    help_trigger.hover()
                    self.assertIn(
                        'China and U.S. national stances',
                        page.locator('#pw-feed-inspection-popover .inspection-words').inner_text(),
                    )
                    help_trigger.click()
                    self.assertEqual(geopolitical.get_attribute('aria-expanded'), 'false')
                    geopolitical.click()
                    self.assertEqual(geopolitical.get_attribute('aria-expanded'), 'true')
                    with page.expect_response(lambda response: '/feed/?' in response.url and response.status == 200):
                        page.locator('input[data-pw-filter-group="geopolitical_modes"][value="reporting"]').uncheck()
                    self.assertEqual(
                        page.evaluate('window.pwFilter.get().geopolitical_modes'),
                        ['framework', 'nationalism'],
                    )
                    geopolitical.click()
                    promotions.click()
                    with page.expect_response(lambda response: '/feed/?' in response.url and response.status == 200):
                        page.locator('input[data-pw-filter-group="untracked_brand_promotions"][value="general"]').check()
                    self.assertEqual(page.evaluate('window.pwFilter.get().untracked_brand_promotions'), ['general'])
                    self.assertEqual(page.evaluate('window.pwFilter.get().unsanctioned'), 'any')
                finally:
                    context.close()
            finally:
                browser.close()

    def test_old_taxonomy_url_hydrates_canonical_controls_and_visible_icons(
        self,
    ) -> None:
        from django.utils import timezone

        from core.classification_contract import CONTRACT_VERSION
        from core.models import (
            PostBrandClassificationState,
            PostBrandProductLabel,
            PostBrandSignal,
            PostTypeKey,
            ProductLabelKey,
            SentimentKey,
        )

        brand = Brand.objects.create(
            nickname="taxonomy-browser",
            display_name="Taxonomy Browser",
            display_name_en="Taxonomy Browser",
            display_name_zh_cn="分类浏览器",
        )
        tracking = patch(
            "monitor.views._tracked_home_brand_nicknames",
            return_value=_HOME_CHART_BRAND_PRIORITY + ("dots", brand.nickname),
        )
        tracking.start()
        self.addCleanup(tracking.stop)
        old_types = (
            "buzz_releases",
            "performance_comparisons",
            "feedback_questions",
            "event_announcement",
        )
        canonical_types = (
            "releases_updates",
            "results_analysis",
            "questions_requests",
            "events",
        )
        for key in old_types + canonical_types:
            PostTypeKey.objects.get_or_create(key=key)
        for key in ("product_request", "ideas_requests"):
            ProductLabelKey.objects.get_or_create(key=key)
        SentimentKey.objects.get_or_create(key="positive")
        post = Post.objects.create(
            tweet_id="taxonomy-browser-row",
            created_at=timezone.now() - timedelta(minutes=5),
            text="taxonomy source",
            text_en="taxonomy translation",
            text_zh_cn="分类翻译",
            commentary_en="taxonomy commentary",
            commentary_zh_cn="分类评论",
            lang_detected="en",
        )
        PostBrand.objects.create(post=post, brand=brand)
        PostBrandClassificationState.objects.create(
            post=post,
            brand=brand,
            contract_version=CONTRACT_VERSION,
            taxonomy_version="stage1-taxonomy-v1",
            prompt_version="stage1-prompt-v2",
            model="browser-test",
            source_language="en",
            input_context_fingerprint="b" * 64,
            outcome="classified",
            sentiment_id="positive",
        )
        PostBrandSignal.objects.bulk_create(
            [
                PostBrandSignal(
                    post=post,
                    brand=brand,
                    post_type_id=key,
                    sentiment_id="positive",
                )
                for key in old_types + canonical_types
            ]
        )
        PostBrandProductLabel.objects.bulk_create(
            [
                PostBrandProductLabel(
                    post=post,
                    brand=brand,
                    product_label_id=key,
                )
                for key in ("product_request", "ideas_requests")
            ]
        )
        old_filters = {
            "post_types": ["buzz_releases"],
            "product_labels": ["product_request"],
            "unsanctioned": "any",
            "window": 1,
        }
        canonical_filters = {
            "post_types": ["releases_updates"],
            "product_labels": ["ideas_requests"],
            "unsanctioned": "any",
            "window": 1,
        }

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                for locale, labels in (
                    ("en", ("Releases & Updates", "Ideas & requests")),
                    ("zh_cn", ("发布与更新", "想法与请求")),
                ):
                    with self.subTest(locale=locale):
                        context = self._anonymous_context(browser)
                        page = context.new_page()
                        page_errors: list[str] = []
                        page.on(
                            "pageerror",
                            lambda error, errors=page_errors: errors.append(str(error)),
                        )
                        try:
                            response = page.goto(
                                f"{self.live_server_url}/?"
                                + urlencode(
                                    {
                                        "locale": locale,
                                        "filters": json.dumps(old_filters),
                                    }
                                ),
                                wait_until="networkidle",
                            )
                            self.assertIsNotNone(response)
                            self.assertEqual(response.status, 200)
                            row = page.locator(
                                '[data-pw-feed-row][data-tweet-id="taxonomy-browser-row"]'
                            )
                            self.assertTrue(row.is_visible())
                            self.assertEqual(
                                page.evaluate("window.pwFilter.get().post_types"),
                                ["releases_updates"],
                            )
                            self.assertEqual(
                                page.evaluate("window.pwFilter.get().product_labels"),
                                ["ideas_requests"],
                            )
                            canonical_type = page.locator(
                                '[data-pw-filter-group="post_types"]'
                                '[value="releases_updates"]'
                            )
                            canonical_product = page.locator(
                                '[data-pw-filter-group="product_labels"]'
                                '[value="ideas_requests"]'
                            )
                            self.assertTrue(canonical_type.is_checked())
                            self.assertTrue(canonical_product.is_checked())
                            self.assertEqual(
                                page.locator(
                                    '[data-pw-filter-group="post_types"]'
                                    '[value="buzz_releases"]'
                                ).count(),
                                0,
                            )
                            self.assertEqual(
                                canonical_type.locator(
                                    "xpath=following-sibling::*[2]"
                                ).inner_text(),
                                labels[0],
                            )
                            self.assertEqual(
                                canonical_product.locator(
                                    "xpath=following-sibling::*[2]"
                                ).inner_text(),
                                labels[1],
                            )
                            self.assertEqual(
                                row.get_attribute("data-post-types"),
                                ",".join(canonical_types),
                            )
                            self.assertEqual(
                                row.get_attribute("data-product-labels"),
                                "ideas_requests",
                            )
                            type_icons = row.locator("[data-sig-post-type] svg")
                            product_icons = row.locator("[data-sig-product] svg")
                            self.assertEqual(
                                type_icons.locator("use").evaluate_all(
                                    "nodes => nodes.map(node => node.getAttribute('href'))"
                                ),
                                [
                                    "#icon-announce",
                                    "#icon-compare",
                                    "#icon-question",
                                    "#icon-event",
                                ],
                            )
                            self.assertEqual(
                                product_icons.locator("use").evaluate_all(
                                    "nodes => nodes.map(node => node.getAttribute('href'))"
                                ),
                                ["#idea-a"],
                            )
                            for icon in (type_icons, product_icons):
                                for index in range(icon.count()):
                                    box = icon.nth(index).bounding_box()
                                    self.assertIsNotNone(box)
                                    self.assertGreater(box["width"], 0)
                                    self.assertGreater(box["height"], 0)
                            payloads = page.evaluate(
                                """async ({oldFilters, canonicalFilters, locale}) => {
                                  async function get(path, filters) {
                                    const query = new URLSearchParams({
                                      locale,
                                      window: '1',
                                      filters: JSON.stringify(filters),
                                    });
                                    const response = await fetch(path + '?' + query);
                                    if (!response.ok) throw new Error(path + ' ' + response.status);
                                    return response.json();
                                  }
                                  return {
                                    oldFeed: await get('/feed/', oldFilters),
                                    newFeed: await get('/feed/', canonicalFilters),
                                    oldChart: await get('/chart/', oldFilters),
                                    newChart: await get('/chart/', canonicalFilters),
                                  };
                                }""",
                                {
                                    "oldFilters": old_filters,
                                    "canonicalFilters": canonical_filters,
                                    "locale": locale,
                                },
                            )
                            self.assertEqual(
                                payloads["oldFeed"]["applied_filters"],
                                canonical_filters,
                            )
                            self.assertEqual(
                                payloads["oldChart"]["applied_filters"],
                                canonical_filters,
                            )
                            self.assertEqual(
                                payloads["oldFeed"]["rows"],
                                payloads["newFeed"]["rows"],
                            )
                            self.assertEqual(
                                payloads["oldChart"]["totals"],
                                payloads["newChart"]["totals"],
                            )
                            self.assertEqual(page_errors, [])
                        finally:
                            context.close()
            finally:
                browser.close()

    def test_multibrand_product_filter_and_brand_page_keep_brand_provenance(self) -> None:
        filters = {"product_labels": ["bug"], "unsanctioned": "any"}
        kimi = self._feed_payload(
            brand="moonshot_kimi", filters=json.dumps(filters), locale="en"
        )
        deepseek = self._feed_payload(
            brand="deepseek", filters=json.dumps(filters), locale="en"
        )

        self.assertNotIn(
            "v22-metadata-replacement",
            [row["tweet_id"] for row in kimi["rows"]],
        )
        self.assertIn(
            "v22-metadata-replacement",
            [row["tweet_id"] for row in deepseek["rows"]],
        )

        chart = _build_brand_chart_payload(
            "deepseek", 1, {"unsanctioned": "any"}, locale="en"
        )
        self.assertEqual(
            set(chart["tab_datasets"]),
            {
                "post_type",
                "product_labels",
                "account_roles",
                "us_nationalism",
                "cn_nationalism",
                "unsanctioned",
            },
        )
        self.assertEqual(sum(chart["tab_datasets"]["product_labels"]["bug"]), 1)
        self.assertEqual(
            sum(chart["tab_datasets"]["post_type"]["hands_on_usage"]), 2
        )

        from django.contrib.auth import get_user_model

        user = get_user_model().objects.create_user(
            username="stage1-brand-page", password="stage1-test-only"
        )
        client = Client(HTTP_HOST="localhost")
        client.force_login(user)
        response = client.get("/brands/moonshot_kimi/?locale=zh_hans")
        self.assertEqual(response.status_code, 200)
        body = response.content.decode("utf-8")
        self.assertIn('data-pw-brand="moonshot_kimi"', body)
        self.assertIn("产品信号", body)
        self.assertNotIn('data-pw-tab="discourse"', body)

    def test_classification_states_render_without_fabricated_taxonomy(self) -> None:
        expected = {
            "v22-metadata-003": (
                "context_missing",
                "",
                "",
            ),
            "v22-metadata-004": (
                "pending",
                "",
                "",
            ),
            "v22-metadata-005": (
                "failed",
                "Failed",
                "分类失败",
            ),
            "v22-metadata-006": (
                "historical_untyped",
                "Historical",
                "历史记录",
            ),
        }
        expected_v4_metadata_status = {
            "v22-metadata-003": "available",
            "v22-metadata-004": "unavailable",
            "v22-metadata-005": "unavailable",
            "v22-metadata-006": "unavailable",
        }
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                for locale, label_index in (("en", 1), ("zh_hans", 2)):
                    with self.subTest(locale=locale):
                        context = self._anonymous_context(browser)
                        page = context.new_page()
                        try:
                            page.goto(
                                f"{self.live_server_url}/?locale={locale}",
                                wait_until="networkidle",
                            )
                            feed_payload = page.evaluate(
                                """async locale => {
                                  const response = await fetch(
                                    '/feed/?limit=50&locale=' + encodeURIComponent(locale)
                                  );
                                  if (!response.ok) throw new Error('feed ' + response.status);
                                  return response.json();
                                }""",
                                locale,
                            )
                            feed_rows = {
                                row["tweet_id"]: row
                                for row in feed_payload["rows"]
                            }
                            for tweet_id, (status, *labels) in expected.items():
                                row = page.locator(
                                    f'[data-pw-feed-row][data-tweet-id="{tweet_id}"]'
                                )
                                self.assertEqual(row.count(), 1)
                                self.assertEqual(
                                    row.get_attribute("data-post-types"), ""
                                )
                                self.assertEqual(
                                    row.get_attribute("data-product-labels"), ""
                                )
                                state = row.locator(
                                    f".classification-state-{status}"
                                )
                                if status in {"pending", "context_missing"}:
                                    self.assertEqual(state.count(), 0)
                                else:
                                    self.assertTrue(state.is_visible())
                                    self.assertEqual(state.inner_text(), labels[label_index - 1])
                                api_row = feed_rows[tweet_id]
                                self.assertEqual(api_row["post_type_keys"], [])
                                self.assertEqual(api_row["product_label_keys"], [])
                                self.assertEqual(
                                    api_row["classification_statuses"], [status]
                                )
                                self.assertEqual(
                                    api_row["classification_status_labels"],
                                    [labels[label_index - 1]],
                                )
                                self.assertEqual(api_row["audience_topic_keys"], [])
                                self.assertEqual(api_row["geopolitical_mode_keys"], [])
                                self.assertEqual(
                                    api_row["untracked_brand_promotions"], []
                                )
                                self.assertEqual(
                                    api_row["audience_topics_status"],
                                    expected_v4_metadata_status[tweet_id],
                                )
                                self.assertEqual(
                                    api_row["geopolitical_modes_status"],
                                    expected_v4_metadata_status[tweet_id],
                                )
                                self.assertEqual(
                                    api_row["china_national_stance_status"],
                                    expected_v4_metadata_status[tweet_id],
                                )
                                self.assertEqual(
                                    api_row["us_national_stance_status"],
                                    expected_v4_metadata_status[tweet_id],
                                )

                            classified_other = page.locator(
                                '[data-pw-feed-row][data-tweet-id="v22-metadata-007"]'
                            )
                            self.assertEqual(
                                classified_other.get_attribute("data-post-types"),
                                "other",
                            )
                            self.assertEqual(
                                classified_other.get_attribute(
                                    "data-classification-statuses"
                                ),
                                "",
                            )
                            self.assertEqual(
                                classified_other.locator(
                                    "[data-sig-classification-status] > *"
                                ).count(),
                                0,
                            )
                            self.assertEqual(
                                feed_rows["v22-metadata-007"]["post_type_keys"],
                                ["other"],
                            )
                            self.assertEqual(
                                feed_rows["v22-metadata-007"][
                                    "classification_statuses"
                                ],
                                [],
                            )
                            regular = page.locator(
                                '[data-pw-feed-row][data-tweet-id="v22-metadata-008"]'
                            )
                            for row in (regular, classified_other):
                                self.assertEqual(
                                    row.locator("[data-sig-product]").evaluate(
                                        "element => getComputedStyle(element).display"
                                    ),
                                    "none",
                                )
                                self.assertEqual(
                                    row.locator(
                                        "[data-sig-classification-status]"
                                    ).evaluate(
                                        "element => getComputedStyle(element).display"
                                    ),
                                    "none",
                                )
                            height_metrics = page.evaluate(
                                """() => {
                                  const measure = tweetId => {
                                    const row = document.querySelector(
                                      `[data-pw-feed-row][data-tweet-id="${tweetId}"]`
                                    );
                                    const additions = [
                                      row.querySelector('[data-sig-product]'),
                                      row.querySelector('[data-sig-classification-status]')
                                    ];
                                    const actual = row.getBoundingClientRect().height;
                                    const prior = additions.map(node => node.style.display);
                                    additions.forEach(node => { node.style.display = 'none'; });
                                    const withoutStage1Families =
                                      row.getBoundingClientRect().height;
                                    additions.forEach((node, index) => {
                                      node.style.display = prior[index];
                                    });
                                    return {
                                      actual,
                                      withoutStage1Families,
                                      delta: actual - withoutStage1Families
                                    };
                                  };
                                  return {
                                    regular: measure('v22-metadata-008'),
                                    status: measure('v22-metadata-003'),
                                    product: measure('v22-metadata-replacement')
                                  };
                                }"""
                            )
                            # The General card grid is narrower than the old single-column
                            # list, so a regular card is taller; Stage 1 rows still add none.
                            self.assertLessEqual(
                                height_metrics["regular"]["actual"], 200
                            )
                            self.assertEqual(
                                height_metrics["regular"]["delta"], 0
                            )
                            self.assertEqual(height_metrics["status"]["delta"], 0)
                            for family in ("product",):
                                self.assertGreater(
                                    height_metrics[family]["delta"], 0
                                )
                                self.assertLessEqual(
                                    height_metrics[family]["delta"], 23
                                )
                            context_missing = page.locator(
                                '[data-pw-feed-row][data-tweet-id="v22-metadata-003"]'
                            )
                            self.assertEqual(
                                context_missing.locator(
                                    "[data-sig-product]"
                                ).evaluate(
                                    "element => getComputedStyle(element).display"
                                ),
                                "none",
                            )
                            self.assertLessEqual(
                                context_missing.bounding_box()["height"],
                                height_metrics["status"]["withoutStage1Families"]
                                + 23,
                            )
                            if locale == "zh_hans":
                                self.assertEqual(
                                    page.locator(
                                        '[data-tweet-id="v22-metadata-004"] '
                                        '.enrichment-status-pending[data-process="pending"]'
                                    ).get_attribute("data-pw-inspection"),
                                    "分析和评论待处理（预计1-15分钟）",
                                )
                                self.assertEqual(
                                    page.locator(
                                        '[data-tweet-id="v22-metadata-005"] '
                                        '.enrichment-status-failed[data-process="classification"]'
                                    ).get_attribute("data-pw-inspection"),
                                    "分类失败。不会再重试。",
                                )
                        finally:
                            context.close()
            finally:
                browser.close()

    def _seed_account_geography_fixture(self) -> None:
        from tests.geolocation_factory import feed_places

        self.geolocation_fixture = feed_places()

    def _assert_row_contract(self, row: dict[str, object], *, tweet_id: str, tint: str) -> None:
        self.assertEqual(row["tweet_id"], tweet_id)
        self.assertEqual(row["tint_class"], tint)
        for key in (
            "text",
            "text_original",
            "text_translated",
            "text_en",
            "text_zh_cn",
            "commentary_en",
            "commentary_zh_cn",
            "account",
            "engagement_pretty",
            "follower_bin",
            "followers_count",
            "followers_label",
            "meta_text",
            "ts_abs_text",
            "classifications",
            "language_display",
            "signal_inspections",
            "sentiment_keys",
            "post_type_keys",
            "product_label_keys",
            "nat_cn",
            "nat_us",
            "unsanctioned",
        ):
            self.assertIn(key, row)
        self.assertEqual(row["account"]["handle"], "v22metadata000")
        self.assertEqual(row["account"]["display_name"], "V22 Metadata Account 000")
        self.assertEqual(row["account"]["role"], "official")
        self.assertEqual(row["account"]["role_label"], "官方")
        self.assertEqual(row["sentiment_keys"], ["positive", "mixed"])
        self.assertEqual(row["post_type_keys"], ["releases_updates", "hands_on_usage"])
        self.assertEqual(row["product_label_keys"], ["bug"])
        self.assertEqual(row["nat_cn"], "")
        self.assertEqual(row["nat_us"], "")
        self.assertNotIn("discourse", str(row["classifications"]))
        self.assertTrue(row["engagement_pretty"]["followers"])

    def test_hover_freeze_feed_range_is_half_open_and_keeps_only_brand_filter(
        self,
    ) -> None:
        from django.utils import timezone

        now = timezone.now()
        start = now - timedelta(hours=2)
        end = start + timedelta(minutes=5)
        start_id = "v22-metadata-001"  # flagged; unsanctioned=off must be ignored.
        inside_id = self.fixture["replacement_id"]
        end_id = self.fixture["brand_scope_id"]
        before_id = "v22-metadata-003"
        Post.objects.filter(tweet_id=start_id).update(created_at=start)
        Post.objects.filter(tweet_id=inside_id).update(
            created_at=start + timedelta(minutes=2)
        )
        Post.objects.filter(tweet_id=end_id).update(created_at=end)
        Post.objects.filter(tweet_id=before_id).update(
            created_at=start - timedelta(microseconds=1)
        )
        PostBrand.objects.get_or_create(post_id=start_id, brand_id="qwen")

        conflicting_filters = {
            "brands": "__all__",
            "sentiment": [],
            "post_types": [],
            "role": ["staff"],
            "lang": ["ja"],
            "discourse": ["sarcasm"],
            "cn_nationalism": ["anti"],
            "us_nationalism": ["anti"],
            "unsanctioned": "off",
            "window": 1,
        }
        all_payload = self._feed_payload(
            limit=50,
            window=1,
            freeze_start=start.isoformat(),
            freeze_end=end.isoformat(),
            filters=json.dumps(conflicting_filters),
        )
        self.assertEqual(
            [row["tweet_id"] for row in all_payload["rows"]],
            [inside_id, start_id],
        )
        self.assertEqual(
            all_payload["applied_filters"],
            {"brands": "__all__", "unsanctioned": "any", "window": 1},
        )

        qwen_payload = self._feed_payload(
            limit=50,
            window=1,
            freeze_start=start.isoformat(),
            freeze_end=end.isoformat(),
            filters=json.dumps({**conflicting_filters, "brands": ["qwen"]}),
        )
        self.assertEqual(
            [row["tweet_id"] for row in qwen_payload["rows"]],
            [start_id],
        )
        self.assertFalse(qwen_payload["has_more"])
        self.assertIsNone(qwen_payload["next_cursor"])

    def test_hover_freeze_feed_range_rejects_invalid_or_out_of_horizon_values(
        self,
    ) -> None:
        from django.utils import timezone

        now = timezone.now()
        valid_start = now - timedelta(hours=2)
        valid_end = valid_start + timedelta(minutes=5)
        cases = {
            "missing_end": {
                "window": 1,
                "freeze_start": valid_start.isoformat(),
            },
            "malformed": {
                "window": 1,
                "freeze_start": "not-a-date",
                "freeze_end": valid_end.isoformat(),
            },
            "naive": {
                "window": 1,
                "freeze_start": valid_start.replace(tzinfo=None).isoformat(),
                "freeze_end": valid_end.replace(tzinfo=None).isoformat(),
            },
            "reversed": {
                "window": 1,
                "freeze_start": valid_end.isoformat(),
                "freeze_end": valid_start.isoformat(),
            },
            "too_long": {
                "window": 1,
                "freeze_start": valid_start.isoformat(),
                "freeze_end": (valid_start + timedelta(minutes=6)).isoformat(),
            },
            "wrong_window": {
                "window": 7,
                "freeze_start": valid_start.isoformat(),
                "freeze_end": valid_end.isoformat(),
            },
            "too_old": {
                "window": 1,
                "freeze_start": (now - timedelta(days=2)).isoformat(),
                "freeze_end": (now - timedelta(days=2) + timedelta(minutes=5)).isoformat(),
            },
            "future": {
                "window": 1,
                "freeze_start": (now + timedelta(hours=1)).isoformat(),
                "freeze_end": (now + timedelta(hours=1, minutes=5)).isoformat(),
            },
        }
        client = Client(HTTP_HOST="localhost")
        for name, params in cases.items():
            with self.subTest(case=name):
                response = client.get("/feed/?" + urlencode(params))
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json(), {"error": "invalid hover-freeze range"})

    def test_hover_freeze_click_persists_then_restores_the_mobile_home(self) -> None:
        from tests.test_chart_harvest_coverage import record_harvest

        now = datetime.now(UTC)
        record_harvest(now, finished_at=now, staggered=False)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            context = browser.new_context(
                viewport=VIEWPORTS["mobile"],
                timezone_id="Asia/Tokyo",
            )
            _freeze_clock(context)
            page_errors: list[str] = []
            console_errors: list[str] = []
            page = context.new_page()
            page.on("pageerror", lambda error: page_errors.append(str(error)))
            page.on(
                "console",
                lambda message: console_errors.append(message.text)
                if message.type == "error" and "favicon.ico" not in message.text
                else None,
            )
            try:
                page.goto(f"{self.live_server_url}/?locale=en", wait_until="networkidle")
                page.wait_for_function(
                    """() => {
                      const canvas = document.querySelector('canvas.home-chart');
                      return Boolean(window.Chart && canvas && Chart.getChart(canvas));
                    }"""
                )
                initial_locale = page.locator(
                    "[data-pw-locale-btn].is-active"
                ).get_attribute("data-pw-locale-btn")
                self.assertEqual(initial_locale, "en")
                self.assertEqual(
                    page.locator("[data-pw-feed-title]").text_content(),
                    "Latest in window",
                )
                initial_brands = page.evaluate("window.pwFilter.get().brands")

                # Mutate stored non-brand filters without redrawing the chart.
                # The frozen feed request must discard every one of them.
                page.evaluate(
                    """() => {
                      window.pwFilter.state.sentiment = ['negative'];
                      window.pwFilter.state.lang = ['ja'];
                      window.pwFilter.state.role = ['staff'];
                      window.pwFilter.state.unsanctioned = 'off';
                    }"""
                )
                point = page.evaluate(
                    """() => {
                      const canvas = document.querySelector('canvas.home-chart');
                      const chart = Chart.getChart(canvas);
                      for (let datasetIndex = 0; datasetIndex < chart.data.datasets.length; datasetIndex += 1) {
                        const dataset = chart.data.datasets[datasetIndex];
                        if (!dataset._isTotalLine) continue;
                        for (let index = dataset.data.length - 1; index >= 0; index -= 1) {
                          if (!Number.isFinite(Number(dataset.data[index]))) continue;
                          const element = chart.getDatasetMeta(datasetIndex).data[index];
                          const center = element.getCenterPoint();
                          const rect = canvas.getBoundingClientRect();
                          return {
                            x: rect.left + center.x,
                            y: rect.top + center.y,
                            index,
                          };
                        }
                      }
                      return null;
                    }"""
                )
                self.assertIsNotNone(point, "one-day chart has no tappable production point")

                with page.expect_response(
                    lambda response: response.request.resource_type == "fetch"
                    and "/feed/?" in response.url
                    and "freeze_start=" in response.url
                ) as frozen_response_info:
                    page.mouse.click(point["x"], point["y"])
                frozen_response = frozen_response_info.value
                self.assertEqual(frozen_response.status, 200)
                frozen_payload = frozen_response.json()
                frozen_query = parse_qs(urlparse(frozen_response.url).query)
                frozen_filters = json.loads(frozen_query["filters"][0])
                self.assertEqual(
                    frozen_filters,
                    {"brands": initial_brands, "window": 1},
                )
                self.assertEqual(
                    datetime.fromisoformat(frozen_query["freeze_end"][0])
                    - datetime.fromisoformat(frozen_query["freeze_start"][0]),
                    timedelta(minutes=5),
                )
                expected_ids = [row["tweet_id"] for row in frozen_payload["rows"]]
                self.assertGreater(len(expected_ids), 0)
                page.wait_for_function(
                    "expected => [...document.querySelectorAll('.feed-row[data-tweet-id]')].map(row => row.dataset.tweetId).join('|') === expected.join('|')",
                    arg=expected_ids,
                )

                self.assertEqual(
                    page.locator("[data-pw-locale-btn].is-active").count(),
                    0,
                )
                self.assertTrue(
                    page.locator("[data-pw-locale-btn]").evaluate_all(
                        "buttons => buttons.every(button => button.getAttribute('aria-pressed') === 'false')"
                    )
                )
                frozen_title = page.locator("[data-pw-feed-title]").text_content() or ""
                self.assertIn("Local:", frozen_title)
                self.assertIn("Beijing:", frozen_title)
                self.assertNotIn("T", frozen_title)
                self.assertEqual(
                    page.locator("body").get_attribute("data-pw-hover-freeze"),
                    "true",
                )
                self.assertTrue(
                    page.evaluate(
                        """index => {
                          const chart = Chart.getChart(document.querySelector('canvas.home-chart'));
                          return chart.getActiveElements().some(item => item.index === index)
                            && chart.tooltip.getActiveElements().some(item => item.index === index)
                            && chart.options.plugins.tooltip.enabled === false
                            && chart.tooltip.title.some(line => line.startsWith('Local: '))
                            && chart.tooltip.title.some(line => line.startsWith('Beijing: '));
                        }""",
                        point["index"],
                    )
                )
                # Owner items 10 and 19: no tooltip is drawn; the feed title carries the
                # slot on the English 12-hour clock.
                self.assertRegex(frozen_title, r"Local: .+ \d{1,2}:\d{2}[ap]m")
                point_anchor = page.evaluate(
                    """() => {
                      const chart = Chart.getChart(document.querySelector('canvas.home-chart'));
                      const active = chart.tooltip.getActiveElements();
                      const elements = active.map(item => ({
                        element: chart.getDatasetMeta(item.datasetIndex).data[item.index]
                      }));
                      const positioner = Chart.Tooltip.positioners.pwCursorClear;
                      return [
                        positioner.call(chart.tooltip, elements, {x: 0, y: 0}),
                        positioner.call(chart.tooltip, elements, {x: 999, y: 999})
                      ];
                    }"""
                )
                self.assertEqual(point_anchor[0], point_anchor[1])

                page.mouse.move(8, 8)
                page.wait_for_timeout(50)
                self.assertTrue(
                    page.evaluate(
                        """index => {
                          const chart = Chart.getChart(document.querySelector('canvas.home-chart'));
                          return chart.getActiveElements().some(item => item.index === index)
                            && chart.tooltip.getActiveElements().some(item => item.index === index);
                        }""",
                        point["index"],
                    ),
                    "moving away cleared the persistent frozen tooltip",
                )

                # Re-tapping the same point is intentionally idempotent.
                page.mouse.click(point["x"], point["y"])
                self.assertEqual(
                    page.locator("body").get_attribute("data-pw-hover-freeze"),
                    "true",
                )

                with page.expect_response(
                    lambda response: response.request.resource_type == "fetch"
                    and "/feed/?" in response.url
                    and "freeze_start=" not in response.url
                ) as restored_response_info:
                    page.locator(".app-name").click()
                self.assertEqual(restored_response_info.value.status, 200)
                page.wait_for_function(
                    "() => !document.body.hasAttribute('data-pw-hover-freeze')"
                )
                self.assertEqual(
                    page.locator("[data-pw-locale-btn].is-active").get_attribute(
                        "data-pw-locale-btn"
                    ),
                    initial_locale,
                )
                self.assertEqual(
                    page.locator("[data-pw-feed-title]").text_content(),
                    "Latest in window",
                )
                self.assertEqual(page_errors, [])
                self.assertEqual(console_errors, [])
                self.assertFalse(
                    page.evaluate("() => document.documentElement.scrollWidth > innerWidth")
                )
            finally:
                context.close()
                browser.close()

    def test_hover_freeze_zh_cn_datetime_and_restore_at_320px(self) -> None:
        from tests.test_chart_harvest_coverage import record_harvest

        now = datetime.now(UTC)
        record_harvest(now, finished_at=now, staggered=False)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            context = browser.new_context(
                viewport={"width": 320, "height": 700},
                timezone_id="Asia/Tokyo",
            )
            _freeze_clock(context)
            page_errors: list[str] = []
            console_errors: list[str] = []
            page = context.new_page()
            page.on("pageerror", lambda error: page_errors.append(str(error)))
            page.on(
                "console",
                lambda message: console_errors.append(message.text)
                if message.type == "error" and "favicon.ico" not in message.text
                else None,
            )
            try:
                page.goto(
                    f"{self.live_server_url}/?locale=zh_cn",
                    wait_until="networkidle",
                )
                page.wait_for_function(
                    """() => {
                      const canvas = document.querySelector('canvas.home-chart');
                      return Boolean(window.Chart && canvas && Chart.getChart(canvas));
                    }"""
                )
                point = page.evaluate(
                    """() => {
                      const canvas = document.querySelector('canvas.home-chart');
                      const chart = Chart.getChart(canvas);
                      for (let datasetIndex = 0; datasetIndex < chart.data.datasets.length; datasetIndex += 1) {
                        const dataset = chart.data.datasets[datasetIndex];
                        if (!dataset._isTotalLine) continue;
                        for (let index = dataset.data.length - 1; index >= 0; index -= 1) {
                          if (!Number.isFinite(Number(dataset.data[index]))) continue;
                          const center = chart.getDatasetMeta(datasetIndex).data[index].getCenterPoint();
                          const rect = canvas.getBoundingClientRect();
                          return {x: rect.left + center.x, y: rect.top + center.y, index};
                        }
                      }
                      return null;
                    }"""
                )
                self.assertIsNotNone(point)
                with page.expect_response(
                    lambda response: response.request.resource_type == "fetch"
                    and "/feed/?" in response.url
                    and "freeze_start=" in response.url
                ):
                    page.mouse.click(point["x"], point["y"])

                self.assertEqual(
                    page.locator("[data-pw-locale-btn].is-active").count(),
                    0,
                )
                frozen_title = page.locator("[data-pw-feed-title]").text_content() or ""
                self.assertIn("本地 ", frozen_title)
                self.assertIn("北京 ", frozen_title)
                tooltip_state = page.evaluate(
                        """() => {
                          const chart = Chart.getChart(document.querySelector('canvas.home-chart'));
                          return {
                            active: chart.getActiveElements().map(item => item.index),
                            tooltipActive: chart.tooltip.getActiveElements().map(item => item.index),
                            title: chart.tooltip.title,
                            enabled: chart.options.plugins.tooltip.enabled,
                          };
                        }""",
                    )
                self.assertIn(point["index"], tooltip_state["active"])
                self.assertIn(point["index"], tooltip_state["tooltipActive"])
                # Owner item 10: the chart draws no tooltip; the feed title shows the slot.
                self.assertFalse(tooltip_state["enabled"])
                self.assertRegex(frozen_title, r"本地 \S+ \d{2}:\d{2}")
                self.assertTrue(
                    any(line.startswith("本地 ") for line in tooltip_state["title"]),
                    tooltip_state,
                )
                self.assertTrue(
                    any(line.startswith("北京 ") for line in tooltip_state["title"]),
                    tooltip_state,
                )
                self.assertFalse(
                    page.evaluate("() => document.documentElement.scrollWidth > innerWidth")
                )

                with page.expect_response(
                    lambda response: response.request.resource_type == "fetch"
                    and "/feed/?" in response.url
                    and "freeze_start=" not in response.url
                ):
                    page.locator(".app-name").click()
                page.wait_for_function(
                    "() => !document.body.hasAttribute('data-pw-hover-freeze')"
                )
                self.assertEqual(
                    page.locator("[data-pw-locale-btn].is-active").get_attribute(
                        "data-pw-locale-btn"
                    ),
                    "zh_cn",
                )
                self.assertEqual(
                    page.locator("[data-pw-feed-title]").text_content(),
                    "本窗口最新",
                )
                self.assertEqual(page_errors, [])
                self.assertEqual(console_errors, [])
            finally:
                context.close()
                browser.close()

    def _assert_visible_metadata(self, page: Page, tweet_id: str, tint: str) -> None:
        row = page.locator(f".feed-row[data-tweet-id='{tweet_id}']")
        self.assertEqual(row.count(), 1, f"missing rendered row {tweet_id}")
        self.assertEqual(row.get_attribute("data-tint"), tint)
        shell = row.locator(".feed-row-shell")
        self.assertTrue(shell.evaluate("element => element.classList.contains('" + tint + "')"))
        lead = row.locator(".follower-lead")
        magnitude = lead.locator(".follower-magnitude")
        glyph = lead.locator(".follower-glyph")
        count = lead.locator(".follower-count")
        self.assertEqual(lead.count(), 1)
        self.assertEqual(glyph.count(), 1)
        locale = page.locator("body").get_attribute("data-pw-locale") or "en"
        follower_label = "关注者" if locale.startswith("zh") else "followers"
        self.assertIn(
            follower_label,
            magnitude.get_attribute("aria-label") or "",
        )
        self.assertGreater(glyph.bounding_box()["width"], 0)
        self.assertTrue((count.inner_text() or "").strip())
        account_link = row.locator(".feed-handle-link")
        self.assertTrue(account_link.inner_text().startswith("V22 Metadata Account "))
        self.assertRegex(account_link.get_attribute("href") or "", r"/v22metadata\d{3}$")
        if tweet_id == self.fixture["replacement_id"]:
            role = lead.locator(".account-role.role-official")
            self.assertEqual(role.count(), 1)
            self.assertEqual(role.locator("use").get_attribute("href"), "#icon-role-badge")
            self.assertEqual(
                role.get_attribute("aria-label"),
                "官方" if locale.startswith("zh") else "Official",
            )
        for selector in ("[data-sig-sentiment]", "[data-sig-post-type]"):
            marker = row.locator(selector)
            self.assertTrue(marker.is_visible(), f"marker is hidden: {selector}")
            box = marker.bounding_box()
            self.assertIsNotNone(box, f"marker has no geometry: {selector}")
            self.assertGreater(box["width"], 0, f"marker has zero width: {selector}")
            self.assertGreater(box["height"], 0, f"marker has zero height: {selector}")
            self.assertGreater(marker.locator("use").count(), 0, f"marker has no symbol: {selector}")
        self.assertFalse(row.locator("[data-sig-nat]").is_visible())

    def _assert_selected_taxonomy_glyphs(self, page: Page) -> None:
        row = page.locator(
            f".feed-row[data-tweet-id='{self.fixture['selected_taxonomy_id']}']"
        )
        self.assertEqual(row.count(), 1)
        expected = {
            "[data-sig-audience]": {
                "#local-b",
                "#cost-a",
                "#distillation-a",
                "#evaluation-a",
                "#licensing-b",
                "#agents-b",
                "#api-a",
            },
            "[data-sig-product]": {
                "#bug-a",
                "#complaint-a",
                "#testimony-a",
                "#idea-a",
            },
        }
        for selector, symbols in expected.items():
            icons = row.locator(f"{selector} svg.signal-icon")
            self.assertEqual(
                set(icons.locator("use").evaluate_all(
                    "nodes => nodes.map(node => node.getAttribute('href'))"
                )),
                symbols,
            )
            self.assertTrue(
                icons.evaluate_all(
                    "nodes => nodes.every(node => getComputedStyle(node).width === '15px' "
                    "&& getComputedStyle(node).height === '15px')"
                )
            )

    def test_account_geography_matches_initial_and_replacement_feed_in_both_locales(
        self,
    ) -> None:
        from core.models import Account, BrandAccount, Role

        self._seed_account_geography_fixture()

        Account.objects.filter(author_id="v22-metadata-account-000").update(
            based_in_location=self.geolocation_fixture["US"]
        )
        Account.objects.filter(author_id="v22-metadata-account-007").update(
            based_in_location=self.geolocation_fixture["AU"]
        )
        Account.objects.filter(author_id="v22-metadata-account-006").update(
            based_in_location=self.geolocation_fixture["HK"]
        )
        staff_role, _ = Role.objects.get_or_create(key="staff")
        BrandAccount.objects.create(
            brand_id="moonshot_kimi",
            account=Account.objects.get(author_id="v22-metadata-account-006"),
            role=staff_role,
        )
        Account.objects.filter(author_id="v22-metadata-account-002").update(
            based_in_location=self.geolocation_fixture["TW"]
        )
        Account.objects.filter(author_id="v22-metadata-account-003").update(
            based_in_location=self.geolocation_fixture["europe"]
        )
        Account.objects.filter(author_id="v22-metadata-account-004").update(
            based_in_location=self.geolocation_fixture["AX"]
        )

        tweet_ids = {
            "country": self.fixture["replacement_id"],
            "australia": "v22-metadata-007",
            "hierarchy": "v22-metadata-006",
            "taiwan": self.fixture["brand_scope_id"],
            "region": "v22-metadata-003",
            "fallback": "v22-metadata-004",
            "unresolved": "v22-metadata-005",
        }
        projection_script = """ids => Object.fromEntries(
          Object.entries(ids).map(([key, tweetId]) => {
            const row = document.querySelector(`[data-tweet-id="${tweetId}"]`);
            const lead = row?.querySelector('.follower-lead');
            const geography = lead?.querySelector('.account-geography');
            if (!geography) return [key, {
              geography: null,
              leadChildren: [...(lead?.children || [])].map(node => node.className),
            }];
            const flag = geography.querySelector('.account-country-flag');
            const style = flag ? getComputedStyle(flag) : null;
            const text = geography.querySelector('.account-geography-text');
            const flagTriggers = [...geography.querySelectorAll('.account-geography-flag')];
            const flagRects = flagTriggers.map(node => node.getBoundingClientRect());
            const followerCountRect = lead.querySelector('.follower-count').getBoundingClientRect();
            const firstMetadata = lead.children[1];
            const firstMetadataRect = firstMetadata?.getBoundingClientRect();
            const elbow = geography.querySelector('.account-geography-elbow');
            const parseColor = value => {
              const channels = value.match(/[\\d.]+/g).map(Number);
              return {
                rgb: channels.slice(0, 3),
                alpha: channels.length > 3 ? channels[3] : 1,
              };
            };
            const composite = (foreground, background) => foreground.rgb.map(
              (channel, index) => Math.round(
                channel * foreground.alpha
                + background.rgb[index] * (1 - foreground.alpha)
              )
            );
            const luminance = rgb => {
              const linear = rgb.map(channel => {
                const value = channel / 255;
                return value <= 0.04045
                  ? value / 12.92
                  : Math.pow((value + 0.055) / 1.055, 2.4);
              });
              return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2];
            };
            const contrast = text ? (() => {
              const foreground = parseColor(getComputedStyle(text).color).rgb;
              const shell = parseColor(
                getComputedStyle(row.querySelector('.feed-row-shell')).backgroundColor
              );
              const surface = parseColor(
                getComputedStyle(row.closest('.feed-strip')).backgroundColor
              );
              const background = composite(shell, surface);
              const lighter = Math.max(luminance(foreground), luminance(background));
              const darker = Math.min(luminance(foreground), luminance(background));
              return (lighter + 0.05) / (darker + 0.05);
            })() : null;
            return [key, {
              geography: {
                kind: geography.dataset.geographyKind,
                aria: geography.getAttribute('aria-label'),
                flags: [...geography.querySelectorAll('use')]
                  .map(node => node.getAttribute('href')),
                flagInspections: flagTriggers.map(node => node.dataset.pwInspection),
                flagTitles: flagTriggers.map(node => node.getAttribute('title')),
                flagCenters: flagRects.map((rect, index) =>
                  rect.left + rect.width / 2
                  - (flagRects[0]?.left + flagRects[0]?.width / 2 || 0)
                ),
                flagTops: flagRects.map(rect =>
                  rect.top - (flagRects[0]?.top || 0)
                ),
                elbow: elbow ? {
                  left: getComputedStyle(elbow).borderLeftWidth,
                  bottom: getComputedStyle(elbow).borderBottomWidth,
                } : null,
                text: geography.querySelector('.account-geography-text')
                  ?.textContent.trim() || '',
                width: style ? style.width : '',
                filter: style ? style.filter : '',
                opacity: style ? style.opacity : '',
                textContrast: contrast,
                firstMetadataMargin: firstMetadata
                  ? getComputedStyle(firstMetadata).marginTop : '',
                countToMetadata: firstMetadataRect
                  ? firstMetadataRect.top - followerCountRect.bottom : null,
              },
              leadChildren: [...lead.children].map(node => node.className),
            }];
          })
        )"""
        cases = (
            (
                "en",
                VIEWPORTS["desktop"],
                {
                    "country": "United States of America",
                    "australia": "Australia",
                    "hierarchy": "China, Hong Kong Special Administrative Region",
                    "taiwan": "TW · Taiwan",
                    "region": "Europe",
                    "fallback": "Åland Islands",
                },
            ),
            (
                "zh_cn",
                VIEWPORTS["mobile"],
                {
                    "country": "美利坚合众国",
                    "australia": "澳大利亚",
                    "hierarchy": "中国香港特别行政区",
                    "taiwan": "TW · 台湾",
                    "region": "欧洲",
                    "fallback": "奥兰群岛",
                },
            ),
        )
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                for locale, viewport, labels in cases:
                    with self.subTest(locale=locale, viewport=viewport):
                        context = browser.new_context(
                            viewport=viewport, timezone_id="Asia/Tokyo"
                        )
                        _freeze_clock(context)
                        page = context.new_page()
                        try:
                            response = page.goto(
                                f"{self.live_server_url}/?locale={locale}",
                                wait_until="networkidle",
                            )
                            self.assertIsNotNone(response)
                            self.assertEqual(response.status, 200)
                            page.wait_for_function("() => window.pwFilter")
                            initial = page.evaluate(projection_script, tweet_ids)

                            self.assertEqual(
                                initial["country"]["leadChildren"],
                                [
                                    "follower-magnitude pw-inspection-trigger",
                                    "account-role role-official pw-inspection-trigger",
                                    "account-geography geography-country",
                                ],
                            )
                            self.assertEqual(
                                initial["country"]["geography"]["flags"],
                                ["/static/country-flags.svg#flag-us"],
                            )
                            self.assertEqual(
                                initial["australia"]["geography"]["flags"],
                                ["/static/country-flags.svg#flag-au"],
                            )
                            self.assertEqual(
                                initial["australia"]["geography"][
                                    "flagInspections"
                                ],
                                [labels["australia"]],
                            )
                            self.assertEqual(
                                initial["country"]["geography"]["flagInspections"],
                                [labels["country"]],
                            )
                            self.assertEqual(
                                initial["country"]["geography"]["flagTitles"],
                                [None],
                            )
                            self.assertEqual(
                                initial["hierarchy"]["leadChildren"],
                                [
                                    "follower-magnitude pw-inspection-trigger",
                                    "account-geography geography-hierarchy",
                                    "account-role role-staff pw-inspection-trigger",
                                ],
                            )
                            self.assertEqual(
                                initial["hierarchy"]["geography"]["flags"],
                                [
                                    "/static/country-flags.svg#flag-cn",
                                    "/static/country-flags.svg#flag-hk",
                                ],
                            )
                            self.assertEqual(
                                initial["hierarchy"]["geography"]["flagInspections"][-1],
                                labels["hierarchy"],
                            )
                            self.assertEqual(
                                initial["hierarchy"]["geography"]["flagTitles"],
                                [None, None],
                            )
                            self.assertEqual(
                                initial["taiwan"]["geography"]["flags"],
                                ["/static/country-flags.svg#flag-cn"],
                            )
                            self.assertNotIn(
                                "#flag-tw", initial["taiwan"]["geography"]["flags"]
                            )
                            self.assertEqual(
                                initial["taiwan"]["geography"]["text"],
                                labels["taiwan"],
                            )
                            expected_prefix = (
                                "X 显示此账号所在地为"
                                if locale == "zh_cn"
                                else "X reports this account is based in "
                            )
                            self.assertEqual(
                                initial["country"]["geography"]["aria"],
                                expected_prefix + labels["country"],
                            )
                            self.assertEqual(
                                initial["taiwan"]["geography"]["aria"],
                                expected_prefix
                                + ("台湾" if locale == "zh_cn" else "Taiwan"),
                            )
                            self.assertEqual(
                                initial["region"]["geography"]["flags"], []
                            )
                            self.assertEqual(
                                initial["region"]["geography"]["text"],
                                labels["region"],
                            )
                            self.assertEqual(
                                initial["fallback"]["geography"]["text"],
                                labels["fallback"],
                            )
                            self.assertGreaterEqual(
                                initial["region"]["geography"]["textContrast"],
                                4.5,
                            )
                            self.assertGreaterEqual(
                                initial["taiwan"]["geography"]["textContrast"],
                                4.5,
                            )
                            self.assertIsNone(initial["unresolved"]["geography"])
                            self.assertEqual(
                                initial["country"]["geography"]["width"], "14px"
                            )
                            # Owner items 21-22: a hairline edge keeps white-field flags
                            # visible on the white General cards, at full opacity.
                            self.assertEqual(
                                initial["country"]["geography"]["filter"],
                                "drop-shadow(rgba(24, 33, 45, 0.22) 0.5px 0px 0px) "
                                "drop-shadow(rgba(24, 33, 45, 0.22) -0.5px 0px 0px) "
                                "drop-shadow(rgba(24, 33, 45, 0.22) 0px 0.5px 0px) "
                                "drop-shadow(rgba(24, 33, 45, 0.22) 0px -0.5px 0px)",
                            )
                            self.assertEqual(
                                initial["country"]["geography"]["opacity"], "1"
                            )
                            self.assertAlmostEqual(
                                initial["country"]["geography"]["flagCenters"][0],
                                initial["hierarchy"]["geography"]["flagCenters"][0],
                                delta=0.5,
                            )
                            self.assertGreater(
                                initial["hierarchy"]["geography"]["flagCenters"][1],
                                initial["hierarchy"]["geography"]["flagCenters"][0],
                            )
                            self.assertGreater(
                                initial["hierarchy"]["geography"]["flagTops"][1],
                                initial["hierarchy"]["geography"]["flagTops"][0],
                            )
                            self.assertEqual(
                                initial["hierarchy"]["geography"]["elbow"],
                                {"left": "1px", "bottom": "1px"},
                            )
                            self.assertEqual(
                                initial["country"]["geography"]["firstMetadataMargin"],
                                "4px",
                            )
                            self.assertGreaterEqual(
                                initial["country"]["geography"]["countToMetadata"],
                                4,
                            )
                            self.assertEqual(
                                page.locator("body").get_attribute(
                                    "data-pw-country-flag-sprite-url"
                                ),
                                "/static/country-flags.svg",
                            )
                            self.assertEqual(
                                page.locator(".account-geography use").evaluate_all(
                                    """nodes => nodes.map(node => node.getAttribute('href'))
                                      .filter(href => !href || !href.startsWith('/static/country-flags.svg#flag-'))"""
                                ),
                                [],
                            )
                            revised_symbols = page.evaluate(
                                """async () => {
                                  const url = document.body.dataset.pwCountryFlagSpriteUrl;
                                  const source = await fetch(url).then(response => response.text());
                                  const doc = new DOMParser().parseFromString(source, 'image/svg+xml');
                                  return {
                                    auOverlay: Boolean(doc.querySelector(
                                      '#flag-au g[shape-rendering="geometricPrecision"]'
                                    )),
                                    cnBackground: doc.querySelector('#flag-cn rect')
                                      ?.getAttribute('fill'),
                                    cnStars: doc.querySelectorAll(
                                      '#flag-cn > g > g > path'
                                    ).length,
                                  };
                                }"""
                            )
                            self.assertEqual(
                                revised_symbols,
                                {
                                    "auOverlay": True,
                                    "cnBackground": "#FF0000",
                                    "cnStars": 5,
                                },
                            )
                            self.assertEqual(
                                page.locator(
                                    ".account-geography use[href='/static/country-flags.svg#flag-tw']"
                                ).count(),
                                0,
                            )
                            self.assertEqual(
                                page.locator(".account-geography[tabindex]").count(), 0
                            )
                            self.assertEqual(
                                page.locator(".pw-inspection-trigger[title]").count(), 0
                            )

                            country_row = page.locator(
                                f'[data-tweet-id="{tweet_ids["country"]}"]'
                            )
                            country_flag = country_row.locator(
                                ".account-geography-flag"
                            )
                            self.assertEqual(
                                country_flag.evaluate(
                                    "node => getComputedStyle(node).cursor"
                                ),
                                "pointer",
                            )
                            popover = page.locator("#pw-feed-inspection-popover")
                            follower_magnitude = country_row.locator(
                                ".follower-magnitude"
                            )
                            self.assertEqual(
                                follower_magnitude.evaluate("node => node.tagName"),
                                "BUTTON",
                            )
                            self.assertIsNone(
                                follower_magnitude.get_attribute("title")
                            )
                            self.assertEqual(
                                follower_magnitude.get_attribute(
                                    "data-pw-inspection"
                                ),
                                follower_magnitude.get_attribute("aria-label"),
                            )
                            self.assertTrue(
                                (
                                    follower_magnitude.get_attribute("aria-label")
                                    or ""
                                ).endswith(
                                    "关注者" if locale == "zh_cn" else "followers"
                                )
                            )
                            self.assertEqual(
                                follower_magnitude.evaluate(
                                    "node => getComputedStyle(node).cursor"
                                ),
                                "pointer",
                            )
                            follower_magnitude.hover()
                            self.assertTrue(popover.is_visible())
                            self.assertEqual(
                                popover.locator(".inspection-words").inner_text().replace("  ", " "),
                                follower_magnitude.get_attribute("aria-label").replace("X ", ""),
                            )
                            self.assertEqual(popover.locator(".inspection-words .feed-x-icon").count(), 1)
                            follower_magnitude.click()
                            self.assertEqual(
                                follower_magnitude.get_attribute("aria-expanded"),
                                "true",
                            )
                            follower_magnitude.click()
                            self.assertFalse(popover.is_visible())
                            role_badge = country_row.locator(
                                ".account-role.role-official"
                            )
                            self.assertEqual(
                                role_badge.evaluate("node => node.tagName"), "BUTTON"
                            )
                            self.assertIsNone(role_badge.get_attribute("title"))
                            self.assertEqual(
                                role_badge.get_attribute("data-pw-inspection"),
                                "官方" if locale == "zh_cn" else "Official",
                            )
                            self.assertEqual(
                                role_badge.evaluate(
                                    "node => getComputedStyle(node).cursor"
                                ),
                                "pointer",
                            )
                            role_badge.hover()
                            self.assertTrue(popover.is_visible())
                            self.assertEqual(
                                popover.inner_text(),
                                "官方" if locale == "zh_cn" else "Official",
                            )
                            role_badge.click()
                            self.assertEqual(
                                role_badge.get_attribute("aria-expanded"), "true"
                            )
                            role_badge.click()
                            self.assertFalse(popover.is_visible())
                            country_flag.hover()
                            self.assertTrue(popover.is_visible())
                            self.assertEqual(popover.inner_text(), labels["country"])
                            country_flag.click()
                            self.assertEqual(
                                country_flag.get_attribute("aria-expanded"), "true"
                            )
                            signal = country_row.locator(
                                ".feed-signals .pw-inspection-trigger:not(.pw-post-brand)"
                            ).first
                            self.assertGreater(signal.count(), 0)
                            self.assertEqual(
                                signal.evaluate(
                                    "node => getComputedStyle(node).cursor"
                                ),
                                "pointer",
                            )
                            signal.click()
                            expected_family = "情感" if locale == "zh_cn" else "Sentiment"
                            self.assertIn(expected_family, popover.inner_text())
                            self.assertEqual(
                                country_flag.get_attribute("aria-expanded"), "false"
                            )
                            page.keyboard.press("Escape")
                            self.assertFalse(popover.is_visible())

                            with page.expect_response(
                                lambda result: "/feed/?" in result.url
                                and result.status == 200
                            ):
                                page.evaluate(
                                    """() => document.dispatchEvent(
                                      new CustomEvent('pw:filter-change', {
                                        detail: {filters: window.pwFilter.get()},
                                      })
                                    )"""
                                )
                            page.wait_for_function(
                                "tweetId => document.querySelector(`[data-tweet-id=\"${tweetId}\"] .account-geography`)",
                                arg=tweet_ids["country"],
                            )
                            replacement = page.evaluate(projection_script, tweet_ids)
                            self.assertEqual(replacement, initial)
                            self.assertFalse(
                                page.evaluate(
                                    "() => document.documentElement.scrollWidth > innerWidth"
                                )
                            )
                        finally:
                            context.close()
            finally:
                browser.close()

    def test_japanese_processing_language_and_hover_visuals_survive_feed_replacement(self) -> None:
        _record_current_harvest()
        from django.core.management import call_command
        from django.utils import timezone

        from core.models import Account, PostEnrichmentState

        self._seed_account_geography_fixture()
        # The test database may already contain a preferred imported Japanese
        # name. Pin this fixture's label without removing the imported record.
        self.geolocation_fixture["US"].alternate_names.filter(locale_id="ja").exclude(name="米国").update(is_preferred=False)
        call_command("seed_i18n_labels", verbosity=0)
        Account.objects.filter(author_id="v22-metadata-account-000").update(based_in_location=self.geolocation_fixture["US"])
        Post.objects.filter(tweet_id=self.fixture["replacement_id"]).update(lang_detected="und")
        PostEnrichmentState.objects.update_or_create(
            post_id=self.fixture["replacement_id"],
            defaults={"translation_requested": True, "translation_status": "pending", "classification_status": "failed"},
        )
        PostEnrichmentState.objects.update_or_create(
            post_id="v22-metadata-001",
            defaults={
                "translation_status": "pending",
                "translation_requested": True,
                "translation_attempts": 1,
                "classification_status": "succeeded",
                "claim_owner": "browser-fixture",
                "claim_expires_at": timezone.now() + timedelta(minutes=5),
            },
        )

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = self._anonymous_context(browser)
                try:
                    page = context.new_page()
                    page.goto(
                        f"{self.live_server_url}/?locale=ja&"
                        + urlencode({"filters": json.dumps({"untracked_brand_promotions": "any"})}),
                        wait_until="networkidle",
                    )

                    def inspect(*, initial: bool) -> None:
                        page.screenshot(path=str(_artifact_dir() / 'next-ui-processing-ja.png'))
                        if initial:
                            active = page.locator('[data-tweet-id="v22-metadata-001"] [data-process="pending"]')
                            self.assertIn('翻訳', active.get_attribute('data-pw-inspection') or '')
                            self.assertIn('目安', active.get_attribute('data-pw-inspection') or '')
                            self.assertIn('5分', active.get_attribute('data-pw-inspection') or '')
                        row = page.locator(f'[data-tweet-id="{self.fixture["replacement_id"]}"]')
                        self.assertEqual(row.locator('.processing-armillary').count(), 1)
                        self.assertEqual(row.locator('.processing-status[data-process="translation"]').count(), 0)
                        self.assertEqual(
                            row.locator('.post-language-tag.processing-status').get_attribute('data-pw-inspection'),
                            '言語・翻訳・解説待ち（目安1〜5分）',
                        )
                        self.assertEqual(
                            row.locator('.meta .processing-status[data-process="pending"]').count(),
                            0,
                        )
                        self.assertEqual(
                            row.locator('[data-process="classification"]').get_attribute('data-pw-inspection'),
                            '分類に失敗しました。再試行の予定はありません。',
                        )
                        globe = row.locator('.post-language-tag.processing-status')
                        # General style mutes the pending language tag (prototype rule).
                        expect(globe).to_have_css('color', 'rgb(104, 117, 137)')
                        self.assertEqual(globe.get_attribute('data-pw-inspection'), '言語・翻訳・解説待ち（目安1〜5分）')
                        self.assertIn('#icon-pending-armillary-frame', globe.locator('use').get_attribute('href'))
                        globe.hover()
                        popover = page.locator('#pw-feed-inspection-popover')
                        self.assertEqual(popover.locator('.inspection-words').inner_text(), '言語・翻訳・解説待ち（目安1〜5分）')
                        expect(popover.locator('.inspection-visual svg')).to_be_visible()
                        trigger_rect = globe.bounding_box()
                        popover_rect = popover.bounding_box()
                        self.assertIsNotNone(trigger_rect)
                        self.assertIsNotNone(popover_rect)
                        clearance = max(
                            popover_rect["y"] - (trigger_rect["y"] + trigger_rect["height"]),
                            trigger_rect["y"] - (popover_rect["y"] + popover_rect["height"]),
                            popover_rect["x"] - (trigger_rect["x"] + trigger_rect["width"]),
                            trigger_rect["x"] - (popover_rect["x"] + popover_rect["width"]),
                        )
                        self.assertGreaterEqual(clearance, 11.5)
                        # Pointer events can replace the tooltip's cloned SVG.
                        # Measure the current tooltip and trigger in the same frame.
                        page.wait_for_function(
                            """tweetId => {
                                const row = document.querySelector('[data-tweet-id="' + CSS.escape(tweetId) + '"]');
                                const globe = row?.querySelector('.post-language-tag.processing-status');
                                const popover = document.getElementById('pw-feed-inspection-popover');
                                const original = globe?.querySelector('svg');
                                const enlarged = popover?.querySelector('.inspection-visual svg');
                                return globe?.getAttribute('aria-describedby') === popover?.id
                                    && original && enlarged
                                    && enlarged.getBoundingClientRect().width > original.getBoundingClientRect().width;
                            }""",
                            arg=self.fixture["replacement_id"],
                            timeout=5_000,
                        )
                        follower = row.locator('.follower-magnitude')
                        follower.hover()
                        self.assertEqual(popover.locator('.inspection-words .feed-x-icon').count(), 1)
                        self.assertEqual(follower.get_attribute('aria-label'), '500 X フォロワー')
                        # Japanese place name from the shared places fixture (tests/geolocation_factory.py).
                        self.assertEqual(row.locator('.account-geography-flag').first.get_attribute('data-pw-inspection'), '米国')
                        sentiment = row.locator('.sig-sentiment .signal-inspection-trigger').first
                        self.assertIn('感情', sentiment.get_attribute('data-pw-inspection'))
                        sentiment.hover()
                        self.assertEqual(popover.locator('.inspection-visual svg').count(), 1)

                    inspect(initial=True)
                    previous_row = page.locator(
                        f'[data-tweet-id="{self.fixture["replacement_id"]}"]'
                    ).element_handle()
                    with page.expect_response(lambda response: '/feed/?' in response.url and response.status == 200):
                        page.evaluate("""() => document.dispatchEvent(new CustomEvent('pw:filter-change',
                          {detail: {filters: window.pwFilter.get()}}))""")
                    page.wait_for_function("row => !row.isConnected", arg=previous_row)
                    page.wait_for_function(
                        "tweetId => document.querySelector(`[data-tweet-id=\"${tweetId}\"] .post-language-tag.processing-status`)",
                        arg=self.fixture['replacement_id'],
                    )
                    inspect(initial=False)
                finally:
                    context.close()
            finally:
                browser.close()

    def test_polish_controls_and_rows_survive_refresh_in_all_locales_and_sizes(self) -> None:
        from django.core.management import call_command

        from core.models import PostBrandClassificationState

        call_command('seed_i18n_labels', verbosity=0)
        PostBrandClassificationState.objects.filter(post_id=self.fixture['replacement_id']).update(
            taxonomy_version='stage1-taxonomy-v4',
            china_national_stance_id='pro', us_national_stance_id='constructive_critical',
        )
        artifacts = _artifact_dir()
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                for locale, product, countries, stance, framing in (
                    ('en', 'Product', ('China', 'U.S.'), 'National Stance', 'Geopolitical Framing'),
                    ('ja', '製品', ('中国', '米国'), '国家的立場', '地政学的フレーミング'),
                    ('zh_hans', '产品', ('中国', '美国'), '国家立场', '地缘政治框架'),
                ):
                    for size in ('desktop', 'mobile'):
                        with self.subTest(locale=locale, size=size):
                            context = browser.new_context(viewport=VIEWPORTS[size], timezone_id='Asia/Tokyo')
                            _freeze_clock(context)
                            try:
                                page = context.new_page()
                                page.goto(f'{self.live_server_url}/?locale={locale}', wait_until='networkidle')
                                self.assertEqual(page.locator('[data-i18n="pill_product_labels"]').inner_text(), product)
                                geopolitical = page.locator('.filter-pill[data-group="geopolitical_modes"]')
                                help_trigger = geopolitical.locator('.filter-help-trigger')
                                self.assertEqual(help_trigger.inner_text(), '')
                                # Owner item 7: the globe icon is removed; the help trigger stays.
                                self.assertEqual(help_trigger.locator('svg').count(), 0)
                                help_trigger.focus()
                                popover = page.locator('#pw-feed-inspection-popover')
                                self.assertTrue(popover.is_visible())
                                self.assertGreater(len(popover.locator('.inspection-words').inner_text()), 10)
                                # The popover's visual copied the removed globe; the owner kept
                                # the empty trigger and its explanation as they are.
                                self.assertEqual(popover.locator('.inspection-visual svg').count(), 0)
                                page.keyboard.press('Escape')
                                self.assertFalse(popover.is_visible())
                                geopolitical.locator('.title').click()
                                self.assertEqual(
                                    page.locator('.filter-dropdown.is-portaled .dd-subtitle.pw-dd-header').all_inner_texts(),
                                    [framing],
                                )
                                subtitles = page.locator('.filter-dropdown.is-portaled .dd-subtitle:not(.pw-dd-header)')
                                self.assertEqual(subtitles.all_inner_texts(), [stance, stance])
                                for index, country in enumerate(countries):
                                    flag = subtitles.nth(index).locator('svg')
                                    self.assertEqual(flag.get_attribute('aria-label'), country)
                                    self.assertTrue(flag.is_visible())
                                    self.assertGreater(flag.bounding_box()['width'], 0)
                                geopolitical.locator('.title').click()

                                def inspect_rows(page: Page = page, locale: str = locale) -> None:
                                    self.assertEqual(page.locator('[data-pw-headline-voices]').count(), 0)
                                    self.assertEqual(page.locator('.engagement .likes, .engagement .rts, .engagement .replies').count(), 0)
                                    self.assertGreater(page.locator('.feed-x-link').count(), 0)
                                    self.assertGreater(page.locator('.follower-magnitude').count(), 0)
                                    for region, expected in (('cn', 'CN' if locale == 'en' else '中'), ('us', 'US' if locale == 'en' else '美')):
                                        marker = page.locator(f'.nationalism-{region}').first
                                        self.assertGreater(marker.count(), 0)
                                        self.assertEqual(marker.locator('b').inner_text(), expected)
                                        self.assertEqual(marker.locator('b').evaluate('node => getComputedStyle(node).fontSize'), '14px')
                                        self.assertEqual(marker.locator('svg').bounding_box()['height'], 14)
                                    self.assertFalse(page.evaluate('document.documentElement.scrollWidth > innerWidth'))

                                inspect_rows()
                                old_row = page.locator('[data-pw-feed-row]').first.element_handle()
                                with page.expect_response(lambda response: '/feed/?' in response.url and response.status == 200):
                                    page.evaluate("document.dispatchEvent(new CustomEvent('pw:filter-change', {detail: {filters: window.pwFilter.get()}}))")
                                page.wait_for_function('row => !row.isConnected', arg=old_row)
                                inspect_rows()
                                page.screenshot(path=str(artifacts / f'next-ui-{locale}-{size}.png'))
                                if locale == 'en' and size == 'desktop':
                                    for target, title in (('ja', '製品'), ('en', 'Product')):
                                        with page.expect_navigation(wait_until='networkidle'):
                                            page.locator(f'[data-pw-locale-btn="{target}"]').click()
                                        self.assertEqual(page.locator('[data-i18n="pill_product_labels"]').inner_text(), title)
                            finally:
                                context.close()
            finally:
                browser.close()

    def test_synthesis_poll_refreshes_language_without_replacing_row(self) -> None:
        from concurrent.futures import ThreadPoolExecutor

        from core.models import PostEnrichmentState

        post_id = self.fixture['replacement_id']
        Post.objects.filter(pk=post_id).update(lang_detected=None)
        PostEnrichmentState.objects.create(post_id=post_id, translation_status='pending', classification_status='succeeded')

        def update_language(status: str, code: str | None = None) -> None:
            try:
                PostEnrichmentState.objects.filter(post_id=post_id).update(translation_status=status)
                if code:
                    Post.objects.filter(pk=post_id).update(lang_detected=code)
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=1) as pool, sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = self._anonymous_context(browser)
                try:
                    page = context.new_page()
                    page.goto(f'{self.live_server_url}/?locale=ja', wait_until='networkidle')
                    row = page.locator(f'[data-tweet-id="{post_id}"]')
                    initial_row = row.element_handle()
                    self.assertEqual(row.locator('.processing-armillary').count(), 1)
                    pool.submit(update_language, 'failed').result()
                    page.wait_for_function("id => document.querySelector(`[data-tweet-id=\"${id}\"] .language-unsuccessful`)?.dataset.pwInspection === '言語を判定できませんでした'", arg=post_id)
                    self.assertEqual(row.locator('.processing-armillary').count(), 1)
                    pool.submit(update_language, 'succeeded', 'fr').result()
                    page.wait_for_function("id => document.querySelector(`[data-tweet-id=\"${id}\"] .post-language-tag`)?.textContent === 'fr'", arg=post_id)
                    self.assertTrue(initial_row.evaluate('node => node.isConnected'))
                    self.assertEqual(row.locator('.processing-armillary').count(), 1)
                finally:
                    context.close()
            finally:
                browser.close()

    def test_specific_language_code_and_legacy_other_in_all_locales(self) -> None:
        from core.models import PostEnrichmentState

        post_id = self.fixture["replacement_id"]
        for locale in ("en", "ja", "zh_cn"):
            Post.objects.filter(tweet_id=post_id).update(lang_detected="fr")
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch()
                try:
                    context = self._anonymous_context(browser)
                    try:
                        page = context.new_page()
                        page.goto(f"{self.live_server_url}/?locale={locale}", wait_until="networkidle")
                        code = page.locator(f'[data-tweet-id="{post_id}"] .post-language-tag').first
                        self.assertEqual(code.inner_text(), "fr")
                    finally:
                        context.close()
                finally:
                    browser.close()
            Post.objects.filter(tweet_id=post_id).update(lang_detected="other")
            PostEnrichmentState.objects.update_or_create(
                post_id=post_id,
                defaults={"translation_status": "failed", "classification_status": "succeeded"},
            )
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch()
                try:
                    context = self._anonymous_context(browser)
                    try:
                        page = context.new_page()
                        page.goto(f"{self.live_server_url}/?locale={locale}", wait_until="networkidle")
                        unknown = page.locator(f'[data-tweet-id="{post_id}"] .post-language-tag').first
                        self.assertEqual(unknown.locator('use[href$="#icon-failed-stop"]').count(), 1)
                        self.assertEqual(unknown.locator('.processing-armillary').count(), 0)
                        self.assertEqual(unknown.inner_text(), '')
                    finally:
                        context.close()
                finally:
                    browser.close()

    def test_cyber_quan_symbols_cover_the_public_surface_without_layout_errors(self) -> None:
        expected_symbols = {
            "mark-quiet",
            "icon-heart", "icon-reply", "icon-repost",
            "icon-rise", "icon-flat", "icon-fall",
            "icon-followers-1", "icon-followers-2", "icon-followers-3", "icon-followers-4",
            "icon-role-badge",
            "icon-sentiment", "icon-sentiment-neutral", "icon-sentiment-negative", "icon-sentiment-mixed",
            "icon-hands-on-hammer", "icon-compare", "icon-announce", "icon-question",
            "icon-marketing", "icon-event", "icon-discourse", "icon-nationalism",
            "icon-unsanctioned", "icon-caret", "icon-star",
            "a-opportunity", "a-jobs", "a-personnel", "a-opinions",
            "a-research", "a-finance", "a-other",
            "distillation-a", "licensing-b", "api-a", "agents-b",
            "local-b", "evaluation-a", "cost-a", "bug-a",
            "complaint-a", "testimony-a", "idea-a",
            "icon-sunrise", "icon-day", "icon-dusk", "icon-night",
            "icon-california", "icon-beijing",
        }
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                for viewport, locale in ((VIEWPORTS["desktop"], "en"), (VIEWPORTS["mobile"], "zh_cn"), ({"width": 320, "height": 700}, "en")):
                    with self.subTest(viewport=viewport, locale=locale):
                        context = browser.new_context(viewport=viewport, timezone_id="Asia/Tokyo")
                        _freeze_clock(context)
                        page_errors: list[str] = []
                        console_errors: list[str] = []
                        page = context.new_page()
                        page.on("pageerror", lambda error: page_errors.append(str(error)))
                        page.on(
                            "console",
                            lambda message: console_errors.append(message.text)
                            if message.type == "error" and "favicon.ico" not in message.text
                            else None,
                        )
                        try:
                            page.goto(f"{self.live_server_url}/?locale={locale}", wait_until="networkidle")
                            page.wait_for_function("() => window.pwIcon && window.__pwTz")

                            self.assertEqual(
                                set(page.locator(".pw-icon-sprite symbol").evaluate_all(
                                    "nodes => nodes.map(node => node.id)"
                                )),
                                expected_symbols,
                            )
                            broken_uses = page.locator("svg.pw-icon use").evaluate_all(
                                """nodes => nodes.map(node => node.getAttribute('href'))
                                  .filter(href => !href ||
                                    (href.startsWith('#') && !document.querySelector(href)))"""
                            )
                            self.assertEqual(broken_uses, [])
                            external_symbols = page.evaluate(
                                """async () => {
                                  const url = document.body.getAttribute('data-pw-processing-glyph-sprite-url');
                                  const response = await fetch(url);
                                  if (!response.ok) throw new Error(`glyph sprite HTTP ${response.status}`);
                                  return [...new DOMParser().parseFromString(
                                    await response.text(), 'image/svg+xml'
                                  ).querySelectorAll('symbol')].map(node => node.id).sort();
                                }"""
                            )
                            self.assertEqual(external_symbols, [
                                "icon-failed-stop", "icon-language-globe",
                                "icon-pending-armillary-frame",
                            ])
                            self.assertEqual(
                                page.locator(".app-name > .app-mark use").get_attribute("href"),
                                "#mark-quiet",
                            )
                            mark_geometry = page.locator(".app-name > .app-mark").evaluate(
                                """icon => {
                                  const iconBox = icon.getBoundingClientRect();
                                  const markBox = icon.querySelector('use').getBoundingClientRect();
                                  return {iconHeight: iconBox.height, markHeight: markBox.height};
                                }"""
                            )
                            # The locked line mark's drawn outline stops just short of its
                            # viewBox edge, so it fills at least 98% of the icon height.
                            self.assertGreaterEqual(
                                mark_geometry["markHeight"],
                                mark_geometry["iconHeight"] * 0.98,
                            )
                            self.assertLessEqual(
                                mark_geometry["markHeight"],
                                mark_geometry["iconHeight"] + 0.02,
                            )
                            self.assertEqual(
                                page.locator(".app-name").evaluate(
                                    "node => [...node.children].map(child => child.classList[0])"
                                ),
                                ["pw-icon", "pw-wordmark"],
                            )
                            self.assertEqual(page.locator(".filter-pill .carat use").count(), 9)
                            self.assertEqual(
                                page.locator(".filter-pill .carat use").evaluate_all(
                                    "nodes => [...new Set(nodes.map(node => node.getAttribute('href')))]"
                                ),
                                ["#icon-caret"],
                            )
                            self.assertEqual(
                                page.locator("[data-tz-comparison-icon] use").get_attribute("href"),
                                "#icon-california",
                            )
                            self.assertEqual(page.locator('.headline-voices').count(), 0)
                            self.assertEqual(page.locator('.engagement .likes, .engagement .rts, .engagement .replies').count(), 0)
                            self.assertGreater(page.locator('.feed-x-link .feed-x-icon').count(), 0)
                            semantic_slots = page.locator("[data-pw-semantic-icon] svg")
                            self.assertGreater(semantic_slots.count(), 20)
                            self.assertEqual(
                                page.locator(
                                    '[data-pw-semantic-family="sentiment"]'
                                    '[data-pw-semantic-key="negative"] use'
                                ).first.get_attribute("href"),
                                "#icon-sentiment-negative",
                            )
                            self.assertEqual(
                                page.locator(
                                    '[data-pw-semantic-family="role"]'
                                    '[data-pw-semantic-key="staff"] use'
                                ).get_attribute("href"),
                                "#icon-role-badge",
                            )
                            self.assertEqual(
                                page.locator('[data-group="lang"] [data-pw-semantic-icon]').count(),
                                0,
                            )
                            locked_post_type_symbols = {
                                "opportunities": "#a-opportunity",
                                "job_listings": "#a-jobs",
                                "personnel_changes": "#a-personnel",
                                "opinions_reactions": "#a-opinions",
                                "research_explanations": "#a-research",
                                "business_finance": "#a-finance",
                                "other": "#a-other",
                            }
                            page.locator('[data-group="post_types"]').click()
                            for post_type, symbol in locked_post_type_symbols.items():
                                icon = page.locator(
                                    '[data-pw-semantic-family="post_types"]'
                                    f'[data-pw-semantic-key="{post_type}"] svg'
                                )
                                self.assertEqual(icon.locator("use").get_attribute("href"), symbol)
                                self.assertEqual(
                                    icon.evaluate(
                                        "node => ({ width: getComputedStyle(node).width, "
                                        "height: getComputedStyle(node).height })"
                                    ),
                                    {"width": "15px", "height": "15px"},
                                )
                            selected_taxonomy_symbols = {
                                "audience_topics": {
                                    "local_inference": "#local-b",
                                    "cost_performance": "#cost-a",
                                    "model_distillation": "#distillation-a",
                                    "evals_benchmarks": "#evaluation-a",
                                    "openness_license": "#licensing-b",
                                    "agents_tools": "#agents-b",
                                    "api_developer_surface": "#api-a",
                                },
                                "product_labels": {
                                    "bug": "#bug-a",
                                    "complaint": "#complaint-a",
                                    "testimonial": "#testimony-a",
                                    "ideas_requests": "#idea-a",
                                },
                            }
                            for family, symbols in selected_taxonomy_symbols.items():
                                page.locator(f'[data-group="{family}"]').click()
                                for key, symbol in symbols.items():
                                    icon = page.locator(
                                        f'[data-pw-semantic-family="{family}"]'
                                        f'[data-pw-semantic-key="{key}"] svg'
                                    )
                                    self.assertEqual(
                                        icon.locator("use").get_attribute("href"), symbol
                                    )
                                    self.assertEqual(
                                        icon.evaluate(
                                            "node => ({ width: getComputedStyle(node).width, "
                                            "height: getComputedStyle(node).height })"
                                        ),
                                        {"width": "15px", "height": "15px"},
                                    )
                            sentiment_pill = page.locator('[data-group="sentiment"]')
                            sentiment_pill.click()
                            visible_sentiment_icons = page.locator(
                                '[data-pw-semantic-family="sentiment"] svg:visible'
                            )
                            self.assertEqual(visible_sentiment_icons.count(), 4)
                            self.assertTrue(visible_sentiment_icons.evaluate_all(
                                "nodes => nodes.every(node => node.getBoundingClientRect().width > 0 && node.getBoundingClientRect().height > 0)"
                            ))
                            page.locator('[data-group="role"]').click()
                            visible_role_icons = page.locator(
                                '[data-pw-semantic-family="role"] svg:visible'
                            )
                            self.assertEqual(visible_role_icons.count(), 3)
                            self.assertTrue(visible_role_icons.evaluate_all(
                                "nodes => nodes.every(node => node.getBoundingClientRect().width > 0 && node.getBoundingClientRect().height > 0)"
                            ))
                            role_options = page.locator(
                                '[data-pw-filter-group="role"]'
                            ).locator("xpath=..")
                            label_offsets = role_options.evaluate_all(
                                """nodes => nodes.map(node =>
                                  node.querySelector('.filter-option-text').getBoundingClientRect().left -
                                  node.getBoundingClientRect().left)"""
                            )
                            self.assertEqual(len(label_offsets), 4)
                            self.assertLessEqual(max(label_offsets) - min(label_offsets), 1)

                            direction_symbols = {"up": "#icon-rise", "down": "#icon-fall", "flat": "#icon-flat"}
                            for direction, symbol in direction_symbols.items():
                                deltas = page.locator(f".pulse-chip .delta.{direction}")
                                if deltas.count():
                                    self.assertEqual(
                                        deltas.locator("use").evaluate_all(
                                            "nodes => [...new Set(nodes.map(node => node.getAttribute('href')))]"
                                        ),
                                        [symbol],
                                    )

                            rows = page.locator(".feed-row[data-pw-feed-row]")
                            self.assertGreater(rows.count(), 3)
                            follower_projection = rows.evaluate_all(
                                """rows => Object.fromEntries(rows.slice(0, 12).map(row => [
                                  [...row.querySelector('.follower-lead').classList]
                                    .find(name => name.startsWith('follower-bin-')),
                                  row.querySelector('.follower-glyph use')?.getAttribute('href')
                                ]))"""
                            )
                            follower_symbols = {
                                "follower-bin-0-1k": "#icon-followers-1",
                                "follower-bin-1k-10k": "#icon-followers-2",
                                "follower-bin-10k-50k": "#icon-followers-3",
                                "follower-bin-50k-plus": "#icon-followers-4",
                            }
                            self.assertGreaterEqual(len(follower_projection), 3)
                            self.assertTrue(all(
                                follower_symbols[follower_bin] == symbol
                                for follower_bin, symbol in follower_projection.items()
                            ))
                            official_roles = page.locator(".account-role.role-official")
                            self.assertGreater(official_roles.count(), 0)
                            self.assertEqual(
                                official_roles.first.locator("use").get_attribute("href"),
                                "#icon-role-badge",
                            )
                            first_head = rows.first.locator(".head")
                            first_link = first_head.locator(".feed-handle-link")
                            self.assertEqual(first_link.get_attribute("title"), first_link.inner_text())
                            self.assertEqual(first_link.evaluate("node => getComputedStyle(node).textOverflow"), "ellipsis")
                            self.assertLessEqual(
                                first_head.evaluate("node => node.scrollHeight"),
                                first_head.evaluate("node => node.clientHeight") + 1,
                            )
                            self.assertFalse(page.evaluate("() => document.documentElement.scrollWidth > innerWidth"))
                            self.assertEqual(page_errors, [])
                            self.assertEqual(console_errors, [])
                        finally:
                            context.close()
            finally:
                browser.close()

    def test_locale_text_cycle_and_row_link_targets_are_independent(self) -> None:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = self._anonymous_context(browser)
                page = context.new_page()
                try:
                    page.route(
                        "**/api/v2/post-synthesis-demands/",
                        lambda route: route.fulfill(
                            status=200,
                            content_type="application/json",
                            body='{"results":[]}',
                        ),
                    )
                    page.goto(
                        f"{self.live_server_url}/?locale=zh_hans",
                        wait_until="networkidle",
                    )
                    page.wait_for_function("() => window.pwFilter && window.pwApplyChrome")

                    page.evaluate("window.pwApplyChrome('en')")
                    self.assertEqual(
                        page.locator("[data-pw-locale-btn].is-active").all_inner_texts(),
                        ["en"],
                    )
                    page.evaluate("window.pwApplyChrome('original')")
                    self.assertEqual(
                        page.locator("[data-pw-locale-btn].is-active").all_inner_texts(),
                        ["en"],
                    )
                    with page.expect_response(
                        lambda response: "/feed/?" in response.url
                        and "locale=zh_cn" in response.url
                        and response.status == 200
                    ):
                        page.evaluate("""() => {
                          window.pwApplyChrome('zh_cn');
                          document.dispatchEvent(new CustomEvent('pw:locale-change',
                            {detail: {locale: 'zh_cn'}}));
                        }""")
                    page.wait_for_function(
                        "() => document.querySelector('.feed-row[data-pw-feed-row] .text[data-text-cycle]')?.getAttribute('data-layer-key') === 'synthesis'"
                    )

                    row = page.locator(".feed-row[data-pw-feed-row]").first
                    text = row.locator(".text[data-text-cycle]")
                    self.assertEqual(text.get_attribute("data-layer-key"), "synthesis")
                    self.assertIn("综合", text.inner_text())
                    text.evaluate(
                        """element => {
                          element.setAttribute('data-literal-cn', '直译内容 '.repeat(80));
                          element.setAttribute('data-text-source', 'original source '.repeat(180));
                        }"""
                    )
                    default_height = row.evaluate("element => element.getBoundingClientRect().height")
                    text.click()
                    self.assertEqual(text.get_attribute("data-layer-key"), "literal_cn")
                    self.assertIn("直译", text.inner_text())
                    text.click()
                    self.assertEqual(text.get_attribute("data-layer-key"), "source")
                    self.assertIn("原文", text.inner_text())
                    expanded_height = row.evaluate("element => element.getBoundingClientRect().height")
                    self.assertLessEqual(expanded_height, default_height * 3 + 1)
                    self.assertTrue(text.evaluate("element => element.classList.contains('is-expanded')"))
                    text.click()
                    self.assertEqual(text.get_attribute("data-layer-key"), "synthesis")

                    page.locator(".feed-strip [data-pw-feed-title]").click()
                    self.assertFalse(text.evaluate("element => element.classList.contains('is-expanded')"))

                    page.evaluate(
                        """() => {
                          window.__pwOpenedUrls = [];
                          window.open = (url) => {
                            window.__pwOpenedUrls.push(url);
                            return { opener: null };
                          };
                        }"""
                    )
                    row.locator(".feed-row-shell").dispatch_event("click")
                    self.assertEqual(
                        page.evaluate("window.__pwOpenedUrls.length"),
                        0,
                    )
                    x_link = row.locator(".engagement .feed-x-link")
                    self.assertEqual(x_link.count(), 1)
                    self.assertRegex(
                        x_link.get_attribute("href") or "",
                        r"^https://x\.com/i/web/status/",
                    )
                    x_link.evaluate(
                        "element => element.addEventListener('click', event => event.preventDefault(), {once: true})"
                    )
                    x_link.dispatch_event("click")
                    self.assertRegex(
                        x_link.get_attribute("href") or "",
                        r"^https://x\.com/i/web/status/",
                    )

                    text.dispatch_event("click")
                    row.locator(".feed-handle-link").evaluate(
                        "element => element.addEventListener('click', event => event.preventDefault(), {once: true})"
                    )
                    row.locator(".feed-handle-link").dispatch_event("click")
                    row.locator(".handle").dispatch_event("click")
                    row.locator(".feed-signals").dispatch_event("click")
                    self.assertEqual(page.evaluate("window.__pwOpenedUrls.length"), 0)

                    language_tag = text.locator(".post-language-tag")
                    self.assertEqual(language_tag.count(), 1)
                    self.assertEqual(language_tag.inner_text(), "en")

                    with page.expect_response(lambda response: "/feed/?" in response.url):
                        page.evaluate("window.pwFilter.set('sentiment', '__all__')")
                    refreshed_text = page.locator(
                        ".feed-row[data-pw-feed-row] .text[data-text-cycle]"
                    ).first
                    self.assertEqual(
                        refreshed_text.get_attribute("data-layer-key"),
                        "synthesis",
                    )
                    refreshed_text.click()
                    self.assertEqual(
                        refreshed_text.get_attribute("data-layer-key"),
                        "literal_cn",
                    )
                    self.assertEqual(
                        refreshed_text.locator(".post-language-tag").inner_text(),
                        "en",
                    )
                finally:
                    context.close()
            finally:
                browser.close()

    @patch("monitor.views._tracked_home_brand_nicknames")
    def test_desktop_pulse_brand_columns_and_right_axis_after_refresh(self, tracked):
        for nickname in _HOME_CHART_BRAND_PRIORITY[:21]:
            Brand.objects.get_or_create(nickname=nickname, defaults={"display_name": nickname})
        tracked.return_value = tuple(_live_brand_nicknames())
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(ignore_default_args=["--hide-scrollbars"])
            try:
                for locale, width in (("en", 1440), ("ja", 950), ("zh_hans", 1440), ("en", 390)):
                    context = self._anonymous_context(browser)
                    page = context.new_page()
                    page.set_viewport_size({"width": width, "height": 960})
                    try:
                        page.goto(f"{self.live_server_url}/?locale={locale}", wait_until="networkidle")
                        for window in (1, 7):
                            if window == 7:
                                page.locator('[data-pw-window-btn="7"]').click()
                                page.wait_for_function("() => JSON.parse(document.querySelector('canvas[data-home]').dataset.home).window_days === 7")
                            page.wait_for_function("() => Boolean(window.Chart?.getChart(document.querySelector('canvas[data-home]')))")
                            pulse = page.locator('[data-pw-pulse]')
                            with self.subTest(component="scrollbar", locale=locale, width=width, window=window):
                                geometry = pulse.evaluate("n=>({overflow:n.scrollWidth>n.clientWidth,bar:n.offsetHeight-n.clientHeight})")
                                self.assertTrue(geometry["overflow"])
                                if width >= 900:
                                    self.assertGreaterEqual(geometry["bar"], 6)
                                    pulse.hover()
                                    page.mouse.wheel(10000, 0)
                                    page.wait_for_function("() => document.querySelector('[data-pw-pulse]').scrollLeft > 0")
                                else:
                                    self.assertEqual(geometry["bar"], 0)
                            with self.subTest(component="brand-order", locale=locale, width=width, window=window):
                                self.assertEqual(pulse.locator('[data-pw-pulse-entry]').evaluate_all("nodes=>nodes.slice(0,4).map(n=>n.dataset.pwPulseEntry)"), ["llama", "deepseek", "qwen", "nemo_megatron"])
                            page.locator('[data-group="brands"]').click()
                            dropdown = page.locator('body > .filter-dropdown.is-portaled')
                            with self.subTest(component="columns", locale=locale, width=width, window=window):
                                boxes = dropdown.locator('[data-tier-grid="open"] label').evaluate_all("nodes=>nodes.map(n=>({key:n.querySelector('input').value,x:n.getBoundingClientRect().x,y:n.getBoundingClientRect().y}))")
                                visual = sorted(boxes, key=lambda b: (round(b["x"]), b["y"]))
                                self.assertEqual([b["key"] for b in visual], [b["key"] for b in boxes])
                                self.assertEqual([b["key"] for b in visual[:4]], ["llama", "deepseek", "qwen", "nemo_megatron"])
                                self.assertLessEqual(dropdown.evaluate("n=>n.scrollWidth-n.clientWidth"), 1)
                                inputs = dropdown.locator('[data-tier-grid="open"] input')
                                inputs.first.focus()
                                page.keyboard.press("Tab")
                                self.assertEqual(page.evaluate("document.activeElement.value"), "deepseek")
                            page.locator('[data-group="brands"]').click()
                            with self.subTest(component="right-axis", locale=locale, width=width, window=window):
                                axis = page.evaluate("""() => {
                                  const chart=Chart.getChart(document.querySelector('canvas[data-home]'));
                                  return {ticks:chart.scales.y.options.grid.drawTicks,grid:chart.scales.y.options.grid.drawOnChartArea,labels:chart.scales.y.ticks.map(t=>t.label),height:chart.chartArea.height};
                                }""")
                                self.assertFalse(axis["ticks"])
                                self.assertTrue(axis["grid"])
                                self.assertTrue(axis["labels"])
                                self.assertGreater(axis["height"], 100)
                            page.evaluate("window.scrollTo(0, 0)")
                            destination = _artifact_dir()
                            destination.mkdir(parents=True, exist_ok=True)
                            page.screenshot(path=str(destination / f'home-{locale}-{width}-{window}.png'))
                    finally:
                        context.close()
                tracked.return_value = ("qwen",)
                context = self._anonymous_context(browser)
                page = context.new_page()
                page.set_viewport_size({"width": 1440, "height": 960})
                try:
                    page.goto(f"{self.live_server_url}/?locale=en", wait_until="networkidle")
                    geometry = page.locator('[data-pw-pulse]').evaluate("n=>({overflow:n.scrollWidth>n.clientWidth,bar:n.offsetHeight-n.clientHeight})")
                    self.assertFalse(geometry["overflow"])
                    self.assertEqual(geometry["bar"], 0)
                    page.locator('[data-group="brands"]').click()
                    menu = page.locator('body > .filter-dropdown.is-portaled')
                    self.assertEqual(menu.locator('[data-tier-grid="open"] input').evaluate_all("nodes=>nodes.map(n=>n.value)"), ["qwen"])
                    self.assertLessEqual(menu.evaluate("n=>n.scrollWidth-n.clientWidth"), 1)
                finally:
                    context.close()
            finally:
                browser.close()

    @patch("monitor.views._tracked_home_brand_nicknames")
    def test_live_brand_pills_follow_chart_order_and_remain_accessible(self, tracked) -> None:
        """Every live brand reaches the browser in the historical chart order."""
        Brand.objects.create(nickname="llama", display_name="Meta", display_name_en="Meta")
        expected_brand_nicknames = _live_brand_nicknames()
        tracked.return_value = tuple(expected_brand_nicknames)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = self._anonymous_context(browser)
                page = context.new_page()
                try:
                    page.goto(f"{self.live_server_url}/?locale=en", wait_until="networkidle")
                    page.wait_for_function(
                        "nickname => Boolean(document.querySelector(`[data-pw-pulse-entry='${nickname}']`))",
                        arg="deepseek",
                    )
                    projection = page.evaluate(
                        """() => {
                          const bar = document.querySelector('[data-pw-pulse]');
                          const chart = document.querySelector('canvas.home-chart');
                          const chartPayload = JSON.parse(chart.dataset.home);
                          const rows = [...bar.querySelectorAll(':scope > li')];
                          const entries = [...bar.querySelectorAll('[data-pw-pulse-entry]')];
                          const details = Object.fromEntries(entries.map((button) => {
                            const delta = button.querySelector('.delta');
                            const symbol = delta.querySelector('use')?.getAttribute('href') || '';
                            const rect = button.getBoundingClientRect();
                            return [button.dataset.pwPulseEntry, {
                              text: delta.textContent.trim(),
                              symbol,
                              aria: button.getAttribute('aria-label'),
                              pressed: button.getAttribute('aria-pressed'),
                              width: rect.width,
                              height: rect.height,
                            }];
                          }));
                          return {
                            order: entries.map((button) => button.dataset.pwPulseEntry),
                            seriesOrder: Object.keys(chartPayload.series),
                            legendOrder: [...document.querySelectorAll('[data-pw-chart-legend] [data-pw-chart-brand]')]
                              .map((entry) => entry.dataset.pwChartBrand),
                            details,
                            listItems: rows.length,
                            buttons: bar.querySelectorAll('button').length,
                            window: bar.dataset.pwWindow,
                            computedAt: bar.dataset.pwComputedAt,
                            overflowX: getComputedStyle(bar).overflowX,
                            scrollbarWidth: getComputedStyle(bar).scrollbarWidth,
                            webkitScrollbarDisplay: getComputedStyle(bar, '::-webkit-scrollbar').display,
                            overflows: bar.scrollWidth > bar.clientWidth,
                            reachesLast: (() => {
                              bar.scrollLeft = bar.scrollWidth;
                              const barBox = bar.getBoundingClientRect();
                              const lastBox = entries.at(-1).getBoundingClientRect();
                              return lastBox.right <= barBox.right + 1 && lastBox.left >= barBox.left - 1;
                            })(),
                          };
                        }"""
                    )

                    self.assertEqual(projection["order"], expected_brand_nicknames)
                    expected_series_order = [
                        nickname
                        for nickname in expected_brand_nicknames
                        if nickname in projection["seriesOrder"]
                    ]
                    self.assertEqual(projection["seriesOrder"], expected_series_order)
                    self.assertEqual(projection["legendOrder"], expected_series_order)
                    self.assertEqual(
                        projection["order"][:6],
                        ["llama", "deepseek", "qwen", "minimax", "moonshot_kimi", "ernie"],
                    )
                    self.assertEqual(projection["listItems"], len(expected_brand_nicknames))
                    self.assertEqual(projection["buttons"], len(expected_brand_nicknames))
                    self.assertEqual(projection["window"], "1")
                    self.assertRegex(projection["computedAt"], r"^\d{4}-\d{2}-\d{2}T")
                    self.assertEqual(projection["overflowX"], "auto")
                    self.assertTrue(projection["overflows"])
                    self.assertNotEqual(projection["scrollbarWidth"], "none")
                    self.assertNotEqual(projection["webkitScrollbarDisplay"], "none")
                    self.assertTrue(projection["reachesLast"])
                    zero = projection["details"]["pulse_absent"]
                    self.assertEqual(zero["text"], "0%")
                    self.assertEqual(zero["symbol"], "#icon-flat")
                    self.assertIn("flat 0 percent", zero["aria"])
                    for nickname in expected_brand_nicknames:
                        with self.subTest(nickname=nickname):
                            actual = projection["details"][nickname]
                            self.assertEqual(actual["pressed"], "false")
                            self.assertGreater(actual["width"], 0)
                            self.assertGreater(actual["height"], 0)
                    page.locator('[data-group="brands"]').click()
                    dropdown = page.locator("body > .filter-dropdown.is-portaled")
                    open_models = dropdown.locator(
                        '[data-tier-grid="open"] [data-pw-filter-group="brands"]'
                    ).evaluate_all("inputs => inputs.map(input => input.value)")
                    closed_models = dropdown.locator(
                        '[data-tier-grid="closed"] [data-pw-filter-group="brands"]'
                    ).evaluate_all("inputs => inputs.map(input => input.value)")
                    self.assertEqual(open_models, expected_series_order)
                    self.assertEqual(closed_models, ["gemini", "gpt", "claude", "grok"])
                    self.assertTrue(set(open_models).isdisjoint(closed_models))
                finally:
                    context.close()
            finally:
                browser.close()

    def test_mobile_pulse_remains_touch_scrollable_without_desktop_scrollbar(self) -> None:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = browser.new_context(
                    viewport={"width": 390, "height": 844},
                    timezone_id="Asia/Tokyo",
                )
                page = context.new_page()
                try:
                    page.goto(f"{self.live_server_url}/?locale=en", wait_until="networkidle")
                    pulse = page.locator("[data-pw-pulse]")
                    mobile_overflow = pulse.evaluate(
                        """bar => ({
                          overflowX: getComputedStyle(bar).overflowX,
                          scrollbarWidth: getComputedStyle(bar).scrollbarWidth,
                          webkitScrollbarDisplay: getComputedStyle(bar, '::-webkit-scrollbar').display,
                          overflows: bar.scrollWidth > bar.clientWidth,
                        })"""
                    )
                    self.assertEqual(mobile_overflow["overflowX"], "auto")
                    self.assertTrue(mobile_overflow["overflows"])
                    self.assertEqual(mobile_overflow["scrollbarWidth"], "none")
                    self.assertEqual(mobile_overflow["webkitScrollbarDisplay"], "none")
                finally:
                    context.close()
            finally:
                browser.close()

    def test_anonymous_feed_fixture_has_a_page_two_target(self) -> None:
        anonymous = Client(HTTP_HOST="localhost")
        root = anonymous.get("/", follow=True)
        self.assertEqual(root.status_code, 200)
        self.assertIn(self.fixture["replacement_id"].encode(), root.content)

        payload = self._feed_payload(limit=50)
        self.assertEqual(len(payload["rows"]), 50)
        self.assertTrue(payload["next_cursor"])
        first = payload["rows"][0]
        self._assert_row_contract(
            first,
            tweet_id=self.fixture["replacement_id"],
            tint="tint-pos-mixed",
        )

        second_page = self._feed_payload(limit=50, cursor=payload["next_cursor"])
        page_two = next(
            row for row in second_page["rows"]
            if row["tweet_id"] == self.fixture["page_two_id"]
        )
        self.assertEqual(page_two["tint_class"], "tint-neg-mixed")

        all_rows = self._feed_payload(limit=50, filters=json.dumps({"unsanctioned": "only"}))
        flagged = next(
            row for row in all_rows["rows"] if row["legacy_unsanctioned"]
        )
        self.assertFalse(flagged["unsanctioned"])
        self.assertTrue(flagged["legacy_unsanctioned"])

        # A saved empty assessment still has the historical parent-presence
        # meaning used by the feed filter and count view.
        PostUnsanctionedFlag.objects.create(
            post_id=self.fixture["replacement_id"], flags="[]", flag_set=[]
        )
        assessed_empty = next(
            row for row in self._feed_payload(
                limit=50, filters=json.dumps({"unsanctioned": "only"})
            )["rows"] if row["tweet_id"] == self.fixture["replacement_id"]
        )
        self.assertTrue(assessed_empty["legacy_unsanctioned"])

    def test_follower_lead_keeps_feed_bodies_aligned_across_all_bins(self) -> None:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = self._anonymous_context(browser)
                page = context.new_page()
                try:
                    page.goto(f"{self.live_server_url}/?locale=en", wait_until="networkidle")
                    geometry = page.locator(".feed-row[data-pw-feed-row]").evaluate_all(
                        """rows => rows.slice(0, 12).map((row) => {
                          const lead = row.querySelector('.follower-lead');
                          const glyph = row.querySelector('.follower-glyph .follower-icon');
                          const body = row.querySelector('.feed-main > .body');
                          return {
                            bin: [...lead.classList].find(name => name.startsWith('follower-bin-')),
                            leadWidth: lead.getBoundingClientRect().width,
                            // Cards sit in a grid, so measure the body from its own card edge.
                            bodyLeft: body.getBoundingClientRect().left - row.getBoundingClientRect().left,
                            glyphSize: glyph.getBoundingClientRect().width,
                            glyphSymbol: glyph.querySelector('use')?.getAttribute('href'),
                            count: row.querySelector('.follower-count').textContent.trim(),
                          };
                        })"""
                    )
                    self.assertGreaterEqual(len(geometry), 4)
                    self.assertEqual(len({row["leadWidth"] for row in geometry}), 1)
                    self.assertEqual(len({row["bodyLeft"] for row in geometry}), 1)
                    expected = {
                        "follower-bin-0-1k": (12, "#icon-followers-1"),
                        "follower-bin-1k-10k": (15, "#icon-followers-2"),
                        "follower-bin-10k-50k": (19, "#icon-followers-3"),
                        "follower-bin-50k-plus": (22, "#icon-followers-4"),
                    }
                    self.assertGreaterEqual(len({row["bin"] for row in geometry}), 3)
                    self.assertTrue(all(
                        (row["glyphSize"], row["glyphSymbol"]) == expected[row["bin"]]
                        for row in geometry
                    ))
                    self.assertTrue(all(row["count"] for row in geometry))
                finally:
                    context.close()
            finally:
                browser.close()

    def test_brand_scope_changes_display_tint_without_losing_classifications(self) -> None:
        target = self.fixture["brand_scope_id"]

        def matching_row(payload: dict[str, object]) -> dict[str, object] | None:
            return next(
                (row for row in payload["rows"] if row["tweet_id"] == target),
                None,
            )

        all_row = matching_row(self._feed_payload(limit=50))
        self.assertIsNotNone(all_row)
        self.assertEqual(all_row["sentiment_keys"], ["positive", "negative"])
        self.assertEqual(all_row["tint_class"], "tint-pos-neg")
        complete_classifications = all_row["classifications"]

        minimax_row = matching_row(
            self._feed_payload(limit=50, filters=json.dumps({"brands": ["minimax"]}))
        )
        self.assertIsNotNone(minimax_row)
        self.assertEqual(minimax_row["sentiment_keys"], ["positive"])
        self.assertEqual(minimax_row["tint_class"], "tint-positive")
        self.assertEqual(minimax_row["classifications"], complete_classifications)

        kimi_row = matching_row(
            self._feed_payload(limit=50, filters=json.dumps({"brands": ["moonshot_kimi"]}))
        )
        self.assertIsNotNone(kimi_row)
        self.assertEqual(kimi_row["sentiment_keys"], ["negative"])
        self.assertEqual(kimi_row["tint_class"], "tint-negative")
        self.assertEqual(kimi_row["classifications"], complete_classifications)

        reset_row = matching_row(
            self._feed_payload(limit=50, filters=json.dumps({"brands": "__all__"}))
        )
        self.assertEqual(reset_row["sentiment_keys"], ["positive", "negative"])
        self.assertEqual(reset_row["tint_class"], "tint-pos-neg")
        self.assertEqual(reset_row["classifications"], complete_classifications)

        excluded = matching_row(
            self._feed_payload(limit=50, filters=json.dumps({"brands": ["qwen"]}))
        )
        self.assertIsNone(excluded, "a non-associated brand must exclude the row")

    def test_feed_metadata_projection_has_a_bounded_query_count(self) -> None:
        from core.models import Account

        self._seed_account_geography_fixture()

        Account.objects.filter(author_id="v22-metadata-account-000").update(
            based_in_location=self.geolocation_fixture["US"]
        )
        Account.objects.filter(author_id="v22-metadata-account-001").update(
            based_in_location=self.geolocation_fixture["HK"]
        )
        Account.objects.filter(author_id="v22-metadata-account-002").update(
            based_in_location=self.geolocation_fixture["TW"]
        )
        Account.objects.filter(author_id="v22-metadata-account-003").update(
            based_in_location=self.geolocation_fixture["europe"]
        )
        Account.objects.filter(author_id="v22-metadata-account-004").update(
            based_in_location=self.geolocation_fixture["AX"]
        )
        with CaptureQueriesContext(connection) as full_queries:
            full_payload = self._feed_payload(
                limit=50,
                filters=json.dumps({"unsanctioned": "any"}),
            )
        self.assertEqual(len(full_payload["rows"]), 50)

        Post.objects.exclude(tweet_id=self.fixture["brand_scope_id"]).delete()
        with CaptureQueriesContext(connection) as single_queries:
            single_payload = self._feed_payload(
                limit=50,
                filters=json.dumps({"unsanctioned": "any"}),
            )
        self.assertEqual(len(single_payload["rows"]), 1)
        self.assertEqual(
            len(full_queries),
            len(single_queries),
            "metadata query shape must stay constant from one to 52 enriched rows",
        )
        self.assertLessEqual(
            len(full_queries),
            36,
            "52 mixed-source rows may add one bounded official-jobs query, never per-row lookups",
        )

    def test_feed_eligibility_query_keeps_request_latency_and_roundtrips_bounded(
        self,
    ) -> None:
        from contextlib import nullcontext
        from statistics import median
        from time import monotonic

        from django.db.models import Prefetch
        from django.utils import timezone

        from core.models import PostBrand
        from monitor.views import _get_feed_posts

        Post.objects.filter(tweet_id__startswith="v22-pulse-").delete()

        def baseline_get_feed_posts(
            window_days: int | None = None,
            brand_nickname: str | None = None,
            limit: int = 50,
        ):
            cutoff = (
                timezone.now() - timedelta(days=window_days)
                if window_days
                else None
            )
            queryset = Post.objects.select_related("author").prefetch_related(
                Prefetch(
                    "brands",
                    queryset=PostBrand.objects.select_related("brand"),
                )
            )
            if cutoff:
                queryset = queryset.filter(created_at__gte=cutoff)
            if brand_nickname:
                queryset = queryset.filter(
                    brands__brand__nickname=brand_nickname
                ).distinct()
            return queryset.order_by("-created_at")[:limit]

        client = Client(HTTP_HOST="localhost")

        def request_sample(*, baseline: bool) -> tuple[float, int]:
            patch_context = (
                patch(
                    "monitor.views._get_feed_posts",
                    side_effect=baseline_get_feed_posts,
                )
                if baseline
                else nullcontext()
            )
            with patch_context:
                started = monotonic()
                with CaptureQueriesContext(connection) as queries:
                    response = client.get("/feed/?limit=50")
                elapsed = monotonic() - started
            self.assertEqual(response.status_code, 200)
            self.assertEqual(len(response.json()["rows"]), 50)
            return elapsed, len(queries)

        request_sample(baseline=True)
        request_sample(baseline=False)
        baseline_samples = [request_sample(baseline=True) for _ in range(5)]
        candidate_samples = [request_sample(baseline=False) for _ in range(5)]
        baseline_times = [elapsed for elapsed, _ in baseline_samples]
        candidate_times = [elapsed for elapsed, _ in candidate_samples]
        baseline_roundtrips = [count for _, count in baseline_samples]
        candidate_roundtrips = [count for _, count in candidate_samples]
        baseline_median = median(baseline_times)
        candidate_median = median(candidate_times)
        allowed_median = baseline_median + max(baseline_median * 0.25, 0.05)
        baseline_plan = baseline_get_feed_posts(limit=500).explain()
        candidate_plan = _get_feed_posts(limit=500).explain()

        print(
            "FEED_ELIGIBILITY_BENCHMARK "
            + json.dumps(
                {
                    "baseline_seconds": baseline_times,
                    "candidate_seconds": candidate_times,
                    "baseline_median_seconds": baseline_median,
                    "candidate_median_seconds": candidate_median,
                    "allowed_median_seconds": allowed_median,
                    "baseline_roundtrips": baseline_roundtrips,
                    "candidate_roundtrips": candidate_roundtrips,
                    "baseline_plan": baseline_plan,
                    "candidate_plan": candidate_plan,
                },
                sort_keys=True,
            )
        )
        self.assertTrue(baseline_plan.strip())
        self.assertTrue(candidate_plan.strip())
        self.assertEqual(candidate_roundtrips, baseline_roundtrips)
        self.assertLessEqual(candidate_median, allowed_median)
        self.assertTrue(all(elapsed < 2 for elapsed in candidate_times))

    def test_anonymous_browser_refetch_and_page_two_append_paint_metadata(self) -> None:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = self._anonymous_context(browser)
                page = context.new_page()
                try:
                    page.goto(f"{self.live_server_url}/", wait_until="networkidle")
                    page.wait_for_function("() => window.pwFilter && document.querySelector('[data-pw-feed-body]')")
                    self._assert_visible_metadata(page, self.fixture["replacement_id"], "tint-pos-mixed")
                    self._assert_selected_taxonomy_glyphs(page)

                    with page.expect_response(lambda response: "/feed/?" in response.url and response.status == 200):
                        page.evaluate("() => document.dispatchEvent(new CustomEvent('pw:locale-change'))")
                    page.locator(f".feed-row[data-tweet-id='{self.fixture['replacement_id']}']").wait_for()
                    self._assert_visible_metadata(page, self.fixture["replacement_id"], "tint-pos-mixed")
                    self._assert_selected_taxonomy_glyphs(page)

                    sentinel = page.locator("[data-pw-feed-sentinel]")
                    page_two_locator = page.locator(f".feed-row[data-tweet-id='{self.fixture['page_two_id']}']")
                    for _ in range(3):
                        if page_two_locator.count() > 0:
                            break
                        with page.expect_response(lambda response: "/feed/?" in response.url and response.status == 200):
                            sentinel.scroll_into_view_if_needed()
                    page_two_locator.wait_for()
                    self._assert_visible_metadata(page, self.fixture["page_two_id"], "tint-neg-mixed")
                    self._assert_selected_taxonomy_glyphs(page)
                finally:
                    context.close()
            finally:
                browser.close()

    def test_browser_keeps_server_tint_when_response_marker_data_conflicts(self) -> None:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = self._anonymous_context(browser)
                page = context.new_page()
                try:
                    page.goto(f"{self.live_server_url}/", wait_until="networkidle")
                    intercepted = {"done": False}

                    def retain_server_tint(route) -> None:
                        response = route.fetch()
                        payload = response.json()
                        if not intercepted["done"] and payload.get("rows"):
                            payload["rows"][0]["sentiment_keys"] = ["negative"]
                            payload["rows"][0]["tint_class"] = "tint-pos-mixed"
                            intercepted["done"] = True
                        route.fulfill(response=response, json=payload)

                    page.route("**/feed/**", retain_server_tint)
                    with page.expect_response(lambda response: "/feed/?" in response.url and response.status == 200):
                        page.evaluate("() => document.dispatchEvent(new CustomEvent('pw:locale-change'))")
                    row = page.locator(f".feed-row[data-tweet-id='{self.fixture['replacement_id']}']")
                    row.wait_for()
                    self.assertEqual(row.get_attribute("data-sentiments"), "negative")
                    self.assertTrue(row.locator(".feed-row-shell").evaluate("element => element.classList.contains('tint-pos-mixed')"))
                    self.assertEqual(
                        row.locator("[data-sig-sentiment] use").get_attribute("href"),
                        "#icon-sentiment-negative",
                    )
                    self.assertTrue(intercepted["done"])
                finally:
                    context.close()
            finally:
                browser.close()

    def test_browser_brand_scope_transitions_gradient_to_solids_and_back(self) -> None:
        target = self.fixture["brand_scope_id"]
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = self._anonymous_context(browser)
                page = context.new_page()
                try:
                    page.goto(f"{self.live_server_url}/", wait_until="networkidle")
                    target_row = page.locator(f".feed-row[data-tweet-id='{target}']")
                    target_row.wait_for()
                    self.assertTrue(
                        target_row.locator(".feed-row-shell").evaluate(
                            "element => element.classList.contains('tint-pos-neg')"
                        )
                    )

                    complete_classifications = None
                    for brands, expected_tint, expected_sentiments in (
                        (["minimax"], "tint-positive", "positive"),
                        (["moonshot_kimi"], "tint-negative", "negative"),
                        ("__all__", "tint-pos-neg", "positive,negative"),
                    ):
                        with page.expect_response(
                            lambda response: "/feed/?" in response.url and response.status == 200
                        ) as response_info:
                            page.evaluate("brands => window.pwFilter.set('brands', brands)", brands)
                        payload = response_info.value.json()
                        payload_row = next(row for row in payload["rows"] if row["tweet_id"] == target)
                        if complete_classifications is None:
                            complete_classifications = payload_row["classifications"]
                        self.assertEqual(payload_row["classifications"], complete_classifications)
                        target_row = page.locator(f".feed-row[data-tweet-id='{target}']")
                        target_row.wait_for()
                        self.assertEqual(target_row.get_attribute("data-sentiments"), expected_sentiments)
                        self.assertEqual(target_row.get_attribute("data-tint"), expected_tint)
                        self.assertTrue(
                            target_row.locator(".feed-row-shell").evaluate(
                                "(element, tint) => element.classList.contains(tint)",
                                expected_tint,
                            )
                        )
                finally:
                    context.close()
            finally:
                browser.close()

    def test_valid_empty_renders_localized_state_and_then_recovers(self) -> None:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = self._anonymous_context(browser)
                page = context.new_page()
                try:
                    page.goto(f"{self.live_server_url}/?locale=en", wait_until="networkidle")
                    with page.expect_response(
                        lambda response: "/feed/?" in response.url and response.status == 200
                    ) as empty_response:
                        page.evaluate("() => window.pwFilter.set('brands', ['qwen'])")
                    self.assertEqual(empty_response.value.json()["rows"], [])
                    page.locator("[data-pw-feed-body] .muted-cell").wait_for()
                    self.assertEqual(
                        page.locator("[data-pw-feed-body] .muted-cell").inner_text(),
                        "no posts in window",
                    )
                    self.assertEqual(page.locator(".feed-row[data-pw-feed-row]").count(), 0)

                    with page.expect_response(
                        lambda response: "/feed/?" in response.url and response.status == 200
                    ):
                        page.evaluate("() => window.pwFilter.set('brands', ['moonshot_kimi'])")
                    page.locator(
                        f".feed-row[data-tweet-id='{self.fixture['replacement_id']}']"
                    ).wait_for()
                finally:
                    context.close()
            finally:
                browser.close()

    def test_stale_page_two_cannot_append_after_new_filter_replacement(self) -> None:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = self._anonymous_context(browser)
                page = context.new_page()
                try:
                    page.goto(f"{self.live_server_url}/", wait_until="networkidle")
                    page.evaluate(
                        """
                        () => {
                          const realFetch = window.fetch.bind(window);
                          const row = (id, tint, sentiment) => ({
                            tweet_id: id,
                            created_at: '2026-08-11T01:00:00+00:00',
                            created_at_iso: '2026-08-11T01:00:00+00:00',
                            text: id,
                            text_original: id,
                            text_translated: id,
                            text_en: id,
                            account: {handle: '@u4race'},
                            classifications: {},
                            sentiment_keys: [sentiment],
                            post_type_keys: [],
                            nat_cn: '',
                            nat_us: '',
                            tint_class: tint,
                          });
                          const response = (payload, status = 200) => Promise.resolve(new Response(
                            JSON.stringify(payload),
                            {status, headers: {'Content-Type': 'application/json'}}
                          ));
                          window.__u4OldStarted = false;
                          window.fetch = (input, options) => {
                            const url = new URL(String(input), window.location.origin);
                            if (url.pathname !== '/feed/') return realFetch(input, options);
                            const filters = JSON.parse(url.searchParams.get('filters') || '{}');
                            const brand = Array.isArray(filters.brands) ? filters.brands[0] : '';
                            if (url.searchParams.get('cursor') && !window.__u4OldStarted) {
                              window.__u4OldStarted = true;
                              return new Promise((resolve) => {
                                window.__u4ResolveOld = () => resolve(new Response(JSON.stringify({
                                  rows: [row('race-old-page', 'tint-negative', 'negative')],
                                  next_cursor: 'old-cursor',
                                  has_more: true,
                                }), {status: 200, headers: {'Content-Type': 'application/json'}}));
                              });
                            }
                            if (brand === 'qwen') return response({
                              rows: [row('race-new-filter', 'tint-positive', 'positive')],
                              next_cursor: null,
                              has_more: false,
                            });
                            if (brand === 'deepseek') return response({
                              rows: [row('race-retry', 'tint-mixed', 'mixed')],
                              next_cursor: null,
                              has_more: false,
                            });
                            return realFetch(input, options);
                          };
                        }
                        """
                    )
                    page.locator("[data-pw-feed-sentinel]").scroll_into_view_if_needed()
                    page.wait_for_function("() => window.__u4OldStarted")
                    page.evaluate(
                        """
                        () => document.dispatchEvent(new CustomEvent('pw:filter-change', {
                          detail: {filters: {...window.pwFilter.get(), brands: ['qwen']}}
                        }))
                        """
                    )
                    page.locator(".feed-row[data-tweet-id='race-new-filter']").wait_for()
                    page.evaluate("() => window.__u4ResolveOld()")
                    page.wait_for_timeout(100)
                    self.assertEqual(page.locator(".feed-row[data-tweet-id='race-old-page']").count(), 0)
                    self.assertEqual(page.locator(".feed-row[data-tweet-id='race-new-filter']").count(), 1)

                    page.evaluate(
                        """
                        () => document.dispatchEvent(new CustomEvent('pw:filter-change', {
                          detail: {filters: {...window.pwFilter.get(), brands: ['deepseek']}}
                        }))
                        """
                    )
                    page.locator(".feed-row[data-tweet-id='race-retry']").wait_for()
                finally:
                    context.close()
            finally:
                browser.close()

    def test_failed_and_malformed_replacements_preserve_rows_and_retry(self) -> None:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = self._anonymous_context(browser)
                page = context.new_page()
                try:
                    page.goto(f"{self.live_server_url}/?locale=en", wait_until="networkidle")
                    current_id = self.fixture["replacement_id"]
                    page.locator(f".feed-row[data-tweet-id='{current_id}']").wait_for()
                    page.evaluate(
                        """
                        () => {
                          const realFetch = window.fetch.bind(window);
                          const row = (id) => ({
                            tweet_id: id,
                            created_at: '2026-08-11T01:00:00+00:00',
                            created_at_iso: '2026-08-11T01:00:00+00:00',
                            text: id,
                            text_original: id,
                            text_translated: id,
                            text_en: id,
                            account: {handle: '@u4retry'},
                            classifications: {},
                            sentiment_keys: ['positive'],
                            post_type_keys: [],
                            nat_cn: '',
                            nat_us: '',
                            tint_class: 'tint-positive',
                          });
                          window.__u4FailureMode = null;
                          window.__u4RecoveryId = 'recovered';
                          window.fetch = (input, options) => {
                            const url = new URL(String(input), window.location.origin);
                            if (url.pathname !== '/feed/') return realFetch(input, options);
                            if (window.__u4FailureMode === 'http') {
                              return Promise.resolve(new Response('server failed', {status: 500}));
                            }
                            if (window.__u4FailureMode === 'malformed') {
                              return Promise.resolve(new Response(JSON.stringify({rows: null}), {
                                status: 200,
                                headers: {'Content-Type': 'application/json'},
                              }));
                            }
                            if (window.__u4FailureMode === 'network') {
                              return Promise.reject(new TypeError('offline'));
                            }
                            return Promise.resolve(new Response(JSON.stringify({
                              rows: [row(window.__u4RecoveryId)],
                              next_cursor: null,
                              has_more: false,
                            }), {status: 200, headers: {'Content-Type': 'application/json'}}));
                          };
                        }
                        """
                    )

                    for mode in ("http", "malformed", "network"):
                        page.evaluate("mode => { window.__u4FailureMode = mode; }", mode)
                        page.evaluate(
                            """
                            mode => document.dispatchEvent(new CustomEvent('pw:filter-change', {
                              detail: {filters: {...window.pwFilter.get(), brands: [mode]}}
                            }))
                            """,
                            mode,
                        )
                        page.wait_for_function(
                            """
                            () => {
                              const status = document.querySelector('[data-pw-feed-status]');
                              return status && !status.hidden && /refresh failed/i.test(status.textContent || '');
                            }
                            """
                        )
                        self.assertEqual(page.locator(f".feed-row[data-tweet-id='{current_id}']").count(), 1)

                        recovered_id = f"recovered-{mode}"
                        page.evaluate(
                            "([id]) => { window.__u4FailureMode = null; window.__u4RecoveryId = id; }",
                            [recovered_id],
                        )
                        page.evaluate(
                            """
                            () => document.dispatchEvent(new CustomEvent('pw:filter-change', {
                              detail: {filters: {...window.pwFilter.get(), brands: ['minimax']}}
                            }))
                            """
                        )
                        page.locator(f".feed-row[data-tweet-id='{recovered_id}']").wait_for()
                        self.assertTrue(page.locator("[data-pw-feed-status]").is_hidden())
                        current_id = recovered_id
                finally:
                    context.close()
            finally:
                browser.close()

    def test_terminal_completion_updates_the_visible_pending_row_on_first_page_refresh(self) -> None:
        from core.models import PostEnrichmentState

        ordered_posts = list(
            Post.objects.filter(unsanctioned_flags__isnull=True)
            .order_by("-created_at")[:3]
        )
        pending_post = ordered_posts[0]
        failed_post = ordered_posts[1]
        expected_fill = ordered_posts[2]
        PostEnrichmentState.objects.create(post=pending_post)
        PostEnrichmentState.objects.create(
            post=failed_post,
            translation_status=PostEnrichmentState.Status.FAILED,
            classification_status=PostEnrichmentState.Status.SUCCEEDED,
        )

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = self._anonymous_context(browser)
                context.add_init_script(
                    """
                    (() => {
                      const realSetInterval = window.setInterval.bind(window);
                      const realClearInterval = window.clearInterval.bind(window);
                      window.__feedEligibilityMinuteCallbacks = [];
                      window.__feedEligibilityIntervalDelays = [];
                      window.setInterval = (fn, delay, ...args) => {
                        window.__feedEligibilityIntervalDelays.push(delay);
                        if (delay === 60000) {
                          window.__feedEligibilityMinuteCallbacks.push(fn);
                          return -window.__feedEligibilityMinuteCallbacks.length;
                        }
                        return realSetInterval(fn, delay, ...args);
                      };
                      window.clearInterval = (id) => id < 0 ? undefined : realClearInterval(id);
                    })();
                    """
                )
                page = context.new_page()
                try:
                    page.goto(f"{self.live_server_url}/?locale=en", wait_until="networkidle")
                    rendered_ids = page.locator(
                        ".feed-row[data-tweet-id]"
                    ).evaluate_all("rows => rows.map(row => row.dataset.tweetId)")
                    self.assertEqual(
                        page.locator(
                            f".feed-row[data-tweet-id='{pending_post.tweet_id}']"
                        ).count(),
                        1,
                        rendered_ids,
                    )
                    self.assertEqual(
                        page.locator(
                            f".feed-row[data-tweet-id='{failed_post.tweet_id}']"
                        ).count(),
                        1,
                        rendered_ids,
                    )
                    self.assertEqual(
                        page.locator(
                            f".feed-row[data-tweet-id='{expected_fill.tweet_id}']"
                        ).count(),
                        1,
                        rendered_ids,
                    )
                    first_page = page.evaluate(
                        """async () => {
                          const response = await fetch('/feed/?limit=1');
                          if (!response.ok) throw new Error(`feed status ${response.status}`);
                          return response.json();
                        }"""
                    )
                    self.assertEqual(
                        [row["tweet_id"] for row in first_page["rows"]],
                        [pending_post.tweet_id],
                    )
                    callback_names = page.evaluate(
                        "() => window.__feedEligibilityMinuteCallbacks.map(fn => fn.name)"
                    )
                    self.assertIn("refreshFirstPage", callback_names)
                    self.assertIn(
                        60000,
                        page.evaluate(
                            "() => window.__feedEligibilityIntervalDelays"
                        ),
                    )

                    update_results: list[int] = []

                    def mark_terminal_complete() -> None:
                        from django.db import close_old_connections

                        close_old_connections()
                        try:
                            update_results.append(
                                PostEnrichmentState.objects.filter(
                                    post_id=pending_post.tweet_id
                                ).update(
                                    translation_status=PostEnrichmentState.Status.SUCCEEDED,
                                    classification_status=PostEnrichmentState.Status.SUCCEEDED,
                                )
                            )
                        finally:
                            close_old_connections()

                    update_thread = threading.Thread(target=mark_terminal_complete)
                    update_thread.start()
                    update_thread.join(timeout=5)
                    self.assertFalse(update_thread.is_alive())
                    self.assertEqual(update_results, [1])

                    with page.expect_response(
                        lambda response: "/feed/?" in response.url
                        and response.status == 200
                    ):
                        page.evaluate(
                            """async () => {
                              const refresh = window.__feedEligibilityMinuteCallbacks.find(
                                fn => fn.name === 'refreshFirstPage'
                              );
                              await refresh();
                            }"""
                        )
                    revealed = page.locator(
                        f".feed-row[data-tweet-id='{pending_post.tweet_id}']"
                    )
                    revealed.wait_for()
                    self.assertTrue(revealed.is_visible())
                    box = revealed.bounding_box()
                    self.assertIsNotNone(box)
                    self.assertGreater(box["width"], 0)
                    self.assertGreater(box["height"], 0)
                    self.assertEqual(
                        revealed.get_attribute("data-enrichment-status"), "succeeded"
                    )
                    self.assertEqual(
                        revealed.locator(
                            ".enrichment-status:not(.synthesis-status)"
                        ).count(),
                        1,
                    )
                    self.assertIn(
                        "Commentary pending",
                        revealed.locator(".enrichment-status:not(.synthesis-status)").get_attribute("data-pw-inspection"),
                    )
                    self.assertEqual(
                        page.locator(
                            f".feed-row[data-tweet-id='{failed_post.tweet_id}']"
                        ).count(),
                        1,
                    )
                finally:
                    context.close()
            finally:
                browser.close()

    def test_periodic_refresh_uses_the_shared_metadata_hydrator(self) -> None:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = self._anonymous_context(browser)
                context.add_init_script(
                    """
                    (() => {
                      const realSetInterval = window.setInterval.bind(window);
                      const realClearInterval = window.clearInterval.bind(window);
                      window.__u4MinuteCallbacks = [];
                      window.setInterval = (fn, delay, ...args) => {
                        if (delay === 60000) {
                          window.__u4MinuteCallbacks.push(fn);
                          return -window.__u4MinuteCallbacks.length;
                        }
                        return realSetInterval(fn, delay, ...args);
                      };
                      window.clearInterval = (id) => id < 0 ? undefined : realClearInterval(id);
                    })();
                    """
                )
                page = context.new_page()
                try:
                    page.goto(f"{self.live_server_url}/?locale=en", wait_until="networkidle")
                    callback_names = page.evaluate("() => window.__u4MinuteCallbacks.map(fn => fn.name)")
                    self.assertIn(
                        "refreshFirstPage",
                        callback_names,
                        "the feed interval must schedule its named shared refresh path",
                    )
                    page.evaluate(
                        """
                        () => {
                          const realFetch = window.fetch.bind(window);
                          window.fetch = (input, options) => {
                            const url = new URL(String(input), window.location.origin);
                            if (url.pathname !== '/feed/') return realFetch(input, options);
                            return Promise.resolve(new Response(JSON.stringify({
                              rows: [{
                                tweet_id: 'periodic-refresh-row',
                                created_at: '2026-08-11T01:00:00+00:00',
                                created_at_iso: '2026-08-11T01:00:00+00:00',
                                text: 'periodic refresh',
                                text_original: 'periodic refresh',
                                text_translated: 'periodic refresh',
                                text_en: 'periodic refresh',
                                account: {handle: '@u4refresh'},
                                classifications: {},
                                sentiment_keys: ['negative', 'mixed'],
                                post_type_keys: ['hands_on_usage'],
                                nat_cn: 'pro',
                                nat_us: 'mild_pro',
                                tint_class: 'tint-neg-mixed',
                              }],
                              next_cursor: null,
                              has_more: false,
                            }), {status: 200, headers: {'Content-Type': 'application/json'}}));
                          };
                          window.__u4MinuteCallbacks.find(fn => fn.name === 'refreshFirstPage')();
                        }
                        """
                    )
                    refreshed = page.locator(".feed-row[data-tweet-id='periodic-refresh-row']")
                    refreshed.wait_for()
                    self.assertEqual(refreshed.get_attribute("data-tint"), "tint-neg-mixed")
                    self.assertEqual(
                        refreshed.locator("[data-sig-sentiment] use").evaluate_all(
                            "nodes => nodes.map(node => node.getAttribute('href'))"
                        ),
                        ["#icon-sentiment-negative", "#icon-sentiment-mixed"],
                    )
                    self.assertEqual(
                        refreshed.locator("[data-sig-post-type] use").get_attribute("href"),
                        "#icon-hands-on-hammer",
                    )
                    self.assertTrue((refreshed.locator("[data-sig-nat]").text_content() or "").strip())
                finally:
                    context.close()
            finally:
                browser.close()
