---
title: Milestone 2 Phase 2A — ChartEngine Metric Handoff & Path 2 Serving Plan
artifact_contract: ce-unified-plan/v1
artifact_readiness: implementation-ready
product_contract_source: ollija-annotate-plan
execution: code
ollija:
  change_id: feat-chartengine-metric-handoff-20261210-2026-12-10-061321
  branch: feat/chartengine-metric-handoff-20261210
  workflow: plan
  delivery_target: production
  delivery_selected_by_user: true
---

# Goal

Unblock `ChartEngine` under **Path 2** so real production `metric_values` (`986,680` existing observed rows across Hugging Face, Arena, GitHub, OpenRouter, and OpenCode) plus verified X product mentions actually render on Pulse release charts — without breaking strict prediction-readiness invariants, read-only serving-role safety, or database performance — while simultaneously repairing the official `catalog -> metric` pipeline so ongoing collection and projection stay healthy.

## Plain-English Summary

- **Goal and why it matters:** Production already has nearly one million observed `metric_values` rows, yet almost every Pulse release chart shows blank external metric series because `ChartEngine` requires a strict `purpose="metric"` mapping row before it will look at stored data, and the background job that creates those rows (`collect_due_release_metrics`) is disabled by a missing environment flag on `pushinweight-headlines` plus several reader/metadata bugs. Under **Path 2**, we do both: (1) let `ChartEngine` read directly from verified catalog links and Hugging Face `products.repo_id` (read-only, with strict 1:1 ownership guards so shared repos or ambiguous models never leak across products), and (2) fix and activate the official collection, promotion, and projection pipeline going forward.
- **Scope:** Phase 2A covers the backend data handoff, `ChartEngine` reader fixes, X discussion + `product_aliases` wiring, OpenRouter's broken hourly projection (`1,049` consecutive failures), and moving the Pulse chart cache from a per-container file lock (which blocks multi-card feeds with HTTP 429 errors) to shared Redis (`pushinweight-prepared-readers`) with per-product locks. Phase 2B (shipping the new P2 Pulse UI grid/detail layout) stays separate on top of these clean APIs.
- **Approach:** Five focused code units inside `.worktrees/feat/chartengine-metric-handoff-20261210` with **zero database schema changes and zero migrations** (confirmed live on production that the existing partial index `idx_obs_native_chart` serves our fallback query as a sub-millisecond `Index Only Scan` on the `1.69 GB` `collection_observations` table as long as we keep exact-case `source_identifier` lookups).
- **Completion checks:** Full local PostgreSQL 18 test suite (including a dedicated regression net for every Path 2 guard, v1/v2 metric definition compatibility, `brand_id=None` X discussion, `product_aliases` inclusion, OpenRouter legacy-NULL projection adoption, shared Redis per-product caching, `pushinweight_web_serving` `SELECT`-only proof, and real `EXPLAIN` index verification). No staging/production deployment runs until you approve the plan and pick a delivery target.
- **Important risks and open choices:** Four product choices are called out at the end of this plan (Days 0–6 display behavior, whether comparison overlays enter Milestone 2 or wait, whether `gdpx`/`hf:likes`/`agent`+`harness` enter Phase 2A or wait, and which delivery target you want once approved).

## Product Contract

### User-Visible & API Contract

