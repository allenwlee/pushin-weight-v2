---
title: fix/enrichment-throughput-backlog-20261209 plan
artifact_contract: ce-unified-plan/v1
artifact_readiness: implementation-ready
product_contract_source: ollija-annotate-plan
execution: code
ollija:
  change_id: fix-enrichment-throughput-backlog-20261209-2026-12-09-134508
  branch: fix/enrichment-throughput-backlog-20261209
  workflow: plan
  delivery_target: production
  delivery_selected_by_user: true
  delivery_route: staged
  delivery_route_selected_by_user: true
  staging_transport: commit
---

# Fix Enrichment Backlog and Worker Throughput

## Plain-English Summary

- **Goal & why it matters:** Unclog the production post-enrichment pipeline across Stage 1 classification (`post_enrichment_states`), `model_release_extraction` (`targeted_extraction_states`), and Pulse detection drain (`product_release_detection_states`) so the existing workers keep up with live arrivals (~1,200 posts/hr, ~220 release extractions/hr) and drain existing backlogs without extra Render spend. Live diagnosis on `2026-12-09 22:06 JST` proved DeepInfra is fast (~23s for 100 Stage 1 posts); the lag is caused by 2.5–4.0 min full-table claim scans per batch, 15–89 min synchronous `integrate_acquisition_run()` freezes that discard paid Stage 1 batches, a serial 20-call targeted-extraction cap trapped behind a 14-day FIFO queue, and a 120s-timeout Celery loop starving Pulse detection down to ~30–50 posts/hr.
- **Scope:** Implement the 4-part Core Fix Package in code and `config.yaml` with **zero Django migrations**, **zero Render service/plan changes**, and **zero changes** to `core/product_aliases.py` (preserving parallel `feat/product-aliases-20261209` work). Radar items outside these 4 parts (Smart-Matcher `immutable job targets changed`, missing `event_dossier_claims` / `products` indexes, `13.1k` HF `release_acquisition` backlog, failing unrelated crons, and future Postgres RAM tiering) remain explicitly out of scope.
- **Approach:**
  1. Decompose `claim_enrichment_states()` into separate index-backed lane queries without joining the 2.44 GB `posts` table across the queue, hydrating `Post` only for the ≤100 claimed IDs, and splitting due `model_release_extraction` retries 50/50 newest + oldest via `idx_target_extract_due`.
  2. Defer `integrate_acquisition_run()` out of `queue_after_commit()` and nested `_integrate_acquisition_run()` calls onto background recovery, and publish/finish all Stage 1 classifications *before* running targeted extractions (fresh posts before old retries).
  3. Raise continuous worker targeted extraction capacity (`targeted_extraction_max_calls_per_batch: 60`, `targeted_extraction_concurrency: 6`) using a pure-HTTP thread pool sharing `DispatchGuard` while keeping all Django ORM writes on the main thread and preserving `max_calls_per_cycle: 20` for inline/staging harvest profiles.
  4. Give `recover_due_product_releases` an 85s wall-clock budget across all steps so it stops hitting `TimeLimitExceeded(120)` / `SIGKILL`, add a lightweight DB-only `drain_product_release_detections` task on the existing `trend-narratives` queue, hoist repeated per-post `config.yaml` parsing out of `drain_posts()`, and emit a periodic 3-queue depth heartbeat (`stage1_pending`, `mre_pending`, `pulse_detection_pending`) from `run_enrichment_worker` via `logger.info` every 600s.
- **Completion checks:** New real-PostgreSQL `EXPLAIN` and end-to-end call-chain regression tests (M18) covering all 4 fixes, full relevant pytest suites green against an isolated local PostgreSQL 18 branch database, `pytest tests/ollija` green, `python manage.py makemigrations --check --dry-run` reporting zero schema drift, and exact-commit deployment + verification on staging.
- **Key risks & decisions:** Keep `targeted_extraction.max_calls_per_cycle: 20` unchanged for inline `run_cycle` / `RARE_EXTRA` staging acceptance while adding worker-lane batch cap/concurrency on `EnrichmentConfig`; preserve 100% of `enqueue_posts` / `product_release_intake` outbox durability and `waiting_tail` batch coalescing semantics; deliver to staging via exact-commit transport (`staging_transport: commit`) because `origin/staging` is occupied by `2e0dbb09` (`feat/repeatable-30d-staging-refresh`).

# Goal

Eliminate the four verified production enrichment and Pulse detection throughput bottlenecks on `pushinweight-enrichment` and `pushinweight-headlines` without adding migrations, pausing live production services, or upgrading Render plans.

