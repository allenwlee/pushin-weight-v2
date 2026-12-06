"""Compatibility adapter for the editorial harvest completion notification."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class NarrativeDispatchResult:
    status: str
    task_id: str = ""


def dispatch_harvest_completion(
    stats: dict[str, Any], *, dry_run: bool
) -> NarrativeDispatchResult:
    """Keep the harvest editorial handoff independent of the hourly summary."""
    envelope = _eligible_envelope(stats, dry_run=dry_run)
    if envelope is None:
        return NarrativeDispatchResult(status="ineligible")

    from monitor.editorial.dispatch import dispatch_editorial

    dispatch_editorial(envelope)
    return NarrativeDispatchResult(status="retired")


def _eligible_envelope(
    stats: dict[str, Any],
    *,
    dry_run: bool,
) -> dict[str, Any] | None:
    source_cycle_id = str(stats.get("run_id") or "")
    completed_at = str(stats.get("finished_at") or "")
    outcome = str(stats.get("status") or "")
    if (
        dry_run
        or outcome not in {"completed", "degraded"}
        or not source_cycle_id
        or not completed_at
    ):
        return None
    return {
        "schema_version": 1,
        "source_cycle_id": source_cycle_id,
        "completed_at": completed_at,
        "outcome": outcome,
        "dry_run": False,
    }
