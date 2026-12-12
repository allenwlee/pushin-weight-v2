---
title: fix/chatter-publication-pipeline-repair-20261212 plan
artifact_contract: ce-unified-plan/v1
artifact_readiness: implementation-ready
product_contract_source: ollija-annotate-plan
execution: code
ollija:
  change_id: fix-chatter-publication-pipeline-repair-2026-12-12-124247
  branch: fix/chatter-publication-pipeline-repair-20261212
  workflow: plan
  delivery_target: staging
  delivery_selected_by_user: true
  delivery_route: staged
  delivery_route_selected_by_user: true
  staging_transport: commit
---

# Goal

Repair all three independent failure chains that stopped Chatter from publishing after December 7, 2026 JST—(1) Graphics deterministic package failures and infinite retry loops, (2) shared `trend-narratives` queue starvation behind Pulse plus obsolete capture loops and database connection recovery, and (3) Chatter selector wire-size overflows, incumbent history-reference rejections, and `keep` rule failures—without adding new database tables, migrations, or paid Render services, and without interrupting live harvesting or Pulse collection.

## Plain-English Summary

- **Goal and why it matters:** Chatter has not published a new story since December 7 (*SINGAPORE SLING*). Fixing all three broken stages restores reliable end-to-end story selection, writing, media generation, and publication so creative improvements (stills, movies, and G2-R56 voice tuning) can run on a working pipeline.
- **Scope:** Three coordinated backend repairs on a fresh branch from `origin/main` (`d9217ec9`):
  1. **Graphics packages:** Keep C1/G0/G1/E1 requests safely inside the 300 KB Graphics limit without losing source identities or citations, reject empty-citation copy cleanly, and stop `reconcile_due` from looping forever on deterministic failures while keeping already-published copy intact if media or review fails.
  2. **Shared queue & worker protection:** Use the existing Redis priority ordering on `trend-narratives` so fresh Chatter work (`priority=0`) always jumps ahead of bulk Pulse background tasks (`priority=3`/`6`), stop `acquire_product_release` from queueing duplicate messages for the same job, expire dead 15-minute Chatter capture runs directly in PostgreSQL instead of re-queueing them for 8 days, and enable Django DB connection health checks plus Celery task connection cleanup.
  3. **Chatter selector:** Enforce the full 390 KB request budget across all candidates/evidence/metadata in a new versioned builder (`chatter-selection-v6`) while keeping historical `v1`–`v5` reconstruction intact, allow `history_requests` to cite supplied incumbent IDs, and tighten schema + instructions so the model never puts prose in `history_requests` or `null` `lead_ref` on `keep`.
- **Approach:** Zero new tables, zero migrations, zero new JSON columns, and zero new paid Render services. All fixes are implemented and verified against an isolated branch-specific PostgreSQL 18 test database with both unit tests and end-to-end production call-chain regression tests (M18).
- **Completion checks:** All targeted Chatter, Graphics, Pulse acquisition, and new 3-part regression suites pass on a fresh branch-specific PostgreSQL database (`0 failed`, `0 skipped`), `python manage.py check` and `makemigrations --check` pass cleanly, and `ollija annotate-plan <plan-path> --check` passes.
- **Important risks and decisions:** Owner selected exact-commit staging delivery (`delivery_target: staging`, `staging_transport: commit`, `2026-12-12 22:08 JST`) without moving `origin/staging` (`2e0dbb09`) and without deploying to production. Staging resources (`pushinweight-staging-db`, `pushinweight-staging-headlines-broker`, `pushinweight-staging-web`, `pushinweight-staging-headlines`) are resumed only for exact-SHA deployment and live verification, then re-suspended to avoid idle spend and release the shared lock. Resuming the three suspended production Render Graphics workers (`pushinweight-graphics-a`, `pushinweight-graphics-b`, `pushinweight-graphics-review`) and production promotion remain unauthorized until separately ordered.

## Independent Review of Codex’s December 12 Diagnosis

Independently verified against `origin/main` (`d9217ec9`), live read-only Render PostgreSQL (`pushinweight-db-shadow`), live Render service inventory (`render services -o json`), and live `pushinweight-headlines` logs on 2026-12-12 21:37–21:42 JST.

