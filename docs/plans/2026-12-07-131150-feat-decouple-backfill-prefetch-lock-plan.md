---
title: Decouple Backfill Archive Prefetch From Live Harvest Writer Lock - Plan
type: feat
date: 2026-12-07
artifact_contract: ce-unified-plan/v1
product_contract_source: ce-plan-bootstrap
execution: code
ollija:
  change_id: feat-decouple-backfill-prefetch-lock-2026-12-07-131150
  branch: feat/decouple-backfill-prefetch-lock
  workflow: lfg
  delivery_target: production
  delivery_selected_by_user: true
  delivery_route: direct
  delivery_route_selected_by_user: true
---

# Decouple Backfill Archive Prefetch From Live Harvest Writer Lock - Plan

## Plain-English Summary

Production X backfills currently crawl (~0.5–0.7 routes per hour) because the 15-minute scheduled live harvester holds the shared database write lock (`harvest_writer_lock`) for 13–15 minutes per tick, and the backfiller refuses to even download pages from TwitterAPI.io while live holds that lock. When a ~50-second gap opens between live runs, 15-second polling eats part of the gap and a single `503 Service Unavailable` crashes the whole attempt, sleeps 60–90 seconds, and wastes the entire 15-minute slot.

This plan separates "downloading and archiving raw search pages" from "saving posts into canonical tables" inside the existing archive prefetch path, without touching the live scheduled harvester or adding database migrations. While live holds `harvest_writer_lock`, the backfiller continuously downloads historical pages using its on-demand API key, chains cursors across pages up to strict page and byte buffer caps, isolates single-route `503` retries instead of crashing the attempt, and records lock/wait timing. The moment live releases `harvest_writer_lock`, the backfiller drains its archived pages into `Post` / `Account` / `PostBrand` one page at a time (refreshing scope state per page) and yields immediately if the next live tick arrives. Completion requires strict end-to-end PostgreSQL call-chain regression nets proving live priority, multi-page crash recovery, buffer caps, 5xx isolation, and higher overlapping throughput, followed by owner-authorized direct-to-production delivery verification (skipping occupied shared staging).

---

## Goal Capsule

- **Objective** — Enable historical X post backfills running against the shared database to complete routes multiple times faster while scheduled 15-minute live harvesting runs uninterrupted and without losing live-cycle throughput, cursor safety, or paid-request accounting.
- **Means** — Decouple archive prefetch HTTP capture and multi-page cursor chaining from `harvest_writer_lock`, keeping `harvest_writer_lock` strictly on per-page canonical `Post` replay, with bounded backlog caps, per-scope 5xx cooldowns, circuit-open waiting, and fast campaign polling (KTD1–KTD5).
- **Authority** — Initially authorized for staging delivery; on 2026-12-08 11:08 JST, after observing shared staging occupied by an unrelated release/preview, the owner explicitly selected direct-to-production delivery (`delivery_target: production`, `delivery_route: direct`, skipping staging) for Option 2 with strict regression nets. Scheduled production harvesting remains active and untouched (release invariant).
- **Stop conditions** — Never pause, suspend, or interrupt live scheduled harvesting (`pushinweight-harvest` / `crn-d9gv94o4n6ts739tqaug`), never reactivate suspended legacy worker/beat services, never force-push `main`, never mutate occupied shared staging (`origin/staging` or `pushinweight-staging-web`), and do not launch or resume the Dec 5–6 production backfill job without explicit follow-up authorization. Stop if any existing live-writer priority, fail-closed unknown-send, or cursor-ancestry invariant fails.
- **Execution profile** — Standard-to-Deep code change with strict end-to-end PostgreSQL call-chain regression nets (`M18`), zero schema migrations (`M19`), and Ollija-managed direct production delivery verification.

---

## Product Contract

### Summary

Decouple historical X archive prefetching from `harvest_writer_lock` so paid search pages are fetched, chained across cursors, and durably archived while live harvesting runs, then applied into canonical `Post` tables in short per-page writer-lock transactions whenever the live writer is free. Add bounded per-scope `5xx` and circuit-cooldown recovery, explicit lock/wait accounting, and faster live-writer gap polling while keeping scheduled harvesting completely unchanged.

### Problem Frame

During the December 5–6 production X recovery (`dec05-06-20261207-bc-retry/1`), scheduled 15-minute live harvest cycles (`crn-d9gv94o4n6ts739tqaug`) held `harvest_writer_lock` for 12.8–15.1 minutes per tick, leaving only 45–55 seconds unlocked every 15 minutes. Because `execute_job()` and `Prefetcher.pages()` both require `harvest_writer_lock` before admitting HTTP requests—and because `Prefetcher` permits only one unconsumed page per route and aborts the entire attempt on a single continuation `503` or provider circuit cooldown—backfill spent 97% of sampled ticks waiting for the live writer and completed only 6 of 15 routes in Window 1 across 9+ hours (~14–18 days projected for all 15 windows, missing the Dec 10 recovery deadline).

### Key Decisions

- **Decouple prod archive prefetch rather than requiring a second backfill database** (session-settled: user-directed — chosen over Option 1 `xbackfiller-db` + `transfer_backfill`: permanently eliminates live/backfill writer-lock contention directly on the shared database). Governs R1, R2, R3, R4.
- **Keep live scheduled harvesting untouched and uninterrupted** — Live `run_cycle.py` / `CycleRunner` scheduled behavior is preserved unchanged per the live-operation continuity release invariant. Governs R1, R5, R9.
- **Preserve strict fail-closed handling for unknown sends and global safety errors** — Only confirmed `5xx` responses (`transport_outcome == "received"`) and circuit cooldowns recover automatically; timeouts, unknown transport outcomes, and `401/402/403/429` keep existing fail-closed / safety-stop rules. Governs R6, R7.

### Requirements

**Decoupled capture and multi-page buffering**

- R1. Archive prefetch (`use_prefetch` without `direct_staging`) must fetch and durably archive historical search pages while `harvest_writer_lock` is held by live harvesting, writing zero canonical `Post`, `Account`, `PostBrand`, `PostBrandMention`, `HarvestBacklogWindow`, or `CallState` rows until the writer lock is acquired.
- R2. Archive prefetch must chain provider-tagged `next_cursor` values across multiple unconsumed archived pages per route using existing `CollectionRequest` and `CollectionEvidenceArchive` storage, preserving exact query, provider, and cursor ancestry on every page and replaying queued pages in exact cursor order without paid refetch after yield or crash.
- R3. Multi-page cursor chaining must stop fetching a route immediately after any archived page that is drained (`has_more=False`), clipped, invalid continuation, nonprogressing/looping cursor, unparseable JSON/malformed page, or out-of-window / invalid-time tweet timestamp so no paid requests are spent past a page `CycleRunner` will terminate or block on.
- R4. Archive prefetch must enforce explicit job-wide backlog bounds (`max_buffered_pages` and `max_buffered_bytes`, keeping at least 1 MiB of buffer byte headroom per admitted in-flight request so normal pages never abort mid-stream) plus existing job byte, item, and API request budgets, and must return `{"job_id": ..., "state": "waiting_for_live_writer"}` before creating a new `CollectionRun` attempt when live holds `harvest_writer_lock` and no scope can safely prefetch more work.

