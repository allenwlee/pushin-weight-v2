"""End-to-end call-chain regression net for the 3-part Chatter publication pipeline repair.

Covers:
  Part 1 — Graphics deterministic failures (oversized C1/G1/E1, empty-citation C1, terminal reconcile_due).
  Part 2 — Shared trend-narratives priority isolation, Pulse per-job coalescing, obsolete capture expiry, DB health checks.
  Part 3 — Selector full-request wire sizing (8199/8247/8423 shapes), incumbent history_requests, keep/none schema & validation.
"""

import hashlib
import io
import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import storages
from django.utils import timezone
from jsonschema import Draft202012Validator
from PIL import Image

from core.models import (
    CollectionJob,
    ContentPicture,
    DataSource,
    EditorialStory,
    OriginalContent,
    OriginalContentCall,
    OriginalContentRun,
    OriginalContentText,
    Post,
)
from monitor.original_content import digest
from tests.editorial_support import (
    editorial_storage as editorial_storage,  # noqa: PLC0414
)
from tests.test_chatter_chain import wire
from tests.test_chatter_gathering import (
    ranked as ranked,  # noqa: PLC0414
)
from tests.test_chatter_inputs import gathered
from tests.test_chatter_trends import trends_config

pytestmark = [pytest.mark.django_db, pytest.mark.requires_postgres]

BOUNDARY = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)


class _FakeRedis:
    """Minimal in-memory Redis double for broker-side wakeup coalescing tests."""

    def __init__(self):
        self.store: dict[str, str] = {}
        self.sets: dict[str, set[str]] = {}

    def get(self, key):
        return self.store.get(key)

    def set(self, key, value, *, nx=False, ex=None):
        if nx and key in self.store:
            return False
        self.store[key] = str(value)
        return True

    def delete(self, *keys):
        removed = 0
        for key in keys:
            if key in self.store:
                del self.store[key]
                removed += 1
        return removed

    def sadd(self, key, *members):
        bucket = self.sets.setdefault(key, set())
        before = len(bucket)
        bucket.update(members)
        return len(bucket) - before

    def expire(self, key, ttl):
        return True


def _large_graphics_run(*, fact_count=115, passage_repeat=150, seed_offset=0):
    """Create a realistic Graphics package matching prod runs 5783/6942/7763/8186 (~255 KB handoff)."""
    now = timezone.now()
    base_id = 990011220000 + seed_offset * 1000
    primary_pid = str(base_id)
    post = Post.objects.create(tweet_id=primary_pid, text="Primary saved fact passage.")
    primary_source = {
        "id": post.pk,
        "url": f"https://x.com/i/status/{post.pk}",
        "original_text": "Primary saved fact passage.",
        "author_handle": "alice",
        "created_at": (now - timedelta(minutes=2)).isoformat(),
    }
    facts = [
        {
            "fact_id": "F01",
            "status": "saved_source_post",
            "supporting_passage": primary_source["original_text"],
            "source_refs": [primary_source["url"]],
            "source_post_id": post.pk,
            "snapshot_hash": digest(primary_source),
            "speaker": "alice",
            "source_role": "original",
            "source_usage": "consideration",
        }
    ]
    filler = "Detailed reporting passage about AI lab leadership and benchmark claims. " * passage_repeat
    sources = [primary_source]
    extra_posts = []
    for idx in range(2, fact_count + 1):
        pid = str(base_id + idx)
        extra_posts.append(Post(tweet_id=pid, text=filler[:200], author_handle=f"reporter_{idx}"))
        src = {
            "id": pid,
            "url": f"https://x.com/i/status/{pid}",
            "original_text": filler,
            "author_handle": f"reporter_{idx}",
            "created_at": (now - timedelta(minutes=3)).isoformat(),
        }
        sources.append(src)
        facts.append(
            {
                "fact_id": f"F{idx:02}",
                "status": "saved_source_post",
                "supporting_passage": filler,
                "source_refs": [src["url"]],
                "source_post_id": pid,
                "snapshot_hash": digest(src),
                "speaker": f"reporter_{idx}",
                "source_role": "original",
                "source_usage": "consideration",
                "qualifiers": {"verification_basis": "saved_record", "is_quote": False},
                "attribution_gaps": [],
            }
        )
    if extra_posts:
        Post.objects.bulk_create(extra_posts)
    request = {
        "content_id": 1,
        "run_id": 1,
        "workflow_key": "social-brief",
        "story_id": str(uuid4()),
        "source_cycle_id": str(uuid4()),
        "source_revision": 1,
        "facts_as_of": now.isoformat(),
        "locale": "en",
        "person_ids": [],
        "sources": sources,
        "handoff": {
            "subject": "Oversized Graphics Package Fixture",
            "locale": "en",
            "fact_items": facts,
            "evidence_status": "saved selected source packet",
        },
        "per_story_usd": "4",
        "daily_usd": "40",
    }
    key = f"graphics:{uuid4().hex}"
    run = OriginalContentRun.objects.create(
        source_cycle_id=key,
        workflow_key="graphics-package",
        scope_key=key,
        facts_as_of=now,
        packet_schema_version=1,
        snapshot={"schema_version": "graphics-run/v1", "request": request},
        workflow_version="graphics-package/v1",
        config_snapshot={
            "schema_version": "graphics-limits/v1",
            "locale": "en",
            "per_story_usd": "4",
            "daily_usd": "40",
        },
        execution_state="pending",
    )
    content = OriginalContent.objects.create(
        run=run,
        workflow_key="social-brief",
        output_key="graphics-primary/v1",
        subject_key="oversized-graphics",
        story_id=uuid4(),
        revision=1,
        status="prepared",
        attempted_at=now,
        brand_key_snapshot="",
        selection={"post_ids": [post.pk], "person_ids": []},
        provenance={"schema_version": "graphics-source/v1"},
    )
    return run, content, primary_source


