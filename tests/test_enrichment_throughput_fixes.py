"""Regression net for enrichment queue, acquisition deferral, concurrent MRE, and Pulse drain fixes."""

from __future__ import annotations

import threading
import time
from datetime import timedelta

import pytest
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from x_monitor.config import Config, DEEPSEEK_0731_MODEL

pytestmark = [pytest.mark.requires_postgres, pytest.mark.django_db(transaction=True)]


def _cfg(*, concurrency: int = 4, batch_cap: int = 60, max_calls_per_cycle: int = 20) -> Config:
    cfg = Config(enabled_models=["deepseek"], daily_ceiling=100)
    cfg.llm.classifier_model = DEEPSEEK_0731_MODEL
    cfg.targeted_extraction.enabled = True
    cfg.targeted_extraction.max_calls_per_cycle = max_calls_per_cycle
    cfg.harvest.enrichment.targeted_extraction_concurrency = concurrency
    cfg.harvest.enrichment.targeted_extraction_max_calls_per_batch = batch_cap
    return cfg


def _make_post_state(
    tweet_id: str,
    *,
    created_at=None,
    classification_status: str = "pending",
    classification_attempts: int = 0,
    translation_requested: bool = False,
    text: str = "DeepSeek releases a new open-weights model DeepSeek-R2.",
):
    from core.models import (
        Brand,
        Post,
        PostBrand,
        PostEnrichmentState,
        PostTypeKey,
        SentimentKey,
    )

    now = created_at or timezone.now()
    post = Post.objects.create(
        tweet_id=tweet_id,
        text=text,
        created_at=now,
        fetched_at=now,
    )
    brand, _ = Brand.objects.get_or_create(
        nickname="deepseek", defaults={"display_name": "DeepSeek"}
    )
    SentimentKey.objects.get_or_create(key="neutral")
    PostTypeKey.objects.get_or_create(key="releases_updates")
    PostTypeKey.objects.get_or_create(key="events")
    PostBrand.objects.create(post=post, brand=brand)
    state = PostEnrichmentState.objects.create(
        post=post,
        classification_status=classification_status,
        classification_attempts=classification_attempts,
        translation_requested=translation_requested,
        created_at=now,
    )
    PostEnrichmentState.objects.filter(pk=state.pk).update(created_at=now)
    state.refresh_from_db()
    return post, state