**Confirmed findings:** All four Codex headline findings are accurate—`/chatter/` matches the latest approved DB rows (`19981–19983`, December 7 09:06–09:08 JST from December 5 run `7851`); all 30 pending `graphics-package` runs exist (`9` pre-C1, `5` C1-complete/empty-citations, `3` pre-G1, `13` pre-E1); `pushinweight-headlines` is actively draining Pulse tasks on `trend-narratives`; and all 11 post-cutoff `selector:0` calls + 3 oversized runs (`8199`, `8247`, `8423`) reproduce as reported.

**Six additional root-cause findings added by this review:**
1. **Graphics 300 KB overflow mechanism:** `handoff.fact_items` alone is 252–260 KB across 83–119 items (single passages up to 15,664 bytes), and `graphics_contracts.build_task` pretty-prints with `indent=2`, inflating double-escaped JSON inside `messages[1].content` past `_MAX_TEMPLATE_BYTES = 300_000`. Compact JSON + progressive `supporting_passage` bounding (preserving every `fact_id`, `source_post_id`/`dossier_source_id`, `source_refs`, and `snapshot_hash`) fixes the overflow without breaking `graphics_publication._saved_c1` citation verification.
2. **Why the 5 empty-citation C1 runs (`5809`, `5997`, `5999`, `7686`, `7687`) happened:** Four were explicit model refusals (`headline=""`, `article=""`, `used_fact_ids=[]`) where `openai/gpt-6.1-sol` found the supplied facts didn’t substantiate the topic, and one (`5999`) returned speculative copy with `used_fact_ids=[]`. `validate_stage_output` and `validate_copy_fact_ids` accepted empty sets (`[] <= facts`), causing uncaught `ValueError('used facts require saved source citations')` inside `publish_primary`, which reset `execution_state='pending'` and triggered an infinite 30s loop.
3. **Why Pulse starved Chatter despite `queue_order_strategy: "priority"`:** Installed `celery==5.6.3` / `kombu==5.6.2` executes `BRPOP` across `PRIORITY_STEPS = [0, 3, 6, 9]` (popping `0` strictly before `3`, `6`, `9`). `monitor/editorial/dispatch.py` already sends fresh Chatter at `priority=0`, but `core/product_release_acquisition.py` omits `priority=` on `acquire_product_release`, `recover_due_product_releases`, and `drain_product_release_detections`, so Kombu placed all Pulse tasks into priority `0` alongside Chatter. Moving Pulse to priority `3` (fast detection drain) and `6` (acquisition/recovery) protects Chatter with **$0 new Render compute**.
4. **Root cause of the 4x Pulse message duplication (1,794 msgs / 450 jobs):** `dispatch_due_recovery` and `dispatch_detection_drain` already have Redis wakeup coalescing, but `_flush_dispatched_jobs` (`acquire_product_release`) has none—live worker logs show repeated `acquire_product_release` bursts returning `selected: 0`. Adding per-`job_id` Redis NX coalescing (cleared at task start, fail-open) eliminates duplicate queueing.
5. **Root cause of 428 stuck `CAPTURE_SCOPE` rows and 49/77 wasted Chatter messages:** `recover_chatter_starts()` queries 8 days oldest-first without expiring `CAPTURE_SCOPE` runs past their 15-minute observation window, so the 4 oldest dead captures loop every 60s (`4 × 15 = 60` msgs / 900s TTL) and starve newer work. Also `project/settings.py` lacks `CONN_HEALTH_CHECKS = True` and `project/celery.py` lacks `task_prerun`/`task_postrun` `close_old_connections()`, explaining the Dec 11–12 closed DB connection failures after long HTTP waits.
6. **Exact selector failure mechanics:**
   - Half of the 6 history-reference failures (`8115`, `8275`, `8278` — plus `8232`) requested valid supplied **`incumbent` UUIDs**, which `validate_selection` wrongly rejected because it only checked `set(by_ref)` (candidates) even though `_expanded_history` already supports `EditorialStory` PKs for incumbents! The other 3 (`7944`, `8112`, `8410`) wrote English prose because `history_requests` had no `enum` and `_ROLLING_SELECTOR_SYSTEM` never explained the field.
   - Both `keep` failures (`8043`, `8232`) set `lead_action="keep"`, exact `incumbent_ref`, and `lead_ref=null` because the schema/system prompt never specified `lead_ref == incumbent_ref` when keeping an incumbent not in `ranked_candidates`.
   - Oversized runs (`8199`, `8247`, `8423`) overflowed 390 KB under BOTH `v4` and `v5` because `_SELECTOR_EXCERPT_BYTES = 1200` was fixed regardless of post count (up to 203 post references), `local_parent` was not truncated at all, and `_bound_event_history` only trimmed `event_history`.