def _valid_c1():
    return {
        "schema_version": "copy-proposals/v3",
        "locale": "en",
        "article": "Alice reported the AI lab shift with direct evidence.",
        "used_fact_ids": ["F01"],
        "evidence_gaps": [],
        "candidates": [
            {
                "id": label,
                "headline": headline,
                "byline": "Direct reporting confirms the lab shakeup.",
                "wordplay_meaning": "Sharp tabloid headline.",
                "cultural_reference": None,
                "used_fact_ids": ["F01"],
            }
            for label, headline in [("A", "ALICE DROPS THE MIC"), ("B", "LAB SHAKEUP")]
        ],
    }


# ---------------------------------------------------------------------------
# Part 1 — Graphics deterministic failures, input bounding, and reconcile_due
# ---------------------------------------------------------------------------


def test_part1_oversized_c1_g1_and_e1_fit_under_300kb_and_preserve_citations(editorial_storage):
    """End-to-end call-chain: oversized ~255 KB handoff completes C1 -> G0 -> G1 -> publication -> E1
    under _MAX_TEMPLATE_BYTES without mutating run.snapshot or breaking citation hash verification."""
    from monitor.editorial.graphics_generation import _MAX_TEMPLATE_BYTES
    from monitor.editorial.graphics_pipeline import (
        advance_step,
        finalize_if_done,
        pending_action,
        review_step,
    )

    run, content, primary_source = _large_graphics_run(fact_count=90, passage_repeat=45)
    raw_handoff_bytes = len(json.dumps(run.snapshot["request"]["handoff"], ensure_ascii=False, indent=2).encode())
    assert raw_handoff_bytes > _MAX_TEMPLATE_BYTES
    original_snapshot = deepcopy(run.snapshot)

    discovery = {
        "schema_version": "graphics-discovery/v3",
        "queries": [],
        "preferred_sites": [],
        "reuse_asset_refs": [],
        "approaches": [
            {
                "candidate_id": label,
                "approach": "original_visual_concept",
                "reason": "Direct scene.",
                "reference_target": None,
            }
            for label in ("A", "B")
        ],
    }
    design = {
        "schema_version": "graphics-treatments/v2",
        "source_gaps": [],
        "treatments": [
            {
                "candidate_id": label,
                "idea": "Graphic scene.",
                "why_it_bites": "Lands the joke.",
                "input_asset_refs": [],
                "aspect_ratio": "3:4",
                "still_prompt": "Draw the scene.",
                "motion_prompt": "Pan smoothly.",
            }
            for label in ("A", "B")
        ],
    }
    sent_bodies = []
    stage_outputs = iter([_valid_c1(), discovery, design])

    def transport(endpoint, key, body, **kwargs):
        encoded = json.dumps(body, ensure_ascii=False).encode()
        assert len(encoded) <= _MAX_TEMPLATE_BYTES
        sent_bodies.append(body)
        return (
            200,
            json.dumps(
                {
                    "model": "openai/gpt-6-sol",
                    "usage": {"cost": "0.01"},
                    "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(next(stage_outputs))}}],
                }
            ).encode(),
        )

    results = [
        advance_step(run.pk, owner="worker", keys={"OPENROUTER_API_KEY": "fake"}, transport=transport, configured_daily_limit=40)
        for _ in range(5)
    ]
    assert [r["stage"] for r in results] == ["C1", "G0", "source_lookup", "G1", "publication"]
    assert results[-1]["state"] == "published"
    text = OriginalContentText.objects.get(pk=results[-1]["text_id"])
    assert text.headline == "ALICE DROPS THE MIC"
    citation = text.sources.get()
    assert citation.post_id == primary_source["id"]
    assert citation.source_hash == digest(primary_source)

    # Save a real still in editorial_media so E1 exercises graphics-request/v2 template recipe sizing too.
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), "blue").save(buf, format="PNG")
    still_bytes = buf.getvalue()
    still_sha = hashlib.sha256(still_bytes).hexdigest()
    still_name = storages["editorial_media"].save(f"graphics/{run.pk}/still.png", ContentFile(still_bytes))
    ContentPicture.objects.create(
        run=run,
        text=text,
        content_kind="chatter",
        content_id=str(text.public_id),
        revision_hash=digest({"still": still_sha}),
        mode="generated",
        state="complete",
        generated_storage_name=still_name,
        generated_sha256=still_sha,
        provenance={
            "schema_version": "graphics-artifact/v1",
            "role": "still",
            "candidate_id": "A",
            "mime": "image/png",
            "content_id": str(content.pk),
        },
    )
    # Mark video skipped so review_step is due right away.
    run.refresh_from_db()
    run.decisions = {**run.decisions, "graphics_skipped_stages": {"V1": "test_skip"}}
    run.save(update_fields=["decisions"])

    def review_transport(endpoint, key, body, **kwargs):
        msg_content = body["messages"][1]["content"]
        prompt = msg_content[0]["text"] if isinstance(msg_content, list) else msg_content
        inputs, _ = json.JSONDecoder().raw_decode(prompt.split("\n\nSUPPLIED INPUTS:\n", 1)[1])
        score = {
            "schema_version": "eic-scorecard/v1",
            "text_id": inputs["text_id"],
            "content_revision": inputs["content_revision"],
            "summary": "Reviewed.",
            "scores": {
                k: 4
                for k in (
                    "factual_support",
                    "attribution_uncertainty",
                    "headline_craft",
                    "clarity_context",
                    "image_claim_fit",
                    "likeness",
                    "lettering",
                )
            },
            "findings": [],
            "reviewed_asset_refs": ["published:still"],
            "not_reviewed": [],
            "suggested_admin_follow_up": [],
        }
        return (
            200,
            json.dumps(
                {
                    "model": "openai/gpt-6-sol",
                    "usage": {"cost": "0.01"},
                    "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(score)}}],
                }
            ).encode(),
        )

    reviewed = review_step(
        run.pk,
        owner="reviewer",
        keys={"OPENROUTER_API_KEY": "fake"},
        transport=review_transport,
        configured_daily_limit=40,
    )
    assert reviewed["state"] == "completed"
    e1_call = OriginalContentCall.objects.get(request_identity=f"graphics:{run.pk}:E1")
    assert len(e1_call.request_packet["request_template"].encode()) <= _MAX_TEMPLATE_BYTES
    assert pending_action(run.pk) is None
    assert finalize_if_done(run.pk)
    run.refresh_from_db()
    assert run.execution_state == "complete"
    assert run.snapshot == original_snapshot