def test_claim_enrichment_states_skips_translation_queries_and_posts_merge_join():
    from core.models import TargetedExtractionState
    from monitor.enrichment_queue import claim_enrichment_states

    now = timezone.now()
    # All posts in carryover (> 30 min old) to exercise the carryover path where the
    # legacy Merge Join against 2.44 GB `posts` used to stall for 2-3.5 minutes.
    for i in range(6):
        _make_post_state(f"part1-carry-{i}", created_at=now - timedelta(hours=2, minutes=i))
    for i in range(4):
        post, _ = _make_post_state(
            f"part1-mre-{i}",
            created_at=now - timedelta(hours=3 + i),
            classification_status="succeeded",
        )
        te = TargetedExtractionState.objects.create(
            post=post,
            role="model_release_extraction",
            prompt_version="model-release-extraction-v2",
            status="pending",
            model="test-model",
        )
        TargetedExtractionState.objects.filter(pk=te.pk).update(
            updated_at=now - timedelta(minutes=10)
        )

    cfg = _cfg().harvest.enrichment
    cfg.batch_size = 8
    cfg.fresh_batch_size = 4
    with CaptureQueriesContext(connection) as ctx:
        claim = claim_enrichment_states(
            cfg=cfg,
            run_id="part1-no-trans",
            fair_queue=True,
            include_targeted_release=True,
            now=now,
        )

    assert len(claim.states) == 8
    # Verify Post objects were hydrated via in_bulk (no lazy queries on .post)
    with CaptureQueriesContext(connection) as access_ctx:
        texts = [state.post.text for state in claim.states]
    assert len(texts) == 8
    assert len(access_ctx.captured_queries) == 0

    sqls = [q["sql"] for q in ctx.captured_queries]
    # Carryover candidate queries must NOT join post_enrichment_states to posts;
    # only the bounded fresh-lane (< 30 min) newest_first query orders by post.created_at.
    carryover_joins = [
        sql for sql in sqls
        if "post_enrichment_states" in sql
        and 'INNER JOIN "posts"' in sql
        and '"created_at" < ' in sql
    ]
    assert carryover_joins == [], f"Unexpected carryover posts join: {carryover_joins}"
    # No translation due-queue WHERE filter when translation_requested=True has 0 rows
    # (other than the single fast EXISTS probe).
    translation_scans = [
        sql for sql in sqls
        if "WHERE" in sql
        and (
            '"translation_attempts"' in sql.split("WHERE", 1)[1]
            or '"translation_next_attempt_at"' in sql.split("WHERE", 1)[1]
        )
    ]
    assert translation_scans == [], f"Unexpected translation queue scan: {translation_scans}"

    # Verify PostgreSQL EXPLAIN plans on the captured carryover PES and
    # TargetedExtractionState queries can use idx_pes_classify_due /
    # idx_target_extract_due without any Merge Join against posts.
    carryover_cls_sqls = [
        sql for sql in sqls
        if "FROM \"post_enrichment_states\"" in sql
        and '"classification_status" = \'pending\'' in sql
        and '"created_at" < ' in sql
    ]
    tes_sqls = [
        sql for sql in sqls
        if 'FROM "targeted_extraction_states"' in sql
        and "model_release_extraction" in sql
    ]
    assert carryover_cls_sqls, "Expected decomposed carryover classification query"
    assert tes_sqls, "Expected TargetedExtractionState candidate query"
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL enable_seqscan = off")
            cursor.execute("EXPLAIN " + carryover_cls_sqls[0])
            cls_plan = "\n".join(row[0] for row in cursor.fetchall())
            cursor.execute("EXPLAIN " + tes_sqls[0])
            tes_plan = "\n".join(row[0] for row in cursor.fetchall())
    assert "idx_pes_classify_due" in cls_plan, cls_plan
    assert "Merge Join" not in cls_plan and "posts" not in cls_plan.replace("posts_brands", ""), cls_plan
    assert "idx_target_extract_due" in tes_plan, tes_plan


def test_claim_enrichment_states_mre_50_50_newest_oldest_and_retry_balance():
    from core.models import TargetedExtractionState
    from monitor.enrichment_queue import claim_enrichment_states

    now = timezone.now()
    old_mre_ids = set()
    new_mre_ids = set()
    retry_cls_ids = set()

    # 8 old MRE backlog posts (updated_at oldest)
    for i in range(8):
        post, _ = _make_post_state(
            f"mre-old-{i:02d}",
            created_at=now - timedelta(days=5, hours=i),
            classification_status="succeeded",
        )
        te = TargetedExtractionState.objects.create(
            post=post,
            role="model_release_extraction",
            prompt_version="model-release-extraction-v2",
            status="pending",
            model="test-model",
        )
        TargetedExtractionState.objects.filter(pk=te.pk).update(
            updated_at=now - timedelta(days=5, hours=8 - i)
        )
        old_mre_ids.add(post.pk)

    # 8 fresh MRE posts (updated_at newest)
    for i in range(8):
        post, _ = _make_post_state(
            f"mre-new-{i:02d}",
            created_at=now - timedelta(hours=2, minutes=i),
            classification_status="succeeded",
        )
        te = TargetedExtractionState.objects.create(
            post=post,
            role="model_release_extraction",
            prompt_version="model-release-extraction-v2",
            status="pending",
            model="test-model",
        )
        TargetedExtractionState.objects.filter(pk=te.pk).update(
            updated_at=now - timedelta(minutes=10 - i)
        )
        new_mre_ids.add(post.pk)

    # 8 classification retry carryover posts
    for i in range(8):
        post, state = _make_post_state(
            f"cls-retry-{i:02d}",
            created_at=now - timedelta(hours=4, minutes=i),
            classification_status="pending",
            classification_attempts=1,
        )
        state.classification_next_attempt_at = now - timedelta(minutes=5)
        state.save(update_fields=["classification_next_attempt_at"])
        retry_cls_ids.add(post.pk)

    cfg = _cfg().harvest.enrichment
    cfg.batch_size = 12
    cfg.fresh_batch_size = 6
    claim = claim_enrichment_states(
        cfg=cfg,
        run_id="part1-balance",
        fair_queue=True,
        include_targeted_release=True,
        now=now,
    )
    claimed_ids = {s.pk for s in claim.states}
    assert len(claimed_ids) == 12
    assert claimed_ids & old_mre_ids, "Old MRE backlog should not starve"
    assert claimed_ids & new_mre_ids, "Fresh MRE posts should not starve behind old backlog"
    assert claimed_ids & retry_cls_ids, "Classification retries should not starve behind MRE"