## Schema & Storage Review (M19)

- **Tables added:** `0`
- **Tables retired:** `0`
- **Migrations added:** `0` (next free migration number remains `0260`)
- **JSON columns added:** `0`
- **Reused existing storage:**
  - `OriginalContentRun.decisions['graphics_skipped_stages']`, `OriginalContentRun.execution_state`, and `OriginalContentRun.outcome['graphics_state']` for terminal deterministic Graphics failure recording.
  - `OriginalContentRun.outcome['trends']` (`phase='held'`, `error_code='official_observation_window_elapsed'`, `terminal_at`) and `discovery_state='failed'` for expired obsolete capture runs.
  - Existing Celery Redis broker (`CELERY_BROKER_URL`) for per-`job_id` Pulse acquisition wakeup coalescing (`pushinweight:pulse:wakeup:acq-job:v1:{job_id}`), reusing `_pulse_wakeup_redis()` and `PULSE_WAKEUP_COALESCE_ENABLED`.
  - `OriginalContentRun.outcome['selection_inputs']` and `OriginalContentCall.request_packet['input_reference']` with new versioned builder `"chatter-selection-v6"`, preserving byte-exact reconstruction of historical `v1`–`v5` calls.

## Render Topology & Resource Review

- **Zero new paid Render resources.** Reuses `pushinweight-headlines` (`standard`, `-Q trend-narratives --concurrency=1`) and existing `CELERY_BROKER_TRANSPORT_OPTIONS = {"visibility_timeout": 15 * 60, "queue_order_strategy": "priority"}`.
- **Live-operation continuity:** No pause, suspension, or rescheduling of `pushinweight-harvest`, `pushinweight-web`, `pushinweight-db-shadow`, `pushinweight-enrichment`, or `pushinweight-headlines`.
- **Follow-up note (out of scope until release authorized):** Suspended `pushinweight-graphics-a/b/review` in `render.yaml` still use `pip install -e '.[dev]'` and must remain suspended until this fix is deployed and Allen explicitly authorizes resuming them.

## Product Contract & Implementation Units

