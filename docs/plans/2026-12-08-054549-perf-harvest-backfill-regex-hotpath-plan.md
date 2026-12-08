---
title: Eliminate Harvest and Backfill Regex and Replay Hotpath Overhead - Plan
type: perf
date: 2026-12-08
artifact_contract: ce-unified-plan/v1
product_contract_source: ce-plan-bootstrap
execution: code
ollija:
  change_id: perf-harvest-backfill-regex-hotpath-2026-12-08-054549
  branch: perf/harvest-backfill-regex-hotpath
  workflow: plan
  delivery_target: production
  delivery_selected_by_user: true
  delivery_route: staged
  delivery_route_selected_by_user: true
  staging_transport: commit
---

# Eliminate Harvest and Backfill Regex and Replay Hotpath Overhead - Plan

## Plain-English Summary

Both the 15-minute live X harvester and the historical X post backfiller run through the same shared engine (`CycleRunner`), and production telemetry shows they are spending most of their CPU and writer-lock time recompiling regexes and running no-op background work instead of saving tweets. Every backfill page currently burns ~11.5 seconds rebuilding the keyword regex index, ~16–56 seconds scanning every tweet author's bio against all 1,748 brands (thrashing Python's 512-entry regex cache with 0% hit rate), and up to ~30.6 seconds running post-fetch enrichment/product-release hooks even when `enrichment_limit=0`. Live 15-minute harvesting hits the exact same keyword compile on startup and author-bio scan across ~300 tweets per tick, contributing to 14–15 minute degraded runs that truncate tail calls.

This plan removes those four shared bottlenecks without changing a single search query, brand match, author-affiliation result, cron schedule, or database table. It factors and caches keyword/context regex compilation (`x_monitor/attribution.py`), replaces the uncompiled 1,748-brand bio loop with an exact inverted `BrandReferenceIndex` (`core/profile_snapshots.py`), reuses prebuilt read-only indexes per cycle and per backfill job outside `harvest_writer_lock` (`monitor/cycle.py`, `monitor/backfill_collection.py`), and short-circuits empty-cohort enrichment claims and Pulse background drains on collection-only backfill pages. Completion requires strict differential parity tests against the existing matchers, live-scale benchmarks, and real-PostgreSQL end-to-end call-chain regression nets across both live harvest and backfill. Owner-selected delivery target is `production` after passing staging verification via exact-commit transport (`delivery_target: production`, `delivery_selected_by_user: true`, `delivery_route: staged`, `delivery_route_selected_by_user: true`, `staging_transport: commit`).

---

## Goal Capsule

- **Objective** — Enable 15-minute scheduled X harvest runs to complete cleanly within their slot with wider unlocked gaps and enable historical X post backfills to drain buffered archive pages tens of times faster, without changing attributed brands, affiliation signals, search coverage, or database storage.
- **Means** — Factor and cache shared keyword/context regexes (`KTD1`), replace uncompiled 1,748-brand bio scanning with an exact inverted `BrandReferenceIndex` (`KTD2`), reuse read-only indexes per cycle and lazily outside `harvest_writer_lock` per backfill job (`KTD3`), and skip no-op empty-cohort enrichment and Pulse recovery work on collection-only backfill pages (`KTD4`).
- **Authority** — Owner-authorized delivery to `production` (`delivery_target: production`, `delivery_selected_by_user: true`, `delivery_route: staged`, `delivery_route_selected_by_user: true`, `staging_transport: commit`): staging web (`dep-dcbrg249dcis73enngkg`), bounded live harvest (`job-dcbs7pom7kps73d9spug`, `accepted`), and 5-page backfill replay (`job-dcbsaa3m8hqs73b4s3qg`) passed on `0e4831bcc883`; authorized to merge latest `origin/main`, re-verify locally, fast-forward `origin/main`, observe production deploys on exact candidate SHA, run read-only `harvester-latest-n-health-check`, and remove the canonical linked worktree after verification. Grants no live-cron pause or active backfill cancellation authority; `pushinweight-harvest` (`*/15 * * * *`) and `job-dcbmn18m7kps73cnslhg` remain untouched.
- **Stop conditions** — Stop if any differential parity test finds a single mismatch in brand attribution, contextual alias precedence, profile affiliation signals, or profile movement detection, or if any live scheduled harvest / enrichment-worker product-release hook regresses.
- **Execution profile** — Standard performance refactor on shared harvest/backfill code with strict parity and PostgreSQL end-to-end call-chain regression nets (`M7`, `M18`, `M19`), zero schema migrations, and Ollija-managed `staging` delivery.

---

## Product Contract

### Summary

Eliminate the shared regex-compilation, per-page setup, and collection-only post-fetch bottlenecks across the 15-minute live X harvester and historical X post backfiller while preserving bit-for-bit behavioral parity on brand attribution, author-bio affiliation/movement detection, post persistence, search queries, schedule, and database schema.

### Problem Frame

Live production telemetry from the resumed Dec 5–6 X backfill (`job-dcbmn18m7kps73cnslhg` on `61da4b9c1104`) and concurrent 15-minute scheduled runs (`pushinweight-harvest`, `crn-d9gv94o4n6ts739tqaug`) proved that decoupled archive prefetching eliminated HTTP wait—downloading all 36 remaining Window 1 pages in ~3 minutes—yet each 20-tweet replayed page still held `harvest_writer_lock` for `27.8–98.5 seconds` (`0` HTTP calls, `0` LLM calls):

- `11.4–12.2s` per page in `CycleRunner` startup compiling keyword and context regexes (`1,915 ms` cold on Apple Silicon: `1,066 ms` in `contexts` + `817 ms` in main keywords).
- `15.8–55.7s` per page inside `_persist_items_orm` → `capture_post_profile_snapshot` → `_mentioned_references` scanning 1,748 `Brand` rows (~4,000 handles/aliases) via uncompiled `re.search` calls that overflow Python's 512-slot `re._MAXCACHE` on every single tweet (`0%` hit rate).
- Up to `30.6s` per page inside `_run_post_fetch` on `enrichment_limit=0` collection runs opening an empty-cohort enrichment transaction and running un-gated `PRODUCT_RELEASE_BACKGROUND_ENABLED` work (`enqueue_posts`, `process_saved_findings` with a 20s budget, and Celery `dispatch_due_recovery`) inside `harvest_writer_lock`.

Because live `run_cycle --scheduled` executes the same keyword compile on startup and the same author-bio scan across ~300 tweets per tick (while also calling `build_brand_reference_index()` 20–50+ times per tick), live cycles stretch to 14–15 minutes (`status=degraded`, tail routes hitting `truncated_replay_queued` / `capacity_refused` / `StaleClaim`), leaving only 50–100 second gaps where backfill drains just 1–3 pages per 15-minute slot (~4–5 days for 14 remaining windows).

### Key Decisions

- **Optimize the shared `CycleRunner` / attribution / profile-snapshot core rather than bypassing it for backfill** (`M7` DRY) — fixes both live scheduled harvesting and historical X post backfill in one path without diverging persistence logic. Governs R1, R2, R3, R4, R5.
- **Include per-page index reuse and collection-only post-fetch gating alongside the two regex fixes** (session-settled: user-approved — chosen over fixing only the two regexes: clears the observed ~11.5s per-page startup rebuild and ~30.6s no-op post-fetch stall inside `harvest_writer_lock`). Governs R5, R6, R7.
- **Keep per-tweet ORM upsert logic untouched in this pass** (session-settled: user-approved — chosen over rewriting post/account upserts into bulk SQL: captures the proven CPU/lock wins first with minimal data-integrity risk). Governs R8 and Scope Boundaries (Preserve).