def test_queue_after_commit_defers_integration_for_existing_succeeded_hf_job(monkeypatch, settings):
    from core import models, product_release_acquisition as acq
    from core.collection_jobs import register_job, set_job_state
    from core.measurement_taxonomy import digest
    from core.product_release_pipeline import add_claim, attach_source, create_dossier
    from monitor.tasks import acquire_product_release

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    models.DataSource.objects.get_or_create(
        pk="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption"}
    )
    models.EventKind.objects.get_or_create(
        code="product_release", defaults={"label": "Product Release"}
    )
    post = models.Post.objects.create(
        tweet_id="defer-integ-post-1",
        text="We released https://huggingface.co/DeepSeek-AI/DeepSeek-V4 today!",
    )
    dossier = create_dossier(
        event_kind="product_release",
        identity_key=digest(["test-defer-deepseek-v4"]),
    )
    source = attach_source(dossier.pk, post_id=post.pk)
    repo = "DeepSeek-AI/DeepSeek-V4"
    claim = add_claim(
        source.pk,
        claim_kind="release_context",
        scope_key="hf_repo_lead:" + digest(repo.casefold()),
        assertion_text=repo,
        source_excerpt=repo,
        source_locator=f"https://huggingface.co/{repo}",
        extraction_version="test-v1",
    )

    # Pre-create the shared HF exact job with an already-succeeded run.
    key = digest(["release-hf-exact-v1", repo])
    job = register_job(
        job_key="release-hf-exact:" + key,
        source=models.DataSource.objects.get(pk="hf"),
        purpose="content",
        operation="release_acquisition",
        mode="manual",
        definition={"version": 2, "options": {}},
        settings={
            "owner_kind": "source",
            "schedule_kind": "manual",
            "schedule_driver": "manual",
            "max_requests": 3,
            "max_bytes": 1048576,
            "max_seconds": 30,
            "max_items": 10,
        },
        targets=[{
            "target_key": key,
            "native_identifier": repo,
            "target_kind": "model",
            "target_role": "exact_model",
            "resolution_state": "unresolved",
            "gap_reason": "unresolved_product_identity",
        }],
    )
    job = set_job_state(job.pk, "ready")
    run = models.CollectionRun.objects.create(
        job=job,
        status="success",
        ingestion_key=digest(["test-defer-integ-run-1"]),
        started_at=timezone.now() - timedelta(minutes=10),
        completed_at=timezone.now() - timedelta(minutes=9),
    )
    models.CollectionJob.objects.filter(pk=job.pk).update(last_success=run)

    sync_integrate_calls = []
    dispatched = []
    monkeypatch.setattr(
        acq, "integrate_acquisition_run", lambda run_id: sync_integrate_calls.append(run_id)
    )
    monkeypatch.setattr(
        acquire_product_release, "apply_async", lambda **kwargs: dispatched.append(kwargs)
    )

    with transaction.atomic():
        acq.queue_after_commit(claim.pk)

    assert sync_integrate_calls == [], "queue_after_commit must defer integration out of post_fetch"
    assert models.CollectionScopeRun.objects.filter(
        run=run, scope_kind="release_integration", outcome="pending"
    ).exists()
    assert dispatched == [
        {"kwargs": {"job_id": str(job.pk)}, "queue": "trend-narratives", "retry": False}
    ]


