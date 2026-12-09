---
title: fix/hf-release-metric-handoff-20261209 plan
artifact_contract: ce-unified-plan/v1
artifact_readiness: requirements-only
product_contract_source: ollija-annotate-plan
execution: code
ollija:
  change_id: fix-hf-release-metric-handoff-20261209-2026-12-09-015308
  branch: fix/hf-release-metric-handoff-20261209
  workflow: plan
  delivery_target: production
  delivery_selected_by_user: true
  delivery_route: staged
---

# Goal

Finish the Hugging Face `release_acquisition` → `metric_values` handoff so captured open-weight model observations under active reviewed publisher contracts automatically project into `metric_values` without manual intervention or extra HF API calls, and un-break daily `model_inventory` projection for publishers whose verified accounts gained additive official `BrandAccount` links.

## Plain-English Summary

- **Goal & why it matters:** Even after enabling 21 Hugging Face `source-statistics-v1` metric authorities in production, only 1 release-acquisition capture (`inclusionAI/Ling-3.2-flash`, manually drained) produced `metric_values`. Live inspection uncovered three concrete defects blocking the automated handoff: (1) adding an official `BrandAccount` link for the same confirmed company broke `_ownership_pin` on `qwen`, `nvidia`, `stepfun-ai`, and `inclusionai` (which also broke their daily `model_inventory` projections); (2) `_hf_release_product_allows_measurement` rejected 94 catalog-imported public HF models whose `Product.product_type` is still `NULL`; and (3) queued `numeric_projection` scopes on `release_acquisition` jobs were never drained automatically because `recover_due_product_releases` only queued them and `drain_due_hf_acquisitions(limit=3)` had no priority slot for `projection_pending` jobs.
- **Scope:** Zero schema changes / zero migrations. Surgical fixes in `core/source_metric_projection.py`, `core/product_release_acquisition.py`, and `monitor/tasks.py`, plus a new PostgreSQL regression test suite `tests/test_hf_release_metric_handoff.py`.
- **Completion checks:** New regression tests pass on PostgreSQL, full `test_source_metric_projection.py`, `test_pulse_identity_control.py`, `test_product_release_routing.py`, and `test_classified_product_releases.py` pass with zero regressions, `makemigrations --check --dry-run` reports no changes, and `ollija annotate-plan --check` is clean.
- **Risks & guardrails:** Ownership drift protection stays strict — any change to `companies`, confirmation revocation, brand removal, or foreign-company brand link is still rejected with `publisher ownership pin changed`. Explicit non-models (`agent`, `software`, `other`) and `private`/`disabled` products remain blocked from measurement.

## Product Contract

- **Ownership pin compatibility (`core/source_metric_projection.py`):** `_ownership_pin_compatible(pin, account)` allows additive official `BrandAccount` rows only when `pin["companies"] == current["companies"]`, at least one pinned company has `confirmed=True`, no pinned brand was removed, and every newly added brand is linked via `BrandCompany` to the pinned confirmed company set (allowing duplicate normalized company aliases such as `inclusion_ai`/`inclusionai`). All other mutations still fail with `ValueError("publisher ownership pin changed")`.
- **Untyped public catalog HF model admission (`core/source_metric_projection.py`):** `_hf_release_product_allows_measurement` allows HF model observations whose matching `Product` has `product_type=None, private=False, disabled=False`, while continuing to block any explicit non-model `product_type` or `private=True` / `disabled=True` product.
- **Native-partition follow-up wakeup & automatic zero-HTTP projection drain (`core/source_metric_projection.py`, `core/product_release_acquisition.py`, `monitor/tasks.py`):**
  - `wake_release_projection_followups` wakes pending `awaiting_reviewed_contract` HF follow-ups matching account namespaces on `native_resources=True` contracts in addition to dedicated repository mappings.
  - `drain_pending_release_projections(limit=10)` runs inside `recover_due_product_releases` immediately after `recover_release_projection_followups(limit=25)` with zero provider HTTP calls, honoring `_has_eligible_claim` and lock contention.
  - `drain_due_hf_acquisitions` reserves a fair turn for `projection_pending=True` jobs and short-circuits already-captured jobs (`last_success_id` set, `integration_pending=False`) to `projection_only`.
- **Verification:**
  - `pytest tests/test_hf_release_metric_handoff.py tests/test_source_metric_projection.py tests/test_pulse_identity_control.py tests/test_product_release_routing.py tests/test_classified_product_releases.py` against a branch-specific PostgreSQL test database.
  - `python manage.py makemigrations --check --dry-run`.
  - `ollija annotate-plan <plan-path> --check`.

## Delivery Exceptions

- **Owner production authorization (`2026-12-09 11:31 JST`):** Owner explicitly authorized `"deploy to prod"` for this branch (`fix/hf-release-metric-handoff-20261209`, zero migrations).
- **Occupied staging branch (`2e0dbb09`):** `origin/staging` is occupied by an unrelated commit (`2e0dbb09ba06363a221a5959e5cf4cc56cba4cbe`). Per `AGENTS.md` occupied-staging default, `origin/staging` will not be moved or force-pushed; staging verification runs via exact-commit Render deploy (`--commit <CANDIDATE_SHA>`) on `pushinweight-staging-web` with `pushinweight-staging-db` resumed, and both staging resources will be re-suspended after production verification.

<!-- BEGIN OLLIJA DELIVERY GUIDE -->
## Ollija Delivery Guide

Generated by `ollija annotate-plan`; do not edit between the markers. Delivery policy lives in `AGENTS.md` under "Plans and delivery". Project facts (host, repository, branches, environments, URLs and blueprints) live in `.ollija/project.yaml`. Record owner exceptions under Delivery Exceptions below.

- Plan: `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/hf-release-metric-handoff-20261209/docs/plans/2026-12-09-015308-fix-hf-release-metric-handoff-20261209-plan.md`
- Branch: `fix/hf-release-metric-handoff-20261209`
- Change: `fix-hf-release-metric-handoff-20261209-2026-12-09-015308`
- Active worktree: `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/hf-release-metric-handoff-20261209`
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
    - From `/Users/fuchitalee/development/pushin-weight-v2`, require `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/hf-release-metric-handoff-20261209` to remain registered, clean, unlocked, and at the verified candidate SHA. If any guard fails, retain it and report the reason.
    - Run `git -C /Users/fuchitalee/development/pushin-weight-v2 worktree remove /Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/hf-release-metric-handoff-20261209` without `--force`.
    - Preserve the local and remote feature branches. Continue final reporting from the authoritative repository root.

Occupied staging: if a staged route finds `staging` in use by an unrelated release while production is authorized, follow the occupied-staging default in `AGENTS.md`.
<!-- END OLLIJA DELIVERY GUIDE -->
