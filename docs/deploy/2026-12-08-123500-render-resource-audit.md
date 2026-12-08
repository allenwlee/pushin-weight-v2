# Render Resource and Efficiency Audit — 2026-12-08

- **Checked at:** `2026-12-08 11:18–11:34 JST` (`2026-12-08 02:18–02:34 UTC`)
- **Workspace:** `tea-d5o7n0mr433s73fubbmg` (`My Workspace`)
- **Repository revision at check:** `origin/main` `61da4b9c`
- **Related docs:** [`render.md`](render.md) (live runbook and inventory), [`render-action-log.md`](render-action-log.md) (16 suspensions executed at `11:34 JST`)

## Plain-English Summary

Before changing the worker topology to fix hourly TrendNarrative publication,
we audited all **38 resources** in the Render workspace. Before today's cleanup,
estimated list spend was **~\$278/mo** (excluding the Render Workspace base
fee), of which **~\$112/mo** was pure non-production waste (forgotten one-off
staging/backfill resources and an idle 24/7 shared staging fleet) and another
**\$28/mo** was spent on three crash-looping production graphics workers plus a
98.7%-idle synthesis worker—while `pushinweight-headlines` (512 MiB Starter) was
suffocating under four shared workloads with 500+ restarts and 500+ timeouts in
24 hours.

At `2026-12-08 11:34 JST`, we reversibly suspended 16 unused or crash-looping
resources (~\$119/mo compute stopped immediately, zero data deleted), leaving
the 13 core production services healthy. Reallocating a small slice of those
savings solves the worker bottleneck cleanly without increasing net monthly
spend.

---

## Published Render List Pricing Reference (checked 2026-12-08)

*List rates verified from Render pricing documentation on `2026-12-08`; confirm
actual line items against your monthly Render invoice.*

| Resource tier | Specs | Published list rate | Notes |
|---|---|---:|---|
| Web / Worker `starter` | 0.5 CPU, 512 MB RAM | \$7/mo | Always-on, prorated by second |
| Web / Worker `standard` | 1 CPU, 2 GB RAM | \$25/mo | Always-on, prorated by second |
| Cron Job `starter` | 0.5 CPU, 512 MB RAM | \$1/mo min, prorated active runtime | Up to ~\$7/mo if running continuously |
| Key Value `free` | 25 MB RAM | \$0/mo | Non-persistent |
| Key Value `starter` | 256 MB RAM | \$10/mo | Persistent |
| Postgres `free` | 256 MB RAM | \$0/mo | Expires after 30 days |
| Postgres `basic_256mb` | 0.1 CPU, 256 MB RAM | \$6/mo + \$0.30/GB/mo disk | Compute stops when suspended; data stays on disk |
| Postgres `basic_1gb` | 0.5 CPU, 1 GB RAM | \$19/mo + \$0.30/GB/mo disk | Compute stops when suspended |
| Postgres `1c-2g` | 1 CPU, 2 GB RAM | \$40/mo + \$0.30/GB/mo disk | Production DB tier |
| Workspace plan | Hobby / Pro / Scale | \$0 / \$25 / \$499/mo | Excluded from per-resource totals below |

---

## Pre-Cleanup Snapshot (38 Resources, `11:18 JST`)

| Bucket | Count | Pre-cleanup Est. \$/mo | Post-`11:34 JST` Compute Est. \$/mo | Summary |
|---|---:|---:|---:|---|
| Core production (kept active) | 13 | ~\$145/mo | ~\$145/mo | Web, DB (`1c-2g` + 70 GB), 2 KVs, 3 workers, 6 crons |
| Production graphics workers (suspended) | 3 | \$21/mo | \$0/mo | All 3 were in infinite crash loops (>1 crash/s each) |
| Orphaned one-off resources | 5 | ~\$46.50/mo | \$0 compute *(~\$7.50 disk)* | 4 paid suspended; 1 free DB left untouched |
| Shared staging fleet (active before cleanup) | 9 | ~\$65+/mo | \$0 compute *(~\$6.25 disk)* | All 9 suspended at `11:34 JST` (2 staging services were already suspended) |
| Already suspended (`pushinweight` legacy + `scrolls`) | 8 | \$0 compute | \$0 compute *(check `scrolls-db` 15 GB disk)* | Legacy `worker`/`beat`, `staging-synthesis`, `staging-harvest`, and `scrolls` |
| **Total** | **38** | **~\$278/mo** | **~\$159/mo** *(incl. suspended DB disk)* | **~\$119/mo compute stopped immediately** |

