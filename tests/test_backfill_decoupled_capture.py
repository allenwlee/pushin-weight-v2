"""End-to-end call-chain regression nets for decoupled archive prefetch and live writer coexistence.

Uses real PostgreSQL, real localhost HTTP (ThreadingHTTPServer), real harvest_writer_lock
sessions, and real execute_job / CycleRunner / collect_window callers. No paid traffic.
"""
from __future__ import annotations

import copy
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connections
from django.utils import timezone

from core.models import (
    CallState,
    CollectionAttempt,
    CollectionJob,
    CollectionObservation,
    CollectionRequest,
    CollectionRun,
    CollectionScopeRequestUse,
    CollectionScopeRun,
    HarvestBacklogWindow,
    Post,
)
from monitor.backfill_collection import execute_job
from monitor.run_lock import harvest_writer_lock
from tests.test_backfill_collection import live_writer as live_writer_fixture
from tests.test_backfill_pipeline import page
from tests.test_backfill_pipeline import pipeline as pipeline_fixture
from tests.test_backfill_prefetch import http_pages as http_pages_fixture
from tests.test_backfill_prefetch import job_for_scopes
from x_monitor.config import load_config
from x_monitor.x_client import XClient

pytestmark = [pytest.mark.requires_postgres, pytest.mark.django_db(transaction=True)]
pipeline = pytest.fixture(name="pipeline")(pipeline_fixture.__wrapped__)
http_pages = pytest.fixture(name="http_pages")(http_pages_fixture.__wrapped__)
live_writer = pytest.fixture(name="live_writer")(live_writer_fixture.__wrapped__)


def _multi_page_responder(pages_per_scope: int, *, on_request=None, id_offset: int = 0):
    def respond(params):
        if on_request is not None:
            on_request(params)
        scope_num = int(re.search(r"marker(\d+)", params["query"]).group(1))
        cursor = params.get("cursor")
        page_idx = 0 if cursor is None else int(cursor.rsplit(":", 1)[-1])
        tweet_id = str(id_offset + scope_num * 100 + page_idx + 1)
        has_next = page_idx + 1 < pages_per_scope
        next_cursor = f"cur-{scope_num}:{page_idx + 1}" if has_next else None
        return page(tweet_id, cursor=next_cursor)

    return respond


def test_budget_clears_owner_writer_identity_after_lock_exit_while_keeping_worker_yield():
    from monitor.backfill_resources import BackfillBudget, BackfillBudgetExhausted
    from tests.test_cycle_run_lock import wait_for_live_queue

    entered, release = threading.Event(), threading.Event()
    budget = BackfillBudget(max_api_requests=4, max_llm_calls=4, run_seconds=30)

    def live():
        try:
            with harvest_writer_lock(
                execution_mode="live", entrypoint="test.budget.clear", wait_for_backfill_seconds=3
            ) as lease:
                assert lease.acquired
                entered.set()
                assert release.wait(5)
        finally:
            connections["default"].close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            with harvest_writer_lock(execution_mode="backfill", entrypoint="test.budget.owner") as holder:
                assert holder.acquired
                budget.claim_api_request(1)
                live_future = pool.submit(live)
                wait_for_live_queue()
                # Worker thread without ContextVar must still yield while owner holds lock.
                with pytest.raises(BackfillBudgetExhausted, match="yielding to queued live"):
                    pool.submit(budget.claim_llm_request, 1).result(timeout=5)
            assert entered.wait(3)
            # After owner exits harvest_writer_lock, owning thread can claim decoupled API work.
            budget.claim_api_request(1)
            assert budget.snapshot()["api_requests"] == 2
        finally:
            release.set()
        live_future.result(timeout=5)


def test_decoupled_multi_page_capture_chains_under_live_lock_then_replays_in_order(http_pages, live_writer):
    """Covers AE1: 3 routes x 3 pages captured under held live lock, 0 Posts until live releases."""
    job = job_for_scopes(3, request_cap=20, maximum=20)
    with http_pages(_multi_page_responder(3)) as state:
        with live_writer():
            capture_report = execute_job(
                job.pk,
                collection_options={"concurrency": 3, "starts_per_second": 20, "max_buffered_pages": 20},
            )
            assert capture_report["state"] == "waiting_for_live_writer"
            assert not capture_report["collection_drained"]
            assert len(state["requests"]) == 9
            assert Post.objects.count() == 0
            assert not CallState.objects.exists()
            assert not HarvestBacklogWindow.objects.exists()
            assert CollectionRequest.objects.filter(
                attempt__run__job=job, request_category="x_backfill_prefetch",
                http_status=200, archive__isnull=False,
            ).count() == 9
            assert capture_report["lock_timing"]["writer_lock_acquisitions"] == 0
            assert capture_report["prefetch"]["buffered_pages_peak"] == 9
            assert capture_report["prefetch"]["replayed_pages"] == 0

            # AE4: repeated polls while live holds lock and all scopes are prefetch-terminal create 0 new runs.
            runs_before = (
                CollectionRun.objects.count(),
                CollectionAttempt.objects.count(),
                CollectionScopeRun.objects.count(),
            )
            for _ in range(3):
                idle_report = execute_job(
                    job.pk,
                    collection_options={"concurrency": 3, "starts_per_second": 20, "max_buffered_pages": 20},
                )
                assert idle_report == {"job_id": str(job.pk), "state": "waiting_for_live_writer"}
            assert (
                CollectionRun.objects.count(),
                CollectionAttempt.objects.count(),
                CollectionScopeRun.objects.count(),
            ) == runs_before
            assert len(state["requests"]) == 9

        # Once live releases the writer lock, replay drains all 9 archived pages with 0 new API calls.
        replay_report = execute_job(
            job.pk,
            collection_options={"concurrency": 3, "starts_per_second": 20, "max_buffered_pages": 20},
        )
        assert len(state["requests"]) == 9
    assert replay_report["collection_drained"]
    assert replay_report["usage"]["api_requests"] == 0
    assert replay_report["prefetch"]["replayed_pages"] == 9
    assert replay_report["lock_timing"]["writer_lock_acquisitions"] == 9
    assert replay_report["lock_timing"]["writer_lock_hold_seconds"] >= 0
    assert Post.objects.count() == 9
    assert CollectionObservation.objects.filter(
        run__job=job, source_subject_kind="post",
    ).values_list("post_id", flat=True).distinct().count() == 9
    assert CollectionScopeRequestUse.objects.filter(
        scope_run__run_id=replay_report["run_id"], scope_run__scope_kind="x_query",
    ).count() == 9
    for scope in CollectionScopeRun.objects.filter(run_id=replay_report["run_id"], scope_kind="x_query"):
        assert scope.enumeration_complete and scope.raw_count == 3


