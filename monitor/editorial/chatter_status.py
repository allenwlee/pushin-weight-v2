"""Delay age comes from existing successful evaluations, without operations tables."""

from datetime import datetime, timedelta

from django.utils import timezone

from core.models import OriginalContentRun

from .chatter_history import SCOPE, WORKFLOW


def delay_inputs(now=None):
    """Collect pure-DB run timestamps and notice threshold for Chatter delay evaluation."""
    now = now or timezone.now()
    from .chatter_trends import DECISION_SCOPE, TRENDS_SCOPE

    rows = list(
        OriginalContentRun.objects.filter(workflow_key=WORKFLOW, scope_key__in=[SCOPE, TRENDS_SCOPE, DECISION_SCOPE])
        .order_by("-interval")
        .values("outcome__healthy_at", "created_at", "scope_key")[:192]
    )
    successes = []
    for row in rows:
        try:
            at = datetime.fromisoformat(row["outcome__healthy_at"])
            if at.tzinfo and at <= now:
                successes.append(at)
        except (KeyError, ValueError, TypeError):
            continue
    last = max(successes) if successes else None
    starts = [row["created_at"] for row in rows if row.get("created_at") is not None]
    earliest = min(starts) if starts else None
    latest_scope = rows[0]["scope_key"] if rows else SCOPE
    notice = timedelta(hours=3) if latest_scope == TRENDS_SCOPE else timedelta(minutes=90 if latest_scope == DECISION_SCOPE else 45)
    return {
        "last_success_at": last.isoformat() if last else None,
        "earliest_run_at": earliest.isoformat() if earliest else None,
        "notice_seconds": int(notice.total_seconds()),
    }


def delay_from_inputs(inputs, *, now=None, activated_at=None):
    """Compute Chatter delay status from saved run timestamps and live config."""
    now = now or timezone.now()
    last_raw = (inputs or {}).get("last_success_at")
    last = datetime.fromisoformat(last_raw) if last_raw else None
    starts = []
    earliest_raw = (inputs or {}).get("earliest_run_at")
    if earliest_raw:
        starts.append(datetime.fromisoformat(earliest_raw))
    if activated_at is not None:
        starts.append(activated_at)
    activated = min(starts, default=now)
    notice = timedelta(seconds=int((inputs or {}).get("notice_seconds", 45 * 60)))
    return {
        "delayed": now - (last or activated) >= notice,
        "last_success_at": last.isoformat() if last else None,
    }


def delay_status(now=None, *, activated_at=None):
    now = now or timezone.now()
    return delay_from_inputs(delay_inputs(now), now=now, activated_at=activated_at)
