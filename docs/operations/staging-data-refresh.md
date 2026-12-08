# Staging data refresh

Last live verification: 2026-10-12 (collection-schema candidate policy; see release receipts for live checks).
Policy amended: 2026-10-21 for RG1 shared-identity tables and the post-deletion schema. The new grant list has not been applied to a live source database.

This procedure replaces only the isolated `pushinweight_staging` database with
a current production snapshot. It never changes the production database. The
mechanism restores into a shadow database, migrates it, removes private and
operational data, validates it, and only then swaps database names under a
shared cluster lock. The prior staging database remains disabled as the
receipt-named recovery point.

The command is intentionally usable only in an explicitly invoked one-off job based on `pushinweight-staging-jobs`
(`crn-dain9moae00c73f7d73g`). Production has neither the enable flag nor the
source secret. Do not copy either setting to another service.

## One-time source reader

The allowlist below follows the relation inventory in
`config/staging_refresh.yaml`, including the current benchmark, dossier,
collection, identity/media and authored-content schemas. The source must already
have the six canonical content base tables and seven compatibility views. A
pre-rename source fails closed; upgrading the refresh source schema is a separate
authorized operation, not a step this release performs automatically.

Declared optional relations may be absent on a source with the compatible
physical-name/view inventory and are created during shadow migration. Refresh
preflight compares the source's complete table inventory with the tracked
policy and fails closed with `source_classified_table_missing:<table>` when a
required relation is absent; the later shadow migration does not bypass that
source check. Any optional relation present on the source must have the
declared grant. The shared catalogues `time_zones`, `languages`, `locales` and
`measurement_units`, shared performer identities in `actors`, and RG1's
`definition_versions`, `service_providers`, `inference_models` and
`workflow_stages` are copied when present and may be absent from earlier
snapshots. Actors have no login-account
foreign key, so clearing excluded authentication data preserves correction history.
These tables carry no credentials or scheduling authority. Their source SELECT
grants are added only after the corresponding source migration, under separate
operator authority; the conditional statements below safely omit absent tables.

The account-extension candidate requires the source to have migration0084:
shared publisher identities/ownership replace hf_orgs, and current X fields live
in x_account_details. Its copied-table policy matches that schema. A pre0084
source fails closed; deploy/migrate the source under separate authority before
running this candidate's refresh. The X detail SELECT grant below is required
after that table exists. Reading this runbook grants no account migration or
permission-change authority.

Application credentials remain Render-managed. The refresh reader is a
separate least-privileged PostgreSQL login because it must see only the
allowlisted product relations. Open an interactive owner session so the
password never appears in a command argument, shell history, transcript, or
tracked file:

```bash
render psql dpg-d9koekqjobas73fvjqng-a
```

Run the following in `psql`. `\password` prompts twice without echoing the
secret.