def test_max_buffered_pages_caps_capture_and_avoids_empty_runs(http_pages, live_writer):
    """Covers AE4: buffer ceiling halts capture under live lock and subsequent polls create no runs."""
    job = job_for_scopes(5, request_cap=50, maximum=50)
    with http_pages(_multi_page_responder(4)) as state:
        with live_writer():
            first = execute_job(
                job.pk,
                collection_options={"concurrency": 4, "starts_per_second": 20, "max_buffered_pages": 6},
            )
            assert first["state"] == "waiting_for_live_writer"
            assert len(state["requests"]) == 6
            assert Post.objects.count() == 0
            runs_before = CollectionRun.objects.count()
            second = execute_job(
                job.pk,
                collection_options={"concurrency": 4, "starts_per_second": 20, "max_buffered_pages": 6},
            )
            assert second == {"job_id": str(job.pk), "state": "waiting_for_live_writer"}
            assert CollectionRun.objects.count() == runs_before
            assert len(state["requests"]) == 6

        final = execute_job(
            job.pk,
            collection_options={"concurrency": 4, "starts_per_second": 20, "max_buffered_pages": 6},
        )
    assert final["collection_drained"]
    assert final["cumulative_api_requests"] == 20
    assert Post.objects.count() == 20


def test_out_of_window_and_looping_cursors_stop_prefetch_chaining_before_page_two(http_pages, live_writer):
    """Covers R3: chaining halts after an out-of-window or looping page without spending a 2nd request."""
    job = job_for_scopes(2, request_cap=20, maximum=20)

    def respond(params):
        scope_num = int(re.search(r"marker(\d+)", params["query"]).group(1))
        if scope_num == 0:
            # Tweet outside the frozen 2026-08-09 00:00..00:15 UTC window.
            bad = page("bad-window-1", cursor="never-fetch-bad")
            bad["tweets"][0]["createdAt"] = "Mon Aug 10 00:05:00 +0000 2026"
            return bad
        # Looping cursor: page 1 returns cursor 'loop', page 2 repeats 'loop'.
        if params.get("cursor") is None:
            return page("loop-1", cursor="loop")
        return page("loop-2", cursor="loop")

    with http_pages(respond) as state:
        with live_writer():
            report = execute_job(
                job.pk,
                collection_options={"concurrency": 2, "starts_per_second": 20, "max_buffered_pages": 20},
            )
            assert report["state"] == "waiting_for_live_writer"
            # Scope 0 stops after 1 page (out-of-window); scope 1 stops after 2 pages (loop detected).
            assert len(state["requests"]) == 3
            assert not any(req.get("cursor") == "never-fetch-bad" for req in state["requests"])

        replay = execute_job(
            job.pk,
            collection_options={"concurrency": 2, "starts_per_second": 20, "max_buffered_pages": 20},
        )
        assert len(state["requests"]) == 3
    scopes = {
        s.scope_key: s
        for s in CollectionScopeRun.objects.filter(run_id=replay["run_id"], scope_kind="x_query")
    }
    assert scopes["B1:0"].outcome == "blocked"
    assert scopes["B1:1"].outcome == "blocked"


def test_live_scheduled_tick_interrupts_replay_burst_and_remaining_pages_replay_without_refetch(
    http_pages, live_writer, monkeypatch,
):
    """Covers AE2: queued run_cycle --scheduled interrupts a 10-page replay burst after <=1 active page."""
    from monitor.backfill_collection import PageCheckpoint
    from monitor.management.commands.run_cycle import Command
    from tests.test_cycle_run_lock import wait_for_live_queue

    job = job_for_scopes(2, request_cap=20, maximum=20)
    with http_pages(_multi_page_responder(5)) as state:
        with live_writer():
            buffered = execute_job(
                job.pk,
                collection_options={"concurrency": 2, "starts_per_second": 20, "max_buffered_pages": 20},
            )
            assert buffered["state"] == "waiting_for_live_writer"
            assert len(state["requests"]) == 10
            assert Post.objects.count() == 0

        # Live releases; start replaying the 10 buffered pages. On page 1 persist, queue a live tick.
        live_ran = threading.Event()
        live_may_release = threading.Event()
        live_posts_seen = []
        live_futures = []
        original_persist = PageCheckpoint.persist

        def live_handle(self, *args, **options):
            live_posts_seen.append(Post.objects.count())
            Post.objects.create(tweet_id="live-interrupt-proof", text="live scheduled tick")
            live_ran.set()
            assert live_may_release.wait(10)

        monkeypatch.setattr(Command, "_handle", live_handle)

        def run_live_tick():
            try:
                call_command("run_cycle", scheduled=True, stdout=StringIO(), stderr=StringIO())
            finally:
                connections["default"].close()

        with ThreadPoolExecutor(max_workers=1) as pool:
            def intercept_persist(self, *args, **kwargs):
                result = original_persist(self, *args, **kwargs)
                if not live_futures:
                    live_futures.append(pool.submit(run_live_tick))
                    wait_for_live_queue()
                return result

            monkeypatch.setattr(PageCheckpoint, "persist", intercept_persist)
            try:
                mid_report = execute_job(
                    job.pk,
                    collection_options={"concurrency": 2, "starts_per_second": 20, "max_buffered_pages": 20},
                )
            finally:
                live_may_release.set()
            live_futures[0].result(timeout=10)

        assert live_ran.is_set()
        # Live cut in after the single active page (Post count == 1 before live's insert), not all 10!
        assert live_posts_seen == [1]
        assert Post.objects.filter(pk="live-interrupt-proof").exists()
        assert mid_report["state"] == "waiting_for_live_writer"
        assert mid_report["prefetch"]["replayed_pages"] == 1
        assert len(state["requests"]) == 10

        monkeypatch.setattr(PageCheckpoint, "persist", original_persist)
        final = execute_job(
            job.pk,
            collection_options={"concurrency": 2, "starts_per_second": 20, "max_buffered_pages": 20},
        )
        assert len(state["requests"]) == 10
    assert final["collection_drained"]
    assert final["usage"]["api_requests"] == 0
    assert final["prefetch"]["replayed_pages"] == 9
    assert Post.objects.exclude(pk="live-interrupt-proof").count() == 10


