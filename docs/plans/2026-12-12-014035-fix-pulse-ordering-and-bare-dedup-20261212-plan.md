---
title: Pulse unified ordering, repointed shadow-brand compatibility, and bare-name dedup
artifact_contract: ce-unified-plan/v1
artifact_readiness: implementation-ready
product_contract_source: ollija-annotate-plan
execution: code
ollija:
  change_id: fix-pulse-ordering-and-bare-dedup-20261212-2026-12-12-014035
  branch: fix/pulse-ordering-and-bare-dedup-20261212
  workflow: plan
  delivery_target: production
  delivery_selected_by_user: true
---

# Goal

## Plain-English Summary

- **Goal & why it matters:** Make `/pulse` immediately show live hourly AI launches and updates (like Claude Duet, Sharitori, ACE Music v1 Flash, Claude Managed Agents, Grok Build, GPT-6.3 Astra) at the top of Page 1 instead of burying them on Page 80+ behind ~2,000 older dated dossiers from 2025–Dec 10; make repointed shadow-brand products (like `Qwen-SVG` repointed from `alibaba` → `qwen`) render their live brand chart and logo without breaking historical claim immutability; and close the remaining dossier deduplication leaks (`MFlashKV`, `Qwen Code`, `Muse`, `M4`, `Qwen`).
- **Scope:** Zero database migrations. Code changes strictly in `core/pulse_readers.py`, `core/release_chart_handoff.py`, `core/publisher_accounts.py`, `core/smart_matcher.py`, `monitor/management/commands/repoint_pulse_quality.py`, and targeted regression tests. Plus production execution of `repoint_pulse_quality` (already verified and applied cleanly for 77 shadow-brand products + 3,180 AA/OpenCode observations, excluding the dirty `meituan -> mimo` row).
- **Approach:**
  1. Promote qualified product-identified launches (P2 `pulse-event-identity-v1` + confirmed reviewed products, excluding intake-rejected `scam`/`non_release`/`superseded` dossiers) into Tier 1 alongside dated launches, ordered by a single unified recency clock `COALESCE(chosen.day::timestamp AT TIME ZONE 'UTC', LEAST(i.first_seen_at, i.created_at)) DESC, id DESC`, while keeping unlinked/pending/rejected dossiers in Tier 0. Use an exact upper-bound `upper_clock` batching query so `/pulse` Page 1 executes in ~1s uncached (well under the 8s Redis cache threshold).
  2. Recognize repointed parent-company / Chinese shadow brands (`alibaba`/`阿里`/`阿里巴巴` → `qwen`, `tencent`/`腾讯` → `hunyuan`, `baidu`/`百度` → `ernie`, `bytedance`/`字节跳动` → `doubao`) in both `core/release_chart_handoff.py` and `core/pulse_readers.py` without mutating immutable `event_dossier_claims`.
  3. Guard `resolve_company_brand_alias()` against multi-company `BrandCompany` rows (`mimo <-> meituan`) and optimize `repoint_pulse_quality` with `Exists(...)` so it never scans `posts_brands`.
  4. Fix `core/smart_matcher.py:find_existing_release_dossier()` so `category="other"` / catalog-matched names (`MFlashKV`, `Qwen Code`) are not prematurely rejected by `looks_like_product_name()`, candidate queries are ordered newest-first (`-first_seen_at, -created_at, -pk`), and bare brand/token waves (`Muse`, `M4`, `Qwen`) collapse onto one active compatible dossier within a 72h rolling window.