### Requirements

**Keyword and contextual attribution parity & speed**

- R1. Keyword, alias-context, brand-exclusion (`"f1"`), and URL-term matching in `x_monitor/attribution.py` must produce exact match-for-match, order-for-order parity with the current matcher across all active policy tokens, single-brand subsets (preserving longest-literal-first precedence whenever the policy defines contexts, e.g. `"通义千问"` before `"千问"` on `["qwen"]`), `policy=None` legacy callers (preserving caller insertion order and `(re.Pattern | None, dict[str, str])` 2-tuple return shape), East Asian adjoining-character boundaries (`U+2460..U+24FF`, Kana, CJK, Hangul), accented-Latin boundary rejections (`MiMoé` vs `MiMo`), Arabic/Hangul tokens, and regex-vs-literal precedence.
- R2. Cold-cache `compile_keyword_index` over the full active `config/harvest_policy.yaml` token and context catalog must compile at least `12×` faster than the current baseline (`<= 150 ms` on local dev hardware vs `~1,915 ms` baseline) with zero uncompiled regex loops in `matches_brand_exclusion` or `extract_url_keywords`.

**Author-bio brand scanning and profile movement parity & speed**

- R3. Author-bio brand mention detection (`_mentioned_references`), local relationship span extraction (`_reference_mentions` / `_brand_local_relationship`), affiliation signal classification (`classify_affiliation_signals`), and profile movement detection (`record_profile_movement_candidate`) in `core/profile_snapshots.py` must preserve exact match-for-match parity across 1,748+ brands, including overlapping/nested aliases (`"Google"` / `"DeepMind"` / `"Google DeepMind"`, `"腾讯"` / `"腾讯混元"`), strict per-brand source priority (`business_label` > `handle` > `name`), `reference.handles` tie-breaking order, duplicate `brand_id` handling, custom non-`\w` / `@` / uppercase / empty handles, Unicode case-folding edge cases (`U+0345`, `U+0130`, `U+0131`, `U+017F`, `U+212A`), and compatibility with callers passing plain lists/tuples or empty iterables of `BrandReference`.
- R4. Scanning 20 profile observations against 1,748+ `BrandReference` rows must complete without thrashing Python's `re._MAXCACHE` and run at least `100×` faster than the current uncompiled loop (`<= 20 ms` on local dev hardware vs `~2,267 ms` baseline), including profile-movement scans on changed bios.

**Shared index reuse and writer-lock hygiene**

- R5. A single `CycleRunner` instance must build its `BrandReferenceIndex` at most once across all `_persist_items` calls (including Call A staff items, rare-type hits, and backlog replays) while remaining safe for tests that instantiate `CycleRunner.__new__(CycleRunner)` without `__init__`.
- R6. Historical X backfill (`execute_job` and `_drain_historical_rare` in `monitor/backfill_collection.py`) must reuse a per-job read-only cache bundle (planned calls for `x-backfill/v2` scoped under `_brand_scope(scope["brands"])`, compiled brand keyword index, brand search terms, and `BrandReferenceIndex`) hydrated lazily **outside** `harvest_writer_lock` (doing zero build work on `waiting_for_live_writer` / `read_only` / `completed` exits, and hydrating before `harvest_writer_lock` on 0-page rare-handoff resumes), while keeping per-page `XClient.from_env(...)` instantiation so mutable per-cycle counters, `_route_failures`, and `SearchProviderCircuit` state stay fully isolated across pages.

**Collection-only post-fetch fast path and preserved boundaries**

- R7. `_process_enrichment_claim_batch` (plus `_requeue_recent_incomplete_translations` and `claim_enrichment_states`) must return the exact zeroed `counters` shape (preserving `_unclaimed_post_fetch_cohort(kept_posts)` and keeping `CycleRunner._run_post_fetch` invoked) with **zero** SQL queries and **zero** DB transactions when `post_ids` is explicitly empty (`post_ids is not None and not post_ids`), while leaving `post_ids=None` global queue draining unchanged; `_run_post_fetch` must skip the `PRODUCT_RELEASE_BACKGROUND_ENABLED` `enqueue_posts` / `process_saved_findings` / `dispatch_due_recovery` tail **only** on collection-only backfill pages (`_backfill_context` present, `enrichment_limit == 0`, no `enrichment_cohort_ids`, and empty `post_ids`), preserving `_persist_items_orm`'s atomic `enqueue_saved_post` and keeping scheduled harvest, continuous enrichment worker, and backfill enrichment behavior unchanged.
- R8. Zero database schema changes, zero migrations (`M19`), unchanged per-tweet ORM upsert logic in `_persist_items_orm`, zero changes to search queries / call shapes / credit ceilings, zero changes to live cron scheduling, and full backward compatibility for standalone callers (`backfill_account_profile_snapshots`, `backfill_enrichment`, `run_enrichment_worker`, `reattribute.py`, `compressed_classifier.py`, `manage.py backfill`, `post_fetch_smoketest.py`).

### Success Criteria

- Cold-cache `compile_keyword_index` over the full `config/harvest_policy.yaml` catalog drops from `~1,915 ms` to `<= 150 ms` locally, and warm repeated calls hit `< 1 ms`.
- Scanning 20 bios across 1,748 synthetic `BrandReference` rows drops from `~2,267 ms` to `<= 20 ms` locally with `0` mismatches against the reference algorithm on all differential fuzz cases.
- End-to-end PostgreSQL call-chain test of a multi-page `execute_job` replay proves `build_brand_reference_index` and `_build_brand_index` each run at most once outside `harvest_writer_lock`, `_process_enrichment_claim_batch(post_ids=[])` executes `0` SQL queries, and `process_saved_findings` / `dispatch_due_recovery` execute `0` times on collection-only backfill pages even with `PRODUCT_RELEASE_BACKGROUND_ENABLED=True`, while live `CycleRunner.run()` executes `build_brand_reference_index` once across multiple calls and still runs `process_saved_findings` / `dispatch_due_recovery`.

### Scope Boundaries

- **Touch:** `x_monitor/attribution.py`, `core/profile_snapshots.py`, `monitor/cycle.py`, `monitor/enrichment_queue.py`, `monitor/backfill_collection.py`, and new/updated regression tests under `tests/`.
- **Preserve:** `core/models.py` (0 tables added, 0 retired, 0 migrations), `config.yaml`, `config/harvest_policy.yaml`, `monitor/run_lock.py`, `monitor/backfill_prefetch.py`, `monitor/backfill_staging.py`, `monitor/management/commands/run_cycle.py`, `render.yaml`, per-tweet ORM upsert logic in `_persist_items_orm`, live scheduled `pushinweight-harvest` cron, and the currently running Dec 5–6 backfill job (`job-dcbmn18m7kps73cnslhg`).

#### Deferred to Follow-Up Work

