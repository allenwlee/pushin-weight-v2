---
title: Milestone 2 Phase 2B — Big-Brand Chart Speed Fix & P2 Pulse Feed UI
artifact_contract: ce-unified-plan/v1
artifact_readiness: implementation-ready
product_contract_source: ollija-annotate-plan
execution: code
ollija:
  change_id: feat-pulse-feed-ui-and-chart-speed-20261210-2026-12-10-074145
  branch: feat/pulse-feed-ui-and-chart-speed-20261210
  workflow: plan
  delivery_target: production
  delivery_selected_by_user: true
---

# Goal

Eliminate the 15-second `503` timeout on big-brand `ChartEngine` requests (`llama`, `qwen`, `hunyuan`) and ship the owner-approved **P2 Pulse Feed UI** (3→2→1 card grid, live embedded ChartEngine cards with blinking live cursors at the tip of every line, tracked brand logos to the right of product names, datasource logos inside Chips-below legends, secondary Arena stats hidden on compact cards, clean pending-release state without 400 spam, and `/pulse/<uuid>` detail view with confirmed `product_aliases`) to production.

## Plain-English Summary

- **Goal and why it matters:** In our live post-Phase-2A audit, big-brand charts (`llama`, `qwen`, `hunyuan`) hit the 15-second `503` statement timeout because `_single_brand_discussion()` live-joins `621k` `posts` × `228k` `posts_brands` on every cold load. Meanwhile, `/pulse` still renders the old flat discovery list instead of the approved P2 card grid with embedded live charts. Phase 2B fixes both together so `/pulse` loads fast, displays live multi-source trajectories on every chartable card, and links cleanly to an expanded detail view.
- **Scope:**
  - **Part A (Speed):** Reuse `home_brand_time_counts` via `monitor.home_count_summary.materialized_boundary()` in `_single_brand_discussion()` (23.8 ms vs. >15,000 ms on live production, with exact live tail `[boundary, end)` and clean fallback when unpopulated).
  - **Part B (P2 Pulse Feed UI):** Port the owner-approved Chrome prototype (`001-pulse-feed-and-detail.html`) into Django (`monitor/pulse_views.py`, `monitor/urls.py`, `monitor/templates/monitor/pulse.html`, `monitor/templates/monitor/pulse_detail.html`, `monitor/static/pulse.css`, `monitor/static/monitor/pulse-feed-charts.js`, `monitor/static/monitor/single-brand-chart.js`, and `en`/`zh-cn`/`ja` copy).
- **Schema impact:** **Zero new tables, zero retired tables, zero new columns, zero migrations** (reuses existing `home_brand_time_counts`, `product_aliases`, and `core/brand_presentation.py` logo URLs).
- **Completion checks:** Isolated PostgreSQL 18 pytest sweep + Playwright browser tests (feed grid, blinking live cursor plugin, tracked brand logos, datasource chip logos, hidden secondary Arena stats on compact cards, pending cards firing zero chart 400s, `/pulse/<id>` detail view with confirmed `product_aliases`, `?release=<id>#release-chart` compatibility, `zh-cn`/`ja`/`en` locale rendering) + adversarial code review + exact-commit staging + live production verification across all 10 Render services.

## Product Contract

### Part A — Big-Brand Chart Speed Fix (`core/chart_engine.py`)
- In `_single_brand_discussion(resolved)` (unfiltered `hindsight` mode, `not request.classifications`, `product.brand_id` set):
  - Query `materialized_boundary(cursor, start, end, request.cutoff)` from `monitor.home_count_summary` (fail-open to `None` when non-PostgreSQL or unpopulated).
  - When `boundary` is returned and `boundary > start`:
    - Sum `HomeBrandTimeCount` (`home_brand_time_counts`) grouped by UTC day for `[start, boundary)` using `home_brand_time_counts_key`.
    - Query live `Post.objects.filter(brands__brand_id=product.brand_id, created_at__gte=boundary, created_at__lt=end)` only for the small tail `[boundary, end)` (when `boundary < end`), and merge per-day counts.
  - When `boundary is None`: keep the exact existing live `Post.objects.filter(...)` path.

