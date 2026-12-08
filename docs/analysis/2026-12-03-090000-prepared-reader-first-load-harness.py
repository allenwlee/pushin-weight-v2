"""Reproduce the prepared-reader first-load measurement against a local fixture."""

import argparse
import csv
from datetime import datetime, timedelta
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import platform
from statistics import median
import subprocess
import sys
from urllib.parse import urlsplit
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
ANCHOR = datetime.fromisoformat("2026-12-03T04:00:00+00:00")
DB_PREFIX = "pw_prepared_reader_"
ROUTES = {
    "/": "Homepage",
    "/general/": "General",
    "/dashboard/each": "Dashboard Each",
    "/chatter/": "Chatter",
    "/pulse": "Pulse",
}
PROFILES = {"desktop": (1440, 900), "mobile": (390, 844)}
SEED_INPUTS = (
    "tests/each_performance_fixture.py",
    "tests/each_area_fixture.py",
    "tests/golden/v22_mockup_fixture.json",
    "tests/fixtures/ui_assurance/each-fixture.json",
    "tests/fixtures/general_feed_contract.json",
    "tests/test_chatter_pool_readers.py",
    "tests/test_original_content_consideration.py",
    "tests/test_pulse_readers.py",
)
MILESTONES = """
(() => {
  const visible = element => Boolean(element && element.getClientRects().length
    && element.checkVisibility({checkVisibilityCSS: true}));
  const readable = element => visible(element) && element.textContent.trim().length > 0;
  const chartHasData = selector => {
    const canvas = document.querySelector(selector);
    const chart = canvas && window.Chart?.getChart(canvas);
    return visible(canvas) && chart?.data.datasets.some(
      series => series.data.some(point => typeof point === 'number' && point > 0));
  };
  const panels = ['calendar', 'free', 'jobs', 'moving'];
  const panelReady = name => Array.from(document.querySelectorAll(
    `#${name} [data-post-id]`)).some(readable);
  const path = location.pathname;
  const tests = {
    '/': () => chartHasData('canvas.home-chart') &&
      Array.from(document.querySelectorAll('[data-pw-feed-row]')).some(readable),
    '/general/': () => panels.some(panelReady),
    '/dashboard/each': () => chartHasData('[data-each-canvas]'),
    '/chatter/': () => readable(document.querySelector('#chatter .editorial-story h3')) &&
      readable(document.querySelector('#chatter .editorial-story .editorial-body')),
    '/pulse': () => readable(document.querySelector('[data-pulse-event]')),
  };
  window.firstLoad = {useful: null, all: null};
  function observe() {
    if (window.firstLoad.useful === null && tests[path]?.()) {
      window.firstLoad.useful = 'painting';
      requestAnimationFrame(() => { window.firstLoad.useful = performance.now(); });
    }
    if (path === '/general/' && window.firstLoad.all === null && panels.every(panelReady)) {
      window.firstLoad.all = 'painting';
      requestAnimationFrame(() => { window.firstLoad.all = performance.now(); });
    }
    if (window.firstLoad.useful === null || (path === '/general/' && window.firstLoad.all === null)) {
      requestAnimationFrame(observe);
    }
  }
  requestAnimationFrame(observe);
})();
"""


def configure_fixture():
    url = urlsplit(os.environ.get("DATABASE_URL", ""))
    if (
        url.hostname != "127.0.0.1"
        or url.port != 55436
        or not url.path.removeprefix("/").startswith(DB_PREFIX)
    ):
        raise ValueError("Use a task-specific loopback PostgreSQL database on port 55436")
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "project.settings")
    os.environ.update(
        DEBUG="True", ORIGINAL_CONTENT_STORAGE="shared",
        STAFF_COLLECTION_NETWORK_ENABLED="false",
        ALLOWED_HOSTS="127.0.0.1,localhost",
        DJANGO_SECRET_KEY="prepared-reader-test-only",
        SECRET_KEY="prepared-reader-test-only",
    )


