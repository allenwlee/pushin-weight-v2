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


def test_canary_triage_classifies_failures_and_scrubs_secrets(tmp_path):
    from scripts.probes import canary_triage

    assert (
        canary_triage.classify_failure(
            status=200, elapsed_ms=230, max_ms=8000, reason='missing required marker: id="pulse-grid"'
        )
        == "stale_canary_marker"
    )
    assert (
        canary_triage.classify_failure(
            status=503, elapsed_ms=15200, max_ms=12000, reason="HTTP 503 chart_timeout"
        )
        == "timeout_503"
    )
    assert (
        canary_triage.classify_failure(
            status=500, elapsed_ms=400, max_ms=8000, reason="HTTP 500"
        )
        == "server_5xx"
    )
    assert (
        canary_triage.classify_failure(
            status=200, elapsed_ms=13300, max_ms=12000, reason="latency 13300ms > 12000ms"
        )
        == "latency_budget"
    )
    assert (
        canary_triage.classify_failure(
            status=None, elapsed_ms=18000, max_ms=12000, reason="transport error: timed out"
        )
        == "transport_error"
    )

    dirty = (
        "webhook=https://discord.com/api/webhooks/123/secret-token "
        "db=postgres://user:pass@host:5432/db "
        "auth=Bearer supersecrettoken12345 "
        "render=rnd_abcdef1234567890"
    )
    cleaned = canary_triage.scrub_secrets(dirty)
    assert "secret-token" not in cleaned
    assert "user:pass" not in cleaned
    assert "supersecrettoken12345" not in cleaned
    assert "rnd_abcdef1234567890" not in cleaned

    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    incidents_dir = tmp_path / "incidents"

    def _fake_runner(cmd, timeout_seconds):
        if cmd[0] == "git" and "fetch" in cmd:
            return 0, "", ""
        if cmd[0] == "git" and "log" in cmd:
            return 0, "34ed6cfe feat(pulse): P2 UI\n monitor/templates/monitor/pulse.html | 12 +++---\n", ""
        if cmd[0] == "render" and "psql" in cmd:
            return 0, "each.brand_post_facts.v1 | 2026-12-10 | 165\n", ""
        if cmd[0] == "render" and "logs" in cmd:
            return 124, "", "timed out after 10s"
        return 1, "", "unexpected command"

    failing = [
        canary.CanaryCheckResult(
            name="pulse_shell",
            route_name="pulse",
            path="/pulse",
            ok=False,
            status=200,
            elapsed_ms=230,
            max_ms=8000,
            reason='missing required marker: id="pulse-grid"',
        ),
        canary.CanaryCheckResult(
            name="each_chart_sentiment_365d",
            route_name="dashboard_each_chart",
            path="/dashboard/each/chart/?brand=llama&tab=sentiment&window=365&locale=en&tz=Asia%2FTokyo",
            ok=False,
            status=503,
            elapsed_ms=15300,
            max_ms=12000,
            reason="HTTP 503 chart_timeout",
        ),
    ]
    now = datetime(2026, 12, 11, 1, 15, 30, tzinfo=UTC)  # 10:15:30 JST
    report = canary_triage.run_triage(
        failing,
        base_url="https://pushinweight-web.onrender.com",
        now_utc=now,
        repo_dir=repo_dir,
        incidents_dir=incidents_dir,
        runner=_fake_runner,
    )
    assert report.packet_path.name == "2026-12-11-101530.md"
    assert report.packet_path.exists()
    text = report.packet_path.read_text(encoding="utf-8")
    assert "monitor/templates/monitor/pulse.html" in text
    assert "each.brand_post_facts.v1" in text
    assert "timed out after 10s" in text
    assert "Packet:" in report.discord_snippet
    assert str(report.packet_path) in report.discord_snippet


