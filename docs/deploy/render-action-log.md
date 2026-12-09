# Render Action Log

Chronological record of non-deploy Render infrastructure mutations, one-off operational jobs, and suspension/resumption cycles. All dates use JST (UTC+9) with UTC alongside.

## 2026-12-08 to 2026-12-09 (JST) — Repeatable 30-Day Rolling Staging DB Refresh & Dec 5–6 Production Backfill

- **Authorization:** Owner-authorized staging DB resize (`1c-2g` / `50 GB`), live 30-day rolling staging refresh (`feat/repeatable-30d-staging-refresh`), post-refresh verification, and full staging re-suspension at rest; plus owner-authorized Dec 5–6 production X backfill resume (`"resume now"` at `2026-12-08 22:40 JST`).
- **Scope & Invariant:** Zero interruption to production `pushinweight-web`, `pushinweight-harvest` (`*/15 * * * *`), `pushinweight-enrichment`, or `pushinweight-db-shadow`.

### 1. Staging DB Resize, Refresh, Verification & Re-Suspension

- **Resources mutated:**
  - `pushinweight-staging-db` (`dpg-d9vb8ds9v7es738lepsg-a`): Resumed, resized via Render API to `1c-2g` / `50 GB` disk (aligned in `render-staging.yaml`), resumed after peer Pulse session finished, and re-suspended at `2026-12-09 09:37 JST` (`2026-12-09T00:37Z`, `HTTP 202`, read-back `suspended`).
  - `pushinweight-staging-headlines-broker` (`red-da7vqpqd0e5s739uu4ug`): Resumed for refresh quiescence checks and re-suspended at `2026-12-09 09:37 JST` (`2026-12-09T00:37Z`, `HTTP 202`, read-back `suspended`).
  - `pushinweight-staging-jobs` (`crn-dain9moae00c73f7d73g`): Resumed, deployed on `staging` through `5ed7812a` (`dep-dcc6p5k0916s73cp2cu0`), ran staging refresh & verification jobs, and re-suspended at `2026-12-09 09:37 JST` (`2026-12-09T00:37Z`, `HTTP 202`, read-back `suspended`).
  - `pushinweight-staging-web` (`srv-d9vb8t49v7es738lf2ng`): Resumed at `2026-12-09 09:28 JST` (`2026-12-09T00:28Z`), deployed `5ed7812a` (`dep-dcca1dr0olms73bl69eg`, `live`, verified `HTTP 200` on `/accounts/login/`), and re-suspended at `2026-12-09 09:37 JST` (`2026-12-09T00:37Z`, `HTTP 202`, read-back `suspended`).
  - `pushinweight-staging-harvest` (`crn-da7vrdqd0e5s739uvcs0`): Resumed at `2026-12-09 09:28 JST` (`2026-12-09T00:28Z`), deployed `5ed7812a` (`dep-dcca1h575k9s738fn3t0`, `live`), ran bounded B1 acceptance job `job-dcca3968bjmc73du39d0`, and re-suspended at `2026-12-09 09:37 JST` (`2026-12-09T00:37Z`, `HTTP 202`, read-back `suspended`).
  - `pushinweight-db-shadow` (`dpg-d9koekqjobas73fvjqng-a`): Read-only `staging_refresh_reader` grants applied via generated SQL; zero production data mutation.