- Bulk-SQL optimization of per-tweet `Account` / `Post` / `PostBrand` / `PostEnrichmentState` upserts inside `_persist_items_orm` (evaluate only after post-deploy telemetry measures remaining `apply_seconds` once regex/post-fetch overhead is gone).
- Pre-existing broken test `tests/test_backfill_collection.py::test_page_ledger_reconciles_duplicate_ids_and_every_deterministic_rejection` on `origin/main` (commit `bca0cbf5` reverted its `CycleRunner._plan_calls` monkeypatch while retaining the `match_scheduled_policy=False` fast path); track separately rather than mixing unrelated test repairs into this performance change.
- Optional cache sharing inside legacy `monitor/management/commands/backfill.py` (`--batch`) and passing `router` into `StagingPrefetcher` (`monitor/backfill_staging.py:249`); both automatically inherit U1, U2, and U4 speedups without changing their `XClient.from_env` call-count contracts.
- Re-profiling `execute_job()`'s 2-second live-writer poll overhead (`load_config` / `validate_scope` / `XClient.from_env` before `harvest_writer_lock` check) if log volume or idle CPU warrants cleanup later.
- Deciding whether to cancel and restart `job-dcbmn18m7kps73cnslhg` onto the deployed SHA after this change is implemented, reviewed, and explicitly authorized for production delivery.

### Acceptance Examples

- AE1. Covers R1, R2. **Given** the full `config/harvest_policy.yaml` token and context catalog (232+ tokens, 112 context rules, plus `url_brands` including empty-`url_terms` brands `kuaishou` and `upstage`) plus a corpus covering CJK+Latin adjoining tokens (`MiMo模型`), accented-Latin near-matches (`MiMoé`), Hangul (`업스테이지`), Arabic (`شريحة`), `"f1"` exclusion boundaries, single-brand `["qwen"]` subset (`"通义千问"` vs `"千问"`), and `policy=None` unsorted mixed EA+Latin/regex precedence, **When** both the legacy reference matcher and optimized `compile_keyword_index` / `_keyword_matches` / `matches_brand_exclusion` / `extract_url_keywords` run after clearing both `re.purge()` and `_compile_literal_alternation.cache_clear()`, **Then** every tweet produces identical ordered `MentionRow`s and exclusion decisions, full cold compilation finishes in `<= 150 ms`, and a warm repeated call finishes in `< 1 ms`.
- AE2. Covers R3, R4. **Given** 1,748 `BrandReference` rows including overlapping multi-word aliases (`"Google"`, `"DeepMind"`, `"Google DeepMind"`), overlapping CJK (`"腾讯"`, `"腾讯混元"`), multi-handle tie-breaking (`("minimax_ai", "minimaxagent")` with `"@MiniMaxAgent @MiniMax_AI"`), duplicate `brand_id` entries, non-`\w`/`@`/empty/uppercase handles, and bios containing `U+0345` (`"foo\u0345"`) and Turkish `U+0131` (`"Kısa"`), **When** `_mentioned_references`, `classify_affiliation_signals`, and `record_profile_movement_candidate` run against both the reference implementation and `BrandReferenceIndex`, **Then** outputs match 100% identically (`0` mismatches) and scanning 20 bios takes `<= 20 ms`.
- AE3. Covers R5, R6, R7. **Given** a real PostgreSQL DB with `PRODUCT_RELEASE_BACKGROUND_ENABLED=True` and a 3-page archive-prefetched `execute_job` (plus a 0-page rare-handoff continuation and a multi-call live `CycleRunner.run()`), **When** each executes, **Then** `execute_job` hydrates its read-only cache bundle once **outside** `harvest_writer_lock` (with `plan_calls_for_cycle` scoped under `_brand_scope(scope["brands"])`), replays all 3 pages with isolated per-page `XClient.from_env(...)` instances, executes `0` SQL statements inside `_process_enrichment_claim_batch(post_ids=[])`, records `ProductReleaseDetectionState` via `_persist_items_orm` while calling `process_saved_findings` and `dispatch_due_recovery` `0` times, and live `CycleRunner.run()` builds `BrandReferenceIndex` once across all calls while still invoking `process_saved_findings` and `dispatch_due_recovery`.

---

## Planning Contract

### Key Technical Decisions