def test_canary_main_triage_on_alert_attaches_only_on_open_and_survives_errors(
    tmp_path, monkeypatch
):
    from scripts.probes import canary_triage

    state_file = tmp_path / "canary_state.json"
    incidents_dir = tmp_path / "incidents"
    secrets_file = tmp_path / ".env.secrets"
    secrets_file.write_text(
        "export PUSHINWEIGHT_DISCORD_ALERT_WEBHOOK_URL=https://discord.com/api/webhooks/111/tok\n",
        encoding="utf-8",
    )

    failing_result = canary.CanaryCheckResult(
        name="each_chart_sentiment_365d",
        route_name="dashboard_each_chart",
        path="/dashboard/each/chart/?brand=llama&tab=sentiment&window=365&locale=en&tz=Asia%2FTokyo",
        ok=False,
        status=503,
        elapsed_ms=15300,
        max_ms=12000,
        reason="HTTP 503 chart_timeout",
    )
    sent_messages: list[str] = []

    monkeypatch.setattr(canary, "run_canary_checks", lambda *a, **kw: [failing_result])
    monkeypatch.setattr(
        canary,
        "send_discord_webhook",
        lambda url, content, **kw: sent_messages.append(content) or 204,
    )

    fake_packet = incidents_dir / "2026-12-11-102000.md"
    monkeypatch.setattr(
        canary_triage,
        "run_triage",
        lambda *a, **kw: canary_triage.TriageReport(
            packet_path=fake_packet,
            primary_category="timeout_503",
            findings=(),
            summary_paragraph="Timed out on 365d.",
            discord_snippet=f"**Auto-Triage (`timeout_503`):** Timed out on 365d.\nPacket: `{fake_packet}`",
        ),
    )

    base_argv = [
        "--only",
        "home_chart_json_365d",
        "--notify-discord",
        "--triage-on-alert",
        "--state-file",
        str(state_file),
        "--secrets-file",
        str(secrets_file),
        "--incidents-dir",
        str(incidents_dir),
    ]
    # Fail #1: below threshold (2), no alert and no triage.
    assert canary.main(base_argv) == 1
    assert len(sent_messages) == 0

    # Fail #2: opens incident -> attaches Auto-Triage snippet to Discord message.
    assert canary.main(base_argv) == 1
    assert len(sent_messages) == 1
    assert len(sent_messages[0]) <= 1950
    assert "**Auto-Triage (`timeout_503`):**" in sent_messages[0]
    assert str(fake_packet) in sent_messages[0]

    # Even if triage raises, Discord alert still fires cleanly on open.
    state_file.unlink()
    sent_messages.clear()
    monkeypatch.setattr(
        canary_triage,
        "run_triage",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("render cli crashed")),
    )
    assert canary.main(base_argv) == 1
    assert canary.main(base_argv) == 1
    assert len(sent_messages) == 1
    assert "Auto-triage skipped (RuntimeError)." in sent_messages[0]


def test_canary_triage_queue_health_detects_flood_zombie_and_stall():
    from scripts.probes import canary_triage

    findings = canary_triage.evaluate_queue_health(
        {
            "product_verification_proposals": {"pending": 29681, "new_24h": 4500, "reviewed_14d": 0},
            "profile_movement_candidates": {"pending": 120, "new_24h": 15, "reviewed_14d": 0},
            "pulse_dossiers": {"new_12h": 0, "new_24h": 10},
        }
    )
    by_name = {f.queue_name: f.status for f in findings}
    assert by_name["product_verification_proposals"] == "flood"
    assert by_name["profile_movement_candidates"] == "zombie"
    assert by_name["pulse_dossiers"] == "stalled"

    healthy = canary_triage.evaluate_queue_health(
        {
            "product_verification_proposals": {"pending": 29681, "new_24h": 0, "reviewed_14d": 0},
            "profile_movement_candidates": {"pending": 10, "new_24h": 2, "reviewed_14d": 3},
            "pulse_dossiers": {"new_12h": 40, "new_24h": 120},
        }
    )
    assert all(f.status == "ok" for f in healthy)

    err = canary_triage.run_queue_health_check(
        runner=lambda cmd, timeout: (124, "", "timed out after 10s")
    )
    assert len(err) == 1 and err[0].status == "error"
