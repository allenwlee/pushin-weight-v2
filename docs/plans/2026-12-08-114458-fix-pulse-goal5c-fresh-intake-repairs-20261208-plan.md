---
title: fix/pulse-goal5c-fresh-intake-repairs-20261208 plan
artifact_contract: ce-unified-plan/v1
artifact_readiness: implementation-ready
product_contract_source: ollija-annotate-plan
execution: code
ollija:
  change_id: fix-pulse-goal5c-fresh-intake-repairs-20261208-2026-12-08-114458
  branch: fix/pulse-goal5c-fresh-intake-repairs-20261208
  workflow: plan
  delivery_target: production
  delivery_selected_by_user: true
  delivery_route: staged
---

## Plain-English Summary

- **Goal & why it matters:** Fix all five production defects exposed by the Goal 5C fresh-intake scorecard (`47.17%` verified applicable fields, `44.33%` mean connections, `14` false-positive cards, `+12` duplicate cards, `0/13` effective dates, `0/1` timely HF charts on `2026-12-08 19:00–20:00 JST` live production traffic).
- **Scope:** Zero schema changes (0 new tables, 0 new columns, 0 migrations). Pure shared-code repairs across five focused units:
  1. **Fix 1 (Malformed names & false-positive cards):** Stop `qualified_product_name` / `record_intake_conclusion` from falling back to full-sentence `anchor.assertion_text`; block nameless, sentence-polluted, numbered-listicle (`1. ... 2. ... 3. ...`), and casual usage-reply findings from publishing provisional `/pulse` cards; stop third-party hosting platforms (`live on X`, `上线 X`) from being misattributed as `brand_id` / `release_issuer_company_id`.
  2. **Fix 2 (Multi-report continuity merging):** Add exact-name dossier reconciliation in `reconcile_product_release_events` when `product_id` is None or one dossier is unlinked, and allow unambiguous exact-name `Product` lookup in `core/smart_matcher.py::identify_product` so repeated reports for the same release converge onto one canonical dossier instead of spawning duplicate cards.
  3. **Fix 3 (New-release Product, Brand, Issuer & edge resolution):** Extend `_source_brand_id` and issuer resolution to recognize explicit `Company` / `Brand` / HF-owner attributions (while excluding host platforms), create/link canonical `Product` rows for corroborated or repo-backed or brand-attributed concrete offerings, backfill `anchor.reported_product_id` (row 11), and restrict `MeasurementSubject` creation to `MODEL_CATEGORIES` (eliminating hardware/software invented-subject flags).
  4. **Fix 4 (Effective date preservation on selected claims):** Extract unambiguous source-stated dates (`YYYY年M月D日`, `M月D日`, `Dec 8`, ISO dates, and anchor-relative day markers `本日`/`今天`/`昨天`/`Depuis hier`/`yesterday` anchored to `post.created_at`) onto the selected finding claim when the LLM leaves `effective_precision = 'unknown'`.
  5. **Fix 5 (Open-weight re-checks & HF metric visibility):** Broaden `expected_open_weights` + `search_term` so corroborated/concrete open-weight announcements schedule their single delayed HF re-check job (`release-hf-search:`) reliably, and document the live production config gate discovered on `Ling-3.2-flash` (all 28 production HF metric `CollectionJob` rows currently have `authority_enabled = false`, blocking `metric_values` projection until owner-authorized).
- **Completion checks:** All existing Goal 5B.1 regression suites remain 100% green (`test_classified_product_releases.py`, `test_pulse_readers.py`, `test_intake_review_writer.py`, `test_smart_matcher.py`, `test_binding_review.py`, `tests/ollija`), plus new end-to-end PostgreSQL call-chain tests in `tests/test_goal5c_fresh_intake_repairs.py` exercising all 5 real production failure shapes.
- **Risks & delivery:** Zero database migrations; no live production mutation or `authority_enabled` flip without explicit owner authorization (`delivery_target: on-request`).

# Goal

Close all five production defects identified in the Goal 5C fresh-intake audit ([README.md](/Users/fuchitalee/development/pushin-weight-v2/docs/analysis/2026-12-08-203500-pulse-goal5c-fresh-intake/README.md)) without regressing any verified Goal 5B / 5B.1 behavior.

## Product Contract

- **Schema review (M19):** Tables added: `0`. Tables retired: `0`. Columns added/modified: `0`. JSON columns added: `0`. All five repairs reuse existing `event_dossiers`, `event_dossier_claims`, `event_dossier_reviews`, `product_release_details`, `products`, `posts_brands_products`, `measurement_subjects`, and `collection_jobs` tables.
- **Unit 1 — Malformed names, false-positive cards, and host-vs-issuer guard:**
  - `core/product_release_reviews.py::qualified_product_name`: never fall back to `anchor.assertion_text` (which carries the full change sentence since Candidate 30); return `""` when neither `finding["observed_name"]` nor `product.display_name` is present.
  - `core/product_release_reviews.py::record_intake_conclusion`: skip provisional review creation when the resolved offering name is empty or sentence-like (e.g., > 60 chars, multiline, sentence punctuation `。`/`！`/`\n`/`→`, or clause markers) without a resolved `Product`, or when the post is an obvious non-release listicle/roundup (≥ 3 numbered items like `1. ... 2. ... 3. ...` with `availability_update` and no resolved Product) or casual usage reply (`@handle ... I used ...`).
  - `core/product_release_dossiers.py::_source_brand_id`: exclude third-party hosting mentions (`上线 <brand>`, `live on <brand>`, `now on <brand>`, `available on <brand>`, `on <brand>`) so hosting platforms like `Renoise` or `VivaReel` are never misattributed as a model's issuing brand.