def seed():
    configure_fixture()
    import django
    django.setup()
    from core.models import Brand, Post, PostBrand
    from tests.each_performance_fixture import seed_each_performance_orm
    from tests.test_chatter_pool_readers import published
    from tests.test_pulse_readers import pending_release

    if Post.objects.exists():
        raise ValueError("Fixture seeding requires an empty test database")
    seed_each_performance_orm(now=ANCHOR)
    with patch("django.utils.timezone.now", return_value=ANCHOR):
        text = published("rest", "884290")
        release = pending_release("fixture-first-load-pulse", "Cedar Preview")
        # Ensure every selectable default Each brand has one in-window count.
        fixture_post = Post.objects.filter(tweet_id__startswith="u3-post-").order_by("-created_at").first()
        for brand in Brand.objects.all():
            PostBrand.objects.get_or_create(post=fixture_post, brand=brand)
        # The common oracle's latest post may sit inside the open five-minute bucket.
        Post.objects.filter(pk=fixture_post.pk).update(created_at=ANCHOR - timedelta(minutes=12))
    print(f"Fixture ready with {Post.objects.count()} posts, Chatter {text.headline!r}, Pulse {release.pk}")


def serve(port):
    configure_fixture()
    from django.core.wsgi import get_wsgi_application
    from django.utils import timezone
    from gunicorn.app.base import BaseApplication

    class FixtureApplication(BaseApplication):
        def load_config(self):
            self.cfg.set("bind", f"127.0.0.1:{port}")
            self.cfg.set("workers", 2)
            self.cfg.set("control_socket_disable", True)

        def load(self):
            app = get_wsgi_application()
            from tests.test_chatter_chain import chain_config
            from monitor.editorial import views
            cfg = chain_config().model_copy(update={"public_enabled": True})
            views.load_editorial_config = lambda: cfg
            return app

    with patch.object(timezone, "now", return_value=ANCHOR):
        FixtureApplication().run()


def measure(base, output, attempts, cache_state, assets_dir):
    origin = urlsplit(base)
    if origin.scheme != "http" or origin.hostname != "127.0.0.1" or not origin.port:
        raise ValueError("Measurement is restricted to a loopback test server")
    from playwright.sync_api import Error, sync_playwright
    from tests.ui_assurance.local_preview import PINNED_ASSETS, load_pinned_assets

    assets = load_pinned_assets(assets_dir)
    pinned = {asset.source_url: assets[asset.local_path] for asset in PINNED_ASSETS}
    output.mkdir(parents=True, exist_ok=False)
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    fixture_revision = sha256()
    for filename in (*SEED_INPUTS, str(Path(__file__).relative_to(ROOT))):
        fixture_revision.update((ROOT / filename).read_bytes())
    fields = ["page", "route", "profile", "attempt", "status", "ttfb_ms", "useful_ms",
              "all_components_ms", "failure"]
    rows = []
    with sync_playwright() as playwright, (output / "attempts.csv").open("w", newline="") as stream:
        browser = playwright.chromium.launch()
        metadata = {
            "revision": revision, "fixture_revision": fixture_revision.hexdigest(),
            "anchor": ANCHOR.isoformat(), "browser": browser.version, "host": platform.platform(),
            "profiles": PROFILES, "timezone": "Asia/Tokyo", "locale": "en",
            "network": "unthrottled loopback with pinned public scripts and other external requests blocked",
            "workload": "one fresh browser context at a time, no background arrival load",
            "workers": 2, "instances": 1, "attempts_per_cell": attempts,
            "cache_state": cache_state,
            "fixtures": SEED_INPUTS,
        }
        (output / "conditions.json").write_text(json.dumps(metadata, indent=2) + "\n")
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()

        def route_request(route):
            url = route.request.url
            if url in pinned:
                route.fulfill(content_type="application/javascript", body=pinned[url])
            elif url.startswith(base + "/"):
                route.continue_()
            else:
                route.abort()

        for attempt in range(1, attempts + 1):
            for route, name in ROUTES.items():
                for profile, (width, height) in PROFILES.items():
                    row = {"page": name, "route": route, "profile": profile, "attempt": attempt}
                    with browser.new_context(
                        viewport={"width": width, "height": height}, timezone_id="Asia/Tokyo", locale="en",
                        service_workers="block",
                    ) as context:
                        context.add_cookies([{"name": "locale", "value": "en", "url": base}])
                        context.add_init_script(MILESTONES)
                        context.route("**/*", route_request)
                        page = context.new_page()
                        page.clock.set_fixed_time(ANCHOR)
                        try:
                            response = page.goto(base + route, wait_until="commit", timeout=15_000)
                            row["status"] = response.status
                            row["ttfb_ms"] = response.request.timing["responseStart"]
                            if response.status != 200:
                                row["failure"] = f"HTTP {response.status}"
                            else:
                                page.wait_for_function("window.firstLoad?.useful > 0", timeout=10_000)
                                if route == "/general/":
                                    page.wait_for_function("window.firstLoad?.all > 0", timeout=10_000)
                        except Error as error:
                            row["failure"] = str(error).splitlines()[0]
                        if page.url.startswith(base):
                            try:
                                row.update(page.evaluate("""() => ({
                                    useful_ms: window.firstLoad?.useful ?? null,
                                    all_components_ms: window.firstLoad?.all ?? null,
                                })"""))
                            except Error as error:
                                row.setdefault("failure", str(error).splitlines()[0])
                    writer.writerow(row)
                    stream.flush()
                    rows.append(row)
                    print(name, profile, attempt, row.get("failure") or round(row["useful_ms"]), flush=True)
        browser.close()
    write_summary(output, rows, metadata)


