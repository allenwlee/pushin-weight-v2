---
title: Pulse Upstream Pipeline Fix — Stop Dossier Flood, Deduplicate Products & Dossiers, Fix Release Dates (Priorities 1-3)
artifact_contract: ce-unified-plan/v1
artifact_readiness: implementation-ready
product_contract_source: ollija-annotate-plan
execution: code
ollija:
  change_id: fix-pulse-pipeline-flood-dedup-dates-20261212-2026-12-12-071103
  branch: fix/pulse-pipeline-flood-dedup-dates-20261212
  workflow: plan
  delivery_target: production
  delivery_selected_by_user: true
  delivery_route: staged
  delivery_route_selected_by_user: true
  staging_transport: commit
---

# Pulse Upstream Pipeline Fix: Stop Dossier Flood, Deduplicate Products & Dossiers, and Fix Release Dates (Priorities 1–3)

## Plain-English Summary

- **Goal & why it matters:** Live production diagnostics on 2026-12-12 revealed why `/admin?section=product-release` showed `48/50` `NO_PRODUCT` and `45/50` `NO_DATE`: the extraction pipeline is minting **~10,000 new `event_dossiers` per day (~400–540/hour)** — mostly from a 176k-post November/early-December backlog plus secondary chatter/recaps that fail to attach — overwhelming P2 identity review (~100–200/hour), fragmenting single launches into hundreds of duplicates (`Muse`: 1,366; `Qwen4-35B-A3B`: 235), poisoning product linking via **40+ duplicate branded `Product` rows** (4 `Qwen4-35B-A3B`, 4 `Hy4`, 4 `HappyWan`), timing out `pushinweight-headlines` on HF acquisition integration (`SoftTimeLimitExceeded`), and wiping ~90% of release dates because `_release_date_supported()` rejects tweets without a literal 4-digit year. Fixing Priorities 1–3 together restores a clean, fast, real-time Pulse feed where real launches link to one canonical `Product` with an accurate release date within minutes.
- **Scope:**
  - **In scope (Priorities 1–3):**
    1. Tighten `model_release_extraction` prompt + pre-dossier creation gates so secondary chatter/recaps/junk/unnamed mentions do not spawn standalone `event_dossiers`, and prioritize live (`<=48h`) posts by `Post.created_at` ahead of historical backfill.
    2. Prevent duplicate branded `Product` creation across all writers + add an online, zero-lock `merge_duplicate_products` management command to retire the ~45 existing branded duplicate groups (`disabled=True` + repointing mutable edges/observations/aliases/mappings without disabling frozen audit triggers).
    3. Fix `SmartMatcher` clock-skew / Pass 2a truncation / strict version split / P2 reconciliation deadlocks so launches collapse into 1 canonical dossier, and fix `SoftTimeLimitExceeded` + uncoalesced `on_commit` dispatch storms in `pushinweight-headlines`.
    4. Pass `post.created_at` to `model_release_extraction`, support relative same-day release verbs and yearless month-day dates in `_release_date_supported()`, and propagate recovered dates into `pulse-assertion-v1:` so `/admin`, `/pulse`, and ChartEngine all agree.
    5. Add 6 observability columns (`Post Date`, `P2 Status / Lag`, `Repo`, `Dupes (7d)`, `Date Sync`, `Live Series / Obs`) and 3 top health-strip metrics (`live · backfill` split, `Dup products`, `P2 unreviewed (48h)`) to `/admin?section=product-release` (`core/pulse_admin_audit.py` + `monitor/templates/monitor/_pulse_audit_table.html`) while keeping queries strictly bounded.
  - **Out of scope (deferred to Priority 4 / Phase 2):**
    - Priority 4: Wiring the `892` historical `repo_id=NULL` Pulse products into HF/GitHub/OpenRouter/OpenCode/AI Ranking Lab* datasource discovery (note: fixing `drain_due_hf_acquisitions` timeouts in U4 already unblocks new HF discovery going forward).
    - Phase 2 follow-up migration (`0260`): PostgreSQL `UNIQUE INDEX CONCURRENTLY` on active branded `products`, deferred until after `merge_duplicate_products --apply` confirms `0` active branded duplicates on production.
- **Approach:** Seven sequential, independently verifiable units (**U1–U7**), zero new tables/columns/migrations in Phase 1 (`M19` schema-first), preserving `ed_frozen` immutability triggers with zero `ACCESS EXCLUSIVE` locks, and pinning every production caller end-to-end (`M18`).
- **Completion checks:** Full local PostgreSQL 18 test suite covering all touched modules + 6 new end-to-end call-chain regression suites, `manage.py makemigrations --check --dry-run`, `manage.py check --deploy`, exact-commit staging verification (when authorized), and live post-deploy SQL + Render log verification (rate drop from ~400/hr to clean live baseline, `0` active branded duplicate products, `0` `SoftTimeLimitExceeded` poison-pill loops, and live `has_product` / `has_date` rates rising cleanly on fresh launches).
- **Important risks & decisions:**
  - **D1 (Zero-lock duplicate product retirement):** Because `event_dossier_claims` and `product_release_details` enforce `ed_frozen` triggers, `merge_duplicate_products` repoints all mutable tables (`posts_brands_products`, `product_aliases`, `collection_observations`, `product_group_memberships`, `source_subject_mappings`, `post_subject_attributions`, etc.) online and retires duplicate `Product` rows via `disabled=True` (only `DELETE`ing duplicates that have zero frozen audit rows). Zero `ALTER TABLE DISABLE TRIGGER`, zero `ACCESS EXCLUSIVE` locks.
  - **D2 (Attach-only `unresolved` mentions):** Findings with `novelty="unresolved"` attach to an existing dossier if `SmartMatcher` finds one, but never mint a new standalone `EventDossier` (fixing permanently orphaned secondary-mention dossiers).
  - **D3 (Conservative relative dates):** Only explicit present-tense release verbs (`"just released"`, `"launches today"`, `"out now"`, `"今天正式发布"`, etc.) and single unambiguous yearless month-day dates resolve against `post.created_at`; rumors/future teasers remain `unknown`.
  - **D4 (Live-first queue backpressure):** Continuous enrichment drains `post.created_at >= now - 48h` first and caps `>48h` historical backfill to <=20% of leftover slots (0% when live retries are queued); continuous `drain_posts()` stops re-enqueuing MRE for posts >7 days old.

