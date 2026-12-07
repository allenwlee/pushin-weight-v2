---
title: Hourly Finance Trend Summary - Plan
type: feat
date: 2026-12-04
artifact_contract: ce-unified-plan/v1
product_contract_source: ce-plan-bootstrap
execution: code
ollija:
  change_id: plan-hourly-finance-trend-summary-2026-12-03-150012
  branch: plan/hourly-finance-trend-summary
  workflow: plan
  delivery_target: production
  delivery_selected_by_user: true
  delivery_route: staged
  delivery_route_selected_by_user: true
  staging_transport: commit
---

# Hourly Finance Trend Summary - Plan

## Plain-English Summary

Replace the broken Trend Summary with short headlines that describe the curve of collected posts and name what people were discussing when the sources support it. Refresh the saved results every hour for the chart’s 1-, 7-, 30-, and 365-day windows. Stack the cards vertically in the same order as the “Trending models” pills. The default shows all 21 homepage brands in pill order. Selecting one or more brands narrows the list to their TrendNarrative cards in that same order. Where a brand lacks enough history, especially on 365 days, show that state and skip the model call. Verify fast loads and filter changes, then prove the old jobs stopped firing while harvesting and other shared worker tasks kept running.

---

## Goal Capsule

- **Objective** — Give homepage readers a current, evidence-backed account of each selected brand’s post activity in the window they are viewing.
- **Means** — Reuse the deterministic finance calculations, TrendNarrative text editor, and saved authored-content records. Generate hourly in the background and serve the latest saved cards.
- **Authority** — The owner authorized completing the plan through production. The candidate goes through exact-commit staging first.
- **Stop condition** — Before an authorized cutover, demonstrate that the full eligible workload fits the time and spend limits and that unrelated collection and editorial work continues. Keep the old dispatch fenced during rollback.

---

## Product Contract

### Summary

Serve a curve-first Trend Summary for the chart window the reader selected, using hourly saved results and the homepage’s pill order.

### Problem Frame

The legacy generation path still wakes after harvest. On December 3 JST the production worker failed before it reached finance calculation with `trend_snapshot_brand_cap_exceeded`. The latest selected 1- and 7-day runs observed that day were from October 7. The legacy default also ranks and truncates the list to two brands, so its serving behavior would still miss the requested pill order even after fixing generation.

The MiniMax trial proved a useful replacement for the visible copy. The requested wording pattern describes the within-window change and where it happened, then links that timing to what selected posts reported. Its 127% compares the first and last three-hour block rates. Its “most of the rebound” means 63.4% of the rise from the overnight low arrived over the final two blocks. Neither figure is a change in total volume versus the previous day.

### Requirements

**Copy and coverage**

- R1. Produce a short, curve-first headline for each eligible brand. State the selected window and the comparison basis in plain language. Use “as posts reported” or equivalent for contemporaneous evidence. Claims about a driver require supporting sources. On the 24-hour view, describe a surge over its observed duration. Each hourly pass can revisit a rise still in view when new translations, classifications or follow-up posts clarify it. Keep the existing localized headline and optional detail presentation.
- R8. Put one sentence in the second paragraph describing the largest supported changes in post type, audience topic, sentiment, geopolitics, and product labels within the selected window. For a peak, compare that interval with the preceding interval of equal duration when both have adequate coverage. Use the actual measured intervals and saved label counts. Omit a category when the available data does not support a meaningful change. Keep the same comparisons across languages.
- R9. When the headline identifies a confirmed product launch from an official brand account, cite the launch post and include the official handle and the date and time of the post to the minute. For a launch supported only by unofficial reports, use approximate timing and omit account names and handles. Display editorial times in Pacific Time using `America/Los_Angeles` so daylight saving and date changes are correct. In the rolling 24-hour view, lead with a natural relative time for the peak and use “about N hours ago (H:MM PST/PDT)” for a confirmed official launch. Compute relative ages from the underlying timestamps at display time so cached headlines age correctly. For a measured peak spanning an interval, describe its duration or time range and avoid implying an exact peak minute. Retain the absolute source date and time in the citation.
- R11. When Finance identifies two significant peaks, describe both in chronological order, with each peak’s Pacific Time range and an explanation supported by posts from its own interval. Give the larger peak its correct window context. When an interval lacks useful sources, describe its measured activity alone. For official announcements, derive the handle, timestamp and citation from the selected post at runtime.
- R2. Follow the selected chart window across 1, 7, 30, and 365 days. Base each result on that window’s own coverage and bucket schedule. When there is insufficient usable history, show an honest window-specific state and skip the model call for that brand and window. A 365-day view with short history must never present a full-year measurement.
- R3. Refresh the saved set for each window on an hourly cadence. Show the underlying data cutoff and the state of an older, unavailable, or incomplete result. A successful empty count and an unknown collection gap have distinct meanings.

