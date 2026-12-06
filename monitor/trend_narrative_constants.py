"""Shared identity for the hourly Finance Trend Summary."""

import os
from datetime import UTC, datetime

HOURLY_WORKFLOW = "hourly-finance-trend-summary"

HOUR_SOURCE_PREFIX = "hourly-finance:"


def hourly_runtime_enabled() -> bool:
    return os.environ.get("X_MONITOR_HOURLY_FINANCE_SUMMARY", "").lower() in {"1", "true", "yes"}


def hourly_source_slot(source: str) -> datetime | None:
    if not source.startswith(HOUR_SOURCE_PREFIX):
        return None
    try:
        return datetime.fromtimestamp(int(source.removeprefix(HOUR_SOURCE_PREFIX)), tz=UTC)
    except (ValueError, OverflowError, OSError):
        return None