def test_nested_integrate_acquisition_run_defers_without_recursion(monkeypatch, settings):
    from core import models, product_release_acquisition as acq
    from core.collection_jobs import register_job
    from core.measurement_taxonomy import digest

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    models.DataSource.objects.get_or_create(
        pk="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption"}
    )
    key = digest(["release-hf-exact-v1", "Nested/Model-1"])
    job = register_job(
        job_key="release-hf-exact:" + key,
        source=models.DataSource.objects.get(pk="hf"),
        purpose="content",
        operation="release_acquisition",
        mode="manual",
        definition={"version": 2, "options": {}},
        settings={
            "owner_kind": "source",
            "schedule_kind": "manual",
            "schedule_driver": "manual",
            "max_requests": 3,
            "max_bytes": 1048576,
            "max_seconds": 30,
            "max_items": 10,
        },
        targets=[{
            "target_key": key,
            "native_identifier": "Nested/Model-1",
            "target_kind": "model",
            "target_role": "exact_model",
            "resolution_state": "unresolved",
            "gap_reason": "unresolved_product_identity",
        }],
    )
    run = models.CollectionRun.objects.create(
        job=job,
        status="success",
        ingestion_key=digest(["test-nested-integ-run-1"]),
        started_at=timezone.now() - timedelta(minutes=5),
        completed_at=timezone.now() - timedelta(minutes=4),
    )

    wakes = []
    monkeypatch.setattr(acq, "dispatch_due_recovery", lambda **kw: wakes.append(kw) or {"status": "scheduled"})

    token = acq._active_acquisition_integration.set(True)
    try:
        with transaction.atomic():
            outcome = acq.integrate_acquisition_run(run.pk)
            # Transaction must stay healthy after nested deferral.
            assert models.CollectionRun.objects.filter(pk=run.pk).exists()
    finally:
        acq._active_acquisition_integration.reset(token)

    assert outcome["status"] == "nested_deferred"
    assert models.CollectionScopeRun.objects.filter(
        run=run,
        scope_kind="release_integration",
        scope_key="post_capture",
        outcome="pending",
    ).exists()
    assert len(wakes) == 1


