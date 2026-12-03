---
title: Prepare reusable homepage and General components - Plan
type: perf
date: 2026-12-02
artifact_contract: ce-unified-plan/v1
artifact_readiness: implementation-ready
product_contract_source: ce-plan-bootstrap
execution: code
ollija:
  change_id: feat-prepared-reader-components-20261202-2026-12-02-061349
  branch: feat/prepared-reader-components-20261202
  workflow: plan
  delivery_target: production
  delivery_selected_by_user: true
  delivery_route: direct
  delivery_route_selected_by_user: true
---

# Prepare reusable homepage and General components - Plan

## Plain-English Summary

Prepare the homepage’s default chart and first feed page in the background, then apply the same approach to General’s four panels. Each page reads prepared data and renders it in its own layout. Moving Chatter to the homepage later would reuse the published Chatter reader and its selected story order. That move is a test of the design and a separate product change. The work succeeds when openings get faster, a failed refresh leaves usable content on screen, and moving a component requires only placement changes.

## Goal Capsule

- **Objective:** Show useful homepage and General content quickly, including from a fresh browser, without tying the cost of building each component to its location.
- **Means:** Prepare bounded public results using existing readers and materializations, publish independently by component and selection, and serve the last usable result from either web instance.
- **Authority:** The owner authorized implementation and production deployment through LFG on December 3. The existing Pulse and Chatter publication workflows are inputs.

## Product Contract

### Problem Frame

The homepage first response waits for both the feed and the chart, including chart side data. General waits for Calendar, Free Stuff, Jobs, and Who’s Moving, plus editorial reads. Switching the order or placement of these components should have no effect on the computation required to show their data.

### Requirements

- **R1.** Prepare the default homepage 24-hour chart and first feed page first. Prepare the default first page of each General panel after proving homepage data parity and independent fallback. Enable General prepared reads only after homepage meets the normal-load acceptance criteria. Use the existing public brand scope, order, pagination, and supported locales.
- **R2.** Key a prepared result by component, contract version, and only the normalized inputs that change its data. Layout, page path, theme, and viewport stay outside the identity. A component moved to a new page or shown at a smaller display limit can read the same result.
- **R3.** Publish each component independently. Display the result's actual freshness. A delayed or failed build preserves the last usable result inside its freshness and validity limits. A component with no usable result can load independently or show a retry state. When a selection change fails, retain the prior cards and hide their More control until a valid first page for the current selection succeeds.
- **R4.** Keep explicit General Refresh, More, selection changes, detail pages and unsupported selections on their existing source-live paths. Preserve addressable filters and the current chart/feed semantics on homepage. Minute polling for an eligible homepage default can reuse the prepared result for the same normalized selection while the prepared 24-hour window is still valid. Show its original window and coverage honestly, including during five-minute ticks between publications.
- **R5.** Read Chatter through its published feed and access checks in both its current placement and an alternate test placement. Keep story order and edition IDs stable when slicing the same selection for a smaller widget.
- **R6.** Keep authorized publication, retractions and time-sensitive eligibility correct. Prepared data carries the original build cutoff and source coverage. A hit does not make either timestamp newer.

### Scope Boundaries

Initial preparation covers a fixed list of default public variants. Keep filter combinations, per-visitor preferences, and subsequent pages available through existing readers. The Pulse 2.0 and benchmark releases, moving Chatter in production, worker scaling, changes to harvesting or ranking, and new materialized views are separate work.

### Success Criteria

Use the recorded launch scenario as the proposed acceptance workload. With 50 visible homepage tabs and 10 new arrivals per minute through a 15-minute harvest cycle, at least 75% of homepage and General visits should show useful content within 2.5 seconds on desktop and mobile, with zero whole-page 502s, 503s, or web-worker timeouts during normal load. In separate failure tests, a working page returns HTTP 200 while an affected component exposes a retry state. Existing bounded live endpoints keep their error status contract. Useful means a rendered chart with correct data and readable first feed content on homepage, and the first usable cards on General. Report remaining panel completion separately. On an instrumented warm request, the eligible homepage and General views should make zero synchronous calls to their expensive component builders. Compare page timing and database work with the same workload, data, and browser conditions before and after the change.