---

# Goal

Eliminate the live Pulse upstream bottleneck where `/admin?section=product-release` shows `48/50 NO_PRODUCT` and `45/50 NO_DATE` by fixing Priorities 1–3 together on `origin/main` (`ba8816fc`):
1. Stop the ~10,000/day dossier flood from historical backfill and secondary chatter/recap noise, ensuring live launches drain within minutes.
2. Eliminate branded duplicate `Product` rows (~45 groups) and `SmartMatcher` / P2 reconciliation fragmentation (`Qwen4-35B-A3B`: 235 unmerged dossiers; `Muse`: 1,366), and eliminate the `pushinweight-headlines` `SoftTimeLimitExceeded` poison-pill loop.
3. Restore accurate release-date extraction for relative same-day and yearless month-day launch posts, propagating recovered dates into both `pulse-finding-v1:` and `pulse-assertion-v1:` so `/admin`, `/pulse`, and ChartEngine agree.

## Product Contract

- **Live intake rate & freshness:** New `event_dossiers` reflect genuine product launches and concrete availability updates (not red-teaming essays, daily GitHub recaps, coupon digests, or unnamed commentary), and live posts (`<=48h`) reach P2 identity review within minutes rather than queuing behind November/early-December backfill.
- **Canonical product identity:** Active branded products (`brand_id IS NOT NULL`, `disabled IS NOT TRUE`) never accumulate duplicate `(brand_id, normalized_display_name)` rows; existing branded duplicates (e.g., `Hy4`, `Qwen4-35B-A3B`, `HappyWan`, `Qwen-SVG`) collapse onto their canonical `Product` (preferring `repo_id IS NOT NULL`), while `brand_id IS NULL` community HF mirrors remain distinct and untouched.
- **Clean dossier deduplication:** Multiple posts about the same launch (including posts delayed by days between `post.created_at` and `post.fetched_at`) attach to or merge into one canonical `EventDossier` rather than spawning hundreds of unmerged duplicates or stalling on `status="conflict"`.
- **Reliable acquisition worker:** `pushinweight-headlines` completes `recover_due_product_releases` and `acquire_product_release` inside its Celery soft time limits without rollback loops or uncoalesced `on_commit` dispatch storms.
- **Honest release dates:** Same-day launch tweets (`"just released"`, `"out today"`, `"今天正式发布"`) and yearless dates (`"Dec 12"`, `"12月12日"`) produce a verified `effective_date` visible across `/admin` (`supported_date`), `/pulse` (`timeline_date`), and `/general/chart/` (`QualifiedRelease.date`), while rumors/teasers stay `unknown` and `pulse-gap-triage-v1:follow_up_job` dates never leak.

---

## Schema-First Design Review (`M19`)

- **Tables added:** `0`
- **Tables retired:** `0`
- **New columns / JSON columns:** `0`
- **Migrations in Phase 1:** `0` (next free migration number remains `0260`, unclaimed until Phase 2).
- **Existing storage reused & verified against live prod (`ba8816fc`):**
  - `products.disabled` (existing boolean) + `idx_products_norm_display_name` (existing functional index) + `product_aliases` / `product_lookup_identifiers` view.
  - `targeted_extraction_states` (`17,773` pending `model_release_extraction` rows; existing `idx_target_extract_due (status, role)` + `posts` PK join is fast without a new index).
  - `event_dossier_claims` (`ed_frozen` immutability trigger preserved; zero `ALTER TABLE DISABLE TRIGGER` / zero `ACCESS EXCLUSIVE` locks).
- **Deferred Phase 2 schema hardening (optional separate rollout after prod dedup verification):** Once `merge_duplicate_products --apply` runs on production and verifies `0` active branded duplicate rows, claim migration `0260` to add `CREATE UNIQUE INDEX CONCURRENTLY uq_products_brand_norm_display_name ON products (brand_id, lower(regexp_replace(btrim(display_name), '[[:space:]_-]+', '-', 'g'))) WHERE brand_id IS NOT NULL AND COALESCE(disabled, false) = false`.

---

## Live Production Baseline & Constraints (Captured 2026-12-12 15:40–16:05 JST)

