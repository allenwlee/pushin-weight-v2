"""Run the prepared-reader launch workload against isolated loopback services."""

import argparse
import asyncio
import csv
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import importlib.util
import json
import math
from pathlib import Path
import platform
import socket
from statistics import median
import subprocess
import sys
from time import monotonic, perf_counter, time
from unittest.mock import patch
from urllib.parse import urlsplit


FIRST_LOAD = Path(__file__).with_name("2026-12-03-090000-prepared-reader-first-load-harness.py")
spec = importlib.util.spec_from_file_location("first_load", FIRST_LOAD)
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)
CYCLE_AT = fixture.ANCHOR + timedelta(minutes=15)
ARRIVAL_INTERVAL = 6
TABS = 50
ROUTES = ("/", "/general/")
POLL_ROUTES = {"/feed/", "/chart/", "/chart.html"}
REPLAY_POSTS = 200
DIRECT_WRITE_AT = 120
MAINTENANCE_AT = 420


def loopback_origin(raw):
    target = urlsplit(raw)
    if target.scheme != "http" or target.hostname != "127.0.0.1" or not target.port:
        raise ValueError("Use an HTTP loopback origin on a task-owned port")
    if (target.path, target.query, target.fragment, target.username) != ("", "", "", None):
        raise ValueError("Pass an origin without path, query, fragment or credentials")
    return raw


def fixture_clock(clock_file):
    started_at = float(clock_file.read_text()) if clock_file.exists() else None
    elapsed = max(time() - started_at, 0) if started_at is not None else 0
    return CYCLE_AT + timedelta(seconds=elapsed)


def configure_server(stack, clock_file):
    fixture.configure_fixture()
    import os

    for name in ("PREPARED_READER_CACHE_URL", "REDIS_URL"):
        if url := os.environ.get(name):
            cache = urlsplit(url)
            if cache.hostname != "127.0.0.1" or not cache.port:
                raise ValueError(f"{name} must use a task-owned loopback service")

    # The fixture never makes an outbound call, including from an app-side
    # resolver. The browser separately aborts non-fixture resource requests.
    resolver = socket.getaddrinfo

    def local_only(host, *args, **kwargs):
        if host not in (None, "127.0.0.1", "::1", "localhost"):
            raise OSError("Outbound DNS is disabled in prepared-reader load verification")
        return resolver(host, *args, **kwargs)

    from django.utils import timezone

    stack.enter_context(patch.object(socket, "getaddrinfo", local_only))
    stack.enter_context(patch.object(timezone, "now", side_effect=lambda: fixture_clock(clock_file)))


def serve(port, clock_file, metrics_dir):
    from contextlib import ExitStack
    from contextvars import ContextVar
    from django.core.wsgi import get_wsgi_application
    from django.db.backends.utils import CursorWrapper
    from gunicorn.app.base import BaseApplication

    current = ContextVar("current_request_sql", default=None)
    original_execute = CursorWrapper.execute

    def execute(wrapper, *args, **kwargs):
        sample = current.get()
        if sample is None:
            return original_execute(wrapper, *args, **kwargs)
        started = perf_counter()
        try:
            return original_execute(wrapper, *args, **kwargs)
        finally:
            sample[0] += 1
            sample[1] += (perf_counter() - started) * 1_000

    class FixtureApplication(BaseApplication):
        def load_config(self):
            self.cfg.set("bind", f"127.0.0.1:{port}")
            self.cfg.set("workers", 1)
            self.cfg.set("control_socket_disable", True)
            self.cfg.set("timeout", 20)

        def load(self):
            import os

            app = get_wsgi_application()
            from monitor.editorial import views
            from tests.test_chatter_chain import chain_config

            cfg = chain_config().model_copy(update={"public_enabled": True})
            views.load_editorial_config = lambda: cfg
            metrics_path = metrics_dir / f"worker-{port}-{os.getpid()}.jsonl"

            def measured_app(environ, start_response):
                path = environ["PATH_INFO"]
                if path not in (*ROUTES, *POLL_ROUTES):
                    return app(environ, start_response)

                timing = [0, 0.0]
                token = current.set(timing)
                started = perf_counter()
                status = ""

                def record_status(value, headers, exc_info=None):
                    nonlocal status
                    status = value
                    return start_response(value, headers, exc_info)

                try:
                    return app(environ, record_status)
                finally:
                    current.reset(token)
                    result = {
                        "path": path, "status": status, "at": time(), "instance_port": port,
                        "sql_calls_request_thread": timing[0],
                        "sql_ms_request_thread": timing[1],
                        "server_ms": (perf_counter() - started) * 1_000,
                    }
                    with metrics_path.open("a") as stream:
                        stream.write(json.dumps(result) + "\n")

            return measured_app

    with ExitStack() as stack:
        configure_server(stack, clock_file)
        stack.enter_context(patch.object(CursorWrapper, "execute", execute))
        metrics_dir.mkdir(parents=True, exist_ok=True)
        FixtureApplication().run()