### U1 — Part 1: Graphics Stage Input Bounding & Terminal Deterministic Failure Handling
- **Files:** `monitor/editorial/graphics_contracts.py`, `monitor/editorial/graphics_generation.py`, `monitor/editorial/graphics_pipeline.py`
- **Behavior:**
  1. Add `compact=False` option to `build_task(...)` and `build_messages(...)` (default `False` preserves exact existing formatting and hashes for small packets).
  2. Add deterministic request-bounding helper in `graphics_generation.py` (used by `build_text_request` / `graphics_pipeline.py` for stages `C1`, `G0`, `G1`, `E1`) that measures exact template/wire size against `_MAX_TEMPLATE_BYTES` (`300_000`) with attachment placeholders substituted:
     - First tries unmodified `indent=2` output; if within `_MAX_TEMPLATE_BYTES`, returns unchanged.
     - Next switches to `compact=True` JSON (`separators=(',', ':')`) while preserving `\n\nSUPPLIED INPUTS:\n` so `graphics_publication._saved_c1` decodes identically.
     - Next binary-searches a uniform UTF-8 byte cap on `supporting_passage` across `fact_items`/`facts` (preserving `today's assignment` lead fact priority first, and NEVER dropping `fact_id`, `source_post_id`, `dossier_source_id`, `source_refs`, `snapshot_hash`, `speaker`, `source_role`, or `source_usage`, while setting `passage_truncated=True` on truncated facts; never mutating `run.snapshot`).
     - For `G0`/`G1`/`E1` (not parsed by `_saved_c1`), if still over limit, trims non-citation secondary fields while keeping `text_id`, `content_revision`, `publication`, `candidates`, and fact citations intact.
  3. Enforce non-empty citations and non-blank copy for `C1` in Python (`validate_copy_fact_ids` and `validate_stage_output`, without mutating prompt JSON files so existing prompt-hash lock tests remain 100% intact):
     - Reject `C1` responses where any candidate has empty combined `used_fact_ids` (`not (set(copy['used_fact_ids']) | set(candidate['used_fact_ids']))`) or blank `article`/`headline`.
     - New C1 calls returning empty citations fail inside `submit_once` (`state='failed'`, `provider_response_invalid`).
     - Already-saved `completed` C1 calls in prod (`5809`, `5997`, `5999`, `7686`, `7687`) hit `advance_step` validation -> `_invalid_saved(run, claim, 'C1', 'invalid_saved_response')` -> `pending_action` returns `None` -> `finalize_if_done` transitions cleanly to `suspended` (`attention_required`) with zero duplicate paid calls and zero redispatch.
  4. Guard deterministic pre-send / publication `ValueError`/`TypeError` across `advance_step` and `review_step`:
     - `C1` pre-send / `publish_primary` deterministic failure (excluding transient `CapacityHeld`, `BudgetHeld`, `stale featured publication`, `stale Chatter publication`) -> `_invalid_saved(...)` (terminal `attention`).
     - Non-blocking media/review stages (`G0`, `G1`, `E1`) deterministic pre-send failure -> `_skip_stage(run, claim, stage, 'deterministic_request_error')`, keeping published copy intact and allowing `finalize_if_done` to finish cleanly.

### U2 — Part 2: Queue Priority Isolation, Wakeup Coalescing, Obsolete Capture Expiry & DB Connection Recovery
- **Files:** `core/product_release_acquisition.py`, `monitor/tasks.py`, `monitor/editorial/dispatch.py`, `project/settings.py`, `project/celery.py`
- **Behavior:**
  1. **Pulse priority separation (`core/product_release_acquisition.py`):**
     - `drain_product_release_detections`: `priority=3` (`PULSE_DETECTION_DRAIN_PRIORITY`).
     - `recover_due_product_releases` and `acquire_product_release`: `priority=6` (`PULSE_BACKGROUND_PRIORITY`).
     - Fresh Chatter (`discover`, `select`, `gather`, `resume-discovery`) remains `priority=0` on `trend-narratives`, strictly preempting Pulse backlog on `BRPOP` while preserving >95% worker throughput for Pulse.
  2. **Per-job Pulse acquisition coalescing (`core/product_release_acquisition.py`, `monitor/tasks.py`):**
     - Add `PULSE_ACQUISITION_JOB_KEY_PREFIX = "pushinweight:pulse:wakeup:acq-job:v1:"` (TTL 300s) and `clear_acquisition_job_wakeup(job_id)` called at start of `acquire_product_release`.
     - In `_flush_dispatched_jobs`, acquire Redis NX key per `job.pk` when `PULSE_WAKEUP_COALESCE_ENABLED` is true (releasing on `apply_async` error, failing open if Redis is unavailable).
  3. **Obsolete capture expiry & fresh-first Chatter recovery (`monitor/editorial/dispatch.py`):**
     - Expire any un-observed `CAPTURE_SCOPE` (`slot + 15m <= now`) or `TRENDS_SCOPE` (`slot + 60m <= now`) run directly in DB (`phase='held'`, `error_code='official_observation_window_elapsed'`, `discovery_state='failed'`, `execution_state='failed'`, `terminal_at=now`) inside both `_enqueue_chatter_start` and a bounded pre-pass in `recover_chatter_starts`—never enqueueing dead captures to Celery.
     - In `recover_chatter_starts` (`ROLLING_LANE`), prioritize: (a) 1 ready unexpired ranking (`DECISION_SCOPE`), then (b) fresh unexpired captures (`CAPTURE_SCOPE`, newest-first), then (c) remaining pending continuations up to `limit`.
     - Add broker-side per-(stage, run) wakeup coalescing in `dispatch._send` when `PULSE_WAKEUP_COALESCE_ENABLED` is true (cleared at start of `chatter_stage` for non-delayed wakeups, failing open when Redis is unavailable).
  4. **DB connection recovery (`project/settings.py`, `project/celery.py`):**
     - Set `DATABASES["default"]["CONN_HEALTH_CHECKS"] = True` in `project/settings.py`.
     - Wire Celery `task_prerun` and `task_postrun` signals in `project/celery.py` to call `close_old_connections()`.

