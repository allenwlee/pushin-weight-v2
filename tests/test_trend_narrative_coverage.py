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


@pytest.mark.parametrize(
    ("days", "allowance_minutes"),
    [(1, 72), (3, 216), (7, 504), (30, 2160), (90, 3024), (365, 6984)],
)
def test_missing_time_allowance_uses_duration(days, allowance_minutes):
    assert coverage.missing_time_allowance(timedelta(days=days)) == timedelta(
        minutes=allowance_minutes
    )


@pytest.fixture
def routes(monkeypatch):
    monkeypatch.setattr(coverage, "_query_routes", lambda: {"alpha": ALPHA, "beta": BETA})


def _receipt(monkeypatch, targets, *, start, end, at, incomplete=(), replay_window_id=None):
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
                call, since_epoch=int(start.timestamp()), until_epoch=int(end.timestamp()),
                replay_window_id=replay_window_id,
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


def _backlog(monkeypatch, brand, *, start, end, call_id, kind, at=AS_OF):
    with monkeypatch.context() as patch:
        patch.setattr("django.utils.timezone.now", lambda: at)
        return HarvestBacklogWindow.objects.create(
            brand_id=brand,
            call_id=call_id,
            call_kind=kind,
            query_id=call_id,
            original_since=start,
            original_until=end,
            remaining_since=start,
            remaining_until=end,
            reason_code="incomplete",
        )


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
    assert result["alpha"] == {
        "state": "sufficient", "reason": "covered", "known_backlog_overlap": False,
        "covered_intervals": ((start, AS_OF),), "missing_microseconds": 0,
        "expected_microseconds": 86_400_000_000, "allows_window_direction": True,
    }
    assert result["beta"]["state"] == "partial"
    assert result["beta"]["covered_intervals"] == ((start, middle),)
    assert result["unmapped"]["reason"] == "mostly_missing"

    # The packed cursor happens to name alpha, but only beta requires its route.
    _backlog(monkeypatch, "alpha", start=start, end=middle, call_id="C1", kind="brand_wide")
    result = coverage.brand_window_coverage(
        ["alpha", "beta"], facts_as_of=AS_OF, observed_at=OBSERVED, window_days=1
    )
    assert result["alpha"]["state"] == "sufficient"
    assert result["beta"]["state"] == "insufficient"
    assert result["beta"]["known_backlog_overlap"]

    _backlog(monkeypatch, "*", start=start, end=middle, call_id="A", kind="account")
    result = coverage.brand_window_coverage(
        ["alpha", "beta"], facts_as_of=AS_OF, observed_at=OBSERVED, window_days=1
    )
    assert result["alpha"]["covered_intervals"] == ((middle, AS_OF),)
    assert result["alpha"]["reason"] == "known_backlog"
    assert all(item["known_backlog_overlap"] for item in result.values())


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

    assert result(OBSERVED)["reason"] == "mostly_missing"
    assert result(OBSERVED + timedelta(minutes=1))["state"] == "sufficient"


@pytest.mark.requires_postgres
@pytest.mark.django_db
def test_annual_opening_gap_limits_direction_even_inside_allowance(monkeypatch, routes):
    start = AS_OF - timedelta(days=365)
    first_receipt = start + timedelta(days=2)
    _receipt(monkeypatch, ALPHA, start=first_receipt, end=AS_OF, at=AS_OF)

    result = coverage.brand_window_coverage(
        ["alpha"], facts_as_of=AS_OF, observed_at=OBSERVED, window_days=365,
    )["alpha"]

    assert result["state"] == "partial"
    assert result["covered_intervals"] == ((first_receipt, AS_OF),)
    assert not result["allows_window_direction"]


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
    assert result["beta"]["reason"] == "mostly_missing"