**Live writer priority and short apply transactions**

- R5. Canonical persistence (`CycleRunner` replaying archived pages into `Post` and advancing `CollectionScopeRun.cursor`) must acquire `harvest_writer_lock` strictly for one page at a time (restoring process-global `settings.X_MONITOR_CYCLE_*` before lock release), check `backfill_yield_requested()` before exiting the lock block, release immediately after that page, and yield immediately to a queued live tick without dropping or refetching remaining archived pages.

**Provider 5xx isolation and circuit cooldowns**

- R6. Confirmed server `5xx` responses (`http_status` in `{500, 502, 503, 504}` with `transport_outcome == "received"`) on a continuation or initial page must archive and account the paid receipt and record the failure on the active provider circuit; when `request.cursor_before is None` and another provider remains eligible in `router.provider_order`, preserve immediate first-page multi-provider fallback (`retry_after_at = received_at`); otherwise place only that scope in a `5–10s` jittered cooldown (capped at 5 consecutive confirmed `5xx` failures on the same cursor before failing loudly) and allow unaffected routes to continue while the provider circuit remains closed.
- R7. When the provider circuit is open/cooling down on either initial (`cursor=None`) or continuation (`cursor!=None`) pages—including single-key deployments with an empty `router.provider_circuits` via a threshold-2 consecutive-5xx breaker—`Prefetcher` must return cleanly with `state="waiting_for_provider"` and `retry_at` when no replayable buffered pages are waiting (or `state="waiting_for_live_writer"` with `retry_at=None` if buffered pages are waiting to replay while live holds the writer lock so `job.next_retry_at` never blocks zero-HTTP replay across the live gap); `401/402/403/429` without an eligible first-page fallback must still raise `BackfillProviderSafetyError`, and unknown/timed-out physical sends must still fail closed for reconciliation.

**Observability, campaign polling, and compatibility**

- R8. `execute_job` must report structured lock hold/wait and capture/apply timing (`lock_timing` and `prefetch` metrics including writer lock acquisitions, contentions, hold seconds, apply seconds, HTTP seconds, peak buffered pages, and confirmed 5xx count) without adding database tables or columns.
- R9. `scripts/backfill_campaign.py` must poll live-writer waits at 2 seconds in prefetch mode (`collection_options is not None`) while retaining 15 seconds for serial mode (`collection_options is None`), emit `COLLECTION` metrics and run `blocked` / `maximum_api_requests` guards whenever a `waiting_for_live_writer` report executed a run (`"run_id" in report`), and count archived captures and actually applied replays (plus `waiting_for_provider` with `job.next_retry_at`) as active progress so replay-only turns never trigger false `collection_no_progress_15_minutes` failures.
- R10. Serial mode (`use_prefetch=False`), direct staging mode (`direct_staging=True`), and `run_cycle --scheduled` must preserve their existing contracts and passing regression coverage.

### Success Criteria

- Under an overlapping local PostgreSQL workload with a simulated live writer holding `harvest_writer_lock` for ~80% of each interval, decoupled archive prefetch completes substantially more backfill pages/routes per elapsed window than the coupled serial baseline while live cycles acquire the lock without timeout, advance cursors, and insert posts normally.
- Strict end-to-end call-chain regression nets cover all R1–R10 invariants on real PostgreSQL with real localhost HTTP and real `harvest_writer_lock` sessions.

### Scope Boundaries

- **Touch:** `monitor/backfill_prefetch.py`, `monitor/backfill_collection.py`, `monitor/backfill_resources.py`, `scripts/backfill_campaign.py`, and regression tests under `tests/`.
- **Preserve:** `monitor/cycle.py` scheduled cycle behavior, `monitor/management/commands/run_cycle.py`, `monitor/run_lock.py` lock semantics, `monitor/backfill_staging.py` direct-staging behavior, `core/models.py` (no schema changes or migrations), `config.yaml`, TwitterAPI on-demand vs scheduled credential separation, and all live production services/jobs.
- **Deferred to follow-up work:** Narrowing `harvest_writer_lock` inside live `run_cycle.py` (e.g., releasing the lock during HuggingFace/metrics/post-fetch phases), diagnosing live scheduled runtime drift (10.4m → 13.7m), refreshing `--runtime-attestation` for any existing `--month-recipe` campaigns after deploy, and launching/resuming the Dec 5–6 production recovery backfill job after exact-SHA production deploy verification.

### Acceptance Examples

- AE1. Covers R1, R2, R5. **Given** live holds `harvest_writer_lock` on a separate Postgres session and 3 routes each have 3 paginated pages, **When** `execute_job` runs with archive prefetch options, **Then** all 9 pages are fetched and archived into `CollectionRequest` / `CollectionEvidenceArchive` while `Post.objects.count() == 0`, returning `state="waiting_for_live_writer"` with `lock_timing` populated; when live releases the lock, the next call replays all 9 pages into `Post` in exact cursor order with `usage["api_requests"] == 0` and 9 matching `CollectionScopeRequestUse` links.
- AE2. Covers R5. **Given** 10 archived pages are queued and backfill begins replaying them under `harvest_writer_lock`, **When** a scheduled `run_cycle --scheduled` tick joins the PostgreSQL lock queue mid-replay, **Then** backfill finishes at most the active page, observes `backfill_yield_requested()` before releasing `harvest_writer_lock`, live acquires the lock and completes its tick without timeout, and backfill later replays the remaining archived pages with zero paid refetches.
- AE3. Covers R6, R7. **Given** route `B3` (at non-null cursor) returns HTTP `503` while routes `B1` and `B2` return HTTP `200`, **When** `execute_job` runs with circuit threshold 2, **Then** `B3`'s `503` receipt is archived and accounted, `B3` enters short cooldown, `B1` and `B2` complete without aborting the attempt; if `503` repeats to trip the circuit and no replayable pages remain, `execute_job` exits cleanly with `state="waiting_for_provider"` and `retry_at` set rather than raising `RuntimeError` or `BackfillBudgetExhausted`.
- AE4. Covers R4. **Given** live holds `harvest_writer_lock` and the unconsumed archived page backlog has reached `max_buffered_pages` (or all remaining scopes are prefetch-terminal / in cooldown), **When** `execute_job` is polled repeatedly, **Then** it returns `{"job_id": ..., "state": "waiting_for_live_writer"}` immediately without creating new `CollectionRun`, `CollectionAttempt`, or `CollectionScopeRun` rows.