```sql
SELECT 'CREATE ROLE staging_refresh_reader LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS'
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'staging_refresh_reader')
\gexec

ALTER ROLE staging_refresh_reader
  NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;
ALTER ROLE staging_refresh_reader SET default_transaction_read_only = on;
\password staging_refresh_reader

REVOKE ALL ON DATABASE pushinweight_shadow FROM staging_refresh_reader;
REVOKE CREATE, TEMPORARY ON DATABASE pushinweight_shadow FROM staging_refresh_reader;
GRANT CONNECT ON DATABASE pushinweight_shadow TO staging_refresh_reader;
GRANT CONNECT ON DATABASE postgres TO staging_refresh_reader;
-- This database predates PostgreSQL 15's secure public-schema default. The
-- managed application role is a member of the schema-owner role, so it keeps
-- CREATE after this legacy grant is removed. Verify that fact before running.
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
REVOKE CREATE ON SCHEMA public FROM staging_refresh_reader;
GRANT USAGE ON SCHEMA public TO staging_refresh_reader;
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM staging_refresh_reader;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM staging_refresh_reader;

GRANT SELECT ON
  data_sources, taxonomy_versions, product_groups, product_relationships,
  product_group_memberships, measurement_subjects, subject_relationships,
  post_subject_attributions, metric_types, metrics,
  metric_collection_contracts, source_subject_mappings, collection_jobs, collection_runs,
  collection_observations, collection_scope_runs, metric_values,
  people_names, people_name_evidence, person_name_selections,
  people_texts, person_citizenships, person_citizenship_evidence,
  people_text_translations,
  account_based_in_mappings, account_post_appearances,
  account_profile_snapshots, account_profile_text_translations, accounts,
  audience_topic_concepts,
  audience_topic_labels, audience_topic_schemes, brand_discovery_candidates,
  brand_hashtags, brand_keywords,
  brand_search_terms, brands, brands_accounts, brands_companies, companies,
  company_labels,
  companies_accounts,
  discourse_keys, discourse_labels, django_content_type, django_migrations,
  django_site, event_evidence, events, geopolitical_mode_keys,
  geopolitical_mode_labels, x_account_details, job_discovery_runs,
  job_listing_evidence,
  job_listings, nationalism_keys,
  nationalism_labels, national_stance_keys,
  national_stance_labels, opportunities, people,
  people_accounts, people_brand_affiliation_evidence,
  people_brand_affiliations, personnel_discovery_runs, post_type_keys,
  post_type_labels, post_synthesis_artifacts, post_synthesis_texts,
  post_translation_artifacts, post_translation_texts, posts, posts_brands,
  posts_brands_audience_topics, posts_brands_classification_judgments,
  posts_brands_classification_states, posts_brands_discourse,
  posts_brands_geopolitical_modes,
  posts_brands_mentions, posts_brands_product_labels, posts_brands_products,
  posts_brands_signals,
  posts_unsanctioned_flags, posts_untracked_brand_promotions,
  product_label_keys, product_label_labels, products,
  rare_type_category_assignments,
  role_labels, roles, search_queries, sentiment_keys,
  sentiment_labels, targeted_extraction_attempts, targeted_extraction_states,
  trend_narrative_subject_labels, trend_narrative_subjects,
  trend_narratives, unsanctioned_flag_keys,
  untracked_brand_promotion_evidence, untracked_brand_promotion_keys,
  untracked_brand_promotion_labels
TO staging_refresh_reader;

-- pg_dump takes ACCESS SHARE locks even when table data is excluded. PostgreSQL
-- 18's MAINTAIN privilege permits that lock without permitting row reads.
-- Homepage count publication state is environment-local. Its native view
-- definition travels through pg_dump/restore; after a refresh, run
-- python manage.py refresh_home_counts before checking materialized-path use.
-- Search-provider health and pacing leases are also environment-local.
GRANT MAINTAIN ON
  search_provider_circuits,
  enrichment_budget_windows,
  collection_scope_rare_hits,
  materialization_state,
  editorial_assessments, editorial_budgets, editorial_calls,
  editorial_editions, editorial_heroes, content_pictures, editorial_stories,
  official_company_account_states, official_company_attempts,
  official_company_budgets, official_company_list_intents,
  official_company_owner_credentials, official_company_provider_states,
  official_company_scans,
  people_identity_corrections, people_media, staff_collection_work,
  staff_intakes, staff_media_objects, staff_provider_requests,
  _applied_config_snapshot, account_emailaddress, account_emailconfirmation,
  auth_group, auth_group_permissions, auth_permission, auth_user,
  auth_user_groups, auth_user_user_permissions, original_content,
  original_content_texts, original_content_sources,
  original_content_subject_labels, brand_discovery_candidate_token_evidence,
  brand_discovery_candidate_tokens, call_state, django_session,
  harvest_backlog_windows, job_source_states, job_source_sync_runs,
  post_enrichment_states, product_release_detection_states,
  post_synthesis_daily_budgets, post_synthesis_demands,
  post_synthesis_rate_limit_buckets,
  post_translation_chunks,
  product_verification_proposals, profile_movement_candidates,
  rare_type_decision_attempts, rare_type_decision_processing_cycles,
  rare_type_decisions, rare_type_search_daily_budgets, rare_type_search_hits,
  rare_type_search_runs,
  socialaccount_socialaccount, socialaccount_socialapp,
  socialaccount_socialapp_sites, socialaccount_socialtoken,
  trend_narrative_demands, original_content_calls, provider_batches, original_content_runs,
  original_content_selections, trend_narrative_work_slots,
  twitter_list_memberships, twitter_list_sync_state
TO staging_refresh_reader;

-- Shared catalogue relations are optional on older source snapshots.
SELECT format('GRANT SELECT ON %I.%I TO staging_refresh_reader', schemaname, tablename)
FROM pg_tables
WHERE schemaname = 'public'
  AND tablename IN (
    'product_types',
    'product_relationship_types',
    'model_gating_states',
    'software_libraries',
    'model_tasks',
    'account_verification_types',
    'provider_label_types',
    'provider_label_display_types',
    'provider_link_types',
    'source_identifier_namespaces',
    'currencies',
    'salary_periods',
    'job_functions',
    'seniority_levels',
    'employment_types',
    'workplace_types',
    'organization_ai_relationship_types',
    'role_ai_relationship_types',
    'job_function_assignments',
    'job_seniority_assignments',
    'job_employment_type_assignments',
    'job_workplace_type_assignments',
    'job_organization_ai_relationship_assignments',
    'job_role_ai_relationship_assignments',
    'geolocations', 'geolocation_alternate_names', 'geolocation_policies', 'job_listing_locations',
    'affiliation_types',
    'opportunity_types',
    'event_kinds',
    'event_claim_kinds',
    'release_maturities',
    'release_access_channels',
    'release_availability_states',
    'personnel_change_types',
    'time_zones', 'languages', 'locales', 'measurement_units', 'actors',
    'definition_versions', 'service_providers', 'inference_models', 'workflow_stages',
    'event_dossiers', 'event_dossier_sources', 'event_dossier_claims', 'event_dossier_claim_collection_jobs',
    'event_dossier_reviews', 'event_dossier_review_claims',
    'event_dossier_intake_decisions', 'event_dossier_discussion_windows',
    'discussion_window_snapshots', 'discussion_window_counts',
    'product_release_details', 'personnel_change_details',
    'collection_campaigns', 'collection_job_targets', 'collection_attempts',
    'collection_requests', 'collection_evidence_archives',
    'collection_observation_inputs', 'collection_resource_snapshots',
    'collection_metric_gaps', 'collection_corrections',
    'post_unsanctioned_flag_assignments', 'account_query_memberships',
    'collection_scope_cursor_receipts',
    'collection_scope_request_uses', 'collection_observation_metric_selections',
    'source_datasets'
  )
\gexec

-- New generated-ID sequences are optional on older source snapshots.
SELECT format('GRANT SELECT ON SEQUENCE %I.%I TO staging_refresh_reader', schemaname, sequencename)
FROM pg_sequences
WHERE schemaname = 'public'
  AND sequencename IN (
    'product_types_id_seq',
    'product_relationship_types_id_seq',
    'model_gating_states_id_seq',
    'software_libraries_id_seq',
    'model_tasks_id_seq',
    'account_verification_types_id_seq',
    'provider_label_types_id_seq',
    'provider_label_display_types_id_seq',
    'provider_link_types_id_seq',
    'source_identifier_namespaces_id_seq',
    'salary_periods_id_seq',
    'job_functions_id_seq',
    'seniority_levels_id_seq',
    'employment_types_id_seq',
    'workplace_types_id_seq',
    'organization_ai_relationship_types_id_seq',
    'role_ai_relationship_types_id_seq',
    'job_function_assignments_id_seq',
    'job_seniority_assignments_id_seq',
    'job_employment_type_assignments_id_seq',
    'job_workplace_type_assignments_id_seq',
    'job_organization_ai_relationship_assignments_id_seq',
    'job_role_ai_relationship_assignments_id_seq',
    'geolocations_id_seq', 'geolocation_alternate_names_id_seq', 'geolocation_policies_id_seq', 'job_listing_locations_id_seq',
    'affiliation_types_id_seq',
    'opportunity_types_id_seq',
    'event_kinds_id_seq',
    'event_claim_kinds_id_seq',
    'release_maturities_id_seq',
    'release_access_channels_id_seq',
    'release_availability_states_id_seq',
    'personnel_change_types_id_seq',
    'event_dossier_sources_id_seq', 'event_dossier_review_claims_id_seq',
    'discussion_window_counts_id_seq', 'event_dossier_discussion_windows_id_seq', 'event_dossier_claim_collection_jobs_id_seq',
    'account_profile_text_translations_id_seq', 'company_labels_id_seq',
    'person_name_selections_id_seq', 'original_content_subject_labels_id_seq',
    'trend_narrative_subject_labels_id_seq',
    'collection_job_targets_id_seq', 'collection_observation_inputs_id_seq',
    'collection_metric_gaps_id_seq',
    'post_unsanctioned_flag_assignments_id_seq', 'account_query_memberships_id_seq',
    'source_datasets_id_seq'
  )
\gexec

GRANT SELECT ON
  source_metrics_id_seq, metric_observations_id_seq, metric_values_id_seq,
  editorial_assessments_id_seq, editorial_calls_id_seq,
  people_identity_corrections_id_seq, people_media_id_seq,
  official_company_account_states_id_seq, official_company_attempts_id_seq,
  official_company_list_intents_id_seq,
  people_names_id_seq, people_name_evidence_id_seq,
  people_texts_id_seq, person_citizenship_evidence_id_seq,
  people_text_translations_id_seq,
  staff_collection_work_id_seq, staff_intakes_id_seq,
  staff_provider_requests_id_seq,
  hf_model_catalog_namespace_runs_id_seq,
  account_emailaddress_id_seq, account_emailconfirmation_id_seq,
  account_profile_snapshots_id_seq,
  auth_group_id_seq, auth_group_permissions_id_seq, auth_permission_id_seq,
  auth_user_groups_id_seq, auth_user_id_seq, auth_user_user_permissions_id_seq,
  audience_topic_concepts_id_seq, brand_discovery_candidates_id_seq,
  brand_discovery_candidate_token_evidence_id_seq,
  brand_discovery_candidate_tokens_id_seq,
  brand_trend_narratives_id_seq,
  brand_trend_narrative_texts_id_seq,
  django_content_type_id_seq, django_migrations_id_seq, django_site_id_seq,
  event_evidence_id_seq, events_id_seq, harvest_backlog_windows_id_seq,
  job_discovery_runs_id_seq,
  job_listing_evidence_id_seq, job_listings_id_seq,
  job_source_sync_runs_id_seq, opportunities_id_seq,
  post_synthesis_artifacts_id_seq, post_synthesis_daily_budgets_id_seq,
  post_synthesis_demands_id_seq, post_synthesis_rate_limit_buckets_id_seq,
  post_synthesis_texts_id_seq, post_translation_artifacts_id_seq,
  post_translation_chunks_id_seq, post_translation_texts_id_seq,
  posts_brands_classification_judgments_id_seq,
  people_brand_affiliation_evidence_id_seq,
  people_brand_affiliations_id_seq, personnel_discovery_runs_id_seq,
  products_id_seq, product_verification_proposals_id_seq,
  profile_movement_candidates_id_seq, rare_type_category_assignments_id_seq,
  rare_type_decision_attempts_id_seq,
  rare_type_decision_processing_cycles_id_seq, rare_type_decisions_id_seq,
  rare_type_search_daily_budgets_id_seq, rare_type_search_hits_id_seq,
  rare_type_search_runs_id_seq, search_queries_id_seq,
  socialaccount_socialaccount_id_seq, socialaccount_socialapp_id_seq,
  socialaccount_socialapp_sites_id_seq, socialaccount_socialtoken_id_seq,
  targeted_extraction_attempts_id_seq, targeted_extraction_states_id_seq,
  trend_narrative_demands_id_seq, trend_narrative_provider_calls_id_seq,
  trend_narrative_runs_id_seq, trend_narrative_visible_runs_id_seq, original_content_sources_id_seq,
  trend_narrative_subjects_id_seq, trend_narrative_versions_id_seq,
  twitter_list_memberships_id_seq, untracked_brand_promotion_evidence_id_seq
TO staging_refresh_reader;
```