- **Base commit:** `ba8816fc2eecd01218e7f20696472fb75e9ed59b` on `origin/main` (migration head `0259`).
- **Live prod DB:** `dpg-d9koekqjobas73fvjqng-a` (`pushinweight-db-shadow`) via `render psql`.
- **Live prod measurements to beat:**
  - `event_dossiers` creation rate: `5,796` partial day `2026-12-12` (~370–540/hr), `10,018` on `2026-12-11`, `7,094` on `2026-12-10` (vs `~700/day` on `2026-12-06..08`).
  - Latest 50 dossiers span only 3 minutes (`0/50` reviewed, `0/50` product, `2/50` date).
  - Last 24h `7,810` dossiers: `2,691` (34.5%) from Nov 2026 posts; `2,030` (26%) `novelty=unresolved`; `2,051` (26%) `category=other/unknown`.
  - Unmerged 7-day duplicate dossiers: `MUSE` (1,366), `MUSE EMBER 1.1` (403), `M4` (337), `HAPPYWAN` (305), `QWEN4-35B-A3B` (235).
  - Active branded duplicate `products` groups (normalized): `~40+` groups, `MAX(with_repo) = 1` across every branded group (`hy4-flash`: 5, `qwen4-35b-a3b`: 5 + `qwen-4-35b-a3b`: 2, `hy4`: 4 where `tencent/Hy4` has 70 obs and 0 claims while 3 no-repo stubs ate 273 claims).
  - `targeted_extraction_states` `model_release_extraction`: `17,773` pending (`17,714` Dec, `59` Nov).
  - `product_release_detection_states`: `440,046` uncompleted (`263,724` Dec, `176,320` Nov).
  - `pushinweight-headlines` live logs: recurring `billiard.exceptions.SoftTimeLimitExceeded` inside `drain_due_hf_acquisitions` -> `integrate_acquisition_run` -> `_dispatch_if_enabled`.
- **Guardrails (`AGENTS.md`, `M8`, `M17`, `M18`):**
  - **Live-operation continuity:** Never pause, suspend, or reschedule production harvesting, web, DB, or workers.
  - **LLM model discipline (`M12`):** Never alter configured model selection; keep existing explicit `TargetedExtractionConfig` model (`deepseek-ai/DeepSeek-V4-Flash-0731`).
  - **Concurrency caps (`M8`):** Preserve `targeted_extraction_max_calls_per_batch=60` and `targeted_extraction_concurrency=6`; bound per-chunk integration links (`8`), `lock_timeout=3000ms`, `statement_timeout=15000ms`, and `max_merges=10`.
  - **Shared-test DB discipline:** Use an empty branch-specific local PG18 DB (`pw_test_pulse_pipeline_20261212` on `127.0.0.1:55436`, role `fuchitalee`) and drop it upon cleanup.

---

## Implementation Plan (Units U1–U7)

### Unit 1: Stop the 10k/day Dossier Flood & Separate Live Pulse from Backfill (Priority 1)

**Files to modify:**
- `core/targeted_extraction.py` (`_ROLE_PROMPT_SPECS["model_release_extraction"]` L190–210, `_prompts()` L2218–2306)
- `core/product_release_dossiers.py` (`persist_classified_release_findings()` L1003–1035)
- `monitor/enrichment_queue.py` (`_select_other_candidates()` L235–254, `claim_enrichment_states()` L540–645)
- `core/product_release_detection_queue.py` (`_classified_drain_ids()` L102–179, `drain_posts()` L294–382)

**Concrete changes:**
1. **Tighten `model_release_extraction` prompt (`core/targeted_extraction.py`):**
   - Replace the overly permissive secondary-mention sentence at L196–201 and L2275–2282 so the prompt instructs the model to emit records for:
     - Genuine product/model launches (`new_release`, `historical_release`),
     - Concrete availability/access/weights/pricing/hosting milestones (`availability_update`), and
     - Direct release-critical notices (delayed/withheld weights, official release-date or spec clarifications).
   - Explicitly exclude generic usage commentary ("you can run X in 8GB VRAM"), academic red-teaming/benchmark evaluations of already-released models, multi-product daily news/GitHub recaps, coupon/discount roundups, and unnamed beta teasers (return `{"records": []}`).
   - Add `"source_published_at": post.created_at.astimezone(UTC).isoformat()` (when `post.created_at` is set) to the `model_release_extraction` user payload in `_prompts()` (`L2218–2306`), matching `personnel_change_extraction`.
2. **Pre-dossier creation gate (`core/product_release_dossiers.py:1003–1035`):**
   - Before falling into `else: create_dossier(...)` when `matched_dossier_id is None`, gate new dossier creation cleanly:
     - Skip creating a new `EventDossier` when `observed_name` is empty / `None` / `_is_sentence_like_name(name)` (still preserve the classification judgment on `PostBrandClassificationJudgment`).
     - Skip creating a new `EventDossier` when `non_release_intake_reason(...)` flags the post/finding as pure junk/spam/recap.
     - **Attach-only `unresolved` rule (D2):** When `finding.get("novelty") == "unresolved"` and `find_existing_release_dossier()` returned `None`, do NOT create a brand-new standalone `EventDossier` (preventing permanently orphaned dossiers that `resolve_saved_release_finding()` and `reconcile_product_release_events()` skip).
     - **Unbranded `category=other` `availability_update` guard:** When `finding.get("novelty") == "availability_update"` and `finding.get("category") in (None, "other")` and `brand_id is None` and `matched_dossier_id is None`, do NOT mint a brand-new unbranded `other` dossier (tracked-brand tools and catalog-matched offerings still pass!).
   - Track skipped-create counts in the return dict (`"dossiers_skipped_gate"`) for observability without changing existing return keys relied on by callers.
3. **Live-first `TargetedExtractionState` selection (`monitor/enrichment_queue.py:235–254, 540–645`):**
   - Fix `newest_release_ids` (`L551–555`) to sort by **`-post__created_at`, `-post_id`** (NOT `-TargetedExtractionState.created_at`!) so newly back-enqueued November/early-December posts can never jump ahead of live Dec 12 launches.
   - Split release retries into `release_live_qs` (`post__created_at >= now - timedelta(hours=48)`) and `release_backfill_qs` (`post__created_at < now - timedelta(hours=48)`).
   - In `_select_other_candidates()` / `claim_enrichment_states()`: fill up to 100% of release slots from `release_live_qs` (newest `post__created_at` first); only draw from `release_backfill_qs` when live slots are exhausted, capping backfill to at most `max(1, limit // 5)` (20%) per batch when live Stage 1 or live release retries were present in the same batch.