@pytest.mark.requires_postgres
@pytest.mark.django_db
def test_partial_route_overlap_and_half_window_stop(monkeypatch, routes):
    start = AS_OF - timedelta(days=1)
    middle = start + timedelta(hours=12)
    _receipt(monkeypatch, {("A", "shared")}, start=start, end=AS_OF, at=AS_OF)
    _receipt(monkeypatch, {("B1", "alpha query")}, start=start, end=middle, at=middle)
    _receipt(
        monkeypatch,
        {("C1", "beta query")},
        start=start,
        end=middle - timedelta(seconds=1),
        at=middle,
    )

    result = coverage.brand_window_coverage(
        ["alpha", "beta"], facts_as_of=AS_OF, observed_at=OBSERVED, window_days=1
    )

    alpha = result["alpha"]
    assert alpha["state"] == "partial"
    assert alpha["covered_intervals"] == ((start, middle),)
    assert alpha["missing_microseconds"] * 2 == alpha["expected_microseconds"]
    assert not alpha["allows_window_direction"]
    beta = result["beta"]
    assert beta["state"] == "insufficient"
    assert beta["reason"] == "mostly_missing"
    assert beta["missing_microseconds"] * 2 > beta["expected_microseconds"]


@pytest.mark.requires_postgres
@pytest.mark.django_db
def test_monthly_coverage_unions_receipts_and_subtracts_overlapping_brand_debt(monkeypatch, routes):
    start = AS_OF - timedelta(days=30)
    middle = start + timedelta(days=15)
    gap_start, gap_end = middle + timedelta(hours=1), middle + timedelta(hours=3)
    _receipt(
        monkeypatch, ALPHA | BETA, start=start - timedelta(hours=3),
        end=middle + timedelta(hours=1), at=middle + timedelta(hours=1),
    )
    _receipt(monkeypatch, ALPHA | BETA, start=middle, end=AS_OF, at=AS_OF)
    _backlog(monkeypatch, "alpha", start=gap_start, end=gap_end, call_id="brand-account", kind="account")
    _backlog(
        monkeypatch, "alpha", start=gap_start + timedelta(minutes=30), end=gap_end,
        call_id="other-account", kind="account",
    )
    _backlog(
        monkeypatch, "*", start=middle, end=gap_start,
        call_id="A", kind="account", at=OBSERVED + timedelta(seconds=1),
    )

    result = coverage.brand_window_coverage(
        ["alpha", "beta"], facts_as_of=AS_OF, observed_at=OBSERVED, window_days=30,
    )

    assert result["alpha"]["covered_intervals"] == ((start, gap_start), (gap_end, AS_OF))
    assert result["alpha"]["missing_microseconds"] == 7_200_000_000
    assert result["alpha"]["allows_window_direction"]
    assert result["beta"]["covered_intervals"] == ((start, AS_OF),)
    assert result["beta"]["state"] == "sufficient"


@pytest.mark.requires_postgres
@pytest.mark.django_db
def test_reconciled_exact_replay_widens_coverage_at_same_cutoff(monkeypatch, routes):
    start = AS_OF - timedelta(days=1)
    gap_start = start + timedelta(hours=7)
    gap_end = gap_start + timedelta(hours=1)
    _receipt(monkeypatch, ALPHA, start=start, end=gap_start, at=gap_start)
    _receipt(monkeypatch, ALPHA, start=gap_end, end=AS_OF, at=AS_OF)
    debt = _backlog(monkeypatch, "alpha", start=gap_start, end=gap_end, call_id="B1", kind="brand_wide")
    settled = OBSERVED + timedelta(minutes=1)
    _receipt(
        monkeypatch, {("B1", "alpha query")}, start=gap_start, end=gap_end,
        at=settled, replay_window_id=debt.pk,
    )
    _receipt(
        monkeypatch, {("A", "shared")}, start=gap_start, end=gap_end,
        at=settled, replay_window_id=debt.pk + 1,
    )

    def result(observed_at):
        return coverage.brand_window_coverage(
            ["alpha"], facts_as_of=AS_OF, observed_at=observed_at, window_days=1,
        )["alpha"]

    assert result(settled)["state"] == "partial"
    debt.delete()
    assert result(OBSERVED)["state"] == "partial"
    assert result(settled)["state"] == "sufficient"