def test_stage1_published_and_finished_before_targeted_extraction_and_fresh_before_retry(
    monkeypatch, settings
):
    from django.core.management import call_command

    from core.models import (
        PostBrandClassificationState,
        PostEnrichmentState,
        TargetedExtractionState,
    )
    from monitor.cycle import CycleRunner
    from tests.test_u18_runtime_0731 import FixedSlotTransport

    call_command("seed_i18n_labels", verbosity=0)
    settings.X_MONITOR_LLM_PAUSE_SECONDS = 0
    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True

    now = timezone.now()
    # Older release-retry post (already Stage 1 succeeded)
    retry_post, _ = _make_post_state(
        "retry-old-1",
        created_at=now - timedelta(hours=3),
        classification_status="succeeded",
        text="Old DeepSeek release retry tweet about DeepSeek-V3.1",
    )
    te_retry = TargetedExtractionState.objects.create(
        post=retry_post,
        role="model_release_extraction",
        prompt_version="model-release-extraction-v2",
        status="pending",
        model="test-model",
    )
    TargetedExtractionState.objects.filter(pk=te_retry.pk).update(
        updated_at=now - timedelta(minutes=10)
    )
    # Two fresh posts needing Stage 1 + targeted extraction
    fresh1, _ = _make_post_state(
        "fresh-new-1",
        created_at=now - timedelta(minutes=2),
        text="Fresh DeepSeek release announcement 1: DeepSeek-R3 launched!",
    )
    fresh2, _ = _make_post_state(
        "fresh-new-2",
        created_at=now - timedelta(minutes=1),
        text="Fresh DeepSeek release announcement 2: DeepSeek-R3-Lite launched!",
    )

    class ReleaseCandidateTransport(FixedSlotTransport):
        def messages_create(self, **kwargs):
            reply = super().messages_create(**kwargs)
            if "CONTENT ROLE:" in kwargs["system"]:
                for choice in reply["decisions"].values():
                    choice["post_types"] = ["releases_updates"]
            return reply

    cfg = _cfg(concurrency=1, batch_cap=60)
    runner = CycleRunner(
        cfg=cfg,
        cycle_kind="enrichment",
        _post_fetch_clients={"classification": ReleaseCandidateTransport(), "translation": None},
    )

    call_order: list[str] = []
    stage1_statuses_during_first_mre: dict[str, str] = {}

    def fake_mre(_system, user, _model, _max_tokens):
        if not stage1_statuses_during_first_mre:
            # Inspect DB BEFORE the very first targeted extraction completes!
            for pid in (fresh1.pk, fresh2.pk):
                stage1_statuses_during_first_mre[pid] = PostEnrichmentState.objects.get(
                    pk=pid
                ).classification_status
        for pid, marker in (
            (fresh1.pk, "DeepSeek-R3 launched"),
            (fresh2.pk, "DeepSeek-R3-Lite launched"),
            (retry_post.pk, "DeepSeek-V3.1"),
        ):
            if marker in user:
                call_order.append(pid)
                if pid == fresh1.pk:
                    raise RuntimeError("simulated_mre_error")
                break
        return {"records": []}

    runner._targeted_extraction_calls = {"model_release_extraction": fake_mre}
    result = runner._process_enrichment_claim_batch(
        [], run_id="phase1-before-phase2", fair_queue=True
    )

    # Phase 1 committed and finished Stage 1 BEFORE any targeted extraction ran
    assert stage1_statuses_during_first_mre == {
        fresh1.pk: "succeeded",
        fresh2.pk: "succeeded",
    }
    assert result["n_classifications_published"] == 2
    assert PostBrandClassificationState.objects.filter(
        post_id__in=[fresh1.pk, fresh2.pk]
    ).count() == 2
    # Even though fresh-new-1 raised inside targeted extraction, its Stage 1 stayed succeeded!
    assert PostEnrichmentState.objects.get(pk=fresh1.pk).classification_status == "succeeded"
    assert PostEnrichmentState.objects.get(pk=fresh2.pk).classification_status == "succeeded"
    # Fresh posts ran BEFORE the older retry post
    assert set(call_order[:2]) == {fresh1.pk, fresh2.pk}
    assert call_order[2] == retry_post.pk