def test_part1_empty_citations_c1_rejected_on_new_and_saved_runs_without_reconcile_loop():
    """Both fresh empty-citation C1 responses and already-saved prod 5809/5997/5999/7686/7687 runs
    terminate cleanly without publishing uncited copy or looping in reconcile_due."""
    from monitor.editorial.graphics_dispatch import reconcile_due
    from monitor.editorial.graphics_pipeline import (
        advance_step,
        finalize_if_done,
        pending_action,
    )

    # Case A: new C1 returning empty used_fact_ids (like prod 5999/7686) fails inside submit_once.
    run_new, _, _ = _large_graphics_run(fact_count=3, passage_repeat=2)
    empty_reply = {
        "schema_version": "copy-proposals/v3",
        "locale": "en",
        "article": "Speculative copy without sources.",
        "used_fact_ids": [],
        "evidence_gaps": ["No supporting fact found."],
        "candidates": [
            {
                "id": label,
                "headline": "UNCITED HEADLINE",
                "byline": "Supporting line.",
                "wordplay_meaning": "None.",
                "cultural_reference": None,
                "used_fact_ids": [],
            }
            for label in ("A", "B")
        ],
    }
    calls_made = []

    def empty_transport(endpoint, key, body, **kwargs):
        calls_made.append(body)
        return (
            200,
            json.dumps(
                {
                    "model": "openai/gpt-6-sol",
                    "usage": {"cost": "0.01"},
                    "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(empty_reply)}}],
                }
            ).encode(),
        )

    res_new = advance_step(
        run_new.pk,
        owner="worker",
        keys={"OPENROUTER_API_KEY": "fake"},
        transport=empty_transport,
        configured_daily_limit=40,
    )
    assert res_new["state"] == "failed" and res_new["next_action"] is None
    assert len(calls_made) == 1
    assert pending_action(run_new.pk) is None
    assert finalize_if_done(run_new.pk)
    run_new.refresh_from_db()
    assert run_new.execution_state == "suspended"
    assert not OriginalContentText.objects.filter(narrative__run=run_new).exists()

    # Case B: already-persisted completed C1 with empty used_fact_ids (exact shape of prod 5809/5997/5999/7686/7687).
    run_saved, content_saved, _ = _large_graphics_run(fact_count=3, passage_repeat=2, seed_offset=2)
    now = timezone.now()
    wire_str = json.dumps({"messages": [{"role": "user", "content": "saved"}]}, ensure_ascii=False)
    OriginalContentCall.objects.create(
        run=run_saved,
        stage=f"gfx:{run_saved.pk}:C1",
        workflow_key=content_saved.workflow_key,
        kind="text",
        request_identity=f"graphics:{run_saved.pk}:C1",
        request_hash=hashlib.sha256(wire_str.encode()).hexdigest(),
        request_packet={"schema_version": "graphics-request/v1", "request_json": wire_str},
        response_hash=digest(empty_reply),
        response_payload=empty_reply,
        state="completed",
        reserved_at=now,
        sent_at=now,
        completed_at=now,
    )
    forbidden = Mock(side_effect=AssertionError("must never make a duplicate paid call"))
    res_saved = advance_step(
        run_saved.pk,
        owner="worker",
        keys={"OPENROUTER_API_KEY": "fake"},
        transport=forbidden,
        configured_daily_limit=40,
    )
    assert res_saved["state"] == "invalid_saved_response"
    assert pending_action(run_saved.pk) is None
    assert finalize_if_done(run_saved.pk)
    run_saved.refresh_from_db()
    assert run_saved.execution_state == "suspended"
    assert not forbidden.called

    # Repeated reconcile_due scans dispatch 0 tasks for both runs.
    with patch("monitor.editorial.graphics_dispatch.dispatch_creation") as dc, patch(
        "monitor.editorial.graphics_dispatch.dispatch_review"
    ) as dr:
        assert reconcile_due()["dispatched"] == 0
        assert reconcile_due()["dispatched"] == 0
        dc.assert_not_called()
        dr.assert_not_called()