4. **Live-first `product_release_detection_queue.py` (`L102–179, 294–382`):**
   - In `_classified_drain_ids()`, prioritize `newest` (`-requested_at`, `-post_id`) and findings on recent posts (`post.created_at >= now - 48h`) ahead of FIFO oldest backlog.
   - In `drain_posts()` (`L294–305, L369–382`), guard `request_targeted_release(post_id, ...)` so continuous background drain only re-enqueues MRE for posts with `post.created_at >= now - timedelta(days=7)` (leaving older historical backfills strictly to explicit backfill commands `backfill_pulse_candidates` / `backfill_targeted`).

---

### Unit 2: Eliminate Duplicate Branded `Product` Creation & Add Safe Online `merge_duplicate_products` Command (Priority 2A)

**Files to modify / create:**
- `core/product_identity.py` (`_product_create_lock_key()`, `_resolve_hosted_publisher_product()` L573, `resolve_saved_release_finding()` L1079–1199, `_resolve_corroborated_or_repo_product()` L2524–2630)
- `core/smart_connector.py` (`_check_product()` L322–375)
- `monitor/management/commands/repoint_pulse_quality.py` (L75–95)
- `core/product_aliases.py` (`lookup_product_identifiers` — exclude `disabled=True` products)
- **New command:** `monitor/management/commands/merge_duplicate_products.py`

**Concrete changes:**
1. **Unified advisory lock + canonical lookup before creating any `Product` (`core/product_identity.py`):**
   - Add one shared helper `_acquire_product_create_lock(brand_id, name)` computing `digest(["pulse-create-v2", canonical_company_brand(brand_id), normalize_name_alias(name)])` and call it in ALL three creation paths: `resolve_saved_release_finding()`, `_resolve_corroborated_or_repo_product()`, and `_resolve_hosted_publisher_product()`.
   - In `resolve_saved_release_finding()` (`L1079–1199`):
     - Exclude `disabled=True` products from all candidate queries (`~Q(disabled=True)`).
     - Expand `named_ids` / `edge_ids` / `reviewed_ids` / `alias_ids` to match across `same_company_brands(owner)` AND normalized display names (`normalize_name_alias`, catching `"Hy4 Base"` vs `"Hy4-Base"` and `"Qwen-4-35B-A3B"` vs `"Qwen4-35B-A3B"`), PLUS check unbranded (`brand_id__isnull=True`) exact-name matches before creating a new row.
     - If `len(candidate_ids) > 1` AND all candidates belong to the same company brand + same normalized display name, collapse deterministically to the single canonical product (`repo_id IS NOT NULL` first, then lowest `pk`) instead of returning `product = None`!
   - In `_resolve_corroborated_or_repo_product()` (`L2569–2612`):
     - Exclude `disabled=True` products, compare brands via `same_company_brands()` (not strict `p.brand_id == owner_brand`), and collapse same-company same-name candidates deterministically instead of returning `None`.
   - In `core/product_aliases.py`: ensure `lookup_product_identifiers()` excludes `Product(disabled=True)` rows so retired duplicates never cause `status="conflict"`.
2. **Guard brand assignment in `smart_connector.py` & `repoint_pulse_quality.py`:**
   - In `core/smart_connector.py:_check_product()` (`L366`), acquire `_acquire_product_create_lock(proposed, product.display_name)` before setting `product.brand_id = proposed`; if an active `Product` with the same `(proposed, normalize_name_alias(display_name))` already exists, do not create a duplicate branded row (route to the canonical product / log skip).
   - In `monitor/management/commands/repoint_pulse_quality.py`, before repointing `Product(brand_id=shadow)` -> `target`, detect if `target` already has an active product with the same `normalize_name_alias(display_name)`; if so, invoke the shared merge/retire helper from `merge_duplicate_products` instead of creating a duplicate!