def test_isolated_continuation_503_cools_down_only_failing_route_while_siblings_finish(http_pages):
    """Covers AE3 (isolated 503): route 2 hits 503 on page 2 while routes 0 and 1 complete cleanly."""
    job = job_for_scopes(3, request_cap=30, maximum=30)
    b3_page2_attempts = {"count": 0}

    def respond(params):
        scope_num = int(re.search(r"marker(\d+)", params["query"]).group(1))
        cursor = params.get("cursor")
        if scope_num == 2 and cursor == "cur-2:1":
            b3_page2_attempts["count"] += 1
            if b3_page2_attempts["count"] == 1:
                return (503, {"error": "temporary continuation 503"})
        page_idx = 0 if cursor is None else int(cursor.rsplit(":", 1)[-1])
        next_cursor = f"cur-{scope_num}:{page_idx + 1}" if page_idx + 1 < 2 else None
        return page(str(scope_num * 100 + page_idx + 1), cursor=next_cursor)

    with http_pages(respond) as state:
        first = execute_job(
            job.pk,
            collection_options={"concurrency": 3, "starts_per_second": 20, "max_buffered_pages": 20},
        )
        assert first["state"] == "waiting_for_provider"
        assert first["scopes_complete"] == 2  # Routes 0 and 1 completed despite route 2's 503!
        assert first["prefetch"]["provider_5xx_count"] == 1
        assert Post.objects.count() == 5  # 2 + 2 + route 2 page 1
        job.refresh_from_db()
        assert job.next_retry_at is not None

        # Advance past per-scope cooldown and finish route 2 page 2.
        CollectionRequest.objects.filter(http_status=503).update(
            retry_after_at=timezone.now() - timedelta(seconds=1),
        )
        job.next_retry_at = timezone.now() - timedelta(seconds=1)
        job.save(update_fields=["next_retry_at"])

        second = execute_job(
            job.pk,
            collection_options={"concurrency": 3, "starts_per_second": 20, "max_buffered_pages": 20},
        )
    assert second["collection_drained"]
    assert Post.objects.count() == 6
    assert len(state["requests"]) == 7  # 6 successful + 1 accounted 503


def test_routed_circuit_open_on_initial_and_continuation_defers_cleanly_without_crash(
    http_pages, monkeypatch,
):
    """Covers AE3 & R7: routed SearchProviderCircuit defers cleanly on initial pages, continuation cursors,
    half-open _ProbeInFlight, and circuit-recovery races without crashing."""
    from types import SimpleNamespace

    from monitor.backfill_prefetch import (
        PrefetchCircuitDeferred,
        Prefetcher,
        PrefetchOptions,
        _ProbeInFlight,
    )
    from tests.test_backfill_prefetch import REAL_FROM_ENV
    from x_monitor.x_client import XClientServerError

    monkeypatch.setenv("TWITTERAPI_IO_ON_DEMAND_API_KEY", "fixture-ondemand")
    monkeypatch.setenv("TWEXAPI_API_KEY", "fixture-twex")
    monkeypatch.setenv("X_DATA_PROVIDER_ORDER", "twitterapi:on_demand")
    monkeypatch.setenv("TWEXAPI_BREAKER_FAILURE_THRESHOLD", "2")
    monkeypatch.setenv("TWEXAPI_BREAKER_COOLDOWN_SECONDS", "60")
    monkeypatch.setattr(XClient, "from_env", classmethod(REAL_FROM_ENV))

    # Phase 1: Continuation cursor circuit open (scope 0 advances past page 1 to a real tagged cursor).
    cont_job = job_for_scopes(2, request_cap=20, maximum=20, job_key="routed-cont-circuit")

    def cont_respond(params):
        if params.get("cursor") is None and "marker0" in params["query"]:
            return page("cont-1", cursor="cur-cont-2")
        return (503, {"error": "upstream 503"})

    with http_pages(cont_respond):
        cont_report = execute_job(
            cont_job.pk,
            collection_options={"concurrency": 2, "starts_per_second": 20, "max_buffered_pages": 20},
        )
    assert cont_report["state"] == "waiting_for_provider"
    assert cont_report["retry_at"]
    assert Post.objects.filter(pk="cont-1").exists()
    cont_scope = CollectionScopeRun.objects.get(
        run_id=cont_report["run_id"], scope_key="B1:0",
    )
    assert cont_scope.cursor == "twitterapi:on_demand:cur-cont-2"

    # Second call while circuit is still open must defer on the continuation cursor with 0 HTTP.
    cont_job.refresh_from_db()
    cont_job.next_retry_at = None
    cont_job.save(update_fields=["next_retry_at"])
    CollectionRequest.objects.filter(http_status=503).update(
        retry_after_at=timezone.now() - timedelta(seconds=1),
    )
    with http_pages(lambda params: pytest.fail("must not send HTTP while continuation circuit is open")):
        cont_deferred = execute_job(
            cont_job.pk,
            collection_options={"concurrency": 2, "starts_per_second": 20, "max_buffered_pages": 20},
        )
    assert cont_deferred["state"] == "waiting_for_provider"
    assert cont_deferred["retry_at"]

    # Phase 2: Initial-page circuit open on a fresh job.
    init_job = job_for_scopes(5, request_cap=20, maximum=20, job_key="routed-init-circuit")
    from core.models import SearchProviderCircuit

    SearchProviderCircuit.objects.all().delete()
    with http_pages(lambda params: (503, {"error": "upstream 503"})) as state:
        report = execute_job(
            init_job.pk,
            collection_options={"concurrency": 5, "starts_per_second": 1, "max_buffered_pages": 20},
        )
    assert report["state"] == "waiting_for_provider"
    assert report["retry_at"]
    assert len(state["requests"]) == 2
    init_job.refresh_from_db()
    assert init_job.next_retry_at is not None

    # Phase 3: Direct _ProbeInFlight and circuit-recovery race checks on _select_archive_route.
    probing_circuit = SimpleNamespace(
        is_probe=lambda: True,
        primary_permitted=lambda now: False,
        next_eligible_at=lambda now: None,
    )
    recovered_circuit = SimpleNamespace(
        is_probe=lambda: False,
        primary_permitted=lambda now: False,
        next_eligible_at=lambda now: None,
    )
    p = Prefetcher(None, None, None, PrefetchOptions())
    p.router = SimpleNamespace(
        provider_circuits={"twitterapi:on_demand": probing_circuit},
        twexapi_key=None,
        twex_circuit=None,
        provider_order=("twitterapi:on_demand",),
        _choose_search_provider=lambda: (_ for _ in ()).throw(XClientServerError("all open")),
    )
    with pytest.raises(_ProbeInFlight):
        p._select_archive_route(SimpleNamespace(cursor=None))
    with pytest.raises(_ProbeInFlight):
        p._select_archive_route(SimpleNamespace(cursor="twitterapi:on_demand:abc"))

    # Circuit recovered between _choose_search_provider() and next_eligible_at(now) -> defer 1s, not crash.
    p.router.provider_circuits = {"twitterapi:on_demand": recovered_circuit}
    with pytest.raises(PrefetchCircuitDeferred):
        p._select_archive_route(SimpleNamespace(cursor=None))