## Product Contract

### Live Baseline Evidence (`2026-12-09 22:06 JST`, `pushinweight-db-shadow` `dpg-d9koekqjobas73fvjqng-a`, deployed `cbdc9738`)
- **Stage 1 (`post_enrichment_states`):** ~1,125–1,200 arrivals/hr vs ~523–870 completions/hr; `28,713` pending. `claim_enrichment_states()` runs `Merge Join` over `1.24M` PES × `1.29M` `posts` (2.44 GB), `EXPLAIN` cost `7,275,517`, taking **161–221 seconds** before the first LLM call every batch.
- **Synchronous acquisition integration freezes:** `targeted_extraction_attempts` recorded `5,363,664 ms` (**89.4 min**, post `2130408286906437790` → 0 completions in `22:00 UTC`) and `947,393 ms` (**15.8 min**, post `2125824740619178230` → expired 11-min leases and discarded 95/100 paid Stage 1 classifications) due to `queue_after_commit` → `integrate_acquisition_run()` recursing over high-fanout HF jobs (up to 1,122 linked claims) and `monitor/cycle.py:5110` running stale retries before publishing fresh Stage 1 classifications.
- **`model_release_extraction` (`targeted_extraction_states`):** ~200–250 arrivals/hr vs ~81–140 completions/hr; `34,484` pending back to `2026-11-26` behind `max_calls_per_cycle: 20` serial execution and FIFO carryover.
- **Pulse detection drain (`product_release_detection_states`):** `381,176` undrained (`35,601` with `mre = succeeded`, `299,074` with no `mre` row), draining only **29–50/hr** because `recover_due_product_releases` hits `TimeLimitExceeded(120)` → `SIGKILL` before self-re-dispatching and holds global advisory lock `0x50554C53454944` while `pushinweight-enrichment` logs `"status": "busy"`.

### Scope Boundaries
- **TOUCH:**
  - `monitor/enrichment_queue.py` — decompose `claim_enrichment_states()` into index-backed lane queries (no 3-way `OR`, no `exclude(first_due)`, no queue-wide `.select_related("post")`), hydrate `Post` via `in_bulk()` only for claimed IDs, split `exhausted` check, short-circuit translation queries when zero requested translations are pending, and split due `model_release_extraction` candidates 50/50 newest + oldest via `TargetedExtractionState`.
  - `core/product_release_acquisition.py` — add `defer_integration=False` on `queue_hf_name_search` / `queue_github_repository` (passed `True` by `queue_after_commit`), defer nested `integrate_acquisition_run()` calls when already inside `transaction.atomic()` + `identity_application_active()`, allow `_dispatch_if_enabled()` to wake pending `release_integration` runs, and add optional `max_seconds=None` budget to `drain_due_hf_acquisitions()`.
  - `monitor/cycle.py` & `core/targeted_extraction.py` — publish and finalize Stage 1 classifications *before* targeted extraction (fresh posts before `release_retry_tweets`), parallelize targeted extraction HTTP calls via a pure-HTTP `ThreadPoolExecutor` (keeping all Django ORM reads/writes on the main thread) bounded by `EnrichmentConfig.targeted_extraction_concurrency` and `targeted_extraction_max_calls_per_batch` in continuous `fair_queue=True` mode while preserving `max_calls_per_cycle` caps for inline/test callers, and dispatch fast detection drain when due.
  - `x_monitor/config.py` & `config.yaml` — add `targeted_extraction_max_calls_per_batch: 60` and `targeted_extraction_concurrency: 6` on `EnrichmentConfig` (preserving `targeted_extraction.max_calls_per_cycle: 20` and `RARE_EXTRA` validation).
  - `monitor/tasks.py`, `project/settings.py`, `monitor/management/commands/run_enrichment_worker.py` & `core/product_release_detection_queue.py` — enforce an 85s wall-clock deadline across acquisition/reconciliation steps of `recover_due_product_releases` so it finishes cleanly before `soft_time_limit=110` and reliably reaches self-dispatch, add DB-only `monitor.tasks.drain_product_release_detections` on the existing `trend-narratives` queue (re-dispatched when `due_remaining` and progress is made), hoist repeated `load_config` / `two_role_revisions` lookups out of the `drain_posts()` loop, and emit a throttled (every 600s) 3-queue depth heartbeat (`stage1_pending`, `mre_pending`, `pulse_detection_pending`) via `logger.info` from `run_enrichment_worker`.
  - Tests: new focused unit + real-PostgreSQL `EXPLAIN` + end-to-end call-chain regression tests in `tests/test_enrichment_throughput_fixes.py`, plus updates to existing tests only if a contract intentionally changes.