### U3 — Part 3: Chatter Selector Full-Request Sizing, Incumbent History References & Keep Constraints
- **Files:** `monitor/editorial/chatter_inputs.py`, `monitor/editorial/chatter_discovery.py`
- **Behavior:**
  1. **History reference validation (`chatter_discovery.py`):**
     - Update `validate_selection` so `history_requests` accepts supplied `candidate_ref` IDs **and** non-null supplied `incumbents` IDs (`allowed_history = set(by_ref) | {ref for ref in incumbents.values() if ref}`), while continuing to reject prose strings and unknown IDs with `ValueError("unknown read-only history reference")`.
     - Keep `keep` validation strict (`incumbent is not None`, `lead == incumbent`, no non-incumbent selected).
  2. **Versioned bounded selector builder `_SELECTION_V6` (`chatter_inputs.py`):**
     - Preserve `_SELECTION_V1`..`_SELECTION_V5` byte-for-byte for historical `reconstruct_selection_request(call)`.
     - New rolling (`DECISION_SCOPE` / `event_history`) runs use `_SELECTION_V6 = "chatter-selection-v6"`.
     - `_SELECTION_V6` system prompt (`_ROLLING_SELECTOR_SYSTEM_V6`) + dynamic per-request JSON schema (`_constrain_selection_schema`) explicitly constrain:
       - `history_requests.items.enum` to exact allowed candidate + non-null incumbent UUIDs (or `maxItems: 0` when `history_expansion_complete` is True / no allowed IDs).
       - `group_decisions.items` `incumbent_ref` enum to `[null, ...incumbents]`, `lead_ref` enum to `[null, ...allowed_history]`, and JSON Schema `allOf` `if/then` rules enforcing non-null `lead_ref`/`incumbent_ref` for `keep` and `null` `lead_ref` for `none`.
     - Deterministic wire-size bounder `_bound_selection_wire_request` runs inside `_render_selection_input(..., cfg=cfg)` for `_SELECTION_V6` and guarantees `len(request_fingerprint(request_payload(cfg.chatter.selector, built))[0]) <= cfg.max_packet_bytes + cfg.max_schema_bytes + 30000`:
       - Truncates `original_text`, `stored_quote`, AND `local_parent` (progressive binary search on UTF-8 byte cap from `1200` down to `120`, and down to `48` if needed) while setting `excerpt_truncated=True` on rendered excerpts and keeping `run.snapshot` and `full` completely unmodified.
       - If still over cap on huge 200-post/6-candidate windows (like prod `8199`, `8247`, `8423`), compacts empty/redundant rendered metadata fields (empty strings/lists on evidence, compact `source_identities`, summarized `measurements.posts` preserving aggregate counts) and bounds `event_history`—100% deterministically so `reconstruct_selection_request(call)` always matches `call.request_hash`.