- KTD1. **Eliminate repeated `[^\W{allowed}]` Unicode charset compilation in `x_monitor/attribution.py` via `(?-i:...)`, factored Latin alternations, enabled-filtered deduplicated contexts, and precompiled helper patterns.** Verified across all 1,114,112 Python 3.12 code points that `[^\W{allowed}]` has zero differences with vs without `re.IGNORECASE`, and zero code points cross the East Asian (`_is_cjk` / Kana) boundary on case-folding. Wrap the boundary lookarounds in `(?-i:...)` inside `_literal_term_pattern`. In `compile_keyword_index`: (a) filter `contexts` compilation to `brand.nickname in enabled`, deduplicate unique `tuple(rule.any_of)` via a pure `@lru_cache(maxsize=512)` helper `_compile_literal_alternation(terms: tuple[str, ...]) -> re.Pattern[str] | None` (returning `None` when `terms` contains no non-empty literals so empty `url_terms=()` on brands like `kuaishou`/`upstage` never compile `""` to match every URL) that factors non-EA terms into one `(?:...)` group, and gate longest-first sorting on `policy_has_contexts` (whether the full policy defines any context rules) rather than `if contexts:` so single-brand subsets like `["qwen"]` keep longest-first sorting; (b) when length-sorted (`policy_has_contexts`), emit `[EA literals by -len] | [(?-i:LEFT)(?:non-EA literals by -len)(?-i:RIGHT)] | [regexes]` using non-capturing groups (`(?:...)`), and when unsorted (`policy=None`), coalesce only **consecutive** non-EA literals so relative precedence with EA literals and regexes stays exact; (c) precompile `_F1_EXCLUSION_RE` in `matches_brand_exclusion`, use cached `_compile_literal_alternation` (checking `url_pattern is not None and url_pattern.search(path)`) plus an `if not rooted:` short-circuit in `extract_url_keywords`, and cache exact/casefold/precompiled-`regex_keys` lookups on `ContextualKeywordIndex` using `field(..., compare=False, repr=False)` preserving exact → casefold → insertion-ordered `regex_keys` precedence (governs R1, R2).
- KTD2. **Replace per-tweet uncompiled `re.search` loops in `core/profile_snapshots.py` with an immutable, picklable inverted `BrandReferenceIndex` (not a single combined regex).** A single combined `re.finditer` was explicitly rejected because it fails parity on overlapping/nested aliases (`"Google"` / `"DeepMind"` / `"Google DeepMind"`, `"腾讯"` / `"腾讯混元"`) and shared handles. Instead, `build_brand_reference_index()` returns `BrandReferenceIndex` (an immutable `Sequence[BrandReference]` with `__eq__` on `.references` and `__reduce__` via `BrandReferenceIndex.from_references`), containing: `by_brand_id` (last-wins), `badge_handles` (O(1) lookup), `word_handles` (scanned by one `(?<![\w])@([\w]+)(?![\w])` regex) + `other_handles` (precompiled regexes for non-`\w`/`@`/empty handles), single-word ASCII aliases (O(1) set lookup on `\w+` tokens of `text_folded`), multi-word/punctuated ASCII aliases indexed by rarest `\w+` anchor and verified with `str.find` + `_WORD_CHAR_RE` boundaries, symbol-only ASCII aliases, and non-ASCII aliases indexed by first non-ASCII char (`ord >= 128`). Preserve exact per-`ref_idx` `business_label > handle > name` priority, lowest-index `reference.handles` tie-breaking, and duplicate-`brand_id` override rules. For `record_profile_movement_candidate`, extract `\w+` tokens on **unfolded** `text` first (preventing `U+0345` combining-mark fusion), apply the four-character Python 3.12 ASCII-folding translation table (`\u0130`, `\u0131`, `\u017f`, `\u212a`) before `.casefold()` to **both** query tokens and index-side alias/handle `\w+` anchors, index non-ASCII movement aliases/handles by first char with `ord(c) >= 128 and c != "\u0131"` (putting `ı`-only, zero-`\w`, and `\u0131`-containing non-ASCII aliases/handles without another `ord >= 128` char into `always_check_movement`), and verify only candidate `ref_idx`s via `@lru_cache(maxsize=4096)` `_compile_reference_mentions_pattern(tuple(handles), tuple(aliases))`. Replace `tuple(references)` in `classify_affiliation_signals` and `tuple(references or build_brand_reference_index())` in `capture_post_profile_snapshot` with `references is None` + `_ensure_brand_reference_index(references)`, and thread precomputed `mentions` into `_brand_local_relationship` to eliminate double scanning (governs R3, R4).
- KTD3. **Scope all DB-backed caches strictly to a `CycleRunner` instance or a single `execute_job()` invocation—never process-global—and keep per-page `XClient.from_env(...)` isolation.** Process-global DB caches would poison sequential Django pytest tests and serve stale `Brand`/`BrandKeyword` rows across long-running workers. On `CycleRunner`, cache `_profile_brand_references` lazily via `getattr(self, "_profile_brand_references", None) is None` (safe for `CycleRunner.__new__` test harnesses and empty 0-brand indexes) and accept optional private cache kwargs (`_planned_calls`, `_brand_index`, `_brand_search_terms`, `_profile_brand_references`, all defaulting to `None` so existing callers and monkeypatches stay unchanged). In `execute_job()`, introduce a lightweight lazy `_JobReplayCache` hydrated via `.ensure()` **outside** `harvest_writer_lock` on the first yielded page and inside `_drain_historical_rare()` before `harvest_writer_lock` (handling 0-page rare-handoff resumes, computing `enabled_models = _resolve_enabled_models(cfg, list(scope["brands"]) or None)`, and hydrating `_planned_calls` only when `current_policy=True` inside `with _brand_scope(scope["brands"]): plan_calls_for_cycle(cfg)` so brand-subset jobs preserve exact subset-only `unfiltered_handles` and `brand_not_include` regardless of any ambient `X_MONITOR_CYCLE_BRAND_FILTER`). Do **not** shallow-clone `router` or pass `_api_client`: `XClient.from_env(...)` performs zero DB/disk/HTTP I/O (~14 µs) and gives every page clean `_request_log`, `_route_failures`, and `SearchProviderCircuit` instances without coupling to private `XClient` attributes or fake-client test doubles (governs R5, R6).
- KTD4. **Short-circuit explicitly empty `post_ids` enrichment batches with zero SQL and gate `_run_post_fetch`'s Pulse background tail off collection-only backfill pages.** In `_process_enrichment_claim_batch` (plus defensively in `_requeue_recent_incomplete_translations` and `claim_enrichment_states`), return immediately when `selected_post_ids is not None and not selected_post_ids` (never `if not selected_post_ids:`, which would break `post_ids=None` global drains), returning the initialized zeroed `counters` including `_unclaimed_post_fetch_cohort(kept_posts)` while keeping `CycleRunner.run()`'s call to `_run_post_fetch(..., post_ids=[])` intact for `test_backfill_pipeline.py`. In `_run_post_fetch`, resolve `post_ids = kwargs.get("post_ids")` and skip the `PRODUCT_RELEASE_BACKGROUND_ENABLED` tail (`enqueue_posts`, `process_saved_findings`, `dispatch_due_recovery`) only when `self._backfill_context is not None and self._backfill_context.enrichment_limit == 0 and not self._backfill_context.enrichment_cohort_ids and post_ids is not None and not post_ids` (preserving `post_ids=None` global queue drains such as `replay_backlog_only`); `_persist_items_orm` still atomically calls `enqueue_saved_post(post.pk)`, and scheduled harvest, `run_enrichment_worker`, `backfill_enrichment`, and Celery `recover_due_product_releases` continue owning Pulse draining (governs R7).
- KTD5. **Zero schema changes (`M19`).** All four optimizations are strictly in-memory index structures, call-site cache threading, and empty-cohort fast paths over existing `Brand`, `BrandKeyword`, `BrandSearchTerm`, `BrandAccount`, `PostEnrichmentState`, and `ProductReleaseDetectionState` tables; tables added: `0`, tables retired: `0`, migrations added: `0` (governs R8).

### High-Level Technical Design

```mermaid
flowchart TB
  subgraph Live["run_cycle --scheduled (1 CycleRunner / tick)"]
    L1["CycleRunner.run()"] --> L2["_build_brand_index -> factored compile_keyword_index (~69ms cold)"]
    L2 --> L3["18 calls + Call A staff + rare hits -> _persist_items_orm"]
    L3 --> L4["Lazy self._profile_brand_references (1x / cycle)"]
    L4 --> L5["BrandReferenceIndex inverted lookup (~0.1ms / tweet)"]
    L5 --> L6["_run_post_fetch (worker mode / Pulse tail UNCHANGED)"]
  end

  subgraph BF["execute_job (archive prefetch / serial / rare handoff)"]
    B1["Prefetcher captures archives (NO harvest_writer_lock)"] --> B2["First yielded page OR _drain_historical_rare"]
    B2 --> B3["_JobReplayCache.ensure() OUTSIDE harvest_writer_lock"]
    B3 --> B4["Acquire harvest_writer_lock (1 page)"]
    B4 --> B5["CycleRunner(..., cached indexes + isolated XClient.from_env)"]
    B5 --> B6["_persist_items_orm -> BrandReferenceIndex + atomic enqueue_saved_post"]
    B6 --> B7["_run_post_fetch(post_ids=[]): 0 SQL empty-cohort return + skip Pulse tail"]
    B7 --> B8["Check backfill_yield_requested() -> release lock"]
  end
```

### System-Wide Impact & Risks

- **Shared live + backfill attribution/affiliation surface:** Any parity drift in `x_monitor/attribution.py` or `core/profile_snapshots.py` would silently alter brand counts or staff movement signals in production. Mitigated by exhaustive differential fuzz tests across all 232 policy tokens, 1,748+ brands, overlapping aliases, and Python 3.12 Unicode case-folding edge cases (`AE1`, `AE2`), plus post-deploy `harvester-latest-n-health-check` (enrichment-relevant route applies when `monitor/cycle.py` or `x_monitor/attribution.py` changes ship).
- **Test monkeypatch compatibility:** Multiple tests monkeypatch `CycleRunner._plan_calls`, `CycleRunner._run_post_fetch`, `XClient.from_env`, or instantiate `CycleRunner.__new__(CycleRunner)`. Mitigated by defaulting all new `CycleRunner.__init__` cache kwargs to `None`, accessing `_profile_brand_references` via `getattr(..., None) is None`, keeping `_run_post_fetch` called on `post_ids=[]`, and keeping legacy `manage.py backfill` `XClient.from_env` calls intact.
- **No bake-off warranted:** Both major design choices (`BrandReferenceIndex` vs single combined regex, and lazy per-job cache + isolated per-page `XClient.from_env(...)` vs shared/shallow-cloned mutable router) were settled decisively by parity and mutation analysis during research and review; no competing structurally sound alternative remained open.