---

## Planning Contract

### Key Technical Decisions

- KTD1. **Zero schema changes — chain unconsumed pages via existing `CollectionRequest` rows (M19).** `CollectionRequest` already records `scope_run`, `cursor_before`, `cursor_after`, `http_status`, `transport_outcome`, `error_code`, `archive`, `request_config`, `endpoint_url`, `retry_after_at`, `selection_accounted`, and `body_lost`, while `CollectionScopeRequestUse` records which HTTP 200 requests have been applied to `CollectionScopeRun`. Inspecting existing writers (`begin_request`, `finish_request`, `record_scope_request_uses`) and readers (`Prefetcher._pending`) shows no missing physical entity or field; tables added: `0`, tables retired: `0`, migrations added: `0`.
- KTD2. **Decouple archive prefetch HTTP capture from `harvest_writer_lock` while keeping canonical replay strictly per-page locked** (session-settled: user-directed — chosen over isolated `xbackfiller-db` + `transfer_backfill`: fixes production lock contention directly without needing a second database; governs R1, R4, R5). Archive `Prefetcher` acquires `fenced_run(self.claim)` only for short job-owned bookkeeping and never acquires `harvest_writer_lock` during HTTP admission. `execute_job` guards entry with `harvest_writer_lock` for serial mode (`not use_prefetch`), direct staging (`direct_staging`), and archive prefetch jobs with no prefetchable capture work left (checked via read-only `_has_prefetchable_work()` before `claim_job`). On lock contention during replay, only archive prefetch notifies `prefetch.note_writer_busy()` and continues capturing; serial mode and `StagingPrefetcher` still `break`.
- KTD3. **Single-source bulk cursor-chain walker with terminal/window guards, refreshed per-page yields, and wave-admission byte headroom (M7, M8).** Bulk-load unconsumed `x_backfill_prefetch` rows for the job grouped by `scope_key` (avoiding N+1 queries and skipping `budget.record_captured_response()` once `request.selection_accounted` is `True`). Walk each scope's unconsumed HTTP 200 rows from `scope.cursor` using provider-tagged `CapturedPage.pages()` cursors, failing closed on duplicates, orphans, ancestry mismatches, or unknown/pending/timeout/transport_error outcomes, and scoping confirmed-5xx failure counts strictly to rows matching the final tip `next_cursor`. Reuse `_item_created_epoch` from `monitor/cycle.py` (M7 DRY) to stop chaining on invalid-time or out-of-window tweets (plus drained, clipped, invalid-continuation, looping cursor, or malformed JSON). Scan incomplete scopes past prefetch-terminal or cooled-down scopes rather than slicing `[:concurrency]`. Enforce `PrefetchOptions.max_buffered_pages` (default `60`, valid `1..500`) and `max_buffered_bytes = min(job.budgets["bytes"], 32 * 1024 * 1024)` at wave admission by requiring at least `1 MiB` of remaining buffer headroom per admitted in-flight request (stopping capture cleanly instead of shrinking `max_bytes` below `1 MiB` and aborting valid pages mid-stream; retaining `bytes_left // count` only when `job.budgets["bytes"] < 1 MiB`). Refresh `CollectionScopeRun` from DB before yielding each chained page and increment `replayed_pages` only after `execute_job` acquires the lock and applies the page.
- KTD4. **Confirm-only per-scope 5xx cooldown, full circuit deferral (`cursor=None` and `cursor!=None` plus single-key breaker), and replay-over-cooldown precedence.** Subclass `PrefetchCircuitDeferred(BackfillBudgetExhausted)` (matching `PrefetchRateDeferred` so `StagingPrefetcher` inheritance stays compatible). Handle open circuits on both continuation cursors (`not circuit.primary_permitted(now)`) and initial pages (catching `XClientServerError` from `_choose_search_provider()` and reading `min(next_eligible_at(now))`), stopping same-wave admission when `circuit.is_probe()` is already active in-flight and calling `circuit.abandon_probe()` if admission fails before `pool.submit()`. When `router.provider_circuits` is empty (single-key mode), run a threshold-2 consecutive-5xx breaker on `Prefetcher` using `COOLDOWN_LADDER_SECONDS` without modifying `_route_config(..., provider=None)`. For confirmed `5xx` (`http_status in {500, 502, 503, 504}`, `transport_outcome == "received"`), preserve immediate first-page fallback (`retry_after_at = received_at`, checking `not request.cursor_before` and another eligible provider in `provider_order`), otherwise apply a `5–10s` jittered `retry_after_at` cooldown (max 5 consecutive confirmed `5xx` per cursor before raising `CommandError`) and halt further admissions in that wave. Expose explicit `prefetch.waiting_for_live_writer` so `execute_job` enforces precedence: when `buffered_pages > 0` and live holds the writer lock, return `state="waiting_for_live_writer"` with `retry_at=None` (never setting `job.next_retry_at` and blocking zero-HTTP replay); set `state="waiting_for_provider"` and `job.next_retry_at` only when no replayable pages remain.
- KTD5. **Thread-safe `BackfillBudget` writer-identity clearing, mid-wave deadline handling, low-churn lock probing, and fast campaign polling.** Track `(self._writer_identity, self._writer_owner_thread)` under `self._lock` in `BackfillBudget._yield_to_live_writer()` so owning-thread calls outside `harvest_writer_lock` clear stale lock identity while worker threads spawned inside `harvest_writer_lock` (`test_provider_worker_thread_honors_owner_live_priority`) continue yielding to queued live ticks; also call `budget.clear_writer_identity()` in `finally:` on `execute_job`'s lock exit and restore `settings.X_MONITOR_CYCLE_*` in `finally:`. Check `budget.can_start(31)` inside the wave admission loop after pacing sleep so normal 300s run boundaries finish as clean partial runs instead of `CommandError`. Do not probe `harvest_writer_lock` before yielding when `not self._writer_busy`; only probe lock availability once per capture wave while `self._writer_busy` is `True` via a read-only `pg_locks` check on the shared advisory lock keys (no lock acquire/release churn or contention-counter inflation). Record `lock_timing` + `prefetch` metrics, poll `waiting_for_live_writer` every `2s` in `scripts/backfill_campaign.py` when `collection_options is not None` (`15s` when `None`), emit `COLLECTION` and run `blocked`/`maximum_api_requests` checks when `"run_id" in report`, and count `captured_pages`/`replayed_pages` (and `waiting_for_provider` when `job.next_retry_at is not None`) as active progress.

### High-Level Technical Design