### U4 — End-to-End Call-Chain Regression Net & Verification (M5, M18)
- **Test file:** `tests/test_chatter_publication_pipeline_repair_20261212.py` (plus updating any stale builder-name assertion in `tests/test_chatter_inputs.py` while adding explicit `v4`/`v5` backwards-reconstruction pins).
- **Required tests (must run against isolated branch-specific PostgreSQL 18 DB `pw_test_chatter_repair_20261212`):**
  - **Part 1 (Graphics):**
    1. Oversized C1 fixture (119 facts, ~255 KB handoff matching prod `5783`/`6942`/`7763`) -> `advance_step` succeeds under 300 KB, `_saved_c1` + `publish_primary` publish with intact source snapshot hashes, full `run.snapshot` untouched.
    2. Oversized G1 (`8186` shape) and oversized E1 (`5603`/`8187` shape with saved still) -> both build under 300 KB and complete cleanly.
    3. Empty `used_fact_ids` on BOTH a new C1 call (rejected in `submit_once` as `failed`) AND an already-saved completed C1 call (matching prod `5809`/`5997`/`5999`/`7686`/`7687`: `advance_step` marks terminal `attention`, `pending_action` returns `None`, `finalize_if_done` transitions to `suspended`, repeated `reconcile_due` scans dispatch `0` tasks and make `0` paid calls).
    4. Deterministic failure in non-blocking `G1` or `E1` preserves already-published copy (`status='approved'`, citations intact), skips the failing stage, and finalizes `complete` without looping.
  - **Part 2 (Queue, Recovery & DB):**
    5. Real Kombu Redis priority-key ordering test (`_q_for_pri` / `priority_steps` + captured kwargs from `_flush_dispatched_jobs`, `dispatch_due_recovery`, `dispatch_detection_drain`, and `dispatch_chatter_due_slot`) proving fresh Chatter (`priority=0`) strictly preempts Pulse detection (`priority=3`) and Pulse acquisition/recovery (`priority=6`), and both streams progress when simulated on a shared priority queue.
    6. End-to-end call-chain test for `_flush_dispatched_jobs` + `acquire_product_release` Redis coalescing: 10 separate transactions dispatching the same `CollectionJob` enqueue 1 Celery task until `acquire_product_release` clears the wakeup key.
    7. Obsolete `CAPTURE_SCOPE` runs (older than 15 min) are expired directly in DB by `recover_chatter_starts` / `_enqueue_chatter_start` with `official_observation_window_elapsed`, zero Celery enqueues, while fresh captures and ready rankings still enqueue immediately ahead of older retries.
    8. `DATABASES["default"]["CONN_HEALTH_CHECKS"] is True` and Celery `task_prerun`/`task_postrun` invoke `close_old_connections()`.
  - **Part 3 (Selector):**
    9. Reconstructed 3 over-limit selector cases (4 candidates/202 posts like `8199`, 3 candidates/126 posts + large gathering like `8247`, 6 candidates/203 posts + `event_history` like `8423`) -> `_selection_request` + `json_call` stay strictly `<= 390_000` bytes, preserve all candidates and full `run.snapshot`, and `reconstruct_selection_request(call)` matches exact sent bytes.
    10. Selector call-chain tests: (a) incumbent UUID in `history_requests` passes `validate_selection` and expands `EditorialStory` history cleanly on `selector:1` (with `selector:1` schema capping `history_requests` to `maxItems: 0`); (b) prose in `history_requests` is rejected; (c) `keep` with `lead_ref=None` is rejected while `keep` with `lead_ref == incumbent_ref` passes; (d) valid no-story (`none`) and successful selection (`7851` shape) succeed end-to-end through `select_chatter` -> `write_chatter` -> `advance_package`.
    11. Historical `v1`..`v5` `reconstruct_selection_request` backwards compatibility preserved.

## Definition of Done

- All 3 parts implemented cleanly in `.worktrees/fix/chatter-publication-pipeline-repair-20261212` with zero schema/migration changes (`python manage.py makemigrations --check --dry-run` passes; `python manage.py check` passes).
- Branch-specific PostgreSQL 18 DB (`pw_test_chatter_repair_20261212`) created from branch migrations and verified green across:
  - New regression net `tests/test_chatter_publication_pipeline_repair_20261212.py` (all unit + end-to-end call-chain tests green)
  - Existing Graphics suites (`tests/test_graphics_*.py`, `tests/test_chatter_graphics_*.py`)
  - Existing Chatter suites (`tests/test_chatter_inputs.py`, `tests/test_chatter_discovery.py`, `tests/test_chatter_chain.py`, `tests/test_chatter_dispatch.py`, `tests/test_chatter_window_dispatch.py`, `tests/test_chatter_windows.py`, `tests/test_chatter_trends.py`, `tests/test_chatter_recovery.py`, `tests/test_chatter_review_recovery.py`, `tests/test_editorial_prompt_lock.py`)
  - Existing Pulse acquisition / stabilization suites (`tests/test_product_release_acquisition.py`, `tests/test_pulse_detection_stabilization.py`, `tests/test_pulse_pipeline_flood_dedup_dates_20261212.py`)
  - Ollija tests (`pytest tests/ollija`) and `ollija annotate-plan <plan-path> --check`