- **Unit 2 — Multi-report continuity merging:**
  - `core/smart_matcher.py::identify_product`: when `finding["observed_name"]` is a concrete non-bare name and `brand_id` is absent, resolve an unambiguous single-candidate exact-name `Product` match (compatible category) from stored `Product` records so secondary reports without `brand_id` attach to the existing `Product` instead of staying orphaned.
  - `core/product_identity.py::reconcile_product_release_events`: when `product_id` is None (or when matching unlinked provisional dossiers), reconcile active unmerged dossiers within a bounded 14-day window that share the exact same normalized non-bare `observed_name`, compatible category, and no conflicting brand/issuer/binding-review.
- **Unit 3 — New-release Product, Brand, Issuer & edge resolution:**
  - `core/product_release_dossiers.py::_source_brand_id`: match explicit `Company` display names/aliases (e.g. `NVIDIA`/`英伟达`, `Meta`, `Microsoft`, `Alibaba`/`阿里`, `Ant`/`蚂蚁百灵`/`inclusionAI`, `Cohere`, `Huawei`, `MiniMax`) when corroborated as the release actor (not host/comparison) in the finding assertion/excerpt or explicit HF repo owner (`candidate_repo_id` / expanded HF URL).
  - `core/product_identity.py::resolve_saved_release_finding`: when a concrete `looks_like_product_name` offering has a corroborated name across ≥ 2 independent posts OR a unique primary repository URL OR a verified brand/issuer owner, link or create its canonical `Product`, backfill `anchor.reported_product_id` when unset, and create `MeasurementSubject` **only** for `MODEL_CATEGORIES` (fixing hardware/software invented-subject flags).
- **Unit 4 — Effective date preservation on selected finding claims:**
  - `core/product_release_dossiers.py`: when `first["effective_precision"] == "unknown"`, first check sibling assertions in `finding["assertions"]`, then run a conservative deterministic date extractor on `first["assertion_text"]` / `first["source_excerpt"]` (ISO `YYYY-MM-DD`, CJK `YYYY年M月D日`/`M月D日`, English `Mon D[, YYYY]`, and anchor-relative day words `本日`/`今天`/`昨天`/`Depuis hier`/`yesterday` anchored to `post.created_at`, rejecting ambiguous multi-date or future-scheduled strings) to populate `effective_precision = "day"` and `effective_date`.
- **Unit 5 — Open-weight re-check scheduling & HF metric authority diagnosis:**
  - `core/smart_matcher.py`: recognize multilingual open-weight/open-model markers (`open models`, `オープンモデル`, `重み...公開`, `开源`, `权重`, `Apache 2.0`, `MIT`) and allow concrete non-bare corroborated or brand-owned names to schedule the single bounded delayed HF re-check job (`release-hf-search:`).
  - Document the live production finding that all 28 HF metric `CollectionJob` rows have `authority_enabled = false`, preventing `metric_values` projection for `inclusionAI/Ling-3.2-flash` (`collection_observations.id = 4453252`, `downloads: 3, likes: 41`) until owner-authorized.
- **Definition of Done (M5 / M18):**
  - New call-chain + unit suite `tests/test_goal5c_fresh_intake_repairs.py` exercises all 5 real Goal 5C production scenarios end-to-end against PostgreSQL and passes 100%.
  - Full Goal 5B.1 regression net passes with 0 regressions: `tests/test_classified_product_releases.py`, `tests/test_pulse_readers.py`, `tests/test_intake_review_writer.py`, `tests/test_smart_matcher.py`, `tests/test_binding_review.py`, `tests/ollija`.
  - `python manage.py makemigrations --check --dry-run` confirms zero schema drift.

## Delivery Exceptions

- **2026-12-08 22:31 JST:** Owner authorized `1 yes. 2 enable true` (deploy the 5 Goal 5C repairs to production and enable `authority_enabled = true` on ready HF metric jobs in production). Because `origin/staging` (`307ffa88`) is occupied by an unrelated release, staging uses exact-commit deploy after temporarily resuming `pushinweight-staging-db` and `pushinweight-staging-web` (zero migrations), then re-suspending both after production verification.

<!-- BEGIN OLLIJA DELIVERY GUIDE -->
## Ollija Delivery Guide

Generated by `ollija annotate-plan`; do not edit between the markers. Delivery policy lives in `AGENTS.md` under "Plans and delivery". Project facts (host, repository, branches, environments, URLs and blueprints) live in `.ollija/project.yaml`. Record owner exceptions under Delivery Exceptions below.

- Plan: `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/pulse-goal5c-fresh-intake-repairs-20261208/docs/plans/2026-12-08-114458-fix-pulse-goal5c-fresh-intake-repairs-20261208-plan.md`
- Branch: `fix/pulse-goal5c-fresh-intake-repairs-20261208`
- Change: `fix-pulse-goal5c-fresh-intake-repairs-20261208-2026-12-08-114458`
- Active worktree: `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/pulse-goal5c-fresh-intake-repairs-20261208`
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
    - From `/Users/fuchitalee/development/pushin-weight-v2`, require `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/pulse-goal5c-fresh-intake-repairs-20261208` to remain registered, clean, unlocked, and at the verified candidate SHA. If any guard fails, retain it and report the reason.
    - Run `git -C /Users/fuchitalee/development/pushin-weight-v2 worktree remove /Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/pulse-goal5c-fresh-intake-repairs-20261208` without `--force`.
    - Preserve the local and remote feature branches. Continue final reporting from the authoritative repository root.

Occupied staging: if a staged route finds `staging` in use by an unrelated release while production is authorized, follow the occupied-staging default in `AGENTS.md`.
<!-- END OLLIJA DELIVERY GUIDE -->