**Homepage and readers**

- R4. Show one card or meaningful availability state per brand in a vertically scrollable list. With all brands selected or on the default homepage, show all 21 current homepage brands in visible pill order, without pagination or a top-N cap. Derive the roster from the pills so it follows later roster changes. An explicit subset uses that same order restricted to the selected brand keys. An explicit empty selection shows an empty state.
- R10. Replace Trend Summary on the individual brand dashboard (`/dashboard/each`) with the saved TrendNarrative for the dashboard’s active brand and chart window. Initial render and async refresh must agree. Switching brands or windows must never show the previous selection’s summary as current. Use the same saved result as the matching homepage card.
- R5. Load saved summaries quickly on first render and retrieve saved results asynchronously on filter, window, and periodic refresh. The latest filter or window wins. Any retained result must match the displayed brand and window. Deep-link filters must have the same semantics as browser interactions.

**Retirement**

- R6. Retire legacy summary generation, including its old enqueue, demand, retry and ranking paths, with no recurring paid or background work left for the old lane. Preserve harvesting and unrelated editorial jobs on shared infrastructure. Replace any remaining reader of the retired summary at cutover.
- R7. Keep the replacement an authored dashboard summary. A report of an event can be cited in the headline. EventDossier creation and acquisition stay with their existing producers.

### Scope Boundaries

- The homepage “Trending models” pills represent tracked brands by `Brand.nickname`. The plan uses that identity and the existing canonical ordering rules, including aliases such as Step/StepFun. Independently changing the homepage chart or feed defaults is outside this change.
- The existing Each dashboard also reads Trend Summary and requests its generation. Move its existing panel and narrow refresh to the replacement reader for the selected brand and window as part of retirement. The separate General, Chatter, and Pulse product surfaces keep their own workflows.
- Automatic publication to X, new EventDossier workflows, graphics generation for these text cards, historical backfill to fill the 365-day window, and destructive cleanup of historical summary records are outside this change.

### Acceptance Examples

- AE1. The MiniMax 24-hour fixture yields a curve-first headline with 127% for first-to-last block rate, most of the rebound in the final six hours, and a cited early-access report. Ranges and source links remain attributable independently.
- AE5. MiniMax’s second paragraph reads “As MiniMax posting peaked, release/update posts rose from 115 to 160, benchmark discussion from 54 to 126, positive posts from 241 to 292, nationalism-tagged posts from 27 to 61, and product testimonials from 161 to 214.” These are saved label counts from the preceding and peak three-hour blocks. The headline cites `@MiniMax_AI`’s official M4 announcement at 07:15 PST on December 3. A fixture with unofficial sources exercises approximate timing without a named account.
- AE7. In the MiniMax 30-day replay through Dec 4 at 12:15 AM PST, describe Nov 10–13 and the Dec 1–4 window high. The sampler finds the official H3-Image post at 6:15 AM PST on Nov 10 and the official M4 post at 7:15 AM PST on Dec 3. The editor and critic bind each clause to its own peak measurement and announcement. The second paragraph reports the strongest supported label changes from the preceding three days into the December peak, with two scoped counts per category.
- AE6. Open MiniMax’s dashboard on 30 days and see only its 30-day TrendNarrative. Change the dashboard to another brand and see only that brand’s saved recap. Switching to 7 days shows the matching 7-day card for the active brand. A missing recap shows the matching availability state.
- AE2. On the default homepage, users can scroll down through all 21 cards in visible pill order. Selecting the 21st brand followed by the first shows exactly those two cards in first-to-21st order. Selecting one brand shows only that brand’s TrendNarrative. Clearing an explicit set shows the empty state.
- AE3. A viewer switches from 24 hours to 7 days and gets the saved 7-day facts and cutoff. On 365 days, a brand with only a short reliable history shows insufficient history and generates no paid request for that pair.
- AE4. Following authorized cutover, logs cover at least two consecutive hourly cutoffs. The replacement processes each window once, including coverage skips. Old summary jobs make zero new paid calls. Harvest ticks and shared non-summary tasks continue.

---

## Planning Contract

### Key Technical Decisions