3. **Zero-lock, trigger-safe `merge_duplicate_products` management command (`monitor/management/commands/merge_duplicate_products.py`):**
   - Finds all duplicate active branded product groups (`brand_id IS NOT NULL AND COALESCE(disabled, false) = false`) grouped by `(brand_id, normalize_name_alias(display_name))` with `COUNT(*) > 1`. Explicitly **skips `brand_id IS NULL`** (protecting community HF mirror repos).
   - Winner selection: `(bool(p.repo_id), obs_count, ssm_count, pbp_count, claim_count, -p.pk)` descending -> canonical `winner`, all others in group -> `duplicates`.
   - Default mode is `--dry-run` (prints full group plan, winner, duplicate IDs, and per-table row counts); `--apply` executes per-group inside `transaction.atomic()` locking the group's `Product` rows ordered by `pk`:
     - **Mutable tables repointed/deduplicated online (ZERO `ACCESS EXCLUSIVE` locks):**
       - `PostBrandProduct` (composite PK `(post, brand, product)` -> `bulk_create(..., ignore_conflicts=True)` + delete old)
       - `ProductAlias` + `ProductAliasEvidence` (dedup on `(product, source_subject_mapping, normalized_alias)` keeping highest trust `confirmed > corroborated > observed`, repointing evidence rows with conflict-safe dedup)
       - `ProductVerificationProposal.resolved_product_id`
       - `TrendNarrativeSubject.product_id`
       - `CollectionObservation.product_id` (where `source_subject_kind != 'post'`)
       - `ProductGroup.root_product_key`
       - `ProductRelationship` (`parent_product_key` / `child_product_key`, removing self-loops and unique collisions)
       - `ProductGroupMembership` (`product_key`, deduplicating on `(taxonomy_version, group, product_key)`)
       - `MeasurementSubject` (merge mutable child rows: `SubjectRelationship`, `PostSubjectAttribution`, `SourceSubjectMapping` + `CollectionObservation.mapping_id` / `ProductAlias.source_subject_mapping_id`; delete duplicate `MeasurementSubject` ONLY if zero frozen `DiscussionWindowSnapshot` / `CollectionCorrection` / sealed `CollectionJobTarget` rows reference it).
     - **Frozen audit tables (`ed_frozen`, `collection_correction_guard`, `collection_target_seal_guard`) NEVER altered via `DISABLE TRIGGER`:**
       - Count remaining frozen references (`EventDossierClaim.reported_product_id`, `ProductReleaseDetail.product_key`, `CollectionCorrection`, `DiscussionWindowSnapshot`, sealed `CollectionJobTarget`) on each duplicate.
       - If `frozen_refs == 0` and duplicate `MeasurementSubject` was deleted: `DELETE` the duplicate `Product`.
       - If `frozen_refs > 0`: set `duplicate.disabled = True` (preserving immutable audit history intact while removing the duplicate from all active lookups, SmartMatcher, `/pulse`, `/general/chart/`, and `/admin`!).
       - Record a canonical `ProductAlias` (if duplicate's `display_name` differed in punctuation/casing from winner's) so future posts spelling it either way resolve straight to `winner`!

---

### Unit 3: Fix `SmartMatcher` Fragmentation, Clock Skew, & P2 Reconciliation Deadlocks (Priority 2B)

**Files to modify:**
- `core/smart_matcher.py` (`_resolve_canonical_product()` L309–405, `_dossier_is_compatible()` L665–755, `find_existing_release_dossier()` L779–1038)
- `core/product_release_detection_queue.py` (`drain_posts()` L420–440)
- `core/product_identity.py` (`_reconcile_product_release_events()` L2160–2230, `_reconcile_missing_release_metadata()` L2425–2445)

**Concrete changes:**
1. **Exclude `disabled=True` products in `SmartMatcher` (`core/smart_matcher.py:309–405, 857–869`):**
   - Filter out `disabled=True` candidates in `_resolve_canonical_product()` and Pass 1 lookups.
2. **Fix `post.created_at` vs `dossier.first_seen_at` (`fetched_at`) clock-domain skew (`core/smart_matcher.py:681–684, 828, 845, 1026`):**
   - Compute a candidate dossier's reference timestamp using its earliest source post's `post.created_at` (falling back to `dossier.first_seen_at` only if no post timestamp exists), and allow matching when EITHER `abs(post_created_at - dossier_post_created_at) <= 72h` OR `abs(post_fetched_at - dossier.first_seen_at) <= 72h`.
   - This immediately fixes Dec 5 posts processed on Dec 12 (`cad0bf45`) failing the 72h window against dossiers fetched Dec 8–12.
3. **Fix Pass 2a `probe="Qwen"` `[:30]` truncation (`core/smart_matcher.py:921–937`):**
   - Query exact case-folded name matches FIRST via `MD5(Upper("assertion_text"))` (using existing `idx_ed_claim_pulse_name_hash` index!) before falling back to substring `probe` (using full `first_token` when `len >= 4`, with limit `80` instead of `30`).
4. **Relax strict `(version, variant)` equality on identical normalized names (`core/smart_matcher.py:735–742`):**
   - Only reject when BOTH findings state a non-empty version/variant AND they disagree (`wanted_version and other_ver and wanted_version != other_ver`), rather than rejecting when one LLM call extracted `version="4"` and another left `version=None` for the exact same `observed_name` (`"Qwen4-35B-A3B"`).
5. **Fix `unresolved` binding-review orphan trap (`core/smart_matcher.py:893–894, 971–972`):**
   - Keep the binding-review guard for `new_release` / `historical_release` (so new launches still route through P2 reconciliation), while returning `None` cleanly for `unresolved` so Unit 1's attach-only gate prevents minting an unmergeable orphan dossier.
6. **Fix P2 reconciliation throttling & multi-consolidated deadlock (`core/product_release_detection_queue.py:420–440`, `core/product_identity.py:2168–2170, 2221–2223, 2434–2436`):**
   - In `core/product_release_detection_queue.py:423–432`: invoke `reconcile_product_release_events()` even when `outcome["status"] == "unresolved"` (so `_reconcile_same_name_dossiers()` actually runs on unlinked same-name clusters!) and raise `max_merges` from `1` to `10`.
   - In `core/product_identity.py`: when `>1` unreviewed consolidated dossiers (`source_count > 1`) share the exact same `(product_key, wanted_hash)` with zero conflicting binding reviews, select the deterministic canonical winner (`-source_count`, `first_seen_at`, `str(pk)`) and merge the rest instead of aborting with `status="conflict"`.

---

### Unit 4: Fix `SoftTimeLimitExceeded` Poison-Pill Loop & Uncoalesced Dispatch Storm in `pushinweight-headlines` (Priority 2C)

**Files to modify:**
- `monitor/tasks.py` (`acquire_product_release` L82–111, `recover_due_product_releases` L151–378)
- `core/product_release_acquisition.py` (`_dispatch_if_enabled` L8–34, `MAX_INTEGRATION_LINKS_PER_CHUNK` L78, `_integrate_acquisition_run` L908–1314, `_apply_acquisition_integration` L1378–1467, `_has_eligible_claim` L1479–1499, `drain_due_hf_acquisitions` L1739–2122)