---

## Observed Production Utilization and Findings

### 1. Database (`pushinweight-db-shadow`, `dpg-d9koekqjobas73fvjqng-a`, `1c-2g` + 70 GB, ~\$61/mo)
- **Disk:** `40 GB` used of `70 GB` provisioned (57% full).
- **Connections & locks:** `22 / 103` connections (`4` active, `5` idle before cleanup; `21` after), `0` deadlocks.
- **Memory pressure:** Buffer cache hit ratio was **`88.05%`** with **`144,590` temp files (`2,649 GB` temp spill)**—indicating 2 GB RAM is tight for heavy analytical / materialization scans (`pushinweight-home-counts` hit an `OperationalError` on `home.brand_time_counts.v1` at `2026-12-08 10:32 JST`).
- **Largest tables (top 12 of 40 GB):**
  - `posts` (7,425 MB, 1.26M rows)
  - `collection_evidence_archives` (4,738 MB, 820k rows)
  - `posts_brands_classification_judgments` (4,546 MB, 3.75M rows)
  - `collection_observations` (4,397 MB, 4.43M rows)
  - `collection_scope_runs` (2,075 MB, 2.13M rows)
  - `original_content_calls` (2,046 MB, 78k rows — mostly stored raw JSON prompts/responses)
  - `post_translation_texts` (1,336 MB, 1.85M rows)
  - `account_profile_snapshots` (1,204 MB, 425k rows)
  - `original_content_runs` (1,197 MB, 8.3k rows — full JSON snapshots per run)
  - `posts_brands_classification_states` (758 MB), `post_translation_artifacts` (724 MB), `collection_observation_inputs` (709 MB).

### 2. Workers (`starter`, 512 MiB each)
- **`pushinweight-enrichment` (`srv-dbfvnouc6qcc73drsfdg`, \$7/mo):** Healthy and well-utilized (~110 batches/hr, 0 errors, 0 OOMs).
- **`pushinweight-headlines` (`srv-d9ufj4e417fc73d93g20`, \$7/mo):** **Severely overloaded.** Four unrelated subsystems share its `trend-narratives` queue (`chatter_stage`, `acquire_product_release` / `recover_due_product_releases`, editorial/picture tasks, and TrendNarrative; see `project/settings.py:296-305`). Observed in the last 24h:
  - **500+ Render instance restarts** (restarting every 1–5 minutes immediately after picking up `chatter_stage`).
  - **500+ `TimeLimitExceeded(120)` + 167 `SIGKILL`s** from `recover_due_product_releases` hitting the 120s hard cap and raising `TransactionManagementError` inside `core/product_release_acquisition.py:612, 644, 832`.
- **`pushinweight-synthesis` (`srv-dao7hrjtqb8s73e7c3g0`, \$7/mo):** **98.7% idle.** Handled `283` calls across 8 hours in the last 24h (~19 minutes active runtime/day) and logged `CommandError: synthesis_lock_unavailable` restart loops during deploys.
- **`pushinweight-graphics-a/b/review` (\$21/mo total, suspended `11:34 JST`):** All three were burning 100% of their time in tight crash loops (>1 crash/s each) on stuck `graphics-package` runs from Dec 4–7 (`7765`, `7831–7833`, `8186–8188`):
  - `graphics_publication.py:116`: `ValueError: used facts require saved source citations`
  - `graphics_generation.py:273`: `ValueError: Request template exceeds limit`
  - `graphics_generation.py:386`: `ValueError: Invalid request packet`
  Even when healthy, 3 dedicated always-on Starter containers are over-provisioned for the observed volume (3 runs created on Dec 7).