RG5 migration0167 also creates three read-only views: `benchmark_observation_provenance`,
`benchmark_publication_dates` and `benchmark_endpoint_revisions`. They expose scalar
chart facts from existing records and are not copied as tables. Supported historical
sources may predate all three; the fully migrated target requires all three. The web
login receives only SELECT after exact-definition verification, while direct reads of
the underlying source documents remain denied. RG6 must replace these view dependencies
before retiring collection metadata.

G1 migrations 0059–0064 add sourced names, name evidence and professional text.
The refresh copies these with the existing people, account links and job claims,
and checks their counts. Both selected-name foreign keys remain valid. All ten
new G1 tables and their nine sequences are optional on an older source.

The refresh excludes and scrubs raw staff intakes, identity-correction audit
payloads, collection work and paid-request journals. It also excludes image
objects and attribution rows: a database snapshot does not copy the web service's
private persistent disk. Reimport the saved, reviewed image manifest separately
when staging needs a dossier with images. No production collection work is replayed.

After production reaches migration 0064, add the G1 grants above to the existing
`staging_refresh_reader` role. Keep the existing least-privilege rules; do not
grant row reads on excluded G1 tables. Run the guarded preflight again before
another refresh. The source remains read-only.

G2's seven editorial tables and two sequences are optional on an older source.
The refresh excludes and clears the whole editorial graph, including accepted
editions and hero pointers: their assessments, provider task IDs, spending
journals and stored assets belong to the source environment. This follows the
existing per-brand headline policy and prevents staging from resuming source
media jobs or serving source-only storage paths. Original posts remain copied.
After production has migration 0065, apply the listed G2 table `MAINTAIN` and
sequence `SELECT` grants before the next refresh; excluded tables never receive
row-read grants. This document does not authorize a live refresh or grant change.