**Concrete changes:**
1. **Coalesce `transaction.on_commit` dispatches (`core/product_release_acquisition.py:8–34`):**
   - Maintain a per-atomic-block `ContextVar` set of queued `job.pk`s (`_pending_dispatch_job_ids`). Calling `_dispatch_if_enabled(job)` inside `connection.in_atomic_block` adds `job.pk` to the set and registers **at most ONE** `transaction.on_commit` flush callback per transaction that performs one batched `CollectionJob.objects.filter(pk__in=ids, ...)` query and enqueues at most one `acquire_product_release.apply_async` per unique job ID.
2. **Break the poison-pill rollback loop & bound chunk work (`core/product_release_acquisition.py:78, 1031–1253, 1378–1467`):**
   - Lower `MAX_INTEGRATION_LINKS_PER_CHUNK` from `25` to `8`.
   - Accept optional `deadline: float | None = None` in `integrate_acquisition_run()` / `_apply_acquisition_integration()` / `_integrate_acquisition_run()`.
   - Before processing each link in the chunk (after at least 1 link has completed), if `deadline is not None and monotonic() >= deadline`, stop the chunk cleanly, commit all completed links, advance `scope.cursor` past the completed links, and schedule continuation — eliminating poison-pill full-chunk rollbacks!
   - Apply `SET LOCAL lock_timeout = '3000ms'` and `SET LOCAL statement_timeout = '15000ms'` inside `_apply_acquisition_integration()`.
3. **Thread `deadline` end-to-end across Celery tasks (`monitor/tasks.py`, `core/product_release_acquisition.py:1739–2122`):**
   - In `acquire_product_release` (`soft_time_limit=90`), pass `max_seconds=65.0` into `drain_due_hf_acquisitions()`.
   - In `recover_due_product_releases` (`soft_time_limit=110`), bound the 3 uncapped pre-stages (`recover_release_registrations`, `recover_release_projection_followups`, `drain_pending_release_projections`) with `max_seconds` slices from `work_deadline`, and pass `deadline` into `integrate_acquisition_run()`, `HFMetadataClient(max_seconds=min(job.max_seconds, remaining - 5))`, and `drain_pending_projections()` (skipping new jobs if `remaining < 8.0`).
4. **Bound `_has_eligible_claim(job)` (`core/product_release_acquisition.py:1479–1499`):**
   - Bound link inspection to `[:64]` with a single batched `EventDossierIntakeDecision` lookup instead of unbounded per-link `canonical_dossier()` N+1 queries.

---

### Unit 5: Fix `no_date` Extraction & Propagate Recovered Dates to `pulse-assertion-v1:` (Priority 3)

**Files to modify:**
- `core/classified_product_releases.py` (`_release_date_supported()` L70–94, `_targeted_offering()` L1264–1391)
- `core/product_release_dossiers.py` (`_TODAY_RELEASE_RE` L540–549, `_extract_source_effective_date()` L524–606, `persist_classified_release_findings()` L1052–1204)

**Concrete changes:**
1. **Upgrade `_release_date_supported()` with `post_date` anchoring (`core/classified_product_releases.py:70–94, 1318, 1379`):**
   - Thread `post_date = (post.created_at or post.fetched_at).astimezone(UTC).date()` from `targeted_release_findings()` -> `_targeted_offering()` -> `_release_date_supported(..., post_date=post_date)`.
   - In addition to literal 4-digit-year dates, accept:
     - Slash/dot full dates (`YYYY/MM/DD`, `YYYY.MM.DD`).
     - Yearless month+day (`"Dec 12"`, `"December 12"`, `"12月12日"`, `"12月12号"`) when `parsed` matches `value` and lies in `[post_date - 30d, post_date + 1d]`.
     - Explicit present-tense / same-day launch phrasing (`"just released"`, `"just launched"`, `"launches today"`, `"launching today"`, `"out today"`, `"out now"`, `"now live"`, `"is here"`, `"today we are releasing"`, `"今天正式发布"`, `"今天发布"`, `"刚刚发布"`, `"刚发布"`, `"今日发布"`, `"本日リリース"`, `"本日公開"`) when `parsed == post_date`, and explicit yesterday phrasing (`"yesterday"`, `"昨天"`, `"昨日"`) when `parsed == post_date - 1d`.
   - Reject unanchored rumors, future teasers (`"coming soon"`, `"next week"`), and commentary with no date or release verb -> remains `effective_precision = "unknown"`.
2. **Fix the `pulse-finding-v1:` vs `pulse-assertion-v1:` disconnect (`core/product_release_dossiers.py:524–606, 1052–1204`):**
   - Share the expanded same-day release verb regex (`_TODAY_RELEASE_RE`) with `_extract_source_effective_date()` (matching `"just released"`, `"just launched"`, `"out now"`, `"now live"`, `"is here"`, `"刚发布"`, `"刚刚发布"`, `"正式发布"` when `novelty in {"new_release", "availability_update"}` and `observed_name` is present).
   - **Critical parity fix:** When `_extract_source_effective_date()` recovers a source-supported day (`anchor_timing`), inject `effective = {"precision": "day", "value": day.isoformat(), "timezone": None}` onto the primary assertion in `finding["assertions"]` **BEFORE** serializing the archived finding packet (`archive_json`) and creating `pulse-assertion-v1:` claims!
   - This guarantees `core/pulse_readers.py:_TIMELINE_DATES_LATERAL_SQL`, `core/release_chart_handoff.py:_p2_evidence()`, and `core/pulse_admin_audit.py` ALL observe the exact same recovered release date on unreviewed P2 dossiers.