- **PRESERVE:**
  - Zero Django migrations; zero changes to `core/models.py` or `core/product_aliases.py`.
  - Existing harvest 7-call shape, search/metrics policy, LLM model routes (`deepseek-ai/DeepSeek-V4-Flash-0731` / `google/gemma-4-31B-it-turbo`), `config.yaml` SSOT, `CycleRunner` shared core (M7), and live production services (M17).
  - `enqueue_posts` / `product_release_intake` outbox durability and `waiting_tail` batch coalescing semantics.
- **NON-GOALS (kept on radar for later):**
  - `Smart-Matcher` `ValueError: immutable job targets changed` in `core/smart_matcher.py:1003`.
  - New DB indexes on `event_dossier_claims` / `products` / `post_enrichment_states` (defer until after `feat/product-aliases-20261209` lands).
  - `13,151` ready `release_acquisition` jobs backlog tuning, `pushinweight-finance-trend-summary` / `pushinweight-jobs` cron fixes, and Postgres RAM tier upgrade.

### Schema Review (M19)
- Tables added: `0`. Tables retired: `0`. Columns added/modified: `0`. JSON columns added: `0`. Migrations added: `0`.
- Uses existing indexes (`idx_pes_classify_due`, `idx_pes_translation_due`, `post_enrichment_states_pkey`, `idx_target_extract_due`, `idx_release_detection_due`, `posts_pkey`).

### Concurrency & Resource Guards (M8)
- **LLM concurrency:** `targeted_extraction_concurrency: 6` (bounded `1..20` in `EnrichmentConfig`), pure-HTTP `ThreadPoolExecutor` sharing `_BoundedClassifierClient` (`threading.Lock`) and `DispatchGuard` (`threading.Lock`, `max_calls_per_batch: 600`, `claim_safe_envelope_seconds`). Worker threads never open Django DB connections.
- **Targeted extraction batch cap:** `targeted_extraction_max_calls_per_batch: 60` (bounded `1..200`) for `fair_queue=True` continuous batches when `max_calls_per_cycle > 0`; inline `run_cycle` and explicit zero/low test caps remain honored.
- **Celery task budgets:** `recover_due_product_releases` enforces an 85s total wall-clock budget (25s headroom before `soft_time_limit=110` / `time_limit=120`); `drain_product_release_detections` runs `process_saved_findings(limit=50, max_seconds=25)` with `soft_time_limit=50, time_limit=60` on the existing `trend-narratives` queue under existing global advisory lock `0x50554C53454944`.
- **Live continuity (M17):** No production service pause/suspension; staging verification uses staging resources only.

### Definition of Done (M5 / M18)
- `python manage.py makemigrations --check --dry-run` reports zero drift.
- New regression suite (`tests/test_enrichment_throughput_fixes.py`) has **≥4 end-to-end call-chain tests + ≥4 function/PostgreSQL `EXPLAIN` tests**, all green against isolated local PostgreSQL 18 DB `pw_test_enrichment_throughput_20261209`:
  1. PostgreSQL `EXPLAIN` verifies `claim_enrichment_states` carryover/other-lane queries use `idx_pes_classify_due` / `idx_target_extract_due` with no full `posts` Merge Join, and parity tests verify 80/20 fresh/carryover, newest/oldest fresh, 80/20 first-attempt/other, translation reservation, and 50/50 newest+oldest MRE retry fairness.
  2. Call-chain test verifies `CycleRunner._run_post_fetch` with a post citing an already-completed HF repo does **not** synchronously call `integrate_acquisition_run`, marks `release_integration` `pending`, and dispatches background recovery; nested `integrate_acquisition_run` inside an active integration defers without `TransactionManagementError`.
  3. Call-chain test verifies `CycleRunner._run_post_fetch` publishes and marks Stage 1 `succeeded` *before* running targeted extraction (even when targeted extraction stalls or raises), runs fresh posts before old `release_retry_tweets`, and dispatches multiple targeted extraction calls concurrently via `ThreadPoolExecutor` respecting `targeted_extraction_max_calls_per_batch` and `DispatchGuard`.
  4. Call-chain test verifies `recover_due_product_releases` stops cleanly when its wall-clock deadline expires without running unbounded HF work and still re-dispatches when progress was made, and `drain_product_release_detections` drains saved findings cleanly.
