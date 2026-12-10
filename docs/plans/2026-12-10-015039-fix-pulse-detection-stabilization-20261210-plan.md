---
title: fix/pulse-detection-stabilization-20261210 plan
artifact_contract: ce-unified-plan/v1
artifact_readiness: implementation-ready
product_contract_source: ollija-annotate-plan
execution: code
ollija:
  change_id: fix-pulse-detection-stabilization-20261210-2026-12-10-015039
  branch: fix/pulse-detection-stabilization-20261210
  workflow: plan
  delivery_target: production
  delivery_selected_by_user: true
  delivery_route: staged
  delivery_route_selected_by_user: true
  staging_transport: commit
---

# Pulse Detection Stabilization (Milestone 1: Bucket A Precision + Bucket B Speed, Indexes & Stability)

## Plain-English Summary

- **Goal & why it matters:** Make live Pulse detection both **accurate** and **fast enough to drain faster than Model Release Extraction (MRE) feeds it**, in one unified pass before wiring ChartEngine (Milestone 2). After P3's enrichment fix (`68138368`) and P1's `product_aliases` clamp-down (`24dae542`) went live on `2026-12-10`, live checks (`10:21–10:45 JST`) proved two interlocking problems:
  1. **Accuracy (Bucket A):** 4 of 5 live `runtime_observed` aliases were wrong product links (`"Minimax H4"` → `"MiniMax Code"`, `"ChatGPT"` → `"MFlashKV"`, `"Minis"` → `"Gemini"`, `"Claude Mythos 5"` → `"Claude"`). Our `observed`-only quarantine stopped lookup poisoning, **but** those 4 rows proved `SmartMatcher` itself is mis-attaching posts to wrong `Product`s and `EventDossier`s.
  2. **Speed & stability (Bucket B):** Pulse detection is only draining `~0.6 posts/min` while MRE sends `~9.5/min` (`393k` pending), because `process_saved_findings` fires `5,202–11,287` SQL queries per 1–4 posts (`event_dossier_claims` running ~16,350 index scans/sec + 5 full seq scans/min), `SmartMatcher.schedule_recheck` crashes with `ValueError: immutable job targets changed`, `fair_jobs()` times out at `110s` scanning `13.1k` ready HF jobs, `_apply_acquisition_integration()` swallows `SoftTimeLimitExceeded` inside `except Exception:` and crashes with `TransactionManagementError`, and duplicate wakeups jam the single-concurrency `trend-narratives` worker.