---

## Implementation Units

### U1. Fast factored keyword, context, exclusion, and URL regex compilation

- **Goal:** Eliminate the `~1,915 ms` local (`~11.5s` Render) cold regex compile stall in `x_monitor/attribution.py` and precompile hot-loop exclusion/URL/match paths while preserving 100% behavioral parity across all policy and legacy callers.
- **Requirements:** R1, R2, R8 (KTD1).
- **Dependencies:** None.
- **Files:**
  - Modify: `x_monitor/attribution.py`
  - Create: `tests/test_harvest_hotpath_perf_parity.py`
- **Approach:**
  1. Update `_literal_term_pattern` to wrap the left/right `[^\W{allowed}]` boundary lookarounds in `(?-i:...)` per KTD1, preserving the exact `_is_cjk`/Kana `east_asian` predicate and `allowed` Unicode range.
  2. Add a pure `@lru_cache(maxsize=512)` helper `_compile_literal_alternation(terms: tuple[str, ...]) -> re.Pattern[str] | None` that returns `None` when `terms` has no non-empty literals, factors all non-EA terms into one `(?:...)` group wrapped once in `(?-i:...)` boundary lookarounds, and preserves EA literal ordering.
  3. In `compile_keyword_index`: filter `contexts` compilation to `brand.nickname in enabled`, compile deduplicated `tuple(rule.any_of)` via `_compile_literal_alternation`, and gate longest-literal-first sorting on `policy_has_contexts` (full policy) rather than `if contexts:` (per R1 and KTD1).
  4. Build the main alternation with non-capturing `(?:...)` groups: emit `[EA literals] | [single factored non-EA group] | [regexes]` when length-sorted (`policy_has_contexts`), and coalesce only **consecutive** non-EA literals when unsorted (`policy=None`), keeping the exact `(re.Pattern | None, dict[str, str])` 2-tuple contract when no contextual metadata applies.
  5. Precompile `_F1_EXCLUSION_RE` at module load in `matches_brand_exclusion`; in `extract_url_keywords`, use `_compile_literal_alternation(tuple(terms))` (checking `url_pattern is not None and url_pattern.search(path)`) and short-circuit `if not rooted:` before scanning `url_terms`; in `_keyword_matches`, cache exact/casefold/precompiled-`regex_keys` structures (via `compare=False, repr=False` fields on `ContextualKeywordIndex`) preserving exact → casefold → insertion-ordered `regex_keys` precedence.
- **Execution note:** Write the differential parity suite against a frozen reference copy of the existing matcher in `tests/test_harvest_hotpath_perf_parity.py` before editing `x_monitor/attribution.py`.
- **Patterns to follow:** Existing `ContextualKeywordIndex` dataclass and `@lru_cache` usage in `x_monitor/compressed_classifier.py`.
- **Test scenarios:**
  - Happy path (`Covers AE1`): Differential parity on all active `config/harvest_policy.yaml` tokens (232+), 112 context rules, and `extract_url_keywords` across all `url_brands` (including empty-`url_terms` brands `kuaishou` and `upstage` on arbitrary HTTP(S) links) across English, Chinese, Japanese, Korean, Arabic, and mixed-script posts (`MiMo模型`, `通义千问`, `업스테이지`, `شريحة`, `Meta Llama`, `Muse Voice`) produces identical `MentionRow` lists.
  - Edge case (`Covers AE1`): Single-brand `enabled={"qwen"}` compiles zero unrelated brand contexts yet still matches `"通义千问"` over `"千问"`; `MiMoé` and `Kimimania` are rejected; `"f1"` exclusion matches `"F1 racing"` and rejects URL fragments like `/f1-guide`.
  - Edge case: `policy=None` unsorted caller passing `("a", "AI", False)` before `("b", "AI模型", False)` still matches `"a"` on `"AI模型"`; caller passing regex `("b1", r"DS[ -]?V\d+", True)` before escaped literal `("b2", "DS-V3", False)` still resolves `"b1"` first; case-variant duplicate keys (`"MiniMax"` / `"minimax"`) and Turkish `İ`/`ı` in escaped literals match legacy behavior; manually constructed `ContextualKeywordIndex` equality and pickling remain intact.
  - Error path: Invalid `is_regex=True` patterns are still skipped with warning without aborting index compilation; empty keyword input still returns `(None, {})`; `_compile_literal_alternation(())` returns `None`.
  - Performance (`Covers AE1`): Cold-cache (`re.purge()` **and** `_compile_literal_alternation.cache_clear()`) `compile_keyword_index` over full `config/harvest_policy.yaml` finishes in `<= 150 ms`, and a subsequent warm repeated call (without clearing caches) finishes in `< 1 ms`.
- **Verification:** `tests/test_extract_body_keywords.py`, `tests/test_attribution.py`, `tests/test_contextual_harvest.py`, `tests/test_contextual_portfolio.py`, `tests/test_meta_search_noise.py`, `tests/test_intent_classifier_v17.py`, and U1 tests in `tests/test_harvest_hotpath_perf_parity.py` pass with 0 failures and 0 skips.

### U2. Exact inverted `BrandReferenceIndex` for author-bio scanning and profile movement

- **Goal:** Eliminate the `~16–56s`/page (and multi-minute live harvest) `re._MAXCACHE` thrashing in `core/profile_snapshots.py` across `_mentioned_references`, `_reference_mentions`, `classify_affiliation_signals`, and `record_profile_movement_candidate` while maintaining 100% parity across 1,748+ brands.
- **Requirements:** R3, R4, R8 (KTD2).
- **Dependencies:** None.
- **Files:**
  - Modify: `core/profile_snapshots.py`
  - Create or modify: `tests/test_harvest_hotpath_perf_parity.py` (coordinate test-file writes if executed in parallel with U1/U4)
- **Approach:**
  1. Introduce immutable, picklable `BrandReferenceIndex(Sequence[BrandReference])` per KTD2 (with `__eq__` on `.references`, `__reduce__`, prebuilt `by_brand_id`, inverted badge/word/other handle maps, single-word/multi-word/symbol/non-ASCII alias indexes, and unfolded-`\w+` + `ı`-safe movement candidate index translating `\u0130`/`\u0131`/`\u017f`/`\u212a` on both index-side alias/handle anchors and query tokens).
  2. Update `build_brand_reference_index()` to return `BrandReferenceIndex` and add `_ensure_brand_reference_index(references)` returning `references` directly when already a `BrandReferenceIndex`.
  3. Rewrite `_mentioned_references` to query `BrandReferenceIndex`, preserving strict `business_label > handle > name` priority, lowest-index `reference.handles` tie-breaking, and duplicate-`brand_id` list-order semantics.
  4. Add `@lru_cache(maxsize=4096)` compiled pattern helper for `_reference_mentions` (coercing `tuple(handles), tuple(aliases)` so list inputs stay hashable), pass precomputed `mentions` from `classify_affiliation_signals` into `_brand_local_relationship` (eliminating duplicate scans), and accelerate `record_profile_movement_candidate` using the movement candidate index verified by `_reference_mentions`.
  5. Remove `tuple(references)` stripping in `classify_affiliation_signals` and change `capture_post_profile_snapshot` to check `if references is None:` instead of truthiness (`references or ...`) so empty `BrandReferenceIndex` instances do not re-query Postgres.