## Planning Contract

### Existing readers and storage

- `monitor/views.py` already shares `_build_home_chart_payload` across homepage and chart endpoints. The default 24-hour path advances on closed five-minute boundaries and records scheduled coverage when present. Missing or partial coverage does not freeze the window. Longer windows already use native saved counts and exact live tails where applicable. Keep that distinction and run existing builders against a pinned cutoff.
- `_feed_page_wire` merges X posts and direct Jobs, enriches display rows and builds a continuation cursor. `monitor/general_readers.py` already accepts an explicit `as_of`, pins the cursor to section, brand selection and locale, and uses repeatable reads for the temporal paths. Reuse eligibility, sorting and presentation contracts.
- `core/models.py`, `core/materializations.py`, and migrations `0093_homepage_count_materialization.py`, `0094_shared_materialization_state.py` and `0240_materialization_refresh_tracking.py` cover native aggregates and refresh bookkeeping. The state row records generations and cutoffs. The aggregates do not carry page order, visibility state, or pagination.
- Chatter's current path runs through `monitor/editorial/views.py`, `monitor/editorial/readers.py`, and `monitor/original_content_readers.py` to approved published content and window state. `EditorialEdition` and `EditorialHero` support the legacy fallback. Keep both through the shared reader.
- `render.yaml` already provisions a Key Value **broker** for headline jobs and a provider-free counts maintenance cron. `project/settings.py` shows an instance-local chart cache. Neither is the shared serving store for these prepared responses.

### Key Technical Decisions

1. **Use a private, deployment-scoped shared cache for derived results.** Provision a dedicated Render Key Value cache for this feature after delivery authorization, with explicit memory and expiry settings and a local equivalent for tests. Use the repo's Redis-compatible client, bounded connect/read timeouts and versioned, validated payloads. Cache data belongs to a producer and is rebuildable. Budget one current value per allowed selection and size-cap each value. **PostgreSQL tables added: 0. Tables retired: 0. New materialized views: 0.** The existing views remain the source of already materialized facts, and the existing generation table retains its current role. Reusing the broker would put page traffic and queue reliability on the same resource. Per-process or per-instance files would duplicate work across instances. The cache adapter is small and the component contracts remain independent of the storage backend. [Render Key Value](https://render.com/docs/key-value)
2. **Publish a complete value per normalized selection.** Carry the data contract version, scope, pinned build cutoff, source watermark or coverage, publish time, validity end, and a cursor or its existing sort boundary as appropriate. Derive a stable monotonic publication order from admitted producer generations. Serialize writers with a bounded lease. Publish atomically only if the writer still owns the lease token and its generation is newer than the publication fence. Keep that fence separate from the payload lifetime. If the fence or cache generation is lost, require a fresh publisher lease and source admission before seeding. A late, failed, oversized, or incomplete build leaves the previous value readable. Independent component refreshes may yield different timestamps. Keep chart series and its coupled Pulse projection on the same generation; preserve any current cross-component selection contract without gating independent refreshes.
3. **Budget public variants and misses.** Start with the exact default page sizes, tracked brand selection and 24-hour chart at existing UTC bucket semantics. Normalize `en`, `zh-hans` and `ja` via existing readers. At most six component kinds by three locales for this slice. Inspect route-specific inputs before enabling a hit, and leave other time zones, sorts or brand scopes on the existing path when they change results. Prove that the URL’s normalized open-brand selection matches the prepared value. An omitted selection or `__all__` may resolve differently. Build only registered variants through the background refresh command. Use a short cache deadline, then a bounded existing read under limited admission or an honest per-component retry state. One missing key must not cause a queue of duplicate full builds or make General wait for a slow panel.
4. **Keep facts, request state and publication authority apart.** Prepare stable public chart data, ordered row references or reusable non-sensitive facts, and pagination boundaries. Revalidate currently displayable rows and hydrate mutable text, classification, assets and presentation with a bounded, batched read. Confirm that explicit revocations, deletions, corrections and provider export restrictions cannot be served from a previously prepared value. For aggregates and sidecars, identify any source withdrawal or policy dependency during U1. Compare an authoritative current generation that covers those dependencies before using prepared data. If no complete generation exists, keep the affected aggregation or sidecar on the bounded live path. Test revocation while a rebuild is stalled. Ordinary source updates may use the bounded freshness policy. Keep CSRF, consent, preferences, locale/pool selection and signed asset URLs request-scoped. Separate headline-demand recording from chart generation so preparation never records a visitor or creates provider demand.
5. **Preserve clocks and cursor boundaries.** Keep General's signed `as_of` and selection with the prepared first page and follow them for More. Use true server time for countdowns and mark Calendar or Free Stuff invalid at the earliest status transition that would change the result. Persist ordered row-keys and last boundary with the page. A withdrawn item should be filtered while maintaining cursor semantics, or trigger a fresh first page when a valid boundary cannot be preserved. Use the current server clock for homepage relative-time labels as well. Verify prepared homepage pagination across a moving cutoff and X/Job ties. If the existing cursor cannot support that traversal, add a versioned anchored continuation for prepared first pages while retaining legacy cursor decoding. Make request-local copies before presentation mutates any stored payload.
6. **Start with existing operational cadence.** Use the provider-free maintenance lane to admit builds after required materializations publish and after eligible completed source data is observable. Add a periodic reconciliation on the existing lane as a backstop for missed signals and time-only transitions. Start with one builder and one scheduled opportunity per 15-minute cycle at the existing maintenance offset. Chart builds use scheduled coverage when present and keep the existing rolling-window behavior when a cycle is incomplete, skipped, or absent. Feed and panel builds advance on their own source changes. Between successful publications, eligible automatic refreshes can show the prior window within the proposed validity limit and must retain its actual timestamp. Propose a fallback age of at most two cycles, capped sooner by a validity boundary. Give existing materialization refreshes priority. Check the actual lane budget before starting component builds, and preserve the existing command’s output contract and failure reporting. Record prepared-component results separately. Time and bound the added work so harvest and other writers continue normally. Report source-to-publish lag; revisit cadence after measured results.