def test_five_consecutive_503s_on_same_cursor_fails_loudly_while_past_cursor_503s_reset(http_pages):
    """Covers R6: 5 consecutive 5xx on the same cursor raises CommandError; earlier cursor 503s do not bleed."""
    job = job_for_scopes(1, request_cap=20, maximum=20)
    attempts = {"p1": 0, "p2": 0}

    def respond(params):
        if params.get("cursor") is None:
            attempts["p1"] += 1
            if attempts["p1"] <= 2:
                return (503, {"error": "page 1 transient 503"})
            return page("101", cursor="p2")
        attempts["p2"] += 1
        return (503, {"error": "page 2 persistent 503"})

    with http_pages(respond):
        # Page 1 fails twice (trips breaker) -> clear cooldown -> succeeds on 3rd try -> advances to p2.
        r1 = execute_job(job.pk, collection_options={"concurrency": 1, "starts_per_second": 20})
        assert r1["state"] == "waiting_for_provider"
        for _ in range(6):
            CollectionRequest.objects.filter(http_status=503).update(
                retry_after_at=timezone.now() - timedelta(seconds=1),
            )
            job.refresh_from_db()
            job.next_retry_at = None
            job.save(update_fields=["next_retry_at"])
            execute_job(job.pk, collection_options={"concurrency": 1, "starts_per_second": 20})
            if attempts["p2"] >= 4:
                break
        assert Post.objects.filter(pk="101").exists()
        assert attempts["p1"] == 3 and attempts["p2"] == 4  # Page 1's 2 503s did NOT count against page 2!

        # 5th confirmed 503 on cursor='p2' must fail loudly.
        CollectionRequest.objects.filter(http_status=503).update(
            retry_after_at=timezone.now() - timedelta(seconds=1),
        )
        job.refresh_from_db()
        job.next_retry_at = None
        job.save(update_fields=["next_retry_at"])
        with pytest.raises(CommandError, match="RuntimeError"):
            execute_job(job.pk, collection_options={"concurrency": 1, "starts_per_second": 20})
    assert attempts["p2"] == 5

    # Operator recovery with retry_blocked=True clears the 5xx streak without bricking the frozen manifest.
    with http_pages(lambda params: page("102")):
        recovered = execute_job(
            job.pk,
            retry_blocked=True,
            collection_options={"concurrency": 1, "starts_per_second": 20},
        )
    assert recovered["collection_drained"]
    assert Post.objects.filter(pk="102").exists()


def test_buffered_pages_take_precedence_over_provider_cooldown_under_live_lock(http_pages, live_writer):
    """Covers R7 precedence: buffered pages under live lock return waiting_for_live_writer with next_retry_at=None."""
    job = job_for_scopes(3, request_cap=20, maximum=20)

    def respond(params):
        scope_num = int(re.search(r"marker(\d+)", params["query"]).group(1))
        if scope_num == 0:
            return page("ok-0")
        return (503, {"error": "upstream 503"})

    with http_pages(respond) as state:
        with live_writer():
            report = execute_job(
                job.pk,
                collection_options={"concurrency": 3, "starts_per_second": 1, "max_buffered_pages": 20},
            )
            assert report["state"] == "waiting_for_live_writer"
            assert "retry_at" not in report
            job.refresh_from_db()
            assert job.next_retry_at is None
            assert Post.objects.count() == 0

        # Immediately after live releases (without waiting for 503 cooldown), buffered page replays with 0 HTTP.
        replay = execute_job(
            job.pk,
            collection_options={"concurrency": 3, "starts_per_second": 1, "max_buffered_pages": 20},
        )
        assert Post.objects.filter(pk="ok-0").exists()
        assert replay["prefetch"]["replayed_pages"] == 1
        assert len(state["requests"]) >= 3


def test_mid_chain_crash_recovers_full_multi_page_chain_with_default_resume_and_zero_refetch(
    http_pages, live_writer,
):
    """Covers R2 crash recovery: 6 chained pages buffered before crash replay in order even with collection_options=None."""
    job = job_for_scopes(2, request_cap=20, maximum=20)
    with http_pages(_multi_page_responder(3)) as state:
        with live_writer():
            captured = execute_job(
                job.pk,
                collection_options={"concurrency": 2, "starts_per_second": 20, "max_buffered_pages": 20},
            )
            assert captured["state"] == "waiting_for_live_writer"
            assert len(state["requests"]) == 6
            assert Post.objects.count() == 0

        # Simulate operator/cron resuming without collection_options (default resume).
        resumed = execute_job(job.pk)
        assert len(state["requests"]) == 6
    assert resumed["collection_drained"]
    assert resumed["usage"]["api_requests"] == 0
    assert resumed["prefetch"]["replayed_pages"] == 6
    assert Post.objects.count() == 6
    assert CollectionScopeRequestUse.objects.filter(
        scope_run__run_id=resumed["run_id"], scope_run__scope_kind="x_query",
    ).count() == 6