def replay(clock_file, event):
    from contextlib import ExitStack

    with ExitStack() as stack:
        configure_server(stack, clock_file)
        import django
        django.setup()

        if event in ("prime", "maintenance"):
            from django.core.management import call_command

            call_command("refresh_home_counts")
            return
        from django.db import transaction
        from core.models import Brand, Post, PostBrand
        from tests.general_helpers import classified_post, saved_commentary
        from tests.test_chart_harvest_coverage import record_harvest

        with transaction.atomic():
            brands = list(Brand.objects.filter(is_sentinel=False).order_by("pk"))
            rows = [
                Post(
                    tweet_id=f"prepared-replay-{index:03d}",
                    created_at=CYCLE_AT - timedelta(seconds=30 + index * 3),
                    text=f"Representative harvest write {index}.",
                    text_en=f"Representative harvest write {index}.",
                    commentary_en=f"Saved explanation {index}.",
                    author_handle="fixture_author",
                    lang="en",
                    lang_detected="en",
                )
                for index in range(REPLAY_POSTS)
            ]
            Post.objects.bulk_create(rows)
            PostBrand.objects.bulk_create([
                PostBrand(post=post, brand=brands[index % len(brands)])
                for index, post in enumerate(rows)
            ])
            for index in range(8):
                post = classified_post(f"prepared-replay-job-{index:02d}", age=index + 1)
                saved_commentary(post)
            run = record_harvest(CYCLE_AT, finished_at=fixture_clock(clock_file), staggered=False)
        print(json.dumps({"run_id": str(run.pk), "posts": len(rows) + 8}))


async def run_replay(output, clock_file, event):
    started = perf_counter()
    process = await asyncio.create_subprocess_exec(
        sys.executable, str(Path(__file__).resolve()), "replay",
        "--clock", str(clock_file), event,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=120)
    except TimeoutError:
        process.kill()
        await process.wait()
        raise
    (output / f"{event}.json").write_text(json.dumps({
        "exit_code": process.returncode,
        "duration_ms": (perf_counter() - started) * 1_000,
        "stdout": stdout.decode(),
        "stderr": stderr.decode(),
    }, indent=2) + "\n")
    if process.returncode:
        raise RuntimeError(f"Replay failed. See {event}.json")


