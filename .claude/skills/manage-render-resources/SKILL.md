---
name: manage-render-resources
description: Use when creating, updating, rewriting, resizing, suspending, resuming, auditing, or deleting Render services, cron jobs, background workers, Postgres databases, Key Value stores, or Render Blueprints (render.yaml / render-staging.yaml), or when investigating Render OOMs, timeouts, crash loops, build churn, or idle spend.
---

# Manage Render Resources

Inspect live Render state first, prefer reusing or consolidating existing capacity over adding 24/7 containers, suspend before deleting, preserve live-operation continuity, and log every non-deploy Render change in `docs/deploy/`.

## 1. Read the Render Hub First

In `pushin-weight-v2`, **`docs/deploy/`** is the front door for all Render topology, audits, and non-deploy actions (in other repos, read that repo's deploy runbook and Blueprint first):

- `docs/deploy/render.md` — live workspace inventory, topology, suspend/resume commands, and pointers to Blueprints, operations runbooks, and Render post-mortems.
- `docs/deploy/render-action-log.md` — append-only log of non-deploy Render changes (suspensions, resumes, creations, deletions, plan changes).
- Latest dated audit `docs/deploy/YYYY-MM-DD-HHMMSS-render-resource-audit.md` — pricing reference, observed utilization, and waste baselines.
- Root Blueprints: `render.yaml` (production), `render-staging.yaml` (staging), `build.sh`.
- Harvest pause/outage ledger: `docs/operations/pause-and-resume-harvest-cron.md` (mandatory for any harvest interruption).

**Always verify live state before planning or mutating:**
```bash
render services -o json
```
Never trust stale docs, memory notes, or Blueprint text alone—existing Render services can hold stale `DATABASE_URL` or env overrides after Blueprint syncs, and out-of-band services may exist outside `render.yaml`.

## 2. Before Creating, Rewriting, or Resizing Any Resource

Check every item below before proposing new Render spend or topology changes:

1. **Reuse or consolidate before adding always-on compute.** Check whether an existing cron, worker, database, or Key Value store can safely carry the workload instead of adding another 24/7 container.
2. **Match compute shape to duty cycle and memory profile:**
   - **Low-duty periodic work** (<10% active time per hour, e.g. hourly jobs or rare triggers) belongs in a **Render Cron** (\$1/mo min, billed per active minute) or a consolidated low-duty worker—not a dedicated 24/7 Starter container (\$7/mo).
   - **Never pile memory-spiky or unbounded jobs onto a shared 512 MiB Starter worker** (`--concurrency=1`) alongside deadline-sensitive tasks. Either isolate the memory leak/heavy job or move it to `standard` (1 CPU, 2 GB RAM), funded by cutting idle waste rather than stacking more Starters.
   - **Never run heavy one-off jobs, backfills, or probes inside the live web service.**
3. **Prevent build churn and IaC drift:**
   - Never use `pip install -e '.[dev]'` in production `buildCommand` (installs `pytest`, `ruff`, `debugpy`, `docker`, etc. on every deploy); use `./build.sh` or production dependencies only.
   - Keep long-lived services declared in `render.yaml` / `render-staging.yaml` and run `render blueprints validate render.yaml` before applying.
   - Remember Blueprint sync overwrites manual Render Dashboard release holds (see `docs/solutions/workflow-issues/2026-10-27-184738-render-blueprint-sync-overwrites-release-holds.md`).
   - Add `[skip render]` to doc-only commits targeting `main` (and maintain `buildFilter` rules where appropriate) so doc commits do not rebuild and restart every auto-deploying service.
4. **Every temporary/ad-hoc resource needs a teardown owner.** If you create a disposable staging, debug, or backfill service or DB, record it in `docs/deploy/render-action-log.md` with its expiration/teardown step, and remove or suspend it before closing the task.

## 3. Auditing Dead, Idling, and Crash-Looping Resources

When auditing efficiency or preparing a cleanup, inspect **all** workspace resources (`render services -o json`), latest deploys (`render deploys list <id> -o json`), recent app logs (`render logs -r <id> --type app`), and Postgres stats (`pg_stat_activity`, `pg_stat_user_tables`, `pg_stat_database`), then classify findings into five buckets:

| Bucket | Concrete Signals to Verify | Default Action |
|---|---|---|
| **Orphans** | Dated/ad-hoc names, `sleep` commands, 0 log lines, 0 app DB connections, stale `updated_at` | **Suspend immediately** (reversible); ask owner before permanent deletion (offer local `pg_dump` for DBs with data) |
| **Crash loops** | Repeated exceptions (>1/min), `TimeLimitExceeded`, `SIGKILL`, or frequent instance restarts producing zero valid output while hammering DB/Redis | Fix root cause, or **temporarily suspend** with owner approval to stop DB/Redis load immediately |
| **Low-duty / unread paid resources** | Workers with <5% daily active duty cycle, web services serving only `"Render/1.0"` healthchecks, paid Key Value caches whose reader feature flags default `False` | Verify actual consumers/env overrides, then consolidate to cron/shared worker or retire |
| **Idle shared staging** | Staging web/workers/DB/KV sitting unused between rehearsals (check coordination index / active sessions first!) | **Suspend at rest** between rehearsals; resume only for active rehearsals |
| **Suspended storage leftovers** | Suspended Postgres DBs or attached persistent disks holding GBs on disk | Check Render invoice for storage billing; offer archive + deletion when no longer needed |

## 4. Safety Gates: Reversible First, Live-Continuity Always

- **Live-operation continuity:** Never pause, suspend, reschedule, or degrade `pushinweight-harvest`, `pushinweight-web`, `pushinweight-db-shadow`, or active live collection/enrichment workers without an explicit current owner order.
- **Suspend before delete (reversible first):**
  - **Postgres (preserves data on disk, stops compute billing):**
    ```bash
    render postgres suspend <dpg-id> --confirm
    render postgres resume <dpg-id> --confirm
    ```
  - **Key Value:**
    ```bash
    render keyvalues suspend <red-id> --confirm
    render keyvalues resume <red-id> --confirm
    ```
  - **Web / Worker / Cron (Render REST API — `render services` CLI has no `suspend` subcommand):**
    ```bash
    curl -X POST \
      -H "Authorization: Bearer $RENDER_API_KEY" \
      -H "Accept: application/json" \
      -H "Content-Type: application/json" \
      "https://api.render.com/v1/services/<srv-or-crn-id>/suspend" \
      -d '{}'
    ```
    To resume a service, use the Render Dashboard or `POST /v1/services/<id>/resume` (do not send `{"suspend":"no"}` to `/suspend`, which returns HTTP 200 without un-suspending).
- **Stop before irreversible deletion.** Deleting any Render service, Postgres database, Key Value store, or persistent disk requires explicit owner confirmation.
- **Zero secret exposure.** Never print, log, or commit Render API tokens, `~/.render/cli.yaml` contents, `DATABASE_URL`, or provider keys.

## 5. Mandatory Post-Action Verification & Logging

Never claim a Render change is complete until all four checks pass:

1. **Read back live state:** Re-run `render services -o json` and confirm 0 mismatches (every target resource reached its expected state; every untouched production resource remained active).
2. **Verify production health:** For any production or shared-DB action, confirm live web health (`HTTP 200` on `/accounts/login/`), check `pg_stat_activity` on `pushinweight-db-shadow`, and check recent logs on affected services to verify crashes stopped or new behavior started cleanly.
3. **Log the action:** Append a JST (+ UTC) entry to `docs/deploy/render-action-log.md` with authorization, exact resource IDs, method, post-action verification, and any open irreversible follow-ups.
4. **Keep the inventory current:** Update `## Deployed reality` in `docs/deploy/render.md` whenever long-lived services or their steady-state status change.