- KTD1. **Keep a single hourly trigger and reuse the worker.** Add one enqueue-only hourly Render job for the replacement. Give it a stable hourly scheduling identity. Determine what the available evidence supports at execution time. Pin the facts cutoff to the latest eligible committed collection boundary for that slot and display that cutoff. The schedule identity remains independent of collection lag. Keep the existing queue worker and broker because Chatter, editorial refresh, and product-release acquisition and recovery share them. Preserve the existing concurrency and prefetch safeguards. Disable legacy summary producers and successors. The harvest-completion callback still dispatches editorial work, so extract that responsibility before removing its summary branch. A dedicated hourly trigger avoids conditioning refresh on whether a harvest callback arrives.
- KTD2. **Generate per window from the full pill roster.** Key each run by workflow, chart window, and hour using existing `scope_key` plus `interval` uniqueness. Measure the canonical tracked brand roster in bounded chunks inside a read-only consistent snapshot at one cutoff. Use the receipt-backed cutoff for post publication time and the independently frozen observation timestamp for fetch eligibility. A post published before the boundary and collected by the settling harvest can count. Later fetches cannot change a sealed snapshot. Before reusing a headline at the same data cutoff, compare the scoped measurements, usable excerpts, enrichment and evidence relevant to its explanation. If these inputs are unchanged, reuse the result without a provider send. If materially changed, the later hourly slot may publish a revised explanation at the same coverage cutoff. Order equal-cutoff publications by hourly slot so a slow earlier run cannot overwrite the revision. Avoid the previous all-brand candidate/rank step and the finance reader’s separate 100-brand request limit by batching without truncation. Limit admitted in-flight batches and use a finite call deadline within the slot so unrelated work can run between batches. At the deadline, close unstarted or unresolved outcomes into visible terminal availability or same-scope fallback without resending. The time, call and spend budgets apply to the entire portfolio across all four windows, including any required critic batches. A missed slot expires once superseded. A duplicate dispatch rejoins an unsent reservation or a finished result. Ambiguous paid sends remain recorded and are resolved without replaying the same paid request.
- KTD3. **Measure coverage at the same scope as the claim.** Check brand-specific backlog and genuine shared collection gaps, together with defensible historical coverage for the requested brand and period. The previous global backlog gate incorrectly suppressed MiniMax when 126 other-brand windows overlapped and none named MiniMax. Use persisted frozen query targets and completed intervals in CollectionRun, CollectionJobTarget and CollectionScopeRun where their brand attribution and coverage are demonstrable. Follow the affirmative receipt pattern in `monitor/harvest_coverage.py`, whose current latest-five-minute helper alone cannot certify a long window. Missing receipt history or unresolvable brand attribution yields insufficient history. Elapsed time since the earliest post alone cannot establish coverage. Never pad an unobserved period with zeros or use a partial boundary bucket to manufacture a rise or fall. For 365 days, require support across the stated lookback under an explicit coverage policy, and use the insufficient-history state for missing opening history or material unverified gaps. Run the bounded annual eligibility check before loading annual post counts or assembling provider packets. The hourly pass still records eligibility for every brand/window, including those that skip writing.
- KTD4. **Use the existing editorial adapter with a dedicated curve-first prompt version.** Reuse the TrendNarrative editor and critic transport and binding validation on the configured DeepInfra path. Version the critic with the editor. The old v56 final writer drops earlier drafts and requires headline numbers to come from a single post, while the existing risk routing sends measurement claims to that critic. The new critic must validate collection-derived figures against scoped packet facts and post-reported claims against source excerpts. Its output must preserve the curve-first contract. Skip rank because pill order is authoritative. Supply exact rate denominators, displayed rounding and the scoped supporting fact for “most of the rebound.” Bring a bounded, time-stratified sample of relevant post excerpts. For repeated peaks, lower the required local peak rate to 1.5 times the window median. Apply that threshold only to repeated-peak detection and update its fact basis accordingly. Keep separate cutoffs for other Finance phase and historical comparisons. For the 24-hour view, use the existing fine-grained series to locate the rise across adjacent covered bins. Its start and end can cross quarter-hour boundaries or span multiple intervals. A headline describing what people posted during the climb needs a cited excerpt published within it. A later post inside the selected window that explicitly refers back to the rise may support a separately attributed follow-up. Keep its publication time distinct from the earlier movement. While evidence is thin, report the observed movement alone. Use measured category changes only when their scope supports the prose. The old editor prompt favored the topic first and ignored supplied rates in the first MiniMax trial. The new prompt pins the curve in the headline and allows restrained qualitative wording when a percentage lacks a valid base. Retain the existing text validation and applicable automated critique without inheriting the current-headline picture dispatch.
- KTD5. **Save immutable output in existing PostgreSQL records.** Use `original_content_runs` for cutoffs, brand manifests and execution identity, `original_content_calls` for reservations and usage, `original_content` for one workflow/output/brand outcome per run, `original_content_texts` for localization, and `original_content_sources` for actual source citations. Advance `original_content_selections` monotonically at its existing unique `window_days` pointer. It cannot hold a separate named shadow run selection under the current constraint, so shadow runs remain unselected. Filter reader and history fallback by the new workflow, same brand and same window. Save facts and citations using the existing packet contracts and validation at the write boundary. New tables **0**, retired tables **0**, new fields **0**. Historical aliases and existing authored-content rows retain their integrity.
- KTD6. **Read saved results independently of generation.** On SSR and the existing chart and Each refreshes, load one visible set and read its eligible selected rows, localized text and state in bounded queries. Evaluate Summary selection mode independently of the homepage chart/feed’s default open-tier subset. Use the ordered pill projection shared by SSR and refresh. Read the Summary cutoff independently of prepared chart freshness. PostgreSQL is authoritative and the first implementation can use the existing response path without a new cache service. If measurements justify caching rendered data, reuse the project cache with a visible-run, window, locale, and selection identity key. Browsing, polling, and filter clicks perform reads only and never create demand, paid calls, or a deferred generation job.
- KTD7. **Fence old work before promoting the new selection.** Prevent new legacy reservations and outbound calls before activation, including messages already queued. Leave time-bounded compatibility handling for live deployments until old delayed jobs and leases have expired or been reconciled. Preserve authorized sent-call reconciliation and history. Rollback serves same-workflow last good or an availability state and can disable the new trigger independently. It leaves the old paid producers disabled. Do not purge the shared queue, stop harvesting, or suspend the worker.