- **Execution note:** Write the 1,748-brand differential fuzz parity + timing benchmark against a frozen reference implementation in `tests/test_harvest_hotpath_perf_parity.py` before modifying `core/profile_snapshots.py`.
- **Patterns to follow:** Existing `BrandReference` frozen dataclass and `classify_affiliation_signals` / `record_profile_movement_candidate` contracts in `core/profile_snapshots.py`.
- **Test scenarios:**
  - Happy path (`Covers AE2`): Differential parity across 1,748+ synthetic `BrandReference`s on multi-brand bios returns identical `_mentioned_references`, `classify_affiliation_signals`, and `record_profile_movement_candidate` outputs.
  - Edge case (`Covers AE2`): Overlapping/nested aliases (`"Google"`, `"DeepMind"`, `"Google DeepMind"` and `"腾讯"`, `"腾讯混元"`), shared handles across brands, multi-handle tie-breaking (`("minimax_ai", "minimaxagent")` with `"@MiniMaxAgent @MiniMax_AI"` picking `"minimax_ai"`), duplicate `brand_id` entries (`business_label` override vs skipped handle/name), and custom `BrandReference` with uppercase, leading `"@"`, `""`, or hyphenated handles or list fields.
  - Edge case (`Covers AE2`): Unicode movement edge cases — `"foo\u0345"` (`U+0345` combining ypogegrammeni) still matches `"foo"`, Turkish `"Kısa"` (`U+0131`) as both alias and custom handle matches `"KISA"` and `"kısa"`, and `\u0130`/`\u017f`/`\u212a` match identically to `re.IGNORECASE`.
  - Edge case: Empty `BrandReferenceIndex` passed explicitly to `capture_post_profile_snapshot(..., references=empty_index)` triggers `0` DB queries to `Brand`/`BrandAccount`; `BrandReferenceIndex` supports `len()`, iteration, indexing, equality, and `pickle.loads(pickle.dumps(...))`.
  - Performance (`Covers AE2`): Building `BrandReferenceIndex` for 1,748 brands takes `<= 50 ms`, scanning 20 bios (plus movement checks) takes `<= 20 ms`, and `re._cache` is not thrashed across repeated calls.
- **Verification:** `tests/test_profile_snapshots.py`, `tests/test_bio_change_personnel.py`, `tests/test_person_identity.py`, and U2 tests in `tests/test_harvest_hotpath_perf_parity.py` pass with 0 failures and 0 skips.

### U3. Per-runner and lazy per-job index reuse with preserved per-page `XClient` isolation

- **Goal:** Eliminate repeated per-call `build_brand_reference_index()` DB+index builds inside live `CycleRunner.run()` (20–50+ → 1 per tick) and eliminate repeated per-page `_plan_calls` / `_build_brand_index` / `_load_brand_search_terms` / `build_brand_reference_index` rebuilds inside `harvest_writer_lock` during `execute_job()` and `_drain_historical_rare()` while keeping per-page `XClient.from_env(...)` state isolation intact.
- **Requirements:** R5, R6, R8 (KTD3).
- **Dependencies:** U1, U2.
- **Files:**
  - Modify: `monitor/cycle.py`
  - Modify: `monitor/backfill_collection.py`
  - Modify: `tests/test_harvest_hotpath_perf_parity.py`
- **Approach:**
  1. In `CycleRunner.__init__` (`monitor/cycle.py`), accept optional private cache kwargs (`_planned_calls=None`, `_brand_index=None`, `_brand_search_terms=None`, `_profile_brand_references=None`) with zero behavior change when omitted.
  2. In `CycleRunner._persist_items_orm`, resolve `profile_brand_references` via `getattr(self, "_profile_brand_references", None)` and store on `self._profile_brand_references` when `None` (handling both `CycleRunner.__new__` and empty 0-brand indexes).
  3. In `CycleRunner._plan_calls()` and `CycleRunner.run()`, reuse `_planned_calls` (still applying per-page `replace(call, query_string=..., query_length=...)` without mutating the cached tuple), `_brand_index`, and `_brand_search_terms` when supplied; leave `XClient.from_env(self.twitterapi_credential_purpose)` per page unchanged so `_request_log`, `_route_failures`, and `SearchProviderCircuit` remain isolated per page.
  4. In `monitor/backfill_collection.py`, add a lazy `_JobReplayCache` with `.ensure()` hydrating `enabled_models = _resolve_enabled_models(cfg, list(scope["brands"]) or None)`, `_planned_calls` only for `current_policy=True` inside `with _brand_scope(scope["brands"]): plan_calls_for_cycle(cfg)` (matching `validate_scope`), `_brand_index`, `_brand_search_terms`, and `_profile_brand_references`.
  5. Call `replay_cache.ensure()` **outside** `harvest_writer_lock` on the first yielded page in `execute_job()` and right before `harvest_writer_lock` inside `_drain_historical_rare()` (when `hit_ids` is non-empty, hoisting `index` and `search_terms` above its `while True` loop and passing `_profile_brand_references` into its `CycleRunner`).
- **Patterns to follow:** Existing `_brand_scope()` / `_cycle_settings()` context managers and `lock_timing` instrumentation in `monitor/backfill_collection.py`.
- **Test scenarios:**
  - Happy path (`Covers AE3`): Multi-call live `CycleRunner.run()` (including Call A staff tweets and rare hits) calls `build_brand_reference_index` exactly once across all `_persist_items_orm` calls.
  - Happy path (`Covers AE3`): Multi-page `execute_job()` (archive prefetch, `x-backfill/v2`) hydrates `_JobReplayCache` once **before** acquiring `harvest_writer_lock` and reuses `_planned_calls` / `_brand_index` / `_brand_search_terms` / `_profile_brand_references` across all 3 pages while each page gets an isolated `XClient.from_env(...)`.
  - Edge case: `CycleRunner.__new__(CycleRunner)` calling `_persist_items` twice (with 0-brand DB and with seeded brands) caches without `AttributeError` and without re-querying on empty index.
  - Edge case: `execute_job()` returning `waiting_for_live_writer` (live lock held, 0 pages applied) does `0` `_JobReplayCache` hydrations; 0-page rare-handoff continuation hydrates once outside `harvest_writer_lock` and does not rebuild indexes inside `_drain_historical_rare`'s `while True` loop.
  - Edge case: Brand-subset `x-backfill/v2` job (`scope["brands"] == ["llama"]`) preserves exact subset-only `PlannedCall.unfiltered_handles` and `brand_not_include` even when `settings.X_MONITOR_CYCLE_BRAND_FILTER` is preset to a different brand before `execute_job()`.
  - Edge case: `scope["brands"] == []` resolves `enabled_models` via `_resolve_enabled_models(cfg, None)`; `x-backfill/v1` (`current_policy=False`) keeps `_planned_calls=None` and preserves distinct per-scope `query_override` isolation.
  - Error path: Missing `BrandKeyword` coverage during lazy hydration still fails loudly (no silent degradation).
- **Verification:** `tests/test_brand_search_terms_hybrid.py`, `tests/test_profile_snapshots.py`, `tests/test_backfill_collection.py -k "not test_page_ledger_reconciles_duplicate_ids_and_every_deterministic_rejection"`, `tests/test_backfill_decoupled_capture.py`, `tests/test_backfill_prefetch.py`, `tests/test_backfill_rare_handoff.py`, `tests/test_backfill_staging.py`, and U3 tests in `tests/test_harvest_hotpath_perf_parity.py` pass.