---

### Unit 6: Add Observability Columns & Health-Strip Metrics to `/admin?section=product-release`

**Files to modify:**
- `core/pulse_admin_audit.py` (`pulse_health_24h()`, `_enrich_dossiers()`, `pulse_audit_page()`)
- `monitor/templates/monitor/_pulse_audit_table.html`
- `tests/test_admin_pulse_audit.py` (update column/health-strip assertions and preserve strict bounded query count!)

**Concrete changes (all batched over the `<=50` displayed rows to stay within the bounded SQL budget):**
1. **Six new columns in `_pulse_audit_table.html` & `_enrich_dossiers()`:**
   - **`Post Date`** (`post_created_at`, rendered with `data-local-dt` browser-local time): earliest linked `Post.created_at` from `EventDossierSource` (`post__created_at`, already joinable inside the existing source batch query).
   - **`P2 Status / Lag`** (`p2_status_label`):
     - If reviewed (`current_review_id` present): `reviewed · <lag>` (`review.recorded_at - dossier.created_at`).
     - Else query `ProductReleaseDetectionState` in one batch for the `<=50` primary `post_id`s: show `err: <error_code>` if `error_code`, `done · unlinked` if `completed_at` set, or `queued · <age>` if waiting.
   - **`Repo`** (`product_repo_id`): canonical `product.repo_id` (already fetched on `Product`, zero extra queries!).
   - **`Dupes (7d)`** (`dupes_7d`): one batched `GROUP BY upper(assertion_text)` query over active unmerged `event_dossiers` from the last 7 days for the `<=50` displayed `names_by_dossier` values (leverages `idx_ed_claim_pulse_name_hash` / `idx_ed_unmerged_created_id_desc` — `1` = clean, `>1` highlighted with warning class).
   - **`Date Sync`** (`date_sync_label`): tracks whether the dossier's supported date exists on `pulse-assertion-v1:` (`synced`) vs only on `pulse-finding-v1:` (`finding-only`) vs none (`—`), computed directly from the existing `claim_rows` loop (zero extra queries!).
   - **`Live Series / Obs`** (`live_obs_label`): two batched aggregate queries over the `<=50` resolved `product_id`s:
     - `PostBrandProduct` count (`PBP:<n>`)
     - `CollectionObservation(status="ok")` grouped by `(product_id, run__job__source_id)` (e.g., `HF:12 · OR:4 · AA:1`), rendering `X-brand only` when linked product has no PBP/non-X observations, or `—` when unlinked.
2. **Three top health-strip additions in `pulse_health_24h()` & `_pulse_audit_table.html`:**
   - Split `24h created` into **`live` (`post.created_at >= now - 48h`)** vs **`backfill` (`post.created_at < now - 48h`)** using one batched query over the 24h dossier IDs (`count_24h_live`, `count_24h_backfill`).
   - **`Dup products`** (`dup_branded_products_count`): one lightweight aggregate count of active branded duplicate `(brand_id, norm_display_name)` groups (`WHERE brand_id IS NOT NULL AND COALESCE(disabled, false) = false GROUP BY 1, 2 HAVING count(*) > 1`).
   - **`P2 unreviewed (48h)`** (`unreviewed_48h_count`): count of active unmerged `product_release` dossiers created in the last 48h with `current_review_id IS NULL`.

---

### Unit 7: End-to-End Call-Chain Regression Net (`M18`) & Verification Suite