- **One-off jobs on `pushinweight-staging-jobs` (`crn-dain9moae00c73f7d73g`):**
  - `job-dcbvcok0916s73e6ud3g` (`preflight`, canceled during query optimization → fixed in `222c7c8c`).
  - `job-dcc0145g1s2s73atmhc0` (`preflight`, failed/timed out before pinned-post & extra-post optimizations → fixed in `eeb8f39f`, `307ffa88`).
  - `job-dcc0cftg1s2s73aum320` (`preflight` on `307ffa88`, **succeeded**, `status: authorized`, `source_database_bytes: 42948572863`).
  - `job-dcc0vmmk1f9s73f6bji0` (`refresh`, failed immediately on confirmation syntax typo).
  - `job-dcc175t9fdbs73d7n860` (`refresh`, failed immediately while DB was suspended by peer session).
  - `job-dcc1a0tg1s2s73b0umjg` (`refresh` on `307ffa88`, failed on 10m `STREAM_STATEMENT_TIMEOUT_MS` during `posts` COPY → raised to 30m + keepalives in `417bdf3a`).
  - `job-dcc2g5m8bjmc73anvong` (`refresh` on `417bdf3a`, passed streaming & `post_data`, failed on PG 18 `pg_restore` view AST rewrite → fixed with `reinstall_benchmark_views()` in `4df18f1e`).
  - `job-dcc56pu7bikc73e3b7hg` (`refresh` on `4df18f1e`, passed through `serving_grants_done`, failed at `validate()` on `trend_narrative_subject_labels` scrub cascade parity → fixed in `5ed7812a`).
  - `job-dcc6psu7bikc73e8egc0` (`refresh` on `5ed7812a`, `2026-12-09 05:47:47–06:57:21 JST` / `2026-12-08T20:47:47Z–21:57:21Z`, **succeeded**, `"status": "complete"`): cut over `pushinweight_staging` (`15 GB`, `646,909` 30-day posts, `780,262` `posts_brands`, `1,752` brands, `319,199` accounts, `16,929` people, `528` `trend_narrative_subject_labels`, `0` `auth_user`, `0` invalid FKs, `0s` latest-post lag) and retained prior staging DB as `pushinweight_staging_recovery_20261208t215650z` (`11 GB`).
  - `job-dcc7scp5efls73amv40g` (`verify` + `refresh_materializations` on `5ed7812a`, `2026-12-09 07:01:23–07:03:36 JST` / `2026-12-08T22:01:23Z–22:03:36Z`, **succeeded**): verified receipt parity and refreshed `home_brand_time_counts` (`82,691` rows), `each_brand_post_facts` (`727,187` rows), and `home_post_classification_facts` (`646,901` rows).
- **One-off job on `pushinweight-staging-harvest` (`crn-da7vrdqd0e5s739uvcs0`):**
  - `job-dcca3968bjmc73du39d0` (`python manage.py run_cycle --staging-acceptance B1 --json`, `2026-12-09 09:32:36–09:35:18 JST` / `2026-12-09T00:32:36Z–00:35:18Z`, **succeeded**): `status: completed`, `n_results: 5`, `n_inserted: 4`, `n_attributed: 4`, `n_persist_failed: 0`, `error_count: 0`.
- **Post-action verification (`2026-12-09 09:37 JST` / `2026-12-09T00:37Z`):**
  - `render services -o json` live read-back confirmed **0 mismatches**: all staging services (`web`, `harvest`, `jobs`, `enrichment`, `graphics-*`, `headlines`, `synthesis`), `pushinweight-staging-headlines-broker`, and `pushinweight-staging-db` (`1c-2g` / `50 GB`) are `suspended`; all production services and `pushinweight-db-shadow` remain active.
  - `https://pushinweight-web.onrender.com/accounts/login/` returned `HTTP 200`.

### 2. Dec 5–6 Production X Backfill One-Off Jobs on `pushinweight-harvest` (`crn-d9gv94o4n6ts739tqaug`)

- `job-dcbuk27lk1mc73fog520` (`dec05-06-20261208-bc-fast`, completed Window 1 + 7/15 routes of Window 2, stopped on `StaleClaim` at `2026-12-08 21:15:52 JST` / `12:15:52Z`).
- `job-dcc0ege1egvs73f6k5og` (failed on `month_immutable_saved_manifest_changed`).
- `job-dcc0hd61egvs73f6ooa0` (canceled immediately due to shell quoting error).
- `job-dcc0hik0916s73ea1jf0` (started `2026-12-08 22:40:30 JST` / `13:40:30Z`, on-demand credentials only, completed `dec05-06-20261208-w2-rem`, running `dec05-06-20261208-w3-14`; handed off to a dedicated session via `ce-handoff`).
- **Open follow-ups:** None irreversible. Staging recovery database `pushinweight_staging_recovery_20261208t215650z` (`11 GB`) is retained by lifecycle policy (`retained_recoveries: 1`) and can be pruned or rolled back on demand via `scripts.staging_refresh`.