```mermaid
flowchart TB
  Start["execute_job (archive prefetch)"] --> ProbeLock{"harvest_writer_lock free?"}
  ProbeLock -->|yes| Claim["claim_job + Prefetcher"]
  ProbeLock -->|no| CanFetch{"read-only _has_prefetchable_work?"}
  CanFetch -->|no| WaitLive["Return waiting_for_live_writer (0 new runs)"]
  CanFetch -->|yes| Claim
  Claim --> Loop{"More work & budget?"}
  Loop --> CheckWriter{"not writer_busy & pending chain non-empty?"}
  CheckWriter -->|yes| ApplyOne["Refresh scope -> acquire harvest_writer_lock -> CycleRunner 1 page -> check backfill_yield_requested -> restore settings -> release"]
  ApplyOne --> YieldCheck{"yield requested or lock busy?"}
  YieldCheck -->|no| Loop
  YieldCheck -->|yes| MarkBusy["note_writer_busy()"] --> BufferFetch
  CheckWriter -->|no| ProbeFree{"writer_busy & read-only pg_locks free?"}
  ProbeFree -->|yes| ClearBusy["writer_busy=False"] --> Loop
  ProbeFree -->|no| BufferFetch{"Buffer below max_buffered_pages & 1 MiB byte headroom & fetchable scopes?"}
  BufferFetch -->|yes| HttpWave["Fetch wave via ON_DEMAND key (NO harvest_writer_lock) -> archive CollectionRequest"]
  HttpWave --> ErrCheck{"5xx / circuit open / safety error?"}
  ErrCheck -->|401/402/403/429 no fallback| SafetyStop["Raise BackfillProviderSafetyError"]
  ErrCheck -->|circuit open / all delayed & buffer empty| WaitProvider["Finish partial run (state=waiting_for_provider + retry_at)"]
  ErrCheck -->|ok or isolated 5xx| Loop
  BufferFetch -->|no| ExitWait["Finish partial run (waiting_for_live_writer if live busy & buffered > 0)"]
```

```mermaid
sequenceDiagram
  participant Live as Scheduled Harvest (crn)
  participant Lock as Postgres harvest_writer_lock
  participant BF as Backfill execute_job + Prefetcher
  participant API as TwitterAPI.io (ON_DEMAND)
  participant DB as Postgres (CollectionRequest / Post)

  Live->>Lock: Acquire harvest_writer_lock (13 min)
  loop While live holds lock (up to buffer & budget caps)
    BF->>DB: begin_request (fenced_run, real scope, cursor=next_cursor)
    BF->>API: GET page cursor N -> N+1 -> N+2
    API-->>BF: 200 JSON (or isolated 503 -> per-scope cooldown)
    BF->>DB: finish_request + CollectionEvidenceArchive (0 Post writes)
  end
  Live->>Lock: Release harvest_writer_lock (~50s gap)
  loop Replay buffered chain in cursor order
    BF->>DB: Refresh CollectionScopeRun
    BF->>Lock: Acquire harvest_writer_lock (1 page)
    BF->>DB: CycleRunner -> Post/PostBrand + cursor + RequestUse
    BF->>Lock: Check backfill_yield_requested(), restore settings, release
    Note over Live,Lock: If next live tick queues, note_writer_busy() stops replay immediately
  end
```

### Risks and Mitigations

- **Live timeout during Call A relevancy LLM replay:** Per-page lock release + `backfill_yield_requested()` inside `BackfillBudget.claim_llm_request()` (with worker-thread identity preserved) guarantees live interrupts at the single-page / single-LLM boundary (well below `wait_for_backfill_seconds=120`). B/C routes execute zero LLM calls during replay.
- **Upstream TwitterAPI 503 amplification:** Wave error short-circuiting (`if any(f.done() and f.result().error for f in futures): break`) plus `SearchProviderCircuit` cooldown (and single-key threshold-2 breaker) prevents hammering an unhealthy provider while letting isolated single-route 503s recover cleanly.
- **Production Postgres `1c-2g` I/O and disk growth:** `max_buffered_pages` (default 60) and `max_buffered_bytes` (`<= 32 MiB` with `1 MiB` wave-admission headroom, supporting full `concurrency=20` waves without mid-stream byte aborts) strictly cap queued archives; bulk unconsumed-request loading, index-only pre-claim aggregate probes, in-process caching, and skipping `record_captured_response()` when `selection_accounted=True` prevent redundant TOAST reads and row-lock writes during 2s polling.
- **Cursor ancestry or duplicate-page bugs on crash/restart:** `_pending_chain()` validates every link (`cursor_before`, `request_config`, `endpoint_url`, `x_scope_ownership`), rejects duplicates and orphans, uses provider-tagged `CapturedPage.pages()` cursors, and fails closed on unknown/timed-out transport outcomes.
- **Staging occupancy (`origin/staging` at `fa85d9d3`, `pushinweight-staging-web` serving preview `7b517df5`):** Never force-push `origin/staging` or overwrite an active owner preview without explicit owner direction; verify occupancy at delivery time and report concrete evidence if shared staging is occupied.

### Assumptions

- Default `max_buffered_pages` of `60` (up to ~1,200 posts) and `32 MiB` archive buffer cap match the existing 32 MiB run byte budget (supporting full `concurrency=20` waves with 1 MiB headroom) and drain in a few seconds during a ~50-second live gap; callers can override `max_buffered_pages` via `collection_options={"max_buffered_pages": N}`.
- `MAX_CURSOR_5XX_RETRIES = 5` and per-scope confirmed-5xx cooldown of `5–10s` (jittered) balance fast recovery for transient TwitterAPI.io 503s against failing loudly on permanently broken cursors.

---

## Implementation Units

### U1. Multi-page archive prefetch cursor chaining, bounded backlog, and writer-lock decoupling

- **Goal:** Allow archive `Prefetcher` to chain provider-tagged cursors across multiple unconsumed archived pages per route without acquiring `harvest_writer_lock` during HTTP capture, enforce global page/byte buffer caps with 1 MiB wave-admission headroom, refresh scopes before chained yields, and fix `BackfillBudget` writer-identity clearing.
- **Requirements:** R1, R2, R3, R4, R5, R10 (KTD1, KTD2, KTD3, KTD5).
- **Dependencies:** None.
- **Files:**
  - Modify: `monitor/backfill_prefetch.py`
  - Modify: `monitor/backfill_resources.py`
  - Create: `tests/test_backfill_decoupled_capture.py`
  - Modify: `tests/test_backfill_prefetch_transport.py`