### High-Level Technical Design

```mermaid
flowchart TD
  H[Hourly enqueue-only trigger] --> R[Durable run per chart window and cutoff]
  R --> C[Bounded counts, coverage and source excerpts]
  C -->|Sufficient evidence| E[TrendNarrative editor and applicable critic]
  C -->|Insufficient coverage or no activity| O[Saved per-brand availability outcome]
  E --> O
  O --> S[Monotonic selected run per window]
  S --> P[Fast saved reader]
  F[Brand pills and chart window] --> P
  P --> U[Vertical homepage Summary and Each card]
```

| Reader input | Scope and behavior |
|---|---|
| Default homepage or explicit all | Full ordered pill roster |
| Explicit nonempty subset | Intersection with the ordered pill roster |
| Explicit empty selection | Empty Summary |
| Window or selection changed during request | Latest request owns the panel. Show matching saved results or a scoped loading/error state |
| Coverage insufficient | Show the availability state for that brand and window |
| Provider or budget failure with adequate measurement coverage | Same-brand and same-window last good with its original cutoff when available |

### Assumptions

- The four currently supported chart windows are in scope for the hourly job. “Hourly” means an hourly cutoff and eligibility check for each window, with copy generated for eligible brands. A stale window or budget skip has a visible state. It never borrows copy from a different window.
- A bounded vertical panel on desktop and naturally reachable vertical scrolling on narrow screens both satisfy the requested reading direction. Preserve keyboard access and avoid an inaccessible nested scroll trap on mobile.
- Use the current provider/model route. The existing October budget and single MiniMax test are inputs to sizing. The implementation must measure the eligible full roster and define an aggregate per-hour and daily spend envelope before any approved paid rollout.

### Sources and Research

- Current behavior and serving seams are in `monitor/views.py`, `monitor/each_headline.py`, `monitor/trend_narrative_projection.py`, `monitor/templates/monitor/home.html`, and `monitor/static/pw-chart.js`. `ALLOWED_HOME_WINDOWS` supplies the four values.
- Generation, time buckets, coverage and publishing are in `monitor/trend_narrative_facts.py`, `monitor/trend_narrative_candidates.py`, `monitor/trend_narrative_generation.py`, `monitor/trend_narrative_tasks.py`, and `monitor/trend_narrative_lifecycle.py`. Legacy behavior is documented in `docs/reference/headline-trend-narratives.md`.
- Storage decisions were checked against `core/models.py`, authored-content migrations `0075` through `0079`, and current writer, projection and retention queries. Dossier creation lives in `core/event_dossiers.py` and `core/product_release_dossiers.py`, with its own foundation in `core/migrations/0096_event_dossier_foundation.py`.
- Apply the operating evidence in `docs/solutions/workflow-issues/deepseek-0731-headline-ship-protocol.md` and `docs/solutions/workflow-issues/2026-10-27-184738-render-blueprint-sync-overwrites-release-holds.md`. The earlier cached-narratives writeup documents the pointer and last-good pattern. Its physical table names predate the authored-content migration.

---

## Implementation Units

### U1. Build scoped measurements and curve-first copy

