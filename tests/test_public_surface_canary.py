"""Unit tests for scripts/probes/public_surface_canary.py."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from urllib.error import HTTPError

import pytest

from scripts.probes import public_surface_canary as canary


def _sample_html_check() -> canary.CanaryCheck:
    return canary.CanaryCheck(
        name="home_chart_html_365d",
        route_name="chart_html",
        path="/chart.html?window=365",
        kind="html",
        max_ms=8000,
        required_substrings=("<canvas", "data-home="),
        forbidden_substrings=("data-pw-chart-retry", "chart_timeout"),
    )


def _sample_json_check() -> canary.CanaryCheck:
    return canary.CanaryCheck(
        name="home_chart_json_365d",
        route_name="chart",
        path="/chart/?window=365",
        kind="json",
        max_ms=8000,
        required_json_keys=("days", "granularity"),
        forbidden_json_keys=("error",),
    )


def test_evaluate_response_detects_503_timeout_and_degraded_200_fallbacks():
    html_check = _sample_html_check()
    json_check = _sample_json_check()

    ok_html = canary.evaluate_response(
        html_check,
        canary.HttpProbeResponse(
            status=200,
            elapsed_ms=420,
            content_type="text/html; charset=utf-8",
            final_url="https://example.test/chart.html?window=365",
            body='<canvas data-home="{}"></canvas><button data-label-retry="Retry">Load more</button>',
        ),
    )
    assert ok_html.ok

    degraded_200 = canary.evaluate_response(
        html_check,
        canary.HttpProbeResponse(
            status=200,
            elapsed_ms=500,
            content_type="text/html; charset=utf-8",
            final_url="https://example.test/chart.html?window=365",
            body='<canvas data-home="{}"></canvas><button data-pw-chart-retry>Retry</button>',
        ),
    )
    assert not degraded_200.ok
    assert "data-pw-chart-retry" in degraded_200.reason

    timeout_503 = canary.evaluate_response(
        html_check,
        canary.HttpProbeResponse(
            status=503,
            elapsed_ms=10200,
            content_type="application/json",
            final_url="https://example.test/chart.html?window=365",
            body='{"error": "chart_timeout"}',
        ),
    )
    assert not timeout_503.ok
    assert "HTTP 503" in timeout_503.reason
    assert "chart_timeout" in timeout_503.reason

    login_redirect = canary.evaluate_response(
        html_check,
        canary.HttpProbeResponse(
            status=200,
            elapsed_ms=200,
            content_type="text/html",
            final_url="https://example.test/accounts/login/?next=/chart.html",
            body="<canvas data-home='{}'></canvas>",
        ),
    )
    assert not login_redirect.ok
    assert "login wall" in login_redirect.reason

    slow_ok = canary.evaluate_response(
        json_check,
        canary.HttpProbeResponse(
            status=200,
            elapsed_ms=9500,
            content_type="application/json",
            final_url="https://example.test/chart/?window=365",
            body=json.dumps({"days": [], "granularity": "day"}),
        ),
    )
    assert not slow_ok.ok
    assert "exceeded budget" in slow_ok.reason

    error_json = canary.evaluate_response(
        json_check,
        canary.HttpProbeResponse(
            status=200,
            elapsed_ms=300,
            content_type="application/json",
            final_url="https://example.test/chart/?window=365",
            body=json.dumps({"days": [], "granularity": "day", "error": "stale"}),
        ),
    )
    assert not error_json.ok
    assert "degraded JSON key" in error_json.reason


def test_alert_state_machine_requires_two_failures_dedupes_reminds_and_recovers():
    t0 = datetime(2026, 12, 10, 5, 0, tzinfo=UTC)
    fail_result = [
        canary.CanaryCheckResult(
            name="home_chart_html_365d",
            route_name="chart_html",
            path="/chart.html?window=365",
            ok=False,
            status=503,
            elapsed_ms=10250,
            max_ms=8000,
            reason='HTTP 503 ({"error": "chart_timeout"})',
        )
    ]
    pass_result = [
        canary.CanaryCheckResult(
            name="home_chart_html_365d",
            route_name="chart_html",
            path="/chart.html?window=365",
            ok=True,
            status=200,
            elapsed_ms=410,
            max_ms=8000,
        )
    ]

    # Run 1 (1st failure): streak=1, no alert yet.
    state, event = canary.evaluate_alert_transition(
        fail_result, {}, now_utc=t0, base_url="https://pushinweight-web.onrender.com"
    )
    assert event is None
    assert state["incident_open"] is False
    assert state["consecutive_failures"]["home_chart_html_365d"] == 1

    # Run 2 (2nd consecutive failure): opens incident and emits ONE alert.
    t1 = t0 + timedelta(minutes=10)
    state, event = canary.evaluate_alert_transition(
        fail_result, state, now_utc=t1, base_url="https://pushinweight-web.onrender.com"
    )
    assert event is not None
    assert event.kind == "open"
    assert "home_chart_html_365d" in event.content
    assert "JST" in event.content
    assert canary.RENDER_WEB_LOGS_URL in event.content
    assert state["incident_open"] is True

    # Run 3 (10m later, still failing): suppressed (no spam).
    t2 = t1 + timedelta(minutes=10)
    state, event = canary.evaluate_alert_transition(
        fail_result, state, now_utc=t2, base_url="https://pushinweight-web.onrender.com"
    )
    assert event is None
    assert state["incident_open"] is True

    # Run 4 (4h later, still failing): emits reminder.
    t3 = t1 + timedelta(hours=4, minutes=1)
    state, event = canary.evaluate_alert_transition(
        fail_result, state, now_utc=t3, base_url="https://pushinweight-web.onrender.com"
    )
    assert event is not None
    assert event.kind == "reminder"
    assert "Still Failing" in event.content

    # Run 5 (recovered): closes incident and emits recovery with duration.
    t4 = t3 + timedelta(minutes=20)
    state, event = canary.evaluate_alert_transition(
        pass_result, state, now_utc=t4, base_url="https://pushinweight-web.onrender.com"
    )
    assert event is not None
    assert event.kind == "recovered"
    assert "4h 21m" in event.content
    assert state["incident_open"] is False
    assert state["consecutive_failures"]["home_chart_html_365d"] == 0


def test_flapping_single_failure_resets_without_alerting():
    t0 = datetime(2026, 12, 10, 5, 0, tzinfo=UTC)
    fail = [
        canary.CanaryCheckResult("a", "home", "/", False, 503, 9000, 8000, "HTTP 503")
    ]
    ok = [canary.CanaryCheckResult("a", "home", "/", True, 200, 300, 8000)]

    state, ev1 = canary.evaluate_alert_transition(fail, {}, now_utc=t0, base_url="https://x")
    state, ev2 = canary.evaluate_alert_transition(
        ok, state, now_utc=t0 + timedelta(minutes=10), base_url="https://x"
    )
    state, ev3 = canary.evaluate_alert_transition(
        fail, state, now_utc=t0 + timedelta(minutes=20), base_url="https://x"
    )
    assert (ev1, ev2, ev3) == (None, None, None)
    assert state["incident_open"] is False
    assert state["consecutive_failures"]["a"] == 1


def test_resolve_discord_webhook_parses_literal_secrets_file_and_never_leaks(tmp_path, monkeypatch):
    secrets = tmp_path / ".env.secrets"
    fake_url = "https://discord.com/api/webhooks/123456789/super-secret-token"
    secrets.write_text(
        "# comment\n"
        "export OTHER_KEY=ignore\n"
        f'export PUSHINWEIGHT_DISCORD_ALERT_WEBHOOK_URL="{fake_url}"\n',
        encoding="utf-8",
    )
    assert canary.resolve_discord_webhook_url(env={}, secrets_file=secrets) == fake_url

    # Invalid URL rejected cleanly.
    with pytest.raises(ValueError, match="PUSHINWEIGHT_DISCORD_ALERT_WEBHOOK_URL"):
        canary.resolve_discord_webhook_url(
            env={"PUSHINWEIGHT_DISCORD_ALERT_WEBHOOK_URL": "https://evil.example/hook"},
            secrets_file=secrets,
        )

    # HTTP failure error message must never leak the webhook token.
    def _boom(*args, **kwargs):
        raise HTTPError(fake_url, 401, "Unauthorized", {}, None)

    monkeypatch.setattr(canary, "urlopen", _boom)
    with pytest.raises(RuntimeError) as exc_info:
        canary.send_discord_webhook(fake_url, "hello")
    assert "super-secret-token" not in str(exc_info.value)
    assert "401" in str(exc_info.value)