### Assumptions

Default variants are global public first pages. Whether the existing lightweight hydration achieves the target, which General panel dominates remaining cold cost, and how much budget is available inside the provider-free maintenance lane are implementation measurements. If prepared identities do not meet the target, profile hydration and narrow the hot path before expanding storage or work scope.

## Implementation Units

### U1. Pin readers, compatibility, and baseline

**Goal** Establish reference data, visibility, and timing for both routes and minute polls. Covers R1, R4–R6.

**Files** `monitor/views.py`, `monitor/general_views.py`, `monitor/general_readers.py`, `monitor/editorial/readers.py`, `tests/test_home_v22_browser.py`, `tests/test_general_readers.py`, `tests/test_general_browser.py`.

**Approach** Trace actual default selections, query/render costs, page-size and cursor semantics. Use recorded coverage fixtures for the 24-hour chart, current route interactions, and 1-, 7-, 30- and 365-day baseline cases. Capture cacheable vs request-only data and existing public-page transitions.

**Verification** With a pinned clock and fixture, compare default chart boundaries, each feed row key and continuation, translations, and actual homepage polling requests.

Before changing application code, capture the first-load baseline for every route in the First-load Measurement Protocol. Save the report and raw timings as **Baseline artifact** links here before starting U2.

**Baseline artifacts** [Report](../analysis/2026-12-03-090000-prepared-reader-first-load-baseline/README.md), [200 navigation attempts](../analysis/2026-12-03-090000-prepared-reader-first-load-baseline/attempts.csv), and [measurement conditions](../analysis/2026-12-03-090000-prepared-reader-first-load-baseline/conditions.json).

**Normal-load baseline** [Two-instance replay report and raw arrival and poll timings](../analysis/2026-12-03-191000-prepared-reader-normal-load-baseline/README.md). The sample checks fixture-level latency and containment under simultaneous arrivals, minute polling, a recorded harvest, and the existing maintenance cadence.