The sequence `SELECT` grants both preserve copied sequence state and permit
`pg_dump`'s sequence locks; sequences do not need `MAINTAIN`. The excluded
tables receive `MAINTAIN` only, so the refresh role can lock their schema but
cannot read their rows.

Official-company discovery scans, account processing states, attempt journals,
budgets, list-write intents, provider blocks and encrypted owner credentials
are environment-local. All seven `official_company_*` tables are excluded and
scrubbed. Their tables and three generated-ID sequences are optional on an
older source. Canonical company/brand records and official-account links remain
in the copied catalog. After the discovery migrations are deployed, grant only
`MAINTAIN` on these tables and `SELECT` on their sequences as listed above;
never grant the refresh reader access to credential rows. Staging must provision
its own owner credentials and collection controls before performing any work.

Policy version 4 marks every relation and sequence introduced after the
production migration boundary at `0027` as optional on the source. This covers
the Stage 1 classification state, people/jobs/events/opportunities, targeted
extraction, headline demand, and split translation/synthesis migrations
`0028`–`0055`, including classification judgment history, event evidence, the
U18A topic/geopolitical/promotion catalogs and assignments, and the rare-type
feature. The rare-type copy set retains canonical `event_dossiers`,
`event_dossier_sources`, `event_dossier_claims`,
`rare_type_category_assignments`, and `posts_brands_products`; existing
`products` and `brand_discovery_candidates` remain copied. The prototype
release and evidence tables were retired by RG7 migration 0205. Exact
source/candidate counts protect the selected relations when present.

Rare-type search, gate, budget, run, hit, attempt, and processing-cycle rows
belong to one environment and are excluded and scrubbed. The same is true for
pending Product verification proposals and the profile-movement work queue.
`brand_discovery_candidate_tokens` and its evidence table are also excluded:
their evidence points to excluded search hits or profile movements, so copying
either table would retain claims without complete provenance or let cascade
cleanup erase only part of the copied domain graph. Canonical discovery
candidates themselves stay copied.

The official-job sync run and lease tables are excluded and
truncated because their active lease and diagnostic history belong to one
environment; the job listings themselves remain in the copied set. This allows
the staging-first release to refresh from the prior
production schema and then create those empty relations with Django migrations.
The source census omits validation counts only for optional relations that are
absent at that boundary. Candidate and active-database validation still count
the complete post-migration relation set.

`provider_batches` records provider work for one environment. It is excluded
and truncated together with `original_content_calls` and
`post_enrichment_states`; a refresh therefore cannot resume a production
batch or retain a call whose owning batch was discarded. It is optional on
sources preceding migration `0085_provider_batch_enrichment`, has no generated
ID sequence, and receives only the maintenance grant above when present.
`product_release_detection_states` is likewise environment-local processing
state: it is excluded and cleared rather than copied from production. It has no
generated sequence and is optional on sources predating its migration.

The repeatable-read source census calculates the exact idempotent seed effects
for pending migrations `core.0033_stage1c_frontier_organization_brands` and
`core.0049_rare_type_domain_records` from the same exported snapshot used by
the dump. It simulates their ordered `get_or_create` behavior for Brands,
Companies, Company links, and nonempty English display-name counts. Existing,
partially seeded, and fully seeded sources therefore each receive exact
source-dependent expectations; the shared Anthropic seed is counted only once
when both migrations are pending. A conflicting Company owner for an 0049
canonical Brand fails before dump work, matching the migration's own refusal.
Validators still require exact equality; there is no range or broad allowance.
For sources before the translation-table migrations, the source census counts
the nonempty existing account biography and company display-name columns that
those migrations copy. The candidate census still reads the resulting translation
tables and requires exact equality; absent old tables do not disable validation.

Before the full migration step, candidate processing runs
`prepare_refresh_references`. On a source predating `0124`, it migrates forward
through `0123` and loads the approved, hash-pinned measurement-unit catalogue.
This prepares the existing unit references before `0124` validates them; unknown
units still fail. Candidates already past `0124` skip this preparation. Published
migrations and their frozen seed lists remain unchanged.

Once those migrations are in production, apply the new grants above before the
next refresh; preflight then requires each present optional relation to have
its declared read or maintenance privilege.

