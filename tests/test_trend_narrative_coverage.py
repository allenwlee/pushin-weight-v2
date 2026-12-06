"""TrendNarrative coverage must be owned by settled, exact query receipts."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from core.models import HarvestBacklogWindow
from core.x_cycle_lineage import ScheduledCycleLineage
from monitor import trend_narrative_coverage as coverage

AS_OF = datetime(2026, 11, 21, 12, 0, tzinfo=UTC)
OBSERVED = AS_OF + timedelta(minutes=10)
ALPHA = frozenset({("A", "shared"), ("B1", "alpha query")})
BETA = frozenset({("A", "shared"), ("C1", "beta query")})


@pytest.fixture
def routes(monkeypatch):
    monkeypatch.setattr(coverage, "_query_routes", lambda: {"alpha": ALPHA, "beta": BETA})


def _receipt(monkeypatch, targets, *, start, end, at, incomplete=()):
    calls = [
        SimpleNamespace(call_id=key, query_string=query) for key, query in sorted(targets)
    ]
    with monkeypatch.context() as patch:
        patch.setattr("django.utils.timezone.now", lambda: at - timedelta(seconds=1))
        lineage = ScheduledCycleLineage.start(
            calls,
            limits={"requests": 10, "bytes": 10000, "seconds": 300, "items": 100},
            invocation_id=str(uuid4()),
        )
        for call in calls:
            scope = lineage.begin_call(
                call, since_epoch=int(start.timestamp()), until_epoch=int(end.timestamp())
            )
            complete = call.call_id not in incomplete
            lineage.finish_call(
                scope,
                post_ids=[],
                raw_count=0,
                outcome="ok" if complete else "truncated",
                complete=complete,
            )
        patch.setattr("django.utils.timezone.now", lambda: at)
        lineage.finish(success=not incomplete)


@pytest.mark.requires_postgres
@pytest.mark.django_db
def test_brand_routes_require_exact_receipts_and_only_relevant_backlog(monkeypatch, routes):
    start = AS_OF - timedelta(days=1)
    middle = AS_OF - timedelta(hours=12)
    _receipt(monkeypatch, ALPHA | BETA, start=start, end=middle, at=middle)
    _receipt(
        monkeypatch,
        ALPHA | {("C1", "different beta query")},
        start=middle,
        end=AS_OF,
        at=AS_OF,
    )
    result = coverage.brand_window_coverage(
        ["alpha", "beta", "unmapped"], facts_as_of=AS_OF, observed_at=OBSERVED, window_days=1
    )
    assert result == {
        "alpha": {"state": "sufficient", "reason": "covered", "known_backlog_overlap": False},
        "beta": {"state": "insufficient", "reason": "insufficient_history", "known_backlog_overlap": False},
        "unmapped": {"state": "insufficient", "reason": "unresolved_collection_targets", "known_backlog_overlap": False},
    }

    def add_backlog(brand, *, call_id="C1", call_kind="brand_wide"):
        HarvestBacklogWindow.objects.create(
            brand_id=brand,
            call_id=call_id,
            call_kind=call_kind,
            query_id="q",
            original_since=start,
            original_until=middle,
            remaining_since=start,
            remaining_until=middle,
            reason_code="incomplete",
        )

    add_backlog("beta")
    result = coverage.brand_window_coverage(
        ["alpha", "beta"], facts_as_of=AS_OF, observed_at=OBSERVED, window_days=1
    )
    assert result["alpha"]["state"] == "sufficient"
    assert result["beta"]["reason"] == "known_backlog"

    add_backlog("*")
    result = coverage.brand_window_coverage(
        ["alpha", "beta"], facts_as_of=AS_OF, observed_at=OBSERVED, window_days=1
    )
    assert result["alpha"]["state"] == "sufficient"
    assert result["beta"]["reason"] == "known_backlog"

    add_backlog("*", call_id="A", call_kind="account")
    result = coverage.brand_window_coverage(
        ["alpha", "beta"], facts_as_of=AS_OF, observed_at=OBSERVED, window_days=1
    )
    assert all(item["reason"] == "known_backlog" for item in result.values())


@pytest.mark.requires_postgres
@pytest.mark.django_db
def test_annual_coverage_requires_opening_history_and_in_time_complete_receipts(monkeypatch, routes):
    start = AS_OF - timedelta(days=365)
    middle = AS_OF - timedelta(days=30)
    _receipt(monkeypatch, ALPHA, start=middle, end=AS_OF, at=AS_OF)
    _receipt(
        monkeypatch, ALPHA, start=start, end=middle, at=AS_OF + timedelta(minutes=1),
        incomplete=("B1",),
    )
    _receipt(monkeypatch, ALPHA, start=start, end=middle, at=OBSERVED + timedelta(minutes=1))

    def result(observed_at):
        return coverage.brand_window_coverage(
            ["alpha"], facts_as_of=AS_OF, observed_at=observed_at, window_days=365
        )["alpha"]

    assert result(OBSERVED)["reason"] == "insufficient_history"
    assert result(OBSERVED + timedelta(minutes=1))["state"] == "sufficient"


def test_packed_policy_attribution_matches_the_running_query_plan():
    from monitor.cycle import plan_calls_for_cycle

    planned = {
        (call.call_id, call.query_string)
        for call in plan_calls_for_cycle(coverage.load_config(coverage.Path("config.yaml")))
    }
    routes = coverage._query_routes()

    assert {"minimax", "nemo_megatron"} <= set(routes)
    assert len(routes["nemo_megatron"]) > 2
    assert any(key.startswith("B") for key, _ in routes["minimax"])
    assert all(brand_routes <= planned for brand_routes in routes.values())


@pytest.mark.requires_postgres
@pytest.mark.django_db
def test_shared_cutoff_advances_past_unrelated_failure_but_not_unsettled_run(monkeypatch, routes):
    initial_end = AS_OF - timedelta(minutes=45)
    _receipt(
        monkeypatch, ALPHA | BETA, start=initial_end - timedelta(minutes=20),
        end=initial_end, at=initial_end,
    )
    _receipt(
        monkeypatch, ALPHA | BETA, start=AS_OF - timedelta(minutes=20),
        end=AS_OF, at=AS_OF, incomplete=("C1",),
    )
    future_end = AS_OF + timedelta(minutes=5)
    _receipt(
        monkeypatch, ALPHA | BETA, start=AS_OF - timedelta(minutes=10),
        end=future_end, at=OBSERVED + timedelta(minutes=1),
    )

    assert coverage.latest_trend_facts_cutoff(OBSERVED) == AS_OF
    assert coverage.latest_trend_facts_cutoff(OBSERVED + timedelta(minutes=1)) == future_end


@pytest.mark.requires_postgres
@pytest.mark.django_db
def test_documented_spam_exclusion_bridges_the_same_frozen_routes(monkeypatch, routes):
    start = AS_OF - timedelta(days=1)
    middle = AS_OF - timedelta(hours=12)
    historical = {(role, query + " -from:xxyweb3") for role, query in ALPHA}
    _receipt(monkeypatch, historical, start=start, end=middle, at=middle)
    _receipt(monkeypatch, ALPHA, start=middle, end=AS_OF, at=AS_OF)

    result = coverage.brand_window_coverage(
        ["alpha", "beta"], facts_as_of=AS_OF, observed_at=OBSERVED, window_days=1
    )
    assert result["alpha"]["state"] == "sufficient"
    assert result["beta"]["reason"] == "insufficient_history"