### U2. Publish and serve the homepage default components

**Goal** Serve the default chart and first feed page without calculating them during page open or an equivalent automatic refresh. Covers R1–R4 and R6. Depends on U1.

**Files** `monitor/views.py`, `monitor/home_count_summary.py`, `monitor/home_sentiment_counts.py`, `monitor/prepared_reader_components.py` (new), `monitor/management/commands/refresh_home_counts.py`, `project/settings.py`, `render.yaml`, `render-staging.yaml`, `tests/test_refresh_home_counts.py`, `tests/test_home_chart_materialization.py`, `tests/test_home_v22_browser.py`, `tests/test_prepared_reader_components.py` (new).

**Approach** Extract provider-free calls with explicit cutoffs, keeping visible headline demand tied to genuine traffic. Use a bulk shared read and per-component flags. Prime before enabling the read path. Reuse existing route serializers and validate live side effects separately.

**Verification** Pin cache hit, cold miss, older completion, expired key, store outage, source delay, a missing or partial harvest ledger, late correction, two independent processes, and exact output at build cutoff. Prove that a default minute poll reuses the matching data through two five-minute boundaries before the next publication. Cover cold automatic refresh and preserve existing nondefault selection and More semantics.

The isolated homepage parity tests exercised the default route, the real browser's chart and feed polls, the anchored feed continuation, source deletion, retained freshness, and independent timeout states. The shared Redis prime produced all six homepage variants from the same recorded fixture cutoff. The load rehearsal selects the homepage only before enabling General for its own acceptance run.

### U3. Prepare General panel first pages

**Goal** Give each panel a reusable first-page result and independent failure state. Covers R1–R4 and R6. Depends on U2.

**Files** `monitor/general_views.py`, `monitor/general_readers.py`, `monitor/general_budget.py`, `monitor/static/monitor/general.js`, `monitor/templates/monitor/general.html`, `tests/test_general_readers.py`, `tests/test_general_browser.py`, `tests/test_general_timing.py`, `tests/test_prepared_reader_components.py`.

**Approach** Reuse `general_feed` and panel presenters. General implementation can start after homepage parity and fallback are proven. Enable General prepared reads only after the homepage normal-load target passes. Serve available panels independently, retain signed pagination and true present-time countdowns, and use existing source-live explicit refresh. Keep editorial processing on its current published-data path.

**Verification** Cover one delayed panel, stale data crossing an event boundary, deletion or policy change, incompatible cursor, post-publication update, and fast selection changes. Verify a successful panel stays usable when another panel fails.

The four panel readers and the live Refresh and More paths passed 92 isolated PostgreSQL tests, including recovery in all three supported content locales. A separate Redis prime published all 18 homepage and General variants. The placement test preserves a smaller widget’s More boundary.

### U4. Prove portability and release behavior

**Goal** Prove the prepared results belong to components and that failures stay local. Covers R2–R6. Depends on U2 and U3.

**Files** `monitor/editorial/views.py`, `monitor/editorial/readers.py`, `monitor/original_content_readers.py`, `tests/test_chatter_pool_browser.py`, `tests/test_prepared_reader_components.py`, `tests/fixtures/ui_assurance/`.

**Approach** In a test-only alternate composition, render the same approved Chatter selection under two page shells and compare ordered IDs and access decisions. Slice for a smaller display limit. Assert no ranking, collection or publication call. Also render a newly prepared General panel in two test page shells from the same cache key with no rebuilds. Verify a smaller display-only slice preserves order. If that placement offers continuation, its cursor must follow the actual last visible row. Exercise concurrent readers and fixture-driven writes matching the harvest cadence, collect page and DB metrics, and document per-component flag rollback and the cache priming order.

**Verification** Open both page layouts from separate browser contexts and web instances. Run a source-correct staging benchmark during a representative harvest cycle with approved replay of fixture writes rather than enabling parked staging jobs, an injected publisher failure, a cold cache and an expired entry. Check rollback by turning off prepared reads without changing canonical content or clearing production caches.

