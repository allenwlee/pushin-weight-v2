---
title: Pulse feed, card, and ChartEngine review remediation (Groups 1-6 + Security P0)
artifact_contract: ce-unified-plan/v1
artifact_readiness: implementation-ready
product_contract_source: ollija-annotate-plan
execution: code
ollija:
  change_id: fix-pulse-review-remediation-20261212-2026-12-12-052459
  branch: fix/pulse-review-remediation-20261212
  workflow: plan
  delivery_target: production
  delivery_selected_by_user: true
---

# Goal

Resolve all 35 actionable findings (5 confirmed P0s, 14 confirmed P1s, 14 P2s, 2 P3s) plus pre-existing public product leak **PE-1** from the `2026-12-12` multi-agent review of `origin/main` (`2a821de9..3daeccb1`, archived at `/tmp/compound-engineering-501/ce-code-review/20261212-132548-f7d03fd0/report.md`), closing the live owner-auth bypass and bringing `/pulse`, `/pulse/<id>`, `/general/chart/`, `SmartMatcher`, and Artificial Analysis v2 (`AI Ranking Lab*`) into full compliance with our initial Pulse feed and card intent (`I1`-`I5`).

## Plain-English Summary

- **Goal and why it matters:** Live `/pulse` cards currently show false `"No observations yet"`, `"Chart unavailable"`, or `"Tracking pending"` states because undated cards skip X discussion completely (`#1`), today's UTC posts and Path 2 snapshots are hidden until midnight (`#6`), `repoint_pulse_quality` strands verified mentions on old shadow brands (`#19`), Days 0-6 compact cards drop non-Arena series (`#13`), and `/pulse/<id>` contradicts `/pulse` on multi-source unreviewed cards (`#2`). At the same time, `/accounts/signup/` leaves an active P0 owner-auth bypass open (`#5`), uncached `/pulse` tabs scan 226MB `event_dossier_claims` without indexes (`#4`), and anonymous `/general/chart/` sweeps can fill our `noeviction` Redis store (`#21`).
- **Scope:** Seven ordered implementation units (`U1`-`U7`) in canonical worktree `.worktrees/fix/pulse-review-remediation-20261212` (branched from `origin/main` `b6ece85b`). **Zero new tables, zero retired tables, zero new columns or JSON fields**, and **1 additive online index-only migration** (`0259_pulse_review_remediation_indexes.py`, `CREATE INDEX CONCURRENTLY`).
- **Approach:** Fix the P0 security hole and Redis/product leaks first (`U1`), then restore immediate card observations and Path 2 / AI Ranking Lab* accuracy (`U2`), unify `/pulse` card and `/pulse/<id>` detail qualification (`U3`), repair deduplication, `All`/`New`/`Updates` filtering, and same-day ordering (`U4`), eliminate DB/cache/collector bottlenecks and canary blind spots (`U5`), deduplicate and harden the card/detail JS chart lifecycle (`U6`), and lock every behavior behind a PostgreSQL 18 + Playwright regression net (`U7`).
- **Completion checks:** Isolated local PG18 test database (`pw_test_pulse_remediation_20261212`), negative-auth tests, Playwright browser checks (Days 0-6, bfcache Back, rAF throttling, 429 retry, ARL* tooltip, card-vs-detail parity), `EXPLAIN ANALYZE` index proofs on `0259`, `pushinweight_web_serving` `SELECT`-only proof, and `pytest tests/ollija`. No commits, pushes, staging deploys, or production deploys run until you approve the plan, settle the 3 open design decisions below, and select a delivery target.
- **Important risks and decisions:** Three product design calls (**D1** same-day UTC bucket labeling for `#6`, **D2** Days 0-6 compact-card multi-series plotting for `#13`, and **D3** whether raw `EventDossierSource` posts should plot pre-P2) have recommended defaults below and should be confirmed before coding `U2` and `U6`. **U1** (`#5`, `#21`, `PE-1`) can also be shipped immediately as a standalone hotfix if you want the auth bypass closed before the rest of `U2`-`U7`.

---

## Open Design Decisions (Confirm Before Implementing U2 & U6)