def test_worker_mode_runs_targeted_extraction_concurrently_up_to_batch_cap(settings):
    from django.core.management import call_command

    from core.models import TargetedExtractionState
    from monitor.cycle import CycleRunner
    from tests.test_u18_runtime_0731 import FixedSlotTransport

    call_command("seed_i18n_labels", verbosity=0)
    settings.X_MONITOR_LLM_PAUSE_SECONDS = 0
    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True

    now = timezone.now()
    for i in range(25):
        post, _ = _make_post_state(
            f"conc-mre-{i:02d}",
            created_at=now - timedelta(minutes=30 - i),
            classification_status="succeeded",
            text=f"DeepSeek concurrent release model-{i:02d} weights dropped.",
        )
        te = TargetedExtractionState.objects.create(
            post=post,
            role="model_release_extraction",
            prompt_version="model-release-extraction-v2",
            status="pending",
            model="test-model",
        )
        TargetedExtractionState.objects.filter(pk=te.pk).update(
            updated_at=now - timedelta(minutes=10)
        )

    cfg = _cfg(concurrency=4, batch_cap=24, max_calls_per_cycle=20)
    runner = CycleRunner(
        cfg=cfg,
        cycle_kind="enrichment",
        _post_fetch_clients={"classification": FixedSlotTransport(), "translation": None},
    )

    lock = threading.Lock()
    in_flight = 0
    peak_in_flight = 0
    barrier_reached = threading.Event()

    def concurrent_mre(_system, _user, _model, _max_tokens):
        nonlocal in_flight, peak_in_flight
        with lock:
            in_flight += 1
            if in_flight > peak_in_flight:
                peak_in_flight = in_flight
            if in_flight >= 2:
                barrier_reached.set()
        barrier_reached.wait(timeout=2.0)
        time.sleep(0.02)
        with lock:
            in_flight -= 1
        return {"records": []}

    runner._targeted_extraction_calls = {"model_release_extraction": concurrent_mre}
    result = runner._process_enrichment_claim_batch(
        [], run_id="conc-worker-batch", fair_queue=True
    )

    assert peak_in_flight >= 2, f"Expected concurrent HTTP calls, got peak={peak_in_flight}"
    assert result["n_targeted_extraction_calls"] == 24
    assert not result["targeted_failed_roles"]


def test_recover_due_product_releases_honors_work_deadline_and_self_dispatches(
    monkeypatch, settings
):
    import time as time_mod

    from core import product_release_acquisition as acq
    from monitor import pulse_processing, tasks

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    settings.BENCHMARK_COLLECTION_ENABLED = False

    clock_val = [1000.0]
    monkeypatch.setattr(time_mod, "monotonic", lambda: clock_val[0])

    def slow_detection():
        clock_val[0] += 86.0  # Exceeds 85s work_deadline immediately
        return {"status": "uncontrolled", "processed": 5, "failed": 0, "due_remaining": False}

    hf_called = []
    wakes = []
    monkeypatch.setattr(pulse_processing, "process_saved_findings", slow_detection)
    monkeypatch.setattr(
        acq,
        "drain_due_hf_acquisitions",
        lambda **kw: hf_called.append(kw) or {"jobs": [], "provider_calls": 0},
    )
    monkeypatch.setattr(
        tasks.recover_due_product_releases, "apply_async", lambda **kw: wakes.append(kw)
    )

    outcome = tasks.recover_due_product_releases.run()
    assert hf_called == [], "HF acquisition must be skipped once 85s work deadline is reached"
    assert outcome["mapping_reconciliation"]["status"] == "deferred"
    assert outcome["source_detection"]["status"] == "deferred"
    assert outcome["registration_recovery"]["status"] == "deferred"
    assert outcome["measurement_followups"]["status"] == "deferred"
    assert outcome["projection_drain"]["status"] == "deferred"
    assert len(wakes) == 1


def test_drain_product_release_detections_drains_redispatches_and_handles_busy(
    monkeypatch, settings
):
    from monitor import pulse_processing, tasks

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    assert settings.CELERY_TASK_ROUTES["monitor.tasks.drain_product_release_detections"] == {
        "queue": "trend-narratives"
    }

    wakes = []
    monkeypatch.setattr(
        tasks.drain_product_release_detections,
        "apply_async",
        lambda **kw: wakes.append(kw),
    )

    # Case 1: productive drain with due_remaining -> immediate re-dispatch
    monkeypatch.setattr(
        pulse_processing,
        "process_saved_findings",
        lambda **kw: {"status": "running", "processed": 12, "failed": 0, "due_remaining": True},
    )
    res1 = tasks.drain_product_release_detections.run()
    assert res1["status"] == "processed"
    assert wakes == [{"queue": "trend-narratives", "retry": False, "countdown": None}]

    # Case 2: busy -> finite countdown retry
    wakes.clear()
    monkeypatch.setattr(
        pulse_processing,
        "process_saved_findings",
        lambda **kw: {"status": "busy", "provider_calls": 0},
    )
    tasks.drain_product_release_detections.run(identity_retry=0)
    assert wakes == [
        {
            "queue": "trend-narratives",
            "retry": False,
            "countdown": 5,
            "kwargs": {"identity_retry": 1},
        }
    ]

    # Case 3: exhausted identity_retry -> no further dispatch
    wakes.clear()
    tasks.drain_product_release_detections.run(identity_retry=3)
    assert wakes == []


