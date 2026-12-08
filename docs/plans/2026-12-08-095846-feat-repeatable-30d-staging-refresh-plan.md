---
title: Repeatable 30-Day Rolling Staging Database Refresh - Plan
type: feat
date: 2026-12-08
artifact_contract: ce-unified-plan/v1
product_contract_source: ce-plan-bootstrap
execution: code
ollija:
  change_id: feat-repeatable-30d-staging-refresh-2026-12-08-095846
  branch: feat/repeatable-30d-staging-refresh
  workflow: plan
  delivery_target: staging
  delivery_selected_by_user: true
  delivery_route: staged
  delivery_route_selected_by_user: false
  staging_transport: branch
---

# Repeatable 30-Day Rolling Staging Database Refresh - Plan

## Plain-English Summary

Before launching PushinWeight to a wider audience, we need a staging database that behaves like production (`1,748` brands, realistic accounts/people/benchmarks/dossiers, and production-grade Postgres compute) and can be refreshed cleanly on demand without growing forever as production history piles up. Today, `pushinweight-staging-db` is stuck on a stale `183`-brand snapshot on a `basic_256mb` / `20 GB` plan, while production (`pushinweight-db-shadow`) has grown to `40 GB` (`1,748` brands, `1.27M` posts) on `1c-2g` / `70 GB`. Four separate blockers broke the refresh pipeline: (1) full dumps exceed the staging disk and Render container temp space, (2) `staging_refresh_reader` is missing `SELECT`/`MAINTAIN` grants on newer tables, (3) `config/staging_refresh.yaml` expects the pre-rotation target username `pushinweight_staging` while Render services connect as `pushinweight_staging_20261026`, and (4) `origin/staging` has been parked on `feat/g2-chatter-integration-20261119` (`fa85d9d3`) since Nov 20.

This plan upgrades `scripts/staging_refresh/` to perform an **atomic, FK-safe 30-day rolling post refresh** while keeping **100% of production's catalogs, 1,748 brands, accounts, people, companies, benchmarks, events, dossiers, and job listings**. Instead of dumping all 40 GB (including ~12.4 GB of raw HTTP archives and X backfill telemetry that staging immediately deletes anyway), `pg_dump` exports the schema and full catalog tables from a single `REPEATABLE READ` production snapshot, and chunked PostgreSQL binary `COPY` streams only (a) the last 30 days of `posts` (plus 1-hop quoted parents and posts referenced by curated events/dossiers/jobs/kept observations so every `CHECK` and `FK` constraint stays 100% valid) + all 23 post-owned child tables, (b) the metric/dossier-referenced collection closure, and (c) only the `collection_evidence_archives` rows referenced by geolocations, job locations, definitions, dossiers, and kept collection rows. Production's `REPEATABLE READ` snapshot and `cluster_lock` are released **immediately** after streaming completes — before slow index builds (`--section=post-data`) run on staging. That keeps the refreshed staging DB flat at **`~10–12 GB` forever** regardless of future production growth. Alongside the code change, we add a deterministic `render-grants` CLI to keep `staging_refresh_reader` grants in sync, resize `pushinweight-staging-db` to **`1c-2g` / `50 GB`** (matching production compute, **suspended at rest** so idle compute costs `$0`, and fitting active + 1 recovery + shadow inside the 20% disk reserve without sacrificing rollback safety), and reset `origin/staging` to `main` (preserving G2 Chatter safely on `origin/feat/g2-chatter-integration-20261119`).

---

## Goal Capsule

- **Objective** — Give PushinWeight a fast, repeatable, flat-size (`~10–12 GB`) staging database refresh that mirrors production's full `1,748`-brand catalog, accounts, benchmarks, dossiers, and last 30 days of posts on production-equivalent compute (`1c-2g`, suspended at rest), with normal `origin/staging` branch deploys restored.
- **Means** — Extend `scripts/staging_refresh/` and `config/staging_refresh.yaml` for `REPEATABLE READ` exported-snapshot `pre-data` / chunked binary-`COPY` 30-day post, metric-only collection, and referenced-archive streaming / early prod-snapshot release / full-`data` / `post-data` restore (`KTD1`–`KTD3`), add a deterministic `render-grants` CLI + Django model/FK coverage regression guard (`KTD4`), and execute the `manage-render-resources`-governed staging DB resize (`1c-2g` / `50 GB`), `staging_refresh_reader` grant reconciliation, and `origin/staging` reset (`KTD5`).
- **Authority** — Planning-only (`delivery_target: on-request`). Owner already settled three design decisions in chat (`2026-12-08 JST`): (1) rolling 30-day post window (`~10–12 GB` flat), (2) resize `pushinweight-staging-db` to `1c-2g` (suspended at rest), and (3) reset `origin/staging` to `main` (preserving G2 Chatter on `origin/feat/g2-chatter-integration-20261119`). Executing Render mutations, applying prod `staging_refresh_reader` grants, resetting `origin/staging`, and deploying require explicit implementation/delivery authorization after plan approval. Never pause or interrupt production `pushinweight-harvest`, `pushinweight-web`, or `pushinweight-db-shadow`.
- **Stop conditions** — Stop if any foreign key or `CHECK` constraint fails PostgreSQL validation on the shadow candidate, if any `staging_refresh_reader` grant permits write/TEMP access or reads an `excluded_table`, if any active peer session is mid-deploy on `origin/staging` before reset, or if a staging refresh attempts to touch any production database resource in `production_deny`.
- **Execution profile** — Infrastructure + PostgreSQL data-pipeline feature with strict least-privilege security invariants, zero Django model/migration changes (`M19`), real PostgreSQL 18 lifecycle tests, and `manage-render-resources` compliance.

---

## Product Contract

### Summary

Replace the full-history 40 GB staging dump/restore path with an atomic, FK-safe, 30-day rolling post + metric-only collection + referenced-archive refresh on `pushinweight-staging-jobs`, paired with a `1c-2g` / `50 GB` staging DB (suspended at rest), automated `staging_refresh_reader` grant generation, and a clean `origin/staging` branch synced to `main`.

### Problem Frame

Live production and Render audits on `2026-12-08 JST` revealed four concrete blockers preventing repeatable pre-launch staging refreshes:

1. **Physical disk & RAM mismatch:** `pushinweight-db-shadow` (`dpg-d9koekqjobas73fvjqng-a`) is `1c-2g` / `70 GB` with **`40 GB` used** (`1,748` brands, `1,267,005` posts, `630,323` in the last 30 days). `pushinweight-staging-db` (`dpg-d9vb8ds9v7es738lepsg-a`) is `basic_256mb` / `20 GB` holding a stale `183`-brand snapshot. Furthermore, the current `pg_dump` path dumps **`12.4 GB`** of `collection_evidence_archives` (`4.8 GB`), `collection_observations` (`4.4 GB`), `collection_scope_runs` (`2.1 GB`), and `collection_observation_inputs`/`collection_requests` (`1.1 GB`) only to delete ~92% of the collection rows afterward in `purge_collection_runtime()`. On `basic_256mb`, even inserting 16 tweets took `36–99 s` of cold EBS `DataFileRead` stalls.
2. **Grant drift on `pushinweight-db-shadow`:** `staging_refresh_reader` is missing `SELECT` on `5` newer `copied_tables` (`discussion_window_counts`, `discussion_window_snapshots`, `event_dossier_claim_collection_jobs`, `event_dossier_discussion_windows`, `event_dossier_intake_decisions`) and missing PostgreSQL 18 `MAINTAIN` on `70` `excluded_tables`, causing `_guard_source_inspection()` to fail closed.
3. **Target role drift in `config/staging_refresh.yaml`:** `target.role` is pinned to `pushinweight_staging`, whereas Render rotated the managed credential on `pushinweight-staging-jobs` (`crn-dain9moae00c73f7d73g`) and `pushinweight-staging-harvest` (`crn-da7vrdqd0e5s739uvcs0`) to `pushinweight_staging_20261026` (causing `guard_environment()`'s URL username check to reject with `target_role_mismatch`).
4. **Frozen `origin/staging` branch:** `origin/staging` has sat on `fa85d9d3d26d` (`feat/g2-chatter-integration-20261119`, `219+` commits behind `main`) since `2026-11-20`, freezing `pushinweight-staging-jobs` on a Nov 20 build and blocking branch deploys for all Render staging crons.

### Key Decisions

- **Use a rolling 30-day post window (`~10–12 GB` flat forever) rather than full-history copies** (owner-settled `2026-12-08 JST` — keeps staging storage flat, refresh fast, and disk cost bounded while preserving 100% of `1,748` brands, accounts, people, companies, products, benchmarks, events, dossiers, and job listings). Governs R1, R2, R3.
- **Stream windowed posts, metric-only collection rows, and referenced `collection_evidence_archives` via chunked PostgreSQL `COPY BINARY` from the exported `REPEATABLE READ` snapshot — and release prod's snapshot + `cluster_lock` BEFORE running staging `--section=post-data` index/FK builds** — eliminates ~12 GB of disposable raw HTTP archives / X backfill telemetry and >30d posts from ever leaving prod, fits safely inside `pushinweight-staging-jobs`'s 512 MB RAM and ephemeral container disk, and prevents pinning production `xmin` or blocking production deploy lock `8675309` during slow staging index builds. Governs R1, R2, R3, R4.
- **Resize `pushinweight-staging-db` to `1c-2g` / `50 GB` (suspended at rest)** (owner-settled `2026-12-08 JST` for `1c-2g` suspended at rest; `50 GB` disk gives `40 GiB` usable space at `required_reserve_ratio: 0.20` so active `~11 GB` + `retained_recoveries: 1` `~11 GB` + incoming shadow `~11 GB` = `~33 GB <= 40 GiB` always fits on repeat refreshes without compromising rollback safety). Governs R6.
- **Reset `origin/staging` to `main` (preserving G2 Chatter on `origin/feat/g2-chatter-integration-20261119`)** (owner-settled `2026-12-08 JST` — restores clean branch-based deploys for `pushinweight-staging-jobs`, `pushinweight-staging-harvest`, and `pushinweight-staging-web`, while keeping non-jobs staging services suspended until `pushinweight_staging` is reconciled/refreshed so no 8-service auto-deploy storm occurs). Governs R7.
- **Zero Django model or schema migrations (`M19`)** — all refresh changes live in `config/staging_refresh.yaml`, `scripts/staging_refresh/`, `monitor/staging_acceptance.py` (role check), `render-staging.yaml`, tests, and runbooks (`0` tables added, `0` tables retired, `0` migrations). Governs R8.

### Requirements

**Atomic 30-day rolling window, CHECK/FK integrity & referenced archives**

- R1. `scripts/staging_refresh/` must support a declarative `post_window` policy (`days: 30`, `timestamp_column: created_at`, `include_quoted_parents: true`) that retains 100% of non-windowed catalog/entity/benchmark tables (`brands`, `brand_keywords`, `brand_search_terms`, `brand_accounts`, `accounts`, `people`, `companies`, `products`, `metrics`, `metric_values`, `events`, `event_dossiers`, `job_listings`, `geolocations`, `trend_narratives` filtered to published/superseded, etc.) and retains `posts` where `created_at >= cutoff` UNION:
  - 1-hop `quoted_status_id` parents (nulling `quoted_status_id` on copied rows whose target is outside the retained set), AND
  - every `post_id` / `source_post_id` referenced by the **7 `CHECK`-constrained entity/dossier/observation tables** (`event_dossier_sources.post_id` (`ck_ed_source_xor`), `events.source_post_id` (`ck_events_has_source`), `event_evidence.source_post_id` (`ck_event_evidence_has_source`), `opportunities.source_post_id` (`ck_opportunities_has_source`), `job_listing_evidence.source_post_id` (`ck_job_evidence_has_source`), `people_brand_affiliation_evidence.source_post_id` (`ck_pbae_has_source`), and kept `collection_observations.post_id` (`ck_observation_post_subject`)),
  along with every row in all **23** post-owned child tables (19 direct + 4 transitive: `post_translation_texts`, `post_synthesis_texts`, `post_unsanctioned_flag_assignments`, `targeted_extraction_attempts`; filtering both `source_post_id` and `promotion_post_id` on `untracked_brand_promotion_evidence`; retaining all `posts_brands_classification_judgments` rows for retained `post_id`s intact to preserve `ck_pb_cls_judgment_parent`; filtering `account_query_memberships` cleanly on its composite `(account_key, post_id)` FK and `observation_id`).
- R2. For the **2** non-windowed entity tables with unconstrained nullable post FKs (`account_profile_snapshots.first_source_post_id` and `brand_discovery_candidates.source_post_id`), retain 100% of rows and null out-of-window post FKs in the shadow DB prior to `--section=post-data`, producing `invalid_foreign_keys == ()` and zero `CheckViolation`s on every restored shadow candidate.
- R3. Keep `collection_evidence_archives` in `copied_tables` (never in `excluded_tables` or `scrub.truncate_tables`, avoiding `TRUNCATE ... CASCADE` on `geolocations`/`job_listing_locations` and preserving all 14 `PROTECT` FKs + `ck_definition_provenance_shape`), but stream **only** the archive IDs referenced by the 4 `NOT NULL` tables (`geolocations`, `geolocation_alternate_names`, `geolocation_policies`, `job_listing_locations`) plus `definition_versions`, `job_listings`, `event_dossier_claims`, `collection_jobs`, and retained collection rows (dropping ~4.5+ GB of unreferenced X backfill HTTP blobs). Keep small seed tables (`collection_jobs`, `collection_job_targets`, `collection_corrections`) full-copied, stream the remaining **11** relational collection tables (`collection_runs`, `collection_scope_runs`, `collection_attempts`, `collection_requests`, `collection_observations`, `collection_observation_inputs`, `collection_resource_snapshots`, `collection_metric_gaps`, `collection_scope_cursor_receipts`, `collection_scope_request_uses`, `collection_observation_metric_selections`) strictly for the complete metric/dossier/correction/retained-membership closure (closing `result_run_id`, `input_request_id`, `evidence_request_id`, `request_id` as well as all edges in `collection_storage.py`), and clear dangling `collection_jobs.{active_run_id,last_attempt_id,last_success_id,last_attempt_attempt_id}` and `collection_runs.content_run_id` / `collection_scope_runs.content_call_id` before `--section=post-data` (and update `collection_storage.py:118-124` to clear `last_attempt_attempt_id`).

**Snapshot hygiene, sequence sync, census parity & role compatibility**

- R4. Release production's `REPEATABLE READ` snapshot (`ROLLBACK`) and production `cluster_lock` (`8675309`) **immediately** after `pg_dump` + chunked `COPY BINARY` streaming + source census finish — strictly **before** running staging `pg_restore --section=data`, FK cleanup, and `pg_restore --section=post-data` (and enforce a bounded `statement_timeout` on the source snapshot session). Pass `--clean --if-exists` **only** on `pg_restore --section=pre-data`, exclude `is_generated = 'ALWAYS'` columns from `COPY` column lists, copy `last_value, is_called` via `pg_catalog.setval()` for every sequence owned by streamed tables, compute `_guard_local_space()` / `_guard_target_capacity()` against estimated copied/windowed bytes, align `SourceCensus` and `inspect_candidate()` on identical predicates (keeping `collection_runs`/`collection_observations` on `purpose = 'metric'` and windowed post tables on the exact retained post set), and keep `Receipt.from_payload()` backward-compatible with existing v1 database comments while recording optional `window_days` and `window_cutoff`.
- R5. Support Render-managed rotated staging target login roles via `target.login_roles: [pushinweight_staging, pushinweight_staging_20261026]` (rejecting `login_roles` on `source` and forbidding `source.role` or `production_deny` roles in `target.login_roles`; keeping `target.role: pushinweight_staging`), update `monitor/staging_acceptance.py:213` to accept `role in target.login_roles`, fix `terminate_connections()` (`database.py:1080-1085`) so it terminates connections for any staging app role (including `pushinweight_web_serving` and `pushinweight_staging_20261026`), invoke `manage.py configure_geolocation_serving_access --role <role>` via `CandidateProcessor._run_django()` (reading `PW_SERVING_DATABASE_ROLE` explicitly from parent env), and run `manage.py refresh_materializations` as the documented post-`verify` step (refreshing the 3 active projections `home_brand_time_counts`, `each_brand_post_facts`, `home_post_classification_facts` while keeping `materialization_state` scrubbed to `0` during `validate()`/`verify()`).

**Deterministic grants, Render provisioning & repeatable ops**

- R6. Provide a read-only CLI subcommand (`python -m scripts.staging_refresh render-grants`, strictly isolated from `environ`/DB URLs) generating exact, idempotent PostgreSQL 18 SQL for `staging_refresh_reader` directly from `config/staging_refresh.yaml` — including full revokes (`REVOKE ALL ON ALL TABLES`, `REVOKE ALL ON ALL SEQUENCES`, `REVOKE CREATE, TEMPORARY ON DATABASE`, `REVOKE CREATE ON SCHEMA public`, `ALTER ROLE ... SET default_transaction_read_only = on`) plus conditional `GRANT SELECT` on `copied_tables`, `GRANT MAINTAIN` on `excluded_tables`, and `GRANT SELECT` on `sequences` — paired with a Django-introspection regression test asserting every `core` model table is classified and every non-nullable FK to `posts` is classified in `post_window.windowed_tables` or `excluded_tables`.
- R7. Under `manage-render-resources`: confirm no peer session is mid-deploy on `staging` and `origin/feat/g2-chatter-integration-20261119` retains `fa85d9d3d26d`; keep non-jobs staging services suspended; apply generated `staging_refresh_reader` grants to `pushinweight-db-shadow` (zero prod data mutation, zero cron pause); verify the exact Render API slug for `1c-2g` + suspension support, resize `pushinweight-staging-db` (`dpg-d9vb8ds9v7es738lepsg-a`) to `1c-2g` / `50 GB` (suspended at rest), and align `render-staging.yaml`; reconcile any divergent G2 Chatter migration rows on `pushinweight_staging` before resetting `origin/staging` to `main` and deploying `pushinweight-staging-jobs`, `pushinweight-staging-web`, and `pushinweight-staging-harvest`; run `preflight → refresh → verify` + `refresh_materializations` on `pushinweight-staging-jobs`, verify `1,748` brands + 30-day posts (`~10–14 GB`) + `HTTP 200` on `pushinweight-staging-web` + passing `--staging-acceptance` on `pushinweight-staging-harvest`; re-suspend staging at rest; read back live `render services -o json` + prod web `HTTP 200`; and log all Render actions in `docs/deploy/render-action-log.md`.
- R8. Zero Django schema/model changes (`0` tables added/retired, `0` migrations), zero production cron/worker interruption, and full preservation of rollback/prune recovery receipts.

### Success Criteria

- Local real-PostgreSQL 18 end-to-end test proves full `preflight → refresh → verify → rollback → prune` with 30-day post window, 1-hop/2-hop quoted posts, curated `CHECK`-constrained entity/dossier posts, all 23 post-owned child tables, both nullable-post-FK tables, referenced vs unreferenced `collection_evidence_archives`, metric vs content collection runs, `setval()` sequence advancement (verified by inserting new rows immediately after refresh without `UniqueViolation`), and `staging_refresh_reader` least-privilege grants (`0` invalid FKs, `0` `CheckViolation`s, `0` leaked >30d/unreferenced rows, exact windowed census parity).
- Schema-coverage regression test passes (`0` unclassified `core` tables, `0` unhandled non-nullable FKs to `posts`).
- Live staging refresh on `pushinweight-staging-jobs` completes cleanly against `pushinweight-db-shadow` → `pushinweight-staging-db` (`1c-2g`, `50 GB`), leaving `pushinweight_staging` at **`~10–14 GB`**, **`1,748` brands**, exact 30-day post window (`latest_timestamp_lag == 0`), `0` invalid FKs, populated materialized views, `HTTP 200` on `pushinweight-staging-web`, `accepted` on `--staging-acceptance`, and staging cleanly re-suspended at rest.

### Scope Boundaries

- **Touch:** `config/staging_refresh.yaml`, `scripts/staging_refresh/__init__.py`, `scripts/staging_refresh/policy.py`, `scripts/staging_refresh/database.py`, `scripts/staging_refresh/collection_storage.py`, `scripts/staging_refresh/receipt.py`, `scripts/staging_refresh/cli.py`, new helper modules `scripts/staging_refresh/windowed_copy.py` and `scripts/staging_refresh/grants.py`, `monitor/staging_acceptance.py` (login-role check), `render-staging.yaml`, `docs/operations/staging-data-refresh.md`, `docs/deploy/render.md`, `docs/deploy/render-action-log.md`, and tests under `tests/staging_refresh/` + `tests/test_staging_harvest_acceptance.py`.
- **Preserve:** `core/models.py` and `core/migrations/` (`0` migrations), `render.yaml`, `monitor/cycle.py`, live production `pushinweight-harvest` (`*/15 * * * *`), `pushinweight-web`, `pushinweight-db-shadow` data, active Dec 5–6 backfill job, and `origin/feat/g2-chatter-integration-20261119`.

#### Deferred to Follow-Up Work

- Scheduled automatic weekly staging refresh (intentionally kept operator-invoked on demand so staging stays suspended at `$0` compute between rehearsals).
- Populating a synthetic 365-day aggregate fixture if a future UI change specifically needs 1-year chart QA on staging (30-day rolling covers `1d`/`7d`/`30d` and all 1,748-brand harvest/backfill/Pulse workloads).

### Acceptance Examples

- AE1. Covers R1, R2, R3, R4. **Given** a PostgreSQL 18 source DB containing `>30d` unquoted posts, `<=30d` posts, a `<=30d` post quoting a `>30d` post (1-hop) that itself quotes a `>60d` post (2-hop), `>30d` posts referenced by `event_dossier_sources` (`ck_ed_source_xor`) and `events` (`ck_events_has_source`), rows in all 23 post-owned child tables (including `posts_brands_classification_judgments` review/final chains and `account_query_memberships`), `account_profile_snapshots` & `brand_discovery_candidates` pointing to `>30d` posts, `geolocations` / `definition_versions` referencing `collection_evidence_archives` alongside unreferenced X archive blobs, and both `metric` and `content` `collection_runs`/`collection_observations`, **When** `refresh` runs through `staging_refresh_reader` with `post_window.days=30`, **Then** prod's snapshot and `cluster_lock` release before `--section=post-data`, the restored shadow DB contains 100% of catalogs/metrics/curated-post links, 100% of `<=30d` posts + 1-hop quoted + curated-referenced posts (with 2-hop `quoted_status_id` nulled), `0` unquoted/unreferenced `>30d` posts, `0` unreferenced `collection_evidence_archives` or `content` runs, nulled out-of-window `account_profile_snapshots.first_source_post_id` & `brand_discovery_candidates.source_post_id`, advanced sequences (a new `INSERT` succeeds without `UniqueViolation`), `invalid_foreign_keys == ()`, and exact census validation pass.
- AE2. Covers R5, R6. **Given** `config/staging_refresh.yaml` with `target.role: pushinweight_staging` and `target.login_roles: [pushinweight_staging, pushinweight_staging_20261026]`, **When** `guard_environment()`, `monitor/staging_acceptance.py`, and `python -m scripts.staging_refresh render-grants` run, **Then** both roles authorize on staging (while `source.login_roles` is rejected and `production_deny` remains airtight), `render-grants` emits exact idempotent PostgreSQL 18 revokes + `SELECT`/`MAINTAIN` grants passing `_guard_source_inspection()`, and `Receipt.from_payload()` decodes both legacy v1 and windowed receipts cleanly.
- AE3. Covers R7, R8. **Given** `origin/staging` reset to `main`, `pushinweight-staging-db` resized to `1c-2g` / `50 GB`, and `staging_refresh_reader` grants reconciled on `pushinweight-db-shadow`, **When** `preflight → refresh → verify` + `refresh_materializations` runs on `pushinweight-staging-jobs`, **Then** `pushinweight_staging` activates with `1,748` brands, 30-day posts (`~10–14 GB`), populated materialized views, `HTTP 200` on `pushinweight-staging-web`, `accepted` on `--staging-acceptance`, and all staging services + DB return to `suspended` with a dated JST entry in `docs/deploy/render-action-log.md`.

---

## Planning Contract

### Key Technical Decisions

- KTD1. **Extend `config/staging_refresh.yaml` (`schema_version: 5`) with `post_window`, `collection_subset`, `referenced_archive_table`, and `target.login_roles`.** Keep `collection_evidence_archives` in `copied_tables` (out of `excluded_tables` and `scrub.truncate_tables`, preserving `tests/staging_refresh/test_policy.py:325-340` alignment with `docs/operations/staging-data-refresh.md` as well as all 14 `PROTECT` FKs). Declare:
  - `post_window`: `days: 30`, `timestamp_column: created_at`, `include_quoted_parents: true`, `pinned_post_fk_sources` (the 7 `CHECK`-constrained tables whose referenced `post_id`s are unioned into `retained_post_ids`: `event_dossier_sources.post_id`, `events.source_post_id`, `event_evidence.source_post_id`, `opportunities.source_post_id`, `job_listing_evidence.source_post_id`, `people_brand_affiliation_evidence.source_post_id`, and kept `collection_observations.post_id`), `windowed_tables` (`posts` + all **23** post-owned child tables: `account_post_appearances`, `account_query_memberships`, `post_subject_attributions`, `post_synthesis_artifacts`, `post_synthesis_texts`, `post_translation_artifacts`, `post_translation_texts`, `posts_brands`, `posts_brands_audience_topics`, `posts_brands_classification_judgments`, `posts_brands_classification_states`, `posts_brands_discourse`, `posts_brands_geopolitical_modes`, `posts_brands_mentions`, `posts_brands_product_labels`, `posts_brands_products`, `posts_brands_signals`, `posts_unsanctioned_flags`, `post_unsanctioned_flag_assignments`, `posts_untracked_brand_promotions`, `rare_type_category_assignments`, `targeted_extraction_states`, `targeted_extraction_attempts`, `untracked_brand_promotion_evidence`), and `nullable_post_fks` (`account_profile_snapshots: [first_source_post_id]`, `brand_discovery_candidates: [source_post_id]`).
  - `collection_subset`: `metric_only_tables` (the **11** run/observation-owned tables: `collection_runs`, `collection_scope_runs`, `collection_attempts`, `collection_requests`, `collection_observations`, `collection_observation_inputs`, `collection_resource_snapshots`, `collection_metric_gaps`, `collection_scope_cursor_receipts`, `collection_scope_request_uses`, `collection_observation_metric_selections`, keeping `collection_jobs`, `collection_job_targets`, and `collection_corrections` full-copied), plus `referenced_archive_table: collection_evidence_archives`.
  - `target.login_roles: [pushinweight_staging, pushinweight_staging_20261026]` (forbidden on `source`; must include `target.role` and exclude `source.role` and `production_deny`). Update `monitor/staging_acceptance.py:213` to check `role not in target.login_roles`.
  - `storage.target_disk_bytes: 53687091200` (`50 GiB`, yielding `40 GiB` usable at `0.20` reserve — fits active + 1 retained recovery + incoming shadow cleanly without altering `retained_recoveries: 1`) (governs R1, R2, R3, R5).
- KTD2. **Short-lived prod snapshot: `create_shadow` + `pg_dump` (schema + full catalogs) + `pre-data` + chunked `COPY BINARY` streaming + sequence `setval()` → IMMEDIATELY `ROLLBACK` prod snapshot & release prod `cluster_lock` → `data` + FK cleanup + `post-data`.**
  1. Inside `target_lock()`, create shadow DB on staging first.
  2. Open prod `cluster_lock` (`8675309`) + `exported_snapshot()` (`REPEATABLE READ READ ONLY` with bounded `statement_timeout`, e.g., `600s` per query / `1800s` total snapshot cap):
     - Run `pg_dump --format=custom --no-owner --no-privileges --schema=public --extension=pg_trgm --snapshot=<id>` excluding data for `source_excluded_tables | windowed_tables | metric_only_tables | {collection_evidence_archives}` (`< 1 GB` dump artifact!).
     - Run `pg_restore --section=pre-data --clean --if-exists --no-owner --no-privileges --exit-on-error` on shadow (fast, seconds).
     - Open a second read-only `psycopg` connection to prod (`BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY; SET TRANSACTION SNAPSHOT '<literal>'`, using `sql.Literal`, never `%s`), compute `kept_run_ids` via read-only iterative fixed-point `SELECT` queries (no `CREATE TEMP TABLE` on prod!) covering `purpose='metric'`, `collection_job_targets`, `collection_corrections`, `metric_values`, `event_dossier_sources`, and all FK closure edges (`continuation_of_id`, `result_run_id`, `input_observation_id`, `input_request_id`, `supersedes_observation_id`, `resource_observation_id`, `parent_scope_id`, `prerequisite_scope_id`, `prior_snapshot_id`, `evidence_request_id`, `request_id`, `collection_scope_request_uses`, plus `account_query_memberships` rows belonging to retained posts!).
     - Stream `posts` (using a clean `retained_post_ids` definition: `created_at >= cutoff` UNION 1-hop `quoted_status_id` UNION the 7 `pinned_post_fk_sources`, projecting `CASE WHEN quoted_status_id IN (...) THEN quoted_status_id ELSE NULL END`), all 23 post-owned child tables (filtering both `source_post_id` and `promotion_post_id` on `untracked_brand_promotion_evidence`, keeping all `posts_brands_classification_judgments` for retained `post_id`s intact), all 11 `metric_only_tables` (nulling `collection_runs.content_run_id` and `collection_scope_runs.content_call_id` in the `SELECT` projection), and referenced `collection_evidence_archives` rows (union of all 14 archive FK sources on retained/full rows) via chunked `COPY (...) TO STDOUT (FORMAT BINARY)` → `COPY <table> (<non-generated cols>) FROM STDIN (FORMAT BINARY)` (512 MB RAM safe!).
     - Copy sequence states (`last_value, is_called`) from the exported prod snapshot via `pg_catalog.setval()` for every sequence owned by streamed tables.
     - Capture exact `SourceCensus` over the same snapshot (`collection_runs`/`collection_observations` counted with `WHERE purpose = 'metric'` matching `inspect_candidate()`, windowed post tables counted over the exact retained set).
     - **Immediately `ROLLBACK` the prod snapshot and release prod `cluster_lock` (`8675309`).**
  3. Now completely disconnected from production:
     - Run `pg_restore --section=data --no-owner --no-privileges --exit-on-error` (no `--clean`!) to load full-copy catalogs/entities/benchmarks (`brands`, `accounts`, `people`, `companies`, `products`, `metric_values`, `collection_jobs`, `collection_job_targets`, `collection_corrections`, `geolocations`, `events`, `event_dossiers`, `job_listings`, `django_migrations`, etc.).
     - Run targeted in-shadow pre-constraint cleanup:
       - `UPDATE account_profile_snapshots SET first_source_post_id = NULL WHERE first_source_post_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM posts WHERE tweet_id = first_source_post_id)`
       - `UPDATE brand_discovery_candidates SET source_post_id = NULL WHERE source_post_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM posts WHERE tweet_id = source_post_id)`
       - Clear dangling `collection_jobs.{active_run_id, last_attempt_id, last_success_id, last_attempt_attempt_id}` pointers referencing omitted non-metric runs/attempts (and align `collection_storage.py:118-124` to also clear `last_attempt_attempt_id`).
     - Run `pg_restore --section=post-data --no-owner --no-privileges --exit-on-error` (builds all indexes, triggers, views, materialized views, and validates 100% of PostgreSQL `FOREIGN KEY` constraints natively!).
  4. Run `CandidateProcessor.process()`: `migrate --noinput`, `check --deploy`, `migrate --check`, `scrub_candidate` (keeps `materialization_state` at `0`), `normalize_collection_run_jobs --purpose=metric`, `self._run_django(candidate.name, "configure_geolocation_serving_access", "--role", serving_role)` (reading `PW_SERVING_DATABASE_ROLE` explicitly from parent env), and `inspect_candidate()` + `validate()`.
  5. Swap active DB (`terminate_connections()` fixed to terminate all non-self connections for staging roles including `pushinweight_web_serving` and rotated login roles), write backward-compatible `Receipt` (supporting both legacy v1 comments and optional `window_days`/`window_cutoff`), run `verify`, and run `manage.py refresh_materializations` post-`verify` to populate the 3 active projections (`home_brand_time_counts`, `each_brand_post_facts`, `home_post_classification_facts`) (governs R1, R2, R3, R4, R5).
- KTD3. **Projected-byte capacity guards + backward-compatible `Receipt`.** Compute `estimated_copied_bytes` from `pg_total_relation_size` on full-copied tables + proportional windowed size on `windowed_tables`, `metric_only_tables`, and `collection_evidence_archives` (with a `1.25x` safety margin) for `_guard_target_capacity()`, and use full-dump-only bytes for `_guard_local_space()`. Make `window_days` and `window_cutoff` optional (present together when windowed, omitted on legacy v1) in `Receipt.from_payload()` so existing active/recovery v1 comments decode cleanly during `verify`/`rollback`/`prune` (governs R4).
- KTD4. **Hardened `render-grants` CLI + automatic Django model/FK coverage test.** Implement `scripts/staging_refresh/grants.py` generating idempotent PostgreSQL 18 SQL from `config/staging_refresh.yaml`: full revokes (`REVOKE ALL ON ALL TABLES IN SCHEMA public`, `REVOKE ALL ON ALL SEQUENCES IN SCHEMA public`, `REVOKE CREATE, TEMPORARY ON DATABASE pushinweight_shadow`, `REVOKE CREATE ON SCHEMA public`, `ALTER ROLE staging_refresh_reader SET default_transaction_read_only = on`) + conditional `GRANT SELECT` on `copied_tables`, `GRANT MAINTAIN` on `excluded_tables`, and `GRANT SELECT` on `sequences`. Also verify `NOT has_database_privilege(current_user, current_database(), 'TEMP')` in `_guard_source_inspection()`. Expose `python -m scripts.staging_refresh render-grants` isolated from `environ`/DB URLs. Add a pytest guard in `tests/staging_refresh/test_policy.py` introspecting Django's `apps.get_models()` so any new model table or non-nullable FK to `posts` fails CI until classified (governs R6).
- KTD5. **Render infrastructure & `origin/staging` cutover under `manage-render-resources`.** Before any Render mutation: (a) verify via live `render services -o json` that no peer session is mid-deploy on `staging` and `origin/feat/g2-chatter-integration-20261119` still points to `fa85d9d3d26d`; (b) confirm all non-jobs staging services remain `suspended` to avoid an 8-service auto-deploy storm; (c) verify via live Render API that `1c-2g` is the exact plan slug and supports suspension, then resize `pushinweight-staging-db` (`dpg-d9vb8ds9v7es738lepsg-a`) to `1c-2g` and `50 GB` disk (update `render-staging.yaml` `plan: 1c-2g` + `diskSizeGB: 50`); (d) reconcile any divergent G2 Chatter `django_migrations` rows on the old `pushinweight_staging` DB (so `pushinweight-staging-jobs`'s `build.sh` -> `render_migrate.py` succeeds cleanly when `origin/staging` moves to `main`); (e) apply generated `staging_refresh_reader` grants to `pushinweight-db-shadow`; (f) reset `origin/staging` to `main`, deploy `pushinweight-staging-jobs`, run `preflight → refresh → verify` + `refresh_materializations`, deploy/verify `pushinweight-staging-web` (`HTTP 200`, `1,748` brands, 30d posts) and `pushinweight-staging-harvest` (`--staging-acceptance` `accepted`), re-suspend staging at rest, read back live `render services -o json` + prod web `HTTP 200`, and log all Render mutations in `docs/deploy/render-action-log.md` (governs R7, R8).

### High-Level Technical Design

```mermaid
flowchart LR
  Prod["pushinweight-db-shadow (1c-2g, 70GB)<br/>staging_refresh_reader (READ ONLY, no TEMP)"]
  Snap["REPEATABLE READ + pg_export_snapshot()<br/>(held ONLY during dump + COPY + census,<br/>then ROLLBACK + release lock 8675309)"]
  Dump["pg_dump --format=custom<br/>schema + full catalogs (<1GB)"]
  Stream["Chunked psycopg COPY BINARY<br/>30d + quoted + curated posts + 23 child tables<br/>+ metric-only collection closure<br/>+ referenced collection_evidence_archives<br/>+ sequence setval()"]
  Shadow["Shadow DB on pushinweight-staging-db<br/>(1c-2g, 50GB, suspended at rest)"]
  Prep["After prod snapshot released:<br/>1. pg_restore --section=data (full catalogs)<br/>2. NULL out-of-window account_profile_snapshots /<br/>   brand_discovery_candidates FKs & dangling collection_jobs FKs<br/>3. pg_restore --section=post-data (indexes + 100% FK checks)<br/>4. migrate + scrub + configure_geolocation_serving_access<br/>5. exact windowed census validation"]
  Swap["Atomic rename swap + Receipt + verify<br/>-> refresh_materializations (3 active projections)"]

  Prod --> Snap
  Snap --> Dump
  Snap --> Stream
  Dump --> Prep
  Stream --> Prep
  Prep --> Shadow --> Swap
```

---

## Implementation Units

### U1: Policy Schema v5, Rotated Login Roles, and Rolling-Window Contract

- **Goal:** Extend `config/staging_refresh.yaml`, `scripts/staging_refresh/policy.py`, `monitor/staging_acceptance.py`, and `docs/operations/staging-data-refresh.md` with the declarative 30-day rolling post window, metric-only collection + referenced-archive contract, rotated staging login-role support, and `50 GB` disk budget.
- **Requirements:** R1, R2, R3, R5, R6 (KTD1).
- **Dependencies:** None.
- **Files:**
  - Modify: `scripts/staging_refresh/__init__.py` (`POLICY_SCHEMA_VERSION = 5`)
  - Modify: `scripts/staging_refresh/policy.py`
  - Modify: `config/staging_refresh.yaml`
  - Modify: `monitor/staging_acceptance.py` (line 213: check `role not in target.login_roles`)
  - Modify: `docs/operations/staging-data-refresh.md` (keep `GRANT MAINTAIN` doc table aligned with `excluded_tables` for `test_policy.py`)
  - Modify: `tests/staging_refresh/test_policy.py`, `tests/test_staging_harvest_acceptance.py`
- **Approach:**
  1. Add `PostWindowPolicy` (`days`, `timestamp_column`, `include_quoted_parents`, `pinned_post_fk_sources`, `windowed_tables`, `nullable_post_fks`) and `CollectionSubsetPolicy` (`metric_only_tables`, `referenced_archive_table`) dataclasses to `policy.py` with strict YAML validation in `load_policy()`.
  2. Add optional `login_roles: tuple[str, ...]` on `target` only (explicitly rejected on `source`; must contain `target.role` and exclude `source.role` and `production_deny` roles), keeping `target.role: pushinweight_staging` and updating `monitor/staging_acceptance.py:213` to check `role not in target.login_roles`.
  3. Keep `collection_evidence_archives` in `copied_tables`, declare all 24 windowed tables (`posts` + 23 post-owned child tables), 7 `pinned_post_fk_sources`, 2 `nullable_post_fks`, 11 `metric_only_tables` (keeping `collection_jobs`, `collection_job_targets`, `collection_corrections` full-copied), and `storage.target_disk_bytes: 53687091200` (`50 GiB`).
  4. Add a Django-introspection regression test in `tests/staging_refresh/test_policy.py` proving every managed `core` model table is classified in `config/staging_refresh.yaml` and every non-nullable FK pointing to `posts` belongs to `post_window.windowed_tables` or `relations.excluded_tables`.
- **Verification:** `pytest tests/staging_refresh/test_policy.py tests/test_staging_harvest_acceptance.py` passes with `0` failures and `0` skips.

### U2: Short-Lived Exported-Snapshot Binary Streaming Copy, Three-Phase Restore, Sequence Sync, and Exact Windowed Census

- **Goal:** Stream 30-day + quoted + curated posts, 23 post-owned child tables, metric/dossier-referenced collection tables, and referenced `collection_evidence_archives` via chunked `COPY BINARY`, advance sequences via `setval()`, release prod's snapshot + `cluster_lock` before `--section=data`/`--section=post-data`, validate 100% of foreign keys natively, reconcile serving grants via `configure_geolocation_serving_access`, and fix `terminate_connections()`.
- **Requirements:** R1, R2, R3, R4, R5 (KTD2, KTD3).
- **Dependencies:** U1.
- **Files:**
  - Create: `scripts/staging_refresh/windowed_copy.py`
  - Modify: `scripts/staging_refresh/database.py`
  - Modify: `scripts/staging_refresh/collection_storage.py` (clear `last_attempt_attempt_id` alongside `last_attempt_id`)
  - Modify: `scripts/staging_refresh/receipt.py` (backward-compatible optional `window_days` and `window_cutoff`)
  - Modify: `tests/staging_refresh/test_database.py`, `tests/staging_refresh/test_receipt.py`
- **Approach:**
  1. Create `scripts/staging_refresh/windowed_copy.py`:
     - Compute `kept_run_ids` on the read-only exported snapshot (`SET TRANSACTION SNAPSHOT <literal>`, bounded `statement_timeout`, zero `CREATE TEMP TABLE`) via iterative fixed-point `SELECT` queries closing all `collection_*` FK edges (`result_run_id`, `input_request_id`, `evidence_request_id`, `request_id`, `collection_scope_request_uses`, `account_query_memberships` for retained posts, plus `collection_storage.py` edges).
     - Stream `posts` (`created_at >= cutoff` UNION 1-hop `quoted_status_id` UNION the 7 `pinned_post_fk_sources`, nulling out-of-set `quoted_status_id`), all 23 post-owned child tables (filtering both `source_post_id` and `promotion_post_id` on `untracked_brand_promotion_evidence`, preserving all `posts_brands_classification_judgments` rows for retained `post_id`s), all 11 `metric_only_tables` (nulling `content_run_id` and `content_call_id`), and referenced `collection_evidence_archives` rows via chunked `COPY BINARY` excluding `is_generated = 'ALWAYS'` columns.
     - Copy sequence state (`last_value, is_called`) from the exported snapshot via `pg_catalog.setval()` for all sequences owned by streamed tables.
     - Estimate copied/windowed byte footprint for `_guard_target_capacity()` and full-dump-only bytes for `_guard_local_space()`.
  2. Refactor `SnapshotRestoreEngine` in `scripts/staging_refresh/database.py`:
     - Create shadow DB first, then hold prod `cluster_lock` + `exported_snapshot()` ONLY across `pg_dump` (excluding `source_excluded_tables | windowed_tables | metric_only_tables | {collection_evidence_archives}`), `pg_restore --section=pre-data --clean --if-exists`, `stream_windowed_tables()`, sequence `setval()`, and windowed `SourceCensus` — then **immediately `ROLLBACK` prod snapshot & release prod `cluster_lock`**.
     - After prod is released: run `pg_restore --section=data` (no `--clean`), run in-shadow cleanup (`account_profile_snapshots.first_source_post_id`, `brand_discovery_candidates.source_post_id`, dangling `collection_jobs.{active_run_id,last_attempt_id,last_success_id,last_attempt_attempt_id}`), then run `pg_restore --section=post-data` (no `--clean`).
     - Keep `SourceCensus` and `inspect_candidate()` aligned on `WHERE purpose = 'metric'` for `collection_runs`/`collection_observations` and on the exact retained set for windowed post tables.
     - Fix `terminate_connections()` to terminate connections for all non-self staging app roles (`pushinweight_web_serving` + `target.login_roles`).
     - In `CandidateProcessor.process()`: invoke `self._run_django(candidate.name, "configure_geolocation_serving_access", "--role", role)` when `PW_SERVING_DATABASE_ROLE` is set in parent env; keep `materialization_state` scrubbed to `0` through `validate()` and `verify()`.
  3. Update `Receipt.from_payload()` to accept legacy v1 payloads without `window_days`/`window_cutoff` and windowed payloads with both valid fields.
- **Verification:** `pytest tests/staging_refresh/test_database.py tests/staging_refresh/test_receipt.py` passes with `0` failures and `0` skips.

### U3: Hardened `render-grants` CLI and Least-Privilege Grant Guard

- **Goal:** Eliminate manual grant drift on `pushinweight-db-shadow` by generating exact, idempotent PostgreSQL 18 `staging_refresh_reader` SQL directly from `config/staging_refresh.yaml` and verifying `NOT has_database_privilege(..., 'TEMP')`.
- **Requirements:** R6 (KTD4).
- **Dependencies:** U1.
- **Files:**
  - Create: `scripts/staging_refresh/grants.py`
  - Modify: `scripts/staging_refresh/cli.py`
  - Modify: `scripts/staging_refresh/database.py` (inspect `has_database_privilege(..., 'TEMP')`)
  - Modify: `scripts/staging_refresh/policy.py` (reject `source_temp_privilege_unexpected`)
  - Modify: `tests/staging_refresh/test_cli.py`, `tests/staging_refresh/test_policy.py`
- **Approach:**
  1. Implement `render_source_reader_grants_sql(policy: RefreshPolicy) -> str` emitting idempotent PostgreSQL 18 SQL with full revokes (`REVOKE ALL ON ALL TABLES`, `REVOKE ALL ON ALL SEQUENCES`, `REVOKE CREATE, TEMPORARY ON DATABASE`, `REVOKE CREATE ON SCHEMA public`, `ALTER ROLE ... SET default_transaction_read_only = on`) plus conditional `GRANT SELECT` on `copied_tables`, `GRANT MAINTAIN` on `excluded_tables`, and `GRANT SELECT` on `sequences`.
  2. Expose read-only `python -m scripts.staging_refresh render-grants [--policy ...]` in `cli.py`, strictly isolated from `environ`/DB URLs.
- **Verification:** `pytest tests/staging_refresh/test_cli.py tests/staging_refresh/test_policy.py` verifies exact SQL generation, zero secret exposure, and `_guard_source_inspection()` pass against a real PostgreSQL 18 DB.

### U4: Real PostgreSQL 18 End-to-End Windowed Refresh & Rollback Regression Net

- **Goal:** Prove the full `preflight → refresh → verify → rollback → prune` lifecycle on real PostgreSQL 18 (`pg_dump`, `pg_restore`, chunked `COPY BINARY`, sequence `setval()`, `staging_refresh_reader` least-privilege role, and real Django migrations/FK/`CHECK` constraints).
- **Requirements:** R1–R6, R8 (KTD1–KTD4).
- **Dependencies:** U1, U2, U3.
- **Files:**
  - Create: `tests/staging_refresh/test_windowed_refresh_postgres.py`
- **Approach:**
  1. Create two disposable databases (`src` + `dst`) on local PostgreSQL 18 (dropped in `finally`, never touching `test_pw_g3_timing_20261019`), migrate `src`, configure a least-privileged test reader role via `render_source_reader_grants_sql(policy)`, and seed the complete AE1 dataset (`<=30d` posts, `>30d` unquoted posts, 1-hop & 2-hop quoted posts, `>30d` posts referenced by `event_dossier_sources` & `events`, all 23 post-owned child tables, `account_profile_snapshots` & `brand_discovery_candidates` pointing to `>30d` posts, `geolocations` + `definition_versions` referencing `collection_evidence_archives` + unreferenced archive blobs, `metric` + `content` `collection_runs`/`collection_observations`/`collection_jobs` pointers).
  2. Run `preflight → refresh → verify` + `refresh_materializations` + post-refresh `INSERT` (proving `setval()` advanced sequences) + `rollback → prune` end-to-end and assert AE1 + AE2 completely (`0` invalid FKs, `0` `CheckViolation`s, `0` leaked `>30d`/unreferenced/content rows, exact windowed census parity).
- **Verification:** `pytest tests/staging_refresh/` passes `100%` with `0` skips and `0` errors on local PostgreSQL 18.

### U5: Render Provisioning, `origin/staging` Reset, Live Staging Refresh Proof, and Runbook Update

- **Goal:** Bring the real Render staging stack (`pushinweight-staging-db`, `pushinweight-staging-jobs`, `pushinweight-staging-web`, `pushinweight-staging-harvest`) onto the repeatable 30-day rolling refresh under `manage-render-resources`, verify end-to-end, and re-suspend staging cleanly at rest.
- **Requirements:** R7, R8 (KTD5).
- **Dependencies:** U1–U4 verified and explicit owner implementation/delivery authorization.
- **Files:**
  - Modify: `render-staging.yaml` (align `pushinweight-staging-db` to verified Render plan slug `1c-2g` + `diskSizeGB: 50`)
  - Modify: `docs/operations/staging-data-refresh.md` (document rolling 30-day contract, `render-grants`, `1c-2g` / `50 GB` sizing, and post-`verify` `refresh_materializations`)
  - Modify: `docs/deploy/render.md` (update staging inventory note)
  - Create/Update: `docs/deploy/render-action-log.md` (JST + UTC audit log of every Render mutation per `manage-render-resources`)
- **Approach (executed only after owner approves execution):**
  1. Read live `render services -o json`, confirm no active peer deploy on `staging` and `origin/feat/g2-chatter-integration-20261119` still points to `fa85d9d3d26d`, and verify all non-jobs staging services stay `suspended`.
  2. Verify via Render API that `1c-2g` supports suspension, resume `pushinweight-staging-db` (`dpg-d9vb8ds9v7es738lepsg-a`), and resize to `1c-2g` + `50 GB` disk (one-way expansion).
  3. Inspect `django_migrations` on `pushinweight_staging` and reconcile any divergent G2 Chatter migration rows so `build.sh` -> `render_migrate.py` succeeds cleanly when `pushinweight-staging-jobs` builds from `main`.
  4. Apply generated `python -m scripts.staging_refresh render-grants` SQL on `pushinweight-db-shadow` (zero prod data mutation, zero cron pause).
  5. Reset `origin/staging` to `main`, deploy `pushinweight-staging-jobs`, and run `preflight → refresh → verify` + `manage.py refresh_materializations`.
  6. Deploy/verify `pushinweight-staging-web` (`HTTP 200`, `1,748` brands, 30-day posts, `~10–14 GB`) and `pushinweight-staging-harvest` (one bounded `--staging-acceptance` pass), re-suspend all staging services + `pushinweight-staging-db`, read back live `render services -o json` + prod web `HTTP 200`, and log all Render actions in `docs/deploy/render-action-log.md`.
- **Verification:** Live `verify` receipt JSON, DB size/brand/post counts, staging web `HTTP 200`, staging acceptance `accepted`, and live `render services -o json` read-back all pass.

---

## Verification Contract

| Check | Command / Scope | Expected Outcome |
|---|---|---|
| Policy, CLI, receipt & DB unit suites | `pytest --basetemp=$HOME/.cache/pw-pytest-refresh tests/staging_refresh/ tests/test_staging_harvest_acceptance.py tests/test_staging_harvest_runbook.py` | 100% pass, 0 skipped; covers schema v5, `login_roles`, `render-grants`, `staging_acceptance`, and Django model/FK coverage |
| Real PostgreSQL 18 E2E windowed refresh suite | `DATABASE_URL=... pytest --basetemp=$HOME/.cache/pw-pytest-refresh tests/staging_refresh/test_windowed_refresh_postgres.py` | 100% pass, 0 skipped; full `preflight → refresh → verify` + `refresh_materializations` + post-refresh `INSERT` + `rollback → prune`, `0` invalid FKs, `0` `CheckViolation`s |
| Lint, migration, Django & Blueprint checks | `ruff check scripts/staging_refresh/ tests/staging_refresh/ monitor/staging_acceptance.py && python manage.py makemigrations --check --dry-run && python manage.py check && render blueprints validate render-staging.yaml` | `All checks passed!`, `0` migrations, `0` Django issues, valid staging Blueprint |
| Ollija focused checks | `pytest --basetemp=$HOME/.cache/pw-pytest-refresh tests/ollija` | 100% pass |
| Live staging refresh & teardown (when authorized) | `preflight → refresh → verify` + `refresh_materializations` on `pushinweight-staging-jobs`, staging web `HTTP 200`, bounded `--staging-acceptance`, re-suspend + `render services -o json` read-back | `1,748` brands, `~10–14 GB` staging DB, `0` invalid FKs, `accepted` staging harvest, all staging suspended at rest, all prod untouched & healthy |

---

## Definition of Done

- U1–U4 implemented cleanly with zero Django schema/migration changes (`0` tables added/retired, `0` migrations) and all local + PostgreSQL 18 tests passing (`0` skipped, `0` errors).
- `python -m scripts.staging_refresh render-grants` produces exact idempotent PostgreSQL 18 SQL satisfying `_guard_source_inspection()` with zero write/TEMP privileges and zero `SELECT` access to `excluded_tables`.
- `ollija annotate-plan <plan-path> --check` passes and all `tests/ollija` checks pass.
- When authorized for live execution (U5): `origin/staging` reset to `main`, `pushinweight-staging-db` resized to `1c-2g` / `50 GB`, `staging_refresh_reader` grants reconciled on `pushinweight-db-shadow`, live `preflight → refresh → verify` + `refresh_materializations` succeeds (`1,748` brands, 30-day rolling posts, `~10–14 GB`, `0` invalid FKs), staging web & bounded acceptance pass, all staging resources re-suspended at rest, production untouched & healthy, and `docs/deploy/render-action-log.md` updated.

---

## Delivery Exceptions

None.

<!-- BEGIN OLLIJA DELIVERY GUIDE -->
## Ollija Delivery Guide

Generated by `ollija annotate-plan`; do not edit between the markers. Delivery policy lives in `AGENTS.md` under "Plans and delivery". Project facts (host, repository, branches, environments, URLs and blueprints) live in `.ollija/project.yaml`. Record owner exceptions under Delivery Exceptions below.

- Plan: `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/feat/repeatable-30d-staging-refresh/docs/plans/2026-12-08-095846-feat-repeatable-30d-staging-refresh-plan.md`
- Branch: `feat/repeatable-30d-staging-refresh`
- Change: `feat-repeatable-30d-staging-refresh-2026-12-08-095846`
- Active worktree: `/Users/fuchitalee/development/pushin-weight-v2/.worktrees/feat/repeatable-30d-staging-refresh`
- Workflow: `plan`
- Delivery target: `staging`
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

Occupied staging: if a staged route finds `staging` in use by an unrelated release while production is authorized, follow the occupied-staging default in `AGENTS.md`.
<!-- END OLLIJA DELIVERY GUIDE -->
