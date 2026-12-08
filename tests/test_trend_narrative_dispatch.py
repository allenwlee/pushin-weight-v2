"""Post-harvest editorial handoff and legacy trend-summary retirement."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from monitor.trend_narrative_dispatch import dispatch_harvest_completion


def _stats(*, status: str = "completed") -> dict:
    return {
        "run_id": "cycle-a",
        "status": status,
        "finished_at": "2026-08-12T12:00:00+00:00",
        "totals": {"n_calls_planned": 7, "n_calls_run": 7},
    }


def test_completed_harvest_only_dispatches_editorial(monkeypatch):
    from monitor import tasks
    from monitor.editorial import dispatch

    editorial = Mock()
    legacy = Mock()
    monkeypatch.setenv("X_MONITOR_HEADLINE_ENQUEUE_ENABLED", "True")
    monkeypatch.setenv("X_MONITOR_HEADLINE_ACTIVATION_STATE", "owner_override")
    monkeypatch.setattr(dispatch, "dispatch_editorial", editorial)
    monkeypatch.setattr(tasks.refresh_trend_narratives, "apply_async", legacy)
    monkeypatch.setattr("monitor.trend_narrative_queue.update_latest_envelope", Mock())

    result = dispatch_harvest_completion(_stats(), dry_run=False)

    assert result.status == "retired"
    legacy.assert_not_called()
    editorial.assert_called_once_with({
        "schema_version": 1,
        "source_cycle_id": "cycle-a",
        "completed_at": "2026-08-12T12:00:00+00:00",
        "outcome": "completed",
        "dry_run": False,
    })


@pytest.mark.parametrize("status", ["aborted", "error", "skipped", "running"])
def test_ineligible_outcomes_and_dry_runs_never_dispatch(monkeypatch, status):
    editorial = Mock()
    monkeypatch.setattr("monitor.editorial.dispatch.dispatch_editorial", editorial)

    assert dispatch_harvest_completion(_stats(status=status), dry_run=False).status == "ineligible"
    assert dispatch_harvest_completion(_stats(), dry_run=True).status == "ineligible"
    editorial.assert_not_called()


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
def test_both_live_harvest_entrypoints_call_the_isolated_dispatch(monkeypatch):
    import monitor.management.commands.run_cycle as command_module
    import monitor.tasks as tasks_module
    from monitor.editorial import dispatch

    stats = _stats(status="degraded")
    stats["errors"] = []

    editorial_task = Mock()
    legacy_task = Mock()
    monkeypatch.setattr(dispatch, "load_editorial_config", lambda: SimpleNamespace(enabled=True))
    monkeypatch.setattr(dispatch, "editorial_task", lambda: editorial_task)
    monkeypatch.setattr(tasks_module.refresh_trend_narratives, "apply_async", legacy_task)
    monkeypatch.setenv("X_MONITOR_HEADLINE_ENQUEUE_ENABLED", "True")
    monkeypatch.setenv("X_MONITOR_HEADLINE_ACTIVATION_STATE", "owner_override")
    cfg = SimpleNamespace(
        llm=SimpleNamespace(relevancy_model="fixture"),
        harvest=SimpleNamespace(relevancy_timeout_seconds=1),
    )

    class Runner:
        def __init__(self, **_kwargs):
            pass

        def run(self):
            return dict(stats)

    monkeypatch.setattr("x_monitor.config.load_config", lambda _path: cfg)
    monkeypatch.setattr("monitor.cycle.CycleRunner", Runner)
    monkeypatch.setattr(
        "x_monitor.reattribute.build_anthropic_client_from_env",
        lambda _cfg: None,
    )
    monkeypatch.setattr(
        "x_monitor.relevancy.build_binary_relevancy_llm_call",
        lambda **_kwargs: None,
    )
    command = command_module.Command()
    command._handle(
        enqueue=False,
        scheduled=True,
        dry_run=False,
        brands=None,
        limit_per_call=None,
        max_pages_per_call=None,
        skip_fetch=False,
        as_json=False,
    )
    tasks_module._execute_cycle(dry_run=False)

    legacy_task.assert_not_called()
    assert editorial_task.apply_async.call_count == 2
    for call in editorial_task.apply_async.call_args_list:
        assert call.kwargs["queue"] == "trend-narratives"
        envelope, = call.kwargs["args"]
        assert (envelope["source_cycle_id"], envelope["outcome"], envelope["dry_run"]) == (
            "cycle-a", "degraded", False,
        )