- **Approach:**
  1. Extend `PrefetchOptions` with `max_buffered_pages: int = 60` (validated `1 <= max_buffered_pages <= 500`, strict unknown-key rejection preserved).
  2. Add `_virtual_scope(scope, cursor)` (returning `copy(scope)` with `cursor = cursor` ONLY for `_params`/`_endpoint`/`_route_config`/`_select_route`; always passing the real `CollectionScopeRun` to `begin_request`) and `_advance_prefetch_cursor(scope, capture, expected_cursor, seen_cursors)` that parses `CapturedPage.pages()` (catching `(ValueError, TypeError)` -> `can_fetch_next=False`), checks `has_more`, `clipped`, `continuation_invalid`, nonprogressing/looping cursor (`not next_cursor or next_cursor == expected_cursor or next_cursor in seen_cursors`), and tweet timestamps via `_item_created_epoch` from `monitor/cycle.py` (M7 DRY).
  3. Implement pure read-only `_inspect_pending_chain(scope, unconsumed_requests)` and `_pending_chain(scope, unconsumed_requests)` (the latter calling `budget.record_captured_response()` only when `not request.selection_accounted`) returning `ScopePrefetchState(scope, pending_captures, next_cursor, can_fetch_next, buffered_bytes, cursor_5xx_count, retry_after_at)`:
     - Fail closed on `transport_outcome in {"pending", "unknown", "timeout", "transport_error"}` or missing `archive_id`.
     - Validate confirmed `5xx` rows against `_virtual_scope(request.scope_run, request.cursor_before)` and index by `cursor_before`.
     - Index unconsumed HTTP 200 (`error_code is None`) rows by `cursor_before`, rejecting duplicates per cursor and rejecting any orphaned 200 rows left after walking from `scope.cursor` via provider-tagged `page.next_cursor`.
     - Scope `cursor_5xx_count` and `retry_after_at` exclusively to confirmed `5xx` rows matching the final tip `next_cursor` (when `can_fetch_next` is `True`).
     - Keep `StagingPrefetcher` unaffected (it overrides `_pending()` directly).
  4. Rewrite `Prefetcher.pages()` to:
     - Bulk-load unconsumed `x_backfill_prefetch` rows for `self.claim.job_id` grouped by `scope_key` and scan incomplete scopes in `id` order past prefetch-terminal or cooled-down scopes instead of slicing `[:concurrency]`.
     - Track `self._writer_busy` and `self.waiting_for_live_writer`, exposing `note_writer_busy()` and `note_page_applied(capture)` (incrementing `metrics["replayed_pages"]` only when `execute_job` actually applies a replayed page, never before yield).
     - Before yielding each pending capture, verify `not self._writer_busy` and `scope.scope_key not in deferred_scopes`, refresh `scope` from DB (`not scope.enumeration_complete`, `scope.outcome != "blocked"`, `capture.request.cursor_before == scope.cursor`), and break out of the yield loop immediately if `self._writer_busy` flips during apply.
     - Remove `harvest_writer_lock` from HTTP admission. While `self._writer_busy` is `True`, run a single read-only `pg_locks` check (using `monitor.run_lock._lock_keys`) once per capture wave to detect when live released the lock without acquiring/releasing or inflating contention counters.
     - Enforce global `max_buffered_pages` and `max_buffered_bytes = min(job.budgets["bytes"], 32 * 1024 * 1024)` at wave admission: require `1 MiB` of remaining buffer headroom per admitted in-flight request (`buffer_slots_by_bytes = remaining_buffer_bytes // (1024 * 1024)` when `max_buffered_bytes >= 1024 * 1024`), stopping cleanly instead of passing sub-1-MiB `max_bytes` into `fetch_page()` (retaining `bytes_left // count` only when `job.budgets["bytes"] < 1 MiB`).
     - Check `self.budget.can_start(31)` and `self.budget.remaining_api_requests` inside the wave admission loop after pacing sleep, treating deadline/cap `BackfillBudgetExhausted` during wave admission as a clean stop after archiving in-flight futures.
  5. Update `BackfillBudget` in `monitor/backfill_resources.py` to track `(self._writer_identity, self._writer_owner_thread)` under `self._lock` and add `clear_writer_identity()`: in `_yield_to_live_writer()`, if `background_writer_identity()` is non-None, record both and check yield; else if `threading.get_ident() == self._writer_owner_thread`, clear both and do not yield; else (worker thread spawned under held lock) check yield against `self._writer_identity`.
- **Execution note:** Write failing tests in `tests/test_backfill_decoupled_capture.py` for multi-page cursor chaining, terminal/out-of-window stop guards, and `BackfillBudget` owner-vs-worker clearing before modifying code.
- **Patterns to follow:** Existing `Prefetcher` worker-thread isolation (no ORM inside workers), `fenced_run(self.claim)` around request/budget writes, and `monitor/backfill_staging.py` historical-retry ancestry checks.
- **Test scenarios:**
  - Happy path: `PrefetchOptions.parse` accepts default (`60`) and explicit `max_buffered_pages` (`1..500`) and rejects `0`, `501`, `True`, non-int, and unknown keys.
  - Happy path: `_pending_chain` validates a 3-page unconsumed cursor chain (`None -> tagged c1 -> tagged c2`), skips `record_captured_response` on already-accounted rows, and exposes `next_cursor = tagged c3` and `can_fetch_next = True`.
  - Edge case: `_pending_chain` stops chaining (`can_fetch_next = False`) after drained (`has_more=False`), clipped, invalid-continuation, looping (`next_cursor in seen_cursors`), invalid JSON/malformed page, or out-of-window / invalid-time tweet page.
  - Edge case: Confirmed `5xx` rows from an earlier cursor are ignored once a `200 OK` advances `expected_cursor`; only `5xx` rows at the current tip cursor count toward `cursor_5xx_count` and `retry_after_at`.
  - Error path: `_pending_chain` fails closed on duplicate unconsumed 200 pages for the same cursor, orphaned unconsumed 200 pages, mismatched `request_config` / `endpoint_url` / `cursor_before`, or `transport_outcome in {"pending", "unknown", "timeout", "transport_error"}`.
  - Integration: `BackfillBudget` yields on a `ThreadPoolExecutor` worker thread while the main thread holds `harvest_writer_lock` (`test_provider_worker_thread_honors_owner_live_priority`), yet succeeds on the main thread after exiting `harvest_writer_lock`.
- **Verification:** `tests/test_backfill_prefetch_transport.py`, `tests/test_backfill_resources.py`, `tests/test_cycle_run_lock.py`, and U1 scenarios in `tests/test_backfill_decoupled_capture.py` pass.

### U2. Per-scope confirmed-5xx cooldown, circuit deferral, decoupled entry admission, and lock timing

- **Goal:** Handle confirmed `5xx` and open circuits cleanly on both initial and continuation pages (multi-provider and single-key), allow archive prefetch entry while live holds `harvest_writer_lock` without creating empty runs when no capture work remains, preserve first-page multi-provider fallback, and emit structured lock/capture/apply accounting.
- **Requirements:** R1, R4, R5, R6, R7, R8, R10 (KTD2, KTD4, KTD5).
- **Dependencies:** U1.
- **Files:**
  - Modify: `monitor/backfill_prefetch.py`
  - Modify: `monitor/backfill_collection.py`
  - Modify: `tests/test_backfill_decoupled_capture.py`
  - Modify: `tests/test_backfill_prefetch.py`