1. **D1 -- Same-day UTC observations (`#6`, `core/chart_engine.py:1591, 1480`):**
   - **Recommended (Option B):** Include same-day observations up to `min(request.end, request.cutoff)` for `discussion:product_posts` and point-in-time Path 2 snapshots (`hf`, `github`, `openrouter`, `opencode`, `arena`), while keeping rolling brand-volume `discussion:posts` on complete UTC days (avoiding a fake end-of-line cliff drop at midday) -- or include today's `discussion:posts` bucket explicitly marked `partial_day: true` and excluded from reference-week means.
   - **Alternative (Option A):** Keep all series complete-UTC-day only (leaves today's launches blank until `09:00 JST` next day).
2. **D2 -- Compact card Days 0-6 multi-series plotting (`#13`, `monitor/static/monitor/pulse-feed-charts.js:217`):**
   - **Recommended (Option A):** On compact `/pulse` cards only, when a release has `<7` post-launch days (no `complete_week` baseline yet) and >=2 observed datasources, rebase each `<7d` non-Arena series to its first observed value (`100%` at first reading, clearly labeled `"Indexed to first reading"` in the card scale note) so all observed datasources plot together without dropping `activeLines[1..]` or drawing zero-point ghost lines; also fall back from `smooth_percent` to `percent` on sparse gaps. `/pulse/<id>` retains strict `complete_week` reference-week baselines.
   - **Alternative (Option B):** Keep `complete_week` strict on compact cards and allow clicking any datasource chip in `raw` mode to switch the plotted single-axis series (no silent slicing of legend chips).
3. **D3 -- Pre-P2 raw `EventDossierSource` launch posts on brand-new cards (pre-existing `#7` / Intent `I1`):**
   - **Recommended (Option A):** Preserve the existing tested `discussion:product_posts` Verified-mentions contract (`PostBrandProduct` + `PostSubjectAttribution`, `tests/test_chart_engine.py:1307-1345`) AND render a truthful inline card note when `sources_count >= 1` and `activeLines.length === 0` (e.g., `"1 source post linked -- awaiting metric verification"` instead of `"No observations yet"`).
   - **Alternative (Option B):** Explicitly expand `discussion:product_posts` in Pulse hindsight mode to union `EventDossierSource.post_id` (updating `tests/test_chart_engine.py:1307-1345`) so the triggering X post always plots a day-0 point immediately.

---

## Schema-First Verification (`AGENTS.md` / `CONCEPTS.md`)

- **Tables added:** `0`
- **Tables retired:** `0`
- **Columns / JSON fields added:** `0`
- **Migrations:** `1` additive, online, non-locking index-only migration (`core/migrations/0259_pulse_review_remediation_indexes.py`, `atomic = False`, `pg_try_advisory_lock`, `LOCK_TIMEOUT = "0"`, `BUILD_TIMEOUT = "15min"`, `CREATE INDEX CONCURRENTLY IF NOT EXISTS`, reversible via `DROP INDEX CONCURRENTLY IF EXISTS`).
  - Claim migration `0259` in `/Users/fuchitalee/development/pushin-weight-v2/docs/brainstorms/2026-12-09-230700-pulse-workstreams-index.md` before running `makemigrations` / creating `0259`.
  - Verify `pushinweight_web_serving` and `staging_refresh_reader` `SELECT` grants remain intact (no new tables/views).
- **Serving-role invariant:** Every GET path on `/pulse`, `/pulse/<id>`, and `/general/chart/` remains strictly `SELECT`-only under `pushinweight_web_serving`.

---

## Product Contract

### Requirements Mapping (`I1`-`I5` -> Units & Findings)

| Intent | Requirements & Exit Criteria | Units | Findings Covered |
|--------|------------------------------|-------|------------------|
| **I1** | Every chartable Pulse card surfaces truthful immediate observations (undated cards include tracked-brand X discussion & verified product mentions; same-day observations obey D1; repointed shadow-brand products retain verified mentions & aliases; empty cards reflect D3 truthfully). | U2, U6, U7 | `#1`, `#6`, `#13`, `#19`, `#30` |
| **I2** | Path 2 hindsight reads verified catalog mappings and unique `products.repo_id` even when automatic unapproved metric drafts exist; `filtered_reasons` keys by `source_id`; AI Ranking Lab* (`artificial_analysis`) partitions boards honestly, respects `DataSource.enabled`/`run.status`, registers cleanly in `SINGLE_BRAND_METRICS`, and busts chart cache on new snapshots. | U2, U7 | `#6`, `#8`, `#22`, `#28`, `#37` |
| **I3** | `/pulse` cards, `/pulse/<id>` detail views, and `/general/chart/?release=<id>` share one qualification contract (`_evaluate_timeline_batch` + `chart_qualified`); compact cards hide scoped/reasoning Arena secondary stats and `default_visible=false` boards, restore cleanly on Browser Back (`pageshow`), pause off-screen/hidden-tab rAF, expose keyboard-accessible `AI Ranking Lab*` tooltips, and share one JS/CSS module. | U3, U6, U7 | `#2`, `#11`, `#13`, `#24`, `#30`, `#32`, `#33`, `#34`, `#38` |
| **I4** | Pre-creation dedup never creates permanently unmergeable duplicate cards for binding-reviewed releases or collapses unrelated unbranded bare tokens (`M4`, `R1`, `V4`); `?kind=new` / `?kind=update` SQL matches `_finding_novelties()`; same-day dated launches preserve intraday ordering; brand-alias maps unify into one canonical source; SmartMatcher uses indexed lookups. | U4, U7 | `#3`, `#9`, `#10`, `#18`, `#19`, `#23`, `#26`, `#36` |
| **I5** | Owner auth fails closed (local password signup disabled + verified email/Google `SocialAccount` required); `/general/chart/` prevents anonymous `?refresh=1` / `noeviction` Redis OOM / private-product exposure / same-product 3s cooldown 429s; `/pulse` Page 1 and `?kind=new`/`?kind=update` run indexed `<2s`; Path 2 & warm chart reads are batched; AA collector recovers cleanly from partial media outages; canary probes `/general/chart/?release=<id>`, `/pulse/<id>`, and filter tabs. | U1, U5, U6, U7 | `#4`, `#5`, `#12`, `#14`, `#16`, `#17`, `#20`, `#21`, `#25`, `#27`, `#29`, `#31`, `#34`, `#37`, `PE-1` |

---

## Implementation Units

All edits happen inside `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/pulse-review-remediation-20261212` on branch `fix/pulse-review-remediation-20261212`.

### U1 -- Security & Public Endpoint Hardening (`#5`, `#21`, `PE-1`)

**Files:**
- `project/settings.py`
- `project/middleware.py`
- `monitor/views.py`
- `monitor/single_brand_chart.py`
- `core/chart_engine.py`

**Concrete Changes:**
1. **Close local password signup & require verified identity (`#5`):**
   - In `project/settings.py`, set `SOCIALACCOUNT_ONLY = True` (or install a custom `ACCOUNT_ADAPTER` returning `False` from `is_open_for_signup()`) and `ACCOUNT_EMAIL_VERIFICATION = "mandatory"`.
   - Add a shared helper (e.g., `is_verified_allowed_owner(user, allowed_emails)`) checking `user.is_authenticated`, normalized `user.email in allowed_emails`, AND either a verified `EmailAddress(user=user, email__iexact=user.email, verified=True)` or a linked Google `SocialAccount(user=user, provider="google")` with verified email.
   - Apply it in `LaunchAccessMiddleware` (`project/middleware.py:78-82`), `StagingOwnerOnlyMiddleware` (`project/middleware.py:101-105`), and `_can_review_products()` (`monitor/views.py:7148-7154`).
2. **Harden `/general/chart/` against cache-bypass, `noeviction` Redis OOM, and worker exhaustion (`#21`):**
   - Restrict `?refresh=1` cache bypass/deletion in `monitor/single_brand_chart.py:453-540` to verified owners (`is_verified_allowed_owner`) or ignore `refresh=1` for anonymous requests.
   - Restore a bounded global concurrency cap (e.g., `threading.BoundedSemaphore` per worker) alongside per-key build locks so anonymous sweeps cannot saturate all sync Gunicorn workers with 15s `REPEATABLE READ` queries.
   - Only write canonical `release=<dossier_id>` chart payloads into the `noeviction` `pushinweight-prepared-readers` Redis store; keep arbitrary caller-supplied `(product, release_date)` requests in bounded local cache (or skip shared Redis writes for non-canonical dates).
3. **Exclude private, disabled, and sentinel-brand products from public chart routes (`PE-1`):**
   - Filter `_public_products()` (`monitor/single_brand_chart.py:173-174`) to `Product.objects.exclude(private=True).exclude(disabled=True).exclude(brand__is_sentinel=True)` and enforce matching visibility checks in `core/chart_engine.py:_resolve_anchor()` for public requests.

**Exit Criteria:** `POST /accounts/signup/` is rejected; an unverified local user matching `OWNER_ALLOWED_EMAILS` gets HTTP 403 on `/admin`, `/admin/pulse/control`, `/dashboard/each`, and `/api/v2/`; anonymous `?refresh=1` cannot delete shared Redis entries; non-canonical `(product, release_date)` never writes to `noeviction` Redis; private/disabled/sentinel products return 404/empty on `/general/chart/products/` and `/general/chart/`.

---

### U2 -- Immediate Pulse Observations & Path 2 Metric Handoff (`#1`, `#6`, `#8`, `#19`, `#22`, `#28`, `#37`)

**Files:**
- `core/chart_engine.py`
- `core/artificial_analysis.py`
- `monitor/management/commands/repoint_pulse_quality.py`
- `monitor/single_brand_chart.py`

**Concrete Changes:**
1. **Unblock X discussion on undated Pulse cards (`#1`):**
   - In `core/chart_engine.py:1955`, call `discussion = _single_brand_discussion(resolved)` unconditionally instead of `if release_day else {}`, mapping offsets relative to `anchor = release_day or request.start.date()`.
2. **Same-day UTC observation window (`#6`, per D1):**
   - Update `_single_brand_discussion()` (`core/chart_engine.py:1591`) and `_unmapped_exact_values()` (`core/chart_engine.py:1480-1484`) per approved **D1** so launch-day product mentions and Path 2 snapshots observed `<= min(request.end, request.cutoff)` are not silently dropped until UTC midnight, while keeping reference-week means strictly complete-day.
3. **Fix `filtered_reasons` key mismatch and unblock Path 2 on unapproved drafts (`#8`):**
   - At `core/chart_engine.py:2018-2021`, key `filtered_reasons` by `source_id` (derived from `metric.mapping` or `MetricSelection`), never `metric.selection.metric_key`.
   - Separate hard fallback blockers (`non_dedicated_mapping`, `source_use_not_permitted`, `mapping_ambiguous`, `source_mapping_limit_exceeded`) from `unapproved_release_draft` so an unapproved automatic metric draft does not suppress `_discover_hindsight_fallbacks()` when a reviewed catalog mapping or unique `products.repo_id` exists.
4. **Migrate `PostBrandProduct` and `ProductAlias` in `repoint_pulse_quality` (`#19`):**
   - Inside the existing `transaction.atomic()` block in `monitor/management/commands/repoint_pulse_quality.py:81-82`:
     - Update `ProductAlias.objects.filter(product__in=qs, scoped_brand_id=brand.nickname).update(scoped_brand_id=target)`.
     - Migrate `PostBrandProduct` rows from `brand_id=brand.nickname` to `target` without violating `CompositePrimaryKey('post', 'brand', 'product')`: bulk-create `(post_id, target, product_id, ...)` with `ignore_conflicts=True`, then delete the old shadow-brand edges.
   - Add a post-deploy one-off run note to repair the 77 already-repointed production products cleanly.
5. **Fix Artificial Analysis board blending, `DataSource.enabled`, registration, and cache versioning (`#22`, `#28`, `#37`):**
   - In `core/artificial_analysis.py:383, 412`, respect `DataSource.enabled=False` (do not silently flip it back to `True`).
   - In `core/chart_engine.py:1869-1927` (`_artificial_analysis_lines`), enforce `DataSource(pk="artificial_analysis", enabled=True)` and `observation__run__status__in=("success", "partial")`, and partition `media_elo` by `(metric_key, source_identifier, category_key)` (or one deterministic canonical board per product) instead of per-day `max(val)`.
   - Extract `_emit_scoped_lines()` in `build_single_brand_chart()` (`#28`) to eliminate duplicated Arena-scope assembly and register AA chart metrics/metadata alongside `SINGLE_BRAND_METRICS` / `SOURCES`.
   - In `monitor/single_brand_chart.py:290-321` (`_metric_cache_version`), include product-linked `artificial_analysis` `CollectionObservation` `max_id` / count (`status="ok"`) so fresh AA snapshots bust cached charts immediately (`#37`).

**Exit Criteria:** Undated Pulse cards return non-empty `discussion:posts` and `discussion:product_posts`; same-day launch observations render per D1; unapproved automatic drafts no longer hide catalog/`repo_id` series; `repoint_pulse_quality` preserves verified mentions and aliases; AA never blends boards via `max(val)`, honors `DataSource.enabled`, and invalidates chart cache immediately.

---

### U3 -- Card-vs-Detail Parity & Chart Qualification Gate (`#2`, `#11`)

**Files:**
- `core/pulse_readers.py`
- `monitor/pulse_views.py`

**Concrete Changes:**
1. **Unify `release_page()` and `release_detail()` hydration (`#2`):**
   - In `core/pulse_readers.py:1674-1829` (`release_detail()`), execute `_evaluate_timeline_batch(cursor, batch_ids=[event_id], ceiling=ceiling)` inside `connection.cursor()` to populate `qualified_product_id`, `timeline_date`, and `timeline_date_kind` identically to `release_page()`.
   - Extract a shared `_hydrate_release_entries()` helper used by both `release_page()` and `release_detail()` so card and detail views cannot diverge on `qualified_product_id`, `identity_conflict`, `timeline_date`, `novelty`, or `has_historical_launch`.
2. **Single `chart_qualified` gate matching `resolve_pulse_chart_release()` (`#11`):**
   - Compute and emit an explicit `chart_qualified` boolean in `_hydrate_release_entries()` matching `core/release_chart_handoff.py:resolve_pulse_chart_release()` (confirmed public non-unannounced review with accepted claim, or P2-qualified public non-disabled non-sentinel product with a dated claim or fetched `Post` intake activity).
   - In `monitor/pulse_views.py:160-166` (`_card()`), remove the tautological `or bool(row.get("product_key"))` clause and gate `can_open_chart` strictly on `chart_qualified` and active status.

**Exit Criteria:** Every unreviewed P2-qualified multi-source card that charts on `/pulse` also charts on `/pulse/<id>` with matching `timeline_date`, `novelty`, and `identity_conflict=False`; zero cards with `can_open_chart=True` return HTTP 400 `release_pending` from `/general/chart/?release=<id>`.

---

### U4 -- Pulse Deduplication, All/New/Updates Filtering & Latest-First Ordering (`#3`, `#9`, `#10`, `#18`, `#23`, `#26`)

**Files:**
- `core/smart_matcher.py`
- `core/product_identity.py`
- `core/pulse_readers.py`
- `core/publisher_accounts.py`
- `core/artificial_analysis.py`

**Concrete Changes:**
1. **Fix binding-reviewed duplicate card trap (`#3`):**
   - When a compatible binding-reviewed canonical dossier `D1` already exists for the same `(product, version, variant)`, do not consolidate `new_release` findings onto a second unreviewed shadow dossier `D2` (`source_count > 1`) in `core/smart_matcher.py:674` / `find_existing_release_dossier()` -- OR add a guarded merge path in `_reconcile_product_release_events()` (`core/product_identity.py:2221-2255`) and `_reconcile_version_variant_events()` (`2434-2443`) so source-qualified consolidated `new_release` dossiers merge cleanly into `D1`.
2. **Guard Pass 2b bare tokens on non-empty brand (`#23`):**
   - At `core/smart_matcher.py:968`, change `is_bare_token(name)` to `(is_bare_token(name) and bool(eff_brand))` so unrelated unbranded `"M4"` / `"R1"` / `"V4"` findings never collapse within 72 hours.
3. **Align `?kind=new` / `?kind=update` SQL with `_finding_novelties()` (`#9`):**
   - Update `_timeline_novelty_clauses()` (`core/pulse_readers.py:1072-1091`) to check manifest retention, binding-review acceptance, and launch-over-update precedence (`new_release` / `historical_release` > `availability_update`) so canonical launches with later or withdrawn `availability_update` claims stay in `New releases` and never leak into `Updates` with a `"New release"` badge.
4. **Preserve intraday ordering for same-day dated launches (`#10`):**
   - In `_timeline_page()` (`core/pulse_readers.py:1274-1278`) and `_timeline_page_full_scan()` (`1126-1128`), use `effective_at` when datetime precision exists, and for day-only launches whose UTC calendar date matches `LEAST(first_seen_at, created_at)::date`, preserve `LEAST(first_seen_at, created_at)` (keeping `upper_clock` identical in both paths) so today's confirmed launches never demote behind same-day undated cards.
5. **Replace index-busting SmartMatcher scans and unify brand alias maps (`#18`, `#26`):**
   - In `core/smart_matcher.py:914-989`, use exact `MD5(UPPER(assertion_text))` matching `idx_ed_claim_pulse_name_hash` in Pass 2b, leverage `event_dossiers(first_seen_at)` index from `0259`, and batch-prefetch `ProductReleaseDetail` + `EventDossierClaim` rows for candidate dossiers (eliminating per-dossier N+1 loops).
   - Consolidate `CREATOR_BRAND_MAP` (`core/artificial_analysis.py:56-79`), `_COMPANY_NAME_TO_PRIMARY_BRAND` / `_EXTRA_COMPATIBLE_BRAND_PAIRS` (`core/publisher_accounts.py:15-60`), and `same_company_brands` (`core/smart_matcher.py:234-240`) into one canonical brand-company equivalence helper in `core/publisher_accounts.py` (normalizing underscores/hyphens consistently).

**Exit Criteria:** >=2 `new_release` posts arriving for a binding-reviewed release reconcile cleanly into one dossier; unbranded bare tokens stay separate; `?kind=new` and `?kind=update` match `_finding_novelties()` 100%; today's dated launches sort at their intraday timestamp; SmartMatcher candidate lookup uses indexes + batched prefetch; all three brand-alias callers read one canonical map.

---

### U5 -- Public Serving Latency, Online Indexes (`0259`), Cache Safety, AA Collection & Canary Fidelity (`#4`, `#12`, `#14`, `#16`, `#17`, `#20`, `#25`, `#27`, `#29`)

**Files:**
- `core/migrations/0259_pulse_review_remediation_indexes.py` *(new, online `CONCURRENT`)*
- `core/pulse_readers.py`
- `monitor/pulse_views.py`
- `core/chart_engine.py`
- `monitor/single_brand_chart.py`
- `core/artificial_analysis.py`
- `scripts/probes/public_surface_canary.py`
- `core/pulse_admin_audit.py`

**Concrete Changes:**
1. **Online `CONCURRENT` partial indexes (`0259`) + filter-tab caching (`#4`, `#18`, `#27`):**
   - Add `core/migrations/0259_pulse_review_remediation_indexes.py` (`atomic = False`, advisory lock, `LOCK_TIMEOUT='0'`, `BUILD_TIMEOUT='15min'`, `CREATE INDEX CONCURRENTLY IF NOT EXISTS`):
     - `event_dossier_claims(recorded_at, event_dossier_source_id) WHERE extraction_version = 'pulse-event-identity-v1'`
     - `event_dossier_claims(recorded_at, event_dossier_source_id) WHERE effective_precision IN ('day', 'datetime') AND scope_key NOT LIKE 'pulse-finding-v1:%' AND scope_key NOT LIKE 'pulse-assertion-v1:%'`
     - `event_dossier_claims(event_dossier_source_id, recorded_at DESC, id DESC) WHERE scope_key LIKE 'pulse-novelty-v1:%'`
     - `event_dossiers(created_at DESC, id DESC) WHERE merged_into_id IS NULL`
     - `event_dossiers(first_seen_at) WHERE merged_into_id IS NULL`
     - `collection_observations(product_id, observed_at) WHERE product_id IS NOT NULL`
   - Extend prepared-reader caching (`monitor/pulse_views.py:221`) to `kind=new` and `kind=update` (or keyed `ComponentKey("pulse-releases", "en", (feed_kind,))`) so filter tabs do not bypass cache.
2. **Batch Path 2 fallback queries and warm chart cache reads (`#17`, `#20`, `#12`, `#29`):**
   - In `core/chart_engine.py:2049-2074`, batch `_unmapped_exact_values` per source (fetch `SourceMetric` definitions once, ambiguity/sibling checks once per fallback identity, `MetricValue` with `source_metric__metric_key__in=keys_for_source`).
   - In `monitor/single_brand_chart.py:378-382`, cache a short-TTL resolved release + version token so warm Redis hits on `/general/chart/?release=<id>` skip 10-20 PG queries per card, batch `repo_expected` checks in `_cached_chart()`, and remove the 200ms synchronous sleep on lock contention.
   - Scope `_product_build_slot()` and `_LAST_BUILD_FINISHED_BY_PRODUCT` (`#12`) to `cache_key` (including `dossier_id`, `history_page`, `anchor_source`, `readings_version`) and do not advance cooldown on transient `DatabaseError`.
   - Add a 5-10s process-local Redis outage circuit breaker (`#29`), align `_REDIS_LOCK_TTL_MS` with bounded multi-statement query time, and provide a deterministic temp-dir fallback if `cache._dir` is absent.
3. **Harden Artificial Analysis v2 collector (`#16`, `#25`):**
   - Record `status="partial"` when `media_errors` is non-empty (or `"failed"` when `records` is empty) in `core/artificial_analysis.py:514-521`, and let `artificial_analysis_due()` retry degraded runs after a bounded cooldown instead of locking out for 6 hours.
   - Add bounded `Retry-After` backoff on 429/503 in `_default_fetch_json()`, increment `request_count` before raising, isolate pagination errors so earlier pages/media boards survive, set `next_retry_at` on failure, and align lease TTL with worst-case request time.
4. **Upgrade public canary and align `/admin` Pulse Audit (`#14`):**
   - In `scripts/probes/public_surface_canary.py`, parse at least one `data-chart-release` UUID from `/pulse` HTML to probe `/general/chart/?release=<id>` (HTTP 200 + valid JSON), `/pulse/<id>` (HTTP 200, no alert/error), and `/pulse?kind=new` + `/pulse?kind=update`.
   - In `core/pulse_admin_audit.py:427-439, 490-492`, load product families from `ProductGroupMembership` (not nonexistent `Product.family_id`/`ProductFamily`) and derive `can_open_chart` / `identity_conflict` from the shared `pulse_readers` contract.

**Exit Criteria:** `0259` applies and reverses cleanly online; `EXPLAIN` confirms index scans on `/pulse`, `?kind=new|update`, SmartMatcher, and AA reads; warm `/general/chart/?release=<id>` runs minimal/zero PG queries; concurrent same-product cards return 200 without false 429s; AA partial media failures record `partial` and retry; canary fails loudly if `/general/chart/`, `/pulse/<id>`, or filter tabs break.

---

### U6 -- Compact Card Chart UI, Shared JS/CSS & Browser Lifecycle (`#13`, `#24`, `#31`, `#32`, `#33`, `#34`, `#38`)

**Files:**
- `monitor/static/monitor/chart-shared.js` *(new shared module)*
- `monitor/static/monitor/pulse-feed-charts.js`
- `monitor/static/monitor/single-brand-chart.js`
- `monitor/static/pulse.css`
- `monitor/static/monitor/single-brand-chart.css`
- `monitor/templates/monitor/pulse.html`
- `monitor/templates/monitor/pulse_detail.html`

**Concrete Changes:**
1. **Extract shared JS & CSS helpers (`#33`):**
   - Move `ARL_TOOLTIP`, `labelFragment`, `sourceLogoNode`, `liveCursorPlugin`, and the unsmoothed-source check into `monitor/static/monitor/chart-shared.js` (loaded before `pulse-feed-charts.js` and `single-brand-chart.js`), and deduplicate `.arl-note-star` CSS rules.
2. **Fix Days 0-6 multi-series display & sparse `smooth_percent` gaps (`#13`, per D2):**
   - Implement approved **D2** so compact cards never silently slice away `activeLines[1..]` or render zero-point ghost lines during Days 0-6, and make `pointPct()` fall back from `smooth_percent` to `percent` on sparse gaps.
   - Apply approved **D3** for cards with `sources_count >= 1` and zero plotted lines.
3. **Fix scoped Arena secondary-stat filter (`#24`):**
   - Replace `SECONDARY_ARENA_KEYS` exact-string lookup with `!(line.source === 'arena' && SECONDARY_ARENA_METRICS.has(line.metric))` (with prefix fallback) and respect `line.default_visible === false` on compact cards.
4. **Fix fetch timeouts/aborts, bfcache Back navigation, rAF CPU burn, and ARL* tooltip accessibility (`#31`, `#32`, `#34`, `#38`):**
   - Add per-card `AbortController` + timeout, abort in-flight fetches and 429 timers on `pagehide`, fix `Number(null) === 0` `Retry-After` parsing, and re-queue 429 retries instead of holding a `MAX_CONCURRENT=3` slot during sleep (`#31`).
   - Retain cached payloads across `pagehide` and restore Chart instances + live cursor loop on `pageshow` (`event.persisted`) in both `pulse-feed-charts.js` and `single-brand-chart.js` (`#32`).
   - Keep a persistent `IntersectionObserver` tracking visible cards so rAF redraws only in-viewport charts, pause on `document.hidden` (`visibilitychange`) and `prefers-reduced-motion` changes, and replace non-existent `!chartInst._destroyed` with `Boolean(chartInst && chartInst.ctx && chartInst.canvas?.isConnected)` (`#34`).
   - Show the `AI Ranking Lab*` tooltip on `button:focus-visible .arl-note-star::after`, add `title`/`aria-describedby`, and clamp horizontal overflow at narrow card edges (`#38`).

**Exit Criteria:** Zero duplicated helper code between `pulse-feed-charts.js` and `single-brand-chart.js`; Days 0-6 multi-series cards display all observed datasources per D2; scoped Arena secondary stats stay hidden on compact cards; Browser Back restores charts cleanly; hidden tabs/off-screen cards stop rAF redraws; `AI Ranking Lab*` tooltip is keyboard-accessible and stays inside card bounds.

---

### U7 -- Dedicated Regression Net & Verification (`#30`, `#36`, plus full PG18 + Playwright + EXPLAIN + Canary suite)

**Files:**
- `tests/test_launch_routing_and_auth.py` (negative local signup + unverified owner email 403 tests for `#5`)
- `tests/test_single_brand_chart_request.py` (anonymous `?refresh=1`, `noeviction` Redis scope, `PE-1` private/disabled/sentinel exclusion, same-product 3s cooldown `#12`, warm-cache query count `#20`, Redis fail-open `#29`)
- `tests/test_chartengine_metric_handoff.py` (undated Pulse discussion `#1`, frozen-time same-day UTC cutoff `#6`, unapproved draft + `filtered_reasons` key `#8`, Path 2 batched query count `#17`, AA board partitioning + `DataSource.enabled` `#22`, AA cache versioning `#37`, `brand=None` HTTP `/general/chart/?release=`)
- `tests/test_pulse_quality_rollout1.py` (binding-reviewed >=2 `new_release` dedup `#3`, Pass 2b unbranded bare-token guard `#23`, parameterized `'Qwen-SVG'` / `'Qwen SVG'` / `'QwenSVG'` dedup `#36`, `repoint_pulse_quality` `PostBrandProduct` + `ProductAlias` migration + `--dry-run` `#19`, brand-alias parity `#26`)
- `tests/test_pulse_timeline_batching_equivalence.py` & `tests/test_pulse_views.py` (`release_page` vs `release_detail` parity `#2`, `can_open_chart` vs `resolve_pulse_chart_release` `#11`, `?kind=new`/`?kind=update` vs `_finding_novelties` `#9`, same-day dated vs undated clock `#10`, `0259` `EXPLAIN` index proofs `#4`/`#18`/`#27`)
- `tests/test_artificial_analysis_v2_and_badges.py` (`media_errors` -> `partial` + `artificial_analysis_due()` retry `#16`, 429/503 backoff & page isolation `#25`)
- `tests/test_public_surface_canary.py` & `tests/test_admin_pulse_audit.py` (chained `/general/chart/?release=<id>`, `/pulse/<id>`, `?kind=new|update` canary probes + `ProductGroupMembership` audit parity `#14`)
- `tests/test_pulse_feed_ui_m2b.py` (Playwright tests for `#30`, `#13`, `#24`, `#31`, `#32`, `#34`, `#38`: empty state, 429 -> 200 retry, 500/503 `"Chart unavailable"`, Days 0-6 multi-series, scoped Arena hiding, `pagehide`/`pageshow` Back restore, `document.hidden` rAF pause, keyboard ARL* tooltip)

**Verification Commands (run in `.worktrees/fix/pulse-review-remediation-20261212` against isolated PG18 DB `pw_test_pulse_remediation_20261212`):**
```bash
python manage.py makemigrations --check --dry-run
python manage.py migrate
python manage.py check --deploy
pytest tests/ollija
pytest tests/test_launch_routing_and_auth.py \
       tests/test_single_brand_chart_request.py \
       tests/test_chartengine_metric_handoff.py \
       tests/test_pulse_quality_rollout1.py \
       tests/test_pulse_timeline_batching_equivalence.py \
       tests/test_pulse_views.py \
       tests/test_artificial_analysis_v2_and_badges.py \
       tests/test_public_surface_canary.py \
       tests/test_admin_pulse_audit.py \
       tests/test_pulse_feed_ui_m2b.py
```

## Delivery Exceptions

None.

<!-- BEGIN OLLIJA DELIVERY GUIDE -->
## Ollija Delivery Guide

Generated by `ollija annotate-plan`; do not edit between the markers. Delivery policy lives in `AGENTS.md` under "Plans and delivery". Project facts (host, repository, branches, environments, URLs and blueprints) live in `.ollija/project.yaml`. Record owner exceptions under Delivery Exceptions below.

- Plan: `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/pulse-review-remediation-20261212/docs/plans/2026-12-12-052459-fix-pulse-review-remediation-20261212-plan.md`
- Branch: `fix/pulse-review-remediation-20261212`
- Change: `fix-pulse-review-remediation-20261212-2026-12-12-052459`
- Active worktree: `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/pulse-review-remediation-20261212`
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
    - From `/Users/fuchitalee/development/pushin-weight-v2`, require `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/pulse-review-remediation-20261212` to remain registered, clean, unlocked, and at the verified candidate SHA. If any guard fails, retain it and report the reason.
    - Run `git -C /Users/fuchitalee/development/pushin-weight-v2 worktree remove /Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/pulse-review-remediation-20261212` without `--force`.
    - Preserve the local and remote feature branches. Continue final reporting from the authoritative repository root.

Occupied staging: if a staged route finds `staging` in use by an unrelated release while production is authorized, follow the occupied-staging default in `AGENTS.md`.
<!-- END OLLIJA DELIVERY GUIDE -->
