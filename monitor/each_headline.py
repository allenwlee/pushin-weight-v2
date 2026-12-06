"""Shared, provider-free headline context for Each page and narrow refresh."""
from __future__ import annotations

from django.utils import timezone

from monitor.each_request_budget import EachRequestBudget
from monitor.trend_narrative_projection import project_trend_narrative


def headline_context(*, brand: str | None, window_days: int, locale: str, now=None):
    requested_at = now or timezone.now()
    with EachRequestBudget(seconds=3) as budget, budget.query_scope():
        narrative = project_trend_narrative(
            window_days, locale=locale,
            selected_brand_keys=[brand] if brand else [],
            hourly_roster=[brand] if brand else [],
            now=requested_at, computed_at=requested_at.isoformat(),
        )
        return {
            'trend_narrative': narrative, 'top_voices': [],
            'active_locale': locale,
            'is_zh_chrome': locale.lower().replace('-', '_') in {'zh', 'zh_cn', 'zh_hans'},
            'is_ja_chrome': locale.lower().split('-')[0] == 'ja',
        }