Do not add default privileges. A new production table must fail the exhaustive
preflight until `config/staging_refresh.yaml`, this grant list, and the scrub or
copy decision are reviewed together. Before changing the `PUBLIC` schema ACL,
prove that the managed application login is still a member of the schema-owner
role; afterward, prove the application login retains `CREATE` and
`staging_refresh_reader` does not.

Build the external TLS URL locally without printing it, then set only
`STAGING_REFRESH_SOURCE_DATABASE_URL` on `pushinweight-staging-jobs` through the
Render Dashboard's Environment page. Its shape is:

```text
postgresql://staging_refresh_reader:<password>@dpg-d9koekqjobas73fvjqng-a.oregon-postgres.render.com:5432/pushinweight_shadow?sslmode=require
```

Never put the URL in a shell command, ticket, log, receipt, Blueprint, or local
environment file. `render-staging.yaml` declares exactly one `sync: false`
placeholder; `render.yaml` must remain free of it.

## Quiesce the staging work boundary

The staging database and broker are one work-state boundary. A queued envelope
from the old database must never run against the newly activated database.
Before every preflight or refresh:

1. Confirm `pushinweight-staging-harvest` still has the dormant
   `0 0 31 2 *` schedule and no manual Trigger Run is active.
2. Suspend `pushinweight-staging-headlines` in the Render Dashboard and wait
   until the service is fully stopped. Do not merely scale it while a task is
   finishing.
3. Suspend `pushinweight-staging-synthesis` and wait until it is fully stopped.
   The worker holds a PostgreSQL coordination lock for its full lifetime, so
   preflight will refuse an idle worker as well as one processing a demand.
4. From the staging web shell, purge the stage-owned broker. The broker has no
   production consumers or data, so clearing these exact queue-coordination
   keys cannot affect production:

```bash
celery -A project purge --force
python - <<'PY'
import os
import redis

from monitor.trend_narrative_queue import HEADLINE_WATERMARK_KEY

client = redis.Redis.from_url(os.environ["CELERY_BROKER_URL"])
keys = [HEADLINE_WATERMARK_KEY, "unacked", "unacked_index"]
keys.extend(client.scan_iter(match="trend-narratives*"))
deleted = client.delete(*keys) if keys else 0
print({"staging_broker_keys_deleted": deleted})
PY
```

The refresh command independently acquires the synthesis-worker coordination
lock, pings the staging broker, checks that no Celery worker responds, and
requires the `trend-narratives` queue, `unacked`
hash, `unacked_index` sorted set, every additional `trend-narratives*` key, and
latest-envelope watermark to be empty. Missing broker access or an unavailable
worker-state probe is a hard refusal. It checks twice: before dump work and
again immediately before activation. Never bypass this gate.

The command also acquires the same staging harvest-coordination advisory lock
used by `--staging-acceptance`, on the cluster administration database. It
holds that lock across the entire preflight or refresh, including activation,
so a manual harvester cannot start in the gap between the two broker checks.
The administration-database session survives termination and renaming of the
active staging database. `harvest_lock_unavailable` is a hard refusal; never
retry it until the active staging harvest or refresh has ended.

Expected refusal codes are `synthesis_lock_unavailable`,
`staging_headline_worker_active:<node>`,
`staging_headline_queue_not_empty`, and
`staging_headline_envelope_present`. Broker or worker inspection failure is
also a refusal, never permission to proceed.

## Preflight and refresh

