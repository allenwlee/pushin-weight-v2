"""Real route, template, assets, and browser interaction for the each dashboard."""

from __future__ import annotations

from pathlib import Path

import pytest
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import override_settings
from playwright.sync_api import sync_playwright

from core.models import Brand
from monitor.views import _clear_home_pulse_cache
from tests.ui_assurance.local_preview import load_pinned_assets
from tests.v22_support import fixture_from_oracle, seed_real_home_orm

pytestmark = pytest.mark.requires_postgres


@override_settings(SECURE_SSL_REDIRECT=False)
class DashboardEachBrowserTests(StaticLiveServerTestCase):
    def setUp(self):
        super().setUp()
        seed_real_home_orm(fixture_from_oracle())
        from django.utils import timezone

        from tests.test_chart_harvest_coverage import record_harvest

        now = timezone.now()
        record_harvest(now, finished_at=now, staggered=False)
        Brand.objects.create(nickname="untracked-demo", display_name="Untracked Demo")
        _clear_home_pulse_cache()

    def test_role_chart_only_stacks_named_roles(self):
        from datetime import timedelta

        from django.utils import timezone

        from core.models import Account, BrandAccount, DataSource, Post, PostBrand, Role

        brand, _ = Brand.objects.get_or_create(nickname="llama", defaults={"display_name": "Meta"})
        source, _ = DataSource.objects.get_or_create(
            pk="x", defaults={"name": "X", "source_type": "social"},
        )
        at = timezone.now() - timedelta(days=4)
        for role, count in (("staff", 1), ("official", 2), ("community", 3), ("other", 94)):
            account = None
            if role != "other":
                Role.objects.get_or_create(key=role)
                account = Account.objects.create(data_source=source, author_id=f"role-plot-{role}")
                BrandAccount.objects.create(brand=brand, account=account, role_id=role)
            for index in range(count):
                post = Post.objects.create(tweet_id=f"role-plot-{role}-{index}", created_at=at, author=account)
                PostBrand.objects.create(post=post, brand=brand)

        projection = """() => {
          const chart = Chart.getChart(document.querySelector('[data-each-canvas]'));
          const index = chart.data.datasets.find(d => d.categoryKey === 'staff').data.findIndex(v => v > 0);
          return {values: Object.fromEntries(chart.data.datasets.map(d => [d.categoryKey, d.data[index]])),
                  max: chart.scales.y.max, width: chart.chartArea.width};
        }"""
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            for width, locale in ((1440, "en"), (390, "ja")):
                with self.subTest(width=width, locale=locale):
                    page = browser.new_page(viewport={"width": width, "height": 900},
                                            timezone_id="Asia/Tokyo")
                    response = page.goto(
                        f"{self.live_server_url}/dashboard/each?brand=llama&tab=role&window=30&locale={locale}"
                    )
                    self.assertEqual(response.status, 200)
                    page.wait_for_function("""() => {
                      const chart = window.Chart?.getChart(document.querySelector('[data-each-canvas]'));
                      return chart?.data.datasets.some(d => d.categoryKey === 'staff' && d.data.some(v => v > 0));
                    }""")
                    self.assertEqual(page.locator('[data-each-category="other"]').count(), 0)
                    percent = page.evaluate(projection)
                    self.assertEqual(percent["values"], {"staff": 1, "official": 2, "community": 3})
                    self.assertGreaterEqual(percent["max"], 6)
                    self.assertLess(percent["max"], 10)
                    self.assertGreater(percent["width"], 100)
                    page.locator('[data-each-mode="volume"]').check()
                    self.assertEqual(page.evaluate(projection)["values"], percent["values"])
                    page.close()
            browser.close()

    def test_meta_tab_switch_timing_with_normal_background_requests(self):
        import json
        from time import monotonic

        from core.models import Post, PostBrand

        meta, _ = Brand.objects.get_or_create(nickname="llama", defaults={"display_name": "Meta"})
        for post in Post.objects.order_by("tweet_id")[:12]:
            PostBrand.objects.get_or_create(post=post, brand=meta)
        assets = load_pinned_assets()
        timeline, timings = [], []
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = browser.new_context(viewport={"width": 1440, "height": 1000}, timezone_id="Asia/Tokyo")
                # Only external dependency bytes are pinned. Every runtime
                # feed/headline/demand request uses the real Django route.
                for url, key in (("https://unpkg.com/htmx.org@1.9.10", "/__bridgewright_assets/htmx-1.9.10.js"),
                                 ("https://unpkg.com/chart.js@4.4.0", "/__bridgewright_assets/chart-4.4.0.js")):
                    context.route(url, lambda route, _request=None, key=key: route.fulfill(status=200, content_type="application/javascript", body=assets[key]))
                page = context.new_page()
                page.on("request", lambda r: timeline.append({"event": "request", "url": r.url, "at": monotonic()}))
                page.on("response", lambda r: timeline.append({"event": "response", "url": r.url, "status": r.status, "at": monotonic()}))
                response = page.goto(f"{self.live_server_url}/dashboard/each?brand=llama&window=7&locale=en&tab=sentiment", wait_until="networkidle")
                self.assertEqual(response.status, 200)
                settled = """tab => {
                    const root=document.querySelector('[data-pw-each-chart]');
                    const face=root&&root.querySelector('.each-chart-face');
                    return root&&root.dataset.committedTab===tab&&
                      !root.querySelector('.each-chart-panel').hasAttribute('aria-busy')&&
                      !face.classList.contains('is-turning-in')&&!face.classList.contains('is-turning-out');
                }"""
                page.wait_for_function(settled, arg="sentiment")
                for _round in range(3):
                    for tab in ("post_types", "sentiment"):
                        started = monotonic()
                        with page.expect_response(lambda r, tab=tab: "/dashboard/each/chart/" in r.url and f"tab={tab}&" in r.url) as requested:
                            page.locator(f'[data-each-tab="{tab}"]').click()
                        self.assertEqual(requested.value.status, 200)
                        self.assertEqual(requested.value.json()["brand"], "llama")
                        self.assertGreater(sum(requested.value.json()["totals"]), 0)
                        page.wait_for_function(settled, arg=tab)
                        elapsed = monotonic()-started
                        timings.append({"tab": tab, "seconds": elapsed})
                        self.assertLess(elapsed, 5)
                self.assertEqual(len(timings), 6)
                self.assertEqual(sum(r["event"] == "request" and "/dashboard/each/chart/" in r["url"] for r in timeline), 7)
                self.assertEqual(sum(r["event"] == "request" and "/dashboard/each?" in r["url"] for r in timeline), 1)
                output = Path(__file__).resolve().parents[1] / ".pytest-tmp"
                output.mkdir(exist_ok=True)
                (output / "each-normal-background-timing.json").write_text(json.dumps({"timings": timings, "timeline": timeline, "scope": "Fixture functional timing; production-scale/public timing remains required"}, indent=2)+"\n")
            finally:
                browser.close()

    def test_tabs_and_pulse_keep_one_brand_with_visible_stacked_chart(self):
        assets = load_pinned_assets()
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = browser.new_context(
                    viewport={"width": 1280, "height": 900}, timezone_id="Asia/Tokyo"
                )
                context.route(
                    "https://unpkg.com/htmx.org@1.9.10",
                    lambda route: route.fulfill(
                        status=200,
                        content_type="application/javascript",
                        body=assets["/__bridgewright_assets/htmx-1.9.10.js"],
                    ),
                )
                context.route(
                    "https://unpkg.com/chart.js@4.4.0",
                    lambda route: route.fulfill(
                        status=200,
                        content_type="application/javascript",
                        body=assets["/__bridgewright_assets/chart-4.4.0.js"],
                    ),
                )
                page = context.new_page()
                errors = []
                initial_chart_requests = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.on("request", lambda request: initial_chart_requests.append(request.url)
                        if "/dashboard/each/chart/" in request.url else None)
                response = page.goto(
                    f"{self.live_server_url}/dashboard/each?brand=minimax&locale=en",
                    wait_until="networkidle",
                )
                self.assertEqual(response.status, 200)
                self.assertEqual(len(initial_chart_requests), 1)
                self.assertEqual(
                    page.locator('[data-pw-pulse-entry="untracked-demo"]').count(), 0
                )
                self.assertEqual(
                    page.locator('[data-pw-pulse-entry][aria-pressed="true"]').count(),
                    1,
                )
                self.assertEqual(
                    page.locator(
                        '[data-pw-pulse-entry][aria-pressed="true"]'
                    ).get_attribute("data-pw-pulse-entry"),
                    "minimax",
                )
                self.assertEqual(
                    page.locator("[data-pw-feed]").get_attribute("data-pw-brand-scope"),
                    "minimax",
                )
                self.assertEqual(
                    page.locator("[data-pw-each-chart]").get_attribute(
                        "data-counting-unit"
                    ),
                    "posts",
                )
                self.assertGreater(
                    page.locator("[data-each-canvas]").bounding_box()["width"], 100
                )
                self.assertGreater(
                    page.locator("[data-each-canvas]").bounding_box()["height"], 100
                )
                self.assertTrue(
                    page.evaluate(
                        "Chart.getChart(document.querySelector('[data-each-canvas]')).data.datasets.every(dataset => dataset.fill === 'stack')"
                    )
                )
                self.assertEqual(page.get_by_role("tab", name="Product").count(), 1)
                self.assertTrue(page.locator('[data-each-mode="percent"]').is_checked())
                self.assertTrue(page.evaluate("""() => {
                  const chart = Chart.getChart(document.querySelector('[data-each-canvas]'));
                  const columns = chart.data.labels.map((_, index) =>
                    chart.data.datasets.reduce((sum, dataset) => sum + (dataset.data[index] || 0), 0));
                  return chart.options.scales.y.max === 100 &&
                    columns.some(total => Math.abs(total - 100) < 0.001) &&
                    columns.every(total => total === 0 || Math.abs(total - 100) < 0.001);
                }"""))
                chart_requests = []
                page.on("request", lambda request: chart_requests.append(request.url)
                        if "/dashboard/each/chart/" in request.url else None)
                page.locator('[data-each-mode="volume"]').check()
                self.assertTrue(page.evaluate("""() => {
                  const chart = Chart.getChart(document.querySelector('[data-each-canvas]'));
                  return chart.options.scales.y.max === undefined &&
                    chart.data.datasets.every(dataset => dataset.data.every(value => Number.isInteger(value)));
                }"""))
                page.locator('[data-each-mode="percent"]').check()
                self.assertEqual(chart_requests, [])
                first_shot = (
                    Path(__file__).resolve().parents[1]
                    / ".pytest-tmp"
                    / "dashboard-each-initial.png"
                )
                first_shot.parent.mkdir(exist_ok=True)
                page.screenshot(path=str(first_shot), full_page=True)
                page.locator('[data-each-tab="post_types"]').click()
                page.wait_for_function(
                    "document.querySelector('[data-pw-each-chart]').dataset.countingUnit === 'label_assignments'"
                )
                self.assertTrue(page.locator('[data-each-mode="percent"]').is_checked())
                self.assertTrue(page.evaluate("""() => {
                  const chart = Chart.getChart(document.querySelector('[data-each-canvas]'));
                  return chart.options.scales.y.max === 100 &&
                    chart.data.labels.every((_, index) => {
                      const total = chart.data.datasets.reduce(
                        (sum, dataset) => sum + (dataset.data[index] || 0), 0);
                      return total === 0 || Math.abs(total - 100) < 0.001;
                    });
                }"""))
                self.assertEqual(
                    page.locator('[data-each-tab][aria-selected="true"]').count(), 1
                )
                page.locator('[data-pw-pulse-entry="qwen"]').click()
                page.wait_for_function(
                    "document.querySelector('[data-pw-each-chart]').dataset.selectedBrand === 'qwen'"
                )
                self.assertEqual(
                    page.locator("[data-pw-feed]").get_attribute("data-pw-brand-scope"),
                    "qwen",
                )
                self.assertEqual(
                    page.locator('[data-pw-pulse-entry][aria-pressed="true"]').count(),
                    1,
                )
                self.assertEqual(
                    page.locator('[data-each-tab="post_types"]').get_attribute(
                        "aria-selected"
                    ),
                    "true",
                )
                self.assertIn("tab=post_types", page.url)
                with page.expect_navigation():
                    page.locator('[data-pw-window-btn="7"]').click()
                self.assertEqual(
                    page.locator('[data-each-tab="post_types"]').get_attribute(
                        "aria-selected"
                    ),
                    "true",
                )
                self.assertEqual(
                    page.locator(
                        '[data-pw-pulse-entry][aria-pressed="true"]'
                    ).get_attribute("data-pw-pulse-entry"),
                    "qwen",
                )
                shot = (
                    Path(__file__).resolve().parents[1]
                    / ".pytest-tmp"
                    / "dashboard-each-desktop.png"
                )
                shot.parent.mkdir(exist_ok=True)
                page.screenshot(path=str(shot), full_page=True)
                page.set_viewport_size({"width": 390, "height": 844})
                self.assertLessEqual(
                    page.evaluate("document.documentElement.scrollWidth"), 390
                )
                self.assertGreater(
                    page.locator("[data-each-canvas]").bounding_box()["width"], 100
                )
                with page.expect_navigation():
                    page.locator('[data-pw-locale-btn="ja"]').click()
                self.assertEqual(page.locator("body").get_attribute("data-pw-locale"), "ja")
                self.assertEqual(page.get_by_role("radio", name="全体に占める割合").count(), 1)
                self.assertEqual(page.get_by_role("tab", name="製品").count(), 1)
                self.assertEqual(
                    page.locator('[data-each-tab="post_types"]').get_attribute("aria-selected"),
                    "true",
                )
                self.assertEqual(
                    page.locator('[data-pw-pulse-entry][aria-pressed="true"]').get_attribute("data-pw-pulse-entry"),
                    "qwen",
                )
                with page.expect_navigation():
                    page.locator('[data-pw-locale-btn="zh_cn"]').click()
                self.assertEqual(page.get_by_role("radio", name="占总量百分比").count(), 1)
                self.assertEqual(page.get_by_role("tab", name="产品").count(), 1)
                page.evaluate(
                    """() => {
                      const nativeFetch = window.fetch.bind(window);
                      window.__pendingEach = [];
                      window.fetch = (url, options) => {
                        if (!String(url).includes('/dashboard/each/chart/')) {
                          return nativeFetch(url, options);
                        }
                        return new Promise((resolve, reject) => {
                          nativeFetch(url, {credentials: 'same-origin'})
                            .then(response => window.__pendingEach.push({
                              brand: new URL(String(url), location.href).searchParams.get('brand'),
                              resolve: () => resolve(response)
                            }))
                            .catch(reject);
                        });
                      };
                      document.querySelector('[data-pw-pulse-entry="deepseek"]').click();
                      document.querySelector('[data-pw-pulse-entry="minimax"]').click();
                    }"""
                )
                page.wait_for_function("window.__pendingEach.length === 2")
                page.evaluate("window.__pendingEach.find(item => item.brand === 'minimax').resolve()")
                page.wait_for_function(
                    "document.querySelector('[data-pw-each-chart]').dataset.selectedBrand === 'minimax'"
                )
                page.evaluate("window.__pendingEach.find(item => item.brand === 'deepseek').resolve()")
                page.wait_for_timeout(100)
                self.assertEqual(
                    page.locator("[data-pw-each-chart]").get_attribute("data-selected-brand"),
                    "minimax",
                )
                self.assertEqual(
                    page.locator("[data-pw-feed]").get_attribute("data-pw-brand-scope"),
                    "minimax",
                )
                self.assertEqual(errors, [])
                context.close()
            finally:
                browser.close()