- **Goal** — Produce a supported brand/window fact packet and one headline outcome. Covers R1–R3, R7–R9 and R11. No dependencies.
- **Files** — `monitor/trend_narrative_facts.py`, `monitor/trend_narrative_candidates.py`, `monitor/trend_narrative_packet.py`, `monitor/trend_narrative_generation.py`, `monitor/harvest_coverage.py`, `config.yaml`, `tests/test_headline_finance_context.py`, `tests/test_headline_finance_generation.py`.
- **Approach** — Apply KTD2–KTD4. Use the real prompt builder and transport with an offline fixture or fake provider until paid tests are authorized. Preserve approved denominator wording and evidence provenance. Make coverage refusal a typed outcome before writer admission.
- **Test scenarios**
  - Covers AE1. Replay eight MiniMax buckets and cited excerpts. Assert the first-to-last and rebound measurements and exact scope reach the editor, then drive the editor, finance-aware critic, and saved read. The published headline still binds both aggregate facts separately from the post citation.
  - Replay a 24-hour surge spanning multiple fine bins with translation pending. On the next hourly run, add the translation and a later post explicitly discussing the earlier event. Verify the rise keeps its measured times, the later source is attributed as later, and an unrelated later post supplies no explanation. At an equal coverage cutoff, changed in-window enrichment permits a revision while an identical replay makes no paid call.
  - Covers AE5. Count distinct posts per label using the existing post-brand assignments. Include the labeled denominators per family and interval in the packet, keep overlapping labels distinct, and omit unsupported categories. Provide a prepared one-sentence category comparison for the second paragraph and validate its placement and figures after the editor and critic. TN skipped the category line with a general instruction and reproduced it when supplied explicitly. For official launches provide a formatted attribution derived from the cited post and validate the handle and Pacific date and time. Test an unofficial-only packet and Pacific daylight-saving and date boundaries. Verify that the same saved 24-hour headline displays the correct relative age after refresh, including a Pacific date change, and that its peak block and official announcement have distinct time references. In the fresh MiniMax fixture viewed at 00:07 PST on December 4, format the official launch as “about 17 hours ago (7:15 AM PST).”
  - Covers AE7. Replay the MiniMax 30-day buckets. The November 10–13 Pacific Time block of 7,219 posts qualifies as an interior peak against the 4,621-post median. Verify the 1.5 threshold boundary and the two-peak requirement independently. The final December block can still be reported as the window maximum. For each peak, run the ordinary time-stratified sample alongside a bounded read of original posts from that brand’s official accounts across the whole peak interval. Rank release cues and saved labels as leads and use the actual post wording for attribution. Test an earlier official post missed by the recent sample and exclude posts collected after the observation cutoff. Exercise both the editor and critic with positive output and with missing measurements, swapped peak sources, missing official times, and omitted category counts.
  - Supply one unrelated backlog interval and one same-brand gap. Assert the unrelated gap alone permits the covered brand and the same-brand or systemic gap limits the affected claim.
  - Covers AE3. Exercise each window’s bucket bounds and a partial 365-day history. Assert that missing opening history and known material gaps skip the annual post aggregation and produce zero paid requests for the affected 365-day row. Test later eligibility when reliable evidence is sufficient.
  - Test true empty, zero first bucket, end-of-window incompleteness, tiny samples, missing excerpts, and malformed editor or critic output. In 30- and 365-day fixtures, reject copy that ties an event to a climb using only posts from outside that climb. Test the receipt-backed post cutoff and later observation freeze independently. Preserve narrow factual states without invented percentages or unsupported events.
- **Verification** — Inputs, bounds, coverage and facts remain traceable in the same editor packet the production adapter uses.

### U2. Generate and save the hourly portfolio

- **Goal** — Persist one resumable outcome per brand and window, plus a monotonic published cutoff. Covers R2, R3, R5 and R7. Depends on U1.
- **Files** — `monitor/tasks.py`, `monitor/trend_narrative_tasks.py`, `monitor/trend_narrative_lifecycle.py`, `monitor/original_content.py`, `project/settings.py`, `render.yaml`, `render-staging.yaml`, `tests/test_trend_narrative_orchestration.py`, `tests/test_trend_narrative_lifecycle.py`, `tests/test_render_headline_topology.py`. Add the hourly enqueue command under `monitor/management/commands/`.
- **Approach** — Apply KTD1, KTD2 and KTD5. Use authored-content uniqueness plus claim fences through paid send and publication. When every brand has a terminal outcome for a window, publish atomically for that window. Use same-scope last good on a provider or budget failure with adequate current measurement coverage, and expose an explicit coverage state for insufficient history. Protect held references and historical/audit rows through the existing scoped retention path. Keep shadow work out of visible pointers until activation.
- **Test scenarios**
  - Drive the normal hourly entry point with a fake provider and a roster above both the legacy snapshot cap and the finance-reader request limit. Every brand gets an outcome per window with stable order. Total model calls match eligible batch counts and skips.
  - Duplicate and overlap runs for the same hour. Recover an expired unsent claim and deny duplicate paid sends. A late finisher can never regress a visible pointer.
  - Simulate database timeout, provider timeout after a sent reservation, budget exhaustion, and partial window completion. Prove bounded work, separate window outcomes, usable same-scope fallback, and subsequent-hour recovery.
  - Verify no EventDossier, picture dispatch, or activity on another editorial lane is created by the new writer.
- **Verification** — Show durable cutoffs, recorded usage, and successful repeatability for the four-window portfolio. Track shared-worker queue latency, total job duration, payload size, expected maximum aggregate calls and authorized spend. Compute the editor ceiling as the sum of eligible batch counts over all four windows, then account explicitly for critic and bounded recovery work. Demonstrate eligible windows can reach the next hourly cutoff without growing work queues.

