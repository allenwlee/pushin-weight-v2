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

Replace the broken Trend Summary with short headlines that describe the curve of collected posts and name what people were discussing when the sources support it. Refresh the saved results every hour for the chart’s 1-, 7-, 30-, and 365-day windows. Stack the cards vertically in the same order as the “Trending models” pills. The default shows all 21 homepage brands in pill order. Selecting one or more brands narrows the list to their TrendNarrative cards in that same order. Disclose every collection gap. When up to half of the expected collection time is missing, summarize the periods with enough evidence. Above half, show “More than 50% of expected data is missing” in place of a recap. A 30-day recap can still describe the overall direction with up to 5% missing collection time when the comparisons support it. Keep the annual history check and skip the model call when the evidence supports only an availability message. Verify fast loads and filter changes, then prove the old jobs stopped firing while harvesting and other shared worker tasks kept running.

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

The December 7 production audit found shared collection gaps inside all three shorter windows. The current code rejects each entire brand window when any required route has an unresolved gap. That suppresses usable sections of the curve across the entire roster. Treat intermittent collection, delayed enrichment, and late recovery receipts as normal inputs.

The MiniMax trial proved a useful replacement for the visible copy. The requested wording pattern describes the within-window change and where it happened, then links that timing to what selected posts reported. Its 127% compares the first and last three-hour block rates. Its “most of the rebound” means 63.4% of the rise from the overnight low arrived over the final two blocks. Neither figure is a change in total volume versus the previous day.

### Requirements

**Copy and coverage**

- R1. Produce a short, curve-first headline for each eligible brand. State the selected window and the comparison basis in plain language. Use “as posts reported” or equivalent for contemporaneous evidence. Claims about a driver require supporting sources. On the 24-hour view, describe a surge over its observed duration. Each hourly pass can revisit a rise still in view when new translations, classifications or follow-up posts clarify it. Keep the existing localized headline and optional detail presentation.
- R8. When category comparisons are supported, put one sentence in the second paragraph describing the largest supported changes in post type, audience topic, sentiment, geopolitics, and product labels within the selected window. For a peak, compare that interval with the preceding interval of equal duration when both have adequate coverage. Use the actual measured intervals and saved label counts. Omit a category when the available data does not support a meaningful change. Keep the same comparisons across languages.
- R9. When the headline identifies a confirmed product launch from an official brand account, cite the launch post and include the official handle and the date and time of the post to the minute. For a launch supported only by unofficial reports, use approximate timing and omit account names and handles. Display editorial times in Pacific Time using `America/Los_Angeles` so daylight saving and date changes are correct. In the rolling 24-hour view, lead with a natural relative time for the peak and use “about N hours ago (H:MM PST/PDT)” for a confirmed official launch. Compute relative ages from the underlying timestamps at display time so cached headlines age correctly. For a measured peak spanning an interval, describe its duration or time range and avoid implying an exact peak minute. Retain the absolute source date and time in the citation.
- R11. When Finance identifies two significant peaks, describe both in chronological order, with each peak’s Pacific Time range and an explanation supported by posts from its own interval. Give the larger peak its correct window context. When an interval lacks useful sources, describe its measured activity alone. For official announcements, derive the handle, timestamp and citation from the selected post at runtime.
- R2. Follow the selected chart window across 1, 7, 30, and 365 days. Base each result on that window’s own coverage and bucket schedule. When there is insufficient usable history, show an honest window-specific state and skip the model call for that brand and window. A 365-day view with short history must never present a full-year measurement.
- R12. For each supported window, publish a scoped recap when the missing share is at most 50% and specific periods have sufficient evidence. Whenever coverage is incomplete, show a localized missing-data disclosure, including when the gap is within the usual allowance. For a narrower recap, show the relevant Pacific Time range or ranges. Use a duration-based missing-time policy for overall direction, anchored at up to 5% missing in 30 days. Require covered, comparable periods for that direction. Adding a duration must reuse the policy without a new hard-coded allowance. Exact whole-window totals and an unqualified highest peak require complete coverage. A gap is unknown activity. A verified zero is a count. When volume comparisons lack support, show a deterministic count for a sufficiently observed period or an availability state. The model never decides eligibility. Above 50% missing expected collection time, show only the localized availability message “More than 50% of expected data is missing” and skip generation.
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
- AE3. A viewer switches from 24 hours to 7 days and gets the saved 7-day facts and cutoff. On 365 days, a brand with reliable collection for less than half the requested year shows the blanket missing-data message and generates no paid request. With sufficient evidence in at least half the window, it can show a clearly dated partial recap. Whole-year framing still requires established annual history.
- AE4. Following authorized cutover, logs cover at least two consecutive hourly cutoffs. The replacement processes each window once, including partial coverage and skips. Old summary jobs make zero new paid calls. Harvest ticks and shared non-summary tasks continue.
- AE8. A 24-hour fixture loses three hours in the middle and has a well-observed later rise. The card says “Posting rose from 40 to 80 posts an hour between 2 and 4 PM PST. Collection was incomplete elsewhere in the past 24 hours.” It draws both measurements from consecutive complete periods. Move the gap over the later period or its baseline and verify that the comparison disappears. A fully observed quiet interval can still report zero.
- AE9. A 30-day fixture has two separately supported peaks and a two-hour gap between them. The card still gives a 30-day recap with a coverage note and describes both observed peaks with their own ranges and sources. Move the gap over the second peak or its category baseline and verify that only the unsupported claims disappear. Exercise exactly 36 hours missing and 36 hours plus one second to verify the inclusive 5% boundary. An incomplete window cannot establish an unqualified 30-day high.
- AE10. An hourly pass sees an unresolved gap and saves a scoped recap or an availability state. A later pass sees a reconciled replay receipt and can publish a broader recap at the same cutoff. Duplicate and late executions preserve the latest eligible result. With sparse inputs and no supportable claim, there are zero editor and critic calls.
- AE11. Exercise a small gap below the usual allowance, a gap above the allowance, exactly 50% missing, and one second more than 50% missing. Both readers display a disclaimer in all incomplete cases. At exactly 50% the fixture can render a supported dated recap. Above 50%, both surfaces show only “More than 50% of expected data is missing,” with no generated or stale recap and zero model calls. Apply the threshold to the unrounded missing-time share.

