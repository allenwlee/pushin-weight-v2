---
title: Public Webpage Load Speed Optimization Waves 1-3 - Plan
type: perf
date: 2026-12-08
artifact_contract: ce-unified-plan/v1
product_contract_source: ce-plan-bootstrap
execution: code
ollija:
  change_id: perf-public-page-loads-20261208-2026-12-08-120020
  branch: perf/public-page-loads-20261208
  workflow: plan
  delivery_target: production
  delivery_selected_by_user: true
  delivery_route: staged
  delivery_route_selected_by_user: false
  staging_transport: branch
---

# Public Webpage Load Speed Optimization Waves 1-3 - Plan

## Plain-English Summary

PushinWeight's five public pages (`/`, `/chatter/`, `/general/`, `/pulse`, and `/dashboard/each`) still feel sluggish in production despite recent materialized views and the December 3 Redis prepared-reader rollout. Live profiling on `2026-12-08` (~20:00 JST) exposed two active bottlenecks causing most of the pain: the homepage prepared chart misses Redis almost 100% of the time because live harvest and enrichment writes bump `source_generation` roughly every two seconds, and `/chatter/` eagerly downloads 14 uncached ~300–570 KB video poster images simultaneously through two-worker Gunicorn, blocking CSS for 3.6 seconds and starving the rest of the site.

This plan sequences three coordinated waves — with zero database migrations and no Render hosting upgrades — to fix those bottlenecks across all five public pages. Wave 1 unblocks homepage chart caching, fixes the recurring `home.brand_time_counts.v1` `SQLSTATE 57014` refresh timeout, lazy-loads and hash-caches digest-verified WebP Chatter poster thumbnails on local disk, batches Chatter media queries, and caches Chatter in the existing Redis store. Wave 2 caches hydrated 20-row homepage feeds in Redis, trims initial server-rendered feeds on `/` and `/dashboard/each` from 50 to 20 rows without breaking scroll pagination, merges duplicate initial-load synthesis requests into one call, and puts `/pulse` page 1 and default `/dashboard/each` payloads into Redis. Wave 3 removes unused third-party `htmx` and external `unpkg.com` `chart.js` hops in favor of the already-vendored local copy, adds a clean font preload, defers PostHog SDK injection past load, preserves the 215-symbol `country-flags.svg` contract, and updates Bridgewright UI/performance assurance declarations and tests in lockstep.

Completion is verified with full pytest call-chain and browser suites, Bridgewright assurance gates, local candidate Playwright/Lighthouse benchmarks across all five routes (never confusing production baseline runs for candidate proof), and server-log inspection confirming zero hidden fallback timeouts. Delivery is authorized through **production via staging** (stage first, verify, then promote to `origin/main` and verify live).

---

## Goal Capsule

- **Objective:** Visitors opening PushinWeight's five public pages (`/`, `/chatter/`, `/general/`, `/pulse`, and `/dashboard/each`) receive complete, responsive, localized first paints without chart retry flashes, stalled stylesheets, Chatter timeouts, or broken pagination, while staying within the existing Render Starter hosting tier and database schema.
- **Means:** Extend the existing `pushinweight-prepared-readers` Redis pipeline with bounded chart freshness, hydrated feeds, and unsigned cursor anchors; add instance-local digest-verified WebP poster thumbnail caching and lazy poster hydration; trim initial server-rendered feeds to 20 rows; merge duplicate synthesis demand calls; and eliminate third-party `unpkg.com` script hops (`KTD1`–`KTD10`).
- **Authority hierarchy:** Product Contract requirements (`R1`–`R15`) govern user-visible behavior; Planning Contract Key Technical Decisions (`KTD1`–`KTD10`) govern implementation mechanisms within those constraints; `AGENTS.md` and Ollija delivery rules govern repository and release boundaries.
- **Execution profile:** Three dependency-ordered waves (`U1`–`U9`), implemented atomically per unit with regression-first call-chain tests and Playwright/Bridgewright browser proof.
- **Stop conditions:** Stop if any unit would require a database migration, a Render service plan upgrade, weakening digest-verified Chatter asset delivery, removing approved symbols from `country-flags.svg`, adding secrets to `pushinweight-home-counts`, or exceeding Render Starter Redis (`25 MB`, `noeviction`) or web RAM (`512 MB`) bounds.
- **Owner & shipping:** Delivery target is **production via staging** (`delivery_target: production`, `delivery_route: staged`, owner-selected); stage and verify first, then promote to `origin/main`, verify live Render services and post-deploy metrics, and run guarded Ollija worktree cleanup.

---

## Product Contract

### Summary

Speed up public page loads across `/`, `/chatter/`, `/general/`, `/pulse`, and `/dashboard/each` in three waves covering prepared-reader cache hit rates and materialization reliability (Wave 1), hydrated feed caching, 20-row initial rendering, batched synthesis demands, and Pulse/Each caching (Wave 2), and local vendored frontend assets, mobile paint polish, and locked-in Playwright/Bridgewright verification (Wave 3) with zero database schema migrations or hosting upgrades.

### Problem Frame

Live Playwright profiling of `https://pushinweight-web.onrender.com` (Render Starter: `0.5 CPU`, `512 MB RAM`, `1 instance`, `WEB_CONCURRENCY=2`) on `2026-12-08` (~20:00 JST) measured persistent slowness across every public page despite recent materialized views and the December 3 prepared-reader rollout:

| Route | Desktop TTFB | Desktop FCP / LCP | Wire Size / Reqs | Raw HTML / DOM | Observed Root Failure |
|---|---:|---:|---:|---:|---|
| `/` | `2.02s` | `2.74s` / `4.72s` | `584 KB` / 47 | `492 KB` / `3,622` | `home-chart` Redis cache misses on continuous `source_generation` ticks (`741` ticks in 23 min), triggering `1.0s` DB fallback timeout, `Retry` HTML, and a `1.85s` `/chart.html` refetch; `home-feed` runs `26–32` SQL re-hydration queries (`80–92` total on `/`); `343 KB` inline feed HTML; `2×` parallel `/api/v2/post-synthesis-demands/` calls; external `unpkg.com` scripts |
| `/` (Mobile 4× CPU / 1.6 Mbps) | `1.91s` | `3.13s` / `3.13s` (`4.7–8.2s` w/ chart refetch) | `584 KB` / 47 | `492 KB` / `3,622` | `1.9s` TTFB + `882 ms` HTML download + `324 ms` TBT (6 long tasks `56–237 ms`) + third-party `unpkg.com` and eager PostHog |
| `/chatter/` | `2.85s` | `6.57s` / `6.57s` | `6.21 MB` / 21 | `108 KB` / `788` | 14 eager `<video poster>` requests (`~5.7 MB`) download full stills from R2 through a shared 2-slot Gunicorn semaphore with per-request SHA-256 + Pillow verification and `private, no-store`, delaying `4.6 KB` `general.css` by `3.6s`; `graphics_assets()` runs 60–104 N+1 DB queries |
| `/general/` | `1.46s` | `2.00s` / `2.00s` | `490 KB` / 25 | `207 KB` / `1,470` | 4 core panels hit Redis, but uncached Chatter panel blows its `0.4s` budget (`General chatter published content did not complete within its serving allowance`) |
| `/pulse` | `1.87s` | `2.08s` / `2.08s` | `200 KB` / 7 | `83 KB` / `1,066` | 90% pure server SQL (`core/pulse_readers.py` correlated subqueries live on every request, zero caching) |
| `/dashboard/each` | `2.00s` | `2.49s` / `2.49s` | `462 KB` / 25 | `433 KB` / `2,662` | Uncached live SSR (50-row feed + pulse + headline + 9 label families) + separate client `/dashboard/each/chart/` fetch + `2×` parallel synthesis demands |

Separately, `pushinweight-home-counts` logged `SQLSTATE 57014` statement timeouts refreshing `home.brand_time_counts.v1` at `19:27 JST` and `19:58 JST`, and aborted `home-chart:zh_cn` publication mid-build when `source_generation` ticked during preparation.

### Key Decisions

- **Bounded freshness for prepared homepage chart** — Serve prepared `home-chart` across its bounded freshness window instead of invalidating on every live harvest/enrichment tick (session-settled: user-approved — chosen over strict `source_generation` equality: turns ~0% cache hits into fast warm loads while tolerating bounded sub-cycle freshness). Governs `R1`.
- **Digest-verified Chatter poster thumbnails with lazy loading and 1-year immutable caching** — Keep server-side digest verification for mutable object keys while lazy-loading offscreen posters, serving compressed thumbnails, and emitting 1-year `immutable` browser caching on production (accepting that toggling `public_enabled=False` immediately returns `404` for uncached origin requests while already-cached clients retain immutable copies until eviction) (session-settled: user-directed — chosen over redirecting browsers directly to object storage or using a short revalidating TTL: preserves tamper-checked delivery and maximizes repeat-load speed). Governs `R3`, `R4`.
- **20-row initial server-rendered feeds with scroll pagination** — Trim initial server-rendered feeds on `/` and `/dashboard/each` from 50 to 20 rows while loading rows 21+ via pagination (session-settled: user-approved — chosen over keeping 50 inline rows: cuts initial HTML ~60% and enables safe hydrated Redis caching under `512 KiB`). Governs `R6`, `R7`, `R10`.
- **Zero database migrations and no Render hosting upgrades** — Deliver all three waves solely through application code, existing Redis prepared readers, bounded local disk/memory caches, and static assets (session-settled: user-approved — chosen over adding migrations or scaling Render Starter concurrently: isolates free software speedups first). Governs `R2`, `R14`, `R15`.
- **Delivery target is production via staging** — Carry implementation through staging verification and then production promotion on `origin/main` with live verification (session-settled: user-directed — chosen over `on-request`, PR-only, staging-only, or direct production: validates all three waves on staging before live rollout). Governs `Goal Capsule`, `Delivery Exceptions`.

### Requirements

**Wave 1 — Chart Freshness, Materialization Reliability, and Chatter Media**

- R1. Default 1-day open-brand homepage chart requests (`/`, `/chart/`, and `/chart.html`) serve prepared Redis projections across their bounded freshness window (`cutoff <= now < valid_until`) with live open-job overlay and at least two buckets, eliminating sub-minute invalidation and initial-load `Retry` fallbacks.
- R2. Scheduled `home.brand_time_counts.v1` refreshes complete reliably within the 15-minute `pushinweight-home-counts` cron window without `SQLSTATE 57014` statement timeouts or mid-build chart-publication aborts, requiring zero database migrations.
- R3. `/chatter/` renders cards 0–1 with eager posters and defers poster loading for cards 2+ until near the viewport with zero layout shift, while `/stories/<id>/` (including `og:image`) and `/stories/` preserve immediate full poster rendering.
- R4. Chatter poster thumbnails serve digest-verified compressed WebP images (`w=640`, `fmt=webp`) isolated from the 50 MiB video snapshot semaphore, returning `304 Not Modified` on warm verified `If-None-Match` requests and `public, max-age=31536000, immutable` only when `cfg.public_enabled` is `True`, `settings.OLLIJA_STAGING_MODE` is `False`, and `?v=` matches `picture.generated_sha256[:16]` (otherwise `private, no-store`) on both `200` and `304` responses.
- R5. Default Chatter reads on `/chatter/` and `/general/` batch Graphics media DB lookups (eliminating per-story N+1 queries) and serve from prepared Redis while enforcing live `access(request)` gating, `picture_mode` filtering, live delay status, and web-signed pagination cursors.

**Wave 2 — Fast Server Rendering Across Feed, Pulse, and Single-Brand Dashboard**