### U3. Serve the saved list in window and pill order

- **Goal** — Make SSR and refreshes show the correct saved, vertically readable brand list. Covers R2, R4, R5 and R10. Depends on U2.
- **Files** — `monitor/views.py`, `monitor/each_headline.py`, `monitor/trend_narrative_projection.py`, `monitor/templates/monitor/home.html`, `monitor/templates/monitor/_each_headline.html`, `monitor/static/pw-chart.js`, `monitor/static/pw-filter-store.js`, `monitor/static/pro-general.css`, affected locale resources, `tests/test_trend_narrative_projection.py`, `tests/test_home_chart_pulse.py`, `tests/test_pw_chart_filter.js`, `tests/test_home_chart_style_browser.py`, `tests/test_each_headline_browser.py`.
- **Approach** — Apply KTD5 and KTD6. Characterize the root, the saved/live chart refresh and Each before editing per `.claude/skills/fix-ui/SKILL.md`. Keep the distinction between no manual brand selection, `__all__` and an explicit empty selection. Reuse latest-response fencing and ensure stale content belongs to the requested window and brand scope. Maintain vertical access to the final card and localized freshness text. Skip unchanged card renders or preserve focus, expansion and scroll anchor by brand on same-scope refresh. Availability-only cards have no disclosure without useful details. Retire unreachable legacy-only rendering and demand paths after caller checks.
- **Test scenarios**
  - Covers AE2. With the 21-brand homepage roster, verify exact full order on SSR and the first automatic refresh, and scroll the 21st card into view. Verify a single-brand selection yields exactly one matching card. Explicit subsets retain canonical order even when selected in reverse. Check explicit URL filters, empty dropdown, and untracked keys.
  - Covers AE3. Switch windows and brands rapidly with delayed and failed responses. No result from the prior scope may appear as current. Verify phase labels, timestamps, missing/held outcomes, and the actual saved cutoff.
  - Browser-check the final card on desktop and narrow viewports, keyboard navigation, filter/window transitions, and trilingual copy. Keep a later card focused and expanded across a refresh. Check that an annual availability-only card has no dead detail control. Covers AE6. The individual dashboard’s initial render and refresh return exactly one matching brand at the same saved cutoff as its homepage card. Check brand and window changes with an older request still in flight.
  - Assert request-time provider calls and demand writes are absent and queries are bounded as cards are added. Compare measured candidate SSR/filter performance with the existing dashboard envelope.
- **Verification** — The same state reaches the initial page, the cached chart path and refresh JavaScript. Chart and feed scope behavior remains covered.

### U4. Cut over and retire legacy summary work

- **Goal** — Replace the feature and retire its obsolete work in the delivery environment without disturbing adjacent workflows. Covers R3, R6 and R7. Depends on U1–U3.
- **Files** — `monitor/management/commands/run_cycle.py`, `monitor/tasks.py`, `monitor/trend_narrative_dispatch.py`, `monitor/trend_narrative_queue.py`, `monitor/trend_narrative_demand.py`, `monitor/editorial/dispatch.py`, `project/settings.py`, `render.yaml`, `render-staging.yaml`, `scripts/staging_refresh/database.py`, `tests/test_trend_narrative_dispatch.py`, `tests/test_trend_narrative_tasks.py`, `tests/test_render_headline_topology.py`. Update the owning operating and headline reference documents under their repo skills.
- **Approach** — Apply KTD1 and KTD7. Inventory actual routes, flags, callbacks, old task types, delayed deliveries and staging-copy defaults. Keep engineering changes at the post-commit adapter boundary and follow `.claude/skills/change-harvester/SKILL.md` before changing that call chain. In the authorized environment, deploy compatibility fences, verify zero new legacy admission, prepare the saved replacement, then move existing window selections and readers together. Remove retired configuration and handlers once old deliveries have drained. Update both Blueprint declarations and deployed state, preserving the shared queue, broker and worker. Historical records remain readable for audit.
- **Test scenarios**
  - Drive a completed scheduled harvest through the real command handoff with fake transports. Verify independent editorial dispatch still occurs, with zero legacy summary jobs, reservations, or provider sends.
  - Replay pre-cutover messages and partial deploy order. Verify old messages terminate without initiating paid work or moving a pointer, and previously sent calls reconcile without replay.
  - Covers AE4. Verify actual later harvest ticks, shared Chatter and release work, and two consecutive replacement hours with freshly validated copy for representative eligible brands in the 1-, 7- and 30-day windows. Verify eligible 365-day output when supported and otherwise verify the insufficient-history state. Disable the replacement in an authorized rollback check and verify the latest eligible saved text or availability state is served without reviving the old scheduler.