### U4. Zero-SQL empty-cohort enrichment fast path and collection-only Pulse gate

- **Goal:** Eliminate up to `30.6s`/page of wasted post-fetch DB transactions and global Pulse `process_saved_findings` / Celery `dispatch_due_recovery` work inside `harvest_writer_lock` during `enrichment_limit=0` backfill collection while preserving every live scheduled harvest, enrichment worker, and backfill-enrichment contract.
- **Requirements:** R7, R8 (KTD4).
- **Dependencies:** None (integrates cleanly with U3).
- **Files:**
  - Modify: `monitor/cycle.py`
  - Modify: `monitor/enrichment_queue.py`
  - Create or modify: `tests/test_harvest_hotpath_perf_parity.py` (coordinate test-file writes if executed in parallel with U1/U2)
- **Approach:**
  1. In `CycleRunner._process_enrichment_claim_batch` (`monitor/cycle.py`), immediately after computing `selected_post_ids`, return `counters` when `selected_post_ids is not None and not selected_post_ids` (preserving `_unclaimed_post_fetch_cohort(kept_posts)` and all zeroed `ENRICHMENT_COUNT_KEYS`, and keeping `CycleRunner.run()` calling `_run_post_fetch(..., post_ids=[])`).
  2. Add defensive early returns on `post_ids is not None and not post_ids` in `_requeue_recent_incomplete_translations` (`monitor/cycle.py`) and `claim_enrichment_states` (`monitor/enrichment_queue.py`) so direct callers also execute zero SQL and open zero transactions.
  3. In `CycleRunner._run_post_fetch`, resolve `post_ids = kwargs.get("post_ids")` and compute `collection_only_backfill = (self._backfill_context is not None and self._backfill_context.enrichment_limit == 0 and not self._backfill_context.enrichment_cohort_ids and post_ids is not None and not post_ids)`, skipping the `PRODUCT_RELEASE_BACKGROUND_ENABLED` tail (`enqueue_posts`, `process_saved_findings`, `dispatch_due_recovery`) only when `collection_only_backfill` is `True`.
- **Patterns to follow:** Existing `self.cycle_kind == "scheduled"` guard on `drain_pending_publication_scopes` in `CycleRunner._run_post_fetch` and `EnrichmentClaimBatch` return contract in `monitor/enrichment_queue.py`.
- **Test scenarios:**
  - Happy path (`Covers AE3`): `_process_enrichment_claim_batch(kept_posts, post_ids=[])` executes `0` SQL queries (verified with `django_assert_num_queries(0)`), opens `0` transactions, and returns the exact zeroed `counters` keys plus `inserted_post_ids`.
  - Happy path (`Covers AE3`): With `PRODUCT_RELEASE_BACKGROUND_ENABLED=True`, `execute_job` collection-only page replay still writes `ProductReleaseDetectionState` via `_persist_items_orm`'s `enqueue_saved_post`, still invokes `_run_post_fetch(..., post_ids=[])`, and makes `0` calls to `enqueue_posts`, `process_saved_findings`, and `dispatch_due_recovery`.
  - Edge case: `post_ids=None` on `_process_enrichment_claim_batch`, `_requeue_recent_incomplete_translations`, `claim_enrichment_states`, and `_run_post_fetch` (even with `BackfillContext(..., enrichment_limit=0)`) STILL drains pending global rows and runs the Pulse tail (must NOT short-circuit or trigger `collection_only_backfill`).
  - Edge case: `BackfillContext(..., enrichment_limit=0, enrichment_cohort_ids=["p1"])` or `_run_post_fetch(..., post_ids={"p1"})` does NOT trigger `collection_only_backfill`, and `run_cycle --scheduled`, `run_enrichment_worker`, and `backfill_enrichment` (`_backfill_context=None`) continue running the `PRODUCT_RELEASE_BACKGROUND_ENABLED` tail unchanged.
  - Integration: `replay_rare_type_hits` with `0` kept hits (`post_ids=set()`) routes cleanly through `process_enrichment_batch` and returns exact zeroed counters.
- **Verification:** `tests/test_post_enrichment_queue.py`, `tests/test_product_release_detection_queue.py`, `tests/test_product_release_routing.py`, `tests/test_pulse_queue_brand_target.py`, `tests/test_feed_batch_wait.py`, `tests/test_backfill_pipeline.py`, and U4 tests in `tests/test_harvest_hotpath_perf_parity.py` pass.

### U5. End-to-end PostgreSQL call-chain regression net and latency proof (`M18`)

- **Goal:** Pin the full live-harvest and backfill production call chains together on real PostgreSQL so no caller omits cache threading, breaks parity, or regresses writer-lock hold latency.
- **Requirements:** R1–R8 (KTD1–KTD5).
- **Dependencies:** U1, U2, U3, U4.
- **Files:**
  - Modify: `tests/test_harvest_hotpath_perf_parity.py`
- **Approach:**
  1. Add an end-to-end PostgreSQL call-chain test driving a multi-call live `CycleRunner.run()` (fake XClient returning mixed-script + bio-mention + Call A staff tweets, `PRODUCT_RELEASE_BACKGROUND_ENABLED=True`, `enrichment.mode="worker"`) asserting: exact attributed `PostBrand` / `AccountProfileSnapshot` / `PersonBrandAffiliation` / `PersonBrandAffiliationEvidence` / `ProductReleaseDetectionState` rows, `build_brand_reference_index` called exactly once, `compile_keyword_index` called once, and `process_saved_findings` / `dispatch_due_recovery` still invoked.
  2. Add an end-to-end PostgreSQL call-chain test driving `execute_job()` (decoupled archive prefetch across 3 pages + `PRODUCT_RELEASE_BACKGROUND_ENABLED=True` + 1,748 seeded/mocked `BrandReference` rows) asserting: `replay_cache` hydrates once outside `harvest_writer_lock`, `lock_timing["apply_seconds"]` reflects fast replay without redundant index compilation or Pulse stalls, `ProductReleaseDetectionState` rows exist for persisted posts, and `process_saved_findings` / `dispatch_due_recovery` / `claim_enrichment_states` execute `0` times.
  3. Verify `makemigrations --check --dry-run`, `manage.py check`, `ruff check`, existing query-byte length guards (`tests/test_contextual_harvest.py::test_selected_layout_and_bound_lengths`, `tests/test_harvest_query_exhibit.py`, `tests/test_cycle_query_length_guard.py`), and `tests/ollija`.
- **Patterns to follow:** Real PostgreSQL fixtures (`pytest.mark.requires_postgres`, `pytest.mark.django_db(transaction=True)`) in `tests/test_backfill_decoupled_capture.py` and `tests/test_cycle_regression_net.py`.
- **Test scenarios:**
  - Integration (`Covers AE3`): Full live `CycleRunner.run()` call chain on real PostgreSQL verifies exact DB artifacts, 1× index build, and preserved Pulse tail.
  - Integration (`Covers AE3`): Full 3-page decoupled `execute_job()` call chain on real PostgreSQL verifies outside-lock cache hydration, 0-SQL empty enrichment fast path, skipped Pulse tail, per-page `XClient` isolation, and exact post/receipt/observation parity.
- **Verification:** Full Verification Contract runs green on a fresh branch-specific local PostgreSQL test database with executed/skipped/error counts explicitly reported (`0` unexpected skips).

---

## Verification Contract

