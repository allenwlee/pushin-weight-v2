---
title: Option A — Run Hourly Finance Trend Summary in Cron, Fix TN Bugs & Card Copy, Upgrade Headlines Worker
artifact_contract: ce-unified-plan/v1
artifact_readiness: implementation-ready
product_contract_source: ollija-annotate-plan
execution: code
ollija:
  change_id: fix-finance-tn-cron-and-stability-2026-12-08-042516
  branch: fix/finance-tn-cron-and-stability
  workflow: plan
  delivery_target: production
  delivery_selected_by_user: true
  delivery_route: direct
  delivery_route_selected_by_user: true
---

# Option A — Run Hourly Finance Trend Summary in Cron, Fix TN Bugs & Card Copy, Upgrade Headlines Worker

## Plain-English Summary

- **Goal and why it matters:** Make hourly Finance Trend Summary runs publish cleanly in production every hour across all four chart windows (`24h`, `7d`, `30d`, `365d`), fix the two verified TrendNarrative bugs that caused zero approved narratives (`_suspend_run` deadline deadlock and critic dropping unchanged secondary propositions), make unpublished-first-run card wording truthful, and upgrade `pushinweight-headlines` to 2 GB RAM (`standard`) so Chatter stops OOM-restarting every 1–5 minutes.
- **Scope:**
  - Execute hourly Finance Trend Summary end-to-end inside its own hourly Render cron (`pushinweight-finance-trend-summary`, `10 * * * *`) with zero Celery/Redis worker dependency, replacing `pip install -e '.[dev]'` with `./build.sh`.
  - Fix `_suspend_run` (`monitor/trend_narrative_tasks.py`) so hourly deadline expiry skips already-saved brands and preserves `mostly_missing` / `observed_count` / `no_content` outcomes instead of crashing with `ValueError`, plus isolate per-window errors in `reconcile_hourly_finance_summary` so one window cannot stall the other three.
  - Fix the Finance critic prompt and validator (`monitor/trend_narrative_generation.py`) so `focus_window` batches without `peak_windows` do not get the two-peak prompt, unchanged validated secondary propositions are not dropped by a critic `repair`, and exact validation error codes are logged instead of silently collapsed to `output_contract_invalid`.
  - Fix card copy (`monitor/trend_narrative_projection.py`) so an unpublished first run (`outcome is None`) displays pending/unpublished copy rather than `"The latest review attempt did not produce a publishable narrative."` across `en`, `zh-hans`, and `ja`.
  - Upgrade `pushinweight-headlines` from `starter` (512 MiB) to `standard` (2 GB) in `render.yaml` and live Render.
  - Schema impact: **0 tables added, 0 tables retired, 0 migrations.**
- **Approach:** Build a synchronous in-process runner (`run_hourly_finance_summary`) + `python manage.py run_finance_trend_summary` reusing all PostgreSQL call-deduplication, lease, budget, coverage, and 55-minute deadline guards; add red-first regression tests; verify on a branch-specific empty PostgreSQL database; merge to `main`, update Render services directly via API (no Blueprint sync clobbering manual env overrides), log the Render action in `docs/deploy/render-action-log.md`, and verify two consecutive live scheduled hourly publications.
- **Completion checks:** All TN, projection, hourly finance, and Render topology tests pass on PostgreSQL (`0` skipped/errored); `python manage.py check --deploy` and `render blueprints validate render.yaml` pass; production `pushinweight-web`, `pushinweight-headlines` (`standard`), and `pushinweight-finance-trend-summary` (`run_finance_trend_summary`) verified at exact `main` SHA; run `8260` self-heals cleanly; two consecutive scheduled hourly runs publish and render cleanly on homepage + brand dashboard.
- **Risks & preserved boundaries:** Preserve `pushinweight-harvest`, `pushinweight-enrichment`, `pushinweight-web` serving capacity, `pushinweight-db-shadow`, and suspended staging/orphan resources. Do not run a Render Blueprint sync that overwrites manual Dashboard overrides.

## Product Contract

### TOUCH / PRESERVE / ASK FIRST
- **TOUCH:**
  - `monitor/trend_narrative_tasks.py` — `run_hourly_finance_summary`, optional `enqueue` parameter on `execute_per_brand_stage` / `finalize_per_brand_run`, `_suspend_run` coverage-safe deadline finalization, per-window error isolation in `reconcile_hourly_finance_summary`.
  - `monitor/management/commands/run_finance_trend_summary.py` — new direct cron entry point (keeping `enqueue_finance_trend_summary.py` intact for backwards compatibility).
  - `monitor/trend_narrative_generation.py` — focus-window vs. two-peak critic prompt selection, restoring omitted unchanged validated propositions before `_validate_per_brand_narrative`, and warning log with exact `exc.code` on contract holds.
  - `monitor/trend_narrative_projection.py` — distinguish `outcome is None` (no scheduled summary published yet) from `outcome is not None` (reviewed hold) in `_terminal_copy` across `en`, `zh-hans`, and `ja`, preserving `state == "unavailable"` and existing headline prefixes.
  - `render.yaml`, `render-staging.yaml` — switch `pushinweight-finance-trend-summary` to `buildCommand: ./build.sh`, `startCommand: python manage.py run_finance_trend_summary`, DB + `DEEPINFRA_API_KEY` + provider controls (removing `CELERY_BROKER_URL`); upgrade `pushinweight-headlines` to `plan: standard`.
  - `tests/test_hourly_finance_trend_summary.py`, `tests/test_trend_narrative_generation.py`, `tests/test_trend_narrative_projection.py`, `tests/test_render_headline_topology.py` — regression-net tests covering every defect and contract.
  - `docs/deploy/render.md` (and `docs/deploy/render-action-log.md` if present on branch; otherwise log on `main` after deploy).