- Existing test suites pass on local PostgreSQL 18 (`tests/test_post_enrichment_queue.py`, `tests/test_enrichment_worker.py`, `tests/test_feed_batch_wait.py`, `tests/test_targeted_extraction.py`, `tests/test_product_release_detection_queue.py`, `tests/test_product_release_acquisition.py`, `tests/test_release_acquisition_product_reuse.py`, `tests/test_hf_release_metric_handoff.py`, `tests/test_pulse_identity_control.py`, `tests/test_staging_harvest_acceptance.py`, `tests/test_classified_product_releases.py`, `tests/test_ollija`).
- Exact candidate commit pushed to feature branch, deployed to staging (`staging_transport: commit` without moving occupied `origin/staging`), and verified live on staging with deployed SHA confirmed.

## Delivery Exceptions

- **2026-12-09 22:44 JST:** Owner authorized `deploy to staging` for all 4 parts of the Core Fix Package (`delivery_target: staging`, `delivery_selected_by_user: true`). Because `origin/staging` (`2e0dbb09`, `feat/repeatable-30d-staging-refresh`) is not an ancestor of `origin/main` (`0a88b675`), staging uses exact-commit transport (`staging_transport: commit`) without force-pushing or moving `origin/staging`. Staging services are currently suspended; coordinate via the shared Pulse workstreams index (`/Users/fuchitalee/development/pushin-weight-v2/docs/brainstorms/2026-12-09-230700-pulse-workstreams-index.md`), claim the staging lock before resuming, verify exact-commit staging deployment, and re-suspend staging + release the lock when done.
- **2026-12-09 23:12 JST:** Owner added the 3-queue depth heartbeat (`stage1_pending`, `mre_pending`, `pulse_detection_pending`) to this plan and synced P3 with the shared Pulse coordination index (P1 Phase 1 `0a88b675` live on `origin/main`, `0254` reserved for P1 Phase 2; P3 adds zero migrations and rebases cleanly onto `0a88b675`).
- **2026-12-10 09:47 JST:** Owner authorized promotion to production (`"promote"`, `delivery_target: production`, `delivery_selected_by_user: true`). Reusing exact staging verification of `27f70455` (`2026-12-09 23:56 JST`: `pushinweight-staging-web` `HTTP 200`, `pushinweight-staging-headlines` `drain_product_release_detections` registered, `pushinweight-staging-enrichment` live heartbeat, `EXPLAIN ANALYZE` `0.125 ms` carryover / `24.2 ms` MRE); this metadata update changes zero code, config, schema, or test files.

<!-- BEGIN OLLIJA DELIVERY GUIDE -->
## Ollija Delivery Guide

Generated by `ollija annotate-plan`; do not edit between the markers. Delivery policy lives in `AGENTS.md` under "Plans and delivery". Project facts (host, repository, branches, environments, URLs and blueprints) live in `.ollija/project.yaml`. Record owner exceptions under Delivery Exceptions below.

- Plan: `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/enrichment-throughput-backlog-20261209/docs/plans/2026-12-09-134508-fix-enrichment-throughput-backlog-20261209-plan.md`
- Branch: `fix/enrichment-throughput-backlog-20261209`
- Change: `fix-enrichment-throughput-backlog-20261209-2026-12-09-134508`
- Active worktree: `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/enrichment-throughput-backlog-20261209`
- Workflow: `plan`
- Delivery target: `production`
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
8. Only after staging passes, fetch the remote production lane: `git fetch origin refs/heads/main`.
9. Require the same unchanged candidate SHA to be a fast-forward of that fetched remote ref, then push the exact candidate SHA to `refs/heads/main` with the server-enforced fast-forward command `git push origin <candidate-sha>:refs/heads/main`.
10. Verify the remote production ref resolves to the candidate SHA and the deployment for `pushinweight-web` reports that same SHA before reporting completion.
11. After step 10 succeeds, perform worktree cleanup as the final filesystem action:
    - From `/Users/fuchitalee/development/pushin-weight-v2`, require `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/enrichment-throughput-backlog-20261209` to remain registered, clean, unlocked, and at the verified candidate SHA. If any guard fails, retain it and report the reason.
    - Run `git -C /Users/fuchitalee/development/pushin-weight-v2 worktree remove /Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/enrichment-throughput-backlog-20261209` without `--force`.
    - Preserve the local and remote feature branches. Continue final reporting from the authoritative repository root.

Occupied staging: if a staged route finds `staging` in use by an unrelated release while production is authorized, follow the occupied-staging default in `AGENTS.md`.
<!-- END OLLIJA DELIVERY GUIDE -->