**Files to create / update:**
- **New test file:** `tests/test_pulse_pipeline_flood_dedup_dates_20261212.py` (PostgreSQL-required, covering all 6 production call chains below)
- Update any existing unit tests in `tests/test_classified_product_releases.py`, `tests/test_targeted_extraction.py`, `tests/test_smart_matcher.py`, `tests/test_product_release_acquisition.py`, `tests/test_backfill_native_enrichment.py` whose old fixtures expected the pre-fix permissive secondary-dossier creation or literal-year-only rejection (preserving and explaining each test's verified property).

**6 mandatory end-to-end call-chain tests (`M18`):**
1. **Queue live-first + 7-day backfill cap:** `claim_enrichment_states()` serves Dec 12 `TargetedExtractionState` before a Nov 2026 post whose `TargetedExtractionState.created_at` is newer; historical backfill capped <=20%; `drain_posts()` does not call `request_targeted_release()` for >7d-old posts.
2. **Pre-dossier gate (`persist_release_only` -> `persist_classified_release_findings`):** `unresolved` secondary finding without existing dossier creates `0` dossiers (attaches when compatible dossier exists); junk (`non_release_intake_reason`) and unnamed findings create `0` dossiers; genuine `new_release` creates `1` dossier.
3. **Duplicate product prevention + `merge_duplicate_products --apply`:** Concurrent/shadow-brand/punctuation-variant/SmartConnector paths produce `1` `Product`; `merge_duplicate_products --apply` on PG18 repoints `PostBrandProduct`, `ProductAlias`, `CollectionObservation`, `ProductGroupMembership`, `SourceSubjectMapping` to the canonical `repo_id` winner, marks duplicates with frozen `EventDossierClaim`/`ProductReleaseDetail` rows `disabled=True` WITHOUT touching `ed_frozen`, preserves `brand_id=None` community mirrors, and unblocks `resolve_saved_release_finding()`.
4. **SmartMatcher clock-skew + Pass 2a hash + P2 reconciliation:** Dec 5 post processed on Dec 12 matches a Dec 10 dossier (`cad0bf45` scenario); >30 sibling Qwen dossiers don't hide `Qwen4-35B-A3B` in Pass 2a; `drain_posts()` reconciles `unresolved` outcomes with `max_merges=10`; >1 unreviewed consolidated dossier collapses instead of returning `status="conflict"`.
5. **Acquisition deadline + coalesced `on_commit` (`recover_due_product_releases` / `drain_due_hf_acquisitions` -> `integrate_acquisition_run`):** Tight deadline commits partial chunk and advances `scope.cursor` cleanly (zero rollback loop); 25 links referencing 1 follow-up job dispatch exactly `1` `acquire_product_release.apply_async` call; `_has_eligible_claim()` stays bounded.
6. **Date extraction -> `pulse-assertion-v1:` -> `/pulse`, `/admin`, ChartEngine end-to-end:** `"Qwen just released Qwen4-35B-A3B"` and `"阶跃星辰今天正式发布 Step 5"` and `"Released Dec 12"` populate `effective_date` on BOTH `pulse-finding-v1:` and `pulse-assertion-v1:`, appear in `pulse_audit_page()` (`supported_date`), `release_page()` (`timeline_date`), and `resolve_pulse_chart_release()` (`date`); `"coming soon"` stays `unknown`; `pulse-gap-triage-v1:follow_up_job` dates never leak.

---

## Definition of Done (`M5`)

1. **Local PG18 verification (empty DB `pw_test_pulse_pipeline_20261212` on `127.0.0.1:55436`):**
   - `6` new end-to-end call-chain tests + all targeted unit/integration suites (`test_pulse_pipeline_flood_dedup_dates_20261212.py`, `test_targeted_extraction.py`, `test_classified_product_releases.py`, `test_smart_matcher.py`, `test_pulse_false_positive_guardrails.py`, `test_product_aliases_clampdown.py`, `test_product_release_acquisition.py`, `test_backfill_native_enrichment.py`, `test_pulse_readers.py`, `test_pulse_review_remediation_20261212.py`, `test_admin_pulse_audit.py`, `test_public_surface_registry.py`) pass with `0` failures and `0` errors.
   - `python manage.py makemigrations --check --dry-run` -> `No changes detected`.
   - `python manage.py check --deploy` -> `0` errors.
   - `ollija annotate-plan <plan-path> --check` passes cleanly.
2. **Staging verification (only when explicitly authorized for delivery):**
   - Exact-commit staging deploy on `pushinweight-staging-web` / `pushinweight-staging-enrichment` / `pushinweight-staging-headlines`, plus `merge_duplicate_products --dry-run` verified against `pushinweight-staging-db`, then re-suspend all staging services + DB.
3. **Production verification (only when explicitly authorized for production):**
   - All 10 active Render production services `live` at exact verified candidate SHA.
   - Run `python manage.py merge_duplicate_products --dry-run` then `--apply` against `dpg-d9koekqjobas73fvjqng-a`, verifying active branded duplicate groups drop from `~40+` to **`0`** (`SELECT count(*) FROM (SELECT brand_id, lower(regexp_replace(btrim(display_name::text), '[\s_-]+', '-', 'g')) FROM products WHERE brand_id IS NOT NULL AND COALESCE(disabled, false) = false GROUP BY 1, 2 HAVING count(*) > 1) t; -- expect 0`).
   - Post-deploy live check (after 15–30 minutes of live enrichment + P2 drain):
     - Fresh `event_dossiers` creation rate drops from ~400/hr to clean live baseline, with 0% November backfill dossiers in the latest 50 rows.
     - Fresh `/admin?section=product-release` rows show rising `reviewed` / `has_product` / `has_date` rates on real launches.
     - `render logs -r srv-d9ufj4e417fc73d93g20` shows **0** recurring `SoftTimeLimitExceeded` poison-pill loops.
     - Public surface canary passes `19/19`.

## Delivery Exceptions

None.

<!-- BEGIN OLLIJA DELIVERY GUIDE -->
## Ollija Delivery Guide

Generated by `ollija annotate-plan`; do not edit between the markers. Delivery policy lives in `AGENTS.md` under "Plans and delivery". Project facts (host, repository, branches, environments, URLs and blueprints) live in `.ollija/project.yaml`. Record owner exceptions under Delivery Exceptions below.

- Plan: `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/pulse-pipeline-flood-dedup-dates-20261212/docs/plans/2026-12-12-071103-fix-pulse-pipeline-flood-dedup-dates-20261212-plan.md`
- Branch: `fix/pulse-pipeline-flood-dedup-dates-20261212`
- Change: `fix-pulse-pipeline-flood-dedup-dates-20261212-2026-12-12-071103`
- Active worktree: `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/pulse-pipeline-flood-dedup-dates-20261212`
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
    - From `/Users/fuchitalee/development/pushin-weight-v2`, require `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/pulse-pipeline-flood-dedup-dates-20261212` to remain registered, clean, unlocked, and at the verified candidate SHA. If any guard fails, retain it and report the reason.
    - Run `git -C /Users/fuchitalee/development/pushin-weight-v2 worktree remove /Users/fuchitalee/development/pushin-weight-v2/.worktrees/fix/pulse-pipeline-flood-dedup-dates-20261212` without `--force`.
    - Preserve the local and remote feature branches. Continue final reporting from the authoritative repository root.

Occupied staging: if a staged route finds `staging` in use by an unrelated release while production is authorized, follow the occupied-staging default in `AGENTS.md`.
<!-- END OLLIJA DELIVERY GUIDE -->