def test_drain_posts_loads_config_at_most_once_across_non_finding_posts(monkeypatch):
    from core.product_release_detection_queue import drain_posts, enqueue_posts
    import x_monitor.config as cfg_mod

    ids = []
    for i in range(4):
        post, _ = _make_post_state(
            f"hoist-cfg-{i}",
            classification_status="succeeded",
            text=f"Ordinary commentary post {i} without a release.",
        )
        ids.append(post.pk)
    enqueue_posts(ids)

    load_calls = []
    real_load = cfg_mod.load_config

    def counted_load(path):
        load_calls.append(path)
        return real_load(path)

    monkeypatch.setattr(cfg_mod, "load_config", counted_load)
    drain_posts(limit=10, classified_only=True)
    assert len(load_calls) <= 1, f"Expected load_config at most once, got {len(load_calls)}"


def test_post_fetch_dispatches_detection_drain_when_due_remaining_or_busy(monkeypatch, settings):
    from core import product_release_acquisition as acq
    from monitor import pulse_processing
    from monitor.cycle import CycleRunner

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    dispatches = []
    monkeypatch.setattr(
        acq, "dispatch_detection_drain", lambda **kw: dispatches.append(kw) or {"status": "scheduled"}
    )
    monkeypatch.setattr(acq, "dispatch_due_recovery", lambda **kw: {"status": "scheduled"})
    monkeypatch.setattr(
        pulse_processing,
        "process_saved_findings",
        lambda: {"status": "running", "processed": 5, "failed": 0, "due_remaining": True},
    )

    runner = CycleRunner(
        cfg=_cfg(),
        cycle_kind="enrichment",
        _post_fetch_clients={"classification": None, "translation": None},
    )
    res = runner._run_post_fetch([], run_id="wake-drain-due", fair_queue=True)
    assert res["product_release_detection_dispatch"] == {"status": "scheduled"}
    assert len(dispatches) == 1

    dispatches.clear()
    monkeypatch.setattr(
        pulse_processing,
        "process_saved_findings",
        lambda: {"status": "busy", "provider_calls": 0},
    )
    res_busy = runner._run_post_fetch([], run_id="wake-drain-busy", fair_queue=True)
    assert res_busy["product_release_detection_dispatch"] == {"status": "scheduled"}
    assert len(dispatches) == 1


def test_enrichment_queue_heartbeat_counts_all_three_queues_without_posts_join(caplog):
    import logging

    from core.models import TargetedExtractionState
    from core.product_release_detection_queue import enqueue_posts
    from monitor.management.commands.run_enrichment_worker import (
        emit_enrichment_queue_heartbeat,
    )

    p1, _ = _make_post_state("hb-stage1-1", classification_status="pending")
    p2, _ = _make_post_state("hb-mre-1", classification_status="succeeded")
    TargetedExtractionState.objects.create(
        post=p2,
        role="model_release_extraction",
        prompt_version="model-release-extraction-v2",
        status="pending",
        model="test-model",
    )
    p3, _ = _make_post_state("hb-detect-1", classification_status="succeeded")
    enqueue_posts([p3.pk])

    with caplog.at_level(logging.INFO):
        with CaptureQueriesContext(connection) as ctx:
            counts = emit_enrichment_queue_heartbeat()

    assert counts == {
        "stage1_pending": 1,
        "mre_pending": 1,
        "pulse_detection_pending": 1,
    }
    assert all('JOIN "posts"' not in q["sql"] for q in ctx.captured_queries)
    assert any("enrichment_queue_heartbeat" in rec.message for rec in caplog.records)