- **Completion checks:** Django check + zero-migration check, full PG18 test sweep (`test_pulse_readers.py`, `test_pulse_timeline_batching_equivalence.py`, `test_pulse_quality_rollout1.py`, `test_pulse_release_chart.py`, `test_release_chart_handoff.py`, `test_smart_matcher.py`, `test_pulse_finding_persistence.py`, `test_public_surface_registry.py`), adversarial code review, exact-commit staging verification (followed by immediate staging re-suspension), production deploy, live verification of `/pulse`, `/pulse/ff069402-51e3-4989-bbd1-65422d371446`, `/general/chart/?release=ff069402-51e3-4989-bbd1-65422d371446`, and 17/17 GREEN live `/Users/fuchitalee/.local/bin/pushinweight-public-canary`.
- **Key risks:** Pagination cursor stability (cursor `dated` flag must encode Tier 1 `featured`, not `day is not None`), `/pulse` uncached query latency staying <2s so `pushinweight-home-counts` Redis caching succeeds, and preserving strict conflict rejection between distinct product brands (e.g. `gemma` vs `gemini`).

## Product Contract

1. `/pulse` Page 1 shows the latest qualified product launches and updates in unified chronological order (e.g., today's Dec 12 hourly launches appear immediately at the top ahead of Dec 11 / Dec 10 / 2025 dated entries), without dropping pending/unlinked dossiers from the feed or faking `timeline_date` on undated rows.
2. `_timeline_page` (upper-bound batched) matches `_timeline_page_full_scan` 100% row-for-row across all pages and `feed_kind` (`all`, `new`, `update`), with every SQL statement starting with `SELECT` and Page 1 uncached latency < 2s.
3. Repointed shadow-brand products (including `Qwen-SVG` / `ff069402-51e3-4989-bbd1-65422d371446`) resolve their live `/general/chart/` brand discussion curve and logo cleanly even though their immutable historical `EventDossierClaim.reported_brand_id` retains the shadow brand (`alibaba`).
4. `resolve_company_brand_alias()` never resolves through ambiguous multi-company `BrandCompany` rows (`meituan` does not map to `mimo`), and `repoint_pulse_quality` uses `Exists` instead of scanning `posts_brands`.
5. `find_existing_release_dossier()` deduplicates `category="other"` catalog matches (`MFlashKV`, `Qwen Code`), orders candidate lookups newest-first so >25 historical dossiers cannot hide a recent compatible dossier, and collapses bare-name / bare-token waves (`Muse`, `M4`, `Qwen`) within 72 hours while preserving brand/version/variant/category/novelty separation.
6. Regression net: dedicated PG18 tests verify unified Tier 1 ordering + cursor pagination + batching equivalence, shadow-brand chart handoff + timeline qualification, multi-company `resolve_company_brand_alias` guard, `MFlashKV`/`Qwen Code` (`category="other"` + >25 history) dedup, and 72h bare-name/bare-token dedup with cross-brand isolation.

## Delivery Exceptions

None.

<!-- BEGIN OLLIJA DELIVERY GUIDE -->
## Ollija Delivery Guide

Generated by `ollija annotate-plan`; do not edit between the markers. Delivery policy lives in `AGENTS.md` under "Plans and delivery". Project facts (host, repository, branches, environments, URLs and blueprints) live in `.ollija/project.yaml`. Record owner exceptions under Delivery Exceptions below.

- Plan: `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/pulse-ordering-and-bare-dedup-20261212/docs/plans/2026-12-12-014035-fix-pulse-ordering-and-bare-dedup-20261212-plan.md`
- Branch: `fix/pulse-ordering-and-bare-dedup-20261212`
- Change: `fix-pulse-ordering-and-bare-dedup-20261212-2026-12-12-014035`
- Active worktree: `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/pulse-ordering-and-bare-dedup-20261212`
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
    - From `/Users/fuchitalee/development/pushin-weight-v2`, require `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/pulse-ordering-and-bare-dedup-20261212` to remain registered, clean, unlocked, and at the verified candidate SHA. If any guard fails, retain it and report the reason.
    - Run `git -C /Users/fuchitalee/development/pushin-weight-v2 worktree remove /Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/pulse-ordering-and-bare-dedup-20261212` without `--force`.
    - Preserve the local and remote feature branches. Continue final reporting from the authoritative repository root.

Occupied staging: if a staged route finds `staging` in use by an unrelated release while production is authorized, follow the occupied-staging default in `AGENTS.md`.
<!-- END OLLIJA DELIVERY GUIDE -->
