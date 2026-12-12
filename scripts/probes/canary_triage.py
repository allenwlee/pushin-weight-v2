#!/usr/bin/env python3
"""Read-only auto-diagnose collector for PushinWeight public canary alerts.

Pure Python standard library. Invoked automatically by public_surface_canary.py
(--triage-on-alert) when an incident transitions GREEN -> RED, or manually via:

  python3 scripts/probes/canary_triage.py --triage-now

Strictly read-only: never writes to Postgres, never modifies git state, never
triggers deploys, and never prints or stores credentials.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

JST = ZoneInfo("Asia/Tokyo")
DEFAULT_REPO_DIR = Path("/Users/fuchitalee/development/pushin-weight-v2")
DEFAULT_INCIDENTS_DIR = Path.home() / ".local/state/pushinweight/incidents"
DEFAULT_PROD_DB_ID = "dpg-d9koekqjobas73fvjqng-a"
DEFAULT_WEB_SERVICE_ID = "srv-d9go2breo5us73cg6vqg"
DEFAULT_CRON_SERVICE_ID = "crn-dbc33qhsrm7s739g28dg"

# Strict read-only SQL: materialization freshness + active slow queries (>2s).
READONLY_PROD_SQL = """
SELECT dataset_key, cutoff, refreshed_at, dirty_since, array_length(dirty_post_ids, 1) AS n_dirty
FROM materialization_state
ORDER BY dataset_key;
SELECT pid, state,
       round(extract(epoch FROM (now() - query_start))::numeric, 1) AS secs,
       wait_event_type, wait_event,
       left(regexp_replace(query, E'\\\\s+', ' ', 'g'), 140) AS query
FROM pg_stat_activity
WHERE datname = current_database()
  AND state <> 'idle'
  AND pid <> pg_backend_pid()
  AND now() - query_start > interval '2 seconds'