def test_duplicate_or_orphaned_unconsumed_200_chain_fails_closed(http_pages, live_writer):
    """Covers R2 fail-closed ancestry: duplicate, orphaned, and unresolved requests fail loudly even under live lock."""
    job = job_for_scopes(1, request_cap=10, maximum=10)
    with http_pages(_multi_page_responder(2)), live_writer():
        execute_job(
            job.pk,
            collection_options={"concurrency": 1, "starts_per_second": 20, "max_buffered_pages": 10},
        )
    first_req = CollectionRequest.objects.filter(http_status=200).order_by("started_at", "pk").first()
    # 1. Duplicate unconsumed 200 row fails closed (both unlocked and under live_writer).
    dup = copy.copy(first_req)
    dup.pk = None
    dup.ordinal = 99
    dup.save()
    with live_writer(), pytest.raises(CommandError, match="ValueError"):
        execute_job(job.pk)
    dup.delete()

    # 2. Orphaned unconsumed 200 row (unreachable cursor_before) fails closed under live_writer too.
    second_req = CollectionRequest.objects.filter(http_status=200, cursor_before__isnull=False).get()
    saved_cursor = second_req.cursor_before
    # Corrupt cursor_before so chain cannot link from page 1 -> page 2.
    first_req.delete()
    with live_writer(), pytest.raises(CommandError, match="ValueError"):
        execute_job(job.pk)
    assert saved_cursor is not None

    # 3. Unresolved pending transport outcome fails closed even under live_writer.
    CollectionRequest.objects.create(
        attempt=second_req.attempt,
        scope_run=second_req.scope_run,
        ordinal=99,
        endpoint_url=second_req.endpoint_url,
        http_method="GET",
        cursor_before=second_req.cursor_before,
        request_config=second_req.request_config,
        request_category="x_backfill_prefetch",
        transport_outcome="pending",
        body_lost=False,
        selection_accounted=False,
    )
    second_req.delete()
    with live_writer(), pytest.raises(CommandError, match="ValueError"):
        execute_job(job.pk)


def test_campaign_prefetch_polls_at_2s_emits_metrics_enforces_blocked_and_resets_idle_on_replay(
    http_pages, live_writer, monkeypatch,
):
    """Covers R8, R9, and request-cap replay safety: 2s polling, partial COLLECTION emit, replay-only
    idle_since reset on non-draining turns, request-cap replay completion, and blocked-scope abort."""
    from scripts import backfill_campaign as campaign

    # Case 1: Exact maximum_api_requests=4 captured under live lock -> must NOT abort before 0-API replay!
    definition = copy.deepcopy(
        job_for_scopes(2, request_cap=4, maximum=4, job_key="prefetch-poll-template").definition
    )

    cfg = load_config(Path("config.yaml"))
    now = timezone.now()
    clock = [now]
    frozen = {
        "campaign": "prefetch-poll-test",
        "instruction_format": "x-backfill-campaign/v2",
        "direct_concurrency": 32,
        "deadline": (now + timedelta(hours=2)).isoformat(),
    }
    window = {"index": 1, "maximum_api_requests": 4, "collection_definition": definition}
    monkeypatch.setenv("DEEPINFRA_ON_DEMAND", "fake-on-demand")
    monkeypatch.setattr(campaign.timezone, "now", lambda: clock[0])
    monkeypatch.setattr(campaign.time, "monotonic", lambda: (clock[0] - now).total_seconds())
    monkeypatch.setattr(campaign, "verify_collection_window", lambda *a, **kw: {"status": "verified", "checked_posts": 4})

    emitted = []
    waits = []
    monkeypatch.setattr(campaign, "emit", lambda kind, payload: emitted.append((kind, payload)))

    with http_pages(_multi_page_responder(2)) as state, live_writer() as release:
        def fake_wait(seconds):
            waits.append(seconds)
            if len(waits) == 2:
                release()

        monkeypatch.setattr(campaign, "_wait", fake_wait)
        result = campaign.collect_window(
            window,
            frozen=frozen,
            cfg=cfg,
            collection_options={"concurrency": 2, "starts_per_second": 20, "max_buffered_pages": 20},
        )
    assert result["status"] == "verified"
    assert waits == [2, 2]
    assert len(state["requests"]) == 4
    assert Post.objects.count() == 4
    collection_events = [payload for kind, payload in emitted if kind == "COLLECTION"]
    assert len(collection_events) >= 2
    assert any(ev.get("state") == "waiting_for_live_writer" and "lock_timing" in ev for ev in collection_events)

    # Case 2: Non-draining partial replay turn with api_requests=0 and >900s elapsed resets idle_since.
    partial_def = copy.deepcopy(
        job_for_scopes(1, request_cap=10, maximum=10, job_key="partial-replay-template").definition
    )
    partial_window = {"index": 2, "maximum_api_requests": 10, "collection_definition": partial_def}
    real_execute = campaign.execute_job
    turn = {"n": 0}

    def scripted_execute(job_id, **kwargs):
        turn["n"] += 1
        if turn["n"] == 1:
            # Simulate a non-draining replay-only partial turn after >16 min of wall time.
            clock[0] += timedelta(minutes=16)
            return {
                "run_id": str(CollectionJob.objects.get(pk=job_id).last_attempt_id or "partial"),
                "state": "partial",
                "collection_drained": False,
                "cumulative_api_requests": 0,
                "usage": {"api_requests": 0, "llm_requests": 0},
                "prefetch": {"captured_pages": 0, "replayed_pages": 1},
            }
        # Next turn runs for real and drains cleanly (no collection_no_progress_15_minutes!).
        clock[0] += timedelta(seconds=10)
        return real_execute(job_id, **kwargs)

    monkeypatch.setattr(campaign, "execute_job", scripted_execute)
    with http_pages(_multi_page_responder(1)):
        partial_result = campaign.collect_window(
            partial_window,
            frozen=frozen,
            cfg=cfg,
            collection_options={"concurrency": 1, "starts_per_second": 20, "max_buffered_pages": 10},
        )
    assert partial_result["status"] == "verified"
    assert turn["n"] == 2

    # Case 3: Blocked scope during a waiting_for_live_writer partial turn raises collection_cursor_blocked.
    monkeypatch.setattr(campaign, "execute_job", real_execute)
    blocked_job = job_for_scopes(1, request_cap=10, maximum=10, job_key="blocked-wait-template")
    blocked_window = {
        "index": 3,
        "maximum_api_requests": 10,
        "collection_definition": copy.deepcopy(blocked_job.definition),
    }

    def blocked_execute(job_id, **kwargs):
        report = real_execute(job_id, **kwargs)
        CollectionScopeRun.objects.filter(run_id=report["run_id"]).update(outcome="blocked")
        return report

    monkeypatch.setattr(campaign, "execute_job", blocked_execute)
    with (
        http_pages(_multi_page_responder(2)),
        live_writer(),
        pytest.raises(RuntimeError, match="collection_cursor_blocked"),
    ):
        campaign.collect_window(
            blocked_window,
            frozen=frozen,
            cfg=cfg,
            collection_options={"concurrency": 1, "starts_per_second": 20, "max_buffered_pages": 10},
        )