- **Approach:**
  1. Define `PrefetchCircuitDeferred(BackfillBudgetExhausted)` carrying `eligible_at`. Update `Prefetcher._select_route(virtual_scope)`:
     - On `cursor=None`: catch `XClientServerError` from `self.router._choose_search_provider()` when circuits are open/cooling down, compute `eligible_at = min(non-None next_eligible_at(now) across provider_order)`, and raise `PrefetchCircuitDeferred(eligible_at)`.
     - On `cursor!=None`: when `circuit` exists and `not circuit.primary_permitted(now)`, if `circuit.is_probe()` is `True` (this thread already has an in-flight probe in `futures`), stop adding scopes to the current wave cleanly instead of raising; otherwise raise `PrefetchCircuitDeferred(circuit.next_eligible_at(now) or now + timedelta(seconds=5))`.
     - In the wave admission `except` block, call `circuit.abandon_probe()` whenever a claimed route fails before `pool.submit()`.
     - In single-key mode (empty `router.provider_circuits` and no `twexapi_key`), track a consecutive-5xx breaker (`threshold=2`, cooldown ladder `(15, 30, 60, 120, 180)`) on `Prefetcher` without altering `_route_config(..., provider=None)`.
  2. In `Prefetcher._save()` and `Prefetcher.pages()`, handle confirmed `5xx` (`http_status in {500, 502, 503, 504}`, `transport_outcome == "received"`):
     - Replace `not scope.cursor` with `not request.cursor_before` and check whether another provider remains eligible in `self.router.provider_order` (matching `StagingPrefetcher._routed_provider_fallback`).
     - When `not request.cursor_before` and another provider remains eligible (and not `force_twexapi`), set `retry_after_at = result.received_at` and preserve immediate `retry_first_page` failover.
     - Otherwise set jittered `5–10s` `retry_after_at`, increment `provider_5xx_count`, halt further admissions in that wave, fail with `RuntimeError` if the tip cursor reaches `MAX_CURSOR_5XX_RETRIES` (5), and continue unaffected scopes on the next wave if the provider circuit/breaker remains closed.
     - Keep `401/402/403/429` (without eligible first-page fallback) raising `BackfillProviderSafetyError`, and keep unknown/timeout sends fail-closed.
     - Enforce waiting precedence at `Prefetcher.pages()` exit: when `total_buffered_pages > 0` and live holds `harvest_writer_lock`, set `self.waiting_for_live_writer = True` and `self.retry_at = None`; only set `self.retry_at` (`waiting_for_provider`) when `total_buffered_pages == 0` and capture is blocked on cooldown/circuit; always leave both `False`/`None` when all scopes drained.
  3. Add pure read-only `_has_prefetchable_work(job, scope, options, *, retry_blocked, seconds)` in `monitor/backfill_collection.py` (never calling `record_captured_response()` or `primary_permitted()`):
     - Handle fresh jobs (`job.last_attempt_id is None` or no `x_query` scopes yet) from `scope["units"]`.
     - Check budget headroom (`seconds >= 38`, `starts_left > 0`, `items >= 20`, `buffered_pages < max_buffered_pages`, `remaining_buffer_bytes >= 1 MiB` or `< 1 MiB` job byte budget), `retry_blocked`, per-scope `can_fetch_next` / `retry_after_at <= now` / `cursor_5xx_count < 5`, and read-only `circuit.next_eligible_at(now) is None`.
     - Return `True` if any unknown/pending transport outcome or 5xx-exhausted scope needs fail-closed reporting.
     - Skip entry `harvest_writer_lock` bailout in `execute_job()` ONLY when `use_prefetch and not direct_staging` and `_has_prefetchable_work(...)` is `True`; otherwise return `{"job_id": str(job.pk), "state": "waiting_for_live_writer"}` before `claim_job()`.
  4. Update `execute_job()`'s replay loop:
     - Acquire `harvest_writer_lock` strictly for one page; save and restore `settings.X_MONITOR_CYCLE_*` and call `budget.clear_writer_identity()` in `finally:`.
     - Record `lock_timing` (`writer_lock_acquisitions`, `writer_lock_contentions`, `writer_lock_hold_seconds`, `apply_seconds`) in `report["lock_timing"]` and `buffered_pages_peak` / `provider_5xx_count` in `prefetch.metrics`.
     - When `not lease.acquired`: if `prefetch is not None and not direct_staging`, call `prefetch.note_writer_busy()` and `continue`; otherwise `break` (preserving serial and `StagingPrefetcher`).
     - After `CycleRunner.run()` (while still inside `with harvest_writer_lock`), call `prefetch.note_page_applied(capture)` (if `capture` was replayed) and check `backfill_yield_requested()`; if `True` and archive prefetch, call `prefetch.note_writer_busy()` upon releasing the lock.
     - Wire `getattr(prefetch, "waiting_for_live_writer", False)` into `deferred_state = "waiting_for_live_writer"` when `error is None` and `retry_at is None`.
  5. Repair the three stale tests in `tests/test_backfill_prefetch.py` whose old assertions pinned coupled lock admission or single-503 crash (`test_live_writer_can_acquire_during_http_and_blocks_replay`, `test_live_writer_gets_priority_with_twenty_http_calls_outstanding`, `test_provider_failure_stops_admission_and_saves_paid_body`), preserving every safety invariant (live zero-wait lock acquisition, `Post.objects.count() == 0` under live lock, archived paid bodies, zero paid refetches, `401`/`429` safety stops) and adjusting `test_live_writer_can_acquire_during_http_and_blocks_replay`'s rate/cap so it does not hit its 15s fixture wait.