Create a Render one-off job from `pushinweight-staging-jobs`
(`crn-dain9moae00c73f7d73g`) with `startCommand` set to
`./bin/refresh-staging-data preflight`. This checks service identity, connections,
roles, TLS, PostgreSQL 18, relation policy, free space, and existing lock guards.
Use the [Render one-off job API](https://render.com/docs/one-off-jobs); the job
inherits that service's latest successful build and environment. Keep the normal
`sync_job_sources` command and manual-only schedule unchanged. The jobs service
owns the staging broker connection required by the existing quiescence checks;
web services have neither refresh authority nor source credentials.

A successful preflight emits one secret-free JSON line with
`"status":"authorized"`. Any rejection is a stop condition. In particular,
do not work around an unclassified relation, source privilege, target identity,
tool-version, space, or shared-lock failure.

For an explicitly authorized refresh, create a separate one-off job on the same base service with this exact command and policy-derived confirmation:

```bash
./bin/refresh-staging-data refresh \
  --confirm 'REFRESH production/pushinweight_shadow -> staging/pushinweight_staging'
```

Success emits and stores one receipt containing the dump checksum, snapshot
time, source and candidate counts, scrub results, canonical name, recovery
name, and exact rollback confirmation. Copy the JSON receipt to the operation
record, but never create a tracked receipt file. The dump is removed in the
command's guaranteed cleanup path.

Restoring the candidate has a 60-minute timeout. The October 4 G1 rehearsal
exceeded the former 30-minute limit while rebuilding indexes from a 4.5 GB
source. That failed candidate was cleaned up and the serving staging database
remained unchanged. The longer bound retains the existing permission, capacity,
validation and cleanup checks; other command timeouts remain unchanged.

Activation revalidates the candidate under its isolated shadow name, disables
it again, and only then swaps names. It writes the paired active/recovery
receipt comments while the new canonical database still refuses connections;
enabling the canonical database is the final cutover action. This ordering
prevents web health checks or user traffic from racing validation or observing
an unreceipted database.

The dump explicitly includes only the `public` application schema. Operational
recovery schemas such as `account_user_about_backup` and
`account_geography_backup` remain production-only and never enter staging.
Restore uses `--clean --if-exists` against the newly created, non-serving
candidate so the archive replaces PostgreSQL's default empty `public` schema.

Immediately recover the same receipt from database metadata and rerun the
active census:

```bash
./bin/refresh-staging-data verify
```

The refresh is not accepted until `verify` returns the same receipt. Then run
this independent, read-only SQL census against the canonical staging database;
do not substitute estimates from `pg_stat_user_tables`:

```bash
psql "$DATABASE_URL" -X -v ON_ERROR_STOP=1 <<'SQL'
SELECT 'accounts' AS relation, count(*) AS rows FROM accounts
UNION ALL SELECT 'brand_discovery_candidates', count(*) FROM brand_discovery_candidates
UNION ALL SELECT 'brands', count(*) FROM brands
UNION ALL SELECT 'brands_companies', count(*) FROM brands_companies
UNION ALL SELECT 'companies', count(*) FROM companies
UNION ALL SELECT 'event_dossiers', count(*) FROM event_dossiers
UNION ALL SELECT 'event_dossier_claims', count(*) FROM event_dossier_claims
UNION ALL SELECT 'posts', count(*) FROM posts
UNION ALL SELECT 'posts_brands', count(*) FROM posts_brands
UNION ALL SELECT 'posts_brands_products', count(*) FROM posts_brands_products
UNION ALL SELECT 'posts_brands_classification_judgments', count(*) FROM posts_brands_classification_judgments
UNION ALL SELECT 'posts_brands_audience_topics', count(*) FROM posts_brands_audience_topics
UNION ALL SELECT 'posts_brands_geopolitical_modes', count(*) FROM posts_brands_geopolitical_modes
UNION ALL SELECT 'posts_untracked_brand_promotions', count(*) FROM posts_untracked_brand_promotions
UNION ALL SELECT 'untracked_brand_promotion_evidence', count(*) FROM untracked_brand_promotion_evidence
UNION ALL SELECT 'event_evidence', count(*) FROM event_evidence
UNION ALL SELECT 'products', count(*) FROM products
UNION ALL SELECT 'rare_type_category_assignments', count(*) FROM rare_type_category_assignments
ORDER BY relation;

SELECT max(created_at) AS latest_post_created_at FROM posts;

SELECT 'account_emailaddress' AS relation, count(*) AS rows FROM account_emailaddress
UNION ALL SELECT 'account_emailconfirmation', count(*) FROM account_emailconfirmation
UNION ALL SELECT 'auth_group', count(*) FROM auth_group
UNION ALL SELECT 'auth_group_permissions', count(*) FROM auth_group_permissions
UNION ALL SELECT 'auth_permission', count(*) FROM auth_permission
UNION ALL SELECT 'auth_user', count(*) FROM auth_user
UNION ALL SELECT 'auth_user_groups', count(*) FROM auth_user_groups
UNION ALL SELECT 'auth_user_user_permissions', count(*) FROM auth_user_user_permissions
UNION ALL SELECT 'original_content', count(*) FROM original_content
UNION ALL SELECT 'original_content_texts', count(*) FROM original_content_texts
UNION ALL SELECT 'original_content_sources', count(*) FROM original_content_sources
UNION ALL SELECT 'brand_discovery_candidate_token_evidence', count(*) FROM brand_discovery_candidate_token_evidence
UNION ALL SELECT 'brand_discovery_candidate_tokens', count(*) FROM brand_discovery_candidate_tokens
UNION ALL SELECT 'collection_runs:catalog', count(*) FROM collection_runs r JOIN collection_jobs j ON j.id = r.job_id WHERE j.purpose = 'catalog'
UNION ALL SELECT 'collection_scope_runs:catalog', count(*) FROM collection_scope_runs s JOIN collection_runs r ON r.id = s.run_id JOIN collection_jobs j ON j.id = r.job_id WHERE j.purpose = 'catalog'
UNION ALL SELECT 'collection_observations:catalog', count(*) FROM collection_observations o JOIN collection_runs r ON r.id = o.run_id JOIN collection_jobs j ON j.id = r.job_id WHERE j.purpose = 'catalog'
UNION ALL SELECT 'call_state', count(*) FROM call_state
UNION ALL SELECT 'django_session', count(*) FROM django_session
UNION ALL SELECT 'harvest_backlog_windows', count(*) FROM harvest_backlog_windows
UNION ALL SELECT 'official_company_account_states', count(*) FROM official_company_account_states
UNION ALL SELECT 'official_company_attempts', count(*) FROM official_company_attempts
UNION ALL SELECT 'official_company_budgets', count(*) FROM official_company_budgets
UNION ALL SELECT 'official_company_list_intents', count(*) FROM official_company_list_intents
UNION ALL SELECT 'official_company_owner_credentials', count(*) FROM official_company_owner_credentials
UNION ALL SELECT 'official_company_provider_states', count(*) FROM official_company_provider_states
UNION ALL SELECT 'official_company_scans', count(*) FROM official_company_scans
UNION ALL SELECT 'post_enrichment_states', count(*) FROM post_enrichment_states
UNION ALL SELECT 'post_synthesis_daily_budgets', count(*) FROM post_synthesis_daily_budgets
UNION ALL SELECT 'post_synthesis_demands', count(*) FROM post_synthesis_demands
UNION ALL SELECT 'post_synthesis_rate_limit_buckets', count(*) FROM post_synthesis_rate_limit_buckets
UNION ALL SELECT 'post_translation_chunks', count(*) FROM post_translation_chunks
UNION ALL SELECT 'product_verification_proposals', count(*) FROM product_verification_proposals
UNION ALL SELECT 'profile_movement_candidates', count(*) FROM profile_movement_candidates
UNION ALL SELECT 'rare_type_decision_attempts', count(*) FROM rare_type_decision_attempts
UNION ALL SELECT 'rare_type_decision_processing_cycles', count(*) FROM rare_type_decision_processing_cycles
UNION ALL SELECT 'rare_type_decisions', count(*) FROM rare_type_decisions
UNION ALL SELECT 'rare_type_search_daily_budgets', count(*) FROM rare_type_search_daily_budgets
UNION ALL SELECT 'rare_type_search_hits', count(*) FROM rare_type_search_hits
UNION ALL SELECT 'rare_type_search_runs', count(*) FROM rare_type_search_runs
UNION ALL SELECT 'socialaccount_socialaccount', count(*) FROM socialaccount_socialaccount
UNION ALL SELECT 'socialaccount_socialapp', count(*) FROM socialaccount_socialapp
UNION ALL SELECT 'socialaccount_socialapp_sites', count(*) FROM socialaccount_socialapp_sites
UNION ALL SELECT 'socialaccount_socialtoken', count(*) FROM socialaccount_socialtoken
UNION ALL SELECT 'trend_narrative_demands', count(*) FROM trend_narrative_demands
UNION ALL SELECT 'original_content_calls', count(*) FROM original_content_calls
UNION ALL SELECT 'provider_batches', count(*) FROM provider_batches
UNION ALL SELECT 'original_content_runs', count(*) FROM original_content_runs
UNION ALL SELECT 'original_content_selections', count(*) FROM original_content_selections
UNION ALL SELECT 'trend_narrative_work_slots', count(*) FROM trend_narrative_work_slots
UNION ALL SELECT 'twitter_list_memberships', count(*) FROM twitter_list_memberships
UNION ALL SELECT 'twitter_list_sync_state', count(*) FROM twitter_list_sync_state
UNION ALL SELECT '_applied_config_snapshot', count(*) FROM _applied_config_snapshot
ORDER BY relation;

SELECT window_days, count(*) AS current_rows
FROM trend_narratives
WHERE is_current
GROUP BY window_days
HAVING count(*) > 1;

SELECT conname
FROM pg_constraint c
JOIN pg_namespace n ON n.oid = c.connamespace
WHERE n.nspname = 'public' AND c.contype = 'f' AND NOT c.convalidated;

SELECT domain, name FROM django_site WHERE id = 1;
SQL

python - <<'PY'
import os

import psycopg

from scripts.database_lock import admin_connection_parameters

parameters = admin_connection_parameters(os.environ["DATABASE_URL"])
with psycopg.connect(**parameters) as connection, connection.cursor() as cursor:
    cursor.execute(
        "SELECT datname, datallowconn FROM pg_database "
        "WHERE datname LIKE 'pushinweight_staging_recovery_%' ORDER BY datname"
    )
    for row in cursor:
        print(*row)
PY

find /tmp "$PWD/.staging-refresh" -maxdepth 1 -type f \
  -name 'staging-refresh-*.dump' -print 2>/dev/null
```

Record the exact counts and latest timestamp next to the receipt. The census
must include the copied classification-judgment and event-evidence tables
introduced through migration 0043, the rare-type domain relations through
0055, and the HF catalog relations in 0045_hf_catalog_observations. Every
scrub count listed above must be zero; both
invariant queries must return no rows; the site must be
`pushinweight-staging-web.onrender.com` / `Pushin Weight Staging`; the
receipt-named recovery must have `datallowconn = f`; and the dump search must
be empty. Compare product counts and the latest timestamp to the receipt, not
to an earlier observation of production.

Only after `verify` and the independent zero-state census both pass may the
staging headline worker be resumed. Resume the synthesis worker only after its
provider-call flag and lane budget have passed the staged activation gate.
The staging harvester remains dormant; each later acceptance run is a separate
intentional Render Trigger Run.

## Rollback

Use only the recovery database named by the active receipt. The command
refuses a guessed, enabled, unmarked, ambiguous, or receipt-mismatched name.

```bash
./bin/refresh-staging-data rollback \
  --recovery pushinweight_staging_recovery_YYYYMMDDtHHMMSSz \
  --confirm 'ROLLBACK staging/pushinweight_staging_recovery_YYYYMMDDtHHMMSSz -> staging/pushinweight_staging'
./bin/refresh-staging-data verify
```

Rollback preserves the displaced database as a newly named, disabled recovery
and writes a new paired receipt. Never drop either side while diagnosing a
partial cutover.

## Pruning

Policy retains the newest marked recovery. Prune only an older exact name from
its own receipt:

```bash
./bin/refresh-staging-data prune \
  --recovery pushinweight_staging_recovery_YYYYMMDDtHHMMSSz \
  --confirm 'PRUNE staging/pushinweight_staging_recovery_YYYYMMDDtHHMMSSz'
```

The command refuses the canonical database, active candidates, retained
recoveries, legacy unmarked databases, and prefix-only impostors. Review legacy
unmarked databases manually; this mechanism intentionally never drops them.

## Interrupted operations

- Before either rename, the canonical staging database is re-enabled and the
  shadow is retained or safely removed by its exact marker.
- After either rename, the state machine attempts to restore the original
  canonical and returns `*_failed_repaired` with one enabled canonical.
- `*_manual_recovery_required` lists the exact canonical, incoming, and
  displaced database states. Stop all lifecycle commands, preserve every
  database, and inspect those names through the production database's
  `postgres` administration database before taking manual action.
- `cluster_lock_unavailable` means a deploy migration or another lifecycle
  command owns the cluster. Retry after that owner finishes; do not bypass the
  lock.
- A stale mechanism-owned dump older than 24 hours is removed by the next
  command initialization. Unrelated files and unmarked databases are ignored.

## Reader rotation and revocation

Rotate with `\password staging_refresh_reader` in an interactive production
owner session. Update the one staging secret through Render without displaying
it, redeploy staging, and require `preflight` to pass. Existing refresh
connections may finish; new connections immediately use the new password.

To revoke the mechanism, remove the one staging environment value, redeploy,
and then run:

```sql
ALTER ROLE staging_refresh_reader NOLOGIN;
```

Do not revoke or rotate the production application credential as part of this
procedure.

Collection refresh policy: Products and numeric evidence are copied. Shared `collection_runs` and `collection_observations` counts include only runs whose job has `purpose=metric`; schema-aware source inspection also accepts the retained legacy run-purpose column in older snapshots. Executable job definitions are copied with `state=paused`, no due/retry date and no active claim. Inactive archival/direct receipt jobs remain completed and non-dispatchable. Attempt/success pointers to retained numeric runs survive;
pointers to excluded catalog/content runs are cleared before deletion. Catalog and
content observations, scope progress and runs are deleted
in foreign-key order inside the non-serving candidate transaction, preserving
numeric rows and shared sequence positions. Candidate validation requires zero
catalog/content rows and no job runtime intent before activation. Product metadata pointers remain source evidence;
they do not imply the original catalog observations exist in staging.

Before migration `0089_job_owned_run_instructions` makes jobs mandatory, the restored non-serving candidate removes excluded catalog/content runtime rows. Retained jobless numeric runs receive inactive archival jobs; their exact count is calculated from that snapshot, including older-process writes after its migration marker. A retained running numeric attempt fails refresh explicitly. The refresh never invents its completion time or changes production rows. Matching PostgreSQL dump/restore client versions are required.

For a pre-0080 source, only the two known numeric table aliases map to canonical
count names. The three old HF ledgers remain excluded from dump data; their
schema is migrated in the candidate. Unknown tables/views remain rejected.
Current source grants above apply after 0080; reapply SELECT grants and revoke
MAINTAIN on `collection_scope_runs` after its rename, before refresh preflight.
A source reader now temporarily reads catalog payloads within shared tables for
the private non-serving snapshot. Those rows must be scrubbed before activation;
the mechanism does not run the collector or resume source work.

The public-schema dump explicitly includes the `pg_trgm` extension required by
the editorial search indexes. Selecting `--schema=public` alone omits that
definition; restoration needs it before migrations run. See the
[PostgreSQL pg_dump documentation](https://www.postgresql.org/docs/18/app-pgdump.html).

## Benchmark evidence and provider-neutral accounts

The candidate policy through 0067 copies all fifteen benchmark taxonomy and
measurement tables listed in the SELECT grants above. Collection runs are durable
provenance referenced by observations, not a work queue to resume. Copied contracts
and provider metadata contain no credentials; source writers reject secret fields.
The three new integer sequences are copied. These relations and sequences remain
optional on pre-migration sources and are required in the migrated candidate.

Fourteen new tables receive exact source/candidate count checks when present on
the source. `data_sources` is excluded from that count comparison because migration
0066 may add the X/HF registry rows. Account/source foreign keys and the exhaustive
table/sequence checks remain enforced. Candidate validation requires account_key,
data_source_id and external_identifier on accounts and author_account_key on posts;
native X author_id columns remain available for compatibility.

Collection activation remains disabled by default. A refresh is not authorization
to enable benchmark schedules or serving. These candidate policy/grant instructions
have not been applied to a live database by the benchmark implementation task.

## Rolling 30-day window & deterministic grants (policy v5)

To keep `pushinweight_staging` flat at ~10–12 GB on a `1c-2g` / `50 GB` Postgres
instance (suspended at rest between rehearsals) while mirroring 100% of production's
catalogs, brands, accounts, people, companies, products, benchmarks, events,
dossiers, and job listings:

- **Deterministic source grants:** generate idempotent PostgreSQL 18 SQL directly
  from `config/staging_refresh.yaml` (no credentials or DB URLs required):
  ```bash
  python -m scripts.staging_refresh render-grants
  ```
  Apply the emitted SQL as the owner role on `pushinweight-db-shadow`. It revokes
  `TEMPORARY` and `CREATE`, sets `default_transaction_read_only = on`, and grants
  only `SELECT` on `copied_tables` / `sequences` and `MAINTAIN` on `excluded_tables`.
- **Short-lived production snapshot & binary streaming:** `refresh` opens a single
  `REPEATABLE READ READ ONLY` exported snapshot on `pushinweight-db-shadow` only
  for `pg_dump` (schema + full catalogs), `pg_restore --section=pre-data`, chunked
  `COPY BINARY` streaming of the last 30 days of `posts` (plus 1-hop quoted parents
  and curated `CHECK`-constrained post links) + 24 post-owned child tables + metric
  collection closure + referenced `collection_evidence_archives`, and sequence
  state capture — then immediately rolls back the production snapshot and releases
  production `cluster_lock` (`8675309`) before `--section=data`, `setval()`,
  nullable-FK cleanup, and `--section=post-data`.
- **Rotated staging target roles:** `config/staging_refresh.yaml` authorizes
  Render-managed rotated staging login roles via `target.login_roles` (currently
  `pushinweight_staging` and `pushinweight_staging_20261026`).
- **Post-verify materialized views:** `materialization_state` remains scrubbed
  through `validate()` and `verify()`. After `verify` succeeds, populate the active
  staging materialized projections:
  ```bash
  python manage.py refresh_materializations
  ```