- **Verification** — Retain logs and ledger counts by workflow and stage, backlog age, fresh window cutoffs, and independent service health. Verify the exact deployed revision and activation on staging.

---

## Verification Contract

| Proof | Required evidence |
|---|---|
| Measurements and content | Replayed MiniMax evidence, four schedules, correct cutoffs, matched scopes, no model call for inadequate annual history, cited source text |
| Worker and storage | Actual scheduler-to-ledger integration with fake transport, duplication and timeout cases, per-window publication fences and duration, plus aggregate per-hour and daily spend and call ceilings |
| User-facing behavior | Initial and asynchronous scopes match in Django/JavaScript tests. Real browser checks exercise order, scroll, window selection, race, and freshness. Run Postgres-required cases against task-owned fixture data using the repo’s normal test setup |
| Retirement | Deployed revisions and live settings verified when authorized. At least two hourly cutoffs show fresh validated text at representative eligible brand/window pairs as well as intervening harvest cycles, zero new legacy paid reservations and successful unrelated queue work. Report insufficient-history, budget and timeout outcomes separately from fresh text. Paid tests use explicitly authorized bounds |

---

## Definition of Done

- The supported chart windows get new saved hourly outcomes. Short or incomplete annual coverage is visible and does not consume writer calls.
- The replacement homepage Trend Summary shows all 21 current brands in one vertically scrollable list in their on-screen pill order. Filtering shows only the selected brands in that order. Each reads the matching brand and window from those saved outcomes.
- The MiniMax backlog and rate regressions, normal scheduler call chain, and browser refresh race all have coverage.
- Authorized operational verification proves that the old summary dispatch, demand and paid continuations stopped and that shared work continued. Rollback preserves those retirement fences.

---

## Delivery Exceptions

The owner selected exact-commit staging once the shared web service and database are available, followed by production promotion.

### Staging baseline

At intake, Render staging web was live on the Pulse candidate `1ecb5d958c17f4e763851a2bfb1411fab42cbef0` (deploy `dep-dc8nsis9v7es739or13g`). The remote staging branch pointed to the Chatter revision `fa85d9d3d26dabcf717ef499f5524f036ff5f00d`. The TrendNarrative worktree cannot fast-forward that branch from its current base. Recheck the service and branch before promotion and preserve the incumbent staging work.

The MiniMax 30-day data-to-copy replay and 170 local tests verify the two-peak recap slice.

On December 7 JST, Pulse released shared staging for a temporary preview. Preserve the `staging` Git ref at `fa85d9d3d26dabcf717ef499f5524f036ff5f00d`, `pushinweight_staging` through `0247_release_access_channels`, and other work on the database, including graphics run 114. The production feature candidate `9bf69fa5fb24acff28c0742cdebb4d5e5ec043c3` contains nine migrations missing from that database. The schema-compatible preview `bb9ab2ee2f26a8a24ea3c5f93c35cc232957db8a` applies the application changes on top of the exact Pulse web revision. It includes zero migration changes and uses the existing staging topology. This is a preview-only candidate and does not satisfy the production candidate's exact-revision staging gate.

The preview uses the existing web service with a temporary, labelled replay of the saved MiniMax test output. Use the Pulse worker on `8e094beb2bad870b54ecceb0590c9e474045f523` with queue `trend-narratives` and concurrency and prefetch of one. A worker restart also runs Chatter recovery hooks, so exercise the new work admission and publication with fake transport in the isolated database. Keep the existing web enqueue and provider call settings off. Apply no Blueprint. At handback, remove only the recorded preview rows and confirm both original live service SHAs, the settings snapshot, the idle queue and the migration ledger.

### Staging preview and handback

On December 7 JST staging web deploy `dep-dcauule7bikc73dsfikg` served preview `bb9ab2ee2f26a8a24ea3c5f93c35cc232957db8a`. Live server checks verified the 21-card projection in pill order, a MiniMax-only 24-hour chart response, and the MiniMax dashboard refresh for 7, 30 and 365 days. The operator link used the existing Google staging sign-in. Local browser and performance verification used the same preview revision, with 607 tests and 372 subtests passing, 5,215 homepage and 38 Each obligations passing, and sealed candidate performance attempt `c38966b0bc17555c75de2636` clean. The separate Finance and TrendNarrative runtime suite passed 97 tests.

Handback verified staging web back on `1ecb5d958c17f4e763851a2bfb1411fab42cbef0` in deploy `dep-dcav2d2vcj2c73bdeeg0`, with the existing worker still at `8e094beb2bad870b54ecceb0590c9e474045f523`. Both configurations matched the restore snapshot. The staging ref matched the handoff, harvest remained suspended, and the single headline worker had concurrency and prefetch one with all task counts at zero. The staging database remained at `0247_release_access_channels`. A read-only check found zero preview runs, content rows or selections and confirmed that graphics run 114 was present. Provider calls stayed disabled during the preview. Production cutover remains pending.