def test_open_circuit_on_one_route_does_not_starve_healthy_siblings_or_spin_empty_runs(
    http_pages, live_writer, monkeypatch,
):
    """Covers review #3: scope 0 pinned to an open twexapi circuit must not starve sibling scope 1."""
    from monitor.backfill_prefetch import PrefetchRoute, TransportResult
    from tests.test_backfill_prefetch import REAL_FROM_ENV
    from x_monitor.twitterapi_credentials import TwitterApiCredentialPurpose

    monkeypatch.setenv("TWITTERAPI_IO_ON_DEMAND_API_KEY", "fixture-ondemand")
    monkeypatch.setenv("TWEXAPI_API_KEY", "fixture-twex")
    monkeypatch.setenv("X_DATA_PROVIDER_ORDER", "twitterapi:on_demand,twexapi")
    monkeypatch.setenv("TWEXAPI_BREAKER_FAILURE_THRESHOLD", "1")
    monkeypatch.setenv("TWEXAPI_BREAKER_COOLDOWN_SECONDS", "60")
    monkeypatch.setattr(XClient, "from_env", classmethod(REAL_FROM_ENV))

    job = job_for_scopes(2, request_cap=20, maximum=20, job_key="sibling-open-circuit")
    router = XClient.from_env(TwitterApiCredentialPurpose.ON_DEMAND)
    # Capture page 1 for scope 0 via twexapi and scope 1 via twitterapi:on_demand, then trip twex_circuit.
    router.provider_circuits["twitterapi:on_demand"].record_failure(datetime.now(UTC))
    calls = []

    def fake_fetch(route, params, *, max_bytes, timeout):
        assert isinstance(route, PrefetchRoute)
        calls.append((route.name, params["query"], params.get("cursor")))
        if route.name == "twexapi":
            raw = json.dumps({
                "code": 200,
                "data": [{
                    "tweet_id": "7001", "full_text": "Qwen marker0", "lang": "en",
                    "created_at": "Sun Aug 09 00:10:00 +0000 2026", "user": {"screen_name": "u"},
                }],
                "has_next_page": True,
                "next_cursor": "twex-p2",
            }).encode()
            return TransportResult(raw, {"status_code": 200, "raw_results": 1, "response_bytes": len(raw)}, None, datetime.now(UTC), 0.01)
        is_p1 = params.get("cursor") is None
        raw = json.dumps(page("7101" if is_p1 else "7102", cursor="ta-p2" if is_p1 else None)).encode()
        return TransportResult(raw, {"status_code": 200, "raw_results": 1, "response_bytes": len(raw)}, None, datetime.now(UTC), 0.01)

    monkeypatch.setattr("monitor.backfill_prefetch.fetch_page", fake_fetch)
    # Seed scope 0 with twexapi cursor by running 1 request while on_demand circuit is open.
    execute_job(job.pk, collection_options={"concurrency": 1, "max_buffered_pages": 1})
    # Now reopen twitterapi:on_demand and OPEN twexapi circuit!
    router.provider_circuits["twitterapi:on_demand"].record_success(datetime.now(UTC))
    router.twex_circuit.record_failure(datetime.now(UTC))

    with live_writer():
        report = execute_job(
            job.pk,
            collection_options={"concurrency": 2, "starts_per_second": 20, "max_buffered_pages": 10},
        )
    # Scope 1 must have been captured despite scope 0's twexapi circuit being open!
    assert any("marker1" in q for _, q, _ in calls)
    assert report["state"] == "waiting_for_live_writer"
    runs_before = CollectionRun.objects.filter(job=job).count()
    # Now both scope 0 (circuit open) and scope 1 (prefetch-terminal) cannot fetch -> 0 empty runs!
    with live_writer():
        polled = execute_job(
            job.pk,
            collection_options={"concurrency": 2, "starts_per_second": 20, "max_buffered_pages": 10},
        )
    assert polled == {"job_id": str(job.pk), "state": "waiting_for_live_writer"}
    assert CollectionRun.objects.filter(job=job).count() == runs_before


def test_multi_provider_first_page_5xx_failover_does_not_burn_fallback_allowance(
    pipeline, monkeypatch,
):
    """Covers review #2: threshold-2 failover on initial pages scopes 5xx counts per provider so twexapi
    starts with a fresh 5xx budget instead of crashing on its first transient 503."""
    from monitor.backfill_prefetch import PrefetchRoute, TransportResult
    from tests.test_backfill_prefetch import REAL_FROM_ENV

    monkeypatch.setenv("TWITTERAPI_IO_ON_DEMAND_API_KEY", "fixture-ondemand")
    monkeypatch.setenv("TWITTERAPI_IO_SCHEDULED_API_KEY", "fixture-scheduled")
    monkeypatch.setenv("TWEXAPI_API_KEY", "fixture-twex")
    monkeypatch.setenv("TWEXAPI_BREAKER_FAILURE_THRESHOLD", "2")
    monkeypatch.setenv("TWEXAPI_BREAKER_COOLDOWN_SECONDS", "60")
    monkeypatch.delenv("X_DATA_PROVIDER_ORDER", raising=False)
    monkeypatch.setattr(XClient, "from_env", classmethod(REAL_FROM_ENV))

    seen = []

    def fetch(route, params, *, max_bytes, timeout):
        assert isinstance(route, PrefetchRoute)
        seen.append(route.name)
        if route.name != "twexapi" or seen.count("twexapi") == 1:
            raw = b'{"error":"503"}'
            return TransportResult(
                raw, {"status_code": 503, "raw_results": 0, "response_bytes": len(raw)},
                "XClientServerError", datetime.now(UTC), 0.01,
            )
        raw = json.dumps({
            "code": 200,
            "data": [{
                "tweet_id": "8801", "full_text": "Qwen marker0", "lang": "en",
                "created_at": "Sun Aug 09 00:10:00 +0000 2026", "user": {"screen_name": "u"},
            }],
            "has_next_page": False, "next_cursor": None,
        }).encode()
        return TransportResult(
            raw, {"status_code": 200, "raw_results": 1, "response_bytes": len(raw)},
            None, datetime.now(UTC), 0.01,
        )

    monkeypatch.setattr("monitor.backfill_prefetch.fetch_page", fetch)
    job = job_for_scopes(1, request_cap=20, maximum=20, job_key="multi-prov-5xx")
    for _ in range(6):
        CollectionRequest.objects.filter(http_status=503).update(
            retry_after_at=timezone.now() - timedelta(seconds=1),
        )
        job.refresh_from_db()
        job.next_retry_at = None
        job.save(update_fields=["next_retry_at"])
        report = execute_job(job.pk, collection_options={"concurrency": 1, "starts_per_second": 20})
        if report.get("collection_drained"):
            break
    assert report["collection_drained"]
    # 2x on_demand + 2x scheduled + 1x twexapi 503 (= 5 total 503s!) + 1x twexapi 200 succeeded!
    assert seen == [
        "twitterapi:on_demand", "twitterapi:on_demand",
        "twitterapi:scheduled", "twitterapi:scheduled",
        "twexapi", "twexapi",
    ]
    assert Post.objects.filter(pk="8801").exists()