- R6. Default homepage feed reads serve 20 hydrated public rows from prepared Redis with live per-row eligibility verification (covering deletions, timestamp edits, brand unlinks, promotion/unsanctioned flags, and closed jobs), falling back cleanly to live queries if any cached row is ineligible and downgrading publication to `refs`-only if a serialized payload exceeds Redis value limits.
- R7. Initial server-rendered feeds on `/` and `/dashboard/each` render 20 rows (aligned with `pw-feed.js`'s 60-second first-page poll limit), emit zero `/feed/` requests on initial desktop (`1440×960`) and mobile (`390×844`) loads, and guarantee access to rows 21+ via post-interaction scroll pagination plus an accessible load-more trigger whenever 20 cards do not overflow `.feed-scroll`.
- R8. Feed synthesis demand triggers (`expanded`, `visible`, `lookahead`) deduplicate and coalesce into a single bounded `POST /api/v2/post-synthesis-demands/` request per flush without inflating lookahead expiry or suppressing higher-priority upgrades while a lower-priority request is in flight.
- R9. `/pulse` page 1 (`cursor` absent) serves from a single locale-agnostic prepared Redis record, restoring Python `date`/`datetime` values for template formatting, localizing cards in Python for `en` / `zh-cn` / `ja`, and signing page-2 continuation cursors inside `pushinweight-web`.
- R10. Default `/dashboard/each` loads (resolved `window_days == 1`, default first tracked brand, `tab="sentiment"`) serve split prepared chart and 20-row feed projections from Redis and embed `#each-initial-chart` JSON so `pw-each-chart.js` renders on first paint without a client `/dashboard/each/chart/` fetch.

**Wave 3 — Frontend Assets, Mobile Paint, and Parity**

- R11. `home.html` and `dashboard_each.html` remove unused `htmx.org@1.9.10` and switch Chart.js to the already-vendored local `vendor/chartjs/chart.umd-4.4.0.min.js`, eliminating all `unpkg.com` requests across the five public pages and updating preview servers, browser tests, and performance declarations in lockstep.
- R12. `monitor/static/country-flags.svg` preserves its approved 215-symbol author-geography contract untouched; public pages add a single non-duplicating `crossorigin` preload for the primary Latin body font (`dm-sans-latin-standard-normal.woff2`) and defer PostHog `array.js` SDK injection past page load within the 5-second browser analytics verification window.
- R13. All five public routes preserve existing public URLs, anonymous-vs-staff access boundaries, visual layout, cookie-driven `en` / `zh_hans` / `ja` locale parity, `private`/`Vary`-safe HTML caching, and zero execution/meta commentary in public templates.

**Cross-Cutting Publisher and Operational Constraints**

- R14. `publish_prepared_readers` deduplicates locale-independent builds, executes safely within the Redis lease window, prioritizes highest-impact components first, stores unsigned cursor anchors for cross-service signing, fits total Redis usage well under Starter's 25 MB `noeviction` ceiling, and requires zero secret additions to `pushinweight-home-counts`.
- R15. Zero database schema migrations, zero new database tables, and zero Render service plan upgrades are introduced across Waves 1–3.

### Success Criteria

Split pre-delivery local structural proof (which loopback fixtures can verify reliably on non-symlinked `.worktrees/` paths matching the candidate SHA) from post-deploy Render Starter wall-clock verification:

**Pre-delivery local candidate structural gates (blocking before shipping):**

- Warm Redis hits verified across all prepared component kinds (`home-chart`, `home-feed`, `general-*`, `chatter-feed`, `pulse-releases`, `each-chart`, `each-feed`) with zero caught fallback warnings in server logs.
- Warm SQL query ceilings: `/` `< 15` total queries (and `<= 4` feed queries when incomplete rows require live synthesis/translation overlay), `/chatter/` `<= 5` queries (cold miss `<= 12` queries, `<= 3` media queries), `/pulse` `<= 2` queries, `/dashboard/each` `<= 15` queries, `/general/` `0` editorial Chatter SQL queries.
- Initial network & payload ceilings: `0` `unpkg.com` requests across all 5 routes; `0` `/chart.html` and `0` `/feed/` fetches on initial `/` load (`1440×960` and `390×844`); `0` initial `/dashboard/each/chart/` and `/feed/` fetches on default `1d` sentiment `/dashboard/each`; `1` merged initial `POST /api/v2/post-synthesis-demands/`; `/` HTML `~180–220 KB`; `/chatter/` initial wire `< 500 KB` (only cards 0–1 eager posters); `0` R2 reads on warm `304` thumbnails; `<= 1` `dm-sans-latin-standard-normal.woff2` fetch per page; PostHog `$pageview` deferred past `load` within 5s.
- `pushinweight-home-counts` completes all 3 materializations (or reserves the `150s` publication floor) and publishes all prepared components cleanly within the Redis lease, keeping total Redis footprint `< 3 MB` of 25 MB `noeviction`.

**Post-deploy Render Starter wall-clock targets (verified after any authorized deployment against live `2026-12-08` baseline):**

| Surface | Live Prod Baseline (`2026-12-08`) | Post-Deploy Starter Target |
|---|---|---|
| `/` Desktop | TTFB `2.02s`, LCP `4.72s`, `Retry` fallback + `1.85s` `/chart.html` | Warm TTFB `< 500ms`, LCP `< 2.0s`, `0` `Retry` fallbacks |
| `/` Mobile (4× CPU / 1.6 Mbps) | TTFB `1.91s`, FCP `3.13s`, Load `5.80s`, TBT `324ms` | Warm TTFB `< 500ms`, FCP/LCP `< 2.5s`, TBT `< 150ms` |
| `/chatter/` | TTFB `2.85s`, FCP/LCP `6.57s`, `6.21 MB` wire | Warm TTFB `< 500ms`, LCP `< 2.0s`, initial wire `< 500 KB`, `0` `general.css` starvation |
| `/general/` | TTFB `1.46s`, LCP `2.00s`, Chatter `0.4s` timeout warning | Warm TTFB `< 700ms`, LCP `< 1.5s`, `0` Chatter timeout warnings |
| `/pulse` | TTFB `1.87s`, LCP `2.08s` | Warm TTFB `< 400ms`, LCP `< 1.0s`, working page-2 signed cursor |
| `/dashboard/each` | TTFB `2.00s`, LCP `2.49s`, `433 KB` HTML | Warm TTFB `< 700ms`, LCP `< 1.8s`, `0` initial client chart fetch on default `1d` load |

### Acceptance Examples

- AE1. Covers `R1`, `R2`.
  - **Given:** `home-chart` is published in Redis at cutoff `T` (`valid_until = T + 30m`) with `>= 2` buckets and live harvest/enrichment bumps `source_generation` 10 times before `T + 5m`.
  - **When:** An anonymous visitor requests `GET /` at `T + 5m` (and another job closes at `T + 4m`).
  - **Then:** `GET /` serves the prepared Redis chart without querying `materialization_state`, reflects the closed job via live `_add_home_chart_jobs()`, renders zero `[data-pw-chart-retry]` markup, and fires zero `/chart.html` fetches.
- AE2. Covers `R3`, `R4`.
  - **Given:** `/chatter/` has 14 Graphics stories with verified stills/videos in R2 and `EDITORIAL_PUBLIC_ENABLED=true`.
  - **When:** A visitor opens `/chatter/` on a cold thumbnail cache, then reloads with `If-None-Match`.
  - **Then:** Initial paint requests thumbnails only for cards 0–1 (cards 2–13 stay `data-poster` until scrolled near viewport), cold thumbnail generation verifies SHA-256 + Pillow under the cross-process lock without touching `_graphics_snapshot_slots`, serves compressed WebP (`Cache-Control: public, max-age=31536000, immutable` on production when `?v=sha256[:16]` matches), conditional `If-None-Match` reload returns `304 Not Modified` without R2 I/O, and flipping `public_enabled=False` immediately returns `404` for uncached origin requests from anonymous callers (already-cached immutable clients retain their copy until eviction) and `private, no-store` to staff.
- AE3. Covers `R5`, `R9`, `R14`.
  - **Given:** `pushinweight-home-counts` runs without `DJANGO_SECRET_KEY`, `ORIGINAL_CONTENT_STORAGE`, or editorial secrets and publishes `chatter-feed` and `pulse-releases` with unsigned cursor anchors.
  - **When:** A visitor loads `/chatter/` or `/pulse` on `pushinweight-web` and clicks "Older stories ↓" or "Older discoveries →".
  - **Then:** Page 1 serves from Redis with localized cards and web-signed `next_cursor`, and page 2 returns HTTP `200` (never `400 BadSignature`).
- AE4. Covers `R6`, `R7`.
  - **Given:** 52 posts exist in the 1-day open-brand lens and `home-feed` holds 20 hydrated rows in Redis.
  - **When:** A visitor opens `/` at `1440×960` (4-column `.feed-rows`) and `390×844` (mobile), and in a separate case a cached post is deleted or a cached `JobListing` is closed.
  - **Then:** Initial render outputs 20 rows and fires `0` `/feed/` requests (`declaration*.json` compliant); scrolling (or clicking the short-grid "Load more" button if `.feed-scroll` does not overflow) loads rows 21–40 seamlessly with full translation/synthesis hydration; deleting a cached post or closing a cached job triggers full live fallback so the removed item never appears and `next_cursor` stays valid.
- AE5. Covers `R8`.
  - **Given:** `/` renders 20 rows where 12 are pending synthesis (8 visible, 4 lookahead).
  - **When:** The page boots and a user clicks to expand one of the visible rows while the initial synthesis POST is still in flight.
  - **Then:** Boot fires exactly `1` `POST /api/v2/post-synthesis-demands/` containing both visible (`reason="visible"`) and pure-lookahead (`reason="lookahead"`) demands without duplicates, preserving 15m lookahead vs 120m visible expiry; the expand click is not suppressed by the lower-priority in-flight request and upgrades that post to `expanded`.
- AE6. Covers `R10`, `R11`, `R12`.
  - **Given:** A visitor opens `/dashboard/each` (no `home_window` cookie) and `/`.
  - **When:** Both pages complete initial load in Playwright.
  - **Then:** Zero requests target `unpkg.com`, Chart.js loads from local `vendor/chartjs/chart.umd-4.4.0.min.js`, `/dashboard/each` renders its initial chart from `#each-initial-chart` with `0` `/dashboard/each/chart/` calls, `dm-sans-latin-standard-normal.woff2` is requested at most once, `country-flags.svg` passes all 215-symbol SHA-256 checks, and PostHog records `$pageview` after `load` within 5 seconds.

### Scope Boundaries

- **In scope:** Application read paths, prepared-reader publisher/store, `HOME_COUNTS` timeout/memory settings, local thumbnail `FileBasedCache`, public templates/JS/CSS for `/`, `/chatter/`, `/general/`, `/pulse`, and `/dashboard/each`, and coupled test/Bridgewright/performance declarations.
- **Explicit non-goals (outside this plan):**
  - Upgrading Render service plans (`pushinweight-web`, `pushinweight-prepared-readers`, `pushinweight-db-shadow`) or tuning Gunicorn prefork worker count on 512 MB Starter.
  - Adding database migrations, new tables, new materialized views, or `dirty_post_ids` triggers on `HOME_COUNTS`.
  - Stripping or modifying symbols in `monitor/static/country-flags.svg` (all 215 symbols are required for global X author geography and byte-pinned by `tests/test_country_flag_svg_reference.py`).
  - Re-architecting harvest, enrichment, or editorial generation pipelines.

#### Deferred to Follow-Up Work

- **Incremental `dirty_post_ids` refresh for `HOME_COUNTS`:** Requires a PostgreSQL trigger migration (`core/migrations/`); evaluate only if `HOME_COUNTS` still nears 300s after Wave 1A tuning.
- **Brotli (`.br`) static pre-compression:** Adding `Brotli` modifies `pyproject.toml`/`uv.lock` and requires verifying Render edge `Content-Encoding: br` pass-through; evaluate separately if `81 KB` gzipped `country-flags.svg` remains material on mobile after Waves 1–3.
- **Legacy authenticated routes & non-primary pages:** `monitor/templates/monitor/brand_home.html` and `home_internal.html` (still use `hx-get`), and `monitor/templates/monitor/content/detail.html` (`fonts.googleapis.com`).
- **Hosting concurrency & CDN evaluation:** Revisit Render plan tier or Gunicorn `--threads` only after measuring live post-Wave-3 metrics on Starter.
- **December 3 benchmark receipts branch (`807e58f4` on `feat/prepared-reader-components-20261202`):** Unmerged analysis docs only; handle independently.

---

## Planning Contract

### Key Technical Decisions

- KTD1. **Bounded-freshness Redis reads with `REPEATABLE READ` publication for `home-chart`** (session-settled: user-approved — chosen over strict `source_generation` equality: eliminates continuous 2-second invalidation from live harvest/enrichment while keeping chart and Pulse mutually consistent). Governs `R1`, `R2`.
  - Check Redis `record` (`cutoff <= now < valid_until`, `len(days) >= 2`, `brands`, `promotion`) in `_home_chart_component()` *before* calling `_home_chart_generation()`, eliminating 1 DB transaction/query on warm hits while preserving live `_add_home_chart_jobs()`.
  - Wrap `build_prepared_home("home-chart")` in `_live_home_chart_data()`'s `REPEATABLE READ READ ONLY` snapshot instead of aborting when `source_generation` ticks mid-build.
  - Keep `source_generation` checking solely on the 60-second per-worker `LocMemCache` live-miss `fallback_key`, preserving existing live-miss invalidation tests (`tests/test_prepared_home.py`).
- KTD2. **Zero-migration `HOME_COUNTS` refresh tuning** (session-settled: user-approved — chosen over adding `dirty_post_ids` triggers/migrations: resolves `SQLSTATE 57014` immediately using `core/materializations.py`'s existing `SET LOCAL` hooks). Governs `R2`, `R15`.
  - Align `HOME_COUNTS` in `monitor/home_count_summary.py` with sibling `HOME_CLASSIFICATION`: `refresh_timeout="300s"`, `bootstrap_timeout="300s"`, `refresh_work_mem="16MB"`, `online_barrier_attempts=61`. Update the pinned-default assertions in `tests/test_refresh_home_counts.py`.
- KTD3. **Instance-local `FileBasedCache` for digest-verified WebP Chatter thumbnails, isolated from video slots and Starter Redis** (session-settled: user-approved — chosen over direct S3 redirects or storing binary thumbnails in 25 MB `noeviction` Redis: preserves tamper-checked serving without risking Redis OOM or video-semaphore `503`s). Governs `R3`, `R4`, `R15`.
  - Mirror `CACHES["chartengine"]` in `project/settings.py` with `CACHES["editorial_thumbnails"]` (`FileBasedCache`, `BASE_DIR / ".cache" / "editorial-thumbnails"`, `MAX_ENTRIES: 512`, `TIMEOUT: 86400`, env-overridable via `EDITORIAL_THUMBNAIL_CACHE_DIR` for per-test isolation).
  - Keep existing `variant="generated"` route untouched for unparameterized requests (preserving `image/png` and `og:image` callers) and add strict allowlisted thumbnail query params (`w=640`, `fmt=webp`, optional `v=<sha256[:16]>`). Require `is_graphics_edition(edition)` and `metadata.get("role") == "still"` (calling `graphics_assets(edition, include_video=False, verify_still_bytes=False)`) before accepting thumbnail query parameters; return HTTP `400` (`private, no-store`) with zero R2 reads for non-allowlisted `w`/`fmt` or when `w`/`fmt` targets a `role="video"` or legacy `EditorialPicture` asset.
  - Always enforce `access(request)`, `find_saved_edition`, and `graphics_assets(edition, include_video=False, verify_still_bytes=False)` first so revoked/staff-only assets immediately return `404` on uncached origin requests (while already-cached production clients retain 1-year immutable copies until eviction). Serve warm `FileBasedCache` hits and warm `If-None-Match` `304`s without touching R2 or locks. On cold miss (including cold `If-None-Match`), coordinate across sync `WEB_CONCURRENCY=2` Gunicorn workers via cross-process `fcntl.flock` file locking inside `EDITORIAL_THUMBNAIL_CACHE_DIR` (serializing cold R2+Pillow builds to 1 worker at a time, returning `503` with `Retry-After: 2` on non-blocking lock contention so the second sync worker stays free for `general.css` and warm pages, re-checking `FileBasedCache` after acquiring the lock for cross-process single-flight reuse), stream and SHA-256 verify R2 bytes, verify via Pillow, encode 640px WebP, cache with `OSError` degradation fallback, and emit `Cache-Control: public, max-age=31536000, immutable` *only* when `cfg.public_enabled and not settings.OLLIJA_STAGING_MODE and v == picture.generated_sha256[:16]` (otherwise `private, no-store`) on both `200` and `304` responses while keeping `X-Content-Type-Options: nosniff`.
  - Pass opt-in `lazy_poster` only from `monitor/templates/monitor/chatter.html` for `forloop.counter0 >= 2`, keeping cards 0–1 eager, emitting a `<noscript>` `<video poster=...>` fallback (paired with a `<noscript><style>` rule hiding `[data-poster]` videos so JavaScript-disabled views preserve posters), hydrating `data-poster` via `IntersectionObserver` (`rootMargin: '300px 0px'`, fallback immediate hydration if absent) in `monitor/static/monitor/general.js`, extracting each still's `aspect_ratio` from its already-loaded `I-A`/`I-B` `OriginalContentCall.request_packet["aspect_ratio"]` (falling back to `16 / 9` when absent or `"auto"`) as `--asset-aspect-ratio`, and locking `.chatter-archive .editorial-asset video` in `monitor/static/monitor/chatter.css` to `width: 100%; max-height: 70vh; aspect-ratio: var(--asset-aspect-ratio, 16 / 9); object-fit: contain;` with a subtle surface background.
- KTD4. **Zero-secret cross-service prepared-reader contract with unsigned cursor anchors** (resolves Spec-Flow Gap C1). Governs `R5`, `R9`, `R14`, `R15`.
  - Never store `django.core.signing.dumps()` cursors in Redis because `pushinweight-home-counts` and `pushinweight-web` do not share `DJANGO_SECRET_KEY`. Store raw unsigned cursor anchor dictionaries for `chatter-feed` (`at`, `id`, `track`, `locale`, `source_locale`, `editorial_group`, `requested_locale`) and `pulse-releases` (`ceiling`, `clock`, `last_id`, `dated`), and sign `next_cursor` on read inside `pushinweight-web` (matching existing `home-feed` and `general-*` conventions).
  - Build `chatter-feed` inside `pushinweight-home-counts` via a dedicated pure-PostgreSQL read-only builder querying `OriginalContentText` / `OriginalContentSelection` and batched `graphics_assets_for_editions(..., verify_video_bytes=False, verify_still_bytes=False)` directly — needing zero `render.yaml` edits, zero S3 credentials, and zero secrets on `pushinweight-home-counts`. Flag any non-Graphics edition in the 20-item page (`asset_needs_live_resolution: true`) so `pushinweight-web` resolves legacy `EditorialPicture` assets via `pictures_for_editions()` only for flagged items. Store `{last_success_at, earliest_run_at, notice_seconds}` derived from `OriginalContentRun` in Redis. On read in `pushinweight-web`, enforce `access(request)`, verify `shared_storage()` and `cfg.chatter.enabled`, apply live `cfg.picture_mode` (stripping `asset` on a shallow copy if `"off"`), and recompute `delay.delayed` against live `cfg.chatter.activated_at` and `now` using `monitor/editorial/chatter_status.py`'s exact formula.
- KTD5. **Batched 3-query `graphics_assets_for_editions()` + bounded `/chatter/` fallback.** Governs `R5`.
  - Replace the per-edition loop in `monitor/editorial/readers.py:pictures_for_editions()` with `graphics_assets_for_editions()` in `monitor/editorial/graphics_reading.py`, executing 3 bulk queries total (`OriginalContent` candidate-B predecessors, `ContentPicture` complete rows, `OriginalContentCall` producer calls) across all editions on the page, and wrap `chatter()` in `@_bounded_general_request` so Redis misses remain time-bounded.
- KTD6. **Hydrated `home-feed` Redis caching with live PK-scoped eligibility, `refs`-only overflow fallback, and static label cache** (session-settled: user-approved 20-row slice makes hydrated caching fit safely under `512 KiB`). Governs `R6`, `R14`.
  - Store hydrated 20-row public `rows` in `home-feed`, omitting redundant `signal_inspections_json` and duplicate `text` when equal to `text_original` (restoring both in Python on read alongside refreshed `meta_text` and `ts_abs_text` for both `x_post` and `official_job` rows).
  - If encoded JSON exceeds `MAX_BYTES` (`512 KiB`) on unusually long X threads, automatically degrade publication to the existing `refs`-only shape instead of failing the slot.
  - On read, run 1 PK-bounded `_filter_home_posts_queryset(..., queryset=Post.objects.filter(pk__in=post_ids), ...).values_list("pk", "created_at")` query plus 1 open-`JobListing` PK query when `job_ids` is non-empty; if *any* cached row is missing, unlinked, flagged, or closed, fall back cleanly to live `_feed_page_wire` (preserving exact cursor integrity and `test_job_closure_stays_live_without_rebuilding_chart`). For any surviving cached post whose stored `synthesis_status != "ready"`, `enrichment_status != "succeeded"`, or `translation_status == "pending"`, run one PK-scoped live overlay (`PostEnrichmentState` + `read_post_content_many()`) and patch fresh commentary, literal translations, statuses, and `processing_badges` onto the shallow-copied rows so 60-second `refreshFirstPage()` polls never revert completed synthesis or translations (0 extra queries when all 20 rows were already complete at publish time).
  - Cache `_dashboard_filter_entries(locale, sentiment_keys)` in `LocMemCache` (300 s TTL, cleared by `_clear_home_pulse_cache()`) to remove 10 repeated static-label queries per `/` and `/dashboard/each` load.
- KTD7. **Aligned 20-row initial feed with desktop short-grid pagination guard** (session-settled: user-approved — chosen over keeping 50 inline rows: cuts `/` HTML ~60% while keeping initial `/feed/` at 0 requests). Governs `R7`.
  - Set `FEED_DEFAULT_LIMIT = 20` (`monitor/views.py`) and `BATCH = 20` (`monitor/static/pw-feed.js`) so initial SSR, continuation pages, and 60-second `refreshFirstPage()` polls all match the prepared Redis `home-feed` key (keeping `FEED_REQUEST_MAX = 100` so explicit `?limit=50` tests stay unaffected).
  - In `pw-feed.js`, defer `observer.observe(sentinel)` (using `root: scrollRoot`) until the first user scroll on `[data-pw-feed-scroll]` while also checking near-bottom scroll distance on scroll (preventing the 1–100px near-overflow deadlock where `IntersectionObserver` already intersected at boot). Render a styled `.feed-load-more` button inside `[data-pw-feed-scroll]` directly after `[data-pw-feed-body]` (outside `.feed-rows`, styled in `monitor/static/pro-general.css` using existing tokens, min height `36px`) shown whenever `has_more && scrollRoot.scrollHeight <= scrollRoot.clientHeight`, disable it with `aria-busy="true"` while `state.fetching` is true, render a retry button on `/feed/` errors, move focus to the first newly appended `.feed-row` (or `[data-pw-feed-end]`) before hiding the button, and re-evaluate visibility + scroll-arming on `hydrateRows`, `appendRows`, `clearAndRefetch`, `refreshFirstPage`, and `window` resize.
- KTD8. **Backward-compatible mixed-reason `post-synthesis-demands` batching with priority-upgrade safety.** Governs `R8`.
  - Extend `POST /api/v2/post-synthesis-demands/` (`monitor/views.py`) to accept optional `demands: [{post_id, reason}, ...]` (unique IDs capped at `config.demand_batch_limit = 20`) alongside existing `{post_ids, reason}`, executing one rate-limit check and one `read_post_content_many` call while applying each row's exact priority and expiry (and skipping gracefully or scoping missing-ID handling per existing contract without crashing live feeds).
  - In `pw-feed.js` `flushSynthesisQueues()`, deduplicate strictly by highest priority (`expanded > visible > lookahead`), track `inFlightPriority[postId]` so higher-priority clicks (`expanded`) are never suppressed by lower-priority in-flight calls, and flush all unique due IDs (up to 20, deferring overflow to next tick) in a single POST — covering both initial load and `visibilitychange`.
- KTD9. **Single-slot `pulse-releases`, split `each-chart`/`each-feed`, deduplicated publisher, and inherited per-surface flags.** Governs `R9`, `R10`, `R14`, `R15`.
  - Extend `monitor/prepared_reader_components.py` with per-kind locale registration (`_KIND_LOCALES`) so `pulse-releases` registers 1 locale (`("en",)`), keeping `ReaderStore.acquire()` `:fence` prefetch in sync and restoring `date`/`datetime` fields on read in `monitor/pulse_views.py`. Add `projected_categories_only: bool = False` to `core/pulse_readers.py::release_page()` and `_saved_categories()`, passing `projected_categories_only=True` from `build_prepared_pulse_releases()` so the owner-privileged `pushinweight-home-counts` cron always uses `_projected_categories()` and never reads restricted `collection_evidence_archives.body` bytes.
  - Split Each into `each-chart` (storing explicit `brand` and `tab`, reusing `home-chart`'s tracked-brand `pulse` and embedding `#each-initial-chart` JSON on default `dashboard_each` loads gated on *resolved* `window_days == HOME_WINDOW_DEFAULT`) and `each-feed` (20 hydrated single-brand rows with live PK eligibility, live incomplete-row synthesis/translation overlay, and single-brand cursor continuation), keeping lightweight `headline_context` live.
  - Reserve a `PUBLISH_SECONDS + 30s` (`150s`) publication floor inside `monitor/management/commands/refresh_home_counts.py` (deferring unstarted materializations to the next 15-minute cycle once elapsed hits `690s` so sequential 300s refreshes cannot starve prepared-reader publication). Deduplicate shared locale-independent builds (`home-chart`, all four `general-*` builders from 12 builds to 4, and `each-chart`) inside `monitor/prepared_reader_publisher.py` with per-locale `try/except` isolation, prioritize highest-traffic components first (`home-chart`, `home-feed`, `general-*`, `chatter-feed`, `each-chart`, `each-feed`, `pulse-releases`), and raise `PUBLISH_SECONDS = 120` alongside `LEASE_SECONDS = 150` (`PUBLISH_SECONDS <= LEASE_SECONDS - 15`).
  - Add independent per-surface kill-switch settings in `project/settings.py` that inherit existing flags when unset: `PREPARED_READER_CHATTER_ENABLED` and `PREPARED_READER_PULSE_ENABLED` default to `PREPARED_READER_GENERAL_ENABLED`, and `PREPARED_READER_EACH_ENABLED` defaults to `PREPARED_READER_HOME_ENABLED` — keeping all flags `False` in local/test while activating cleanly in production without manual Render env-var edits.
- KTD10. **Lockstep removal of `unpkg.com`, preserved 215-symbol `country-flags.svg`, `crossorigin` font preload, and post-load PostHog deferral.** Governs `R11`, `R12`, `R13`.
  - Remove unused `https://unpkg.com/htmx.org@1.9.10` and replace `https://unpkg.com/chart.js@4.4.0` with `{% static 'vendor/chartjs/chart.umd-4.4.0.min.js' %}` in `home.html` and `dashboard_each.html`, updating `tests/ui_assurance/local_preview.py` (reject any remaining `unpkg.com` URL instead of requiring the removed tags), `each-seed.json`, `declaration*.json` (including `declaration.chatter-candidate.json`), browser stubs, and Bridgewright `product_identity()` declarations in lockstep.
  - Keep `monitor/static/country-flags.svg` untouched (`81.4 KB` gzipped, `immutable` 1-year cache, 215 approved symbols verified by `tests/test_country_flag_svg_reference.py`).
  - Add `<link rel="preload" as="font" type="font/woff2" href="{% static 'fonts/dm-sans-latin-standard-normal.woff2' %}" crossorigin>` exclusively to the three `<head>`-owning templates (`home.html`, `dashboard_each.html`, and `general.html`, from which `chatter.html` and `pulse.html` inherit), and update `monitor/static/pw-analytics.js` to defer `array.js` injection via `document.readyState === 'complete'` + `requestIdleCallback(..., {timeout: 1500})` (with `setTimeout(..., 0)` fallback for WebKit).

**Schema-First Storage Audit (per `AGENTS.md` & `M19`):**
- **Tables added:** `0`. **Tables retired:** `0`. **New JSON/JSONB database columns:** `0`.
- **Reused storage:** `pushinweight-prepared-readers` Redis (~`1.1–1.4 MB` across ~27 JSON slots, ~5% of 25 MB Starter `noeviction` capacity, every value bounded `<= 512 KiB`), existing PostgreSQL materialized views (`home.brand_time_counts.v1`, `each.brand_post_facts.v1`, `home.post_classification_facts.v3`), instance-local `FileBasedCache` (`CACHES["editorial_thumbnails"]`, mirroring `CACHES["chartengine"]`), and `LocMemCache` for static filter labels.

*(Bake-off note: No Bake-off was warranted — every technical mechanism directly extends an established repository primitive rather than choosing between competing undeveloped architectures.)*

### High-Level Technical Design

#### 1. Cross-Service Prepared-Reader Publication & Unsigned Cursor Handoff (`R1`, `R5`, `R9`, `R10`, `R14`)

```mermaid
flowchart TB
  Cron["pushinweight-home-counts cron (no SECRET_KEY, no editorial secrets)"] --> Mat["refresh_materializations (HOME_COUNTS 300s/16MB/61, EACH_FACTS, HOME_CLASSIFICATION)"]
  Mat --> Pub["publish_prepared_readers (PUBLISH_SECONDS=120, LEASE_SECONDS=150)"]
  Pub --> Dedupe["Deduplicated DB reads: home-chart (REPEATABLE READ), home-feed (20 hydrated), general-*, chatter-feed (batched 3-query graphics), each-chart/each-feed, pulse-releases (1 slot)"]
  Dedupe --> Redis["pushinweight-prepared-readers Redis (~1.3 MB / 25 MB noeviction, unsigned cursor anchors only)"]
  Redis --> Web["pushinweight-web (WEB_CONCURRENCY=2, owns SECRET_KEY + access/editorial cfg)"]
  Web --> ReadHome["/ & /dashboard/each: Redis-first bounded freshness + live PK eligibility + live job overlay"]
  Web --> ReadEd["/chatter/, /general/, /pulse: live access(request) + picture_mode/delay + sign next_cursor"]
```

#### 2. Digest-Verified Chatter Poster Thumbnail Serving & Cross-Process Lock Isolation (`R3`, `R4`)

```mermaid
flowchart TB
  Req["GET /stories/<id>/assets/<pic>/generated/?v=<sha16>&w=640&fmt=webp"] --> Auth["access(request) + DB find_saved_edition + graphics still check (include_video=False, role='still')"]
  Auth -- "Denied / unselected" --> NotFound["404 (no R2, no cache leak)"]
  Auth -- "Allowed" --> Allow{"Allowlisted w=640 & fmt=webp on Graphics still?"}
  Allow -- "No params" --> FullPath["Existing full-resolution verified path (PNG/video unchanged)"]
  Allow -- "Invalid params or non-still/video" --> BadReq["400 Bad Request (private, no-store, 0 R2)"]
  Allow -- "Yes" --> DiskCache{"Local FileBasedCache hit for (sha256, 640, webp)?"}
  DiskCache -- "Hit + matching If-None-Match" --> NotMod["304 Not Modified (0 R2, 0 lock; immutable iff public_enabled & not staging & v==sha16)"]
  DiskCache -- "Hit" --> ServeWarm["200 WebP + ETag + nosniff + immutable iff public_enabled & not staging & v==sha16"]
  DiskCache -- "Miss" --> Lock["Cross-process fcntl.flock in EDITORIAL_THUMBNAIL_CACHE_DIR (non-blocking 503 if busy; re-check cache)"]
  Lock --> Verify["Stream R2 -> verify SHA-256 == generated_sha256 + Pillow verify -> encode 640px WebP"]
  Verify -- "Mismatch / corrupt" --> NotFound
  Verify -- "Valid" --> Store["Write FileBasedCache (OSError-safe) -> 200 (or 304 if If-None-Match matches)"]
```

#### 3. 20-Row Desktop/Mobile Feed Pagination & Coalesced Synthesis Demands (`R6`, `R7`, `R8`)

```mermaid
flowchart TB
  SSR["SSR 20 rows on / or /dashboard/each (root: [data-pw-feed-scroll])"] --> CheckOverflow{"scrollHeight > clientHeight & has_more?"}
  CheckOverflow -- "Yes" --> ScrollArm["Wait for first user scroll -> observe sentinel + near-bottom check -> GET /feed/?cursor=&limit=20"]
  CheckOverflow -- "No (short desktop grid)" --> Btn["Show styled .feed-load-more (0 initial /feed/ fetches) -> click loads rows 21+ & shifts focus"]
  SSR --> SynthObs["Visible + Lookahead observers queue non-ready post IDs"]
  SynthObs --> Flush["50ms flushSynthesisQueues: dedupe expanded > visible > lookahead, allow priority upgrades over in-flight"]
  Flush --> PostOne["1 POST /api/v2/post-synthesis-demands/ (demands: [{post_id, reason}], max 20 unique)"]
```

### System-Wide Impact

- **Render Starter 512 MB RAM ceiling:** Serializing cold thumbnail builds across `WEB_CONCURRENCY=2` sync Gunicorn workers via cross-process `fcntl.flock` and storing verified WebP output in disk-backed `FileBasedCache` keeps peak worker RSS bounded on cold deploys while leaving the second worker free for stylesheets and warm pages.
- **Render Starter 25 MB `noeviction` Redis:** Total prepared-reader footprint stays ~`1.1–1.4 MB` (~5% capacity) with `512 KiB` per-value ceiling and automatic `refs`-only downgrade on oversized `home-feed`/`each-feed` payloads; binary assets never enter Redis.
- **Cookie-driven locale & staging access safety (`en` / `zh-hans` / `ja`):** Every localized Redis payload keys on resolved locale (`ComponentKey`); HTML responses keep private/cookie-varied caching (`Vary` / `private`), staging (`OLLIJA_STAGING_MODE=True`) always keeps `private, no-store` on thumbnails, and only production content-addressed public thumbnails and WhiteNoise static assets emit `public, immutable`.
- **Bridgewright UI & Performance Assurance coupling:** Touching public views, templates, static JS, and `local_preview.py` changes `product_identity()` digests in `tests/ui_assurance/{general,chatter,each}.py` and hash pins in `tests/fixtures/performance_assurance/{declaration*.json,each-seed.json}`; Wave 3 (`U9`) refreshes all of them (including `declaration.chatter-candidate.json`) in lockstep and validates against local candidate builds (never production URLs).
- **Live-operation continuity:** Zero disruption to `pushinweight-harvest`, `pushinweight-enrichment`, `pushinweight-headlines`, or `pushinweight-db-shadow`; zero `render.yaml` Blueprint changes required.

### Risks & Dependencies

| Risk | Severity | Mitigation |
|---|---|---|
| `pushinweight-home-counts` and `pushinweight-web` do not share `DJANGO_SECRET_KEY`, editorial env vars, or `pushinweight_web_serving` DB privileges | High | Store unsigned cursor anchors in Redis and sign in `pushinweight-web`; build Chatter via direct DB read-only query with legacy-asset fallback flags (`KTD4`); pass `projected_categories_only=True` on Pulse (`KTD9`) |
| 20 short cards on desktop `1440×960` trigger immediate `/feed/` autofire (`declaration*.json` `max_requests: 0`), deadlock on 1–100px near-overflow, or trap users with no scrollbar | High | Defer `observer.observe(sentinel)` (`root: scrollRoot`) until first user scroll with near-bottom check, show styled `.feed-load-more` with focus retention when `has_more && scrollHeight <= clientHeight`, and re-sync across all feed lifecycle transitions (`KTD7`) |
| Cold-deploy Chatter thumbnail generation occupies both sync Gunicorn workers (Pillow OOM / CSS stall), allows video-ID R2 DoS, or leaks staging media | High | Cross-process `fcntl.flock` serialization in `EDITORIAL_THUMBNAIL_CACHE_DIR` (`503 Retry-After: 2` on contention), `role="still"` + `(w=640, fmt=webp)` allowlist, `not OLLIJA_STAGING_MODE` guard, per-test cache dir isolation, and `OSError` fallback (`KTD3`) |
| Hydrated Redis feeds revert newly completed synthesis/translations on 60s `refreshFirstPage()` polls or exceed `512 KiB` on long X threads | High | Overlay live `PostEnrichmentState` + `read_post_content_many()` for cached posts incomplete at publish time, strip duplicate `signal_inspections_json`/`text`, and degrade oversized publications to `refs`-only (`KTD6`) |
| Materialization refreshes take up to 300s each and starve `publish_prepared_readers` of the 14-minute cron budget | Medium | Reserve a `PUBLISH_SECONDS + 30s` (`150s`) floor in `refresh_home_counts.py` (defer unstarted materializations after `690s`), deduplicate `home-chart`/`general-*`/`each-chart`, order by traffic impact, and keep `PUBLISH_SECONDS = 120 <= LEASE_SECONDS - 15` (`KTD9`) |
| Removing `unpkg.com` breaks `LocalPreviewServer` (502), `each-seed.json`, `declaration*.json` (including `declaration.chatter-candidate.json`), and browser test stubs | Medium | Update `local_preview.py`, `each-seed.json`, all `declaration*.json`, and browser stubs in Wave 3 (`U8`–`U9`, `KTD10`) |
| Silent HTTP 200 fallback or loopback fixture timings mask DB `57014`, Redis misses, or Starter regressions | Medium | Never wrap probes in `SET TRANSACTION READ ONLY`; enforce local warm Redis hit + per-route SQL ceilings + log checks separately from post-deploy Starter wall-clock verification (`Verification Contract`) |
| Stale `LocMemCache` `_dashboard_filter_entries` pollutes pytest runs | Low | Clear `_dashboard_filter_entries` cache inside `_clear_home_pulse_cache()` and key by `(locale, tuple(sentiment_keys))` (`KTD6`) |

### Alternative Approaches Considered

- **Redirecting Chatter posters directly to signed S3/R2 URLs:** Rejected because object keys are mutable and `monitor/editorial/views.py` enforces digest verification against `generated_sha256` before serving (`KTD3`, settled decision).
- **Storing verified WebP thumbnails in `pushinweight-prepared-readers` Redis:** Rejected because Starter Redis is 25 MB with `maxmemoryPolicy: noeviction`, so binary media would risk OOM `RedisError` across all prepared readers (`KTD3`).
- **Adding editorial env vars and `DJANGO_SECRET_KEY` to `pushinweight-home-counts` in `render.yaml`:** Rejected because it requires Blueprint sync, widens secret blast radius onto a read-only counts cron, and breaks `tests/test_home_count_render_config.py`; unsigned anchors + pure-DB editorial publisher avoid all three (`KTD4`).
- **Stripping `country-flags.svg` to 12 hardcoded countries:** Rejected because X authors come from any of 215 countries and `tests/test_country_flag_svg_reference.py` + `tests/test_static_performance_contract.py` byte-pin all 215 approved symbols (`KTD10`).
- **Upgrading Render Starter web plan or bumping Gunicorn workers first:** Rejected because Starter `512 MB` RAM OOMs on extra prefork workers and software fixes recover 80–90% of wasted CPU/SQL/I/O at `$0/month` (settled decision).

### Deferred Implementation Notes

- Exact rendered pixel height of 20 fixture cards in the 4-column desktop `.feed-rows` grid will be observed in Playwright during `U4` to confirm whether short fixtures trigger the "Load more" fallback cleanly at `1440×960`.
- Exact live timing of `headline_context()` on `/dashboard/each` will be measured during `U7`; keep it live unless profiling shows it exceeds ~150 ms.
- Exact `Content-Encoding: br` pass-through behavior on Render's edge for `country-flags.svg` is deferred to follow-up work rather than bundling a `pyproject.toml`/`uv.lock` change into Wave 3.

---

## Implementation Units

### Wave 1 — Chart Freshness, Counts Refresh, and Chatter Speedups

### U1. Homepage chart bounded freshness and HOME_COUNTS timeout tuning

- **Goal:** Eliminate near-100% `home-chart` Redis cache misses on `/` and `/chart.html` and eliminate `SQLSTATE 57014` timeouts on `home.brand_time_counts.v1` refreshes.
- **Requirements:** `R1`, `R2`, `R14`, `R15` (implements `KTD1`, `KTD2`).
- **Dependencies:** None.
- **Files:**
  - Modify: `monitor/views.py` (`_home_chart_component`, `_restore_prepared_home_chart`, `build_prepared_home`)
  - Modify: `monitor/home_count_summary.py` (`HOME_COUNTS` definition)
  - Modify: `tests/test_prepared_home.py`
  - Modify: `tests/test_refresh_home_counts.py`
- **Approach:**
  1. In `monitor/views.py`, reorder `_home_chart_component()` so a warm Redis `record` is validated and restored *before* opening a DB transaction to call `_home_chart_generation()`.
  2. In `_restore_prepared_home_chart()`, drop strict `data["generation"] != generation` checking for Redis prepared records (honoring `record.cutoff <= now < record.valid_until`, `brands`, `promotion`, and guarding `len(days) >= 2` per `KTD1`) while retaining live `_add_home_chart_jobs()`.
  3. Keep `source_generation` equality on the 60-second per-worker `LocMemCache` live-miss `fallback_key`.
  4. In `build_prepared_home("home-chart")`, reuse `_live_home_chart_data()`'s `REPEATABLE READ READ ONLY` snapshot so chart + Pulse stay consistent without aborting on concurrent `source_generation` ticks.
  5. In `monitor/home_count_summary.py`, configure `HOME_COUNTS` per `KTD2` (`refresh_timeout="300s"`, `bootstrap_timeout="300s"`, `refresh_work_mem="16MB"`, `online_barrier_attempts=61`) and update the pinned-default test in `tests/test_refresh_home_counts.py`.
- **Execution note:** Add failing end-to-end call-chain tests (using `@pytest.mark.django_db(transaction=True)` where `REPEATABLE READ` isolation is verified and recording a scheduled harvest per `docs/solutions/test-failures/2026-10-28-204324-one-day-chart-tests-need-recorded-harvest.md`) before modifying `monitor/views.py`.
- **Patterns to follow:** `monitor/home_sentiment_counts.py` (`HOME_CLASSIFICATION` tuning), `monitor/views.py` (`_live_home_chart_data`), `tests/test_prepared_home.py`.
- **Test scenarios:**
  - **Happy path (Covers AE1):** Publish `home-chart` to Redis, mutate `Post`/`PostBrand` to advance `source_generation`, and call `GET /`, `GET /chart/`, and `GET /chart.html` — assert warm Redis hit, zero `materialization_state` query, zero `[data-pw-chart-retry]` in HTML, and `len(days) >= 2`.
  - **Bounded freshness expiry (updates `test_source_correction_invalidates_chart_and_missing_feed_does_not_remove_chart`):** Delete a post after publishing `home-chart` — assert `/chart/` continues serving the prepared projection before `valid_until` and reflects the deletion once `now >= valid_until` (while missing feed still does not remove the chart).
  - **Edge case:** Seed a prepared `home-chart` record with `len(days) == 1` or `now >= valid_until` — assert `_restore_prepared_home_chart` rejects it and falls back cleanly without sending a 1-bucket payload to Chart.js.
  - **Edge case (job closure):** Close a `JobListing` after Redis publication and call `GET /` — assert live `_add_home_chart_jobs()` reflects the closure immediately without rebuilding Redis.
  - **Concurrency / integration (`transaction=True`):** Run `build_prepared_home("home-chart")` while another transaction increments `source_generation` — assert publication succeeds with internally consistent chart and Pulse totals rather than raising `EachChartUnavailable`.
  - **Live-miss preservation:** Confirm `test_chart_miss_reuses_bounded_fallback_until_a_source_change` and `test_live_chart_completes_when_source_changes_during_a_miss` remain green.
  - **Materialization tuning:** Assert `HOME_COUNTS` resolves `refresh_timeout="300s"`, `bootstrap_timeout="300s"`, `refresh_work_mem="16MB"`, `online_barrier_attempts=61` and emits the corresponding `SET LOCAL` directives during refresh.
- **Verification:** `tests/test_prepared_home.py`, `tests/test_refresh_home_counts.py`, and `tests/test_home_chart_materialization.py` pass with zero skips and zero fallback warnings on warm `/` requests.

---

### U2. Batched Chatter media lookups and digest-verified poster thumbnails

- **Goal:** Cut Chatter media DB lookups from 60–104 queries to 3, stop the 14-poster eager Gunicorn stampede on `/chatter/`, and serve bounded, digest-verified, hash-cached WebP poster thumbnails isolated from video snapshot slots.
- **Requirements:** `R3`, `R4`, `R5`, `R13`, `R15` (implements `KTD3`, `KTD5`).
- **Dependencies:** None (parallelizable with `U1`).
- **Files:**
  - Modify: `project/settings.py` (add `CACHES["editorial_thumbnails"]`)
  - Modify: `monitor/editorial/graphics_reading.py` (add `graphics_assets_for_editions`)
  - Modify: `monitor/editorial/graphics_artifacts.py` (accept optional `calls_by_id` in `validate_still`)
  - Modify: `monitor/editorial/readers.py` (use `graphics_assets_for_editions`, emit `poster_thumb` with `?v=<sha16>&w=640&fmt=webp`)
  - Modify: `monitor/editorial/views.py` (allowlisted WebP thumbnail serving gated on `is_graphics_edition` + `role="still"`, `FileBasedCache` + `If-None-Match` 304, cross-process `fcntl.flock` lock in `EDITORIAL_THUMBNAIL_CACHE_DIR`, `public, immutable` iff `cfg.public_enabled and not settings.OLLIJA_STAGING_MODE` & `v` matches on both `200` and `304`, `nosniff`)
  - Modify: `monitor/general_views.py` (wrap `chatter()` with `@_bounded_general_request`)
  - Modify: `monitor/templates/monitor/editorial/asset.html`, `monitor/templates/monitor/general/_editorial_story.html`, `monitor/templates/monitor/chatter.html` (opt-in `lazy_poster` + `--asset-aspect-ratio` + `<noscript>` fallback)
  - Modify: `monitor/static/monitor/general.js`, `monitor/static/monitor/chatter.css`
  - Modify: `tests/test_graphics_readers.py`, `tests/test_editorial_views.py`, `tests/test_chatter_page.py`, `tests/test_chatter_page_browser.py`
- **Approach:**
  1. Implement `graphics_assets_for_editions()` per `KTD5` (3 bulk queries total) and wire `pictures_for_editions()` to call it instead of looping `graphics_assets()`.
  2. Add `CACHES["editorial_thumbnails"]` (`FileBasedCache`, `EDITORIAL_THUMBNAIL_CACHE_DIR` override) in `project/settings.py` and implement allowlisted `(w=640, fmt=webp)` digest-verified WebP thumbnail serving in `monitor/editorial/views.py` per `KTD3` — enforcing `role="still"` (`include_video=False`), cross-process `fcntl.flock` serialization (`503 Retry-After: 2` on contention), `not settings.OLLIJA_STAGING_MODE` on `200` and `304`, and keeping unparameterized `generated` URLs, `og:image`, video `_graphics_snapshot_slots`, and legacy `EditorialPicture` 302 `private, no-store` unchanged.
  3. Add `poster_thumb` and per-card `aspect_ratio` (from the already-loaded `I-A`/`I-B` `OriginalContentCall.request_packet["aspect_ratio"]`, fallback `16 / 9`) to `asset_payload()` (preserving `poster` for `og:image` and `story.html`), pass `lazy_poster=True` ONLY from `chatter.html` for `forloop.counter0 >= 2` with `<noscript>` poster fallback, and hydrate `data-poster` via `IntersectionObserver` (`rootMargin: '300px 0px'`, fallback immediate hydration if unsupported) in `general.js` with `width: 100%; max-height: 70vh; aspect-ratio: var(--asset-aspect-ratio, 16 / 9); object-fit: contain;` in `chatter.css`.
  4. Wrap `chatter()` in `@_bounded_general_request` to protect Gunicorn on live fallback.
- **Execution note:** Pin query count (`<= 3` bulk media queries for 20 Graphics stories), poster lazy-load network count, cross-process `fcntl.flock` serialization, staging/video-DoS/corrupt-still boundaries, and no-JS poster visibility in tests with a per-test `tmp_path` override for `CACHES["editorial_thumbnails"]`.
- **Patterns to follow:** `project/settings.py` (`CACHES["chartengine"]`), `CONCEPTS.md` (`fcntl.flock`), `monitor/editorial/views.py` (`graphics_snapshot_response`, `access`), `tests/test_graphics_readers.py`.
- **Test scenarios:**
  - **Happy path (batched queries):** Seed 10+ Graphics Chatter editions (mix of Candidate A and Candidate B with videos) and assert `pictures_for_editions()` issues a constant `<= 3` SQL queries regardless of edition count.
  - **Happy path (thumbnail serving, Covers AE2):** Request `GET /stories/<id>/assets/<pic>/generated/?v=<sha16>&w=640&fmt=webp` with `public_enabled=True` and `OLLIJA_STAGING_MODE=False` — assert HTTP `200`, `Content-Type: image/webp`, `X-Content-Type-Options: nosniff`, smaller byte size than source PNG, `Cache-Control: public, max-age=31536000, immutable`, `ETag` present, and `_graphics_snapshot_slots` untouched.
  - **Cache, 304 integrity & cross-process locking (Covers AE2):** Re-request with matching `If-None-Match` while warm — assert `304 Not Modified` with `0` R2 reads and matching `Cache-Control`; clear local cache and overwrite R2 bytes with corrupt payload, then send `If-None-Match` — assert `404`; hold the `fcntl.flock` lock from a second process and verify non-blocking `503` (`Retry-After: 2`) plus post-lock cache reuse once released.
  - **Permission, staging & DoS boundaries:** Assert `public_enabled=False` returns `404` for anonymous and `Cache-Control: private, no-store` for staff; `OLLIJA_STAGING_MODE=True` returns `Cache-Control: private, no-store` on both `200` and `304`; wrong `?v=` omits `immutable`; non-allowlisted `?w=999`, `?fmt=gif`, or `?w=640&fmt=webp` targeting a `role="video"` or legacy `EditorialPicture` asset returns `400` (`private, no-store`) with `0` R2 reads; unparameterized `/generated/` still returns exact original `image/png`.
  - **Disk failure degradation:** Simulate `OSError` on `CACHES["editorial_thumbnails"]` read/write — assert verified WebP still serves `200` without HTTP `500`.
  - **Browser lazy-poster, mixed ratios & no-JS fallback (Covers AE2):** Load `/chatter/` with 6+ video stories mixing `16:9` and `3:4` `request_packet["aspect_ratio"]` in Playwright — assert initial load requests thumbnails only for cards 0–1 (zero video fetches), scrolling down hydrates offscreen cards with 0 CLS and non-zero geometry, `java_script_enabled=False` still displays `<noscript>` posters for cards 2+, and `/stories/<id>/` keeps eager `poster` and `og:image`.
- **Verification:** `tests/test_graphics_readers.py`, `tests/test_editorial_views.py`, `tests/test_chatter_page.py`, and `tests/test_chatter_page_browser.py` pass with zero skips and verified thumbnail cache isolation.

---

### U3. Prepared-reader publisher optimization and Chatter/General Redis caching

- **Goal:** Upgrade the shared prepared-reader registry/publisher (per-kind locales, deduplicated builds, priority ordering, reserved maintenance floor, and extended lease headroom) and publish Chatter (`chatter-feed`) into Redis with unsigned cursor anchors so both `/chatter/` and `/general/` serve fast without `0.4s` timeouts.
- **Requirements:** `R5`, `R13`, `R14`, `R15` (implements `KTD4`, `KTD9`).
- **Dependencies:** `U1`, `U2`.
- **Files:**
  - Modify: `project/settings.py` (add `PREPARED_READER_CHATTER_ENABLED`, `PREPARED_READER_PULSE_ENABLED`, `PREPARED_READER_EACH_ENABLED` inheriting existing flags)
  - Modify: `monitor/prepared_reader_components.py` (register `chatter-feed`, `pulse-releases`, `each-chart`, `each-feed`, per-kind locale map `_KIND_LOCALES`, `LEASE_SECONDS = 150`)
  - Modify: `monitor/prepared_reader_publisher.py` (`PUBLISH_SECONDS = 120`, per-kind locale loop over `_KIND_LOCALES`, priority-ordered builder dispatch, deduplicated shared-query hook for `home-chart` and all 4 `general-*` builders, per-locale `try/except` isolation)
  - Modify: `monitor/management/commands/refresh_home_counts.py` (reserve `PUBLISH_SECONDS + 30s` / `150s` floor out of the 14-minute budget so unstarted materializations defer once elapsed reaches `690s`)
  - Modify: `monitor/original_content_readers.py` (expose unsigned cursor anchor builder/signer helpers and direct read-only prepared snapshot builder)
  - Modify: `monitor/editorial/readers.py` (add `build_prepared_chatter` with `{last_success_at, earliest_run_at, notice_seconds}` and `asset_needs_live_resolution` flag + read-side restore using `monitor/editorial/chatter_status.py`'s exact delay formula)
  - Modify: `monitor/general_views.py` (`editorial_panels` Chatter branch and `chatter` read prepared Redis after `access(request)` with live fallback on miss/non-default pool and live `pictures_for_editions` only for flagged non-Graphics items)
  - Modify: `tests/test_prepared_reader_components.py`, `tests/test_prepared_component_placements.py`, `tests/test_general_editorial.py`, `tests/test_chatter_page.py`, `tests/test_refresh_home_counts.py`, `tests/test_home_count_render_config.py`
- **Approach:**
  1. Extend `ComponentKey` and `ReaderStore.acquire()` to consult `_KIND_LOCALES` (owning the single-slot `pulse-releases: ("en",)` registration used by `U6`), and raise `LEASE_SECONDS = 150` alongside `PUBLISH_SECONDS = 120` per `KTD9`.
  2. Refactor `publish_prepared_readers` to iterate per-kind locales from `_KIND_LOCALES` (not fixed `READER_LOCALES`), run builders in traffic-priority order (`home-chart`, `home-feed`, `general-*`, `chatter-feed`, `each-chart`, `each-feed`, `pulse-releases`), compute shared locale-independent data once for `home-chart` and all 4 `general-*` builders (cutting 12 General ranking queries to 4; `each-chart` wired in `U7`), and isolate each locale's `store.publish()` in `try/except`.
  3. Update `refresh_home_counts.py` to reserve a `150s` publication floor out of the 14-minute maintenance budget so sequential 300s materializations never starve prepared-reader publication.
  4. Implement `chatter-feed` (default `rest` pool, `source_locale == edition_lang`, 20 items, preserving English fallback metadata `requested_locale` vs `locale`, featured hero pointer, `{last_success_at, earliest_run_at, notice_seconds}`, and `asset_needs_live_resolution: true` for non-Graphics stories) with unsigned cursor anchors and zero dependence on `DJANGO_SECRET_KEY` or editorial env vars on `pushinweight-home-counts` per `KTD4`.
  5. Wire `general_views.editorial_panels()` (Chatter track) and `general_views.chatter()` to check `access(request)` first, then read prepared Redis (shallow-copying before mutating `display_published_at` / `preload`, resolving `pictures_for_editions` live only for flagged non-Graphics rows, applying live `picture_mode` and `chatter_status.py` delay formula, signing `next_cursor` in `pushinweight-web`), falling back to live batched `editorial_feed()` for non-default pools or misses.
- **Execution note:** Test cross-service cursor signing explicitly by publishing with one `SECRET_KEY` and reading/paginating under a different `SECRET_KEY` (simulating `pushinweight-home-counts` vs `pushinweight-web`).
- **Patterns to follow:** `monitor/general_readers.py` (unsigned anchor pattern), `monitor/editorial/chatter_status.py` (`delay_status`), `monitor/prepared_reader_components.py`, `tests/test_prepared_component_placements.py`.
- **Test scenarios:**
  - **Cross-service cursor & zero-env parity (Covers AE3):** Publish `chatter-feed` with `ORIGINAL_CONTENT_STORAGE` unset, `config/editorial.yaml` defaults (`enabled: false`), and `SECRET_KEY="cron-key"`; read `/chatter/` and click page 2 under `SECRET_KEY="web-key"` and `EDITORIAL_PUBLIC_ENABLED=true` — assert HTTP `200` on both page 1 (Redis hit) and page 2 (valid cursor).
  - **Mixed Graphics & legacy asset parity + delay formula:** Publish a mixed page containing both Graphics and legacy `EditorialPicture` editions plus `OriginalContentRun` timestamps — assert `general_views.chatter()` resolves the legacy asset live while leaving Graphics stories at 0 extra media queries, and recomputes `delay.delayed` matching `delay_status()` across `45m`/`90m`/`3h` and `last_success_at=None` cases.
  - **Access & config revalidation:** Toggle `public_enabled=False` or `picture_mode="off"` after Redis publish — assert anonymous `/chatter/` and `/general/` hide Chatter immediately, and `picture_mode="off"` strips `asset` from served cards.
  - **Locale fallback & hero preservation:** Publish `chatter-feed:ja` when only English editions exist — assert `requested_locale="ja"`, `locale="en"`, and featured hero/history render accurately on `/chatter/` and `/general/`.
  - **Publisher isolation, budget floor & fence registry:** Force one locale's payload to fail/overflow during a deduplicated multi-locale build — assert sibling locales still publish; simulate `elapsed >= 690s` in `refresh_home_counts` and assert remaining unstarted materializations defer so `publish_prepared_readers` still runs; verify `ReaderStore.acquire()` never raises `KeyError` on single-slot kinds.
  - **Feature flag inheritance:** Assert `PREPARED_READER_CHATTER_ENABLED` defaults `False` when `PREPARED_READER_GENERAL_ENABLED=False`, inherits `True` when `GENERAL=True`, and honors explicit `False` override.
- **Verification:** `tests/test_prepared_reader_components.py`, `tests/test_prepared_component_placements.py`, `tests/test_general_editorial.py`, `tests/test_chatter_page.py`, `tests/test_refresh_home_counts.py`, and `tests/test_home_count_render_config.py` pass with zero skips and zero `render.yaml` edits.

---

### Wave 2 — Hydrated Feed, 20-Row Pagination, Merged Synthesis Demands, Pulse, and Each

### U4. Hydrated home-feed Redis caching, static label cache, and 20-row SSR pagination

- **Goal:** Eliminate 26–32 SQL re-hydration queries on warm `/` hits, trim initial SSR feeds on `/` and `/dashboard/each` from 50 to 20 rows (~60% smaller HTML), cache static filter labels, and make desktop/mobile 20-row pagination bulletproof against sentinel autofire and short-grid traps.
- **Requirements:** `R6`, `R7`, `R13`, `R14`, `R15` (implements `KTD6`, `KTD7`).
- **Dependencies:** `U1`, `U3`.
- **Files:**
  - Modify: `monitor/views.py` (`FEED_DEFAULT_LIMIT = 20`, `build_prepared_home("home-feed")`, `_restore_prepared_home_feed`, `_dashboard_filter_entries` `LocMemCache` + `_clear_home_pulse_cache`)
  - Modify: `monitor/templates/monitor/home.html`, `monitor/templates/monitor/dashboard_each.html` (accessible `.feed-load-more` trigger placed inside `[data-pw-feed-scroll]` directly after `[data-pw-feed-body]` outside `.feed-rows`)
  - Modify: `monitor/static/pro-general.css` (style `.feed-load-more` with existing `--surface`, `--line`, `--tint`, `--blue` tokens, min height `36px`)
  - Modify: `monitor/static/pw-feed.js` (`BATCH = 20`, post-scroll deferred `observer.observe(sentinel)` with `root: scrollRoot` and near-bottom check, `.feed-load-more` loading/error-retry/focus-retention & full lifecycle state sync)
  - Modify: `locale/en/LC_MESSAGES/django.po`, `locale/zh_Hans/LC_MESSAGES/django.po`, `locale/ja/LC_MESSAGES/django.po` (only if a new localized "Load more" string is added — check existing catalog reuse first per `M10`)
  - Modify: `tests/test_prepared_home.py`, `tests/test_feed_membership_pagination.py`, `tests/test_home_v22_browser.py`
- **Approach:**
  1. Set `FEED_DEFAULT_LIMIT = 20` and `BATCH = 20` per `KTD7` (keeping `FEED_REQUEST_MAX = 100`).
  2. Update `build_prepared_home("home-feed")` to store hydrated public `rows` (stripping redundant `signal_inspections_json` and duplicate `text == text_original`) and automatically downgrade to `refs`-only if encoded JSON exceeds `MAX_BYTES` (`512 KiB`) per `KTD6`.
  3. Update `_restore_prepared_home_feed()` to support both hydrated and `refs`-only records: for hydrated records, run 1 `_filter_home_posts_queryset(..., queryset=Post.objects.filter(pk__in=post_ids), ...).values_list("pk", "created_at")` query + 1 open-`JobListing` PK query if `job_ids` is non-empty; return `None` (live fallback) if *any* row fails eligibility; for cached posts whose stored `synthesis_status != "ready"`, `enrichment_status != "succeeded"`, or `translation_status == "pending"`, run one PK-scoped live overlay (`PostEnrichmentState` + `read_post_content_many()`) and patch fresh commentary, literal translations, statuses, and `processing_badges`; otherwise shallow-copy, refresh `meta_text`/`ts_abs_text` and restore `signal_inspections_json`/`text` in Python, and sign `next_cursor` on read.
  4. Add 300 s `LocMemCache` caching for `_dashboard_filter_entries(locale, sentiment_keys)` cleared by `_clear_home_pulse_cache()`.
  5. Update `pw-feed.js` per `KTD7` (deferred `observer.observe(sentinel)` on first user scroll + near-bottom scroll check, styled `.feed-load-more` with `aria-busy="true"` while fetching, error retry button on `/feed/` failure, focus shift to first newly appended `.feed-row` or `[data-pw-feed-end]` before hiding, and visibility/arming re-sync across `hydrateRows`, `appendRows`, `clearAndRefetch`, `refreshFirstPage`, and `window` resize), ensuring appended rows 21+ run identical translation/synthesis hydration (`docs/solutions/integration-issues/2026-11-21-065100-enrichment-reservations-and-reader-coverage.md`).
- **Execution note:** Inspect rendered 20-row desktop (`1440×960`) and mobile (`390×844`) geometry in Playwright first to verify zero initial `/feed/` calls, zero 1–100px near-overflow deadlocks, and visible keyboard-accessible access to rows 21+.
- **Patterns to follow:** `monitor/static/monitor/general.js` (`[data-more]` load-more button), `monitor/views.py` (`_restore_prepared_home_feed`), `tests/test_prepared_home.py`.
- **Test scenarios:**
  - **Happy path (hydrated hit + SQL count):** Warm `GET /` and `GET /feed/?limit=20` with hydrated Redis `home-feed` where all 20 rows are complete — assert `<= 2` feed SQL queries (down from 26–32), exact row shape including `signal_inspections_json`, refreshed `meta_text`/`ts_abs_text`, and `len(rows) == 20`.
  - **Live synthesis/translation overlay on 60s poll:** Publish `home-feed` while a post is pending synthesis/translation, complete its `PostSynthesisArtifact`/`PostTranslationArtifact`/`PostEnrichmentState`, then run `GET /feed/?limit=20` (and `refreshFirstPage()` in Playwright) — assert the fresh commentary/translation and `ready` badge are preserved (never reverted to pending) within `<= 4` feed queries (`< 15` total on `/`).
  - **Eligibility revocation (Covers AE4):** Delete a cached post, unlink a cached post from open brands, flag an untracked promotion, or close a cached `JobListing` after Redis publish — assert `_restore_prepared_home_feed` falls back cleanly to live `_feed_page_wire` with valid `next_cursor` and zero ineligible rows served.
  - **512 KiB overflow downgrade:** Publish 20 posts with oversized multi-language texts exceeding `MAX_BYTES` — assert `build_prepared_home("home-feed")` degrades cleanly to `refs`-only and `_restore_prepared_home_feed` still restores all 20 rows.
  - **Desktop & mobile geometry, near-overflow, focus & error retry (Covers AE4):** Load `/` at `1440×960` and `390×844` with 52 seeded posts — assert `0` `/feed/` requests on initial load, non-zero visible geometry for initial 20 cards, loading rows 21–40 works via scrolling on both normal overflow and 1–100px near-overflow grids as well as clicking `.feed-load-more` on non-overflowing grids (disabling with `aria-busy` during fetch, moving focus to row 21 when hidden, recovering via retry button on simulated `/feed/` 503, and re-syncing after filter change/resize) across `en`, `zh_hans`, and `ja`, with identical synthesis/translation observation on appended rows.
  - **Static label cache isolation:** Seed a new `SentimentKey`, call `_clear_home_pulse_cache()`, and confirm `_dashboard_filter_entries()` reflects the updated key.
- **Verification:** `tests/test_prepared_home.py`, `tests/test_feed_membership_pagination.py`, `tests/test_home_v22_feed_row_shape.py`, and `tests/test_home_v22_browser.py` pass with zero skips and verified zero initial `/feed/` requests.

---

### U5. Deduplicated and mixed-reason post-synthesis-demands batching

- **Goal:** Eliminate the duplicate parallel `POST /api/v2/post-synthesis-demands/` calls fired on initial load and tab visibility transitions on `/` and `/dashboard/each` while preserving exact `expanded`/`visible`/`lookahead` priority and expiry semantics.
- **Requirements:** `R8` (implements `KTD8`).
- **Dependencies:** `U4` (touches `monitor/static/pw-feed.js`).
- **Files:**
  - Modify: `monitor/views.py` (`post_synthesis_demands`)
  - Modify: `monitor/static/pw-feed.js` (`flushSynthesisQueues`, `queueSynthesis`, `requestSynthesis`, `inFlightPriority` tracking)
  - Modify: `tests/test_post_synthesis*.py` (locate exact existing synthesis demand test file during implementation; create if split) and `tests/test_home_v22_browser.py`
- **Approach:**
  1. In `monitor/views.py` (`post_synthesis_demands`), support optional `demands: [{post_id, reason}, ...]` alongside legacy `{post_ids, reason}` per `KTD8`, deduplicating by highest priority (`expanded > visible > lookahead`), enforcing `config.demand_batch_limit` (`20`) unique IDs, running one rate-limit check and one `read_post_content_many` call, and applying per-row `reason` priority/expiry.
  2. In `monitor/static/pw-feed.js`, deduplicate `synthesisQueues` across `expanded`, `visible`, and `lookahead` inside `flushSynthesisQueues()`, cap unique IDs per POST at 20 (re-queueing any overflow for the next flush), and track `inFlightPriority[postId]` so lower-or-equal priority duplicates are suppressed while higher-priority `expanded` clicks are never blocked.
  3. Keep `poll_only: true` follow-up polls sending existing `{post_ids, reason, poll_only: true}` shape.
- **Patterns to follow:** `monitor/post_synthesis.py` (`REASON_PRIORITY`, `request_post_synthesis`), `monitor/views.py` (`post_synthesis_demands`), `monitor/static/pw-feed.js`.
- **Test scenarios:**
  - **Happy path (API mixed reasons):** `POST /api/v2/post-synthesis-demands/` with `demands` mixing `visible` and `lookahead` posts — assert single response with all rows, 120m expiry on `visible` rows, 15m expiry on `lookahead` rows, and duplicate post IDs kept at highest reason.
  - **Backward compatibility:** Send legacy `{post_ids, reason: "visible", poll_only: false}` — assert identical behavior to before.
  - **Error / validation paths:** Reject invalid `reason`, malformed `demands` items, or >20 unique IDs with HTTP `400`; preserve rate-limit handling.
  - **Browser boot & priority-upgrade race (Covers AE5):** Open `/` with pending visible and lookahead rows in Playwright — assert exactly `1` initial `POST /api/v2/post-synthesis-demands/` containing both sets with zero duplicate IDs; simulate tab hide/show (`visibilitychange`) and confirm single deduplicated flush; click to expand a row while its `visible`/`lookahead` request is held in flight and assert the `expanded` upgrade request fires immediately.
- **Verification:** Post-synthesis backend tests and Playwright browser tests confirm 1 initial POST (down from 2) with full priority/expiry fidelity.

---

### U6. Single-slot prepared Pulse page-1 caching

- **Goal:** Cut `/pulse` server TTFB from `1.87s` to `< 400ms` by caching page 1 of `core/pulse_readers.py::release_page()` in one locale-agnostic Redis slot with unsigned cursor anchors signed on read in `pushinweight-web`.
- **Requirements:** `R9`, `R13`, `R14`, `R15` (implements `KTD4`, `KTD9`).
- **Dependencies:** `U3` (single-slot `_KIND_LOCALES` registry and `PREPARED_READER_PULSE_ENABLED`).
- **Files:**
  - Modify: `core/pulse_readers.py` (add `projected_categories_only: bool = False` on `release_page()` and `_saved_categories()`, extract unsigned page-1 anchor helper alongside `release_page`, add encode/decode helpers preserving `date`/`datetime` types)
  - Modify: `monitor/pulse_views.py` (read `pulse-releases` when `cursor is None` and `PREPARED_READER_PULSE_ENABLED`, restore `date`/`datetime`, sign `next_cursor` on read, fall back to live `release_page` on miss/cursor)
  - Modify: `monitor/prepared_reader_publisher.py` (wire `pulse-releases` builder into priority loop)
  - Modify: `tests/test_pulse_views.py`, `tests/test_pulse_readers.py`, `tests/test_pulse_browser.py`
- **Approach:**
  1. Add `projected_categories_only: bool = False` to `core/pulse_readers.py::release_page()` and `_saved_categories()`, and build `build_prepared_pulse_releases(now)` calling `release_page(cursor=None, limit=PAGE_SIZE, projected_categories_only=True)` so the owner-privileged `pushinweight-home-counts` cron never reads restricted `collection_evidence_archives.body` bytes and matches `pushinweight_web_serving` output identically. Strip the signed `next_cursor`, store raw unsigned anchor coordinates (`ceiling`, `clock`, `last_id`, `dated`), and serialize `date`/`datetime` fields (`timeline_date`, `discovered_at`, `first_seen_at`, `sources[*]["linked_at"]`) with explicit ISO markers.
  2. Wire `pulse-releases` into `publish_prepared_readers` relying on `U3`'s `_KIND_LOCALES["pulse-releases"] = ("en",)` registration (1 Redis slot, ~80–120 KB) so the 15-minute publisher runs `_timeline_page()` once, not 3 times.
  3. In `monitor/pulse_views.py::pulse()`, when `cursor is None` and `PREPARED_READER_PULSE_ENABLED` is enabled, read the single Redis slot, restore `date.fromisoformat()` / `datetime.fromisoformat()` (required by `pulse.html`'s `|date:'Y-m-d'` filter), sign `next_cursor` via `_next_cursor(...)` inside `pushinweight-web`, and pass rows through `_card(row)` for `en`, `zh-cn`, or `ja` localization. Keep `?cursor=` page 2+ on live `release_page()`.
- **Patterns to follow:** `core/pulse_readers.py` (`_next_cursor`, `_projected_categories`, `release_page`), `monitor/pulse_views.py` (`_card`, `_instant`), `monitor/general_readers.py`, `tests/test_geolocation_access.py` (`serving_login`).
- **Test scenarios:**
  - **Happy path (all 3 locales from 1 slot):** Publish `pulse-releases` once and request `/pulse`, `/pulse?lang=zh-cn`, and `/pulse?lang=ja` — assert Redis hit (`<= 2` SQL queries, 0 dossier queries), formatted `YYYY-MM-DD` `timeline_date`, localized status/category labels, and `Content-Language` parity.
  - **Serving-privilege boundary parity:** Run `build_prepared_pulse_releases()` under owner DB privileges with `collection_evidence_archives.body` populated — assert zero SQL reads of `collection_evidence_archives.body` and exact output parity with `pushinweight_web_serving` (`_projected_categories()`).
  - **Cross-service cursor signing (Covers AE3):** Publish `pulse-releases` under `SECRET_KEY="cron-key"`, request `/pulse` and follow its "Older discoveries →" `next_cursor` under `SECRET_KEY="web-key"` — assert HTTP `200` on page 2 with non-overlapping continuation rows.
  - **Null/optional fields & `?release=` param:** Verify entries with `timeline_date=None`, empty `sources`, and `/pulse?release=<id>` render identically to live `release_page()`.
  - **Fallback & error handling:** Verify Redis unavailable / corrupt payload degrades cleanly to live `release_page()`, and tampered `?cursor=` still returns HTTP `400`.
- **Verification:** `tests/test_pulse_views.py`, `tests/test_pulse_readers.py`, `tests/test_pulse_browser.py`, and `tests/test_pulse_access_pages.py` pass with zero skips and verified zero dossier SQL on warm page-1 loads.

---

### U7. Split prepared Each chart and feed caching with inline initial chart

- **Goal:** Cut `/dashboard/each` TTFB from `2.00s` to `< 700ms` and eliminate its initial client-side `/dashboard/each/chart/` round-trip on default 1-day sentiment loads via split `each-chart` and `each-feed` Redis slots plus inline `#each-initial-chart` JSON.
- **Requirements:** `R7`, `R10`, `R13`, `R14`, `R15` (implements `KTD6`, `KTD7`, `KTD9`).
- **Dependencies:** `U3`, `U4`.
- **Files:**
  - Modify: `monitor/views.py` (`dashboard_each`, `dashboard_each_chart_json`, `build_prepared_each_chart`, `build_prepared_each_feed`, single-brand prepared feed cursor scope or keyset continuation)
  - Modify: `monitor/prepared_reader_publisher.py` (wire `each-chart` and `each-feed` with deduplicated chart build)
  - Modify: `monitor/templates/monitor/dashboard_each.html` (render `{{ initial_each_chart|json_script:"each-initial-chart" }}` when available)
  - Modify: `tests/test_dashboard_each.py`, `tests/test_dashboard_each_browser.py`, `tests/test_each_assurance.py`
- **Approach:**
  1. Publish split `each-chart` (for `brand = brand_keys[0]`, `tab = "sentiment"`, `window = 1`, storing explicit `data["brand"]` and `data["tab"]` because `ComponentKey` sorts brand tuples, building shared series once and localizing labels across 3 locales) and `each-feed` (20 hydrated rows for `brand = brand_keys[0]`, `unsanctioned = "any"`, with live PK eligibility check, live incomplete-row synthesis/translation overlay per `KTD6`, and `refs`-only `512 KiB` overflow fallback).
  2. In `dashboard_each()`, gate prepared hits on *resolved* `window_days == HOME_WINDOW_DEFAULT` (after `_resolve_home_window(request)` inspects `home_window` cookie), `selected == brand_keys[0]`, `selected_tab == "sentiment"`, and `PREPARED_READER_EACH_ENABLED`. Reuse `home-chart`'s tracked-brand `pulse` payload when warm so `/dashboard/each` avoids recomputing `_build_home_pulse_payload()`.
  3. Embed `#each-initial-chart` JSON in `dashboard_each.html` on warm default loads so `pw-each-chart.js` paints immediately with zero `/dashboard/each/chart/` fetch, and let `dashboard_each_chart_json` also serve warm `each-chart` hits for matching default queries. Keep `headline_context()` live unless profiling shows otherwise.
  4. Handle empty `brand_keys` cleanly in `build_prepared_each_*` (no-op skip), and update `tests/test_dashboard_each_browser.py`'s `initial_chart_requests` assertion for default 1-day sentiment loads where `#each-initial-chart` is embedded.
- **Patterns to follow:** `monitor/static/pw-each-chart.js` (`#each-initial-chart` reader), `monitor/views.py` (`_home_chart_component`, `_restore_prepared_home_feed`), `tests/test_dashboard_each.py`.
- **Test scenarios:**
  - **Happy path (Covers AE6):** Publish `home-chart`, `each-chart`, and `each-feed`; request `GET /dashboard/each` in Playwright — assert chart renders from `#each-initial-chart` with `0` `/dashboard/each/chart/` fetches, `0` `/feed/` fetches, 20 feed rows rendered, and interactive switching to another tab/brand still fetches live `/dashboard/each/chart/`.
  - **Cookie & brand-mismatch guards:** Set `home_window=7` cookie or change default brand sort order so `brand_keys[0] != data["brand"]` — assert `dashboard_each` bypasses the 1-day default Redis record and renders accurate live data.
  - **Feed eligibility & continuation:** Delete/unlink a cached post on brand 0 — assert live fallback triggers; click scroll/load-more on `/dashboard/each` — assert rows 21+ load cleanly with `unsanctioned="any"` parity.
  - **Empty brands edge case:** Run `build_prepared_each_*` with zero enabled brands — assert clean no-op without exception.
- **Verification:** `tests/test_dashboard_each.py`, `tests/test_dashboard_each_browser.py`, and `tests/test_each_assurance.py` pass with zero skips.

---

### Wave 3 — Local Static Assets, Mobile Paint Polish, and Full Assurance Refresh

### U8. Remove unpkg.com from public pages, preload primary font, and defer PostHog

- **Goal:** Eliminate all third-party `unpkg.com` requests across the five public pages, keep `country-flags.svg` intact, add a non-duplicating primary font preload, and defer PostHog SDK injection past initial load.
- **Requirements:** `R11`, `R12`, `R13` (implements `KTD10`).
- **Dependencies:** `U4`, `U7`.
- **Files:**
  - Modify: `monitor/templates/monitor/home.html`, `monitor/templates/monitor/dashboard_each.html` (remove `unpkg.com/htmx.org@1.9.10`, point Chart.js at `{% static 'vendor/chartjs/chart.umd-4.4.0.min.js' %}`, add primary font `<link rel="preload" as="font" type="font/woff2" ... crossorigin>`)
  - Modify: `monitor/templates/monitor/general.html` (add primary font `<link rel="preload" ... crossorigin>`; `chatter.html` and `pulse.html` inherit `<head>` from `general.html`)
  - Modify: `monitor/static/pw-analytics.js` (defer `array.js` injection until `load` + `requestIdleCallback(..., {timeout: 1500})` with `setTimeout(..., 0)` fallback, handling `document.readyState === 'complete'`)
  - Modify: `tests/ui_assurance/local_preview.py` (remove requirement for `unpkg.com` script tags; reject any remaining `https://unpkg.com/` URL on public routes)
  - Modify: `tests/test_ui_assurance_local_preview.py`, `tests/test_dashboard_each_browser.py`, `tests/test_home_v22_browser.py`, `tests/test_prepared_home.py`, `tests/test_posthog_analytics_browser.py`
- **Approach:**
  1. Remove `<script src="https://unpkg.com/htmx.org@1.9.10" defer></script>` (100% unused on `/` and `/dashboard/each`) and replace `<script src="https://unpkg.com/chart.js@4.4.0" defer></script>` with `<script src="{% static 'vendor/chartjs/chart.umd-4.4.0.min.js' %}" defer></script>` on `home.html` and `dashboard_each.html` (leaving legacy auth-gated `brand_home.html` and `home_internal.html` untouched).
  2. Add `<link rel="preload" as="font" type="font/woff2" href="{% static 'fonts/dm-sans-latin-standard-normal.woff2' %}" crossorigin>` exclusively in the three `<head>`-owning templates (`home.html`, `dashboard_each.html`, and `general.html`, covering `/chatter/` and `/pulse` via inheritance) so body text avoids late font discovery without emitting duplicate preload tags.
  3. Update `monitor/static/pw-analytics.js` to defer PostHog `array.js` script injection past `window.load` (`document.readyState === 'complete'` fast-path + `requestIdleCallback` with `setTimeout(..., 0)` fallback) so `$pageview` still fires well within `tests/test_posthog_analytics_browser.py`'s 5-second window without blocking critical paint.
  4. Update `tests/ui_assurance/local_preview.py::rewrite_home_html()` so it no longer raises `ValueError` (`502`) when `unpkg.com` tags are absent and instead fails loudly if any public template regresses back to `https://unpkg.com/`, updating dependent browser test route stubs in the same unit.
  5. Do NOT touch `monitor/static/country-flags.svg` or `monitor/country_flags.py`.
- **Patterns to follow:** `monitor/templates/monitor/general.html` (already uses local `vendor/chartjs/chart.umd-4.4.0.min.js`), `monitor/templates/monitor/_reader_asset_recovery.html`, `tests/test_posthog_analytics_browser.py`.
- **Test scenarios:**
  - **Zero `unpkg.com` requests (Covers AE6):** Load `/`, `/dashboard/each`, `/general/`, `/chatter/`, and `/pulse` in Playwright — assert `0` network requests to `unpkg.com`, `window.Chart` loaded from same-origin `/static/vendor/chartjs/chart.umd-4.4.0...js`, and chart canvas draws with non-zero geometry.
  - **Font preload non-duplication (Covers AE6):** Inspect network requests during Playwright loads across all 5 pages — assert `dm-sans-latin-standard-normal` woff2 is requested at most once per page (proving `crossorigin` matches `@font-face` CORS mode).
  - **PostHog deferral & `readyState === 'complete'`:** Run `tests/test_posthog_analytics_browser.py` — assert `array.js` injects after `load` (not before) and `$pageview` is still captured within 5 seconds, including when `pw-analytics.js` executes after `document.readyState === 'complete'` or when `requestIdleCallback` is undefined.
  - **Flag contract invariance:** Run `tests/test_country_flag_svg_reference.py` and `tests/test_static_performance_contract.py` — assert all 215 symbols and hashed flag contract remain byte-identical and green.
  - **LocalPreviewServer guard:** Assert `rewrite_home_html()` succeeds on updated `home.html`/`dashboard_each.html` and rejects an HTML snippet re-introducing `https://unpkg.com/`.
- **Verification:** `tests/test_ui_assurance_local_preview.py`, `tests/test_posthog_analytics_browser.py`, `tests/test_country_flag_svg_reference.py`, `tests/test_static_performance_contract.py`, and browser chart tests pass with zero skips.

---

### U9. Bridgewright identity refresh, performance declarations, and 5-page verification

- **Goal:** Refresh all coupled Bridgewright UI and performance assurance declarations (`product_identity()`, `each-seed.json`, `declaration*.json`), register new regression tests in `tests/ui_assurance/gate.py`, and collect clean local candidate before/after performance evidence across all five public pages.
- **Requirements:** `R1`–`R15` (all waves verification & assurance closure).
- **Dependencies:** `U1`–`U8`.
- **Files:**
  - Modify: `tests/fixtures/ui_assurance/general-declaration.json`, `tests/fixtures/ui_assurance/chatter-declaration.json`, `tests/fixtures/ui_assurance/each-declaration.json`
  - Modify: `tests/fixtures/performance_assurance/declaration.json`, `tests/fixtures/performance_assurance/declaration.staging.json`, `tests/fixtures/performance_assurance/declaration.local-candidate.json`, `tests/fixtures/performance_assurance/declaration.general-candidate.json`, `tests/fixtures/performance_assurance/declaration.chatter-candidate.json`, `tests/fixtures/performance_assurance/declaration.each-candidate.json`, `tests/fixtures/performance_assurance/each-seed.json`
  - Modify: `tests/ui_assurance/gate.py` (register any new browser regression tests so they never silently rot)
  - Modify: `tests/test_performance_declarations.py` (if `asset_origins` empty-list check updates with `unpkg.com` removal)
- **Approach:**
  1. Remove `"https://unpkg.com"` from `asset_origins` in `declaration.json` and `declaration.staging.json`, refresh `each-seed.json` SHA-256 for `local_preview.py` across `declaration.general-candidate.json`, `declaration.chatter-candidate.json`, and `declaration.each-candidate.json` along with any updated static manifest hashes (e.g., `pw-each-chart.js`, `pw-feed.js`), and refresh `product_identity()` digests in `{general,chatter,each}-declaration.json` against the candidate worktree.
  2. Run `bridgewright assurance-validate`, `bridgewright assurance-prescribe`, and `python -m tests.ui_assurance.gate` using real (non-symlinked) paths in `.worktrees/perf/public-page-loads-20261208`, measuring **local candidate** declarations rather than `declaration.json`'s live production URL (`docs/solutions/workflow-issues/2026-09-25-203900-authorized-release-blocked-by-inherited-gates.md`).
  3. Run a non-read-only-transaction local candidate 5-page Playwright + SQL-count + log-check harness comparing candidate metrics against the `2026-12-08` baseline across `/`, `/chatter/`, `/general/`, `/pulse`, and `/dashboard/each` in `en`, `zh_hans`, and `ja`.
- **Execution note:** Follow `.claude/skills/fix-ui/SKILL.md` end-to-end: assert zero failed, skipped, errored, missing, or unknown Bridgewright obligations, and inspect server logs for zero caught DB/cache fallback warnings.
- **Patterns to follow:** `tests/ui_assurance/gate.py`, `tests/test_performance_declarations.py`, `docs/analysis/2026-12-03-090000-prepared-reader-first-load-harness.py`.
- **Test scenarios:**
  - **Declaration contract:** `tests/test_performance_declarations.py` and `tests/test_static_performance_contract.py` pass with updated `asset_origins` and hashes.
  - **Stateful UI assurance gate:** `tests/ui_assurance/gate.py` passes `--scope affected` and `--scope candidate` with zero failed/skipped/errored/missing obligations.
  - **Source hygiene:** Public template source-hygiene tests pass with zero implementation/meta commentary in rendered HTML or templates.
  - **5-page locale & completeness check:** Every route (`/`, `/chatter/`, `/general/`, `/pulse`, `/dashboard/each`) returns HTTP `200` with non-empty expected domain payloads, zero console errors, zero `unpkg.com` requests, zero `Retry` chart fallbacks, zero Chatter budget warnings, and matching `Content-Language` across `en`, `zh_hans`, and `ja`.
- **Verification:** All declaration tests, Bridgewright validation/prescription/candidate gates, and 5-page local candidate Playwright/Lighthouse metrics meet the Success Criteria thresholds with zero skips or silent fallbacks.

---

## Verification Contract

Use an isolated empty branch-specific PostgreSQL test database on fuchitalee's local PostgreSQL server (populated only from branch migrations + test fixtures; never touch production or `test_pw_g3_timing_20261019`, and pass `--basetemp=$HOME/.pytest-tmp-page-loads` so macOS `TMPDIR` cleanup never breaks mid-run). Never wrap HTTP page probes in `SET TRANSACTION READ ONLY`.

| Verification Gate | Exact Scope / Command | Pass Condition |
|---|---|---|
| Wave 1A backend & materialization | `pytest --basetemp=$HOME/.pytest-tmp-page-loads tests/test_prepared_home.py tests/test_refresh_home_counts.py tests/test_home_chart_materialization.py tests/test_home_count_render_config.py` | 0 failures, 0 skips; includes `@pytest.mark.django_db(transaction=True)` `REPEATABLE READ` concurrency test and warm Redis 0-`materialization_state`-query assertion |
| Wave 1B Chatter media, N+1 & prepared reader | `pytest --basetemp=$HOME/.pytest-tmp-page-loads tests/test_graphics_readers.py tests/test_editorial_views.py tests/test_chatter_page.py tests/test_chatter_page_browser.py tests/test_chatter_pool_browser.py tests/test_general_editorial.py tests/test_prepared_reader_components.py tests/test_prepared_component_placements.py tests/test_prepared_general.py` | 0 failures, 0 skips; `<= 3` media SQL queries for batched Graphics editions; verified WebP `304`/immutable/auth/corrupt-404/cross-service cursor tests green |
| Wave 2 feed, synthesis, Pulse & Each | `pytest --basetemp=$HOME/.pytest-tmp-page-loads tests/test_feed_membership_pagination.py tests/test_home_v22_feed_row_shape.py tests/test_views.py tests/test_home_v22_browser.py tests/test_pulse_views.py tests/test_pulse_readers.py tests/test_pulse_browser.py tests/test_pulse_access_pages.py tests/test_dashboard_each.py tests/test_dashboard_each_browser.py tests/test_each_assurance.py` + synthesis demand tests | 0 failures, 0 skips; 1 merged initial synthesis POST; 0 initial `/feed/` and 0 default `/dashboard/each/chart/` fetches; cross-service Pulse cursor green; live eligibility fallback green |
| Wave 3 assets & contracts | `pytest --basetemp=$HOME/.pytest-tmp-page-loads tests/test_ui_assurance_local_preview.py tests/test_posthog_analytics_browser.py tests/test_country_flag_svg_reference.py tests/test_static_performance_contract.py tests/test_performance_declarations.py` | 0 failures, 0 skips; 0 `unpkg.com` requests; 215-symbol flag sprite unchanged; 1 woff2 fetch per page; PostHog deferred past `load` |
| Bridgewright UI assurance | `uv run --extra dev bridgewright assurance-validate --project-root .`, `uv run --extra dev bridgewright assurance-prescribe --project-root .`, `uv run --extra dev python -m tests.ui_assurance.gate --scope affected` and `--scope candidate --candidate-revision <sha>` (with local candidate performance inputs, non-symlinked path) | 0 failed, skipped, errored, missing, or unknown obligations; candidate revision matches sealed evidence |
| Ollija contract & Django check | `pytest tests/ollija` and `python manage.py check --deploy` (ignoring expected local-SSL warnings if applicable) | 0 failures |
| Local 5-page Playwright + SQL + log check | Real browser run across `/`, `/chatter/`, `/general/`, `/pulse`, `/dashboard/each` (desktop `1440×960` + throttled mobile `390×844`, `en` / `zh_hans` / `ja`) | Passes every pre-delivery local structural gate in `Success Criteria` (warm Redis hits, per-route SQL ceilings, payload/request ceilings, 0 caught fallback warnings, 0 console errors); post-deploy Render Starter wall-clock targets verified separately upon authorized deployment |

---

## Definition of Done

- All nine units (`U1`–`U9`) are implemented cleanly in `.worktrees/perf/public-page-loads-20261208` with zero database migrations (`git diff -- core/migrations/` empty) and zero unintended `render.yaml` edits.
- Every unit's regression net includes end-to-end production call-chain tests (not function-only mocks) covering URL → view → prepared-reader/cache → template → browser behavior, and reports exact executed/skipped/error counts with zero skips.
- Bridgewright `assurance-validate`, `assurance-prescribe`, and candidate `tests.ui_assurance.gate` pass with zero failed, skipped, errored, missing, or unknown obligations using local candidate measurements (never production `declaration.json` masquerading as candidate proof).
- Local 5-page desktop + throttled mobile Playwright checks, SQL-count ceilings, warm Redis-hit checks, and server logs confirm every pre-delivery local structural gate in `Success Criteria` without silent HTTP 200 fallback timeouts (post-deploy Render Starter wall-clock targets remain separate post-release checks).
- All abandoned experiments, temporary probe scripts, and dead-end helper code accumulated during implementation are removed from the diff, and any branch-specific local PostgreSQL test database created for this task is cleaned up (leaving shared `test_pw_g3_timing_20261019` untouched).
- Delivery completes through the owner-authorized endpoint (**production via staging**): staged and verified on staging first, then promoted to `origin/main`, live Render services verified at the exact candidate SHA with post-deploy 5-page Playwright/log checks, followed by guarded Ollija worktree cleanup.

---

## Delivery Exceptions

None.

<!-- BEGIN OLLIJA DELIVERY GUIDE -->
## Ollija Delivery Guide

Generated by `ollija annotate-plan`; do not edit between the markers. Delivery policy lives in `AGENTS.md` under "Plans and delivery". Project facts (host, repository, branches, environments, URLs and blueprints) live in `.ollija/project.yaml`. Record owner exceptions under Delivery Exceptions below.

- Plan: `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/perf/public-page-loads-20261208/docs/plans/2026-12-08-120020-perf-public-page-loads-20261208-plan.md`
- Branch: `perf/public-page-loads-20261208`
- Change: `perf-public-page-loads-20261208-2026-12-08-120020`
- Active worktree: `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/perf/public-page-loads-20261208`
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
    - From `/Users/fuchitalee/development/pushin-weight-v2`, require `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/perf/public-page-loads-20261208` to remain registered, clean, unlocked, and at the verified candidate SHA. If any guard fails, retain it and report the reason.
    - Run `git -C /Users/fuchitalee/development/pushin-weight-v2 worktree remove /Users/fuchitalee/development/pushin-weight-v2/.worktrees/perf/public-page-loads-20261208` without `--force`.
    - Preserve the local and remote feature branches. Continue final reporting from the authoritative repository root.

Occupied staging: if a staged route finds `staging` in use by an unrelated release while production is authorized, follow the occupied-staging default in `AGENTS.md`.
<!-- END OLLIJA DELIVERY GUIDE -->