def test_part1_deterministic_media_or_review_failure_preserves_published_copy():
    """Deterministic failure in G1 or E1 skips that stage, keeps published copy intact, and completes."""
    from monitor.editorial.graphics_pipeline import (
        advance_step,
        finalize_if_done,
        pending_action,
        review_step,
    )

    run, _, _ = _large_graphics_run(fact_count=2, passage_repeat=1)
    discovery = {
        "schema_version": "graphics-discovery/v3",
        "queries": [],
        "preferred_sites": [],
        "reuse_asset_refs": [],
        "approaches": [
            {"candidate_id": label, "approach": "original_visual_concept", "reason": "R.", "reference_target": None}
            for label in ("A", "B")
        ],
    }
    outputs = iter([_valid_c1(), discovery])

    def transport(endpoint, key, body, **kwargs):
        return (
            200,
            json.dumps(
                {
                    "model": "openai/gpt-6-sol",
                    "usage": {"cost": "0.01"},
                    "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(next(outputs))}}],
                }
            ).encode(),
        )

    assert advance_step(run.pk, owner="w", keys={"OPENROUTER_API_KEY": "k"}, transport=transport, configured_daily_limit=40)["stage"] == "C1"
    assert advance_step(run.pk, owner="w", keys={"OPENROUTER_API_KEY": "k"}, transport=transport, configured_daily_limit=40)["stage"] == "G0"
    assert advance_step(run.pk, owner="w", keys={"OPENROUTER_API_KEY": "k"}, transport=transport, configured_daily_limit=40)["stage"] == "source_lookup"

    # Simulate deterministic ValueError during G1 request build/send.
    with patch("monitor.editorial.graphics_pipeline.build_text_request", side_effect=ValueError("Request template exceeds limit")):
        g1_res = advance_step(run.pk, owner="w", keys={"OPENROUTER_API_KEY": "k"}, transport=transport, configured_daily_limit=40)
    assert g1_res["stage"] == "G1" and g1_res["state"] == "skipped" and g1_res["next_action"] == "advance"

    pub_res = advance_step(run.pk, owner="w", keys={"OPENROUTER_API_KEY": "k"}, transport=transport, configured_daily_limit=40)
    assert pub_res["stage"] == "publication" and pub_res["state"] == "published"
    text = OriginalContentText.objects.get(pk=pub_res["text_id"])

    # Simulate deterministic ValueError during E1 advisory review.
    with patch("monitor.editorial.graphics_pipeline.build_text_request", side_effect=ValueError("Request template exceeds limit")):
        e1_res = review_step(run.pk, owner="r", keys={"OPENROUTER_API_KEY": "k"}, transport=transport, configured_daily_limit=40)
    assert e1_res["state"] == "skipped"
    assert pending_action(run.pk) is None
    assert finalize_if_done(run.pk)
    run.refresh_from_db()
    assert run.execution_state == "complete"
    text.refresh_from_db()
    assert text.headline == "ALICE DROPS THE MIC" and text.sources.exists()


# ---------------------------------------------------------------------------
# Part 2 — Priority isolation, Pulse coalescing, obsolete capture expiry, DB
# ---------------------------------------------------------------------------