---

## Planning Contract

### Key Technical Decisions

- KTD1. **Keep a single hourly trigger and reuse the worker.** Add one enqueue-only hourly Render job for the replacement. Give it a stable hourly scheduling identity. Determine what the available evidence supports at execution time. Pin the facts cutoff to the latest eligible committed collection boundary for that slot and display that cutoff. The schedule identity remains independent of collection lag. Keep the existing queue worker and broker because Chatter, editorial refresh, and product-release acquisition and recovery share them. Preserve the existing concurrency and prefetch safeguards. Disable legacy summary producers and successors. The harvest-completion callback still dispatches editorial work, so extract that responsibility before removing its summary branch. A dedicated hourly trigger avoids conditioning refresh on whether a harvest callback arrives.
- KTD2. **Generate per window from the full pill roster.** Key each run by workflow, chart window, and hour using existing `scope_key` plus `interval` uniqueness. Measure the canonical tracked brand roster in bounded chunks inside a read-only consistent snapshot at one cutoff. Use the receipt-backed cutoff for post publication time and the independently frozen observation timestamp for fetch eligibility. A post published before the boundary and collected by the settling harvest can count. Later fetches cannot change a sealed snapshot. Before reusing a headline at the same data cutoff, compare the scoped measurements, usable excerpts, enrichment and evidence relevant to its explanation. If these inputs are unchanged, reuse the result without a provider send. If materially changed, the later hourly slot may publish a revised explanation at the same coverage cutoff. Order equal-cutoff publications by hourly slot so a slow earlier run cannot overwrite the revision. Avoid the previous all-brand candidate/rank step and the finance reader’s separate 100-brand request limit by batching without truncation. Limit admitted in-flight batches and use a finite call deadline within the slot so unrelated work can run between batches. At the deadline, close unstarted or unresolved outcomes into visible terminal availability or same-scope fallback without resending. The time, call and spend budgets apply to the entire portfolio across all four windows, including any required critic batches. A missed slot expires once superseded. A duplicate dispatch rejoins an unsent reservation or a finished result. Ambiguous paid sends remain recorded and are resolved without replaying the same paid request.
- KTD3. **Determine coverage from stored brand post volume (owner amendment 2026-12-08 16:20 JST).** Replacing exact TwitterAPI `query_text` receipt gating (which falsely reset 7d/30d/365d coverage whenever a brand's query terms or noise exclusions evolved), measure coverage directly from stored classified brand posts at 15-minute bucket resolution (`date_bin('15 minutes', created_at, '2000-01-01 00:00:00+00')`) as of the sealed observation timestamp (`fetched_at <= observed_at`). Reuse the existing trigger-tracked `home_brand_time_counts` materialized view for closed-day history plus the live tail from `posts JOIN posts_brands` (0 new tables, 0 new migrations, automatic exact fallback when unpopulated). Pin `latest_trend_facts_cutoff(observed_at)` to the newest closed 15-minute boundary backed by stored non-sentinel brand posts (exact alignment with all 1d/7d/30d/365d bucket schedules). A 15-minute bucket is covered for a brand when tracked-brand collection produced classified posts in that bucket and the brand already had at least one classified post on or before that bucket (preventing quiet small brands from being falsely penalized while keeping newly added brands and real site-wide outages honest). Retain the 50% missing-time stop before post aggregation or provider admission, the 5%/1% `missing_time_allowance`, and the 365-day opening-history check for whole-year framing.
- KTD4. **Use the existing editorial adapter with a dedicated curve-first prompt version.** Reuse the TrendNarrative editor and critic transport and binding validation on the configured DeepInfra path. Version the critic with the editor. The old v56 final writer drops earlier drafts and requires headline numbers to come from a single post, while the existing risk routing sends measurement claims to that critic. The new critic must validate collection-derived figures against scoped packet facts and post-reported claims against source excerpts. Its output must preserve the curve-first contract. Skip rank because pill order is authoritative. Supply exact rate denominators, displayed rounding and the scoped supporting fact for “most of the rebound.” Bring a bounded, time-stratified sample of relevant post excerpts. For repeated peaks, lower the required local peak rate to 1.5 times the window median. Apply that threshold only to repeated-peak detection and update its fact basis accordingly. Keep separate cutoffs for other Finance phase and historical comparisons. For the 24-hour view, use the existing fine-grained series to locate the rise across adjacent covered bins. Its start and end can cross quarter-hour boundaries or span multiple intervals. A headline describing what people posted during the climb needs a cited excerpt published within it. A later post inside the selected window that explicitly refers back to the rise may support a separately attributed follow-up. Keep its publication time distinct from the earlier movement. While evidence is thin, report the observed movement alone. Use measured category changes only when their scope supports the prose. The old editor prompt favored the topic first and ignored supplied rates in the first MiniMax trial. The new prompt pins the curve in the headline and allows restrained qualitative wording when a percentage lacks a valid base. Retain the existing text validation and applicable automated critique without inheriting the current-headline picture dispatch.
- KTD5. **Save immutable output in existing PostgreSQL records.** Use `original_content_runs` for cutoffs, brand manifests and execution identity, `original_content_calls` for reservations and usage, `original_content` for one workflow/output/brand outcome per run, `original_content_texts` for localization, and `original_content_sources` for actual source citations. Advance `original_content_selections` monotonically at its existing unique `window_days` pointer. It cannot hold a separate named shadow run selection under the current constraint, so shadow runs remain unselected. Filter reader and history fallback by the new workflow, same brand and same window. Save facts and citations using the existing packet contracts and validation at the write boundary. New tables **0**, retired tables **0**, new fields **0**. Historical aliases and existing authored-content rows retain their integrity.
- KTD6. **Read saved results independently of generation.** On SSR and the existing chart and Each refreshes, load one visible set and read its eligible selected rows, localized text and state in bounded queries. Evaluate Summary selection mode independently of the homepage chart/feed’s default open-tier subset. Use the ordered pill projection shared by SSR and refresh. Read the Summary cutoff independently of prepared chart freshness. PostgreSQL is authoritative and the first implementation can use the existing response path without a new cache service. If measurements justify caching rendered data, reuse the project cache with a visible-run, window, locale, and selection identity key. Browsing, polling, and filter clicks perform reads only and never create demand, paid calls, or a deferred generation job.
- KTD7. **Fence old work before promoting the new selection.** Prevent new legacy reservations and outbound calls before activation, including messages already queued. Leave time-bounded compatibility handling for live deployments until old delayed jobs and leases have expired or been reconciled. Preserve authorized sent-call reconciliation and history. Rollback serves same-workflow last good or an availability state and can disable the new trigger independently. It leaves the old paid producers disabled. Do not purge the shared queue, stop harvesting, or suspend the worker.

### High-Level Technical Design

```mermaid
flowchart TD
  H[Hourly enqueue-only trigger] --> R[Durable run per chart window and cutoff]
  R --> C[Bounded counts, coverage and source excerpts]
  C -->|Supported full or partial curve| E[TrendNarrative editor and applicable critic]
  C -->|Count or availability only| O[Saved per-brand outcome]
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
| Partial coverage with valid comparisons and at most 50% missing | Show the supported recap and missing-data disclosure on both readers |
| More than 50% missing expected collection time | Show “More than 50% of expected data is missing” on both readers and skip generation |
| No defensible comparison | Show a verified count for an observed interval when useful, or the availability state for that brand and window |
| Provider or budget failure with adequate measurement coverage | Same-brand and same-window last good with its original cutoff when available |

### Coverage resilience amendment

| Approach | What readers get | Tradeoff |
|---|---|---|
| Summarize fully observed stretches inside the selected window | A curve-first recap of supported rises, falls, or local peaks, with a note where collection has gaps | Useful during outages. Wording loses full-window superlatives and totals until the entire window has evidence. |
| Compare a narrower, stable set of sources | A labeled recap of a consistent subset, such as posts collected from the same monitored accounts on both sides of a comparison | Can work when broader search was interrupted. It requires route-to-post provenance and a stable denominator so the narrower population is visible. |
| Recover gaps in the background | Wider or complete recaps once existing backfill and receipt reconciliation recover the relevant intervals | Improves later hourly passes. Recovery can lag, hit page caps, or be unable to retrieve historical data. |

**Proposed first release.** Use fully observed stretches and accept reconciled recovery receipts on later hourly runs. Treat a narrower source set as a follow-up option once `CollectionObservation` can prove equivalent route-to-post membership in each interval. Start with the coverage rules below and judge usefulness against actual outage-shaped fixtures. Use the 30-day missing-time limit to decide whether month-level framing is available. The evidence for each actual claim still controls what the recap can say. An outage over a peak matters even when aggregate coverage is high.

- **Full window.** Apply existing Finance calculations when all periods needed for the claim are covered. A full-window count or peak maximum requires coverage across the whole requested window. A claim about a continuous rise or fall requires contiguous comparable buckets. An overall direction can use separated measured periods when the 30-day tolerance and comparison rules below are met.
- **30-day tolerance.** Allow an overall 30-day recap when missing verified collection time is at most 5% of the requested window, inclusive. That is 36 hours of a rolling 720-hour window. Measure the complement of the union of verified intervals for that brand, clipped to the requested window, so overlapping gaps count once. Use covered, comparable periods near both ends and check that the direction is supported by the observed series after excluding incomplete buckets. The percentage is an allowance for the framing. Any specific comparison, peak, or explanation still needs its supporting intervals and sources. If a gap removes a key baseline or important peak, narrow or omit that claim. Above 5% missing, keep supported interval-level summaries and date ranges. The scale below proposes extending this allowance to other durations. Keep the claim-specific rules and the separate annual history check.
- **Partial window.** Run peak and phase calculations inside contiguous covered segments. Require two adjacent, equal-duration complete buckets for a rate change and covered local neighbours for an interior peak. If coarse buckets lose a usable stretch, use the existing finer grain for that window and state the measured times. Apply Finance's existing significance and sample rules for the relevant metric. Keep the 1.5× repeated-peak rule for its original purpose. With disconnected stretches, give local claims their own date ranges and never join them as one movement. Preserve official source attribution, absolute Pacific timestamps, and the 24-hour relative-time presentation.
- **Limited evidence.** When a complete observed interval has a useful count and lacks a comparable partner, show a deterministic count with its time range. If there is no usable interval, show “Not enough collection data.” Reserve “No posts” for a fully observed scope with a measured zero and name that scope. Never substitute a percentage estimated from coverage or treat silence over a gap as a fall. Keep a source-only launch card as an optional follow-up. Reporting an event without evidence about the curve is a different editorial promise.
- **Category changes.** Check completeness and comparability for each peak and its equal-duration baseline separately. Use the same source scope, label family, and denominator definition on both sides. If either side has inadequate collection or enrichment coverage, omit that category. Omit the second paragraph when none qualifies. A delayed translation or a newly linked source can change the explanation on a later pass without changing the original activity timestamps.
- **Hourly state.** Show the coverage state alongside the facts cutoff on homepage and Each. Use claim-specific Pacific date ranges, and use a verified duration or a short localized gap note when it helps a reader distinguish the recap from the selected window. Derive any displayed covered duration from the verified interval union clipped to the requested window. An older same-brand and same-window recap carries its original dates and a stale state. If the hourly scan finds no new settled cutoff, retain the last saved cutoff and expose its freshness. On a cold start with no defensible cutoff, show availability and skip generation. A repaired interval changes the saved packet identity only if it changes the claims, scope disclosure, or evidence. Unchanged facts and evidence reuse saved copy under the existing spend limits.

### Sliding coverage scale

Derive a missing-time allowance from the elapsed window duration. Keep allowance and bucket resolution independent. The 30-day anchor is approved at 5%. The values for other durations are proposals to compare in the outage replay.

| Policy | Benefit | Tradeoff |
|---|---|---|
| Flat 5% | One rule and one explanation for every window | Allows 18 days 6 hours in a 365-day window. Duration alone gives that outage the same treatment as many short gaps. |
| Taper after 30 days | Preserves the 30-day anchor and lets absolute tolerance rise more slowly for longer windows | Adds one parameter for the longer-window rate. Verify it improves decisions on the 90-day and annual fixtures. |
| Weight where gaps fall | Handles outages over recent surges, peak baselines, and seasonally important stretches more carefully | Requires evidence about the proposed claim. Use this check for every policy. Calibrate a separate maximum consecutive-gap rule only if the replay shows it would change useful decisions. |

**Proposed default for replay.** Allow 5% of the first 30 days and 1% of the remaining duration. Compute both parts from elapsed seconds using the same function for every window. The budget increases continuously in absolute time as the window grows, while the percentage tapers after 30 days. Compare it against flat 5% before choosing the post-30-day rate.

| Window | Flat 5% | Tapered allowance |
|---|---:|---:|
| 24 hours | 1h 12m | 1h 12m |
| 3 days | 3h 36m | 3h 36m |
| 7 days | 8h 24m | 8h 24m |
| 30 days | 1d 12h | 1d 12h |
| 90 days | 4d 12h | 2d 2h 24m |
| 365 days | 18d 6h | 4d 20h 24m |

Apply two independent checks. First, verify whether total missing collection time is within the allowance, inclusive. This controls whether the card can use overall-window framing. Second, verify each comparison's baseline and measured periods independently. A two-hour gap on a quiet day can leave a 30-day recap useful. A gap that covers a 15-minute launch spike can suppress that claim even if it is below the allowance. Use local, dated recaps when overall framing lacks support. Keep the annual opening-history check for claims about the entire year. The 3-day and 90-day durations are for policy replay until those windows are introduced in the chart.

### Missing-data disclosure and 50% cutoff

Compute the missing share from expected collection time in the selected brand and window. Use the complement of the verified interval union so overlaps count once. This measures time without verified collection and gives no estimate of how many posts were missed. Apply thresholds before rounding display values. Show the disclosure alongside the saved recap on the homepage and Each, in each supported locale. Include a concise missing-time measure and the recap's actual dates where those help. Use the saved coverage state on refresh so the display never depends on the model mentioning the gap.

| Missing share | Card behavior |
|---|---|
| 0% | Show the supported recap without a missing-data disclosure. |
| Above 0% through the sliding allowance | Show a supported overall or scoped recap with the missing-data disclosure. |
| Above the allowance through 50% inclusive | Show a supported recap about dated, observed stretches with the disclosure. If comparisons lack evidence, show a verified interval count or an availability state with the disclosure. |
| Above 50% | Show “More than 50% of expected data is missing” as the entire summary. Save the availability outcome before post aggregation or model calls. Older copy cannot take the place of the message. |

The 50% cutoff applies to every duration. For 365 days, the annual opening-history check also governs whole-year wording. A partial recap in that view uses the dates it actually covers.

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
  - Covers AE3. Exercise each window’s bucket bounds and a partial 365-day history. Assert that missing opening history prevents whole-year aggregation and claims. A fixture with enough observed collection can generate a dated partial recap. A fixture above 50% missing generates zero paid requests and shows the missing-data message. Test broader eligibility when reliable evidence is sufficient.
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

### U5. Publish useful recaps through collection gaps

- **Goal** — Implement R12 and AE8–AE11 across the existing measurement, background run, and saved-reader paths. Follow U1–U3 and complete before U4.
- **Files** — `monitor/trend_narrative_coverage.py`, `monitor/trend_narrative_hourly_snapshot.py`, `monitor/trend_narrative_facts.py`, `monitor/trend_narrative_packet.py`, `monitor/trend_narrative_generation.py`, `monitor/trend_narrative_tasks.py`, `monitor/trend_narrative_projection.py`, the existing home and Each templates and reader scripts, and their current tests. Reuse `CollectionRun`, `CollectionJobTarget`, `CollectionScopeRun`, `HarvestBacklogWindow`, and the existing authored-content records. Tables added or retired **0**. Fields added **0**.
- **Approach** — Compute receipt spans once per exact route and window, then derive per-brand covered buckets in the bounded snapshot. Keep the total-time allowance in one configurable duration policy shared by the four existing windows. Treat 3 and 90 days as policy test inputs without exposing them as chart windows yet. Read counts and excerpts for eligible scopes. Extend the existing versioned packet with approved interval boundaries and facts. Validate them at the save boundary and constrain both editor and critic to those facts and source excerpts. Include the usable scope in reuse identity and read older stored packets through the existing compatibility path. Apply the 50% cutoff before post aggregation and save its availability outcome before any provider admission. Save a deterministic count or availability outcome when there is no supported curve. Both readers use the same saved coverage note and cutoffs, with no new reader-triggered work.
- **Verification** — Replay leading, interior and trailing gaps, a gap over a candidate peak, an unrelated brand's gap, missing opening history, a real zero, mismatched category enrichment, and receipt recovery after the observation timestamp. Include the December 7 production gap pattern and a complete MiniMax control. Test the six durations in the scale, the inclusive 30-day anchor, monotonicity across the anchor, and an isolated gap versus one long outage with the same missing duration. Verify that both readers disclose gaps below and above the sliding allowance, that 50% remains eligible for scoped copy, and that any higher share triggers the blanket message without paid calls. Compare candidate policies on whether the surviving headlines are both useful and evidenced, with a partial-year fixture for 365 days. Record counts by window for complete recaps, partial recaps, counts, and unavailable cards, plus query time, provider calls and unsupported-claim validation results. Require at least one useful, supported recap in each of 24 hours, 7 days, and 30 days on the representative outage replay. Require zero false zeros, bridged gaps, unsupported month-level framing, and unqualified full-window totals or maxima under incomplete coverage. Verify equal-cutoff repair, an hour with no new settled cutoff including cold start, duplicate delivery, budget caps, saved reader parity, and browser race cases.

### U4. Cut over and retire legacy summary work

- **Goal** — Replace the feature and retire its obsolete work in the delivery environment without disturbing adjacent workflows. Covers R3, R6 and R7. Depends on U1–U3 and U5.
- **Files** — `monitor/management/commands/run_cycle.py`, `monitor/tasks.py`, `monitor/trend_narrative_dispatch.py`, `monitor/trend_narrative_queue.py`, `monitor/trend_narrative_demand.py`, `monitor/editorial/dispatch.py`, `project/settings.py`, `render.yaml`, `render-staging.yaml`, `scripts/staging_refresh/database.py`, `tests/test_trend_narrative_dispatch.py`, `tests/test_trend_narrative_tasks.py`, `tests/test_render_headline_topology.py`. Update the owning operating and headline reference documents under their repo skills.
- **Approach** — Apply KTD1 and KTD7. Inventory actual routes, flags, callbacks, old task types, delayed deliveries and staging-copy defaults. Keep engineering changes at the post-commit adapter boundary and follow `.claude/skills/change-harvester/SKILL.md` before changing that call chain. In the authorized environment, deploy compatibility fences, verify zero new legacy admission, prepare the saved replacement, then move existing window selections and readers together. Remove retired configuration and handlers once old deliveries have drained. Update both Blueprint declarations and deployed state, preserving the shared queue, broker and worker. Historical records remain readable for audit.
- **Test scenarios**
  - Drive a completed scheduled harvest through the real command handoff with fake transports. Verify independent editorial dispatch still occurs, with zero legacy summary jobs, reservations, or provider sends.
  - Replay pre-cutover messages and partial deploy order. Verify old messages terminate without initiating paid work or moving a pointer, and previously sent calls reconcile without replay.
  - Covers AE4. Verify actual later harvest ticks, shared Chatter and release work, and two consecutive replacement hours with freshly validated full or partial copy for representative eligible brands in the 1-, 7- and 30-day windows. An exact-window coverage gap is expected and the local claim must pass the revised validation. Verify eligible full or partial output on 365 days and the blanket message when more than half the expected collection time is missing. Disable the replacement in an authorized rollback check and verify the latest eligible saved text or availability state is served without reviving the old scheduler.
- **Verification** — Retain logs and ledger counts by workflow and stage, backlog age, fresh window cutoffs, and independent service health. Verify the exact deployed revision and activation on staging.

---

## Verification Contract

| Proof | Required evidence |
|---|---|
| Measurements and content | Replayed MiniMax evidence, four schedules, correct cutoffs, matched scopes, zero model calls above 50% missing, qualified annual scopes, cited source text |
| Worker and storage | Actual scheduler-to-ledger integration with fake transport, duplication and timeout cases, per-window publication fences and duration, plus aggregate per-hour and daily spend and call ceilings |
| User-facing behavior | Initial and asynchronous scopes match in Django/JavaScript tests. Real browser checks exercise order, scroll, window selection, race, and freshness. Run Postgres-required cases against task-owned fixture data using the repo’s normal test setup |
| Retirement | Deployed revisions and live settings verified when authorized. At least two hourly cutoffs show fresh validated full or partial text at representative eligible brand/window pairs as well as intervening harvest cycles, zero new legacy paid reservations and successful unrelated queue work. Report insufficient-history, budget and timeout outcomes separately from fresh text. Paid tests use explicitly authorized bounds |

---

## Definition of Done

- The supported chart windows get new saved hourly outcomes. Every incomplete recap discloses missing data. Above 50% missing, the blanket message replaces the recap and consumes no writer calls.
- With realistic short-window collection gaps, supported periods still produce well-scoped saved recaps. Finance and the writer reject movement across gaps, and homepage and dashboard agree on the claimed period and disclosure.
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

### Exact-commit staging for the amended release

Keep the owner-selected exact-commit route. Use an available isolated staging web and database with the production candidate's migration graph, or obtain owner approval for a disposable staging service and database if there is no suitable lane. Build from the candidate's migrations and load only the targeted fixtures for this release, including the recorded outage shapes. Verify the unchanged release SHA, homepage and Each, scheduling with fake transport, and database boundaries. Use owned preview rows and resources. Keep the shared Pulse staging schema at `0247_release_access_channels`, and preserve the staging branch and graphics work. A local migration replay can establish compatibility and prepare the fixture while the exact-commit staging lane is arranged.

### Coverage amendment verification

Local PostgreSQL and Chromium checks on the schema-compatible preview passed 107 tests. These covered gaps and the exact 50% boundary, saved recap disclosure on homepage and Each in English, Simplified Chinese and Japanese, old open-tab chart refresh, the late-quarter surge, and publication through fake editor and critic transport. A synthetic replay used the audited December 7 missing durations and produced supported scoped results for 24 hours, 7 days and 30 days. It establishes behavior under the representative outages. The current production receipt ledger still requires a readiness check.

Independent review of the initial amendment reported eight confirmed P2 findings. The follow-up keeps endpoint periods in the visible prose, preserves a recent rise and its supporting posts, retries the second candidate peak after a category timeout, includes supported adjacent category changes, preserves older open tabs, skips unused breadth aggregation, and seals the observation timestamp in the PostgreSQL snapshot. Locale catalogs and focus restoration were also updated. Zero tables were added or retired.

The inspected Render services offered no isolated staging lane for the candidate migration graph. The latest verified shared staging web is still `bb9ab2ee2f26a8a24ea3c5f93c35cc232957db8a`. The worker, settings and shared branch match the saved Pulse baseline. The schema-compatible local preview candidate is `4e526b857a8c984fc04266242e5d4364c30993ea`. The owner selected the same shared preview route. Deploy this schema-compatible commit to the existing staging web by exact SHA, leave the shared staging branch and migration ledger in place, and use only the existing scoped review fixtures. Exact production-candidate staging remains separate.

### Shared preview deployed

At 16:41 JST on December 7, Render web deployment `dep-dcb65c59el5s73bkjulg` went live at the approved preview commit `4e526b857a8c984fc04266242e5d4364c30993ea`. Checks on the running instance verified 21 homepage cards in pill order, MiniMax-only selection, and the individual dashboard response for all four chart windows. The 24-hour MiniMax historical preview demonstrates a 2% missing-time disclosure and the 365-day fixtures demonstrate the blanket message. These are simulated gaps on the existing owned runs 119–122. The latest core migration remains `0247_release_access_channels`. The worker and web settings match the saved baseline, and the shared staging branch remains at `fa85d9d3d26dabcf717ef499f5524f036ff5f00d`. The preview remains open for owner review. Handback removes the owned preview rows and restores the original web SHA as recorded above.

### Production coverage preflight

The December 6, 2026 read-only production audit at 01:00 UTC found 140 minutes of shared search coverage gaps in the preceding day, 246 minutes in the preceding week, and 2,859 minutes in the preceding 30 days. Those figures pool successful receipts across policy revisions, so they represent the best possible coverage before requiring exact query attribution. Replaying the application receipt query also returned zero routes covering each full window. An active shared lookback clamp intersected all three windows. This ruled out full-window copy for the affected windows. KTD3 and AE4 now require verifying whether those inputs support narrower claims before authorizing cutover. The amended coverage and annual-history checks govern the 365-day reader.

The owner requested production deployment and confirmed that the individual dashboard must use the replacement. The staging smoke test confirmed the individual dashboard reads the saved result for MiniMax at 1, 7, 30 and 365 days. The production branch was integrated with live `main` revision `b0cc51306ef25bb317fa5012ca2804355603e061`. The focused release-branch run passed 72 tests and two subtests, including the dashboard refresh races, saved summary projection, homepage screenshot baselines, and deployment topology.

The December 7 recheck used the 02:15 UTC collection cutoff. Pooling complete shared receipts across policy revisions still left 195.0, 398.2 and 3003.7 uncovered minutes for 1, 7 and 30 days, respectively, with 8, 8 and 17 active shared backlog windows. The latest shared backlog includes pending lookback clamps and a failed search, and the 30-day window also intersects quarantined page-cap gaps. All brands require the shared search in the current coverage policy. Use this outage pattern for U5 replay and record supported subperiods per window before promoting. The production database has every core migration needed by this branch. The shared staging database is still missing nine required core migrations, so it can continue hosting the Pulse-based review preview but cannot stage the unchanged production candidate under the existing preservation agreement. Production release remains pending.

The owner authorized production delivery after the shared-preview test. The production Blueprint validated and production has the candidate's existing core migration graph. The production route depends on resolving the separate exact-commit staging requirement.

The 07:45 UTC read-only production receipt probe found 12 brands at or below 50% missing in the 24-hour window. The first all-brand counts query hit its 10-second statement budget. The revised query scans posts once and admits only verified brand-bucket pairs. A read-only rerun on the same cutoff found six supported partial curves and zero count timeouts across the 12 eligible brands. PostgreSQL regression tests cover separate brand eligibility, exact bucket boundaries, and late fetched posts. At that cutoff all 21 brands crossed the 50% missing threshold on 7, 30, and 365 days under exact route attribution. The broader pooled receipt audit uses different attribution and is not a substitute for those per-brand claims. No provider was called during preflight.

Shared staging deployment `dep-dcb6i2gm7kps73948svg` serves the optimized query preview at `7b517df5149eb45424e3ef751d1d39c11945ca26`. The deployed reader returned all 21 homepage cards in order, the selected MiniMax card, and matching dashboard output across all four windows. Samples reused the existing preview rows. Render and PostgreSQL checks confirmed the saved worker and service configuration, shared staging branch, and staging migration ledger. The production candidate's migration ledger check found all 269 migrations already applied. Production remained at `b0cc51306ef25bb317fa5012ca2804355603e061` while the production route decision was pending.

The owner approved a disposable Render web service and PostgreSQL database for exact-commit staging, with a short worker verification job and cleanup afterward. Build the schema from the release commit and use targeted fixtures and fake transport. Keep all shared staging and production data and services out of this test lane. The affected UI run passed 821 tests and 354 subtests; its sole failure was a legacy-name fixture missing the existing provenance field. The fixture now represents an older row with empty provenance.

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
