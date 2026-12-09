---
title: fix/pulse-false-positives-20261209 plan
artifact_contract: ce-unified-plan/v1
artifact_readiness: requirements-only
product_contract_source: ollija-annotate-plan
execution: code
ollija:
  change_id: fix-pulse-false-positives-20261209-2026-12-09-030209
  branch: fix/pulse-false-positives-20261209
  workflow: plan
  delivery_target: production
  delivery_selected_by_user: true
  staging_transport: commit
  delivery_route_selected_by_user: true
---

# Goal

Implement Allen's 3-outcome Pulse intake & evidence-attachment policy without schema changes:
1. Block pure non-product junk (stock alerts, crypto recaps, fringe non-AI preprints, spam coupon roundups, clickbait NSFW listicles, explicit non-checkpoint clarifications) from entering `/pulse`.
2. Make `SmartMatcher` exhaustive and conclusive — searching existing `products` and active `EventDossier`s **before** creating a new `EventDossier` for non-release/secondary posts, fixing same-company brand equivalence, canonical-over-mirror conflict resolution, missing `pulse-event-member-v1:` markers after SmartMatcher/corroborated resolution, and `novelty="unresolved"` reconciliation — so real post-launch evidence attaches to the existing `EventDossier` (updating evidence for future predictions with zero duplicate `/pulse` cards).
3. When exhaustive `SmartMatcher` search conclusively finds no existing `Product` or `EventDossier` for a real model/product mention (e.g., an esoteric release spotted a day late), intentionally create a new `EventDossier` and surface it on `/pulse` with a clear pending-details note (`en`, `zh_Hans`, `ja`).

## Plain-English Summary

- **Goal and why it matters:** `EventDossier` (`ed`) is the evidence container that will drive future predictions, updated on every new piece of evidence. Earlier production "false positives" actually came from two completely different causes: (a) true junk posts (stock recaps, coupon spam, clickbait NSFW listicles), and (b) real post-launch posts about **already-tracked products** (`Kimi K3.1 Pro`, `MiniMax M4`, `Ling-3.2-flash`, `Qwen4-35B-A3B`, `ERNIE 5.5 Flash Preview`, `Muse Ember 1.1`) failing to resolve/merge into their existing `EventDossier` due to four bugs in `SmartMatcher` and `reconcile_product_release_events`. Meanwhile, a day-late non-release mention of an **esoteric / uncataloged** model *should* intentionally open a new `EventDossier` and appear on `/pulse` with a clear note that official release date and launch details are pending.
- **Scope:**
  - **Layer 1 (`core/targeted_extraction.py`):** Frame Pulse release extraction inputs as `"candidate post"`; instruct the extractor to return `{"records": []}` **only** for pure junk (A-share/stock alerts, crypto recaps, fringe non-AI preprints, generic coupon-spam roundups, clickbait NSFW listicles, explicit non-checkpoint clarifications), while explicitly **keeping** real secondary/post-launch mentions (safety evals, delayed weights, spec recaps, third-party hosting/free access, compatibility mentions, usage benchmarks, esoteric mentions) with `novelty = "unresolved"` (or `"availability_update"` for access updates) instead of falsely labeling them `new_release`. Keep `prompt_version = "model-release-extraction-v2"`.
  - **Layer 2 (`core/product_release_reviews.py` & `core/product_identity.py`):** Narrow `non_release_intake_reason` strictly to true junk (plus legacy unlinked casual `"I used..."` `availability_update` replies when `product is None`), never dropping real safety evals, delayed weights, spec recaps, single-model free-access notes, compatibility mentions, or esoteric model mentions.
  - **Exhaustive `SmartMatcher` & Dossier Attachment (`core/smart_matcher.py`, `core/product_release_dossiers.py`, `core/product_identity.py`):**
    - Add `find_existing_release_dossier` in `core/smart_matcher.py` and invoke it in `persist_classified_release_findings` **before** calling `create_dossier(...)` for non-release (`novelty == "unresolved"`) findings so existing-product evidence attaches directly to the canonical `EventDossier` without spawning a transient duplicate dossier.
    - Upgrade `SmartMatcher.identify_product` to resolve same-company brand equivalence via `brands_companies` (`ernie` ↔ `baidu`, `qwen` ↔ `alibaba`, `claude` ↔ `anthropic`, `llama` ↔ `muse`), prefer canonical official/branded `Product` rows over unbranded third-party community mirrors (`litert-community/...`) and same-company duplicate rows without `repo_id`, and allow unambiguous exact catalog matches backed by an existing active `EventDossier` (including products with `brand_id = NULL` like `Kimi K3.1 Pro`) while preserving `test_smart_matcher.py`'s bare un-dossied `Crashtral` contract.
    - Fix `core/product_identity.py`: write `pulse-event-member-v1:{finding_key}:{hash}` after `SmartMatcher` (`resolve_product_link`) and `_resolve_corroborated_or_repo_product` resolutions (eliminating the live bug behind `54/58` unmerged `Muse Ember 1.1` and `3/4` unmerged `MiniMax M4` dossiers), and allow `novelty == "unresolved"` findings with a resolved `Product` to reconcile/merge into the canonical `EventDossier`.
  - **`/pulse` Pending-Details Note (`monitor/pulse_views.py`, `monitor/templates/monitor/pulse.html`, `locale/*/LC_MESSAGES/django.po/.mo`):**
    - TOUCH: `_card()` in `monitor/pulse_views.py`, one `<p class="muted" data-pulse-pending-note>` line in `monitor/templates/monitor/pulse.html`, and the matching `en`/`zh_Hans`/`ja` gettext entries.
    - PRESERVE: all existing `/pulse` layout, controls, homepage/General routes, and `bridgewright` surfaces untouched.
  - **Zero schema changes / zero migrations** (`0` tables added, `0` tables retired, `0` JSON columns added).
