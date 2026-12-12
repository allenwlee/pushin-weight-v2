#!/usr/bin/env python3
"""Out-of-band synthetic canary and post-deploy smoke probe for PushinWeight.

Pure Python standard library so it runs cleanly on fuchitalee launchd without
booting Django or depending on a transient git worktree.

Usage:
  # Ad-hoc post-deploy smoke gate (no notifications, exits 0 iff all checks pass)
  python3 scripts/probes/public_surface_canary.py --base-url https://pushinweight-web.onrender.com

  # Scheduled canary with state-transition Discord alerts
  python3 scripts/probes/public_surface_canary.py \\
    --base-url https://pushinweight-web.onrender.com \\
    --notify-discord \\
    --state-file ~/.local/state/pushinweight/canary_state.json

  # One-shot webhook connectivity test (does not touch state file)
  python3 scripts/probes/public_surface_canary.py --send-test-alert
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

DEFAULT_BASE_URL = "https://pushinweight-web.onrender.com"
DEFAULT_STATE_FILE = Path.home() / ".local/state/pushinweight/canary_state.json"
DEFAULT_SECRETS_FILE = Path("/Users/fuchitalee/.env.secrets")
DISCORD_WEBHOOK_ENV = "PUSHINWEIGHT_DISCORD_ALERT_WEBHOOK_URL"
RENDER_WEB_LOGS_URL = "https://dashboard.render.com/web/srv-d9go2breo5us73cg6vqg/logs"
CANARY_USER_AGENT = "PushinWeightCanary/1.0"
JST = ZoneInfo("Asia/Tokyo")


@dataclass(frozen=True)
class RouteCoverageEntry:
    """Explicit registry entry for one URL pattern in monitor/urls.py."""

    key: str
    category: str  # "canary" or "exempt"
    reason: str


# Authoritative coverage map for EVERY URL pattern in monitor/urls.py.
# Named patterns are keyed by `pattern.name`; unnamed legacy redirects are keyed
# by their exact literal route string `str(pattern.pattern)`.
# tests/test_public_surface_registry.py enforces 100% bijective coverage so no
# newly added public route can silently escape canary monitoring.
ROUTE_COVERAGE_REGISTRY: dict[str, RouteCoverageEntry] = {
    # --- Actively probed anonymous public routes ---
    "home": RouteCoverageEntry("home", "canary", "Public homepage shell (General)"),
    "market": RouteCoverageEntry("market", "canary", "Public Market multi-brand shell"),
    "chart_html": RouteCoverageEntry("chart_html", "canary", "Market chart HTML partial (1/7/30/365d)"),
    "chart": RouteCoverageEntry("chart", "canary", "Market chart JSON API (1/7/30/365d)"),
    "feed": RouteCoverageEntry("feed", "canary", "Market feed JSON API (365d)"),
    "general": RouteCoverageEntry("general", "canary", "Public General page shell alias"),
    "general_feed": RouteCoverageEntry("general_feed", "canary", "General section feed JSON API"),
    "general_chart_products": RouteCoverageEntry(
        "general_chart_products", "canary", "General chart product search JSON API"
    ),
    "chatter": RouteCoverageEntry("chatter", "canary", "Public Chatter page"),
    "pulse": RouteCoverageEntry("pulse", "canary", "Public Pulse release discoveries page"),
    "editorial_archive": RouteCoverageEntry("editorial_archive", "canary", "Public Stories archive HTML"),
    # --- Explicitly documented exemptions (owner-locked, POST-only, dynamic ID, redirect) ---
    "dashboard_each": RouteCoverageEntry(
        "dashboard_each", "exempt", "Owner-only Each dashboard shell (OWNER_ALLOWED_EMAILS)"
    ),
    "dashboard_each_chart": RouteCoverageEntry(
        "dashboard_each_chart", "exempt", "Owner-only Each chart JSON API (OWNER_ALLOWED_EMAILS)"
    ),
    "dashboard_each_headline": RouteCoverageEntry(
        "dashboard_each_headline", "exempt", "Owner-only Each headline JSON API (OWNER_ALLOWED_EMAILS)"
    ),
    "editorial_stories_api": RouteCoverageEntry(
        "editorial_stories_api", "exempt", "Owner-only Stories archive JSON API (OWNER_ALLOWED_EMAILS)"
    ),
    "pulse/": RouteCoverageEntry("pulse/", "exempt", "Legacy slash redirect to /pulse"),
    "pulse_detail": RouteCoverageEntry("pulse_detail", "exempt", "Dynamic dossier UUID detail route"),
    "pulse_sources": RouteCoverageEntry("pulse_sources", "exempt", "Dynamic dossier UUID detail route"),
    "pulse_control": RouteCoverageEntry("pulse_control", "exempt", "Admin-only POST mutation"),
    "general_chart": RouteCoverageEntry(
        "general_chart", "exempt", "Requires dynamic product + release date selection parameters"
    ),
    "post_detail": RouteCoverageEntry("post_detail", "exempt", "Dynamic tweet_id detail route"),
    "benchmark_pulse": RouteCoverageEntry(
        "benchmark_pulse", "exempt", "Dynamic benchmark contract UUID + preset route"
    ),
    "benchmark_series": RouteCoverageEntry(
        "benchmark_series", "exempt", "Dynamic benchmark contract UUID + preset series API"
    ),
    "editorial_story": RouteCoverageEntry("editorial_story", "exempt", "Dynamic story UUID detail route"),
    "editorial_asset": RouteCoverageEntry(
        "editorial_asset", "exempt", "Dynamic story/picture UUID binary asset route"
    ),
    "home_internal": RouteCoverageEntry("home_internal", "exempt", "Login-required legacy internal home"),
    "brand_home": RouteCoverageEntry("brand_home", "exempt", "Login-required single-brand page"),
    "brand_chart": RouteCoverageEntry("brand_chart", "exempt", "Login-required single-brand chart JSON"),
    "brand_chart_html": RouteCoverageEntry(
        "brand_chart_html", "exempt", "Login-required single-brand chart HTML"
    ),
    "product_review": RouteCoverageEntry("product_review", "exempt", "Admin-only product review console"),
    "admin/": RouteCoverageEntry("admin/", "exempt", "Admin-only legacy redirect to /admin"),
    "frozen_account_run": RouteCoverageEntry(
        "frozen_account_run", "exempt", "Admin-only official account frozen run action"
    ),
    "product_review_detail": RouteCoverageEntry(
        "product_review_detail", "exempt", "Admin-only dynamic proposal detail route"
    ),
    "product-review/": RouteCoverageEntry(
        "product-review/", "exempt", "Admin-only legacy redirect to /admin"
    ),
    "product-review/<int:proposal_id>/": RouteCoverageEntry(
        "product-review/<int:proposal_id>/", "exempt", "Admin-only legacy proposal redirect"
    ),
    "post_synthesis_demands": RouteCoverageEntry(
        "post_synthesis_demands", "exempt", "POST-only on-demand synthesis request endpoint"
    ),
    "post_translation_demands": RouteCoverageEntry(
        "post_translation_demands", "exempt", "POST-only on-demand translation request endpoint"
    ),
    "spend_html": RouteCoverageEntry("spend_html", "exempt", "Login-required spend partial"),
    "set_locale": RouteCoverageEntry("set_locale", "exempt", "POST-only locale cookie setter"),
    "set_window": RouteCoverageEntry("set_window", "exempt", "POST-only window cookie setter"),
}


@dataclass(frozen=True)
class CanaryCheck:
    """One synthetic HTTP check in the public surface matrix."""

    name: str
    route_name: str
    path: str
    kind: str  # "html" or "json"
    max_ms: int
    required_substrings: tuple[str, ...] = ()
    forbidden_substrings: tuple[str, ...] = ()
    required_json_keys: tuple[str, ...] = ()
    forbidden_json_keys: tuple[str, ...] = ()


CANARY_CHECKS: tuple[CanaryCheck, ...] = (
    CanaryCheck(
        name="home_shell",
        route_name="home",
        path="/",
        kind="html",
        max_ms=8000,
        required_substrings=("data-audience", "data-nav"),
        forbidden_substrings=(),
    ),
    CanaryCheck(
        name="market_shell",
        route_name="market",
        path="/market/",
        kind="html",
        max_ms=8000,
        required_substrings=('data-pw-shell="v20"', "data-pw-chart"),
        forbidden_substrings=(
            "data-pw-chart-retry",
            "The chart is temporarily unavailable.",
        ),
    ),
    CanaryCheck(
        name="home_chart_html_1d",
        route_name="chart_html",
        path="/chart.html?window=1&locale=en&timezone=Asia%2FTokyo&summary_coverage=1&summary=all",
        kind="html",
        max_ms=8000,
        required_substrings=("<canvas", "data-home="),
        forbidden_substrings=(
            "data-pw-chart-retry",
            "The chart is temporarily unavailable.",
            "chart_timeout",
        ),
    ),
    CanaryCheck(
        name="home_chart_html_7d",
        route_name="chart_html",
        path="/chart.html?window=7&locale=en&timezone=Asia%2FTokyo&summary_coverage=1&summary=all",
        kind="html",
        max_ms=8000,
        required_substrings=("<canvas", "data-home="),
        forbidden_substrings=(
            "data-pw-chart-retry",
            "The chart is temporarily unavailable.",
            "chart_timeout",
        ),
    ),
    CanaryCheck(
        name="home_chart_html_30d",
        route_name="chart_html",
        path="/chart.html?window=30&locale=en&timezone=Asia%2FTokyo&summary_coverage=1&summary=all",
        kind="html",
        max_ms=8000,
        required_substrings=("<canvas", "data-home="),
        forbidden_substrings=(
            "data-pw-chart-retry",
            "The chart is temporarily unavailable.",
            "chart_timeout",
        ),
    ),
    CanaryCheck(
        name="home_chart_html_365d",
        route_name="chart_html",
        path="/chart.html?window=365&locale=en&timezone=Asia%2FTokyo&summary_coverage=1&summary=all",
        kind="html",
        max_ms=8000,
        required_substrings=("<canvas", "data-home="),
        forbidden_substrings=(
            "data-pw-chart-retry",
            "The chart is temporarily unavailable.",
            "chart_timeout",
        ),
    ),
    CanaryCheck(
        name="home_chart_json_1d",
        route_name="chart",
        path="/chart/?window=1&locale=en&timezone=Asia%2FTokyo",
        kind="json",
        max_ms=8000,
        required_json_keys=("days", "granularity", "computed_at"),
        forbidden_json_keys=("error",),
    ),
    CanaryCheck(
        name="home_chart_json_7d",
        route_name="chart",
        path="/chart/?window=7&locale=en&timezone=Asia%2FTokyo",
        kind="json",
        max_ms=8000,
        required_json_keys=("days", "granularity", "computed_at"),
        forbidden_json_keys=("error",),
    ),
    CanaryCheck(
        name="home_chart_json_30d",
        route_name="chart",
        path="/chart/?window=30&locale=en&timezone=Asia%2FTokyo",
        kind="json",
        max_ms=8000,
        required_json_keys=("days", "granularity", "computed_at"),
        forbidden_json_keys=("error",),
    ),
    CanaryCheck(
        name="home_chart_json_365d",
        route_name="chart",
        path="/chart/?window=365&locale=en&timezone=Asia%2FTokyo",
        kind="json",
        max_ms=8000,
        required_json_keys=("days", "granularity", "computed_at"),
        forbidden_json_keys=("error",),
    ),
    CanaryCheck(
        name="home_feed_365d",
        route_name="feed",
        path="/feed/?window=365&limit=20&locale=en",
        kind="json",
        max_ms=8000,
        required_json_keys=("rows", "has_more", "locale"),
        forbidden_json_keys=("error",),
    ),
    CanaryCheck(
        name="general_shell",
        route_name="general",
        path="/general/",
        kind="html",
        max_ms=8000,
        required_substrings=("data-audience", "data-nav"),
        forbidden_substrings=(),
    ),
    CanaryCheck(
        name="general_feed_calendar",
        route_name="general_feed",
        path="/general/feed/?section=calendar&limit=5&locale=en",
        kind="json",
        max_ms=8000,
        required_json_keys=("section", "items", "html"),
        forbidden_json_keys=("error",),
    ),
    CanaryCheck(
        name="general_chart_products",
        route_name="general_chart_products",
        path="/general/chart/products/?q=claude",
        kind="json",
        max_ms=5000,
        required_json_keys=("products",),
        forbidden_json_keys=("error",),
    ),
    CanaryCheck(
        name="chatter_shell",
        route_name="chatter",
        path="/chatter/",
        kind="html",
        max_ms=8000,
        required_substrings=("archive-list",),
        forbidden_substrings=(
            "Published stories are currently unavailable.",
        ),
    ),
    CanaryCheck(
        name="pulse_shell",
        route_name="pulse",
        path="/pulse",
        kind="html",
        max_ms=8000,
        required_substrings=('id="pulse-grid"',),
        forbidden_substrings=('role="alert"',),
    ),
    CanaryCheck(
        name="pulse_kind_new",
        route_name="pulse",
        path="/pulse?kind=new",
        kind="html",
        max_ms=8000,
        required_substrings=("data-pulse-filter", 'data-filter-kind="new"'),
        forbidden_substrings=('role="alert"',),
    ),
    CanaryCheck(
        name="pulse_kind_update",
        route_name="pulse",
        path="/pulse?kind=update",
        kind="html",
        max_ms=8000,
        required_substrings=("data-pulse-filter", 'data-filter-kind="update"'),
        forbidden_substrings=('role="alert"',),
    ),
    CanaryCheck(
        name="editorial_archive",
        route_name="editorial_archive",
        path="/stories/",
        kind="html",
        max_ms=8000,
        required_substrings=("editorial-page", "archive-list"),
        forbidden_substrings=(),
    ),
)


@dataclass(frozen=True)
class HttpProbeResponse:
    """Raw HTTP result returned by the fetcher before contract evaluation."""

    status: int | None
    elapsed_ms: int
    content_type: str
    final_url: str
    body: str
    transport_error: str | None = None


@dataclass(frozen=True)
class CanaryCheckResult:
    """Evaluated outcome for one CanaryCheck."""

    name: str
    route_name: str
    path: str
    ok: bool
    status: int | None
    elapsed_ms: int
    max_ms: int
    reason: str = ""


@dataclass(frozen=True)
class AlertEvent:
    """State-transition alert event ready to deliver to Discord."""

    kind: str  # "open", "reminder", "recovered"
    content: str


def fetch_url(base_url: str, path: str, timeout_seconds: float = 18.0) -> HttpProbeResponse:
    """Perform a single GET request with canary headers and timing."""
    url = urljoin(base_url.rstrip("/") + "/", path.lstrip("/"))
    request = Request(
        url,
        headers={
            "User-Agent": CANARY_USER_AGENT,
            "Accept": "application/json, text/html;q=0.9, */*;q=0.1",
            "DNT": "1",
        },
        method="GET",
    )
    started = time.monotonic()
    try:
        with urlopen(request, timeout=timeout_seconds) as response:
            body = response.read().decode("utf-8", "replace")
            elapsed_ms = int((time.monotonic() - started) * 1000)
            return HttpProbeResponse(
                status=int(response.status),
                elapsed_ms=elapsed_ms,
                content_type=str(response.headers.get("Content-Type", "")),
                final_url=str(response.geturl()),
                body=body,
            )
    except HTTPError as error:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        try:
            body = error.read().decode("utf-8", "replace")
        except Exception:
            body = ""
        return HttpProbeResponse(
            status=int(error.code),
            elapsed_ms=elapsed_ms,
            content_type=str(error.headers.get("Content-Type", "")) if error.headers else "",
            final_url=str(error.geturl() or url),
            body=body,
        )
    except (URLError, TimeoutError, OSError) as error:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        return HttpProbeResponse(
            status=None,
            elapsed_ms=elapsed_ms,
            content_type="",
            final_url=url,
            body="",
            transport_error=f"{type(error).__name__}: {error}",
        )


def evaluate_response(check: CanaryCheck, response: HttpProbeResponse) -> CanaryCheckResult:
    """Validate status, redirect target, payload contract, and latency ceiling."""
    if response.transport_error:
        return CanaryCheckResult(
            name=check.name,
            route_name=check.route_name,
            path=check.path,
            ok=False,
            status=response.status,
            elapsed_ms=response.elapsed_ms,
            max_ms=check.max_ms,
            reason=f"transport error ({response.transport_error})",
        )

    final_path = urlsplit(response.final_url).path
    if final_path.startswith("/accounts/login"):
        return CanaryCheckResult(
            name=check.name,
            route_name=check.route_name,
            path=check.path,
            ok=False,
            status=response.status,
            elapsed_ms=response.elapsed_ms,
            max_ms=check.max_ms,
            reason=f"redirected to login wall ({final_path})",
        )

    if response.status != 200:
        snippet = _compact_snippet(response.body)
        detail = f"HTTP {response.status}"
        if snippet:
            detail += f" ({snippet})"
        return CanaryCheckResult(
            name=check.name,
            route_name=check.route_name,
            path=check.path,
            ok=False,
            status=response.status,
            elapsed_ms=response.elapsed_ms,
            max_ms=check.max_ms,
            reason=detail,
        )

    if check.kind == "json":
        if "json" not in response.content_type.lower():
            return CanaryCheckResult(
                name=check.name,
                route_name=check.route_name,
                path=check.path,
                ok=False,
                status=response.status,
                elapsed_ms=response.elapsed_ms,
                max_ms=check.max_ms,
                reason=f"expected JSON content-type, got {response.content_type!r}",
            )
        try:
            payload = json.loads(response.body)
        except json.JSONDecodeError as exc:
            return CanaryCheckResult(
                name=check.name,
                route_name=check.route_name,
                path=check.path,
                ok=False,
                status=response.status,
                elapsed_ms=response.elapsed_ms,
                max_ms=check.max_ms,
                reason=f"invalid JSON ({exc.msg})",
            )
        if not isinstance(payload, dict):
            return CanaryCheckResult(
                name=check.name,
                route_name=check.route_name,
                path=check.path,
                ok=False,
                status=response.status,
                elapsed_ms=response.elapsed_ms,
                max_ms=check.max_ms,
                reason=f"expected JSON object, got {type(payload).__name__}",
            )
        for bad_key in check.forbidden_json_keys:
            if bad_key in payload and payload[bad_key]:
                return CanaryCheckResult(
                    name=check.name,
                    route_name=check.route_name,
                    path=check.path,
                    ok=False,
                    status=response.status,
                    elapsed_ms=response.elapsed_ms,
                    max_ms=check.max_ms,
                    reason=f"degraded JSON key {bad_key}={payload[bad_key]!r}",
                )
        missing = [key for key in check.required_json_keys if key not in payload]
        if missing:
            return CanaryCheckResult(
                name=check.name,
                route_name=check.route_name,
                path=check.path,
                ok=False,
                status=response.status,
                elapsed_ms=response.elapsed_ms,
                max_ms=check.max_ms,
                reason=f"missing JSON keys {missing}",
            )
    else:
        for forbidden in check.forbidden_substrings:
            if forbidden in response.body:
                return CanaryCheckResult(
                    name=check.name,
                    route_name=check.route_name,
                    path=check.path,
                    ok=False,
                    status=response.status,
                    elapsed_ms=response.elapsed_ms,
                    max_ms=check.max_ms,
                    reason=f"degraded marker found: {forbidden!r}",
                )
        for required in check.required_substrings:
            if required not in response.body:
                return CanaryCheckResult(
                    name=check.name,
                    route_name=check.route_name,
                    path=check.path,
                    ok=False,
                    status=response.status,
                    elapsed_ms=response.elapsed_ms,
                    max_ms=check.max_ms,
                    reason=f"missing expected marker: {required!r}",
                )

    if response.elapsed_ms > check.max_ms:
        return CanaryCheckResult(
            name=check.name,
            route_name=check.route_name,
            path=check.path,
            ok=False,
            status=response.status,
            elapsed_ms=response.elapsed_ms,
            max_ms=check.max_ms,
            reason=f"latency {response.elapsed_ms}ms exceeded budget {check.max_ms}ms",
        )

    return CanaryCheckResult(
        name=check.name,
        route_name=check.route_name,
        path=check.path,
        ok=True,
        status=response.status,
        elapsed_ms=response.elapsed_ms,
        max_ms=check.max_ms,
    )


def run_canary_checks(
    base_url: str,
    checks: Sequence[CanaryCheck] = CANARY_CHECKS,
    *,
    timeout_seconds: float = 18.0,
    fetcher: Callable[[str, str, float], HttpProbeResponse] = fetch_url,
) -> list[CanaryCheckResult]:
    """Execute all configured checks sequentially and return evaluated results."""
    return [
        evaluate_response(check, fetcher(base_url, check.path, timeout_seconds))
        for check in checks
    ]


def evaluate_alert_transition(
    results: Sequence[CanaryCheckResult],
    previous_state: Mapping[str, Any] | None,
    *,
    now_utc: datetime,
    base_url: str,
    fail_threshold: int = 2,
    reminder_hours: float = 4.0,
) -> tuple[dict[str, Any], AlertEvent | None]:
    """Compute next state and optional state-transition Discord alert.

    Noise-control contract:
    - Single transient failures increment per-check streaks without alerting.
    - Once any check reaches `fail_threshold` consecutive failures and no
      incident is open, emit ONE `open` alert.
    - While an incident stays open, suppress duplicate alerts until
      `reminder_hours` elapse since the last notification, then emit ONE
      `reminder`.
    - When ALL checks pass while an incident is open, emit ONE `recovered`
      alert with outage duration and reset the incident.
    """
    prev = dict(previous_state or {})
    prev_streaks = dict(prev.get("consecutive_failures") or {})
    streaks: dict[str, int] = {}
    for result in results:
        streaks[result.name] = 0 if result.ok else int(prev_streaks.get(result.name, 0)) + 1

    confirmed_failures = [r for r in results if not r.ok and streaks[r.name] >= fail_threshold]
    any_failure = any(not r.ok for r in results)

    incident_open = bool(prev.get("incident_open", False))
    opened_at_str = prev.get("incident_opened_at_utc")
    last_notified_str = prev.get("last_notified_at_utc")
    now_iso = now_utc.astimezone(UTC).isoformat()

    event: AlertEvent | None = None
    next_incident_open = incident_open
    next_opened_at = opened_at_str
    next_last_notified = last_notified_str

    if not incident_open:
        if confirmed_failures:
            next_incident_open = True
            next_opened_at = now_iso
            next_last_notified = now_iso
            event = AlertEvent(
                kind="open",
                content=_format_failure_alert(
                    kind="open",
                    base_url=base_url,
                    now_utc=now_utc,
                    failing=confirmed_failures,
                    total_checks=len(results),
                    opened_at_utc=now_utc,
                ),
            )
    else:
        if not any_failure:
            duration_label = _format_duration(opened_at_str, now_utc)
            next_incident_open = False
            next_opened_at = None
            next_last_notified = now_iso
            event = AlertEvent(
                kind="recovered",
                content=_format_recovery_alert(
                    base_url=base_url,
                    now_utc=now_utc,
                    results=results,
                    duration_label=duration_label,
                ),
            )
        elif confirmed_failures and _reminder_due(last_notified_str, now_utc, reminder_hours):
            opened_dt = _parse_iso(opened_at_str) or now_utc
            next_last_notified = now_iso
            event = AlertEvent(
                kind="reminder",
                content=_format_failure_alert(
                    kind="reminder",
                    base_url=base_url,
                    now_utc=now_utc,
                    failing=confirmed_failures,
                    total_checks=len(results),
                    opened_at_utc=opened_dt,
                ),
            )

    new_state = {
        "version": 1,
        "base_url": base_url,
        "last_run_at_utc": now_iso,
        "incident_open": next_incident_open,
        "incident_opened_at_utc": next_opened_at,
        "last_notified_at_utc": next_last_notified,
        "consecutive_failures": streaks,
        "last_failed_checks": [r.name for r in results if not r.ok],
    }
    return new_state, event


def load_state(state_file: Path) -> dict[str, Any]:
    """Load prior canary state JSON, returning empty dict if absent/unreadable."""
    if not state_file.exists():
        return {}
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(state_file: Path, state: Mapping[str, Any]) -> None:
    """Atomically persist canary state JSON."""
    state_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_file.with_suffix(state_file.suffix + ".tmp")
    tmp_path.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp_path, state_file)


def resolve_discord_webhook_url(
    *,
    env: Mapping[str, str] | None = None,
    secrets_file: Path = DEFAULT_SECRETS_FILE,
) -> str | None:
    """Resolve PUSHINWEIGHT_DISCORD_ALERT_WEBHOOK_URL without executing shell files.

    Never echoes or logs the resolved secret.
    """
    source_env = os.environ if env is None else env
    raw = (source_env.get(DISCORD_WEBHOOK_ENV) or "").strip()
    if not raw and secrets_file.exists():
        raw = _parse_literal_env_assignment(secrets_file, DISCORD_WEBHOOK_ENV) or ""
    if not raw:
        return None
    if not _is_valid_discord_webhook_url(raw):
        raise ValueError(
            f"{DISCORD_WEBHOOK_ENV} must start with https://discord.com/api/webhooks/ "
            "or https://discordapp.com/api/webhooks/"
        )
    return raw


def send_discord_webhook(webhook_url: str, content: str, *, timeout_seconds: float = 10.0) -> int:
    """POST a plain-content alert message to Discord and return HTTP status."""
    payload = json.dumps({"content": content[:1950]}).encode("utf-8")
    request = Request(
        webhook_url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "User-Agent": CANARY_USER_AGENT,
        },
        method="POST",
    )
    try:
        with urlopen(request, timeout=timeout_seconds) as response:
            return int(response.status)
    except HTTPError as error:
        # Never include webhook_url in raised error messages.
        raise RuntimeError(f"Discord webhook returned HTTP {error.code}") from None
    except (URLError, TimeoutError, OSError) as error:
        raise RuntimeError(f"Discord webhook delivery failed ({type(error).__name__})") from None


def _parse_literal_env_assignment(secrets_file: Path, key: str) -> str | None:
    prefix_plain = f"{key}="
    prefix_export = f"export {key}="
    for line in secrets_file.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith(prefix_export):
            value = stripped[len(prefix_export) :].strip()
        elif stripped.startswith(prefix_plain):
            value = stripped[len(prefix_plain) :].strip()
        else:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        return value.strip() or None
    return None


def _is_valid_discord_webhook_url(value: str) -> bool:
    return value.startswith("https://discord.com/api/webhooks/") or value.startswith(
        "https://discordapp.com/api/webhooks/"
    )


def _compact_snippet(body: str, limit: int = 120) -> str:
    collapsed = " ".join(body.split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 1] + "…"


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    except ValueError:
        return None


def _reminder_due(last_notified_str: Any, now_utc: datetime, reminder_hours: float) -> bool:
    last_dt = _parse_iso(last_notified_str)
    if last_dt is None:
        return True
    return (now_utc - last_dt) >= timedelta(hours=reminder_hours)


def _format_duration(opened_at_str: Any, now_utc: datetime) -> str:
    opened_dt = _parse_iso(opened_at_str)
    if opened_dt is None:
        return "unknown duration"
    seconds = max(0, int((now_utc - opened_dt).total_seconds()))
    hours, rem = divmod(seconds, 3600)
    minutes = rem // 60
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m"
    return f"{seconds}s"


def _format_jst(dt: datetime) -> str:
    return dt.astimezone(JST).strftime("%Y-%m-%d %H:%M JST")


def _format_failure_alert(
    *,
    kind: str,
    base_url: str,
    now_utc: datetime,
    failing: Sequence[CanaryCheckResult],
    total_checks: int,
    opened_at_utc: datetime,
) -> str:
    header = (
        f"🚨 **PushinWeight Canary Alert** ({len(failing)}/{total_checks} failing)"
        if kind == "open"
        else f"⏰ **PushinWeight Canary Still Failing** ({len(failing)}/{total_checks} failing, open {_format_duration(opened_at_utc.isoformat(), now_utc)})"
    )
    lines = [
        header,
        f"Target: `{base_url}` · Time: {_format_jst(now_utc)}",
    ]
    max_items = 10
    for item in failing[:max_items]:
        status_label = str(item.status) if item.status is not None else "ERR"
        lines.append(
            f"- `{item.name}` (`{status_label}`, {item.elapsed_ms}ms): {item.reason}"
        )
    if len(failing) > max_items:
        lines.append(f"- … and {len(failing) - max_items} more failing checks")
    lines.append(f"Logs: {RENDER_WEB_LOGS_URL}")
    return "\n".join(lines)[:1950]


def _format_recovery_alert(
    *,
    base_url: str,
    now_utc: datetime,
    results: Sequence[CanaryCheckResult],
    duration_label: str,
) -> str:
    slowest = max(results, key=lambda item: item.elapsed_ms) if results else None
    slowest_note = (
        f" · Slowest: `{slowest.name}` ({slowest.elapsed_ms}ms)" if slowest else ""
    )
    return (
        f"✅ **PushinWeight Canary Recovered** ({len(results)}/{len(results)} passing)\n"
        f"Target: `{base_url}` · Time: {_format_jst(now_utc)}\n"
        f"Outage duration: {duration_label}{slowest_note}"
    )


def _print_table(results: Sequence[CanaryCheckResult], base_url: str) -> None:
    passed = sum(1 for r in results if r.ok)
    print(f"PushinWeight Public Surface Canary — {base_url} ({passed}/{len(results)} passed)")
    for r in results:
        tag = "PASS" if r.ok else "FAIL"
        status_str = f"{r.status:3d}" if r.status is not None else "ERR"
        suffix = f" | {r.reason}" if r.reason else ""
        print(f"[{tag}] {status_str} {r.elapsed_ms:5d}ms/{r.max_ms:5d}ms  {r.name:<28} {r.path}{suffix}")


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="PushinWeight public surface synthetic canary.")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help="Target origin URL.")
    parser.add_argument(
        "--timeout-seconds",
        type=float,
        default=18.0,
        help="Per-request HTTP timeout in seconds (default: 18.0).",
    )
    parser.add_argument(
        "--only",
        default="",
        help="Comma-separated subset of check names to run.",
    )
    parser.add_argument(
        "--notify-discord",
        action="store_true",
        help="Persist state transitions and post Discord webhook alerts.",
    )
    parser.add_argument(
        "--state-file",
        type=Path,
        default=DEFAULT_STATE_FILE,
        help=f"State JSON file for alert deduplication (default: {DEFAULT_STATE_FILE}).",
    )
    parser.add_argument(
        "--secrets-file",
        type=Path,
        default=DEFAULT_SECRETS_FILE,
        help=f"Optional secrets file containing {DISCORD_WEBHOOK_ENV}.",
    )
    parser.add_argument(
        "--fail-threshold",
        type=int,
        default=2,
        help="Consecutive failures required before opening a Discord alert (default: 2).",
    )
    parser.add_argument(
        "--reminder-hours",
        type=float,
        default=4.0,
        help="Hours between reminder alerts while an incident stays open (default: 4.0).",
    )
    parser.add_argument(
        "--triage-on-alert",
        action="store_true",
        help="Run read-only canary_triage when an incident opens (GREEN -> RED) and attach summary to Discord.",
    )
    parser.add_argument(
        "--incidents-dir",
        type=Path,
        default=None,
        help="Optional directory for canary_triage Markdown incident packets.",
    )
    parser.add_argument(
        "--repo-dir",
        type=Path,
        default=None,
        help="Optional git repo path for canary_triage recent-commit inspection.",
    )
    parser.add_argument(
        "--send-test-alert",
        action="store_true",
        help="Send one [TEST] message to Discord to verify webhook setup and exit.",
    )
    parser.add_argument("--json", action="store_true", help="Emit structured JSON summary.")
    return parser.parse_args(argv)


def _attach_triage_to_alert(
    content: str,
    failing: Sequence[CanaryCheckResult],
    *,
    base_url: str,
    now_utc: datetime,
    incidents_dir: Path | None = None,
    repo_dir: Path | None = None,
) -> tuple[str, Path | None]:
    """Attach a bounded read-only triage summary to a Discord open-incident alert."""
    try:
        try:
            from scripts.probes import canary_triage  # noqa: PLC0415
        except ImportError:
            script_dir = str(Path(__file__).resolve().parent)
            if script_dir not in sys.path:
                sys.path.insert(0, script_dir)
            import canary_triage  # type: ignore[no-redef]  # noqa: PLC0415

        kwargs: dict[str, Any] = {"base_url": base_url, "now_utc": now_utc}
        if incidents_dir is not None:
            kwargs["incidents_dir"] = incidents_dir
        if repo_dir is not None:
            kwargs["repo_dir"] = repo_dir
        report = canary_triage.run_triage(failing, **kwargs)
    except Exception as exc:  # noqa: BLE001
        fallback = f"{content}\nAuto-triage skipped ({type(exc).__name__})."
        return fallback[:1950], None

    snippet = report.discord_snippet
    budget_for_base = max(200, 1950 - len(snippet) - 1)
    trimmed_base = content[:budget_for_base].rstrip()
    return f"{trimmed_base}\n{snippet}"[:1950], report.packet_path


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    now_utc = datetime.now(UTC)

    if args.send_test_alert:
        webhook_url = resolve_discord_webhook_url(secrets_file=args.secrets_file)
        if not webhook_url:
            print(
                f"ERROR: {DISCORD_WEBHOOK_ENV} not set in env or {args.secrets_file}",
                file=sys.stderr,
            )
            return 2
        status = send_discord_webhook(
            webhook_url,
            f"🧪 **[TEST] PushinWeight Public Canary Connected**\n"
            f"Target: `{args.base_url}` · Time: {_format_jst(now_utc)}\n"
            f"State-transition alerts enabled (2 consecutive fails → alert, recovery → clear).",
        )
        print(f"Discord test alert delivered (HTTP {status}).")
        return 0

    selected_checks: Sequence[CanaryCheck] = CANARY_CHECKS
    if args.only:
        wanted = {name.strip() for name in args.only.split(",") if name.strip()}
        selected_checks = [c for c in CANARY_CHECKS if c.name in wanted]
        unknown = sorted(wanted - {c.name for c in selected_checks})
        if unknown:
            print(f"ERROR: unknown check name(s): {', '.join(unknown)}", file=sys.stderr)
            return 2

    results = run_canary_checks(
        args.base_url,
        selected_checks,
        timeout_seconds=args.timeout_seconds,
    )

    alert_kind: str | None = None
    if args.notify_discord:
        prev_state = load_state(args.state_file)
        new_state, event = evaluate_alert_transition(
            results,
            prev_state,
            now_utc=now_utc,
            base_url=args.base_url,
            fail_threshold=args.fail_threshold,
            reminder_hours=args.reminder_hours,
        )
        alert_packet: Path | None = None
        if event is not None:
            webhook_url = resolve_discord_webhook_url(secrets_file=args.secrets_file)
            if not webhook_url:
                print(
                    f"ERROR: {DISCORD_WEBHOOK_ENV} missing; alert {event.kind!r} not sent",
                    file=sys.stderr,
                )
                return 2
            content = event.content
            if args.triage_on_alert and event.kind == "open":
                failing_results = [r for r in results if not r.ok]
                content, alert_packet = _attach_triage_to_alert(
                    content,
                    failing_results,
                    base_url=args.base_url,
                    now_utc=now_utc,
                    incidents_dir=args.incidents_dir,
                    repo_dir=args.repo_dir,
                )
            send_discord_webhook(webhook_url, content)
            alert_kind = event.kind
        save_state(args.state_file, new_state)

    if args.json:
        print(
            json.dumps(
                {
                    "base_url": args.base_url,
                    "checked_at_utc": now_utc.isoformat(),
                    "passed": sum(1 for r in results if r.ok),
                    "total": len(results),
                    "alert_sent": alert_kind,
                    "results": [asdict(r) for r in results],
                },
                indent=2,
            )
        )
    else:
        _print_table(results, args.base_url)
        if alert_kind:
            print(f"Discord alert sent: {alert_kind}")

    return 0 if all(r.ok for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