### Owner review in progress

The owner asked to reopen staging and leave the preview live until their review is complete. Staging web deploy `dep-dcb03e7lk1mc73bq9qo0` is live at `bb9ab2ee2f26a8a24ea3c5f93c35cc232957db8a`. Deployed endpoints returned 21 cards in pill order, a MiniMax-only 24-hour response, and the MiniMax dashboard summary for all four windows. The only historical sample copy is MiniMax. The original Pulse worker and saved service settings were verified, and the staging migration ledger remains at `0247_release_access_channels`.

The review owns runs `119–122`, marked `trend-summary-preview:20261207:owner-review`. The scoped database helper and read-only service verification are under `/Users/fuchitalee/.local/share/pushinweight/trend-narrative-checks/staging-owner-review-20261207/`. When the owner finishes reviewing, use the scoped helper to remove these rows, restore the original web SHA and carry out the handback checks above.

### Local verification

Production promotion is pending the coverage and staging gates below. The hourly runtime suite exercised receipt/observation cutoffs, duplicate slot admission, ordered pointer activation, 365-day no-read eligibility, editor and critic publication through fake transport, saved source citations, and a second hour reusing the same copy with no new provider call. The focused homepage suite exercised all 21 cards, scrolling, brand and chart-window selection, and the individual dashboard refresh. The focused reader suite passed 42 checks, and the bilingual refresh retest passed. Both Render declarations passed Blueprint validation. The broader UI assurance run stopped after failures, and the full affected and release-candidate gates remain open. Verification used isolated fixture databases and made no live writes or paid calls.

### Production coverage preflight

The December 6, 2026 read-only production audit at 01:00 UTC found 140 minutes of shared search coverage gaps in the preceding day, 246 minutes in the preceding week, and 2,859 minutes in the preceding 30 days. Those figures pool successful receipts across policy revisions, so they represent the best possible coverage before requiring exact query attribution. Replaying the application receipt query also returned zero routes covering each full window. An active shared lookback clamp intersected all three windows. KTD3 and AE4 therefore prevent accepting a cutover that claims newly verified full-window recaps. The existing 365-day insufficiency behavior remains applicable.

The owner requested production deployment and confirmed that the individual dashboard must use the replacement. The staging smoke test confirmed the individual dashboard reads the saved result for MiniMax at 1, 7, 30 and 365 days. The production branch was integrated with live `main` revision `b0cc51306ef25bb317fa5012ca2804355603e061`. The focused release-branch run passed 72 tests and two subtests, including the dashboard refresh races, saved summary projection, homepage screenshot baselines, and deployment topology.

The December 7 recheck used the 02:15 UTC collection cutoff. Pooling complete shared receipts across policy revisions still left 195.0, 398.2 and 3003.7 uncovered minutes for 1, 7 and 30 days, respectively, with 8, 8 and 17 active shared backlog windows. The latest shared backlog includes pending lookback clamps and a failed search, and the 30-day window also intersects quarantined page-cap gaps. All brands require the shared search in the current coverage policy. The production database has every core migration needed by this branch. The shared staging database is still missing nine required core migrations, so it can continue hosting the Pulse-based review preview but cannot stage the unchanged production candidate under the existing preservation agreement. Production release remains pending.

<!-- BEGIN OLLIJA DELIVERY GUIDE -->
## Ollija Delivery Guide

Generated by `ollija annotate-plan`; do not edit between the markers. Delivery policy lives in `AGENTS.md` under "Plans and delivery". Project facts (host, repository, branches, environments, URLs and blueprints) live in `.ollija/project.yaml`. Record owner exceptions under Delivery Exceptions below.

- Plan: `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/plan/hourly-finance-trend-summary/docs/plans/2026-12-03-150012-plan-hourly-finance-trend-summary-plan.md`
- Branch: `plan/hourly-finance-trend-summary`
- Change: `plan-hourly-finance-trend-summary-2026-12-03-150012`
- Active worktree: `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/plan/hourly-finance-trend-summary`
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
    - From `/Users/fuchitalee/development/pushin-weight-v2`, require `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/plan/hourly-finance-trend-summary` to remain registered, clean, unlocked, and at the verified candidate SHA. If any guard fails, retain it and report the reason.
    - Run `git -C /Users/fuchitalee/development/pushin-weight-v2 worktree remove /Users/fuchitalee/development/pushin-weight-v2/.worktrees/plan/hourly-finance-trend-summary` without `--force`.
    - Preserve the local and remote feature branches. Continue final reporting from the authoritative repository root.

Occupied staging: if a staged route finds `staging` in use by an unrelated release while production is authorized, follow the occupied-staging default in `AGENTS.md`.
<!-- END OLLIJA DELIVERY GUIDE -->