- **Completion checks:**
  - PostgreSQL test suite (`test_pulse_false_positive_guardrails.py`, `test_smart_matcher.py`, `test_shared_product_resolution.py`, `test_goal5c_fresh_intake_repairs.py`, `test_intake_review_writer.py`, `test_targeted_extraction.py`, `test_pulse_readers.py`, `test_pulse_views.py`, `test_classified_product_releases.py`) passes with `0` failures, `0` skips, `0` errors.
  - `manage.py makemigrations --check --dry-run` → `No changes detected`.
  - **Dataset Test 1 ($0):** Replay all `109` genuine Goal 5C cases + `20` labeled prior FP posts + today's unseen `03:00–13:45 JST` live production cards against a local PostgreSQL catalog snapshot to verify junk blocking, exhaustive SmartMatcher attachment (zero duplicate `/pulse` cards for existing products), esoteric pending-ED creation, and `0/109` genuine recall loss.
  - **Dataset Test 2 (real LLM A/B replay):** Compare old vs revised Layer-1 prompt through the real `model_release_extraction` LLM on ~40 real posts (genuine launches + real post-launch/esoteric evidence + pure junk).

## Product Contract

- **Files in scope:**
  - `core/targeted_extraction.py`
  - `core/product_release_reviews.py`
  - `core/smart_matcher.py`
  - `core/product_release_dossiers.py`
  - `core/product_identity.py`
  - `monitor/pulse_views.py`, `monitor/templates/monitor/pulse.html`, `locale/en/LC_MESSAGES/django.po`, `locale/zh_Hans/LC_MESSAGES/django.po`, `locale/ja/LC_MESSAGES/django.po` (and compiled `.mo` files)
  - `tests/test_pulse_false_positive_guardrails.py`
- **Verification commands:**
  - `PYTHONPATH=. DATABASE_URL="postgresql://fuchitalee@127.0.0.1:55436/pw_test_pulse_fp_20261209" .venv/bin/python manage.py makemigrations --check --dry-run`
  - `PYTHONPATH=. DATABASE_URL="postgresql://fuchitalee@127.0.0.1:55436/pw_test_pulse_fp_20261209" .venv/bin/pytest --basetemp="$HOME/.cache/pytest-pulse-fp" tests/test_pulse_false_positive_guardrails.py tests/test_smart_matcher.py tests/test_shared_product_resolution.py tests/test_goal5c_fresh_intake_repairs.py tests/test_intake_review_writer.py tests/test_targeted_extraction.py tests/test_pulse_readers.py tests/test_pulse_views.py tests/test_classified_product_releases.py`
  - Dataset Test 1 + Dataset Test 2 scripts (zero prod writes, read-only prod snapshots only)
  - `ollija annotate-plan <plan-path> --check`

## Delivery Exceptions

None.

<!-- BEGIN OLLIJA DELIVERY GUIDE -->
## Ollija Delivery Guide

Generated by `ollija annotate-plan`; do not edit between the markers. Delivery policy lives in `AGENTS.md` under "Plans and delivery". Project facts (host, repository, branches, environments, URLs and blueprints) live in `.ollija/project.yaml`. Record owner exceptions under Delivery Exceptions below.

- Plan: `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/pulse-false-positives-20261209/docs/plans/2026-12-09-030209-fix-pulse-false-positives-20261209-plan.md`
- Branch: `fix/pulse-false-positives-20261209`
- Change: `fix-pulse-false-positives-20261209-2026-12-09-030209`
- Active worktree: `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/pulse-false-positives-20261209`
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
    - From `/Users/fuchitalee/development/pushin-weight-v2`, require `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/pulse-false-positives-20261209` to remain registered, clean, unlocked, and at the verified candidate SHA. If any guard fails, retain it and report the reason.
    - Run `git -C /Users/fuchitalee/development/pushin-weight-v2 worktree remove /Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/pulse-false-positives-20261209` without `--force`.
    - Preserve the local and remote feature branches. Continue final reporting from the authoritative repository root.

Occupied staging: if a staged route finds `staging` in use by an unrelated release while production is authorized, follow the occupied-staging default in `AGENTS.md`.
<!-- END OLLIJA DELIVERY GUIDE -->