### 3. Web and Key Value Stores
- **`pushinweight-web` (`srv-d9go2breo5us73cg6vqg`, \$7/mo):** Right-sized and healthy (~4.7 non-healthcheck req/min, `WEB_CONCURRENCY=2`, 0 errors/OOMs).
- **`pushinweight-headlines-broker` (`red-d9u4mie417fc73fo5kk0`, \$10/mo):** Active Celery broker.
- **`pushinweight-prepared-readers` (`red-dc8l2rdg1s2s73aanua0`, \$10/mo):** Populated every 15 minutes by `pushinweight-home-counts`, but `project/settings.py:263-264` defaults `PREPARED_READER_HOME_ENABLED=False` and `PREPARED_READER_GENERAL_ENABLED=False` and `render.yaml` does not set them `True`. Verify Render dashboard env overrides on `pushinweight-web` to confirm whether this cache is actively read.

### 4. Cron Jobs (6 active production crons)
- **`pushinweight-harvest` (`*/15 * * * *`, ~\$6.50–7/mo):** Runs **12.8–15.5 min** per tick (~90–95% wall-clock duty cycle), occasionally touching the next 15-minute boundary.
- **`pushinweight-home-counts` (`7,22,37,52 * * * *`, ~\$2–3/mo):** Runs 2–9.5 min per tick; occasional `OperationalError` on `home.brand_time_counts.v1`.
- **`pushinweight-provider-announcements` (`*/15 * * * *`, ~\$1/mo):** ~30s per tick, 0 errors.
- **`pushinweight-finance-trend-summary` (`10 * * * *`, ~\$1/mo):** ~40s/hr just to enqueue 1 Celery task.
- **`pushinweight-benchmark` (`0 * * * *`, ~\$1/mo):** ~1.5 min/hr, 0 errors. **Not declared in `render.yaml`** (managed out-of-band via Render API).
- **`pushinweight-jobs` (`17 */6 * * *`, ~\$1/mo):** Failing every run (`Exit 1`) on `qwen: failed (0 observed) — refusing untrusted recruiting URL`.

### 5. Build-Minute and Deploy-Churn Waste
- **13 production services** auto-deploy on every push to `main`. Doc-only commit `61da4b9c` (`2026-12-08 11:14 JST`) lacked `[skip render]` and rebuilt/restarted all 13 services.
- **4 production services** (`pushinweight-graphics-a`, `pushinweight-graphics-b`, `pushinweight-graphics-review`, `pushinweight-finance-trend-summary`) declare `buildCommand: pip install -e '.[dev]'` in `render.yaml`, installing `pytest`, `ruff`, `debugpy`, `docker`, and `flask` on every production deploy.

---

## Open Architectural Options (Not Yet Selected by Owner)

These options are recorded for the next decision step and do not authorize
changes on their own:

1. **Option A — Run Finance Trend Summary directly in its cron + isolate Chatter:**
   - Execute hourly Finance Trend Summary through publication inside `pushinweight-finance-trend-summary` cron (removing its dependency on `pushinweight-headlines`, ~\$1–2/mo total).
   - Fix `recover_due_product_releases` (`TransactionManagementError` + 120s timeout), and either isolate Chatter's memory growth or give Chatter a `standard` (2 GB, \$25/mo) worker funded from today's ~\$119/mo savings.
2. **Option B — Consolidate low-duty workers into fewer right-sized workers:**
   - Consolidate the 3 graphics workers (after fixing crash loops), 1.3%-duty synthesis worker, and overloaded headlines worker into fewer `standard` (2 GB) workers split cleanly between heavy-memory jobs (Chatter) and fast/bounded tasks.
3. **Hygiene follow-ups (compatible with either option):**
   - Replace `pip install -e '.[dev]'` with `./build.sh` (or non-dev install) on the 4 services in `render.yaml`, add `buildFilter` ignored paths for docs, and bring `pushinweight-benchmark` into `render.yaml`.
   - Confirm whether `pushinweight-web` reads `pushinweight-prepared-readers`.
   - Fix `qwen` recruiting URL failure in `pushinweight-jobs`.
   - Decide permanent deletion (and optional `pg_dump` for `xbackfiller-db`) for the 4 suspended orphan resources.