- **PRESERVE:**
  - `pushinweight-harvest` schedule/command (`X_MONITOR_HEADLINE_ENQUEUE_ENABLED=False`), `pushinweight-enrichment`, `pushinweight-web` serving path, `pushinweight-db-shadow`, and all suspended staging/orphan/graphics resources.
  - Existing coverage policy (nonzero gap disclosure, `<=50%` supported intervals/observed count, `>50%` blanket missing-data message, 365d opening-history check) and call deduplication / single-send fencing.
- **ASK FIRST:** Deleting any suspended orphan Render resources, changing `recover_due_product_releases`, or resuming graphics workers.

### Regression Net
1. **Deadline deadlock & per-window isolation (`tests/test_hourly_finance_trend_summary.py`):**
   - Preparing hourly run with mixed `mostly_missing`, `observed_count`, already-saved `unavailable`, and unsaved `narrative_eligible` dossiers hits `now >= interval + 55 min` -> `_suspend_run` succeeds without `ValueError`, preserves `mostly_missing`/`observed_count`, marks remaining eligible brands `unavailable`/`held` with `hourly_deadline`, transitions run to `TERMINAL`, finalizes, and promotes the queued next-hour slot.
   - Exception in window `1` inside `reconcile_hourly_finance_summary` does not prevent windows `7`, `30`, `365` from reconciling.
   - `run_hourly_finance_summary` + `run_finance_trend_summary` command run end-to-end without touching Celery/Redis, handle duplicate/delayed dispatch without duplicate provider sends, and publish visible runs.
2. **Critic dropped-proposition regression (`tests/test_trend_narrative_generation.py`):**
   - Exact reproduction of prod calls `78516`/`78518` (`n_peaks == 0`, `focus_window` + `category_comparison`, valid editor draft, critic returns `repair` with identical `secondary_*` text and `secondary_proposition_ids` while omitting the secondary proposition from `propositions`) -> restores unchanged validated proposition, passes `_validate_per_brand_narrative`, and approves/repairs cleanly.
   - Invalid cross-brand evidence or altered text with missing proposition STILL fails validation and holds with `output_contract_invalid`, while logging the exact underlying `HeadlineGenerationError.code`.
   - Focus-window batch without `peak_windows` does not receive `_PEAK_CRITIC_INSTRUCTION`.
3. **Public card wording regression (`tests/test_trend_narrative_projection.py`):**
   - Real view/projection call for unpublished window (`outcome is None`) vs. published held outcome (`outcome is not None`) across `en`, `zh-hans`, and `ja`: both keep `state == "unavailable"`, unpublished shows "No scheduled summary has been published for this window yet." (localized), and reviewed hold keeps "The latest review attempt did not produce a publishable narrative." (localized).
4. **Render topology contract (`tests/test_render_headline_topology.py`):**
   - `pushinweight-finance-trend-summary` uses `./build.sh`, `python manage.py run_finance_trend_summary`, `DATABASE_URL` (`pushinweight-db-shadow`), `DEEPINFRA_API_KEY`, no `CELERY_BROKER_URL`, no TwitterAPI keys.
   - `pushinweight-headlines` uses `plan: standard`.

## Delivery Exceptions

- **Direct to production (owner-selected `2026-12-08 13:24 JST`):** Owner explicitly selected `delivery_target: production` and `delivery_route: direct`. Shared staging remains suspended (rehearsals waived for this pass).
- **Render mutation method:** Apply `pushinweight-headlines` plan upgrade (`standard`) and `pushinweight-finance-trend-summary` build/start/env updates directly via Render REST API (rather than full Blueprint sync) to preserve manual Dashboard env overrides on unrelated services (`2026-10-27-184738-render-blueprint-sync-overwrites-release-holds.md`).

<!-- BEGIN OLLIJA DELIVERY GUIDE -->
## Ollija Delivery Guide

Generated by `ollija annotate-plan`; do not edit between the markers. Delivery policy lives in `AGENTS.md` under "Plans and delivery". Project facts (host, repository, branches, environments, URLs and blueprints) live in `.ollija/project.yaml`. Record owner exceptions under Delivery Exceptions below.

- Plan: `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/finance-tn-cron-and-stability/docs/plans/2026-12-08-042516-fix-finance-tn-cron-and-stability-plan.md`
- Branch: `fix/finance-tn-cron-and-stability`
- Change: `fix-finance-tn-cron-and-stability-2026-12-08-042516`
- Active worktree: `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/finance-tn-cron-and-stability`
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
    - From `/Users/fuchitalee/development/pushin-weight-v2`, require `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/finance-tn-cron-and-stability` to remain registered, clean, unlocked, and at the verified candidate SHA. If any guard fails, retain it and report the reason.
    - Run `git -C /Users/fuchitalee/development/pushin-weight-v2 worktree remove /Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/finance-tn-cron-and-stability` without `--force`.
    - Preserve the local and remote feature branches. Continue final reporting from the authoritative repository root.

Occupied staging: if a staged route finds `staging` in use by an unrelated release while production is authorized, follow the occupied-staging default in `AGENTS.md`.
<!-- END OLLIJA DELIVERY GUIDE -->