- **Patterns to follow:** `StagingPrefetcher.retry_at` → `waiting_for_provider` handoff, `monitor/backfill_collection.py:_brand_scope()` settings restoration, and `monitor/backfill_staging.py:_routed_provider_fallback()`.
- **Test scenarios:**
  - Happy path (Covers AE1): Live holds `harvest_writer_lock` before `execute_job()` starts; archive prefetch enters capture on a fresh job, chains 3 pages × 3 routes (9 archived requests), leaves `Post.objects.count() == 0`, returns `state="waiting_for_live_writer"` with `lock_timing`; next call after live release replays all 9 pages in cursor order with `usage["api_requests"] == 0` and exact `CollectionScopeRequestUse` links.
  - Edge case (Covers AE4): When live holds `harvest_writer_lock` and backlog hits `max_buffered_pages` or all scopes are prefetch-terminal/cooling down, repeated `execute_job()` calls return `{"job_id": ..., "state": "waiting_for_live_writer"}` with zero new `CollectionRun`/`CollectionAttempt`/`CollectionScopeRun` rows.
  - Edge case: When 3 pages are buffered while live holds the lock and a 4th route trips the provider circuit (`503`), `execute_job()` returns `state="waiting_for_live_writer"` with `job.next_retry_at is None` so replay runs immediately when live releases.
  - Error path (Covers AE3): Isolated `503` on continuation route `B3` cools down only `B3` while `B1`/`B2` complete; global `503` outage stops after `<= 2` requests (both routed and single-key) with `state="waiting_for_provider"` and `job.next_retry_at` set; 5 consecutive `503`s on one cursor raises `CommandError`.
  - Error path: First-page multi-provider failover (`test_prefetch_falls_back_with_one_accounted_receipt_per_attempt`) still completes `[503, 503, 200]` in one call; `401`/`429` still raise `BackfillProviderSafetyError`; `Timeout` still fails closed without auto-retry.
  - Integration (Covers AE2): Queued `run_cycle --scheduled` (`wait_for_backfill_seconds=5`) interrupts a 10-page replay burst after at most 1 page via `backfill_yield_requested()`, live completes without timeout, and remaining archived pages replay with zero refetches.
- **Verification:** `tests/test_backfill_prefetch.py`, `tests/test_backfill_collection.py`, `tests/test_backfill_staging.py`, `tests/test_backfill_staging_retry.py`, `tests/test_backfill_rare_handoff.py`, and U2 scenarios in `tests/test_backfill_decoupled_capture.py` pass.

### U3. Fast campaign polling, partial-run guards, and replay-progress tracking

- **Goal:** Eliminate the 15-second gap miss during prefetch campaigns, enforce blocked/request-allowance guards and telemetry on partial `waiting_for_live_writer` runs, and ensure replay-only turns count as active progress.
- **Requirements:** R8, R9, R10 (KTD5).
- **Dependencies:** U2.
- **Files:**
  - Modify: `scripts/backfill_campaign.py`
  - Modify: `tests/test_backfill_decoupled_capture.py`
- **Approach:**
  1. In `scripts/backfill_campaign.py:_collect_window()`, when `report.get("state") == "waiting_for_live_writer"`:
     - If `"run_id" in report`, emit `COLLECTION` (preserving `lock_timing` and `prefetch`), check `job.last_attempt.scopes.filter(outcome="blocked").exists()`, and check `report.get("cumulative_api_requests", 0) >= window["maximum_api_requests"]` before waiting.
     - Emit `WAITING_FOR_LIVE_WRITER`, call `_wait(2 if collection_options is not None else 15)`, reset `idle_since = time.monotonic()`, and `continue`.
  2. In the progress check at the bottom of `_collect_window()`, reset `idle_since` when `api_requests > 0`, `llm_requests > 0`, `report.get("prefetch", {}).get("captured_pages", 0) > 0`, `report.get("prefetch", {}).get("replayed_pages", 0) > 0`, or (`report.get("state") == "waiting_for_provider"` and `job.next_retry_at is not None`).
- **Patterns to follow:** Existing `_wait()`, `emit()`, and blocked/allowance checks in `scripts/backfill_campaign.py`.
- **Test scenarios:**
  - Happy path: `collect_window(..., collection_options={"concurrency": 4})` polls at `2s` on `waiting_for_live_writer` while serial `execute_window(...)` (`collection_options=None`) still polls at `15s`.
  - Edge case: A partial `waiting_for_live_writer` report carrying `run_id` emits `COLLECTION` (with `lock_timing` and `prefetch`) and raises `collection_cursor_blocked` or `collection_request_allowance_exhausted` immediately if tripped instead of continuing to wait/fetch.
  - Edge case: A replay-only turn (`api_requests == 0`, `replayed_pages == 5`) resets `idle_since` and does not falsely trigger `collection_no_progress_15_minutes`.
  - Integration: `collect_window` completes a multi-route window cleanly across both `waiting_for_provider` (`next_retry_at`) and `waiting_for_live_writer` pauses while honoring the frozen deadline.
- **Verification:** `tests/test_backfill_campaign.py`, `tests/test_backfill_collection.py`, and U3 scenarios in `tests/test_backfill_decoupled_capture.py` pass.

### U4. Overlapping live-vs-backfill throughput benchmark and crash-recovery call-chain proof

- **Goal:** Complete the end-to-end call-chain regression suite with mid-chain crash recovery, out-of-window/looping cursor termination, and an overlapping live + backfill baseline-vs-candidate workload comparison proving throughput gains without degrading live harvesting.
- **Requirements:** R1–R10 (M5, M18).
- **Dependencies:** U1, U2, U3.
- **Files:**
  - Modify: `tests/test_backfill_decoupled_capture.py`
- **Approach:**
  1. Add a real-PostgreSQL overlapping workload test running a concurrent simulated live `run_cycle --scheduled` thread (acquiring `harvest_writer_lock(..., wait_for_backfill_seconds=5)`, holding it for ~80% of each cycle interval, advancing a live `CallState` cursor and inserting live `Post` rows) alongside:
     - **Baseline:** coupled serial backfill (`collection_options=None`).
     - **Candidate:** decoupled archive prefetch (`collection_options={"concurrency": 4, "starts_per_second": 20, "max_buffered_pages": 60}`).
     Assert that over the same wall-clock budget, candidate completes strictly more backfill routes and pages than baseline while live completes 100% of scheduled ticks with `< 1s` lock wait, zero timeouts, intact live cursor advancement, and exact post/receipt parity.
  2. Add end-to-end crash-recovery proof: crash after 6 chained archived pages across 2 routes (`Post.objects.count() == 0`), restart with `collection_options=None` (default resume must still detect and replay `has_prefetch` chains), and verify all 6 pages commit in exact cursor order with `usage["api_requests"] == 0` and 6 `CollectionScopeRequestUse` rows.
  3. Add end-to-end proof that out-of-window tweets and clipped/looping cursors stop multi-page prefetch chaining on page 1 without issuing a paid request for page 2, and that `CycleRunner` marks the scope `blocked` on replay.
- **Patterns to follow:** `http_pages`, `job_for_scopes`, and `live_writer` fixtures from `tests/test_backfill_prefetch.py` and `tests/test_backfill_collection.py`; real PostgreSQL (`pytest.mark.requires_postgres`, `pytest.mark.django_db(transaction=True)`).
- **Test scenarios:**
  - Integration / Benchmark: Overlapping live (80% lock duty cycle) + backfill baseline vs candidate proves candidate completes significantly more routes and pages in the same elapsed window while live ticks stay 100% healthy with `< 1s` lock wait and advancing live cursors.
  - Crash recovery: Mid-chain crash after 6 archived pages resumes with `collection_options=None` and replays all 6 pages with `usage["api_requests"] == 0`.
  - Credit protection: Out-of-window tweet on page 1 halts chaining before page 2 is requested and marks the scope `blocked` on replay.