### Part B — P2 Pulse Feed UI (`monitor/pulse_views.py`, `monitor/urls.py`, `monitor/templates/monitor/pulse*.html`, `monitor/static/`)
- **Feed Grid (`/pulse`):**
  - Responsive 3→2→1 card grid (`pulse-grid`) preserving `data-pulse-event="<dossier_id>"`, `data-pulse-pending-note`, `data-pulse-next`, and `?release=<id>#release-chart` compatibility.
  - Card header shows product title with **tracked brand logo** (`core.brand_presentation.brand_logo_urls()`) immediately to the **right** of the product name (only for tracked brands; untracked brands show text only).
  - Chartable cards (`can_open_chart=True`) mount an interactive Chart.js card chart via `/general/chart/?release=<id>` (throttled/queued cleanly via `IntersectionObserver` + bounded concurrency):
    - **Blinking live cursor** (pulsing outer ring + blinking core dot, respecting `prefers-reduced-motion`) at the final plotted point of every active line.
    - **Chips below** legend with **datasource logos** (**X**, **Hugging Face**, **OpenRouter**, **Arena**, **GitHub**, **OpenCode**) inside every toggle chip.
    - **Secondary Arena stats hidden** (`arena:rating_lower`, `arena:rating_upper`, `arena:variance`) on compact feed cards.
  - Pending cards (`can_open_chart=False`) render a balanced pending placeholder with `pending_release_note` and make **zero** `/general/chart/` requests.
- **Detail View (`/pulse/<uuid:dossier_id>`):**
  - Dedicated detail route (`pulse_detail`) rendering the expanded header (with tracked brand logo right of product name), confirmed/corroborated `product_aliases` badges (`core.product_aliases.product_aliases_for_product`), full interactive ChartEngine panel (`#ce-live-pulse` with blinking live cursor, datasource logos in legend chips, and all Arena stats available), related source excerpts/links, and the forward-projection placeholder strip.
- **Preserved surfaces (`fix-ui` boundary):**
  - Preserve `/pulse/<uuid:dossier_id>/sources`, `/admin/pulse/control`, `/general/`, `/pulse/?release=<id>#release-chart`, and anonymous read-only access on `/pulse` and `/pulse/<id>`.

### Regression Net (Unit 5)
- `tests/test_pulse_feed_ui_m2b.py`:
  1. Part A parity & speed test: `home_brand_time_counts` + live tail produces identical daily counts to live `Post` query, executes under `pushinweight_web_serving`, and falls back cleanly when `materialized_boundary` returns `None`.
  2. Real Playwright browser test on `/pulse?locale=en` and `/pulse?locale=zh-cn`:
     - Verifies 3-col grid renders, tracked brand logo appears to the right of the product name (`img.card-brand-logo` with naturalWidth > 0), embedded card chart mounts for chartable card while pending card fires zero `/general/chart/` 400s, legend chips sit below with `.source-logo-svg` datasource marks, secondary Arena stats are hidden on compact card, `pulseLiveCursor` plugin is active, and clicking into `/pulse/<id>` renders confirmed `product_aliases` + full `#ce-live-pulse` chart.
  3. Source-hygiene test ensuring zero agent/planning meta commentary in templates or static assets.

## Delivery Exceptions

None.

<!-- BEGIN OLLIJA DELIVERY GUIDE -->
## Ollija Delivery Guide

Generated by `ollija annotate-plan`; do not edit between the markers. Delivery policy lives in `AGENTS.md` under "Plans and delivery". Project facts (host, repository, branches, environments, URLs and blueprints) live in `.ollija/project.yaml`. Record owner exceptions under Delivery Exceptions below.

- Plan: `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/feat/pulse-feed-ui-and-chart-speed-20261210/docs/plans/2026-12-10-074145-feat-pulse-feed-ui-and-chart-speed-20261210-plan.md`
- Branch: `feat/pulse-feed-ui-and-chart-speed-20261210`
- Change: `feat-pulse-feed-ui-and-chart-speed-20261210-2026-12-10-074145`
- Active worktree: `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/feat/pulse-feed-ui-and-chart-speed-20261210`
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
    - From `/Users/fuchitalee/development/pushin-weight-v2`, require `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/feat/pulse-feed-ui-and-chart-speed-20261210` to remain registered, clean, unlocked, and at the verified candidate SHA. If any guard fails, retain it and report the reason.
    - Run `git -C /Users/fuchitalee/development/pushin-weight-v2 worktree remove /Users/fuchitalee/development/pushin-weight-v2/.worktrees/feat/pulse-feed-ui-and-chart-speed-20261210` without `--force`.
    - Preserve the local and remote feature branches. Continue final reporting from the authoritative repository root.

Occupied staging: if a staged route finds `staging` in use by an unrelated release while production is authorized, follow the occupied-staging default in `AGENTS.md`.
<!-- END OLLIJA DELIVERY GUIDE -->