After the final application changes, run the First-load Measurement Protocol again on the final candidate. Save and link the final report, raw timings, and paired comparison here before closing U4. Repeat the full route list, including comparison pages.

## Verification Contract

Use an isolated PostgreSQL test database and current browser declarations. Run focused pytest for the files named above, the existing chart range and General reader coverage, and the affected and candidate UI assurance gates per `.claude/skills/fix-ui/SKILL.md`. For 24-hour chart fixtures include a recorded scheduled harvest and finalized data coverage. Compare per-route TTFB, time to first useful component, time to all components, database calls and time, cache hit rate, publication lag, and worker timeouts. Check both server-rendered output and automatic refresh endpoint behavior. Test boundary and error cases before changing flags. Keep production collection running. The staging workload overlaps a fixture-driven harvest replay with no provider calls or changes to scheduled staging jobs. Invoke the provider-free publisher explicitly through the staging test harness. Use two isolated app processes against the same test cache when shared staging cannot host two web instances. No production load generation is part of this plan.

## Definition of Done

- A representative warm request serves equivalent data from either web instance without invoking the expensive reader.
- The scope's page speed and reliability criteria have paired evidence, with cold and stale cases reported separately.
- The plan links the baseline and final first-load artifacts and the paired report, with one row per route and device class and all failed attempts accounted for.
- Snapshot correctness, latest-selection behavior, live corrections, and cross-page Chatter reuse pass the regression tests.
- The deployer has a verified prime and per-component rollback procedure. Confirm the exact deployed revision and enabled reads after rollout.

## First-load Measurement Protocol

Measure the default anonymous view of each primary public page. Homepage and General are the targets of this change. Dashboard Each, Chatter, and Pulse are comparison pages that can reveal a slowdown from shared infrastructure. Keep fixture content in all five routes so an empty page cannot count as a fast load.

| Page | Route | First-useful-content milestone |
| --- | --- | --- |
| Homepage | `/` | The default chart shows data and the first feed item is readable |
| General | `/general/` | The first populated panel has readable cards. Also record when all default panels finish |
| Dashboard Each | `/dashboard/each` | The default chart shows data |
| Chatter | `/chatter/` | The first published headline and story text are readable |
| Pulse | `/pulse` | The first release card is readable |

- Start each visit in a fresh browser context. Use desktop and mobile profiles and at least 20 measured attempts per route and device in each run. Reuse the same browser version, viewports, network profile, locale, default selections, fixture revision, clock inputs, workload, and instance/worker configuration. Record the deployed SHA, cache readiness, and environment. Measure ordinary first visits with the service ready and the candidate cache primed. Record cache misses, expiry, and repeat visits in their own runs.
- Start timing at navigation. Record time to first byte, time to the named content milestone, remaining component completion where applicable, HTTP result and any timeout. Keep raw attempt-level results. Report median and p75 for each measured duration, plus attempt, failure and timeout counts. An error page or timed-out visit cannot satisfy the 2.5-second target.
- Save two dated Markdown reports and their raw CSV or JSON files in `docs/analysis/`, one for the pre-change baseline and one for the final candidate. The final report includes a side-by-side table with baseline and final p50 and p75, absolute and percentage deltas, and changed error counts. Identify any unmatched condition and repeat that measurement under matching conditions before drawing a comparison.

## Sources

- `docs/brainstorms/2026-09-30-104924-general-launch-charter.md`, Pulse launch capacity and ChartEngine isolation.
- `docs/plans/2026-10-16-075859-fix-homepage-query-performance-plan.md` and `docs/plans/2026-11-30-002550-fix-chart-rollover-role-20261130-plan.md`, saved chart counts, exact tails and deadline behavior.
- `docs/plans/2026-11-25-223009-fix-home-seven-day-refresh-20261126-plan.md`, General cursor, source-live refresh and browser contracts.
- `docs/solutions/test-failures/2026-10-28-204324-one-day-chart-tests-need-recorded-harvest.md`, scheduled coverage fixture requirements.



