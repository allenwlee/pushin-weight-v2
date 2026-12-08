# Render Action Log

Append-only record of non-deploy Render infrastructure changes (suspensions,
resumes, ad-hoc resource creations, deletions, and plan or storage changes).
Never edit past entries; append corrections as new entries.

- **Main Render topology and runbook:** [`render.md`](render.md)
- **Harvest cron pauses/outages:** record separately in
  [`docs/operations/pause-and-resume-harvest-cron.md`](../operations/pause-and-resume-harvest-cron.md)
  with skipped tick windows and coverage reconciliation.
- **Time zone:** JST (`UTC+9`) with UTC preserved alongside for Render log correlation.

---

## 2026-12-08 11:34 JST (`2026-12-08 02:34 UTC`) — Reversible suspension of 16 Render resources

- **Authorization:** Explicit owner instruction (`/compound-engineering:lfg 1 asap`)
  following the `2026-12-08` 38-resource audit
  ([`2026-12-08-123500-render-resource-audit.md`](2026-12-08-123500-render-resource-audit.md)).
- **Scope boundary:** Reversible suspensions only; zero resources deleted and
  zero data removed. All 13 core production resources remained active and
  untouched.
- **Method:** Render REST API `POST /v1/services/{id}/suspend` (HTTP 202) for
  web services, background workers, and cron jobs; `render postgres suspend --confirm`
  for PostgreSQL instances; `render keyvalues suspend --confirm` for Key Value.

### Resources suspended (16 — all verified `suspended` via `render services -o json`)

| Group | Resource | ID | Type / Plan | Reason |
|---|---|---|---|---|
| Orphan | `pw-official-queue-resume-20261119` | `srv-dbv5d4psrm7s73bfmdvg` | Worker / Starter | Running `sleep 2147483647` since `2026-11-28`; 0 log lines |
| Orphan | `pw-official-ingest-stage-20261120` | `srv-dc05gtt9fdbs73cjtom0` | Web / Starter | Disposable staging web untouched since `2026-11-26`; 0 log lines |
| Orphan | `pushinweight-save-person-job-staging-20261109` | `dpg-dbona93m8hqs73ef70mg-a` | Postgres / `basic_256mb` + 5 GB | Disposable staging DB untouched since `2026-11-09`; 0 app connections; data preserved on disk |
| Orphan | `xbackfiller-db` | `dpg-dbfemu2vcj2c73fsafe0-a` | Postgres / `basic_1gb` + 20 GB | 0 app connections; latest `collection_runs.updated_at` was `2026-11-04 20:03 JST`; data preserved on disk pending backup/delete decision |
| Crash loop | `pushinweight-graphics-a` | `srv-dbonqbnf3r2c73bpf660` | Worker / Starter | >1 crash/s (`ValueError: used facts require saved source citations` and `ValueError: Invalid request packet`) on stuck `graphics-package` runs |
| Crash loop | `pushinweight-graphics-b` | `srv-dbonqbnf3r2c73bpf670` | Worker / Starter | Same crash loop as `pushinweight-graphics-a` |
| Crash loop | `pushinweight-graphics-review` | `srv-dbonqbnf3r2c73bpf66g` | Worker / Starter | >1 crash/s (`ValueError: Request template exceeds limit`) on stuck `graphics-package` runs |
| Crash loop | `pushinweight-staging-graphics-review` | `srv-dbonbm7f3r2c73bo0lgg` | Worker / Starter | Same review crash loop on staging |
| Staging (idle) | `pushinweight-staging-web` | `srv-d9vb8t49v7es738lf2ng` | Web / Starter + 1 GB disk | 1,000/1,000 recent log lines were Render healthchecks (`0` real requests); persistent disk `g1-staff-media-staging` preserved |
| Staging (idle) | `pushinweight-staging-headlines` | `srv-da7vrdqd0e5s739uvcsg` | Worker / Starter | 0 log lines in 24h |
| Staging (idle) | `pushinweight-staging-enrichment` | `srv-dbftg9ec6qcc73dkgm1g` | Worker / Starter | 0 log lines in 24h |
| Staging (idle) | `pushinweight-staging-graphics-a` | `srv-dbonbm7f3r2c73bo0lg0` | Worker / Starter | 0 log lines in 24h |
| Staging (idle) | `pushinweight-staging-graphics-b` | `srv-dbonbm7f3r2c73bo0lh0` | Worker / Starter | 0 log lines in 24h |
| Staging (idle) | `pushinweight-staging-jobs` | `crn-dain9moae00c73f7d73g` | Cron / Starter | Dormant `0 0 31 2 *` cron suspended between rehearsals |
| Staging (idle) | `pushinweight-staging-db` | `dpg-d9vb8ds9v7es738lepsg-a` | Postgres / `basic_256mb` + 20 GB | 0 active connections (1 idle connection from `2026-12-03`); 11 GB data preserved on disk |
| Staging (idle) | `pushinweight-staging-headlines-broker` | `red-da7vqpqd0e5s739uu4ug` | Key Value / Starter | Suspended alongside the staging workers |

### Post-action verification (`2026-12-08 11:34 JST`)

- **Resource state diff:** 0 mismatches across all 38 workspace resources (15 active/available = 13 core production + 2 free-tier datastores; 23 suspended).
- **Production web:** `GET https://pushinweight-web.onrender.com/accounts/login/` returned `HTTP 200`.
- **Production DB (`pushinweight-db-shadow`):** healthy (`21` total connections: `4` active, `6` idle).
- **Graphics crash loop stopped:** `pushinweight-graphics-a` final log entry was `2026-12-08 11:33:59 JST` (`02:33:59 UTC`).
- **Estimated compute savings:** ~\$119/mo compute stopped immediately (~\$39/mo orphans + \$28/mo crash-looping graphics workers + ~\$52/mo idle staging).

### Open follow-ups (not yet authorized)

- Decide whether to take a local `pg_dump` of `xbackfiller-db` and permanently delete the 4 paid orphan resources plus free DB `dpg-dc05dj6c6qcc73b67rc0-a` (would also remove ~\$7.50/mo in orphan Postgres disk storage).
- Fix the three `graphics-package` `ValueError` bugs before resuming `pushinweight-graphics-*`.
- Decide on `scrolls-db` (`dpg-d5o829q4d50c73c4f230-a`, suspended, 15 GB disk) after checking whether suspended DB disk storage appears on the Render invoice.