def write_summary(output, rows, metadata):
    def stats(values):
        if not values:
            return "—"
        values = sorted(values)
        return f"{median(values):.1f} / {values[math.ceil(.75 * len(values)) - 1]:.1f}"

    lines = [
        "# Prepared reader first-load measurements", "",
        f"Revision `{metadata['revision']}`. Cache state: {metadata['cache_state']}.",
        "This single-instance fixture comparison measures first navigations. The concurrent launch workload is a separate acceptance run.",
        "", "[Raw attempts](attempts.csv) · [Conditions](conditions.json)", "",
        "| Page | Profile | Attempts | Failures | Timeouts | TTFB p50 / p75 (ms) | Useful p50 / p75 (ms) | All panels p50 / p75 (ms) |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for route, name in ROUTES.items():
        for profile in PROFILES:
            cell = [row for row in rows if row["route"] == route and row["profile"] == profile]
            failures = [row for row in cell if row.get("failure")]
            timeouts = sum("timeout" in row["failure"].lower() for row in failures)
            stats_cells = [
                stats([row[key] for row in cell if not row.get("failure") and row.get(key) is not None])
                for key in ("ttfb_ms", "useful_ms", "all_components_ms")
            ]
            lines.append(f"| {name} | {profile} | {len(cell)} | {len(failures)} | {timeouts} | {' | '.join(stats_cells)} |")
    (output / "README.md").write_text("\n".join(lines) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="command", required=True)
    subs.add_parser("seed")
    server = subs.add_parser("serve")
    server.add_argument("--port", type=int, required=True)
    runner = subs.add_parser("measure")
    runner.add_argument("base")
    runner.add_argument("output", type=Path)
    runner.add_argument("--attempts", type=int, default=20)
    runner.add_argument("--cache-state", required=True)
    runner.add_argument("--assets-dir", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "seed":
        seed()
    elif args.command == "serve":
        serve(args.port)
    else:
        measure(args.base, args.output, args.attempts, args.cache_state, args.assets_dir)