def test_part2_trend_narratives_priority_puts_fresh_chatter_ahead_of_pulse_backlog(
    settings, django_capture_on_commit_callbacks
):
    """Call-chain + real Kombu Redis priority mapping: Chatter (pri 0) preempts Pulse detection (3)
    and Pulse acquisition/recovery (6), while both streams progress without starvation."""
    from kombu.transport.redis import PRIORITY_STEPS, Channel

    from core.product_release_acquisition import (
        PULSE_BACKGROUND_PRIORITY,
        PULSE_DETECTION_DRAIN_PRIORITY,
        _dispatch_if_enabled,
        dispatch_detection_drain,
        dispatch_due_recovery,
    )
    from monitor.editorial.dispatch import dispatch_chatter_due_slot

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    settings.PULSE_WAKEUP_COALESCE_ENABLED = False
    settings.ORIGINAL_CONTENT_STORAGE = "shared"

    ds, _ = DataSource.objects.get_or_create(pk="hf", defaults={"display_name": "Hugging Face"})
    jobs = [
        CollectionJob.objects.create(
            job_key=f"release-hf-search:pri-test-{i}-{uuid4().hex[:8]}",
            source=ds,
            purpose="catalog",
            operation="hf_search",
            mode="manual",
            definition={"query": f"pri-test-{i}"},
            definition_sha256="b" * 64,
        )
        for i in range(5)
    ]
    enqueued = []

    def record(name):
        def _apply(*args, **kwargs):
            enqueued.append((name, kwargs["queue"], kwargs.get("priority", 0)))
        return _apply

    cfg = trends_config()
    rolling = cfg.model_copy(
        update={"chatter": cfg.chatter.model_copy(update={"discovery_lane": "personalized-trends-v2"})}
    )

    with (
        patch("monitor.tasks.acquire_product_release.apply_async", side_effect=record("pulse_acq")),
        patch("monitor.tasks.recover_due_product_releases.apply_async", side_effect=record("pulse_rec")),
        patch("monitor.tasks.drain_product_release_detections.apply_async", side_effect=record("pulse_det")),
        patch("monitor.tasks.chatter_stage.apply_async", side_effect=record("chatter")),
        patch("django.utils.timezone.now", return_value=BOUNDARY),
        django_capture_on_commit_callbacks(execute=True),
    ):
        for job in jobs:
            _dispatch_if_enabled(job)
        dispatch_due_recovery()
        dispatch_detection_drain()
        dispatch_chatter_due_slot("c1", BOUNDARY, cfg=rolling, purpose="scheduled")

    by_name = {}
    for name, queue, pri in enqueued:
        assert queue == "trend-narratives"
        by_name.setdefault(name, set()).add(pri)
    assert by_name["chatter"] == {0}
    assert by_name["pulse_det"] == {PULSE_DETECTION_DRAIN_PRIORITY} == {3}
    assert by_name["pulse_rec"] == {PULSE_BACKGROUND_PRIORITY} == {6}
    assert by_name["pulse_acq"] == {PULSE_BACKGROUND_PRIORITY} == {6}

    # Verify against real Kombu Redis priority_steps & BRPOP key ordering:
    assert settings.CELERY_BROKER_TRANSPORT_OPTIONS["queue_order_strategy"] == "priority"
    assert PRIORITY_STEPS == [0, 3, 6, 9]
    fake_chan = Channel.__new__(Channel)
    fake_chan.priority_steps = PRIORITY_STEPS
    fake_chan.sep = "\x06\x16"
    # Simulate BRPOP key list order across priorities:
    brpop_keys = [fake_chan._q_for_pri("trend-narratives", p) for p in PRIORITY_STEPS]
    queues_state: dict[str, list[str]] = {k: [] for k in brpop_keys}
    for name, queue, pri in enqueued:
        queues_state[fake_chan._q_for_pri(queue, pri)].append(name)
    popped = []
    while any(queues_state.values()):
        for key in brpop_keys:
            if queues_state[key]:
                popped.append(queues_state[key].pop(0))
                break
    # Every fresh Chatter task runs BEFORE Pulse detection (3), which runs BEFORE Pulse acq/recovery (6),
    # and all Pulse tasks still complete afterward.
    chatter_indices = [i for i, n in enumerate(popped) if n == "chatter"]
    pulse_indices = [i for i, n in enumerate(popped) if n != "chatter"]
    assert chatter_indices and pulse_indices
    assert max(chatter_indices) < min(pulse_indices)
    assert len(pulse_indices) == 7


def test_part2_pulse_acquisition_job_wakeup_coalescing_deduplicates_across_transactions(settings):
    """10 separate dispatches for the same CollectionJob enqueue 1 task until acquire_product_release starts."""
    import core.product_release_acquisition as pra
    from monitor.tasks import acquire_product_release

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    settings.PULSE_WAKEUP_COALESCE_ENABLED = True
    fake_redis = _FakeRedis()
    ds, _ = DataSource.objects.get_or_create(pk="hf", defaults={"display_name": "Hugging Face"})
    job = CollectionJob.objects.create(
        job_key=f"release-hf-search:coalesce-{uuid4().hex[:8]}",
        source=ds,
        purpose="catalog",
        operation="hf_search",
        mode="manual",
        definition={"query": "coalesce-test"},
        definition_sha256="c" * 64,
    )
    with (
        patch.object(pra, "_pulse_wakeup_redis", return_value=fake_redis),
        patch("monitor.tasks.acquire_product_release.apply_async") as mock_apply,
    ):
        for _ in range(10):
            pra._flush_dispatched_jobs([job.pk])
        assert mock_apply.call_count == 1
        assert mock_apply.call_args.kwargs["priority"] == pra.PULSE_BACKGROUND_PRIORITY

        # Executing the task clears the per-job key so a legitimate subsequent wakeup enqueues again.
        with patch.object(pra, "drain_due_hf_acquisitions", return_value={"selected": 0, "jobs": [], "provider_calls": 0}):
            acquire_product_release.run(job_id=str(job.pk))
        pra._flush_dispatched_jobs([job.pk])
        assert mock_apply.call_count == 2