- **Scope:** One cohesive branch (`fix/pulse-detection-stabilization-20261210`) combining **Bucket A (Precision + Alias Guardrails)**, **Bucket B (N+1 Elimination + Concurrent Migration `0255` + `schedule_recheck` + P3's 3 Live Blind Spots)**, and post-deploy rejection of the 4 bad prod `runtime_observed` aliases (`92`, `183`, `184`, `185`) via `review_product_alias`. **Explicitly deferred** (Buckets C & D): draining the `13.1k` historical HF queue, `414k` stuck `collection_scope_runs`, `19.3k` old `product_verification_proposals`, `2.3k` `profile_movement_candidates`, disk/RAM upgrades, unrelated crons, and a unified ops heartbeat.
- **Approach:**
  1. **Unit 1 — Bucket A Precision, Alias Guardrails & `schedule_recheck`:** Fix the `brand_id` omission in `identify_description` / `link_sibling_descriptions`, replace bare `not looks_like_product_name` with a strict unnamed-description gate, never write `runtime_observed` aliases from sibling-description fallbacks, block bare-brand umbrella linking & version-token mismatches across `identify_product`, `_selected_release_anchors`, `same_release_names`, `record_release_claim_alias`, and `_admit_runtime_alias`, scope `_source_brand_id` & `_suffix_brand_candidates` on multi-finding roundup posts, and make `schedule_recheck` / `queue_hf_name_search` compatible across sealed `"expected_open_weights"` and `"unresolved_product_identity"` targets.
  2. **Unit 2 — Migration `0255` Concurrent Indexes & N+1 Query Storm Elimination:** Add 11 online `CREATE INDEX CONCURRENTLY` indexes (`atomic = False`, `SeparateDatabaseAndState`, `pg_try_advisory_lock` + `pg_index`/`pg_stat_progress_create_index` guards, bounded `55P03` retry) across `products`, `event_dossier_claims`, `collection_scope_runs`, `collection_jobs`, `product_release_detection_states`, and `source_subject_mappings` (zero new tables, columns, or JSON fields). Eliminate the 5k–11k queries/post storm in `_product_evidence` / `_selected_release_anchors`, `_sibling_anchors` / `link_sibling_descriptions`, `graded_names`, `_publisher_native_candidates`, `_materialize_reported_relationships`, `_reconcile_same_name_dossiers`, and unindexed `repo_id__iexact` / `handle__iexact` calls.
  3. **Unit 3 — P3's 3 Live Worker Blind Spots:** Invert `fair_jobs()` SQL to drive from `CollectionScopeRun` / `FRESH_READING_WINDOW` `Post` rows with bounded `SET LOCAL statement_timeout`; re-raise `SoftTimeLimitExceeded` before `except Exception:` across acquisition/recovery/detection handlers and chunk `_integrate_acquisition_run()` / `integrate_github_capture()` claim fanout (`max_links=25`) via existing `CollectionScopeRun.cursor`; add fail-open Redis wakeup coalescing on `trend-narratives` (`dispatch_detection_drain` + `dispatch_due_recovery` including scoped `dossier_ids` set) and tune `process_saved_findings` batch budgets (`limit=20, max_seconds=12` default; `limit=25, max_seconds=15` in `drain_product_release_detections`).
- **Completion checks:** New M18 end-to-end call-chain + real-PG18 `EXPLAIN` + query-count regression suite (`tests/test_pulse_detection_stabilization.py`), full SmartMatcher / alias / acquisition / throughput / serving-grant / `tests/ollija` suites green on isolated local PG18 DB `pw_test_pulse_stab_20261210`, `makemigrations --check --dry-run` clean, 3-lens code review, exact-commit staging verification (all staging resources cleanly re-suspended afterward), fast-forward prod rollout to `origin/main`, live rejection of bad `product_aliases` rows `92`/`183`/`184`/`185`, and live Milestone 1 exit-bar verification (`>15–20 posts/min` Pulse drain, zero `SoftTimeLimitExceeded`/`TransactionManagementError`/`schedule_recheck` crashes, clean live `runtime_observed` aliases).
- **Key risks & decisions:** Preserve 100% of existing legitimate matching rules (`Crashtral` unnamed sibling description AE5, `MiniMax M4` bare-token brand qualification, `Haiku 5.5` → `Claude Haiku 5.5` suffix promotion, `"混元3"` → `"腾讯混元大模型3"`, `"DeepV4X"` → `"DeepSeek V4"`, `"Ember 1.1"` → `"Muse Ember 1.1"`, `EsotericZ 7` Pass 2 pending ED); preserve zero-arg `process_saved_findings()` call signature in `monitor/tasks.py:202` for existing monkeypatched tests; never pause live production services (M17).

# Goal

Stabilize Pulse detection end-to-end on production (`fix/pulse-detection-stabilization-20261210`) by simultaneously eliminating the live `SmartMatcher` cross-product false-link bugs (Bucket A) and the 5k–11k queries/post N+1 storm, missing DB indexes, `schedule_recheck` crash, and 3 live worker blind spots (Bucket B), reaching the Milestone 1 "satisfactory" exit bar before Milestone 2 (ChartEngine + Pulse UI).

## Product Contract

### Live Baseline Evidence (`2026-12-10 10:21–10:45 JST`, `origin/main` = `24dae542`)
- **Bucket A (Accuracy):** 4 of 5 live `runtime_observed` aliases on prod were cross-product false links (safely quarantined at `observed` by `product_aliases`, exposing underlying `SmartMatcher` dossier mis-links):
  - `id 92`: `"Minimax H4"` → `Product 3573 ("MiniMax Code")` via 6h sibling fallback (`finding["brand_id"]=None, category="unknown"` bypassed `looks_like_product_name`).
  - `id 184`: `"ChatGPT"` → `Product 3451 ("MFlashKV")` via podcast roundup `_source_brand_id` leakage (`reported_brand_id="minimax"`) + 6h sibling fallback (`category="other"` bypassed `looks_like_product_name`).
  - `id 185`: `"Minis"` → `Product 3548 ("Gemini")` via 6h sibling fallback on first finding (`minis`), then propagated via `_selected_release_anchors` (`selected release claim`) onto second finding (`Minis`).
  - `id 183`: `"Claude Mythos 5"` → `Product 3767 ("Claude")` via `selected release claim` onto bare-brand umbrella `display_name="Claude"` with no bare-brand or version-token guard.
  - *(Only `id 91`: `"Ember 1.1"` → `Product 3627 ("Muse Ember 1.1")`, `scoped_brand="muse"` was valid.)*
- **Bucket B (Throughput, Indexes & Stability):**
  - Pulse detection drains `~0.6 posts/min` (`16–24` completed/30m, `393,261` pending) vs MRE `~9.5/min`.
  - `process_saved_findings` fires `5,202–11,287` SQL queries and `22–27s` per 1–4 posts; `event_dossier_claims` (`226 MB`) runs `+730,828` index scans and `+4` full seq scans in 45s (`~16,350/sec`); `products` (`116 MB`) still runs `~35` full seq scans/min (`product_lookup_identifiers` expression branches + `_publisher_native_candidates` `FOR UPDATE` + `display_name__iexact`/`repo_id__iexact`).
  - `SmartMatcher.schedule_recheck` (`core/smart_matcher.py:1072-1088`) crashes continuously with `ValueError: immutable job targets changed; register a new job` because it shares `job_key = release-hf-search:<digest>` with `queue_hf_name_search` (`core/product_release_acquisition.py:2329-2344`) while passing `gap_reason="expected_open_weights"` vs `"unresolved_product_identity"`.
  - `recover_due_product_releases` hit `SoftTimeLimitExceeded(110)` live at `10:42:29 JST` in `fair_jobs()` (`recent_captures[:25]` scanning `13.1k` ready jobs against `414k` `collection_scope_runs` and `posts`), and at `10:20:34 JST` inside `_apply_acquisition_integration()`, where `except Exception:` at `L1080` swallowed `SoftTimeLimitExceeded`, incremented retry strikes, and crashed with `TransactionManagementError` on `scope.save()`.
  - `drain_product_release_detections` and `recover_due_product_releases` contend FIFO on `--concurrency=1` `trend-narratives` with zero wakeup coalescing.

### Scope Boundaries
- **TOUCH:**
  - **Unit 1 (Bucket A Precision + Alias Guardrails + `schedule_recheck`):**
    - `core/smart_matcher.py`: fix raw-`finding` `brand_id` context in `identify_description` / `link_sibling_descriptions`; add strict `_is_unnamed_description_for_sibling`; add `record_alias: bool = True` to `link_identified_product` and pass `record_alias=False` on sibling-description links; require branded same-company targets & exclude same-post siblings in `_sibling_anchors` (`exclude_post_id`); block bare-brand umbrella matching & version-token mismatches in `identify_product`; guard `has_dossier and secondary_or_specific` against competing companies; scope `_suffix_brand_candidates` on multi-topic posts; standardize `schedule_recheck` `gap_reason` via compatible existing-target lookup.
    - `core/product_aliases.py`: extract `is_bare_brand_or_company_label`, `_version_number_tokens`, `_model_code_tokens`, add `"code"` to `_VARIANT_QUANT_RE`; enforce bare-brand `product.display_name` rejection and version/model-code parity in `_admit_runtime_alias`, `record_release_claim_alias`, and `_verify_release_claim_alias`.
    - `core/product_release_findings.py`: enforce bare-brand & version-token mismatch rejection in `same_release_names`.
    - `core/smart_identifier.py`: skip non-release/scam/superseded dossiers and sibling-description `pulse-self-identity-v1:` claims in `_selected_release_anchors`.
    - `core/product_release_dossiers.py`: pass `multi_finding = len(findings) > 1` into `_source_brand_id`; restrict Step 1 URL scan and Step 3 single-`PostBrand` text match to the finding's own excerpt/references on multi-finding posts.
    - `core/product_release_acquisition.py`: share compatible `gap_reason` lookup in `queue_hf_name_search` (`not repo`) so both call orders with `schedule_recheck` are idempotent on sealed prod jobs.
  - **Unit 2 (Migration `0255` Concurrent Indexes + N+1 Storm & Scan Elimination):**
    - `core/models.py` & `core/migrations/0255_pulse_detection_stabilization_indexes.py`: 11 online `CREATE INDEX CONCURRENTLY` indexes (`atomic = False`, `SeparateDatabaseAndState`, `pg_try_advisory_lock` + `pg_index`/`pg_stat_progress_create_index` + bounded `55P03` lock-timeout retry, session `lock_timeout='5s'` / `statement_timeout='10min'` restored in `finally`):
      1. `products`: `idx_products_norm_display_name` (exact expression matching `0252` `product_lookup_identifiers` Branch 1)
      2. `products`: `idx_products_norm_repo_id` (exact expression matching `0252` Branch 2 + prefix `LIKE 'ns/%'`)
      3. `event_dossier_claims`: `idx_ed_claim_pulse_name_hash` (`MD5(UPPER(assertion_text)), id` WHERE `scope_key LIKE 'pulse-finding-v1:%' OR scope_key LIKE 'pulse-name-v1:%'`)
      4. `event_dossier_claims`: `idx_ed_claim_rel_offering_hash` (`MD5(UPPER(related_offering_name))` WHERE `reported_relationship_type_id IS NOT NULL AND related_offering_name IS NOT NULL`)
      5. `event_dossier_claims`: `idx_ed_claim_preview_scope` (`scope_key` WHERE `extraction_version = 'pulse-publisher-preview-v1'`)
      6. `event_dossier_claims`: `idx_ed_claim_finding_src_brand` (`event_dossier_source_id, reported_brand_id` WHERE `scope_key LIKE 'pulse-finding-v1:%'`)
      7. `collection_scope_runs`: `idx_rel_integration_due` (`retry_at, run_id, id` WHERE `scope_kind = 'release_integration' AND outcome = 'pending'`)
      8. `collection_scope_runs`: `idx_rel_numeric_proj_due` (`run_id, id` WHERE `scope_kind = 'numeric_projection' AND outcome = 'pending'`)
      9. `collection_jobs`: `idx_rel_acq_ready_uncaptured` (`created_at, id` WHERE `operation = 'release_acquisition' AND mode = 'manual' AND state = 'ready' AND last_success_id IS NULL`)
      10. `product_release_detection_states`: `idx_release_detection_active_due` (`requested_at, post_id` INCLUDE `retry_at` WHERE `(completed_at IS NULL OR completed_at < requested_at) AND attempts < 3`)
      11. `source_subject_mappings`: `idx_ssm_catalog_norm_ident` (exact expression matching `0252` Branch 3)
    - `core/smart_identifier.py`: thread `apply_writers` into `_product_evidence`; short-circuit when authoritative catalog hits exist and `apply_writers=False`; prefilter `_selected_release_anchors` with `MD5(Upper("assertion_text"))`, SQL resolved-only `Exists(...)` when `apply_writers=False`, `select_related("event_dossier_source__event_dossier__current_review")`, and bounded post cap/early conflict exit.
    - `core/smart_matcher.py`: add `_batch_resolved_anchor_products()`, materialize `_sibling_anchors` once (`[:100]` + `current_review` `select_related`), make `link_sibling_descriptions` `O(S)` instead of `O(S × D)`, add `MD5(Upper("assertion_text"))` + early stop in `graded_names()`, reuse `lookup_identifier` results & cache brand/company/dossier-activity lookups per resolution pass.
    - `core/product_identity.py`, `core/publisher_accounts.py`, `core/product_release_dossiers.py`, `core/models.py`, `monitor/classification_persistence.py`, `core/person_identity.py`, `core/product_release_acquisition.py`, `core/release_provider_identity.py`, `core/source_metric_projection.py`, `core/product_release_hf_collection.py`: replace remaining full-scan patterns (`_publisher_native_candidates` driven via `BrandAccount`/`CompanyAccount` + `idx_products_norm_repo_id` prefix, `_materialize_reported_relationships` `MD5(Upper(...))`, `display_name__iexact` via `lookup_product_identifiers`, `repo_id__iexact` → `repo_id`, `handle__iexact` / `normalized_handle__iexact` → `normalized_handle`, batch `_reconcile_same_name_dossiers` profile queries, cache `_reconcile_product_release_events` candidates list).
  - **Unit 3 (P3's 3 Live Worker Blind Spots):**
    - `core/product_release_acquisition.py`: invert `fair_jobs()` to drive from `idx_rel_integration_due` / `idx_rel_numeric_proj_due` / `FRESH_READING_WINDOW` `Post` rows with short bounded `SET LOCAL statement_timeout` transactions and materialized pre-`yield` slices (no open cursor across HTTP); re-raise `SoftTimeLimitExceeded` before `except Exception:` in `_apply_acquisition_integration` and inner integration blocks; chunk `_integrate_acquisition_run()` & `integrate_github_capture()` claim fanout (`max_links=25`) using existing `CollectionScopeRun.cursor` (no strike burned on partial chunks, reset `cursor=None` on new observations); add fail-open Redis wakeup coalescing in `dispatch_detection_drain()` and `dispatch_due_recovery()` (including Redis `SET` aggregation for scoped `dossier_ids`).
    - `monitor/tasks.py`, `monitor/pulse_processing.py`, `core/product_release_detection_queue.py`: re-raise `SoftTimeLimitExceeded` before `except Exception:` in `recover_due_product_releases` and `drain_posts`; clear coalescing tokens at task start and `SPOP` aggregated `dossier_ids`; tune `process_saved_findings` defaults to `limit=20, max_seconds=12` (keeping zero-arg call at `monitor/tasks.py:202`) and `drain_product_release_detections` to `limit=25, max_seconds=15`, with per-post deadline check in `drain_posts`.
  - **Tests:** New `tests/test_pulse_detection_stabilization.py` (M18 end-to-end call-chain tests + real-PG18 `EXPLAIN` + query-count assertions + multi-runner concurrent DDL & `0255` validity verification + all 4 live false-link reproducers + `schedule_recheck` bidirectional idempotency + P3's 3 blind-spot reproducers).
  - **Post-deploy production data hygiene (explicitly in Milestone 1 scope):** Reject the 4 quarantined bad prod `runtime_observed` rows (`92`, `183`, `184`, `185`) via `python manage.py review_product_alias --alias-id ... --action reject` after `24dae542` → Milestone 1 deploy is live.
- **PRESERVE:**
  - Zero new tables, zero retired tables, zero new columns, zero new JSON columns (M19).
  - Zero changes to `core/collection_instructions.py` sealed-job immutability, `config.yaml` harvest/LLM policies, `CycleRunner` 7-call shape (M7/M12), or `render.yaml` service/plan topology.
  - Zero production service pauses/suspensions (M17).
  - All existing legitimate Pulse matching rules (AE5 unnamed sibling descriptions, bare-token brand qualification, suffix promotion, CJK aliases, Pass 2 esoteric pending EDs).
- **NON-GOALS (deferred to Milestones 2–3):**
  - Wiring ChartEngine / P2 Pulse UI (Milestone 2).
  - Draining `13.1k` historical HF queue, `414k` stuck `collection_scope_runs`, `19.3k` old `product_verification_proposals`, `2.3k` `profile_movement_candidates`, disk/RAM upgrades, unrelated crons, unified ops heartbeat (Buckets C & D).

### Schema Review (M19)
- **Tables added:** `0`. **Tables retired:** `0`. **Columns added/modified:** `0`. **JSON columns added:** `0`. **Migrations added:** `1` (`core:0255_pulse_detection_stabilization_indexes`, concurrent indexes only, `atomic = False`).
- **Storage reuse:** Claim-fanout chunk resumption reuses existing `CollectionScopeRun.cursor` (`core/models.py:4000`, `TextField(null=True, blank=True)`), requiring zero schema columns.
- **Grant parity:** Indexes inherit owning table grants; verified unchanged via `tests/test_geolocation_access.py`.

### Concurrency & Resource Guards (M8)
- **Online concurrent DDL (`0255`):** `atomic = False`, `pg_try_advisory_lock` (never blocking `pg_advisory_lock`), `lock_timeout='5s'` with bounded `55P03` retry, `statement_timeout='10min'` restored in `finally`, `pg_index` (`indisvalid`/`indisready`/`indislive`) + `pg_stat_progress_create_index` verification, and multi-runner simulation test. `scripts/render_migrate.py` already coordinates multi-service Render builds with non-blocking `pg_try_advisory_lock(8_675_309)`.
- **Acquisition SQL & claim fanout:** `fair_jobs()` runs short read transactions with `SET LOCAL statement_timeout <= 5000ms` (never held across HTTP); `_integrate_acquisition_run()` caps linked claims per atomic chunk at `25` using `CollectionScopeRun.cursor`; `SoftTimeLimitExceeded` always propagates cleanly without burning retry strikes or corrupting transactions.
- **Worker FIFO & advisory lock (`0x50554C53454944`):** Redis wakeup coalescing caps queued `drain_product_release_detections` and `recover_due_product_releases` tasks to 1 pending wakeup; `process_saved_findings` holds `0x50554C53454944` for at most `12–15s` per turn.

### Definition of Done (M5 / M18)
1. `python manage.py makemigrations --check --dry-run` reports zero schema drift on local PG18 DB `pw_test_pulse_stab_20261210`.
2. New regression suite (`tests/test_pulse_detection_stabilization.py`) has **≥6 M18 end-to-end call-chain tests + ≥8 function / real-PG18 `EXPLAIN` / query-count / concurrent-DDL tests**, all green (`0 skipped`, `0 errors`):
   - All 4 live false links (`Minimax H4 → MiniMax Code`, `ChatGPT → MFlashKV` on multi-topic roundup, `Minis → Gemini`, `Claude Mythos 5 → Claude`) blocked end-to-end through `persist_classified_release_findings` / `resolve_saved_release_finding` / `link_sibling_descriptions`, while positive controls (`Crashtral` AE5, `Ember 1.1` → `Muse Ember 1.1`, `Haiku 5.5` → `Claude Haiku 5.5`, `"混元3"` → `"腾讯混元大模型3"`, `"DeepV4X"` → `"DeepSeek V4"`) remain green.
   - `schedule_recheck` + `queue_hf_name_search` bidirectional idempotency on both `"unresolved_product_identity"` and legacy `"expected_open_weights"` sealed jobs.
   - Real-PG18 `EXPLAIN` verifying index usage on `product_lookup_identifiers` (all branches), `graded_names` / `_selected_release_anchors` (`idx_ed_claim_pulse_name_hash`), `_materialize_reported_relationships` (`idx_ed_claim_rel_offering_hash`), `_sibling_anchors` (`idx_ed_claim_finding_src_brand`), and inverted `fair_jobs()` (`idx_rel_integration_due` / `idx_rel_numeric_proj_due` / `idx_rel_acq_ready_uncaptured`), plus query-count ceiling test proving `process_saved_findings` stays well under `<150` queries/post (down from `5,202–11,287`).
   - Multi-runner `0255` concurrent index test verifying `indisvalid AND indisready AND indislive` and interrupted-invalid-index recovery.
   - `_apply_acquisition_integration` re-raising `SoftTimeLimitExceeded` without incrementing `raw_count` or raising `TransactionManagementError`, and chunked claim fanout resuming across `CollectionScopeRun.cursor`.
   - Redis wakeup coalescing (and fail-open fallback) for `dispatch_detection_drain` and scoped/unscoped `dispatch_due_recovery`.
3. Existing suites green on isolated local PG18 DB `pw_test_pulse_stab_20261210`: `tests/test_ollija`, `tests/test_smart_matcher.py`, `tests/test_smart_identifier.py`, `tests/test_product_aliases_*.py`, `tests/test_product_name_guard.py`, `tests/test_pulse_false_positive_guardrails.py`, `tests/test_goal5c_fresh_intake_repairs.py`, `tests/test_product_release_detection_queue.py`, `tests/test_product_release_acquisition.py`, `tests/test_enrichment_throughput_fixes.py`, `tests/test_pulse_identity_control.py`, `tests/test_hf_release_metric_handoff.py`, `tests/test_pulse_product_handoff_replay.py`, `tests/test_shared_product_resolution.py`, `tests/test_geolocation_access.py`.
4. Exact-commit staging rehearsal verified (`0255` applied cleanly with all 11 indexes `indisvalid=t`, staging web HTTP 200, staging worker healthy) and all staging resources cleanly re-suspended.
5. Fast-forward production deployment verified across all 10 active Render services at exact candidate SHA, all 11 `0255` indexes verified `indisvalid=t` on prod DB, bad prod rows `92`/`183`/`184`/`185` rejected cleanly via `review_product_alias`, and live **Milestone 1 Exit Bar** verified on prod logs + DB:
   - Pulse detection drain rate `>15–20 posts/min` sustained (up from `~0.6/min`) with zero `SoftTimeLimitExceeded` / `TransactionManagementError` / `schedule_recheck` errors;
   - Fresh live `runtime_observed` aliases show clean links with zero cross-model pollution.

## Delivery Exceptions

- **2026-12-10 10:50 JST:** Owner explicitly authorized Milestone 1 (`"1, option 1. to deployment in production"`, `delivery_target: production`, `delivery_selected_by_user: true`, `delivery_route: staged`, `delivery_route_selected_by_user: true`, `staging_transport: commit`). Exact-commit staging transport is used because `origin/staging` (`2e0dbb09`, `feat/repeatable-30d-staging-refresh`) is occupied by an unrelated branch; staging services and DB must be claimed in `docs/brainstorms/2026-12-09-230700-pulse-workstreams-index.md`, verified at exact candidate SHA, and re-suspended afterward. Post-deploy rejection of the 4 quarantined false-link `product_aliases` rows (`92`, `183`, `184`, `185`) via `review_product_alias` is included in this authorized scope.

<!-- BEGIN OLLIJA DELIVERY GUIDE -->
## Ollija Delivery Guide

Generated by `ollija annotate-plan`; do not edit between the markers. Delivery policy lives in `AGENTS.md` under "Plans and delivery". Project facts (host, repository, branches, environments, URLs and blueprints) live in `.ollija/project.yaml`. Record owner exceptions under Delivery Exceptions below.

- Plan: `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/pulse-detection-stabilization-20261210/docs/plans/2026-12-10-015039-fix-pulse-detection-stabilization-20261210-plan.md`
- Branch: `fix/pulse-detection-stabilization-20261210`
- Change: `fix-pulse-detection-stabilization-20261210-2026-12-10-015039`
- Active worktree: `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/pulse-detection-stabilization-20261210`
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
    - From `/Users/fuchitalee/development/pushin-weight-v2`, require `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/pulse-detection-stabilization-20261210` to remain registered, clean, unlocked, and at the verified candidate SHA. If any guard fails, retain it and report the reason.
    - Run `git -C /Users/fuchitalee/development/pushin-weight-v2 worktree remove /Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/pulse-detection-stabilization-20261210` without `--force`.
    - Preserve the local and remote feature branches. Continue final reporting from the authoritative repository root.

Occupied staging: if a staged route finds `staging` in use by an unrelated release while production is authorized, follow the occupied-staging default in `AGENTS.md`.
<!-- END OLLIJA DELIVERY GUIDE -->