async def measure(args):
    from playwright.async_api import Error, async_playwright
    from tests.ui_assurance.local_preview import PINNED_ASSETS, load_pinned_assets

    fixtures = load_pinned_assets(args.assets_dir)
    pinned = {asset.source_url: fixtures[asset.local_path] for asset in PINNED_ASSETS}
    args.output.mkdir(parents=True, exist_ok=False)
    if args.clock.exists():
        raise ValueError("Pass a fresh task-owned clock path")
    active = []
    rows = []
    timing = None
    browser_epoch = None
    end = None
    fields = ("kind", "route", "profile", "id", "instance", "elapsed_seconds", "status",
              "ttfb_ms", "useful_ms", "all_components_ms", "visible", "failure")
    with (args.output / "attempts.csv").open("w", newline="") as attempts_stream, (
        args.output / "polls.jsonl"
    ).open("w") as poll_stream:
        writer = csv.DictWriter(attempts_stream, fieldnames=fields)
        writer.writeheader()

        def save_row(row):
            writer.writerow(row)
            attempts_stream.flush()
            rows.append(row)

        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(args=[
                "--disable-background-timer-throttling",
                "--disable-renderer-backgrounding",
                "--disable-backgrounding-occluded-windows",
            ])
            metadata = {
                "revision": args.revision,
                "browser": browser.version,
                "host": platform.platform(),
                "profiles": fixture.PROFILES,
                "anchor": CYCLE_AT.isoformat(),
                "fixtures": [*fixture.SEED_INPUTS, FIRST_LOAD.name],
                "harness_source_digest": sha256(Path(__file__).read_bytes() + FIRST_LOAD.read_bytes()).hexdigest(),
                "network": "unthrottled loopback with pinned scripts and other external browser requests blocked",
                "animation": "reduced motion for all contexts to limit benchmark host rendering work",
                "instance_origins": args.origin,
                "workers_each": 1,
                "standing_homepage_tabs": args.tabs,
                "arrival_interval_seconds": ARRIVAL_INTERVAL,
                "duration_seconds": args.minutes * 60,
                "cache_state": args.cache_state,
                "replay": ({"harvest_at_seconds": DIRECT_WRITE_AT, "posts": REPLAY_POSTS + 8,
                            "maintenance_at_seconds": MAINTENANCE_AT} if not args.smoke else None),
                "provider_calls": "disabled for both server-side transport and browser requests",
            }
            (args.output / "conditions.json").write_text(json.dumps(metadata, indent=2) + "\n")

            async def visit(index, *, standing):
                route = "/" if standing else ROUTES[(index // 2) % len(ROUTES)]
                profile = tuple(fixture.PROFILES)[index % len(fixture.PROFILES)]
                width, height = fixture.PROFILES[profile]
                base = args.origin[(index + index // 4) % len(args.origin)]
                context = await browser.new_context(
                    viewport={"width": width, "height": height}, timezone_id="Asia/Tokyo", locale="en",
                    service_workers="block", reduced_motion="reduce",
                )
                row = {"kind": "standing" if standing else "arrival", "route": route,
                       "profile": profile, "id": index, "instance": base,
                       "elapsed_seconds": 0 if timing is None else round(monotonic() - timing, 3)}

                async def route_request(request_route):
                    url = request_route.request.url
                    if url in pinned:
                        await request_route.fulfill(content_type="application/javascript", body=pinned[url])
                    elif url.startswith(base + "/"):
                        await request_route.continue_()
                    else:
                        await request_route.abort()

                def record_poll(request, *, status=None, error=None):
                    path = urlsplit(request.url).path
                    if timing is None or monotonic() > end or path not in POLL_ROUTES:
                        return
                    entry = {"route": path, "id": index, "standing": standing, "profile": profile,
                             "elapsed_seconds": round(monotonic() - timing, 3), "instance": base,
                             "status": status, "error": error}
                    poll_stream.write(json.dumps(entry) + "\n")
                    poll_stream.flush()

                try:
                    await context.add_cookies([{"name": "locale", "value": "en", "url": base}])
                    await context.add_init_script(fixture.MILESTONES)
                    await context.route("**/*", route_request)
                    page = await context.new_page()
                    page.on("response", lambda response: record_poll(response.request, status=response.status))
                    page.on("requestfailed", lambda request: record_poll(request, error=request.failure))
                    cdp = await context.new_cdp_session(page)
                    await cdp.send("Emulation.setFocusEmulationEnabled", {"enabled": True})
                    await page.clock.set_fixed_time(browser_epoch or CYCLE_AT)
                    response = await page.goto(base + route, wait_until="commit", timeout=15_000)
                    row["status"] = response.status
                    row["ttfb_ms"] = response.request.timing["responseStart"]
                    if response.status != 200:
                        row["failure"] = f"HTTP {response.status}"
                    else:
                        await page.wait_for_function("window.firstLoad?.useful > 0", timeout=10_000)
                        row.update(await page.evaluate("""() => ({
                            useful_ms: window.firstLoad.useful,
                            visible: document.visibilityState === 'visible',
                        })"""))
                        if route == "/general/":
                            await page.wait_for_function("window.firstLoad?.all > 0", timeout=10_000)
                            row["all_components_ms"] = await page.evaluate("window.firstLoad.all")
                    if standing and row["status"] == 200 and row.get("visible"):
                        active.append((context, page))
                except Error as error:
                    row["failure"] = str(error).splitlines()[0]
                finally:
                    if not (standing and row.get("status") == 200 and row.get("visible")):
                        await context.close()
                save_row(row)

            # Open one standing tab per second. By the first measured arrival,
            # polls are spread over a minute instead of synchronized in a burst.
            standing_tasks = []
            for index in range(args.tabs):
                standing_tasks.append(asyncio.create_task(visit(index, standing=True)))
                await asyncio.sleep(1)
            await asyncio.gather(*standing_tasks)
            visibility = await asyncio.gather(*(page.evaluate("document.visibilityState") for _, page in active))
            if visibility != ["visible"] * args.tabs:
                raise RuntimeError(f"Only {visibility.count('visible')} of {args.tabs} standing tabs remain visible")

            args.clock.write_text(str(time()) + "\n")
            timing = monotonic()
            end = timing + args.minutes * 60

            async def arrive(index):
                await asyncio.sleep(max(0, timing + index * ARRIVAL_INTERVAL - monotonic()))
                await visit(index, standing=False)

            async def scheduled_replay(delay, event):
                await asyncio.sleep(max(0, timing + delay - monotonic()))
                await run_replay(args.output, args.clock, event)

            tasks = [arrive(index) for index in range(args.minutes * 10)]
            if not args.smoke:
                tasks.extend(
                    scheduled_replay(delay, event)
                    for delay, event in ((DIRECT_WRITE_AT, "harvest"), (MAINTENANCE_AT, "maintenance"))
                )
            await asyncio.gather(*tasks, asyncio.sleep(max(0, end - monotonic())))
            visibility = await asyncio.gather(*(page.evaluate("document.visibilityState") for _, page in active))
            metadata["standing_visible_at_end"] = visibility.count("visible")
            (args.output / "conditions.json").write_text(json.dumps(metadata, indent=2) + "\n")
            await browser.close()
    write_summary(args.output, rows, metadata)


def write_summary(output, rows, metadata):
    def distribution(samples):
        if not samples:
            return "—"
        samples = sorted(samples)
        return f"{median(samples):.1f} / {samples[math.ceil(0.75 * len(samples)) - 1]:.1f}"

    lines = [
        "# Prepared reader launch workload", "",
        f"Revision `{metadata['revision']}`. Cache state: {metadata['cache_state']}.",
        f"Standing visible tabs at end: {metadata['standing_visible_at_end']}/{metadata['standing_homepage_tabs']}.",
        "", "[Navigation attempts](attempts.csv) · [Poll attempts](polls.jsonl) · [Conditions](conditions.json)",
        "", "| Page | Profile | Attempts | First useful ≤ 2.5 s | Failures | Timeouts | TTFB p50 / p75 ms | Useful p50 / p75 ms | All panels p50 / p75 ms |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for route in ROUTES:
        for profile in fixture.PROFILES:
            sample = [row for row in rows if row["kind"] == "arrival" and row["route"] == route and row["profile"] == profile]
            failures = [row for row in sample if row.get("failure")]
            timeouts = sum("timeout" in row["failure"].lower() for row in failures)
            fast = sum(row.get("status") == 200 and 0 < row.get("useful_ms", 0) <= 2_500 for row in sample)
            stats = [
                distribution([row[key] for row in sample if row.get(key) is not None])
                for key in ("ttfb_ms", "useful_ms", "all_components_ms")
            ]
            lines.append(
                f"| {fixture.ROUTES[route]} | {profile} | {len(sample)} | {fast} | "
                f"{len(failures)} | {timeouts} | {' | '.join(stats)} |"
            )
    polls = [json.loads(line) for line in (output / "polls.jsonl").read_text().splitlines()]
    bad_poll = sum(poll["status"] != 200 for poll in polls)
    lines.extend(["", f"Browser recorded {len(polls)} chart/feed poll results, with {bad_poll} failures.",
                  "The SQL samples cover the request thread. General can also query in panel worker threads."])
    (output / "README.md").write_text("\n".join(lines) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="command", required=True)
    server = modes.add_parser("serve")
    server.add_argument("--port", type=int, required=True)
    server.add_argument("--clock", type=Path, required=True)
    server.add_argument("--metrics-dir", type=Path, required=True)
    writer = modes.add_parser("replay")
    writer.add_argument("--clock", type=Path, required=True)
    writer.add_argument("event", choices=("prime", "harvest", "maintenance"))
    measure_parser = modes.add_parser("measure")
    measure_parser.add_argument("--origin", type=loopback_origin, action="append", required=True)
    measure_parser.add_argument("--output", type=Path, required=True)
    measure_parser.add_argument("--clock", type=Path, required=True)
    measure_parser.add_argument("--assets-dir", type=Path, required=True)
    measure_parser.add_argument("--revision", required=True)
    measure_parser.add_argument("--cache-state", required=True)
    measure_parser.add_argument("--smoke", action="store_true")
    args = parser.parse_args()
    if args.command == "serve":
        serve(args.port, args.clock, args.metrics_dir)
    elif args.command == "replay":
        replay(args.clock, args.event)
    else:
        if len(set(args.origin)) != 2:
            parser.error("Two distinct loopback origins are required")
        args.minutes = 1 if args.smoke else 15
        args.tabs = 2 if args.smoke else TABS
        asyncio.run(measure(args))


if __name__ == "__main__":
    main()