1. **Immediate Metric Coverage on Single-Product Charts (`/api/single-brand-chart/?release=<dossier_id>` and `build_single_brand_chart(..., history_mode="hindsight")`):**
   - Existing `purpose="metric"` mappings remain the primary source of truth when present and current.
   - When a product has **no** eligible `purpose="metric"` mapping for a supported source (`hf`, `github`, `openrouter`, `arena`, `opencode`), `hindsight` mode falls back (strictly read-only, zero DB writes) to:
     - **Reviewed `purpose="catalog"` mapping** on `source_subject_mappings` passing `dedicated_product_mapping(mapping)` + `qualified_catalog_ownership(mapping.publisher_account, mapping.subject)` + non-empty `reviewed_by` and `evidence_url` + unique 1:1 subject/native-ID ownership (never allowing shared `family_repository` / `implementation` GitHub repos or multi-product native IDs).
     - **Attested `products.repo_id` (HF only)** when `product.repo_id` is non-empty, `product.hf_type == "model"`, `product.private is not True`, `product.disabled is not True`, and `repo_id` maps uniquely to this single `Product` (case-insensitively across `products.repo_id` and not conflicting with another product's `SourceSubjectMapping` for `hf`).
   - All fallback points preserve full provenance in `evidence` (`value_id`, `observation_id`, `mapping_id: None`, `identity_mapping_id` for reviewed catalog fallback or `identity_basis: "product_repo_id"` + `product_repo_id` for HF `repo_id` fallback) and obey `request.cutoff`, source `use_policy` (`enforce_use`), and revision-conflict checks.
   - Strict mode (`history_mode="strict"`) remains unchanged (only pinned `purpose="metric"` contracts).
2. **Accurate Multi-Source Reading (Bug Fixes in `_unmapped_exact_values`):**
   - Dedicated `github` repositories are read from unmapped `metric_values` (`stars`, `forks`, `open_issues`, `subscribers`, `repository_size_kb`, `asset_downloads`, `asset_size_bytes`).
   - `SourceMetric` v1 vs. v2 semantic equivalence: matching checks semantic measurement fields (`source`, `metric_key`, `measurement_kind`, `unit`, `value_kind`, `quantity_form`, `window_mode`, `window_amount`, `window_unit`, `window_duration_basis`, `window_alignment`, `source_timezone`) rather than rejecting identical v1/v2 definitions over `id`/`version`/`required` differences.
   - HF `collection_observations` queries always target `source_subject_kind="repository"` (matching `native_rows("hf", ...)` in `core/benchmark_metric_store.py:289` and `idx_obs_native_chart`) using exact-case `source_identifier` (or `source_identifier__in` over `[mapping.external_identifier, product.repo_id]` when both exist) so PostgreSQL uses `idx_obs_native_chart` without ever scanning `collection_observations`.
   - Distinct diagnostic statuses replace generic `"mapping_unavailable"` when a line is unavailable (`no_catalog_mapping`, `non_dedicated_mapping`, `unapproved_release_draft`, `source_use_not_permitted`, `mapping_ambiguous`, `source_mapping_limit_exceeded`).
3. **Complete X Discussion & Alias Coverage:**
   - `_single_brand_discussion()` no longer returns early before computing `discussion:product_posts` when `product.brand_id is None`; it includes verified `PostBrandProduct` rows with `brand_id="_unattributed"` and `PostSubjectAttribution` direct mentions even when the product has no brand.
   - `discussion:product_posts` incorporates confirmed and corroborated `ProductAlias` names from `core/product_aliases.py` (`product_aliases_for_product(product.pk, min_trust="corroborated")`) alongside `core/product_preview_names.py`, honoring `request.cutoff` and brand compatibility.
   - `monitor/pulse_views.py` aligns `can_open_chart` with `resolve_pulse_chart_release()` eligibility so pending-identity dossiers without a chartable product do not expose dead links that return HTTP 400.
4. **Live Pipeline Activation & OpenRouter Projection Recovery:**
   - `render.yaml` adds `BENCHMARK_COLLECTION_ENABLED: "true"` to `pushinweight-headlines` (and live Render env activation is listed as a required post-deploy step if deployed to production) so `collect_due_release_metrics()` runs live collection instead of exiting in `identity_only` mode.
   - `_catalog_recipe()` in `core/release_chart_collection.py` handles catalog mappings written by `core/collection_matching.py` cleanly when unambiguous (e.g., Arena default `text`/`overall` when `source_fields` is absent, unambiguous OpenCode paths, and HF repo records without requiring manual `release_endpoint` JSON when catalog ownership is already verified).
   - `commit_prepared_rows()` in `core/benchmark_metric_store.py` fixes OpenRouter job `8ea31514-c857-4998-b386-da3d3b42e772` (`1,049` consecutive hourly failures) by adopting pre-migration `NULL` timing-provenance metadata (`window_start_basis`, `window_end_basis`, `as_of_basis`, `*_unknown_reason`) on otherwise byte-for-byte identical existing `MetricValue` rows (matching the existing `projection_kind IS NULL` adoption pattern at `core/benchmark_metric_store.py:905–912`) while keeping strict immutability on numeric values, timestamps, windows, and any non-null provenance conflict.
5. **Multi-Card Feed Readiness (Shared Redis Chart Cache & Per-Product Lock):**
   - `monitor/single_brand_chart.py` uses shared Redis (`PREPARED_READER_CACHE_URL` / `pushinweight-prepared-readers`, fail-open to local `caches["chartengine"]` when unset or unreachable) for cached chart JSON and per-product build locks/cooldowns instead of a process-global `_CHART_BUILD_LOCK` + global `_LAST_BUILD_FINISHED` 3-second cooldown across all products.
   - `_cached_chart()` validates catalog-mapping states for fallback-sourced charts as well as `purpose="metric"` states, and `_metric_cache_version()` reflects unmapped observations via `idx_obs_native_chart` when fallback identities exist.

### Schema-First & Prediction-Readiness Verification (`AGENTS.md` / `CONCEPTS.md` / `CE-D4`)

- **Tables added:** `0`
- **Tables retired:** `0`
- **Columns / JSON fields added:** `0`
- **Migrations:** `0` (does not claim migration `0258`; zero overlap with C1's `0256`–`0257`).
- **Why zero new storage:**
  - Observed series already live in `metric_values` + `collection_observations` (`idx_obs_native_chart` verified live on `pushinweight-db-shadow`: `Index Only Scan`, cost `0.42..1.63`).
  - Product identities already live in `products`, `source_subject_mappings`, and `product_aliases` / `product_lookup_identifiers`.
  - Observed charts are ephemeral derived reads behind a 300-second shared Redis TTL (`CE-D4` / `CE-R8`); permanent saved chart/projection tables belong exclusively to Milestone 3 (Predictions) and must never be mixed into `metric_values`.
- **Serving-role invariant:** Every code path reachable from `/api/single-brand-chart/` and `build_single_brand_chart()` runs inside `SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY` and requires only `SELECT` privileges already granted to `pushinweight_web_serving`.

---

## Live Production Evidence Baseline (`2026-12-10 15:00–15:20 JST`)

Verified read-only on `pushinweight-db-shadow`:

- **`metric_values` inventory:** `986,680` rows (`hf` `557k` / `2,281` IDs; `arena` `286k` / `760` IDs; `github` `75k` / `158` IDs; `openrouter` `55k` / `471` IDs; `opencode` `9.5k` / `2` IDs; `gdpx` `3.5k` / `30` IDs). `967,471` (`98.1%`) have `collection_observations.mapping_id IS NULL`.
- **Immediate Path 2 match yield waiting in prod DB:**
  - `2,257 / 2,281` (`99.0%`) HF repos in `metric_values` already match `products.repo_id`.
  - `purpose="catalog"` reviewed mappings with `publisher_account_key IS NOT NULL`: `arena` (`176`, all dedicated, only `2` have `release_endpoint`), `openrouter` (`120` `rankings_permaslug` + `8` `catalog_id`, all dedicated), `opencode` (`83`, all dedicated, only `9` have `endpoint_path`), `github` (`60` total, **`31` dedicated**, `29` non-dedicated — proving the dedicated guard is critical), `hf` (`31` `repository`/`model` + `4` `model`/`repo_id`, all dedicated).
  - Recent 30-day Pulse dossiers (`1,930` dossiers / `726` products): only `4` currently have `purpose="metric"`, vs. `84` with `products.repo_id` (`21x`) and `59` with reviewed `purpose="catalog"` (`15x`).
- **`metrics` v1 vs. v2 diff:** `hf:downloads` (`id=1` v1 `required=t` vs `id=33` v2 `required=f`), `hf:downloads_all_time` (`id=2` v1 vs `id=15` v2), and `arena:rating_lower/rating_upper/vote_count` (`id=10,11,12` v1 vs `id=16,17,18` v2) have **identical** measurement semantics (`measurement_kind`, `quantity_form`, `window_mode`, `window_amount`, `window_duration_basis`, `window_alignment`) — differing only on `id`, `version`, and `required`.
- **OpenRouter hourly failure (`8ea31514`):** `37,433` pre-migration OpenRouter `metric_values` rows have `window_start_basis IS NULL` and `window_end_basis IS NULL`, while `17,879` newer rows have `"adapter_supplied"`. `commit_prepared_rows()` (`core/benchmark_metric_store.py:935–938`) compares `None == "adapter_supplied"` on snapshot reuse and aborts the run.
- **`collection_observations` index check:** Table size `1,686 MB` (`~4.43M` rows). `idx_obs_native_chart` is `btree (source_identifier, source_subject_kind, id) WHERE mapping_id IS NULL AND source_subject_kind IN ('model', 'repository')`. Exact-case `source_identifier = ...` executes as `Index Only Scan` (cost `0.42..1.63`), whereas `LOWER(source_identifier)` / `iexact` times out (>5s).

---

## Implementation Plan (5 Units)

All code edits take place inside the canonical worktree:
`/Users/fuchitalee/development/pushin-weight-v2/.worktrees/feat/chartengine-metric-handoff-20261210`

### Unit 1 — Path 2 Read-Only Fallback & `_unmapped_exact_values()` Fixes

**Files:**
- `core/chart_engine.py`
- `core/collection_identity.py`

**Concrete Changes:**
1. **Semantic `SourceMetric` equivalence helper** (`core/chart_engine.py`):
   - Add `_semantic_definition_signature(snapshot_or_metric)` extracting the semantic measurement contract (`source`, `metric_key`, `measurement_kind`, `unit`, `value_kind`, `quantity_form`, `window_mode`, `window_amount`, `window_unit`, `window_duration_basis`, `window_alignment`, `source_timezone`) and excluding `id`, `version`, and `required`.
   - Use it in `_unmapped_exact_values()` (`L1224–1228`) instead of `definition_snapshot(definition) != frozen` so v1 unmapped rows (`hf:downloads`, `arena:rating_lower/upper/vote_count`, etc.) are admitted cleanly instead of dropped or marked `conflict`, while truly incompatible definitions (different unit, window mode, or window amount) are still rejected.
2. **Enable dedicated `github` + exact-index HF observation lookups in `_unmapped_exact_values()`** (`core/chart_engine.py:1050–1242`):
   - Allow `source in {"hf", "github", "openrouter", "opencode", "arena"}`.
   - Support reading from a lightweight read-only identity descriptor (covering either a `purpose="metric"` mapping, a reviewed `purpose="catalog"` mapping, or an attested `products.repo_id` HF identity).
   - Map observation `source_subject_kind` accurately per source (`"repository"` for `hf` and `github`; `"model"` for `arena`, `openrouter`, `opencode`) — ensuring HF `source_subject_kind="model"` catalog rows and `products.repo_id` still match `collection_observations.source_subject_kind="repository"` and hit `idx_obs_native_chart`.
   - Query `observation__source_identifier__in=exact_identifiers` (never `iexact` / `LOWER`) where `exact_identifiers` is `[mapping.external_identifier]` (plus `product.repo_id` for HF when distinct and case-equivalent), guaranteeing PostgreSQL `idx_obs_native_chart` usage.
   - For `github`, require `dedicated_product_mapping(mapping)` (or explicit dedicated role) before reading any unmapped `metric_values`.
   - When reading without a `purpose="metric"` contract (fallback path), resolve the canonical `SourceMetric` definition from `SourceMetric.objects.filter(source_id=source, metric_key=key)` (verifying all versions share one semantic signature, or failing closed if divergent) and enforce `enforce_use(data_source, "public_charts")` / `source.enabled` (honoring `source_use_override` consistently with mapped metrics).
3. **Guarded read-only Path 2 fallback in `build_single_brand_chart()`** (`core/chart_engine.py:1546–1660`, `core/collection_identity.py`):
   - Only when `request.history_mode == "hindsight"` and `candidates[(source, key)]` is empty (no eligible `purpose="metric"` mapping for `(source, key)`):
     - **Fallback Tier 1 — Reviewed `purpose="catalog"` mapping:** Query `SourceSubjectMapping(purpose="catalog", source_id=source, source__enabled=True, subject__subject_kind="product", subject__product_id=product.product_key)` constrained to allowed identifier scopes (`RELEASE_IDENTIFIER_SCOPES` + `hf:repo_id` + `openrouter:catalog_id` when unambiguous). Require:
       - `dedicated_product_mapping(mapping)` is `True`,
       - `mapping.reviewed_by.strip()` and `mapping.evidence_url.strip()` are non-empty,
       - `mapping.publisher_account_id` is set and `qualified_catalog_ownership(mapping.publisher_account, mapping.subject)` is `True`,
       - `source != "arena"` has exactly `1` qualifying catalog mapping for this product+source (otherwise emit `"mapping_ambiguous"`),
       - No other `MeasurementSubject` shares `(source_id, normalized_identifier)` unless the observation explicitly links `product_id=product.pk` (existing `identity_ambiguous` guard in `_unmapped_exact_values` preserved).
     - **Fallback Tier 2 — Attested `products.repo_id` (HF only, when neither `purpose="metric"` nor `purpose="catalog"` exists):** Require:
       - `product.repo_id` is non-empty (`org/model` shape), `product.hf_type == "model"`, `product.private is not True`, `product.disabled is not True`,
       - `DataSource("hf").enabled` is `True` and `use_policy` allows public charts,
       - Unique across `Product` (`Product.objects.filter(repo_id__iexact=product.repo_id).exclude(pk=product.pk)` does not exist — using `Collate("repo_id", "C")` or bounded index check; verify index on `products.repo_id` first!),
       - Not mapped to a different subject in `SourceSubjectMapping(source_id="hf", normalized_identifier=product.repo_id.casefold())`.
   - Record catalog fallback state tokens in `result["_release_catalog_states"]` (keyed distinctly, e.g., `catalog:<uuid>` / `repo:<repo_id>`) so `_cached_chart()` invalidates immediately if a catalog mapping is revoked or transferred.
4. **Explicit unavailability diagnostics** (`core/chart_engine.py:1546–1591`):
   - Track why a source had zero usable candidates instead of collapsing everything to `"mapping_unavailable"`:
     - `"unapproved_release_draft"` (only draft metric mapping existed and was filtered),
     - `"non_dedicated_mapping"` (e.g., GitHub `family_repository` / `implementation` mapping rejected),
     - `"source_use_not_permitted"` (source disabled or policy disallows charts),
     - `"mapping_ambiguous"` (multiple conflicting mappings or duplicate `repo_id`),
     - `"source_mapping_limit_exceeded"` (existing >100 guard),
     - `"no_catalog_mapping"` (genuinely unmapped product/source).
   - Keep backward-compatible payload structure (`status` field on each line) and update affected tests cleanly.

### Unit 2 — X Discussion (`brand_id=None`) & P1 `product_aliases` Wiring + Pulse Chart Eligibility

**Files:**
- `core/chart_engine.py`
- `monitor/pulse_views.py`
- `core/pulse_readers.py` (only if `can_open_chart` needs one extra read-only field already available on the row)

**Concrete Changes:**
1. **Fix `_single_brand_discussion()` for brandless products & unattributed edges** (`core/chart_engine.py:1303–1372`):
   - Compute `start, end = _complete_utc_window(...)` first.
   - If `product.brand_id` is set, compute brand-level `daily` counts (`status="stored_only"`); if `product.brand_id is None`, set `result = {"status": "brand_unavailable", "daily": {}}` **without returning early**!
   - Proceed to compute `product_daily` whenever `resolved.target.dossier_id and not request.classifications`:
     - Query `PostBrandProduct` matching `eligible` with `brand_id__in=[product.brand_id, "_unattributed"]` when `product.brand_id` is set, or `brand_id="_unattributed"` when `product.brand_id is None` (still requiring `created_at__lte=request.cutoff`, non-empty `source_evidence`, and non-empty `verification_policy_version`).
     - Keep `PostSubjectAttribution` direct mentions (`subject__subject_kind="product"`, `subject__product_id=product.product_key`, `attribution_kind="direct_mention"`, `created_at__lte=request.cutoff`).
2. **Wire P1 `core/product_aliases.py` into `discussion:product_posts`** (`core/chart_engine.py:1342–1368`):
   - Combine `chart_preview_names(product, request.cutoff, strict=False)` with confirmed and corroborated `ProductAlias` names from `product_aliases_for_product(product.pk, min_trust="corroborated")` filtered to `created_at <= request.cutoff` (and matching `scoped_brand_id` compatibility when `product.brand_id` is set).
   - Apply those verified alias spellings to `visible_mentions` on `PostSubjectAttribution` and brand-scoped name-only `PostBrandProduct` fallback (`product__repo_id__isnull=True`), preserving `request.cutoff` and deduplicating posts with `.union()`.
3. **Align `can_open_chart` with `resolve_pulse_chart_release()`** (`monitor/pulse_views.py:130–133`):
   - Require `bool(row.get("product_key")) and not row.get("identity_conflict")` (for all non-rejected statuses, not just `availability_update`) so dossiers whose product identity is still pending never render an active chart button that hits HTTP 400 `release_pending`.

### Unit 3 — Activate Release Metric Collection, Fix Promotion Gaps & OpenRouter Projection

**Files:**
- `render.yaml`
- `core/release_chart_collection.py`
- `core/benchmark_metric_store.py`

**Concrete Changes:**
1. **Enable `BENCHMARK_COLLECTION_ENABLED` on `pushinweight-headlines`** (`render.yaml:153–207`):
   - Add `- key: BENCHMARK_COLLECTION_ENABLED` / `value: "True"` under `pushinweight-headlines.envVars` (matching `pushinweight-web` and `pushinweight-benchmark`).
   - *(Note for deployment: when deploying to production, verify `BENCHMARK_COLLECTION_ENABLED=True` is set on the live Render `pushinweight-headlines` service as well as in `render.yaml`.)*
2. **Unblock unambiguous catalog-to-metric promotion in `_catalog_recipe()`** (`core/release_chart_collection.py:92–193`):
   - For `arena`: if `fields.get("config")` and `mapping.identifier_metadata.get("config")` are absent, default `config = "text"` and `category = "overall"` only when `mapping.identifier_scope_code == "arena_model_name"` and there are no conflicting multi-board `release_endpoint_coordinates`.
   - For `opencode`: allow standard model endpoint derivation when `mapping.identifier_scope_code == "model_id"` and `endpoint_path` is absent (only if `opencode_url()` validates the derived canonical path cleanly; otherwise still reject).
   - For `hf`: keep `catalog_repo_creation` validation; when `release_endpoint` metadata is absent on a manually/matcher-reviewed catalog row, use a deterministic receipt pin (or skip `hf_receipt` mismatch only when `release_endpoint` was absent at creation) in concert with `release_metric_catalog_state()` (`core/collection_identity.py:269–275`), preserving tamper detection.
   - Keep `github` out of `DIRECT_SOURCES` (per existing comment at `L53–54`: GitHub uses catalog/release observations + projection worker, not a direct HTTP adapter; Unit 1 now reads dedicated GitHub `metric_values` cleanly without needing a redundant HTTP adapter!).
3. **Fix OpenRouter `window_start_basis` snapshot reuse failure** (`core/benchmark_metric_store.py:917–944`):
   - Define the narrow set of legacy-nullable provenance metadata columns added in migration `0099`:
     `_LEGACY_ADOPTABLE_PROVENANCE_FIELDS = frozenset({"window_start_basis", "window_end_basis", "as_of_basis", "as_of_unknown_reason", "window_start_unknown_reason", "window_end_unknown_reason", "reported_time_policy", "provenance_precision"})`.
   - When `reuse_snapshots` finds an existing `MetricValue` (`previous`):
     - First verify **all** non-provenance fields (`source_metric`, numeric `integer_value`/`float_value`, `temporal_status`, `source_timezone`, and all `TIME_FIELDS`: `as_of_at`, `as_of_date`, `window_start_at`, `window_end_at`, `period_label_date`) match **strictly** (zero relaxation of immutable value or time invariants!).
     - For fields in `_LEGACY_ADOPTABLE_PROVENANCE_FIELDS`: if `actual == expected`, pass; if `actual is None and expected is not None`, allow adoption (update those `NULL` provenance columns via `MetricValue.objects.filter(pk=previous.pk, **{f"{f}__isnull": True}).update(...)` so future replays match identically); if `actual is not None and actual != expected`, continue raising `"immutable numeric snapshot conflict: " + field`!

### Unit 4 — Shared Redis Chart Cache & Per-Product Locking

**Files:**
- `monitor/single_brand_chart.py`
- `monitor/prepared_reader_components.py` (reuse existing `reader_store()` / Redis client pattern)

**Concrete Changes:**
1. **Shared Redis chart cache with fail-open fallback** (`monitor/single_brand_chart.py:33–67, 240–307`):
   - Add a dedicated cache helper backed by `PREPARED_READER_CACHE_URL` (`pushinweight-prepared-readers` Redis, prefixed `pw:chartengine:v3:...`, JSON-serialized with `Decimal`/ISO safety, 300s TTL), failing open cleanly to local `caches["chartengine"]` when `PREPARED_READER_CACHE_URL` is empty or Redis errors occur.
   - Preserve `_cached_chart()` catalog-state verification for **both** `purpose="metric"` rows AND Path 2 fallback catalog/`repo_id` states stored in `_release_catalog_states`.
   - Update `_metric_cache_version(product_key, cutoff)` to include a fast bounded check via `idx_obs_native_chart` for the product's exact catalog/`repo_id` identifiers (or keep the query strictly index-only and bounded) so fresh unmapped observations bust cached charts promptly without waiting 300s.
2. **Replace process-global lock & global 3s cooldown with per-product locks** (`monitor/single_brand_chart.py:39–41, 247–288`):
   - Remove the process-global `_CHART_BUILD_LOCK` and process-global `_LAST_BUILD_FINISHED` that force unrelated products to fail with HTTP 429 whenever a 9–25 card Pulse feed loads concurrently.
   - Use per-product/anchor distributed lock (`SET NX PX 20000` with token release in Redis when available, falling back to per-stripe `fcntl.flock` + per-stripe in-process lock), plus a **per-product** short rebuild cooldown (3s per `(product_key, anchor)`, NOT global across all products), and short bounded wait/recheck (e.g., wait up to 250ms–500ms if the exact same product is mid-build before returning 429) so multi-card grids load smoothly in parallel while still preventing thundering-herd rebuilds on a single hot product.

### Unit 5 — Mandatory Regression Net & PostgreSQL 18 Verification

**Files:**
- `tests/test_chartengine_metric_handoff.py` (new focused suite)
- Existing suites updated/verified: `tests/test_chart_engine*.py`, `tests/test_release_chart_*.py`, `tests/test_pulse_release_chart.py`, `tests/test_source_metric_projection*.py`, `tests/test_benchmark_metric_store*.py`

**Required Test Cases (Positive + Negative):**
1. **Path 2 Catalog Fallback (Positive & Negative):**
   - Product with `purpose="catalog"` reviewed mapping (no `purpose="metric"`) for `arena`, `openrouter`, `opencode`, `github` (dedicated), and `hf` (`repository` + `model` scope) returns real `metric_values` in `hindsight` mode with explicit provenance, and returns **nothing** in `strict` mode.
   - **Negative:** GitHub `family_repository` / `implementation` catalog mapping is **rejected** (`status="non_dedicated_mapping"`, zero values leaked).
   - **Negative:** Unreviewed or unqualified-publisher catalog mapping is **rejected**.
   - **Negative:** Shared native ID across two products refuses unscoped observations (only admits rows explicitly pinned to `observation.product_id == product.pk`).
   - **Negative:** Revoking or altering a catalog mapping immediately invalidates the cached chart via `_release_catalog_states`.
2. **Path 2 HF `products.repo_id` Fallback (Positive & Negative):**
   - Product with unique `repo_id` (`hf_type="model"`, public, enabled) and unmapped HF `metric_values` (`source_subject_kind="repository"`) renders `hf:downloads` cleanly without any `SourceSubjectMapping`.
   - **Negative:** Private/disabled product, non-model (`dataset`/`space`), duplicate `repo_id` across two products, or `repo_id` mapped to a different product in `SourceSubjectMapping` is **rejected** (never leaks another product's downloads).
3. **`SourceMetric` v1/v2 Compatibility:**
   - Unmapped `version=1` (`required=True`) rows for `hf:downloads` and `arena:rating_lower/upper/vote_count` match a `version=2` (`required=False`) pinned contract cleanly; a genuinely different unit/window definition is still rejected/marked `conflict`.
4. **X Discussion & `product_aliases`:**
   - Product with `brand_id=None` still computes `discussion:product_posts` from `PostBrandProduct(brand_id="_unattributed")` and `PostSubjectAttribution`.
   - Confirmed and corroborated `ProductAlias` rows expand `discussion:product_posts` (while `observed`-only and `rejected` aliases, and aliases created after `cutoff`, are excluded).
   - `can_open_chart` in `monitor/pulse_views.py` is `False` when `product_key` is missing or `identity_conflict` is `True`.
5. **OpenRouter Legacy-NULL Provenance Adoption:**
   - Replaying/reusing an existing `MetricValue` whose `window_start_basis`/`window_end_basis` is `NULL` with identical numeric value and timing succeeds and adopts `"adapter_supplied"`; replaying with a **different** numeric value, different `window_start_at`, or conflicting non-null `window_start_basis` still raises `"immutable numeric snapshot conflict"`.
6. **Shared Redis Cache & Per-Product Concurrency:**
   - Two distinct products building concurrently both succeed (`200`), never tripping a cross-product `429` cooldown.
   - Same-product concurrent build respects per-product lock/cooldown and serves from shared Redis cache on second call; Redis outage fails open cleanly to local cache.
7. **Serving-Role & Query-Plan Proofs (Real PostgreSQL 18):**
   - `build_single_brand_chart()` and `/api/single-brand-chart/` execute cleanly under `pushinweight_web_serving` (`SELECT`-only, zero writes) inside `REPEATABLE READ, READ ONLY`.
   - `EXPLAIN` on the unmapped fallback query against PostgreSQL confirms `idx_obs_native_chart` index scan (no `Seq Scan` or `LOWER(source_identifier)`).
   - `python manage.py makemigrations --check --dry-run` confirms zero pending migrations.

---

## Owner Decisions Confirmed (`2026-12-10 15:29 JST`)

1. **Days 0–6 fresh-release display:** Raw observed values + `Latest observations` readout.
2. **Comparison overlay (`build_chart`):** Single-product release charts only in Milestone 2.
3. **Metric roster in Phase 2A:** Existing 5 sources (`hf:downloads`, `github:*`, `openrouter:total_tokens`, `opencode:*`, `arena:*`) + X discussion.
4. **Delivery target:** `production` via exact-commit staging (`delivery_selected_by_user: true`), coordinating Render staging lock and `origin/main` deploy slot with C1 in the shared index.

## Delivery Exceptions

None.

<!-- BEGIN OLLIJA DELIVERY GUIDE -->
## Ollija Delivery Guide

Generated by `ollija annotate-plan`; do not edit between the markers. Delivery policy lives in `AGENTS.md` under "Plans and delivery". Project facts (host, repository, branches, environments, URLs and blueprints) live in `.ollija/project.yaml`. Record owner exceptions under Delivery Exceptions below.

- Plan: `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/feat/chartengine-metric-handoff-20261210/docs/plans/2026-12-10-061321-feat-chartengine-metric-handoff-20261210-plan.md`
- Branch: `feat/chartengine-metric-handoff-20261210`
- Change: `feat-chartengine-metric-handoff-20261210-2026-12-10-061321`
- Active worktree: `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/feat/chartengine-metric-handoff-20261210`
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
4. Fetch the remote staging lane: `git fetch origin refs/heads/staging`.
5. Require the unchanged candidate SHA to be a fast-forward of that fetched remote ref, then push the exact candidate SHA to `refs/heads/staging` with the server-enforced fast-forward command `git push origin <candidate-sha>:refs/heads/staging`.
6. Verify the remote staging ref resolves to the candidate SHA and the deployment for `pushinweight-staging-web` reports that same SHA.
7. Run staging checks. Stop here if they fail.
8. Only after staging passes, fetch the remote production lane: `git fetch origin refs/heads/main`.
9. Require the same unchanged candidate SHA to be a fast-forward of that fetched remote ref, then push the exact candidate SHA to `refs/heads/main` with the server-enforced fast-forward command `git push origin <candidate-sha>:refs/heads/main`.
10. Verify the remote production ref resolves to the candidate SHA and the deployment for `pushinweight-web` reports that same SHA before reporting completion.
11. After step 10 succeeds, perform worktree cleanup as the final filesystem action:
    - From `/Users/fuchitalee/development/pushin-weight-v2`, require `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/feat/chartengine-metric-handoff-20261210` to remain registered, clean, unlocked, and at the verified candidate SHA. If any guard fails, retain it and report the reason.
    - Run `git -C /Users/fuchitalee/development/pushin-weight-v2 worktree remove /Users/fuchitalee/development/pushin-weight-v2/.worktrees/feat/chartengine-metric-handoff-20261210` without `--force`.
    - Preserve the local and remote feature branches. Continue final reporting from the authoritative repository root.

Occupied staging: if a staged route finds `staging` in use by an unrelated release while production is authorized, follow the occupied-staging default in `AGENTS.md`.
<!-- END OLLIJA DELIVERY GUIDE -->