def test_part2_recover_chatter_starts_expires_obsolete_captures_and_prioritizes_fresh_work(
    django_capture_on_commit_callbacks,
):
    """Expired >15m CAPTURE_SCOPE rows are retired in DB (0 enqueues); fresh capture & ready ranking run first."""
    from monitor.editorial.chatter_trends import (
        CAPTURE_SCOPE,
        DECISION_SCOPE,
        checkpoint,
        envelope_for,
        reserve_due_slot,
    )
    from monitor.editorial.dispatch import recover_chatter_starts

    cfg = trends_config()
    rolling = cfg.model_copy(
        update={"chatter": cfg.chatter.model_copy(update={"discovery_lane": "personalized-trends-v2"})}
    )
    now = BOUNDARY + timedelta(minutes=6)
    with patch("django.utils.timezone.now", return_value=now):
        # 5 obsolete captures from hours/days ago (exact shape of prod 8128/8137/8139/8143).
        old_captures = [
            reserve_due_slot(
                f"old-{i}",
                BOUNDARY - timedelta(hours=i + 1),
                cfg=rolling,
                purpose="scheduled",
                scope=CAPTURE_SCOPE,
            )[0]
            for i in range(5)
        ]
        # 1 fresh capture still inside its 15-minute observation window.
        fresh_capture = reserve_due_slot(
            "fresh-cap", BOUNDARY, cfg=rolling, purpose="scheduled", scope=CAPTURE_SCOPE
        )[0]
        # 1 ready decision at BOUNDARY (now = BOUNDARY + 6m > 5m grace).
        ready_decision = reserve_due_slot(
            "ready-dec", BOUNDARY, cfg=rolling, purpose="scheduled", scope=DECISION_SCOPE
        )[0]
        # 3 older ranked continuations competing for recovery slots.
        old_continuations = []
        for i in range(1, 4):
            cont = reserve_due_slot(
                f"cont-{i}",
                BOUNDARY - timedelta(minutes=30 * i),
                cfg=rolling,
                purpose="scheduled",
                scope=DECISION_SCOPE,
            )[0]
            state = checkpoint(cont).model_copy(update={"phase": "ranked"})
            OriginalContentRun.objects.filter(pk=cont.pk).update(
                outcome={"phase": "selected", "trends": state.model_dump(mode="json")},
                discovery_state="complete",
            )
            old_continuations.append(cont)

        task = Mock()
        with (
            patch("monitor.editorial.chatter_trends.read_ranked_batch"),
            django_capture_on_commit_callbacks(execute=True),
        ):
            result = recover_chatter_starts(cfg=rolling, task=task, limit=4)

        assert result == {"enqueued": 4}
        events = [call.kwargs["args"] for call in task.apply_async.call_args_list]
        assert events[0] == ["discover", envelope_for(ready_decision)]
        assert events[1] == ["discover", envelope_for(fresh_capture)]
        assert all(args[0] == "select" for args in events[2:])
        # Every obsolete capture was retired in DB without hitting Celery.
        for dead in old_captures:
            dead.refresh_from_db()
            state = checkpoint(dead)
            assert state.phase == "held"
            assert state.error_code == "official_observation_window_elapsed"
            assert state.terminal_at is not None
            assert dead.execution_state == "failed" and dead.discovery_state == "failed"


def test_part2_db_connection_health_checks_and_celery_signal_hooks():
    """Verify CONN_HEALTH_CHECKS is enabled and Celery prerun/postrun close old DB connections."""
    import project.celery as proj_celery

    assert settings.DATABASES["default"].get("CONN_HEALTH_CHECKS") is True
    with patch("django.db.close_old_connections") as close_mock:
        proj_celery._close_old_db_connections_prerun()
        proj_celery._close_old_db_connections_postrun()
    assert close_mock.call_count == 2