- Temporary branch-specific DB dropped after verification.
- `ollija annotate-plan <plan-path> --check` passes; feature branch `fix/chatter-publication-pipeline-repair-20261212` is committed and pushed to `origin`; exact candidate SHA deploys and verifies live on `pushinweight-staging-web` and `pushinweight-staging-headlines` via `staging_transport: commit` without moving `origin/staging`; staging services/DB/broker are re-suspended and shared coordination locks released afterward; canonical linked worktree is retained (staging-only delivery). Production and suspended production Graphics workers remain untouched.

## Delivery Exceptions

- `2026-12-12 21:43 JST` — Initial local implementation completed under `delivery_target: on-request` with zero schema/migration changes and `$0` new Render compute.
- `2026-12-12 22:08 JST` — Owner selected option 1 to staging (`"1. to staging"`): authorized committing and pushing `fix/chatter-publication-pipeline-repair-20261212`, resuming staging resources (`pushinweight-staging-db`, `pushinweight-staging-headlines-broker`, `pushinweight-staging-web`, `pushinweight-staging-headlines`), deploying and verifying the exact candidate SHA via `staging_transport: commit` (`delivery_route_selected_by_user: true`) without moving `origin/staging` (`2e0dbb09`), and re-suspending staging resources afterward. Production deployment and resuming suspended production Graphics workers remain out of scope until separately authorized.
- `2026-12-12 22:08 JST` — Pre-existing unrelated `origin/main` failure in `tests/ollija/test_staging_access.py::test_staging_owner_middleware_rejects_unauthenticated_and_nonallowlisted_requests` (`SimpleNamespace` passed to `is_verified_allowed_owner` introduced in `ba8816fc`, untouched by this change) is documented; all other `tests/ollija` checks must pass cleanly.

<!-- BEGIN OLLIJA DELIVERY GUIDE -->
## Ollija Delivery Guide

Generated by `ollija annotate-plan`; do not edit between the markers. Delivery policy lives in `AGENTS.md` under "Plans and delivery". Project facts (host, repository, branches, environments, URLs and blueprints) live in `.ollija/project.yaml`. Record owner exceptions under Delivery Exceptions below.

- Plan: `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/chatter-publication-pipeline-repair-20261212/docs/plans/2026-12-12-124247-fix-chatter-publication-pipeline-repair-20261212-plan.md`
- Branch: `fix/chatter-publication-pipeline-repair-20261212`
- Change: `fix-chatter-publication-pipeline-repair-2026-12-12-124247`
- Active worktree: `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/chatter-publication-pipeline-repair-20261212`
- Workflow: `plan`
- Delivery target: `staging`
- Route: `staged`
- Owner selection recorded: `true`

### Placement

This worktree is inside the Ollija release worktree area. Reuse it for the whole change. Do not create a second worktree or plan for this branch.

### Delivery steps

1. Complete implementation and the plan's verification contract.
2. Run the configured focused checks:
   - `pytest tests/ollija`
3. The parent workflow commits only this plan's changes, pushes the feature branch, and records the candidate SHA.
4. Inspect staging service/database occupancy. Do not interrupt another release.
5. Use the project's deployment interface to deploy the exact candidate commit to staging without moving its branch. Account for automatic deployment races.
6. Verify the staging service reports that candidate SHA.
7. Run the applicable, unwaived staging checks. Diagnose a failure before retrying.

Occupied staging: if a staged route finds `staging` in use by an unrelated release while production is authorized, follow the occupied-staging default in `AGENTS.md`.
<!-- END OLLIJA DELIVERY GUIDE -->