## Integrated verification

The local review identified three release-path failures. A live editorial deadline could abort General even with prepared panels ready. The chart fallback could repeat a full build every time the cache missed. An unrelated materialization failure could skip the independent publisher. The integrated code isolates live editorial budgets, reuses a bounded chart fallback only while its source generation and bucket remain valid, and preserves both maintenance error reporting and independent publication attempts.

Focused PostgreSQL and Chromium checks passed the placement, cursor, retraction, fallback, visibility, and locale cases. A separate production smoke sampled the five routes once each before deployment. General returned an application HTTP 503 after 13.6 seconds. The other pages returned HTTP 200. The smoke is a live observation and uses different conditions from the paired fixture benchmark.

## Production rollout

1. After the exact release SHA passes the Homepage counts regression net, provision the dedicated Oregon Key Value with the private network, `noeviction` and journal/snapshot persistence. Bind `PREPARED_READER_CACHE_URL` only to the production counts cron and web service, with both web read flags initially off. Preserve all other environment settings and scheduled jobs.
2. Promote the exact reviewed SHA and verify the web and `pushinweight-home-counts` deployments both report it. Confirm the next natural counts run publishes all required variants. If priming sooner is necessary, use `python manage.py prepare_reader_components` as a one-off on the exact counts image. Avoid manually triggering the recurring job while a run is active because Render cancels that run when starting another.
3. Verify the cache entries authorize open-brand scopes and carry current build cutoffs. Enable `PREPARED_READER_HOME_ENABLED` on web and redeploy that same SHA. Verify a default request, a matching poll, and the normal live path for a changed selection. Once homepage reads are verified, enable `PREPARED_READER_GENERAL_ENABLED` on web. Verify all four panels and a live Refresh and More request where available.
4. Roll back either reader by setting its flag false and redeploying the same web revision. Existing PostgreSQL data and scheduled collection continue running. Redis payloads expire within 30 minutes. The scheduled writer can remain active during a read rollback while it is healthy.

[Render one-off jobs](https://render.com/docs/one-off-jobs) · [Render cron behavior](https://render.com/docs/cronjobs)

## Delivery Exceptions

The owner authorized implementation and production deployment on December 3. Shared staging serves the separate Pulse trial at `5e50d8c4`. Use the occupied-staging default in AGENTS.md and verify independently against isolated fixture PostgreSQL, shared test Redis and two web processes. Direct promotion requires a successful Homepage counts regression net on the exact candidate.

<!-- BEGIN OLLIJA DELIVERY GUIDE -->
## Ollija Delivery Guide

Generated by `ollija annotate-plan`; do not edit between the markers. Delivery policy lives in `AGENTS.md` under "Plans and delivery". Project facts (host, repository, branches, environments, URLs and blueprints) live in `.ollija/project.yaml`. Record owner exceptions under Delivery Exceptions below.

- Plan: `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/feat/prepared-reader-components-20261202/docs/plans/2026-12-02-061349-feat-prepared-reader-components-20261202-plan.md`
- Branch: `feat/prepared-reader-components-20261202`
- Change: `feat-prepared-reader-components-20261202-2026-12-02-061349`
- Active worktree: `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/feat/prepared-reader-components-20261202`
- Workflow: `plan`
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
    - From `/Users/fuchitalee/development/pushin-weight-v2`, require `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/feat/prepared-reader-components-20261202` to remain registered, clean, unlocked, and at the verified candidate SHA. If any guard fails, retain it and report the reason.
    - Run `git -C /Users/fuchitalee/development/pushin-weight-v2 worktree remove /Users/fuchitalee/development/pushin-weight-v2/.worktrees/feat/prepared-reader-components-20261202` without `--force`.
    - Preserve the local and remote feature branches. Continue final reporting from the authoritative repository root.

Occupied staging: if a staged route finds `staging` in use by an unrelated release while production is authorized, follow the occupied-staging default in `AGENTS.md`.
<!-- END OLLIJA DELIVERY GUIDE -->