def test_first_page_live_yield_refreshes_buffer_and_unwritten_page_skips_replayed_count(
    http_pages, live_writer, monkeypatch,
):
    """Covers review #1 and #6: yielding to live on the first replayed buffered page reloads fresh buffer
    headroom and refills the freed slot; unwritten replays never increment replayed_pages."""
    from monitor.backfill_collection import PageCheckpoint
    from monitor.management.commands.run_cycle import Command
    from tests.test_cycle_run_lock import wait_for_live_queue

    job = job_for_scopes(1, request_cap=10, maximum=10, job_key="first-page-yield-reload")
    with http_pages(_multi_page_responder(3)) as state:
        with live_writer():
            first = execute_job(
                job.pk,
                collection_options={"concurrency": 1, "starts_per_second": 20, "max_buffered_pages": 2},
            )
            assert first["state"] == "waiting_for_live_writer"
            assert len(state["requests"]) == 2  # Buffer full at max_buffered_pages=2.

        # Release live, queue live during page 0 replay -> must reload fresh buffer (now 1 < 2) and fetch page 3!
        live_may_release = threading.Event()
        live_futures = []
        original_persist = PageCheckpoint.persist
        def _hold_live(self, *a, **kw):
            assert live_may_release.wait(10)

        monkeypatch.setattr(Command, "_handle", _hold_live)

        def run_live():
            try:
                call_command("run_cycle", scheduled=True, stdout=StringIO(), stderr=StringIO())
            finally:
                connections["default"].close()

        with ThreadPoolExecutor(max_workers=1) as pool:
            def intercept_persist(self, *args, **kwargs):
                res = original_persist(self, *args, **kwargs)
                if not live_futures:
                    live_futures.append(pool.submit(run_live))
                    wait_for_live_queue()
                return res

            monkeypatch.setattr(PageCheckpoint, "persist", intercept_persist)
            try:
                mid = execute_job(
                    job.pk,
                    collection_options={"concurrency": 1, "starts_per_second": 20, "max_buffered_pages": 2},
                )
            finally:
                live_may_release.set()
            live_futures[0].result(timeout=10)
        assert mid["prefetch"]["replayed_pages"] == 1
        assert len(state["requests"]) == 3  # Freed slot was refilled on reloaded state!

    # Review #6: PageCheckpoint with written=False must NOT increment replayed_pages.
    from core.collection_capture import run_report_document
    from monitor.cycle import CycleRunner

    bad_job = job_for_scopes(1, request_cap=5, maximum=5, job_key="unwritten-replay")
    with http_pages(_multi_page_responder(1)), live_writer():
        execute_job(bad_job.pk, collection_options={"concurrency": 1, "max_buffered_pages": 5})
    monkeypatch.setattr(
        CycleRunner,
        "run",
        lambda self: {
            "status": "degraded",
            "calls": [{"status": "error", "n_persist_failed": 1, "backfill_progress": {"pages_received": 0}}],
            "errors": ["simulated replay failure"],
        },
    )
    with pytest.raises(CommandError):
        execute_job(bad_job.pk, collection_options={"concurrency": 1, "max_buffered_pages": 5})
    bad_job.refresh_from_db()
    bad_report = run_report_document(bad_job.last_attempt)
    assert bad_report["prefetch"]["replayed_pages"] == 0


def test_repeated_2s_polls_under_live_lock_do_not_reload_toast_archives(
    http_pages, live_writer, monkeypatch,
):
    """Covers review #5: repeated waiting_for_live_writer polls reuse the bounded parse summary cache
    without re-fetching CollectionEvidenceArchive blobs or re-running read_document."""
    from core.models import CollectionEvidenceArchive
    from monitor import backfill_prefetch as bp

    job = job_for_scopes(2, request_cap=20, maximum=20, job_key="toast-cache-poll")
    with http_pages(_multi_page_responder(2)), live_writer():
        # Capture all 4 pages (below max_buffered_pages=20, all scopes become prefetch-terminal).
        first = execute_job(
            job.pk,
            collection_options={"concurrency": 2, "starts_per_second": 20, "max_buffered_pages": 20},
        )
        assert first["state"] == "waiting_for_live_writer"
        # Prime cache on poll 1, then count archive bulk loads on polls 2 and 3.
        assert execute_job(
            job.pk,
            collection_options={"concurrency": 2, "starts_per_second": 20, "max_buffered_pages": 20},
        ) == {"job_id": str(job.pk), "state": "waiting_for_live_writer"}

        bulk_calls = []
        orig_in_bulk = CollectionEvidenceArchive.objects.in_bulk
        monkeypatch.setattr(
            CollectionEvidenceArchive.objects,
            "in_bulk",
            lambda ids, *a, **kw: (bulk_calls.append(set(ids)), orig_in_bulk(ids, *a, **kw))[1],
        )
        read_calls = []
        orig_read = bp.read_document
        monkeypatch.setattr(
            bp, "read_document", lambda arch: (read_calls.append(arch.pk), orig_read(arch))[1],
        )
        for _ in range(3):
            polled = execute_job(
                job.pk,
                collection_options={"concurrency": 2, "starts_per_second": 20, "max_buffered_pages": 20},
            )
            assert polled == {"job_id": str(job.pk), "state": "waiting_for_live_writer"}
    assert bulk_calls == []
    assert read_calls == []