EACH_CHART_STATE = """() => {
  const chart = Chart.getChart(document.querySelector('[data-each-canvas]'));
  const x = chart.scales.x;
  const y = chart.scales.y;
  return {
    tab: document.querySelector('[data-each-tab][aria-selected="true"]').dataset.eachTab,
    yPosition: y.options.position,
    yBorder: y.options.border.display,
    yTicks: y.options.grid.drawTicks,
    yGrid: y.options.grid.drawOnChartArea,
    yLabels: y.ticks.map(t => t.label),
    gridDash: y.options.border.dash,
    yMax: chart.options.scales.y.max ?? null,
    tooltip: chart.options.plugins.tooltip.enabled !== false,
    datasets: chart.data.datasets.map((dataset) => ({
      label: dataset.label,
      color: String(dataset.borderColor).toLowerCase(),
      borderWidth: dataset.borderWidth,
      pointRadius: dataset.pointRadius,
      monotone: dataset.cubicInterpolationMode,
    })),
    labels: chart.data.labels.length,
    lastTick: x.ticks.length ? x.ticks[x.ticks.length - 1].value : null,
    lastTickText: x.ticks.length ? x.ticks[x.ticks.length - 1].label : null,
    tickCount: x.ticks.length,
    legend: [...document.querySelectorAll('[data-each-legend] > *')].map((node) => node.textContent.trim()),
  };
}"""