- **Verification:** Full Verification Contract passes with 0 failures and 0 unexpected skips on a clean branch-specific PostgreSQL database.

---

## Verification Contract

Run against a small, empty branch-specific local PostgreSQL test database on `/Users/fuchitalee/.local/share/pushinweight/test-db/` (never production or the permanent shared test DB), created from this branch's migrations and dropped after verification:

| Check | Command / Scope | Expected Outcome |
|---|---|---|
| New decoupled capture & overlapping benchmark suite | `.venv/bin/pytest --basetemp=$HOME/.cache/pw-pytest tests/test_backfill_decoupled_capture.py` | 100% pass, 0 skipped; overlapping candidate beats serial baseline while live completes all ticks with `< 1s` lock wait |
| Existing prefetch, collection, campaign, staging, resources, and lock regression suites | `.venv/bin/pytest --basetemp=$HOME/.cache/pw-pytest tests/test_backfill_prefetch.py tests/test_backfill_prefetch_transport.py tests/test_backfill_collection.py tests/test_backfill_campaign.py tests/test_backfill_staging.py tests/test_backfill_staging_retry.py tests/test_backfill_staging_reviews.py tests/test_backfill_rare_handoff.py tests/test_backfill_resources.py tests/test_backfill_database_lock_isolation.py tests/test_cycle_run_lock.py tests/test_run_backfill_command.py` | 100% pass, 0 skipped (explicitly report executed/skipped/error counts) |
| Migration & Django check | `.venv/bin/python manage.py makemigrations --check --dry-run && .venv/bin/python manage.py check` | No missing migrations (`0` schema changes); system check passes |
| Ollija configured focused checks | `.venv/bin/pytest --basetemp=$HOME/.cache/pw-pytest tests/ollija` | 100% pass |
| Persisted latest-N health check (`change-harvester` immediate route) | Read-only production health check via `harvester-latest-n-health-check` (no writes, no provider calls) | Recorded current read-only production health evidence before delivery |

---

## Definition of Done

- All Implementation Units (U1–U4) are implemented cleanly with zero schema migrations and zero modifications to live scheduled harvesting (`run_cycle.py` / `CycleRunner` scheduled path).
- Every regression pin in the Verification Contract passes on a fresh branch-specific PostgreSQL database with executed/skipped/error counts explicitly reported (skips != green).
- Code simplification (`ce-simplify-code`) and code review (`ce-code-review`) complete with all actionable findings resolved and committed, and abandoned/experimental artifacts removed.
- Feature branch `feat/decouple-backfill-prefetch-lock` is pushed and verified on `origin`, `ollija annotate-plan <plan-path> --check` passes for direct production delivery, the exact candidate SHA is fast-forward pushed non-forced to `refs/heads/main` (merging PR #102), production Render services (`pushinweight-web` and `pushinweight-harvest` plus other active `main`-tracking services) are verified `live` at the exact production candidate SHA, post-deploy read-only `harvester-latest-n-health-check` passes without interrupting live harvesting, and canonical worktree cleanup follows Ollija's guarded removal rules.

---

## Delivery Exceptions

- **2026-12-08 11:08 JST — Direct-to-production route selected (shared staging waived by owner):** Shared staging is occupied by unrelated active work (`origin/staging` at `fa85d9d3d26dabcf717ef499f5524f036ff5f00d` / `feat/g2-chatter-integration-20261119`, `pushinweight-staging-web` serving owner preview `7b517df5149eb45424e3ef751d1d39c11945ca26`, and `pushinweight-staging-db` at `0247_release_access_channels`, 9 migrations behind `main`). Owner explicitly selected Option 3 (`delivery_target: production`, `delivery_selected_by_user: true`, `delivery_route: direct`, `delivery_route_selected_by_user: true`, `staging_transport` omitted) to skip staging and ship directly to production. Staging deploy and staging checks are explicitly **waived** (not passed); pre-existing unrelated CI workflow failures on `origin/main` (identical 28 failures in `backfill.yml`, 2 in `official-company-discovery.yml`, 5 in `g1-staff-library.yml`, and pre-existing `g2-editorial.yml` failures unrelated to touched backfill code) are reported distinctly from our passing 247-test PostgreSQL regression suite and `ruff check`.

<!-- BEGIN OLLIJA DELIVERY GUIDE -->
## Ollija Delivery Guide

Generated by `ollija annotate-plan`; do not edit between the markers. Delivery policy lives in `AGENTS.md` under "Plans and delivery". Project facts (host, repository, branches, environments, URLs and blueprints) live in `.ollija/project.yaml`. Record owner exceptions under Delivery Exceptions below.

- Plan: `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/feat/decouple-backfill-prefetch-lock/docs/plans/2026-12-07-131150-feat-decouple-backfill-prefetch-lock-plan.md`
- Branch: `feat/decouple-backfill-prefetch-lock`
- Change: `feat-decouple-backfill-prefetch-lock-2026-12-07-131150`
- Active worktree: `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/feat/decouple-backfill-prefetch-lock`
- Workflow: `lfg`
- Delivery target: `production`
- Route: `direct`
- Owner selection recorded: `true`

### Placement

This worktree is inside the Ollija release worktree area. Reuse it for the whole change. Do not create a second worktree or plan for this branch.

### Delivery steps

1. Complete implementation and the plan's verification contract.
2. Run the configured focused checks:
   - `pytest tests/ollija`
3. The parent workflow commits only this plan's changes, pushes the feature branch, and records the candidate SHA.
4. On the owner-selected direct route, fetch the remote production lane: `git fetch origin refs/heads/main`.
5. Require the same unchanged candidate SHA to be a fast-forward of that fetched remote ref, then push the exact candidate SHA to `refs/heads/main` with the server-enforced fast-forward command `git push origin <candidate-sha>:refs/heads/main`.
6. Verify the remote production ref resolves to the candidate SHA and the deployment for `pushinweight-web` reports that same SHA before reporting completion.
7. After step 6 succeeds, perform worktree cleanup as the final filesystem action:
    - From `/Users/fuchitalee/development/pushin-weight-v2`, require `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/feat/decouple-backfill-prefetch-lock` to remain registered, clean, unlocked, and at the verified candidate SHA. If any guard fails, retain it and report the reason.
    - Run `git -C /Users/fuchitalee/development/pushin-weight-v2 worktree remove /Users/fuchitalee/development/pushin-weight-v2/.worktrees/feat/decouple-backfill-prefetch-lock` without `--force`.
    - Preserve the local and remote feature branches. Continue final reporting from the authoritative repository root.

Occupied staging: if a staged route finds `staging` in use by an unrelated release while production is authorized, follow the occupied-staging default in `AGENTS.md`.
<!-- END OLLIJA DELIVERY GUIDE -->