def test_staging_prefetcher_select_route_preserves_legacy_circuit_errors():
    """Covers review #7: StagingPrefetcher inherits Prefetcher._select_route and must keep legacy
    XClientServerError / BackfillBudgetExhausted contracts rather than leaking _ProbeInFlight."""
    from types import SimpleNamespace

    from monitor.backfill_prefetch import Prefetcher, PrefetchOptions
    from monitor.backfill_resources import BackfillBudgetExhausted
    from monitor.backfill_staging import StagingPrefetcher
    from x_monitor.x_client import XClientServerError

    probing_circuit = SimpleNamespace(
        is_probe=lambda: True,
        primary_permitted=lambda now: False,
        next_eligible_at=lambda now: None,
    )
    sp = StagingPrefetcher.__new__(StagingPrefetcher)
    Prefetcher.__init__(sp, None, None, None, PrefetchOptions())
    sp.router = SimpleNamespace(
        provider_circuits={"twitterapi:on_demand": probing_circuit},
        twexapi_key=None,
        twex_circuit=None,
        provider_order=("twitterapi:on_demand",),
        _choose_search_provider=lambda: (_ for _ in ()).throw(XClientServerError("all open")),
    )
    with pytest.raises(XClientServerError):
        sp._select_route(SimpleNamespace(cursor=None))
    with pytest.raises(BackfillBudgetExhausted):
        sp._select_route(SimpleNamespace(cursor="twitterapi:on_demand:cur"))


def test_overlapping_live_and_backfill_decoupled_beats_serial_baseline_without_degrading_live(
    http_pages,
):
    """Covers Success Criteria: under ~80% live harvest_writer_lock occupancy, decoupled archive prefetch
    completes significantly more pages/routes than serial baseline while live ticks stay 100% healthy."""

    def run_scenario(*, mode: str, id_offset: int):
        job = job_for_scopes(6, request_cap=50, maximum=50, job_key=f"overlap-{mode}")
        stop_live = threading.Event()
        live_ready = threading.Event()
        live_stats = {"ticks": 0, "max_wait_s": 0.0, "errors": []}

        def live_loop():
            try:
                tick = 0
                while not stop_live.is_set():
                    started = time.monotonic()
                    with harvest_writer_lock(
                        execution_mode="live",
                        entrypoint=f"test.overlap.{mode}",
                        wait_for_backfill_seconds=5,
                    ) as lease:
                        wait_s = time.monotonic() - started
                        assert lease.acquired, f"live failed to acquire lock in {mode}"
                        live_stats["max_wait_s"] = max(live_stats["max_wait_s"], wait_s)
                        live_ready.set()
                        tick += 1
                        tick_time = datetime(2026, 12, 7, 0, tick, 0, tzinfo=UTC)
                        CallState.objects.update_or_create(
                            brand_id="*",
                            call_id="B1",
                            call_kind="B",
                            bucket="",
                            query_id=f"live-b1-{mode}",
                            defaults={"last_completed_at": tick_time},
                        )
                        Post.objects.create(
                            tweet_id=f"live-{mode}-{tick}",
                            text=f"live tick {tick}",
                        )
                        live_stats["ticks"] = tick
                        # Hold writer lock for 75% of a 1.60s cycle (1.20s held, 0.40s gap).
                        stop_live.wait(1.20)
                    stop_live.wait(0.40)
            except BaseException as exc:  # noqa: BLE001
                live_stats["errors"].append(exc)
                live_ready.set()
            finally:
                connections["default"].close()

        slow_provider = _multi_page_responder(
            3, on_request=lambda _params: time.sleep(0.35), id_offset=id_offset,
        )

        thread = threading.Thread(target=live_loop, daemon=True)
        thread.start()
        started_wall = time.monotonic()
        try:
            assert live_ready.wait(5)
            deadline = time.monotonic() + 6.5
            options = (
                {"concurrency": 4, "starts_per_second": 20, "max_buffered_pages": 60}
                if mode == "candidate"
                else None
            )
            with http_pages(slow_provider):
                while time.monotonic() < deadline:
                    try:
                        report = execute_job(job.pk, collection_options=options)
                    except CommandError:
                        # Coupled serial mode aborts a page when live queues before HTTP starts.
                        assert mode == "baseline"
                        time.sleep(0.15)
                        continue
                    job.refresh_from_db()
                    if job.state == "completed" or report.get("collection_drained"):
                        break
                    time.sleep(0.02 if mode == "candidate" else 0.15)
        finally:
            elapsed = time.monotonic() - started_wall
            stop_live.set()
            thread.join(timeout=10)

        assert not live_stats["errors"], live_stats["errors"]
        captured_pages = CollectionRequest.objects.filter(
            scope_run__run__job=job, http_status=200,
        ).count()
        backfill_posts = (
            CollectionObservation.objects.filter(run__job=job, source_subject_kind="post")
            .values_list("post_id", flat=True)
            .distinct()
            .count()
        )
        completed_routes = (
            CollectionScopeRun.objects.filter(
                run_id=job.last_attempt_id, scope_kind="x_query", enumeration_complete=True,
            ).count()
            if job.last_attempt_id
            else 0
        )
        live_cursor = CallState.objects.get(
            brand_id="*", call_id="B1", call_kind="B", bucket="", query_id=f"live-b1-{mode}",
        ).last_completed_at
        return {
            "captured_pages": captured_pages,
            "backfill_posts": backfill_posts,
            "completed_routes": completed_routes,
            "live_ticks": live_stats["ticks"],
            "live_max_wait_s": round(live_stats["max_wait_s"], 4),
            "live_cursor": live_cursor,
            "elapsed_s": round(elapsed, 3),
        }

    baseline = run_scenario(mode="baseline", id_offset=10000)
    candidate = run_scenario(mode="candidate", id_offset=20000)

    assert baseline["live_ticks"] >= 3 and candidate["live_ticks"] >= 3
    assert candidate["live_max_wait_s"] < 1.0
    assert candidate["live_cursor"] == datetime(2026, 12, 7, 0, candidate["live_ticks"], 0, tzinfo=UTC)
    assert candidate["captured_pages"] >= max(12, baseline["captured_pages"] * 2), (baseline, candidate)
    assert candidate["backfill_posts"] >= max(6, baseline["backfill_posts"] * 2), (baseline, candidate)
    assert candidate["completed_routes"] > baseline["completed_routes"], (baseline, candidate)
