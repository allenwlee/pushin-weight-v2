# PushinWeight agent instructions

## Before working

- `fuchitalee` owns the checkout, worktrees and Ollija state. `allenwlee` is the
  keyboard/browser endpoint. Follow the [host transfer procedure](docs/operations/ollija-rollout-baseline.md)
  before writing on a replacement host. For explicitly requested GUI actions,
  read the [SSH GUI guide](docs/operations/2026-08-27-073626-allenwlee-ssh-gui-automation.md)
  and identify the intended app and window before sending input.
- Production is Django and PostgreSQL on Render. `pushinweight-harvest` runs
  `python manage.py run_cycle --scheduled` every 15 minutes and is the only harvest
  scheduler. Keep legacy worker and beat services suspended. The v1 SQLite
  database and schema diagram are retired. Keep the SQLite file read-only.
- Use `YYYY-MM-DD-HHMMSS-description` for plan names. Check [CONCEPTS.md](CONCEPTS.md)
  for shared vocabulary and [docs/solutions](docs/solutions/) for prior fixes.

## Schema-first database design

<!-- BEGIN SCHEMA FIRST -->
Before proposing storage, inspect `core/models.py`, relevant migrations and the
actual writers and readers. Use [schema reference](docs/reference/db-schema.md)
and [M19](.claude/skills/avoiding-recurring-mistakes/SKILL.md#m19--inspect-storage-before-choosing-tables-and-field-types).
Reuse existing entities and collection storage when their meaning and constraints
fit. In the existing plan, document the record owner, relationships, constraints,
representative queries, and why any new table is needed. Count tables added or
retired. Test the actual reads and writes.

A PR adding a `json` or `jsonb` column requires explicit owner/team approval.
Show genuine shape variation and compare typed storage. Use a versioned strict
schema, enforce it at every write boundary including jobs and bulk writes, and
test rejection of invalid values. M19 gives the validation checklist. Choose
new tables or fields when their semantics warrant them.
<!-- END SCHEMA FIRST -->

## Plans and delivery

Run `ollija annotate-plan` before choosing or creating a PushinWeight plan. Work
in the returned `plan_path`, then rerun annotation after the final write or
review. Read the installed Ollija skill and [project delivery policy](docs/operations/ollija.md#delivery-policy)
before a Git or deployment mutation governed by the plan. The policy covers the
route, exceptions, guide check and guarded worktree cleanup.

Follow the user's current delivery endpoint. Commit-and-push ends at remote
branch verification. Production delivery ends after verifying the deployed
revision and applicable activation checks. Follow the owner's occupied-staging
default in the delivery policy and record exceptions in the plan.

Keep pinned items and success conditions in the existing task plan. For shared
launch work, link it from the index with the current status. Every plan that
changes existing behavior needs regression checks.

For a failure between stages, retain the original failing case in that plan.
Before calling the handoff fixed or ready for a larger trial, verify it through
its ordinary caller. If the test supplied a decision, ID, job selection or
setting the running system must supply, record that in the same status line as
the pass and leave automatic delivery open. Add newly discovered gaps to the
same plan before opening another repair loop.

## Harvest and production operations

**Keep production harvesting and live workers running.** Only a current,
explicit owner order can authorize an exceptional interruption. Design copies
and final delta checks around active writers. Log and reconcile every missed
window under the [harvest continuity procedure](docs/operations/pause-and-resume-harvest-cron.md).

Before changing harvest queries, providers, cursors, enrichment, metrics,
schedule or X post backfill, follow [change-harvester](.claude/skills/change-harvester/SKILL.md)
and [avoiding-recurring-mistakes](.claude/skills/avoiding-recurring-mistakes/SKILL.md),
especially M7, M8, M12, M17 and M18. Use [CONCEPTS.md](CONCEPTS.md) to distinguish
X post backfills, historical measurement collection and reviewed transfers.
Use [harvest cost tooling](scripts/harvest_cost/README.md) when checking credit burn.

- Use [Render operations](docs/deploy/render.md) and `render.yaml` for deploys.
  Keep tests, backfills, migrations and heavy one-offs out of the live web
  service. Before production work, identify the host, target database, expected
  resource use and effect on active services. Use logs and bounded read-only
  queries for diagnosis.
- Declare the TwitterAPI credential purpose. Use the scheduled credential for
  recurring collection and the registered Chatter exception. Use on-demand
  for manual batches, X backfill, probes and staging validation. Follow the
  [credential rules](docs/deploy/render.md#controls-and-credentials), including
  explicit selection and separation from legacy names. Keep secrets out of
  commits, logs and saved requests.
- PushinWeight MiniMax calls, including experiments, require
  `PUSHINWEIGHT_MINIMAX_API_KEY`. If absent, stop before making the call. Use the
  process environment or parse its literal assignment from `~/.env.secrets`
  on fuchitalee without executing the file. Follow the
  [MiniMax credential procedure](docs/deploy/render.md#minimax-project-credential).

## Local testing

<!-- BEGIN SHARED LOCAL TEST DATABASE -->
Verify the database target before tests. Use a small branch-specific database
when useful, created from that branch's migrations and populated only with test
fixtures. Never test against production or another session's database, or clone
or restore production data for tests without explicit authorization.

For the permanent shared database, read the
[operating note](/Users/fuchitalee/infra/docs/reference/pushinweight-shared-test-database.md)
and use `~/.local/bin/pushinweight-test-db pytest <test arguments>`. The wrapper
owns the connection and exclusive lock. Respect its migration checks. Coordinate
if busy. Never reset, delete or replace the shared database as cleanup.
<!-- END SHARED LOCAL TEST DATABASE -->

## Read by task

- **General launch.** Read the [General Launch Index](docs/brainstorms/2026-09-30-104924-general-launch-index.md)
  and charter in the authoritative fuchitalee checkout. Claim a bounded G1–G5
  task, maintain timestamped ON/OFF entries, and keep details in its linked plan.
  Preserve other sessions' claims and edits.
- **UI.** Follow [fix-ui](.claude/skills/fix-ui/SKILL.md) for visible changes and
  its affected-selection checks for backend changes to interactive views. For
  direct production releases affecting homepage counts or their inputs, verify
  the Homepage counts regression workflow passed on the candidate commit.
- **Reference docs and vendor research.** Follow [updating-reference-docs](.claude/skills/updating-reference-docs/SKILL.md).
  Keep provider research under [external vendors](docs/external_vendors/README.md).
- **Editorial work.** Follow the active [creative prompt pack](config/editorial_prompts/editorial-creative-roles-v1.json)
  and its workflow for Copy Editor and Graphics Editor work.
- **Classification analysis.** Read the [Stage 1 provenance contract](docs/analysis/2026-09-09-112957-classification-analysis-contract.md)
  and [Stage 1C taxonomy contract](docs/analysis/2026-09-10-203138-stage1c-contracts.md)
  for the surfaces they cover. Use provenance to identify the classification era.
