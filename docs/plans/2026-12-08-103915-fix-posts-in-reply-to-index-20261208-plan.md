---
title: fix/posts-in-reply-to-index-20261208 plan
artifact_contract: ce-unified-plan/v1
artifact_readiness: implementation-ready
product_contract_source: ollija-annotate-plan
execution: code
ollija:
  change_id: fix-posts-in-reply-to-index-20261208-2026-12-08-103915
  branch: fix/posts-in-reply-to-index-20261208
  workflow: plan
  delivery_target: production
  delivery_selected_by_user: true
  delivery_route: staged
---

## Plain-English Summary

- **Goal & why it matters:** Stop 5-second statement timeouts in production `pushinweight-enrichment` during `product_release_recovery` (`drain_posts`). Right now, checking whether any reply posts depend on a parent post forces PostgreSQL to scan ~76k `targeted_extraction_states` rows and do ~37k random lookups into the 1.27M-row `posts` table because `posts.in_reply_to_id` has no index.
- **Scope:** Add one partial B-tree index (`idx_posts_in_reply_to_id`) on existing `posts(in_reply_to_id) WHERE in_reply_to_id IS NOT NULL` using `AddIndexConcurrently` (`atomic = False`), plus PostgreSQL `EXPLAIN`, multi-runner `run_migrations`, and `drain_posts` call-chain regression tests. Zero new tables, zero new columns, zero production code changes outside `core/models.py` and the new migration.
- **Completion checks:** Fresh DB migration + `makemigrations --check --dry-run` clean; PostgreSQL `EXPLAIN` selects `idx_posts_in_reply_to_id` for `dependent_query`; multi-runner `run_migrations` rehearsal succeeds with `pg_index.indisvalid = true` and `indisready = true`; end-to-end `drain_posts` call-chain test wakes a reply dependent without errors.
- **Risks & delivery:** Uses `CREATE INDEX CONCURRENTLY` so live harvest and enrichment writers on `posts` are never blocked. Delivery remains `on-request` until the owner explicitly asks to commit, push, stage, or deploy.

# Goal

Eliminate `OperationalError: canceling statement due to statement timeout` in `core/product_release_detection_queue.py::drain_posts` (line 246) by indexing `posts.in_reply_to_id` online without interrupting live production writers.

## Product Contract

- **Observed production defect (`2026-12-08 18:15 JST`, `pushinweight-enrichment`):** `drain_posts` runs `TargetedExtractionState.objects.filter(post__in_reply_to_id=post_id, role="model_release_extraction", prompt_version="model-release-extraction-v2", status="succeeded", updated_at__lte=requested).select_for_update(skip_locked=True).order_by("post_id")[:50]` under `SET LOCAL statement_timeout = '5s'`.
- **Production `EXPLAIN` before fix (`pushinweight-db-shadow`, 1,268,087 rows in `posts`, 476,967 non-null `in_reply_to_id`, max byte length 19; 153,740 rows in `targeted_extraction_states`, 71,866 succeeded `model_release_extraction`):** `Bitmap Index Scan on idx_target_extract_due` (75,882 rows) → `Nested Loop` → 37,077 primary-key `Index Scan` lookups on `posts` filtering `in_reply_to_id = <post_id>` (planner cost `83,493.67`).
- **Schema review (M19):**
  - Tables added: `0`. Tables retired: `0`. Columns added/modified: `0`. JSON columns: `0`.
  - Storage change: one partial B-tree index `idx_posts_in_reply_to_id` on `Post` (`db_table = "posts"`), `fields=["in_reply_to_id"]`, `condition=models.Q(in_reply_to_id__isnull=False)`. Skips 62.4% of rows (791,120 non-reply posts) and serves both `core/product_release_detection_queue.py:243` and `core/publisher_accounts.py:23`.
- **Concurrency & live-operation continuity guards (M8):**
  - Migration `core/migrations/0251_posts_in_reply_to_index.py` sets `atomic = False` and uses `django.contrib.postgres.operations.AddIndexConcurrently` so `CREATE INDEX CONCURRENTLY` never takes an exclusive write lock on `posts`.
  - Multi-service Render builds serialize via `scripts/render_migrate.py::run_migrations`, which polls `pg_try_advisory_lock(8675309)` without holding a blocking lock transaction during concurrent DDL.
  - Failure/retry procedure: if any deploy fails mid-DDL, inspect both `django_migrations` (`0251_posts_in_reply_to_index`) and `pg_index` (`indisvalid`, `indisready`) for `idx_posts_in_reply_to_id` before dropping any invalid index and retrying.
- **Definition of Done (M5 / M18):**
  - `python manage.py makemigrations --check --dry-run` reports zero drift between `core/models.py` and `core/migrations/0251_posts_in_reply_to_index.py`.
  - Disposable branch-specific PostgreSQL database applies `0250_merge_20261208_0840 -> 0251_posts_in_reply_to_index` cleanly, including a two-runner concurrent `scripts/render_migrate.py::run_migrations` test verifying `pg_index.indisvalid = true` and `indisready = true`.
  - Function/query test: PostgreSQL `EXPLAIN` for `drain_posts`'s `dependent_query` selects `idx_posts_in_reply_to_id`.
  - Call-chain test: `drain_posts(post_ids=[parent.pk], classified_only=True)` executes end-to-end against PostgreSQL and enqueues the stale reply dependent cleanly.
  - Post-deploy production verification (when authorized): `pg_indexes` + `pg_index` confirm `idx_posts_in_reply_to_id` is valid/ready, `EXPLAIN` on `pushinweight-db-shadow` uses `idx_posts_in_reply_to_id`, and `pushinweight-enrichment` logs show zero `dependent_query` statement timeouts.

## Delivery Exceptions

- **2026-12-08 19:59 JST:** Owner authorized `deploy to production`. Because `origin/staging` (`fa85d9d3`) is occupied by an unrelated branch, staging uses exact-commit deploy (`staging_transport: commit`) after temporarily resuming `pushinweight-staging-db`, `pushinweight-staging-synthesis`, and `pushinweight-staging-web`, and re-suspends all three once production verification finishes.

<!-- BEGIN OLLIJA DELIVERY GUIDE -->
## Ollija Delivery Guide

Generated by `ollija annotate-plan`; do not edit between the markers. Delivery policy lives in `AGENTS.md` under "Plans and delivery". Project facts (host, repository, branches, environments, URLs and blueprints) live in `.ollija/project.yaml`. Record owner exceptions under Delivery Exceptions below.

- Plan: `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/posts-in-reply-to-index-20261208/docs/plans/2026-12-08-103915-fix-posts-in-reply-to-index-20261208-plan.md`
- Branch: `fix/posts-in-reply-to-index-20261208`
- Change: `fix-posts-in-reply-to-index-20261208-2026-12-08-103915`
- Active worktree: `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/posts-in-reply-to-index-20261208`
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
    - From `/Users/fuchitalee/development/pushin-weight-v2`, require `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/posts-in-reply-to-index-20261208` to remain registered, clean, unlocked, and at the verified candidate SHA. If any guard fails, retain it and report the reason.
    - Run `git -C /Users/fuchitalee/development/pushin-weight-v2 worktree remove /Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/posts-in-reply-to-index-20261208` without `--force`.
    - Preserve the local and remote feature branches. Continue final reporting from the authoritative repository root.

Occupied staging: if a staged route finds `staging` in use by an unrelated release while production is authorized, follow the occupied-staging default in `AGENTS.md`.
<!-- END OLLIJA DELIVERY GUIDE -->