ORDER BY secs DESC
LIMIT 10;
""".strip()

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"https://discord(?:app)?\.com/api/webhooks/\S+"), "[REDACTED_DISCORD_WEBHOOK]"),
    (re.compile(r"postgres(?:ql)?://[^\s'\"`]+"), "[REDACTED_DATABASE_URL]"),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{12,}"), r"\1[REDACTED_TOKEN]"),
    (re.compile(r"\brnd_[A-Za-z0-9_\-]{12,}\b"), "[REDACTED_RENDER_KEY]"),
)

CommandRunner = Callable[[Sequence[str], float], tuple[int, str, str]]


@dataclass(frozen=True)
class TriageFinding:
    """Classified failure for one failing canary check."""

    name: str
    path: str
    status: int | None
    elapsed_ms: int
    max_ms: int
    reason: str
    category: str


@dataclass(frozen=True)
class TriageReport:
    """Result of a read-only incident triage run."""

    packet_path: Path
    primary_category: str
    findings: tuple[TriageFinding, ...]
    summary_paragraph: str
    discord_snippet: str


def scrub_secrets(text: str) -> str:
    """Remove accidental URLs with credentials, bearer tokens, or webhooks."""
    cleaned = text
    for pattern, replacement in _SECRET_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned


def classify_failure(
    *,
    status: int | None,
    elapsed_ms: int,
    max_ms: int,
    reason: str,
) -> str:
    """Classify one failing canary check into a concrete diagnostic bucket."""
    lower = (reason or "").lower()
    if status is None:
        return "transport_error"
    if status == 503 or "chart_timeout" in lower or "timeout" in lower:
        return "timeout_503"
    if status >= 500:
        return "server_5xx"
    if status in (301, 302, 303, 307, 308, 401, 403) or "login" in lower:
        return "auth_or_redirect"
    if status == 200 and "missing required marker" in lower:
        return "stale_canary_marker"
    if status == 200 and ("latency" in lower or elapsed_ms > max_ms):
        return "latency_budget"
    return "contract_violation"


def default_command_runner(cmd: Sequence[str], timeout_seconds: float) -> tuple[int, str, str]:
    """Run one read-only subprocess with a hard timeout."""
    env = os.environ.copy()
    # Ensure Homebrew tools (render, git) are discoverable under launchd minimal PATH.
    path_parts = env.get("PATH", "").split(":")
    for extra in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"):
        if extra not in path_parts:
            path_parts.insert(0, extra)
    env["PATH"] = ":".join(p for p in path_parts if p)
    try:
        proc = subprocess.run(
            list(cmd),
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
            env=env,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"timed out after {timeout_seconds:.0f}s"
    except FileNotFoundError as exc:
        return 127, "", f"command not found: {exc.filename}"
    except OSError as exc:
        return 126, "", f"os error: {exc}"


def _run_section(
    runner: CommandRunner,
    cmd: Sequence[str],
    *,
    timeout_seconds: float,
    max_lines: int = 40,
) -> tuple[bool, str]:
    code, stdout, stderr = runner(cmd, timeout_seconds)
    raw = stdout.strip() if code == 0 else (stderr.strip() or stdout.strip() or f"exit {code}")
    cleaned = scrub_secrets(raw)
    lines = cleaned.splitlines()
    if len(lines) > max_lines:
        lines = [*lines[:max_lines], f"... ({len(lines) - max_lines} more lines truncated)"]
    return code == 0, "\n".join(lines) if lines else "(no output)"


def _collect_recent_commits(
    runner: CommandRunner,
    repo_dir: Path,
    *,
    timeout_seconds: float = 8.0,
) -> tuple[bool, str, list[str]]:
    if not repo_dir.exists():
        return False, f"repo directory not found: {repo_dir}", []
    # Best-effort fetch; if offline or busy, fall back to local origin/main ref.
    runner(["git", "-C", str(repo_dir), "fetch", "origin", "main", "--quiet"], timeout_seconds)
    ok, stat_text = _run_section(
        runner,
        ["git", "-C", str(repo_dir), "log", "origin/main", "--stat", "-n", "5"],
        timeout_seconds=timeout_seconds,
        max_lines=60,
    )
    touched_templates: list[str] = []
    if ok:
        for line in stat_text.splitlines():
            if "monitor/templates/" in line or "monitor/views.py" in line or "monitor/pulse_views.py" in line:
                touched_templates.append(line.strip().split("|")[0].strip())
    return ok, stat_text, touched_templates


def _collect_prod_db_state(
    runner: CommandRunner,
    prod_db_id: str,
    *,
    timeout_seconds: float = 10.0,
) -> tuple[bool, str]:
    return _run_section(
        runner,
        ["render", "psql", prod_db_id, "--command", READONLY_PROD_SQL],
        timeout_seconds=timeout_seconds,
        max_lines=50,
    )


def _collect_render_logs(
    runner: CommandRunner,
    resource_id: str,
    *,
    limit: int = 20,
    timeout_seconds: float = 10.0,
) -> tuple[bool, str]:
    return _run_section(
        runner,
        ["render", "logs", "--resources", resource_id, "--limit", str(limit), "--output", "text"],
        timeout_seconds=timeout_seconds,
        max_lines=limit + 5,
    )


def _build_summary_paragraph(
    findings: Sequence[TriageFinding],
    *,
    touched_templates: Sequence[str],
    db_ok: bool,
    db_text: str,
) -> tuple[str, str]:
    if not findings:
        return "none", "No failing canary checks provided."

    counts = Counter(item.category for item in findings)
    primary_category = counts.most_common(1)[0][0]
    parts: list[str] = []

    category_labels = ", ".join(f"{cat} ({n})" for cat, n in counts.most_common())
    parts.append(f"Classified {len(findings)} failure(s): {category_labels}.")

    if "stale_canary_marker" in counts:
        names = ", ".join(f.name for f in findings if f.category == "stale_canary_marker")
        if touched_templates:
            parts.append(
                f"HTTP 200 marker mismatch on {names}; recent origin/main commits modified "
                f"{', '.join(touched_templates[:3])} (likely stale canary selector, not an outage)."
            )
        else:
            parts.append(
                f"HTTP 200 marker mismatch on {names} (likely template change vs canary selector)."
            )

    if "timeout_503" in counts or "latency_budget" in counts:
        slow_names = ", ".join(
            f"{f.name} ({f.elapsed_ms}ms)"
            for f in findings
            if f.category in {"timeout_503", "latency_budget"}
        )
        parts.append(f"Slow/timed-out endpoints: {slow_names}.")
        if db_ok and "each.brand_post_facts.v1" in db_text:
            parts.append("Captured live materialization_state and pg_stat_activity (>2s) in packet.")
        elif not db_ok:
            parts.append("Prod DB snapshot unavailable (check Render CLI/network).")

    if "server_5xx" in counts:
        err_names = ", ".join(f"{f.name} ({f.status})" for f in findings if f.category == "server_5xx")
        parts.append(f"Server 5xx errors on {err_names}; inspect pushinweight-web log tail in packet.")

    if "transport_error" in counts:
        tr_names = ", ".join(f.name for f in findings if f.category == "transport_error")
        parts.append(f"Network/transport errors on {tr_names}.")

    return primary_category, " ".join(parts)


def _format_jst_filename(now_utc: datetime) -> str:
    return now_utc.astimezone(JST).strftime("%Y-%m-%d-%H%M%S") + ".md"


def _format_jst_display(now_utc: datetime) -> str:
    return now_utc.astimezone(JST).strftime("%Y-%m-%d %H:%M:%S JST")


def run_triage(
    failing_checks: Sequence[Any],
    *,
    base_url: str,
    now_utc: datetime | None = None,
    repo_dir: Path = DEFAULT_REPO_DIR,
    incidents_dir: Path = DEFAULT_INCIDENTS_DIR,
    prod_db_id: str = DEFAULT_PROD_DB_ID,
    web_service_id: str = DEFAULT_WEB_SERVICE_ID,
    cron_service_id: str = DEFAULT_CRON_SERVICE_ID,
    runner: CommandRunner = default_command_runner,
    timeout_seconds: float = 10.0,
) -> TriageReport:
    """Collect read-only diagnostics, write JST incident packet, and return summary."""
    at = now_utc or datetime.now(UTC)
    findings = tuple(
        TriageFinding(
            name=str(getattr(item, "name", item.get("name", "unknown") if isinstance(item, dict) else "unknown")),
            path=str(getattr(item, "path", item.get("path", "") if isinstance(item, dict) else "")),
            status=getattr(item, "status", item.get("status") if isinstance(item, dict) else None),
            elapsed_ms=int(getattr(item, "elapsed_ms", item.get("elapsed_ms", 0) if isinstance(item, dict) else 0)),
            max_ms=int(getattr(item, "max_ms", item.get("max_ms", 0) if isinstance(item, dict) else 0)),
            reason=str(getattr(item, "reason", item.get("reason", "") if isinstance(item, dict) else "")),
            category=classify_failure(
                status=getattr(item, "status", item.get("status") if isinstance(item, dict) else None),
                elapsed_ms=int(getattr(item, "elapsed_ms", item.get("elapsed_ms", 0) if isinstance(item, dict) else 0)),
                max_ms=int(getattr(item, "max_ms", item.get("max_ms", 0) if isinstance(item, dict) else 0)),
                reason=str(getattr(item, "reason", item.get("reason", "") if isinstance(item, dict) else "")),
            ),
        )
        for item in failing_checks
    )

    git_ok, git_text, touched_templates = _collect_recent_commits(
        runner, repo_dir, timeout_seconds=min(timeout_seconds, 8.0)
    )
    db_ok, db_text = _collect_prod_db_state(
        runner, prod_db_id, timeout_seconds=timeout_seconds
    )
    web_ok, web_logs = _collect_render_logs(
        runner, web_service_id, limit=20, timeout_seconds=timeout_seconds
    )
    cron_ok, cron_logs = _collect_render_logs(
        runner, cron_service_id, limit=20, timeout_seconds=timeout_seconds
    )

    primary_category, summary_paragraph = _build_summary_paragraph(
        findings,
        touched_templates=touched_templates,
        db_ok=db_ok,
        db_text=db_text,
    )

    incidents_dir.mkdir(parents=True, exist_ok=True)
    packet_path = incidents_dir / _format_jst_filename(at)
    lines = [
        f"# PushinWeight Canary Incident Packet — {_format_jst_display(at)}",
        "",
        f"- **Target:** `{base_url}`",
        f"- **Primary classification:** `{primary_category}`",
        f"- **Failing checks:** {len(findings)}",
        "",
        "## Root-Cause Summary",
        "",
        summary_paragraph,
        "",
        "## Failing Checks",
        "",
        "| Check | Category | Status | Latency | Reason |",
        "|---|---|---:|---:|---|",
    ]
    for f in findings:
        status_label = str(f.status) if f.status is not None else "ERR"
        safe_reason = scrub_secrets(f.reason).replace("|", "\\|")
        lines.append(
            f"| `{f.name}` | `{f.category}` | `{status_label}` | {f.elapsed_ms}ms / {f.max_ms}ms | {safe_reason} |"
        )

    lines.extend(
        [
            "",
            f"## Recent `origin/main` Commits ({'OK' if git_ok else 'UNAVAILABLE'})",
            "",
            "```text",
            git_text,
            "```",
            "",
            f"## Production `materialization_state` & Active Queries > 2s ({'OK' if db_ok else 'UNAVAILABLE'})",
            "",
            "```text",
            db_text,
            "```",
            "",
            f"## `pushinweight-web` Recent Logs ({'OK' if web_ok else 'UNAVAILABLE'})",
            "",
            "```text",
            web_logs,
            "```",
            "",
            f"## `pushinweight-home-counts` Recent Logs ({'OK' if cron_ok else 'UNAVAILABLE'})",
            "",
            "```text",
            cron_logs,
            "```",
            "",
        ]
    )

    tmp_path = packet_path.with_suffix(".md.tmp")
    tmp_path.write_text("\n".join(lines), encoding="utf-8")
    os.replace(tmp_path, packet_path)

    compact_summary = summary_paragraph[:320] + ("…" if len(summary_paragraph) > 320 else "")
    discord_snippet = (
        f"**Auto-Triage (`{primary_category}`):** {compact_summary}\n"
        f"Packet: `{packet_path}`"
    )
    return TriageReport(
        packet_path=packet_path,
        primary_category=primary_category,
        findings=findings,
        summary_paragraph=summary_paragraph,
        discord_snippet=discord_snippet,
    )


READONLY_QUEUE_HEALTH_SQL = """
SELECT json_build_object(
    'product_verification_proposals', (
        SELECT json_build_object(
            'pending', count(*) FILTER (WHERE review_status = 'pending'),
            'new_24h', count(*) FILTER (WHERE created_at >= now() - interval '24 hours'),
            'reviewed_14d', count(*) FILTER (WHERE review_status <> 'pending' AND reviewed_at >= now() - interval '14 days')
        )
        FROM product_verification_proposals
    ),
    'profile_movement_candidates', (
        SELECT json_build_object(
            'pending', count(*) FILTER (WHERE status = 'pending'),
            'new_24h', count(*) FILTER (WHERE created_at >= now() - interval '24 hours'),
            'reviewed_14d', count(*) FILTER (WHERE status <> 'pending' AND updated_at >= now() - interval '14 days')
        )
        FROM profile_movement_candidates
    ),
    'pulse_dossiers', (
        SELECT json_build_object(
            'new_12h', count(*) FILTER (WHERE d.created_at >= now() - interval '12 hours'),
            'new_24h', count(*) FILTER (WHERE d.created_at >= now() - interval '24 hours')
        )
        FROM event_dossiers d
        JOIN event_kinds k ON k.id = d.event_kind_id
        WHERE k.code = 'product_release'
    )
)::text;
""".strip()


@dataclass(frozen=True)
class QueueHealthFinding:
    """Evaluated health signal for one operational or human-review queue."""

    queue_name: str
    status: str  # "ok", "flood", "zombie", "stalled", "error"
    detail: str


def evaluate_queue_health(snapshot: dict[str, Any]) -> tuple[QueueHealthFinding, ...]:
    """Detect backlog floods, zombie human-review queues, and stalled Pulse intake."""
    findings: list[QueueHealthFinding] = []

    pvp = snapshot.get("product_verification_proposals") or {}
    pvp_new_24h = int(pvp.get("new_24h") or 0)
    pvp_pending = int(pvp.get("pending") or 0)
    if pvp_new_24h > 0:
        findings.append(
            QueueHealthFinding(
                "product_verification_proposals",
                "flood",
                f"Retired proposal writer still inserted {pvp_new_24h} rows in last 24h (pending={pvp_pending})",
            )
        )
    else:
        findings.append(
            QueueHealthFinding(
                "product_verification_proposals",
                "ok",
                f"0 new rows in 24h (historical pending={pvp_pending})",
            )
        )

    pmc = snapshot.get("profile_movement_candidates") or {}
    pmc_pending = int(pmc.get("pending") or 0)
    pmc_new_24h = int(pmc.get("new_24h") or 0)
    pmc_rev_14d = int(pmc.get("reviewed_14d") or 0)
    if pmc_pending > 500 or pmc_new_24h > 250:
        findings.append(
            QueueHealthFinding(
                "profile_movement_candidates",
                "flood",
                f"pending={pmc_pending}, new_24h={pmc_new_24h}, reviewed_14d={pmc_rev_14d}",
            )
        )
    elif pmc_pending > 50 and pmc_rev_14d == 0:
        findings.append(
            QueueHealthFinding(
                "profile_movement_candidates",
                "zombie",
                f"pending={pmc_pending} with 0 human reviews in 14d (new_24h={pmc_new_24h})",
            )
        )
    else:
        findings.append(
            QueueHealthFinding(
                "profile_movement_candidates",
                "ok",
                f"pending={pmc_pending}, new_24h={pmc_new_24h}, reviewed_14d={pmc_rev_14d}",
            )
        )

    pulse = snapshot.get("pulse_dossiers") or {}
    pulse_12h = int(pulse.get("new_12h") or 0)
    pulse_24h = int(pulse.get("new_24h") or 0)
    if pulse_12h == 0:
        findings.append(
            QueueHealthFinding(
                "pulse_dossiers",
                "stalled",
                f"0 new product_release dossiers in last 12h (new_24h={pulse_24h})",
            )
        )
    else:
        findings.append(
            QueueHealthFinding(
                "pulse_dossiers",
                "ok",
                f"new_12h={pulse_12h}, new_24h={pulse_24h}",
            )
        )

    return tuple(findings)


def run_queue_health_check(
    *,
    prod_db_id: str = DEFAULT_PROD_DB_ID,
    runner: CommandRunner = default_command_runner,
    timeout_seconds: float = 10.0,
) -> tuple[QueueHealthFinding, ...]:
    """Run read-only queue-health & zombie-queue SQL against production Postgres."""
    import json  # noqa: PLC0415

    code, stdout, stderr = runner(
        ["render", "psql", prod_db_id, "--command", READONLY_QUEUE_HEALTH_SQL],
        timeout_seconds,
    )
    if code != 0:
        detail = scrub_secrets((stderr or stdout or f"exit {code}").strip())[:160]
        return (QueueHealthFinding("queue_health_probe", "error", detail),)

    json_line = ""
    for line in stdout.splitlines():
        stripped = line.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            json_line = stripped
            break
    if not json_line:
        return (QueueHealthFinding("queue_health_probe", "error", "no JSON payload in psql output"),)

    try:
        snapshot = json.loads(json_line)
    except json.JSONDecodeError as exc:
        return (QueueHealthFinding("queue_health_probe", "error", f"invalid JSON: {exc}"),)
    return evaluate_queue_health(snapshot)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="PushinWeight read-only canary incident triage.")
    parser.add_argument(
        "--triage-now",
        action="store_true",
        help="Run the live canary checks and generate a read-only incident packet for any failures (or health snapshot if all pass).",
    )
    parser.add_argument(
        "--check-queues",
        action="store_true",
        help="Run read-only backlog-flood, zombie-queue, and Pulse-stall checks against prod Postgres.",
    )
    parser.add_argument(
        "--base-url",
        default="https://pushinweight-web.onrender.com",
        help="Target origin URL for --triage-now.",
    )
    parser.add_argument(
        "--only",
        default="",
        help="Optional comma-separated subset of canary check names for --triage-now.",
    )
    parser.add_argument("--repo-dir", type=Path, default=DEFAULT_REPO_DIR)
    parser.add_argument("--incidents-dir", type=Path, default=DEFAULT_INCIDENTS_DIR)
    parser.add_argument("--timeout-seconds", type=float, default=10.0)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    if args.check_queues:
        findings = run_queue_health_check(timeout_seconds=args.timeout_seconds)
        any_bad = False
        for item in findings:
            tag = "PASS" if item.status == "ok" else item.status.upper()
            print(f"[{tag}] {item.queue_name:<32} {item.detail}")
            if item.status != "ok":
                any_bad = True
        return 1 if any_bad else 0

    if not args.triage_now:
        print("Pass --triage-now or --check-queues to run read-only diagnostics.", file=sys.stderr)
        return 2

    # Allow importing sibling public_surface_canary.py whether run from repo or standalone dir.
    script_dir = str(Path(__file__).resolve().parent)
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)
    import public_surface_canary as canary  # noqa: PLC0415

    checks = canary.CANARY_CHECKS
    if args.only:
        wanted = {name.strip() for name in args.only.split(",") if name.strip()}
        checks = tuple(c for c in canary.CANARY_CHECKS if c.name in wanted)

    results = canary.run_canary_checks(args.base_url, checks)
    failing = [r for r in results if not r.ok]
    report = run_triage(
        failing,
        base_url=args.base_url,
        repo_dir=args.repo_dir,
        incidents_dir=args.incidents_dir,
        timeout_seconds=args.timeout_seconds,
    )
    print(f"Incident packet written: {report.packet_path}")
    print(report.discord_snippet)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