FIXED_COLORS = {
    "#8290a7": ("Unclassified", "Undetected"),
    "#25334b": ("Neutral", "Other", "No assigned topic", "No product signal"),
}


@override_settings(SECURE_SSL_REDIRECT=False)
class DashboardEachGeneralStyleBrowserTests(StaticLiveServerTestCase):
    def setUp(self):
        super().setUp()
        seed_real_home_orm(fixture_from_oracle())
        from django.utils import timezone

        from tests.test_chart_harvest_coverage import record_harvest

        now = timezone.now()
        record_harvest(now, finished_at=now, staggered=False)
        _clear_home_pulse_cache()

    def _context(self, browser):
        from tests.general_style_browser import open_page

        return open_page(browser, self.live_server_url).context

    def _wait_for_chart(self, page, tab=None):
        page.wait_for_function(
            """tab => {
              const canvas = document.querySelector('[data-each-canvas]');
              const chart = canvas && window.Chart && Chart.getChart(canvas);
              const selected = document.querySelector('[data-each-tab][aria-selected="true"]');
              const root = document.querySelector('[data-pw-each-chart]');
              return Boolean(chart && chart.data.datasets.length && (!tab ||
                selected.dataset.eachTab === tab) && root.dataset.committedTab === selected.dataset.eachTab &&
                !root.querySelector('.each-chart-panel').hasAttribute('aria-busy') &&
                !root.querySelector('.each-chart-face').classList.contains('is-turning-in') &&
                !root.querySelector('.each-chart-face').classList.contains('is-turning-out'));
            }""",
            arg=tab,
        )

    def test_sparse_one_day_uses_exact_hourly_areas_in_both_modes_and_locales(self):
        from datetime import datetime, timedelta
        from unittest.mock import patch

        from django.utils import timezone

        from core.classification_contract import (
            CONTRACT_VERSION,
            PROMPT_VERSION,
            TAXONOMY_VERSION,
        )
        from core.models import (
            Post,
            PostBrand,
            PostBrandClassificationState,
            PostBrandSignal,
            PostTypeKey,
        )

        Brand.objects.get_or_create(nickname='llama', defaults={'display_name': 'Meta Llama', 'accent_color': '#0089f4'})
        # Keep the same 24 hours while the browser visits each tab and locale.
        self.enterContext(patch("monitor.views._dashboard_now", return_value=timezone.now()))
        # Derive the request's real 24-hour coverage boundary; authored counts
        # below are the independent oracle, not values read from a live page.
        raw = self.client.get('/dashboard/each/chart/', {
            'brand': 'llama', 'tab': 'lang', 'window': 1, 'locale': 'en',
        }).json()
        self.assertEqual(len(raw['days']), 288)
        start = datetime.fromisoformat(raw['days'][0])
        PostBrand.objects.filter(brand_id='llama').delete()
        for key in ('releases_updates', 'opinions_reactions'):
            PostTypeKey.objects.get_or_create(key=key)
        # At each hour: one English release at minute0, nine Japanese opinions
        # at minute5. There are no posts in the other ten five-minute buckets.
        for hour in range(24):
            for ordinal in range(10):
                post = Post.objects.create(
                    tweet_id=f'each-hourly-{hour}-{ordinal}',
                    created_at=start + timedelta(hours=hour, minutes=0 if ordinal == 0 else 5, seconds=1),
                    lang_detected='en' if ordinal == 0 else 'ja',
                    text='Synthetic sparse chart post.',
                )
                PostBrand.objects.create(post=post, brand_id='llama')
                PostBrandClassificationState.objects.create(
                    post=post, brand_id='llama', contract_version=CONTRACT_VERSION,
                    taxonomy_version=TAXONOMY_VERSION, prompt_version=PROMPT_VERSION,
                    model='fixture', input_context_fingerprint=f'{hour * 10 + ordinal + 1:064x}',
                    outcome='classified', sentiment_id='positive',
                )
                PostBrandSignal.objects.create(
                    post=post, brand_id='llama', sentiment_id='positive',
                    post_type_id='releases_updates' if ordinal == 0 else 'opinions_reactions',
                )
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                for width, locale, note in (
                    (1440, 'en', '1-hour totals.'), (390, 'zh_cn', '每小时汇总。'),
                    (390, 'ja', '1時間ごとの集計。'),
                ):
                    context = self._context(browser)
                    page = context.new_page()
                    page.set_viewport_size({'width': width, 'height': 1000})
                    for tab, first, second in (
                        ('lang', 'en', 'ja'),
                        ('post_types', 'releases_updates', 'opinions_reactions'),
                    ):
                        with self.subTest(width=width, locale=locale, tab=tab):
                            with page.expect_response(lambda response: '/dashboard/each/chart/' in response.url and response.status == 200) as response:
                                page.goto(f'{self.live_server_url}/dashboard/each?brand=llama&tab={tab}&window=1&locale={locale}', wait_until='networkidle')
                            source = response.value.json()
                            self.assertEqual(len(source['days']), 288, 'The API retains raw five-minute precision')
                            self.assertEqual(sum(source['totals']), 240)
                            self.assertEqual(sum(source['series'][first]), 24)
                            self.assertEqual(sum(source['series'][second]), 216)
                            self._wait_for_chart(page, tab)
                            percent = page.evaluate("""() => {
                              const c=Chart.getChart(document.querySelector('[data-each-canvas]'));
                              return {length:c.data.labels.length, type:c.config.type,
                                entries:Object.fromEntries(c.data.datasets.map((d,i)=>[d.categoryKey,
                                  {values:d.data,segments:c.getDatasetMeta(i).dataset.segments.length,fill:d.fill}])),
                                lastTick:c.scales.x.ticks.at(-1).value};
                            }""")
                            self.assertEqual(percent['length'], 24, 'Sparse five-minute columns must become hourly area points')
                            self.assertEqual(page.locator('[data-each-bucket-note]').inner_text().strip(), note)
                            self.assertEqual(percent['type'], 'line')
                            self.assertTrue(all(item['fill'] == 'stack' for item in percent['entries'].values()))
                            self.assertEqual(percent['entries'][first]['values'], [10] * 24)
                            self.assertEqual(percent['entries'][second]['values'], [90] * 24)
                            self.assertEqual(percent['entries'][first]['segments'], 1)
                            self.assertEqual(percent['entries'][second]['segments'], 1)
                            self.assertEqual(percent['lastTick'], 23, 'The latest bucket stays on the time axis')
                            page.locator('[data-each-mode=volume]').check()
                            self._wait_for_chart(page, tab)
                            volume = page.evaluate("""() => Object.fromEntries(Chart.getChart(document.querySelector('[data-each-canvas]')).data.datasets.map(d=>[d.categoryKey,d.data]))""")
                            self.assertEqual(volume[first], [1] * 24)
                            self.assertEqual(volume[second], [9] * 24)
                            page.locator('[data-each-mode=percent]').check()
                            self._wait_for_chart(page, tab)
                            self.assertEqual(page.evaluate("Chart.getChart(document.querySelector('[data-each-canvas]')).data.labels.length"), 24)
                    context.close()
            finally:
                browser.close()

    def test_plot_height_and_left_legend_stay_fixed_for_every_tab_size_and_locale(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                for width in (1440, 390):
                    for locale in ('en', 'zh_cn', 'ja'):
                        context = self._context(browser)
                        page = context.new_page()
                        page.set_viewport_size({'width': width, 'height': 1000})
                        page.goto(f'{self.live_server_url}/dashboard/each?brand=deepseek&window=7&locale={locale}', wait_until='networkidle')
                        tabs = page.locator('[data-each-tab]')
                        for index in range(tabs.count()):
                            tab = tabs.nth(index).get_attribute('data-each-tab')
                            with self.subTest(width=width, locale=locale, tab=tab):
                                tabs.nth(index).click()
                                self._wait_for_chart(page, tab)
                                geometry = page.evaluate("""() => {
                                  const c=Chart.getChart(document.querySelector('[data-each-canvas]'));
                                  const r=c.canvas.getBoundingClientRect();
                                  return {height:r.height,top:r.top+c.chartArea.top,bottom:r.top+c.chartArea.bottom,
                                    rows:[...document.querySelectorAll('[data-each-category]')].map(b=>{
                                      const q=b.getBoundingClientRect(),label=b.querySelector('span');
                                      return {key:b.dataset.eachCategory,top:q.top,bottom:q.bottom,center:(q.top+q.bottom)/2,
                                        clipped:label.scrollWidth>label.clientWidth+1};
                                    }),keys:c.data.datasets.map(d=>d.categoryKey)};
                                }""")
                                self.assertAlmostEqual(geometry['height'], 420, delta=1)
                                self.assertEqual([row['key'] for row in geometry['rows']], geometry['keys'][::-1])
                                count = len(geometry['rows'])
                                for i, row in enumerate(geometry['rows']):
                                    expected = (geometry['top'] + geometry['bottom']) / 2 if count == 1 else geometry['top'] + i * (geometry['bottom'] - geometry['top']) / (count - 1)
                                    self.assertAlmostEqual(row['center'], expected, delta=1)
                                    self.assertFalse(row['clipped'])
                                    if i:
                                        self.assertLessEqual(geometry['rows'][i - 1]['bottom'], row['top'] + 1, f'Legend overlap: {width}/{locale}/{tab}')
                        context.close()
            finally:
                browser.close()

    def test_every_tab_uses_the_shared_axis_and_area_style(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = self._context(browser)
                page = context.new_page()
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.goto(
                    f"{self.live_server_url}/dashboard/each?brand=deepseek&locale=en&window=7",
                    wait_until="networkidle",
                )
                tabs = page.locator("[data-each-tab]")
                labels = [text.strip() for text in tabs.all_inner_texts()]
                self.assertIn("Language", labels)
                self.assertIn("3rd Party Brand Promotions", labels)
                for index in range(tabs.count()):
                    tab = tabs.nth(index).get_attribute("data-each-tab")
                    with self.subTest(tab=tab):
                        tabs.nth(index).click()
                        self._wait_for_chart(page, tab)
                        state = page.evaluate(EACH_CHART_STATE)
                        self.assertAlmostEqual(page.locator('[data-each-canvas]').bounding_box()['height'], 420, delta=1, msg='The plot height must stay fixed across category counts')
                        self.assertTrue(page.locator('[data-each-bucket-note]').is_hidden())
                        self.assertEqual(state["yPosition"], "right")
                        self.assertIs(state["yBorder"], False)
                        self.assertIs(state["yTicks"], False)
                        self.assertIs(state["yGrid"], True)
                        self.assertTrue(state["yLabels"])
                        self.assertEqual(state["gridDash"], [1, 3])
                        self.assertTrue(state["tooltip"], "the category tooltip stays")
                        for dataset in state["datasets"]:
                            self.assertEqual(dataset["borderWidth"], 2, dataset)
                            self.assertEqual(dataset["pointRadius"], 0, dataset)
                            self.assertEqual(dataset["monotone"], "monotone", dataset)
                            self.assertEqual(dataset["label"][:1], dataset["label"][:1].upper(), dataset)
                            for color, names in FIXED_COLORS.items():
                                if dataset["label"] in names:
                                    self.assertEqual(dataset["color"], color, dataset)
                        self.assertTrue(all(text[:1] == text[:1].upper() for text in state["legend"] if text), state["legend"])
                        # Percent mode caps the stack at 100; volume mode leaves it open.
                        if tab != "role":
                            self.assertEqual(state["yMax"], 100)
                        page.locator('[data-each-mode="volume"]').check()
                        self.assertIsNone(page.evaluate(EACH_CHART_STATE)["yMax"])
                        page.locator('[data-each-mode="percent"]').check()

                # The category tooltip still appears on hover.
                tabs.first.click()
                self._wait_for_chart(page)
                point = page.evaluate(
                    """() => {
                      const chart = Chart.getChart(document.querySelector('[data-each-canvas]'));
                      const rect = chart.canvas.getBoundingClientRect();
                      const last = chart.getDatasetMeta(0).data.at(-1);
                      return {x: rect.left + last.x - 2, y: rect.top + (chart.chartArea.top + chart.chartArea.bottom) / 2};
                    }"""
                )
                page.mouse.move(point["x"], point["y"])
                page.wait_for_function(
                    "() => Chart.getChart(document.querySelector('[data-each-canvas]')).tooltip.opacity > 0"
                )
                self.assertEqual(errors, [])
                context.close()
            finally:
                browser.close()

    def test_failed_tab_switch_names_the_retained_chart_in_notice_and_accessible_label(self):
        from tests.general_style_browser import open_page

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                for locale, old_label, requested_label in (
                    ("en", "Sentiment", "Product"),
                    ("zh_cn", "情绪", "产品"),
                    ("ja", "感情", "製品"),
                ):
                    with self.subTest(locale=locale):
                        run = open_page(browser, self.live_server_url, reduced_motion="reduce")
                        page = run.page
                        page.goto(
                            f"{self.live_server_url}/dashboard/each?brand=deepseek&locale={locale}&window=7",
                            wait_until="networkidle",
                        )
                        self._wait_for_chart(page, "sentiment")
                        previous_values = page.evaluate("""() => {
                          const chart = Chart.getChart(document.querySelector('[data-each-canvas]'));
                          window.__retainedEachChart = chart;
                          return chart.data.datasets.map(dataset => dataset.data);
                        }""")
                        button = page.locator("[data-each-category]").first
                        pinned = button.get_attribute("data-each-category")
                        button.click()
                        run.context.route(
                            "**/dashboard/each/chart/**",
                            lambda route: route.fulfill(
                                status=503,
                                content_type="application/json",
                                body='{"error":"chart_timeout"}',
                            ),
                        )
                        page.locator('[data-each-tab="product_labels"]').click()
                        page.wait_for_function("""() => {
                          const panel = document.querySelector('.each-chart-panel');
                          const status = document.querySelector('[data-each-status]');
                          return !panel.hasAttribute('aria-busy') && !status.hidden && status.textContent;
                        }""")
                        retained = page.evaluate("""() => {
                          const root = document.querySelector('[data-pw-each-chart]');
                          const chart = Chart.getChart(document.querySelector('[data-each-canvas]'));
                          return {
                            sameInstance: chart === window.__retainedEachChart,
                            committedTab: root.dataset.committedTab,
                            requestedTab: document.querySelector('[data-each-tab][aria-selected="true"]').dataset.eachTab,
                            notice: document.querySelector('[data-each-status]').textContent,
                            accessibleLabel: chart.canvas.getAttribute('aria-label'),
                            values: chart.data.datasets.map(dataset => dataset.data),
                            visible: chart.canvas.getBoundingClientRect().width > 0 && chart.canvas.getBoundingClientRect().height > 0
                          };
                        }""")
                        self.assertTrue(retained["sameInstance"])
                        self.assertTrue(retained["visible"])
                        self.assertEqual(retained["committedTab"], "sentiment")
                        self.assertEqual(retained["requestedTab"], "product_labels")
                        self.assertEqual(retained["values"], previous_values)
                        self.assertIn(old_label, retained["notice"])
                        self.assertNotIn(requested_label, retained["notice"])
                        self.assertIn(old_label, retained["accessibleLabel"])
                        self.assertNotIn(requested_label, retained["accessibleLabel"])
                        page.locator('[data-each-mode="volume"]').check()
                        self.assertEqual(
                            page.locator("[data-each-status]").inner_text(), retained["notice"]
                        )
                        self.assertIn(
                            old_label, page.locator("[data-each-canvas]").get_attribute("aria-label")
                        )
                        self.assertEqual(
                            page.locator(f'[data-each-category="{pinned}"]').get_attribute("aria-pressed"),
                            "true",
                        )
                        self.assertEqual(run.errors, [])
                        run.context.close()
            finally:
                browser.close()

    def test_left_legend_matches_stack_and_emphasis_across_tabs_modes_sizes_locales(self):
        import hashlib
        from itertools import permutations

        from tests.ui_assurance.each import (
            EVIDENCE_PATH,
            ROOT,
            RUNTIME_PATH,
            load_each_declaration,
            load_seed_manifest,
            runtime_identity,
            write_each_runtime,
        )

        # A failed or skipped run must never inherit a prior browser proof.
        RUNTIME_PATH.unlink(missing_ok=True)
        EVIDENCE_PATH.unlink(missing_ok=True)
        declaration = load_each_declaration()
        seed = load_seed_manifest()
        self.assertEqual(
            hashlib.sha256((ROOT / seed["base_fixture"]).read_bytes()).hexdigest(),
            seed["base_fixture_sha256"],
        )
        packet = {
            "schema_version": "pushinweight.each-browser/v1",
            "producer": "tests.test_dashboard_each_browser.DashboardEachGeneralStyleBrowserTests.test_left_legend_matches_stack_and_emphasis_across_tabs_modes_sizes_locales",
            "identity": runtime_identity(declaration),
            "cases": [], "errors": [], "external": [], "seed_post_count": 0,
        }
        from tests.each_area_fixture import seed_each_area_orm
        from tests.general_style_browser import open_page

        packet["seed_post_count"] = seed_each_area_orm(seed)
        self.assertEqual(packet["seed_post_count"], sum(seed["counts"]))
        expected_tabs = {
            "sentiment", "post_types", "lang", "role", "audience_topics",
            "geopolitical_modes", "product_labels", "untracked_brand_promotions",
        }
        output = Path(__file__).resolve().parents[1] / ".pytest-tmp"
        output.mkdir(exist_ok=True)
        geometry = """() => {
          const chart = Chart.getChart(document.querySelector('[data-each-canvas]'));
          const canvas = chart.canvas.getBoundingClientRect();
          const area = chart.chartArea;
          const buttons = [...document.querySelectorAll('[data-each-category]')];
          return {
            viewportWidth: innerWidth, locale: document.body.dataset.pwLocale,
            tab: document.querySelector('[data-each-tab][aria-selected="true"]').dataset.eachTab,
            mode: document.querySelector('[data-each-mode]:checked').dataset.eachMode,
            keys: chart.data.datasets.map(dataset => dataset.categoryKey),
            labels: chart.data.datasets.map(dataset => dataset.label),
            legend: buttons.map(button => ({
              key: button.dataset.eachCategory, text: button.textContent.trim(),
              top: button.getBoundingClientRect().top,
              bottom: button.getBoundingClientRect().bottom,
              center: (button.getBoundingClientRect().top + button.getBoundingClientRect().bottom) / 2,
              right: button.getBoundingClientRect().right,
              labelClipped: button.querySelector('span').scrollWidth > button.querySelector('span').clientWidth + 1
            })),
            plotTop: canvas.top + area.top, plotBottom: canvas.top + area.bottom,
            plotLeft: canvas.left + area.left, canvasWidth: canvas.width,
            visible: chart.data.datasets.every((_, index) => chart.isDatasetVisible(index)),
            values: chart.data.datasets.map(dataset => dataset.data),
            fills: chart.data.datasets.map(dataset => dataset.backgroundColor),
            pageOverflow: document.documentElement.scrollWidth - innerWidth,
            chartBusy: document.querySelector('.each-chart-panel').hasAttribute('aria-busy')
          };
        }"""
        emphasis_state = """() => {
          const chart = Chart.getChart(document.querySelector('[data-each-canvas]'));
          return {
            values: chart.data.datasets.map(dataset => dataset.data),
            visible: chart.data.datasets.every((_, index) => chart.isDatasetVisible(index)),
            fills: chart.data.datasets.map(dataset => dataset.backgroundColor),
            widths: chart.data.datasets.map(dataset => dataset.borderWidth),
            pinned: [...document.querySelectorAll('[data-each-category][aria-pressed="true"]')]
              .map(button => button.dataset.eachCategory)
          };
        }"""
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                run = open_page(
                    browser, self.live_server_url,
                    viewport={"width": 1440, "height": 960}, reduced_motion="reduce",
                )
                # The feed has its own 60-second refresh. Keep the chart's
                # zero-request assertion independent of that unrelated timer.
                run.context.add_init_script("""(() => {
                  const original = window.setInterval;
                  window.setInterval = function(callback, delay, ...args) {
                    if (delay === 60000 && callback.name === 'refreshFirstPage') return 0;
                    return original.call(this, callback, delay, ...args);
                  };
                })();""")
                page = run.page
                received = []
                requests = []
                page.on(
                    "response",
                    lambda response: received.append({"payload": response.json(), "url": response.url})
                    if "/dashboard/each/chart/" in response.url and response.status == 200
                    else None,
                )
                page.on(
                    "request",
                    lambda request: requests.append(request.url),
                )
                for locale in ("en", "zh_cn", "ja"):
                    response = page.goto(
                        f"{self.live_server_url}/dashboard/each?brand=deepseek&locale={locale}&window=7&timezone=Asia%2FTokyo",
                        wait_until="networkidle",
                    )
                    self.assertEqual(response.status, 200)
                    page.evaluate("() => document.fonts.ready")
                    self._wait_for_chart(page, "sentiment")
                    self.assertEqual(page.locator('.feed-row:not([data-synthesis-status="ready"])').count(), 0)
                    tab_keys = page.locator("[data-each-tab]").evaluate_all(
                        "buttons => buttons.map(button => button.dataset.eachTab)"
                    )
                    self.assertEqual(set(tab_keys), expected_tabs)
                    for width in (1440, 390):
                        page.set_viewport_size({"width": width, "height": 960})
                        for tab in tab_keys:
                            selected_tab = page.locator('[data-each-tab][aria-selected="true"]').get_attribute('data-each-tab')
                            if selected_tab != tab:
                                with page.expect_response(lambda response, tab=tab: '/dashboard/each/chart/' in response.url and f'tab={tab}&' in response.url) as requested:
                                    page.locator(f'[data-each-tab="{tab}"]').click()
                                source = requested.value.json()
                                source_url = requested.value.url
                            else:
                                received_source = next(item for item in reversed(received) if item['payload']['tab'] == tab)
                                source = received_source['payload']
                                source_url = received_source['url']
                            self._wait_for_chart(page, tab)
                            self.assertEqual(source["tab"], tab)
                            displayed = [entry for entry in source["entries"] if not (tab == "role" and entry["key"] == "other")]
                            expected_keys = [entry["key"] for entry in displayed]
                            expected_labels = [entry["label"] for entry in displayed]
                            for mode in ("percent", "volume"):
                                with self.subTest(locale=locale, width=width, tab=tab, mode=mode):
                                    page.locator(f'[data-each-mode="{mode}"]').check()
                                    page.mouse.move(1, 1)
                                    page.wait_for_function(
                                        """() => {
                                          const chart = Chart.getChart(document.querySelector('[data-each-canvas]'));
                                          return Math.abs(chart.width - chart.canvas.getBoundingClientRect().width) < 1 &&
                                            Math.abs(chart.height - chart.canvas.getBoundingClientRect().height) < 1;
                                        }"""
                                    )
                                    state = page.evaluate(geometry)
                                    self.assertFalse(state["chartBusy"])
                                    self.assertEqual(state["keys"], expected_keys)
                                    self.assertEqual(state["labels"], expected_labels)
                                    self.assertEqual(
                                        [item["key"] for item in state["legend"]], expected_keys[::-1]
                                    )
                                    self.assertEqual(
                                        [item["text"] for item in state["legend"]], expected_labels[::-1]
                                    )
                                    self.assertTrue(state["visible"])
                                    self.assertGreater(state["canvasWidth"], 100)
                                    self.assertLessEqual(state["pageOverflow"], 0)
                                    entries = state["legend"]
                                    self.assertGreater(len(entries), 1)
                                    for index, entry in enumerate(entries):
                                        expected_center = state["plotTop"] + index * (
                                            state["plotBottom"] - state["plotTop"]
                                        ) / (len(entries) - 1)
                                        self.assertAlmostEqual(
                                            entry["center"], expected_center, delta=1, msg=entry
                                        )
                                        self.assertFalse(entry["labelClipped"], entry)
                                        self.assertLessEqual(entry["right"], state["plotLeft"])
                                        if index:
                                            self.assertLessEqual(
                                                entries[index - 1]["bottom"], entry["top"] + 1,
                                                f"Overlapping legend labels: {entries[index - 1]} / {entry}",
                                            )
                                    if "__unclassified__" in expected_keys:
                                        self.assertEqual(entries[-1]["key"], "__unclassified__")
                                    sums = source["totals"] if tab == "role" else [
                                        sum(source["series"][key][index] for key in expected_keys)
                                        for index in range(len(source["days"]))
                                    ]
                                    self.assertEqual(len(sums), 7)
                                    self.assertTrue(all(total > 0 for total in sums), sums)
                                    self.assertTrue(all(
                                        sum(source["series"][key][index] > 0 for key in expected_keys) >= 2
                                        for index in range(7)
                                    ), f"A substantive multi-category area must span every day: {tab}")
                                    for index, key in enumerate(expected_keys):
                                        expected_values = [
                                            count if mode == "volume" else (count * 100 / total if total else None)
                                            for count, total in zip(source["series"][key], sums)
                                        ]
                                        self.assertEqual(state["values"][index], expected_values)

                                    # Move the actual pointer over a populated bucket, so Chart.js
                                    # creates its real tooltip through the normal interaction path.
                                    point = page.evaluate(
                                        """() => {
                                          const chart = Chart.getChart(document.querySelector('[data-each-canvas]'));
                                          const index = chart.data.labels.findIndex((_, i) =>
                                            chart.data.datasets.some(dataset => Number(dataset.data[i]) > 0));
                                          if (index < 0) return null;
                                          const rect = chart.canvas.getBoundingClientRect();
                                          return {
                                            x: rect.left + Math.max(chart.chartArea.left + 1,
                                              Math.min(chart.chartArea.right - 1, chart.scales.x.getPixelForValue(index))),
                                            y: rect.top + (chart.chartArea.top + chart.chartArea.bottom) / 2
                                          };
                                        }"""
                                    )
                                    self.assertIsNotNone(point, f"No populated tooltip bucket: {tab}")
                                    page.mouse.move(point["x"], point["y"])
                                    page.wait_for_function(
                                        """() => {
                                          const chart = Chart.getChart(document.querySelector('[data-each-canvas]'));
                                          return chart.tooltip.opacity > 0 &&
                                            chart.tooltip.dataPoints.length === chart.data.datasets.length;
                                        }"""
                                    )
                                    tooltip_keys = page.evaluate("""() => Chart.getChart(document.querySelector(
                                      '[data-each-canvas]')).tooltip.dataPoints.map(item => item.dataset.categoryKey)""")
                                    self.assertEqual(tooltip_keys, expected_keys[::-1])
                                    tooltip = page.evaluate("""() => {
                                      const tooltip = Chart.getChart(document.querySelector('[data-each-canvas]')).tooltip;
                                      return {index: tooltip.dataPoints[0].dataIndex,
                                        keys: tooltip.dataPoints.map(item => item.dataset.categoryKey),
                                        body: tooltip.body.map(item => item.lines), footer: tooltip.footer};
                                    }""")
                                    page.mouse.move(1, 1)
                                    request_count = len(requests)
                                    category = "bug" if "bug" in expected_keys else expected_keys[0]
                                    other = next(key for key in expected_keys if key != category)
                                    button = page.locator(f'[data-each-category="{category}"]')
                                    other_button = page.locator(f'[data-each-category="{other}"]')
                                    category_index = expected_keys.index(category)
                                    other_index = expected_keys.index(other)
                                    button.hover()
                                    hovered = page.evaluate(emphasis_state)
                                    self.assertTrue(hovered["fills"][category_index].endswith(",0.48)"))
                                    self.assertTrue(all(
                                        fill.endswith(",0.055)") for index, fill in enumerate(hovered["fills"])
                                        if index != category_index
                                    ))
                                    self.assertEqual(hovered["values"], state["values"])
                                    self.assertTrue(hovered["visible"])
                                    self.assertEqual(hovered["pinned"], [])
                                    page.mouse.move(1, 1)
                                    self.assertTrue(all(
                                        fill.endswith(",0.34)") for fill in page.evaluate(emphasis_state)["fills"]
                                    ))
                                    button.click()
                                    self.assertEqual(button.get_attribute("aria-pressed"), "true")
                                    other_button.hover()
                                    self.assertEqual(page.evaluate(emphasis_state)["widths"][other_index], 2.7)
                                    page.mouse.move(1, 1)
                                    self.assertEqual(page.evaluate(emphasis_state)["widths"][category_index], 2.7)
                                    redraw_mode = "volume" if mode == "percent" else "percent"
                                    page.locator(f'[data-each-mode="{redraw_mode}"]').check()
                                    self.assertEqual(button.get_attribute("aria-pressed"), "true")
                                    page.locator(f'[data-each-mode="{mode}"]').check()
                                    self.assertEqual(button.get_attribute("aria-pressed"), "true")
                                    button.click()
                                    self.assertEqual(button.get_attribute("aria-pressed"), "false")
                                    button.focus()
                                    button.press("Enter")
                                    self.assertTrue(button.evaluate("el => el.matches(':focus-visible')"))
                                    self.assertEqual(button.get_attribute("aria-pressed"), "true")
                                    button.press("Space")
                                    self.assertEqual(button.get_attribute("aria-pressed"), "false")
                                    page.mouse.move(1, 1)
                                    final = page.evaluate(emphasis_state)
                                    self.assertEqual(final["values"], state["values"])
                                    self.assertTrue(final["visible"])
                                    self.assertTrue(all(fill.endswith(",0.34)") for fill in final["fills"]))
                                    self.assertEqual(len(requests), request_count, requests[request_count:])
                                    # Save measured DOM/chart snapshots after real actions. The
                                    # separate Each adapter derives obligations from these traces.
                                    case = {
                                        "locale": locale, "width": width, "tab": tab, "mode": mode,
                                        "url": page.url, "source": source, "source_url": source_url, "geometry": state,
                                        "tooltip_keys": tooltip_keys, "tooltip": tooltip,
                                        "request_count": request_count, "traces": [],
                                    }
                                    def observe(category=category, other=other, request_count=request_count):
                                        observed = page.evaluate(emphasis_state)
                                        controls = page.evaluate("""() => ({
                                          pin: document.querySelector('[data-each-category][aria-pressed="true"]')?.dataset.eachCategory || null,
                                          hover: [...document.querySelectorAll('[data-each-category]')].find(el => el.matches(':hover'))?.dataset.eachCategory || null,
                                          mode: document.querySelector('[data-each-mode]:checked').dataset.eachMode
                                        })""")
                                        aliases = {None: "none", category: "first", other: "other"}
                                        observed["controls"] = {
                                            "pin": aliases[controls["pin"]],
                                            "hover": aliases[controls["hover"]],
                                            "mode": controls["mode"],
                                        }
                                        observed["request_count"] = len(requests)
                                        self.assertEqual(len(requests), request_count, requests[request_count:])
                                        return observed

                                    def move_hover(value, button=button, other_button=other_button):
                                        # Re-enter after click/redraw even when the pointer's
                                        # previous coordinates already fall on this button.
                                        page.mouse.move(1, 1)
                                        if value != "none":
                                            (button if value == "first" else other_button).hover()

                                    def apply(action, button=button, other_button=other_button,
                                              observe=observe, move_hover=move_hover):
                                        control, value = action.split(":", 1)
                                        before = observe()["controls"]
                                        if control == "hover":
                                            move_hover(value)
                                        elif control == "pin":
                                            page.mouse.move(1, 1)
                                            if before["pin"] != value:
                                                selected = before["pin"] if value == "none" else value
                                                (button if selected == "first" else other_button).click()
                                            elif value == "none":
                                                button.click()
                                                button.click()
                                            else:
                                                chosen = button if value == "first" else other_button
                                                chosen.click()
                                                chosen.click()
                                            move_hover(before["hover"])
                                        elif control == "mode":
                                            page.locator(f'[data-each-mode="{value}"]').check()
                                            move_hover(before["hover"])
                                        else:
                                            raise AssertionError(action)
                                        return {"action": action, "observed": observe()}

                                    trace = {"initial": observe(), "steps": []}
                                    for pin in ("none", "first", "other"):
                                        trace["steps"].append(apply(f"pin:{pin}"))
                                        for hover in ("none", "first", "other"):
                                            trace["steps"].append(apply(f"hover:{hover}"))
                                    for action in ("hover:none", "pin:none", "pin:first",
                                                   f"mode:{redraw_mode}", f"mode:{mode}", "pin:none"):
                                        trace["steps"].append(apply(action))
                                    case["traces"].append(trace)
                                    if not packet["cases"]:
                                        for actions in permutations(("pin:first", "hover:other", "hover:none")):
                                            apply("hover:none")
                                            apply("pin:none")
                                            ordered = {"initial": observe(), "steps": []}
                                            for action in actions:
                                                ordered["steps"].append(apply(action))
                                            case["traces"].append(ordered)
                                    apply("hover:none")
                                    apply("pin:none")
                                    packet["cases"].append(case)
                                    if locale == "en" and tab == "product_labels" and mode == "percent":
                                        page.locator("[data-pw-each-chart]").screenshot(
                                            path=str(output / f"dashboard-each-b-left-legend-{width}.png"),
                                        )
                                        button.hover()
                                        page.locator("[data-pw-each-chart]").screenshot(
                                            path=str(output / f"dashboard-each-b-bug-emphasis-{width}.png"),
                                        )
                                        page.mouse.move(1, 1)
                self.assertEqual(run.errors, [])
                self.assertEqual(run.external, [])
                packet["errors"] = list(run.errors)
                packet["external"] = list(run.external)
                write_each_runtime(declaration, packet)
                run.context.close()
            finally:
                browser.close()

    def test_language_chart_keeps_unspecified_chinese_separate_from_detected_scripts(self):
        from datetime import timedelta

        from django.utils import timezone

        from core.models import Post, PostBrand

        # This disposable database contains four DeepSeek language observations.
        PostBrand.objects.filter(brand_id="deepseek").delete()
        for number, (reported, detected) in enumerate((
            ("zh", None), ("zh-TW", None), ("zh", "zh-Hans"), ("zh", "zh-Hant"),
        )):
            post = Post.objects.create(tweet_id=f"script-chart-{number}", text="中文",
                                       created_at=timezone.now() - timedelta(hours=2),
                                       lang=reported, lang_detected=detected)
            PostBrand.objects.create(post=post, brand_id="deepseek")
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = self._context(browser)
                page = context.new_page()
                page.goto(f"{self.live_server_url}/dashboard/each?brand=deepseek&tab=lang&window=1&locale=en")
                page.locator('[data-each-category="zh"]').wait_for()
                page.locator('[data-each-mode="volume"]').check()
                chart_counts = page.evaluate("""() => Object.fromEntries(
                    Chart.getChart(document.querySelector('[data-each-canvas]')).data.datasets.map(
                        item => [item.categoryKey, item.data.reduce((sum, n) => sum + (n || 0), 0)]
                    ))""")
                self.assertEqual({k: chart_counts[k] for k in ("zh", "zh-hans", "other", "undetected")},
                                 {"zh": 2, "zh-hans": 1, "other": 1, "undetected": 0})
                context.close()
            finally:
                browser.close()

    def test_stale_harvest_does_not_freeze_the_axis_or_tooltip(self):
        from datetime import datetime, timedelta
        from unittest.mock import patch
        from zoneinfo import ZoneInfo

        from core.models import Post, PostBrand

        baseline = self.client.get('/dashboard/each/chart/', {
            'brand': 'deepseek', 'tab': 'lang', 'window': 1, 'locale': 'en',
        }).json()
        self.assertEqual(len(baseline['days']), 288)
        harvest_end = datetime.fromisoformat(baseline['days'][-1]) + timedelta(minutes=5)
        post = Post.objects.create(tweet_id='partial-hour-last-post', created_at=harvest_end - timedelta(minutes=1), lang_detected='en', text='Synthetic last covered post.')
        PostBrand.objects.create(post=post, brand_id='deepseek')
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                for lag in (5, 10):
                    now = harvest_end + timedelta(minutes=lag)
                    with patch('monitor.views._dashboard_now', return_value=now):
                        context = self._context(browser)
                        page = context.new_page()
                        with page.expect_response(lambda response: '/dashboard/each/chart/' in response.url and response.status == 200) as response:
                            page.goto(f'{self.live_server_url}/dashboard/each?brand=deepseek&tab=lang&window=1&locale=en', wait_until='networkidle')
                        source = response.value.json()
                        self.assertEqual(len(source['days']), 288)
                        actual_end = datetime.fromisoformat(source['days'][-1]) + timedelta(minutes=5)
                        self.assertEqual(actual_end, now)
                        local_end = now.astimezone(ZoneInfo('Asia/Tokyo'))
                        expected_clock = f"{local_end.hour % 12 or 12}:{local_end.minute:02d}{'am' if local_end.hour < 12 else 'pm'}"
                        for mode in ('percent', 'volume', 'percent'):
                            with self.subTest(lag=lag, mode=mode):
                                page.locator(f'[data-each-mode={mode}]').check()
                                self._wait_for_chart(page, 'lang')
                                state = page.evaluate(EACH_CHART_STATE)
                                self.assertEqual(state['labels'], 24)
                                self.assertEqual(state['lastTickText'], expected_clock, 'Axis follows the current closed boundary even when harvest is stale')
                                title = page.evaluate("""() => {
                                  const c=Chart.getChart(document.querySelector('[data-each-canvas]'));
                                  const datasetIndex=c.data.datasets.findIndex(d=>d.categoryKey==='en');
                                  const index=c.data.labels.length-1, point=c.getDatasetMeta(datasetIndex).data[index];
                                  c.tooltip.setActiveElements([{datasetIndex,index}],{x:point.x,y:point.y});
                                  c.update('none');return c.tooltip.title;
                                }""")
                                self.assertTrue(title[0].endswith(' – ' + expected_clock))
                        context.close()
            finally:
                browser.close()

    def test_newest_tick_is_kept_in_every_window_and_language(self):
        from datetime import datetime, timedelta
        from zoneinfo import ZoneInfo

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = self._context(browser)
                page = context.new_page()
                fetched = []
                page.on(
                    "response",
                    lambda response: fetched.append(response.json())
                    if "/dashboard/each/chart/" in response.url and response.status == 200
                    else None,
                )
                for locale in ("en", "zh_cn"):
                    for window in (1, 7, 30, 365):
                        with self.subTest(locale=locale, window=window):
                            fetched.clear()
                            page.goto(
                                f"{self.live_server_url}/dashboard/each?brand=deepseek&locale={locale}&window={window}",
                                wait_until="networkidle",
                            )
                            self._wait_for_chart(page)
                            state = page.evaluate(EACH_CHART_STATE)
                            days = (
                                fetched[-1]["days"]
                                if fetched
                                else page.evaluate(
                                    "() => JSON.parse(document.getElementById('each-initial-chart').textContent).days"
                                )
                            )
                            display_days = days[::12] if window == 1 else days
                            self.assertEqual(len(display_days), state["labels"])
                            # Date axes end on the latest day; the 365-day axis labels month
                            # starts, so its newest tick is the latest month start.
                            newest = (
                                max(index for index, day in enumerate(days) if day.endswith("-01"))
                                if window == 365
                                else len(display_days) - 1
                            )
                            self.assertEqual(state["lastTick"], newest)
                            self.assertGreaterEqual(state["tickCount"], 2)
                            if window == 1:
                                self.assertEqual(len(days), 288, 'Raw API precision is preserved')
                                end = (datetime.fromisoformat(days[-1]) + timedelta(minutes=5)).astimezone(ZoneInfo('Asia/Tokyo'))
                                expected_clock = (
                                    f"{end.hour % 12 or 12}:{end.minute:02d}{'am' if end.hour < 12 else 'pm'}"
                                    if locale == 'en' else f'{end.hour:02d}:{end.minute:02d}'
                                )
                                self.assertEqual(state['lastTickText'], expected_clock, 'Hourly display must retain the exact latest harvest boundary')
                                self.assertLessEqual(state["tickCount"], 8)
                context.close()
            finally:
                browser.close()

    def test_tab_labels_are_localized(self):
        expected = {
            "zh_cn": ("语言", "第三方品牌推广"),
            "ja": ("言語", "サードパーティのブランドプロモーション"),
        }
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = self._context(browser)
                page = context.new_page()
                for locale, labels in expected.items():
                    page.goto(
                        f"{self.live_server_url}/dashboard/each?brand=deepseek&locale={locale}",
                        wait_until="networkidle",
                    )
                    texts = [text.strip() for text in page.locator("[data-each-tab]").all_inner_texts()]
                    for label in labels:
                        self.assertIn(label, texts)
                context.close()
            finally:
                browser.close()