Run against a small, empty branch-specific local PostgreSQL test database (per `AGENTS.md` "Local PostgreSQL test databases" — never production or the permanent shared test DB), created from this branch's migrations and dropped after verification:

| Check | Command / Scope | Expected Outcome |
|---|---|---|
| New parity, benchmark & call-chain suite | `pytest --basetemp=$HOME/.cache/pw-pytest-hotpath tests/test_harvest_hotpath_perf_parity.py` | 100% pass, 0 skipped; 0 differential mismatches on attribution (including full-policy `extract_url_keywords`) & 1,748-brand bio/movement fuzzing; cold compile (`re.purge()` + `_compile_literal_alternation.cache_clear()`) `<= 150 ms`; warm compile `< 1 ms`; 20-bio scan `<= 20 ms` |
| Attribution & query-length guard unit suites | `pytest --basetemp=$HOME/.cache/pw-pytest-hotpath tests/test_extract_body_keywords.py tests/test_attribution.py tests/test_contextual_harvest.py tests/test_contextual_portfolio.py tests/test_meta_search_noise.py tests/test_intent_classifier_v17.py tests/test_harvest_query_diff.py tests/test_harvest_query_exhibit.py tests/test_cycle_query_length_guard.py` | 100% pass, 0 skipped; search queries and UTF-8 byte lengths unchanged |
| Profile snapshot, cycle, enrichment & Pulse PostgreSQL suites | `pytest --basetemp=$HOME/.cache/pw-pytest-hotpath tests/test_brand_search_terms_hybrid.py tests/test_contextual_harvest_postgres.py tests/test_profile_snapshots.py tests/test_bio_change_personnel.py tests/test_person_identity.py tests/test_post_enrichment_queue.py tests/test_product_release_detection_queue.py tests/test_product_release_routing.py tests/test_pulse_queue_brand_target.py tests/test_feed_batch_wait.py tests/test_cycle_regression_net.py tests/test_cycle_error_counters.py tests/test_call_a_role_routing.py` | 100% pass, 0 unexpected skips (explicitly report executed/skipped/error counts) |
| Backfill PostgreSQL suites | `pytest --basetemp=$HOME/.cache/pw-pytest-hotpath tests/test_backfill_pipeline.py tests/test_backfill_decoupled_capture.py tests/test_backfill_prefetch.py tests/test_backfill_prefetch_transport.py tests/test_backfill_campaign.py tests/test_backfill_staging.py tests/test_backfill_staging_retry.py tests/test_backfill_rare_handoff.py tests/test_backfill_resources.py tests/test_cycle_run_lock.py tests/test_run_backfill_command.py && pytest --basetemp=$HOME/.cache/pw-pytest-hotpath tests/test_backfill_collection.py -k "not test_page_ledger_reconciles_duplicate_ids_and_every_deterministic_rejection"` | 100% pass, 0 unexpected skips; explicitly report the single pre-existing broken test excluded from `test_backfill_collection.py` |
| Lint, migration & Django check | `ruff check x_monitor/attribution.py core/profile_snapshots.py monitor/cycle.py monitor/enrichment_queue.py monitor/backfill_collection.py tests/test_harvest_hotpath_perf_parity.py && python manage.py makemigrations --check --dry-run && python manage.py check` | `All checks passed!`, `No changes detected` (`0` migrations), `0` system issues |
| Ollija focused checks | `pytest --basetemp=$HOME/.cache/pw-pytest-hotpath tests/ollija` | 100% pass |
| Post-deploy persisted health check (when authorized for delivery) | Read-only `harvester-latest-n-health-check` (**enrichment-relevant route** applies because `monitor/cycle.py` and `x_monitor/attribution.py` change; no writes, no provider calls, no cron pause) | Recorded before-and-after persisted health evidence plus post-deploy `HARVEST_SUMMARY` runtime comparison |

---

## Definition of Done

- Implementation Units U1–U5 are implemented cleanly with zero schema migrations (`0` tables added/retired) and zero edits to `config.yaml`, `config/harvest_policy.yaml`, or search queries.
- All differential parity pins (U1 attribution + U2 1,748-brand profile/movement) pass with `0` mismatches, and all three local latency thresholds (`<= 150 ms` true cold keyword compile after `re.purge()` + `_compile_literal_alternation.cache_clear()`, `< 1 ms` warm repeated compile, `<= 20 ms` 20-bio scan) pass.
- End-to-end PostgreSQL call-chain pins (`M18`) prove single-build `BrandReferenceIndex` on live `CycleRunner.run()`, outside-lock lazy cache hydration (with `_brand_scope` on `plan_calls_for_cycle`) and per-page `XClient.from_env(...)` isolation on `execute_job()` / `_drain_historical_rare()`, `0` SQL on empty `post_ids=[]` enrichment batches, and `0` Pulse tail calls on collection-only backfill while keeping scheduled harvest and enrichment workers unchanged.
- Full Verification Contract passes on a fresh branch-specific PostgreSQL database with executed/skipped/error counts explicitly reported (`skips != green`), and any abandoned/experimental scratch code is removed from the diff.
- `ollija annotate-plan <plan-path> --check` passes, staging verification passed on `0e4831bcc883`, `origin/main` fast-forwards to the exact candidate SHA, `pushinweight-web` and `pushinweight-harvest` deploy that exact SHA without interrupting scheduled harvesting, read-only `harvester-latest-n-health-check` is recorded, and the canonical linked worktree is cleanly removed as the final filesystem action.

---

## Delivery Exceptions

- `2026-12-08 JST` — Owner explicitly selected `staging_transport: commit` (`delivery_route_selected_by_user: true`) because `origin/staging` is occupied by `feat/g2-chatter-integration-20261119` (`fa85d9d3`), and authorized staging web deploy, bounded live harvest (`B1`, `accepted`), and 5-page backfill replay on `0e4831bcc883`, followed by explicit owner authorization to promote to production (`2026-12-08 18:11 JST`).

<!-- BEGIN OLLIJA DELIVERY GUIDE -->
## Ollija Delivery Guide

Generated by `ollija annotate-plan`; do not edit between the markers. Delivery policy lives in `AGENTS.md` under "Plans and delivery". Project facts (host, repository, branches, environments, URLs and blueprints) live in `.ollija/project.yaml`. Record owner exceptions under Delivery Exceptions below.

- Plan: `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/perf/harvest-backfill-regex-hotpath/docs/plans/2026-12-08-054549-perf-harvest-backfill-regex-hotpath-plan.md`
- Branch: `perf/harvest-backfill-regex-hotpath`
- Change: `perf-harvest-backfill-regex-hotpath-2026-12-08-054549`
- Active worktree: `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/perf/harvest-backfill-regex-hotpath`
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
    - From `/Users/fuchitalee/development/pushin-weight-v2`, require `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/perf/harvest-backfill-regex-hotpath` to remain registered, clean, unlocked, and at the verified candidate SHA. If any guard fails, retain it and report the reason.
    - Run `git -C /Users/fuchitalee/development/pushin-weight-v2 worktree remove /Users/fuchitalee/development/pushin-weight-v2/.worktrees/perf/harvest-backfill-regex-hotpath` without `--force`.
    - Preserve the local and remote feature branches. Continue final reporting from the authoritative repository root.

Occupied staging: if a staged route finds `staging` in use by an unrelated release while production is authorized, follow the occupied-staging default in `AGENTS.md`.
<!-- END OLLIJA DELIVERY GUIDE -->