@pytest.mark.requires_postgres
@pytest.mark.django_db
def test_monthly_direction_allowance_is_inclusive(monkeypatch, routes):
    start = AS_OF - timedelta(days=30)
    allowed_end = AS_OF - timedelta(hours=36)
    _receipt(monkeypatch, {("A", "shared")}, start=start, end=AS_OF, at=AS_OF)
    _receipt(monkeypatch, {("B1", "alpha query")}, start=start, end=allowed_end, at=AS_OF)
    _receipt(
        monkeypatch, {("C1", "beta query")}, start=start, end=allowed_end - timedelta(seconds=1),
        at=AS_OF,
    )

    result = coverage.brand_window_coverage(
        ["alpha", "beta"], facts_as_of=AS_OF, observed_at=OBSERVED, window_days=30,
    )

    assert {item["state"] for item in result.values()} == {"partial"}
    assert result["alpha"]["allows_window_direction"]
    assert not result["beta"]["allows_window_direction"]


@pytest.mark.requires_postgres
@pytest.mark.django_db
def test_interrupted_run_counts_completed_scopes_only_once_settled(monkeypatch, routes):
    from core.models import CollectionRun

    start = AS_OF - timedelta(days=1)
    middle = AS_OF - timedelta(hours=12)
    _receipt(monkeypatch, ALPHA | BETA, start=start, end=middle, at=middle)

    # Simulate a cycle that completed A and B1, left C1 incomplete, and then expired
    # its lease (status='interrupted', completed_at=None, attempt.finished_at=None).
    calls = [SimpleNamespace(call_id=key, query_string=query) for key, query in sorted(ALPHA | BETA)]
    with monkeypatch.context() as patch:
        patch.setattr("django.utils.timezone.now", lambda: AS_OF - timedelta(minutes=1))
        lineage = ScheduledCycleLineage.start(
            calls,
            limits={"requests": 10, "bytes": 10000, "seconds": 300, "items": 100},
            invocation_id=str(uuid4()),
        )
        for call in calls:
            scope = lineage.begin_call(
                call, since_epoch=int(middle.timestamp()), until_epoch=int(AS_OF.timestamp()),
            )
            complete = call.call_id != "C1"
            lineage.finish_call(
                scope, post_ids=[], raw_count=0,
                outcome="ok" if complete else "truncated", complete=complete,
            )
        run = CollectionRun.objects.get(pk=lineage.claim.run_id)

        # While still running, completed scopes must not be counted yet.
        running_res = coverage.brand_window_coverage(
            ["alpha", "beta"], facts_as_of=AS_OF, observed_at=OBSERVED, window_days=1,
        )
        assert running_res["alpha"]["covered_intervals"] == ((start, middle),)

        # Mark interrupted via expired lease (no run.completed_at, no attempt.finished_at)
        # settling AFTER OBSERVED -> must remain excluded at OBSERVED, included once settled.
        settled_at = OBSERVED + timedelta(minutes=1)
        CollectionRun.objects.filter(pk=run.pk).update(
            status="interrupted",
            completed_at=None,
            execution_state="interrupted",
            error_code="expired_lease",
            lease_expires_at=settled_at,
            updated_at=settled_at,
        )
        run.attempts.filter(outcome="running").update(
            outcome="interrupted", stop_reason="expired_lease", finished_at=None,
        )

    before_settled = coverage.brand_window_coverage(
        ["alpha", "beta"], facts_as_of=AS_OF, observed_at=OBSERVED, window_days=1,
    )
    assert before_settled["alpha"]["covered_intervals"] == ((start, middle),)

    after_settled = coverage.brand_window_coverage(
        ["alpha", "beta"], facts_as_of=AS_OF, observed_at=settled_at, window_days=1,
    )
    assert after_settled["alpha"]["state"] == "sufficient"
    assert after_settled["alpha"]["covered_intervals"] == ((start, AS_OF),)
    # C1 was incomplete in the interrupted run, so beta must stay partial at (start, middle).
    assert after_settled["beta"]["state"] == "partial"
    assert after_settled["beta"]["covered_intervals"] == ((start, middle),)
    assert coverage.latest_trend_facts_cutoff(settled_at) == AS_OF