# ---------------------------------------------------------------------------
# Part 3 — Selector full-request wire sizing, incumbent history, keep rules
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "case_name,n_candidates,posts_per_cand,has_event_history,include_parent",
    [
        ("run_8199_4cands_200posts", 4, 51, False, True),
        ("run_8247_3cands_126posts_large_gathering", 3, 42, False, True),
        ("run_8423_6cands_203posts_event_history", 6, 34, True, True),
    ],
)
@pytest.mark.parametrize("ranked", [1], indirect=True)
def test_part3_oversized_selector_cases_fit_under_390kb_and_reconstruct_exact_hash(
    ranked, monkeypatch, case_name, n_candidates, posts_per_cand, has_event_history, include_parent
):
    """Reproduces prod runs 8199 (546 KB), 8247 (432 KB), and 8423 (566 KB) through _selection_request + json_call."""
    from monitor.editorial.chatter_accounting import call_once
    from monitor.editorial.chatter_inputs import (
        _SELECTION_V6,
        _selection_packet,
        _selection_request,
        reconstruct_selection_request,
    )
    from monitor.editorial.chatter_trends import DECISION_SCOPE
    from monitor.editorial.providers import json_call, request_fingerprint

    run, cfg = gathered(ranked, 1)
    run.scope_key = DECISION_SCOPE
    limit = cfg.max_packet_bytes + cfg.max_schema_bytes + 30000

    # Build a synthetic frozen snapshot with up to 200 distinct long posts (each with long text, quote, and local_parent).
    sources = {}
    post_ids_pool = []
    long_text = "Detailed AI industry commentary and quotes from researchers. " * 25
    long_parent = "Parent thread context explaining the controversy in full detail. " * 40
    total_distinct = min(200, n_candidates * posts_per_cand)
    for i in range(total_distinct):
        pid = str(9100000000000000000 + i)
        post_ids_pool.append(pid)
        sources[pid] = {
            "kind": "x_post",
            "id": pid,
            "original_text": long_text,
            "created_at": (run.facts_as_of - timedelta(minutes=2)).isoformat(),
            "observed_at": run.facts_as_of.isoformat(),
            "verification_basis": "provider_receipt",
            "source_language": "en",
            "url": f"https://x.com/i/status/{pid}",
            "author_handle": f"user_{i}",
            "author_id": str(10000 + i),
            "stored_quote": long_text[:1300],
            "local_parent": long_parent if include_parent else "",
            "quoted_author_handle": "quoted_user",
            "parent_author_handle": "parent_user",
            "quoted_post_id": "111",
            "parent_post_id": "222",
            "is_quote": True,
            "is_retweet": False,
            "is_reply": True,
            "excerpt_truncated": False,
            "images": [],
            "brand_keys": ["openai"],
            "counters": {
                "observed_at": run.facts_as_of.isoformat(),
                "likes": 100 + i,
                "replies": 10,
                "reposts": 20,
                "quotes": 5,
            },
        }

    payload = _selection_packet(run, cfg)
    # Stub resolved_sources after reading the seed run so we exercise large 200-post windows cleanly.
    monkeypatch.setattr("monitor.editorial.chatter_inputs.resolved_sources", lambda _snap: deepcopy(sources))
    base_cand = payload["candidates"][0]
    payload["candidates"] = []
    payload["measurements"] = []
    payload["source_language_evidence"] = []
    for c_idx in range(n_candidates):
        start = (c_idx * posts_per_cand) % len(post_ids_pool)
        pids = [post_ids_pool[(start + j) % len(post_ids_pool)] for j in range(posts_per_cand)]
        ref = str(uuid4())
        cand = {
            **deepcopy(base_cand),
            "candidate_ref": ref,
            "post_ids": pids,
            "evidence": [deepcopy(sources[pid]) for pid in pids],
            "source_identities": [
                {"source_id": pid, "author_handle": f"user_{pid[-3:]}", "person_links": [{"person_id": str(uuid4()), "role": "mentioned", "resolution_status": "confirmed"}]}
                for pid in pids
            ],
            "source_usages": dict.fromkeys(pids, "consideration"),
        }
        if has_event_history:
            cand["event_history"] = {
                "editions": [
                    {
                        "edition_id": str(uuid4()),
                        "story_id": ref,
                        "dossier_id": None,
                        "locale": "en",
                        "published": run.facts_as_of.isoformat(),
                        "headline": "Prior Story",
                        "angle": "Prior angle.",
                        "article": "Prior body.",
                        "cited_passages": [],
                    }
                ],
                "dossiers": [],
            }
        payload["candidates"].append(cand)
        payload["measurements"].append(
            {
                "measurement_ref": f"measurement:{ref}",
                "candidate_ref": ref,
                "observed_post_count": len(pids),
                "distinct_known_authors": len(pids),
                "all_x_discussion_total": None,
                "independent_confirmation_count": None,
                "posts": [
                    {
                        "source_id": pid,
                        "observed_at": run.facts_as_of.isoformat(),
                        "previous_observed_at": None,
                        "seconds": None,
                        "cumulative": sources[pid]["counters"],
                        "delta": None,
                        "per_15_minutes": None,
                        "author_baseline": None,
                        "acceleration": None,
                    }
                    for pid in pids
                ],
            }
        )
        payload["source_language_evidence"].append(
            {
                "language_evidence_ref": f"language:{ref}",
                "candidate_ref": ref,
                "sources": [{"source_id": pid, "language": "en"} for pid in pids],
            }
        )

    built, full = _selection_request(run, "selector:0", payload, cfg)
    assert built["input_reference"]["builder"] == _SELECTION_V6
    # Stored full payload retains full unmodified evidence passages.
    assert len(full["candidates"][0]["evidence"][0]["original_text"]) == len(long_text)
    assert len(full["candidates"][0]["evidence"][0]["local_parent"]) == len(long_parent)

    monkeypatch.setenv(cfg.chatter.selector.key_env, "fixture")
    sent = []

    def transport(endpoint, key, body, **kwargs):
        sent.append(body)
        return wire({"fixture": True}, cfg.chatter.selector.model)

    json_call(run, "selector:0", cfg.chatter.selector, built, cfg, transport=transport, reservation=call_once)
    assert len(sent) == 1
    assert len(request_fingerprint(sent[0])[0]) <= limit
    call = run.provider_calls.get(stage="selector:0")
    assert reconstruct_selection_request(call) == sent[0]


@pytest.mark.parametrize("ranked", [1], indirect=True)
def test_part3_selector_allows_incumbent_history_rejects_prose_and_enforces_keep_schema(ranked, monkeypatch):
    """Exercises validate_selection, _constrain_selection_schema, and select_chatter end-to-end:
    - incumbent UUID in history_requests succeeds & triggers selector:1 expansion (with maxItems: 0)
    - prose in history_requests is rejected
    - keep with lead_ref=None is rejected; keep with lead_ref == incumbent_ref succeeds
    - valid no-story ('none') and selected story (7851 shape) succeed cleanly."""
    from monitor.editorial.chatter_chain import select_chatter
    from monitor.editorial.chatter_discovery import POOLS, validate_selection
    from monitor.editorial.chatter_inputs import _selection_packet, _selection_request
    from monitor.editorial.chatter_trends import DECISION_SCOPE

    run, cfg = gathered(ranked, 2)
    run.scope_key = DECISION_SCOPE
    incumbent_story = EditorialStory.objects.create(development_key=f"inc:{uuid4().hex}", anchor_ids=["777"])
    incumbent_id = str(incumbent_story.pk)
    run.outcome = {**run.outcome, "incumbent_refs": {"en-giant": incumbent_id}}
    run.save(update_fields=["scope_key", "outcome"])

    payload = _selection_packet(run, cfg)
    cand = payload["candidates"][0]
    cand_ref = cand["candidate_ref"]
    assert incumbent_id not in {c["candidate_ref"] for c in payload["candidates"]}

    # Verify v6 output_schema explicitly constrains history_requests and keep/none rules.
    built_0, _ = _selection_request(run, "selector:0", payload, cfg)
    schema_0 = json.loads(built_0["user"])["output_schema"]
    assert set(schema_0["properties"]["history_requests"]["items"]["enum"]) == {cand_ref, incumbent_id}
    assert schema_0["properties"]["history_requests"]["maxItems"] == 3
    validator_0 = Draft202012Validator(schema_0)

    def make_reply(*, lead_action="publish", keep_lead_ref=incumbent_id, history_requests=None):
        groups = []
        for pool in POOLS:
            if pool == "en-rest":
                selected_mode = lead_action == "publish"
                groups.append(
                    {
                        "scope_ref": pool,
                        "ranked_candidates": [
                            {
                                "candidate_ref": cand_ref,
                                "rank": 1,
                                "outcome": "selected" if selected_mode else "passed_over",
                                "reason": "Strong source-backed lead.",
                                "measurement_refs": [f"measurement:{cand_ref}"],
                                "history_refs": [f"history:{cand_ref}"],
                                "asset_refs": [],
                            }
                        ],
                        "lead_action": "publish" if selected_mode else "none",
                        "lead_ref": cand_ref if selected_mode else None,
                        "incumbent_ref": None,
                        "reason": "Evaluated pool.",
                        "gaps": [],
                    }
                )
            elif pool == "en-giant":
                groups.append(
                    {
                        "scope_ref": pool,
                        "ranked_candidates": [],
                        "lead_action": "keep",
                        "lead_ref": keep_lead_ref,
                        "incumbent_ref": incumbent_id,
                        "reason": "Retain existing en-giant incumbent.",
                        "gaps": [],
                    }
                )
            else:
                groups.append(
                    {
                        "scope_ref": pool,
                        "ranked_candidates": [],
                        "lead_action": "none",
                        "lead_ref": None,
                        "incumbent_ref": None,
                        "reason": "No eligible candidate.",
                        "gaps": [],
                    }
                )
        return {
            "candidate_tags": [
                {
                    "candidate_ref": cand_ref,
                    "dominant_source_language": "en",
                    "editorial_group": "rest",
                    "pool_ref": "en-rest",
                    "language_evidence_ref": f"language:{cand_ref}",
                    "language_reason": "English posts.",
                    "group_policy_ref": payload["giant_group_policy"]["policy_ref"],
                    "primary_subjects": ["Lab A"],
                    "group_evidence_post_ids": cand["post_ids"][:1],
                    "group_reason": "Outside giant set.",
                    "classification_notes": [],
                }
            ],
            "group_decisions": groups,
            "coverage_notes": [],
            "history_requests": history_requests or [],
        }

    # 1. Prose in history_requests fails BOTH v6 JSON schema AND validate_selection.
    prose_reply = make_reply(history_requests=["Provide the en-giant incumbent's original posts"])
    assert list(validator_0.iter_errors(prose_reply))
    with pytest.raises(ValueError, match="unknown read-only history reference"):
        validate_selection(prose_reply, payload["candidates"], payload["incumbents"], payload["giant_group_policy"]["policy_ref"])

    # 2. keep with lead_ref=None fails BOTH v6 JSON schema AND validate_selection (prod 8043/8232 shape).
    bad_keep = make_reply(keep_lead_ref=None)
    assert list(validator_0.iter_errors(bad_keep))
    with pytest.raises(ValueError, match="keep must retain its own pool incumbent"):
        validate_selection(bad_keep, payload["candidates"], payload["incumbents"], payload["giant_group_policy"]["policy_ref"])

    # 3. Valid no-story ('none' + valid 'keep') passes cleanly.
    valid_no_story = make_reply(lead_action="none", keep_lead_ref=incumbent_id, history_requests=[])
    assert not list(validator_0.iter_errors(valid_no_story))
    assert validate_selection(valid_no_story, payload["candidates"], payload["incumbents"], payload["giant_group_policy"]["policy_ref"]) == valid_no_story

    # 4. End-to-end select_chatter: selector:0 requests incumbent UUID history -> expands -> selector:1 selects story (7851 shape)!
    monkeypatch.setenv(cfg.chatter.selector.key_env, "fixture")
    sent_requests = []
    replies = iter(
        [
            make_reply(lead_action="none", keep_lead_ref=incumbent_id, history_requests=[incumbent_id]),
            make_reply(lead_action="publish", keep_lead_ref=incumbent_id, history_requests=[]),
        ]
    )

    def transport(endpoint, key, body, **kwargs):
        sent_requests.append(body)
        return wire(next(replies), cfg.chatter.selector.model)

    written = []
    with patch("monitor.editorial.chatter_chain.write_chatter", side_effect=lambda *a, **kw: written.append(a)):
        outcome = select_chatter(run.pk, cfg=cfg, transport=transport, enqueue=lambda *a: None)

    assert outcome["status"] == "selected" and outcome["selected"] == 1
    assert len(sent_requests) == 2
    # selector:1 received expanded_history for the incumbent AND maxItems=0 on history_requests.
    sel1_msgs = sent_requests[1].get("messages") or sent_requests[1]["input"]
    sel1_user = json.loads(sel1_msgs[1]["content"])
    assert incumbent_id in sel1_user["expanded_history"]
    assert sel1_user["output_schema"]["properties"]["history_requests"]["maxItems"] == 0
    assert len(written) == len([k for k in cfg.voices if k.startswith("chatter:")])
