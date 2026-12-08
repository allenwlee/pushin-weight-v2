# Agent Rules (this repo)

Rules for AI agents (and humans) working in this repo. Honor these unless
explicitly told otherwise.

<!-- BEGIN SCHEMA FIRST -->
## Schema-first database design

**Inspect existing entities, relationships and storage before deciding where a new field belongs.**

Before proposing storage for a new feature or source, read `core/models.py`, the
relevant `core/migrations/`, and existing write/read paths. Use `CONCEPTS.md` and
`docs/reference/db-schema.md` for orientation, verifying them against code.
Prefer existing shared entities and collection storage or a justified extension.
Legacy source-specific or repetitive tables are not conventions to copy. A new
table needs a distinct record meaning and a concrete explanation of why existing
storage is unsuitable; record its relationships and table additions/retirements
in the existing plan or change description. Apply M19 in the
[avoiding-recurring-mistakes skill](.claude/skills/avoiding-recurring-mistakes/SKILL.md).
Apply the same review to field types: identify ownership, cardinality, expected
queries and constraints. Justify JSON against typed columns and relationships;
future flexibility or fewer tables alone is insufficient. Review representative
reads/writes and invariants before calling a schema implementation-ready.
Example-record consistency does not establish design fitness. Neither table
count nor zero JSON is the design goal; record decisions in the existing plan.
The core field test is: **Is this truly variable-schema data, or just an
unmodeled entity?** Prefer explicit entities/columns/relationships for the latter.
Owner-selected JSON exception policy: a PR introducing a `json`/`jsonb` column
requires explicit owner/team approval and a written answer to that test, examples
of legitimate shape variation, and why typed storage is unsuitable. Necessary
JSON must have a versioned strict schema and enforced validation at the database
or application write boundary, including background/bulk writers; merely defining
an ORM validator or calling `Model.clean()` on one path is insufficient. Record
unknown-key, required-field, type/range and schema-evolution policy plus negative
tests. `jsonb_matches_schema` requires the pg_jsonschema extension; verify target
support before proposing it, or use a strict application schema on every writer.
This JSON-specific approval rule comes from the owner; the general schema review
is not a blanket ban on new tables or an additional approval gate.
<!-- END SCHEMA FIRST -->

For reference-document work, read and follow
[the updating-reference-docs skill](.claude/skills/updating-reference-docs/SKILL.md).
The same canonical skill is exposed at `.agents/skills/updating-reference-docs`
for agents using that discovery path.

Put research on vendor APIs, pricing, test results, and terms under
[`docs/external_vendors/`](docs/external_vendors/README.md). Use the
peer `tapi/`, `twex/`, and `xdev/` directories for X providers and
`comparisons/` for cross-provider studies. Link implemented behavior in
`docs/reference/` and live procedures in `docs/operations/`.

## General-page launch coordination

Before general-launch work, read the shared
[General Launch Index](docs/brainstorms/2026-09-30-104924-general-launch-index.md)
and its linked charter. Sessions in linked worktrees must use the authoritative
copies under `/Users/fuchitalee/development/pushin-weight-v2/docs/brainstorms/`
on fuchitalee. Follow the index's session rules: claim a bounded G1–G5 task,
record active ownership, and append timestamped ON/OFF log entries with a
one-line work summary when starting/resuming and pausing/switching/finishing.
Keep detailed progress in the linked task plan. Preserve other sessions' claims
and edits; investigate stale claims rather than assuming a session stopped.
Update the charter in place as owner decisions change. These documents provide
context and coordination, not additional collection or deployment authority.

## UI fixes

Before changing a visible UI surface, browser interaction, mockup fidelity,
locale-visible copy, or visual regression, read and follow
`.claude/skills/fix-ui/SKILL.md`. This applies to every agent working in this
repository, including Claude Code and Codex.

When backend work changes the data, freshness, volume or concurrency behind
an interactive view, follow [Verify affected selections](.claude/skills/fix-ui/SKILL.md#verify-affected-selections)
even when the change touches only backend files.

For a direct production release affecting homepage counts or their data, run
the Homepage counts regression net workflow on the candidate branch before
promotion and verify the successful run belongs to the candidate commit. Pull
requests run the same workflow automatically when matching paths change.

## Harvester changes

**Live-operation continuity is a release invariant.** Do not pause, suspend,
reschedule away, or otherwise intentionally interrupt production harvesting or
other live collection/worker operations to obtain a stable schema-copy cohort,
run a parity check, or simplify deployment. Design online copies and final
delta checks around active writers. If the work cannot be completed while
those operations run, stop that work and redesign its release path; a planned
gap is not an acceptable routine tradeoff. Only a current explicit owner order
for an exceptional stop can override this rule. Any such stop or actual outage
must have its skipped time windows recorded and reconciled under
`docs/operations/pause-and-resume-harvest-cron.md`. Restoring a schedule and
seeing one healthy run does not recover missed data.

Before changing harvest/cycle behavior (CycleRunner, `run_cycle`, the X post
backfill (`manage.py backfill` / `run_backfill`), harvest policy, A/B/C TwitterAPI calls, cursors, metrics refresh, translator
or classifier post-fetch, Render harvest cron, credit burn, or
fetch-vs-insert anomalies), read and follow
`.claude/skills/change-harvester/SKILL.md` **and**
`.claude/skills/avoiding-recurring-mistakes/SKILL.md` (especially M7, M8,
M12, M17, M18). This applies to every agent working in this repository,
including Claude Code and Codex.

"Backfill" names three different operations; say which one. The **X post
backfill** above recovers past X posts into production through `CycleRunner`.
The **Backfiller data source** (`manage.py backfiller_data_source`) collects
numeric provider measurements into the separate `xbackfiller` database, and a
**Backfill transfer** (`manage.py transfer_backfill_contract`) promotes reviewed
measurements from it into production. The last two use their own collection
jobs, make no TwitterAPI calls and do not take the harvest writer lock.
`CONCEPTS.md` defines all three.

### TwitterAPI credential purposes

- `TWITTERAPI_IO_SCHEDULED_API_KEY` is only for recurring collection through
  `run_cycle` and its scheduled search/metrics path.
- `TWITTERAPI_IO_ON_DEMAND_API_KEY` is only for explicitly launched batches,
  X post backfills, reconciliation, probes, and API-backed smoke tests.
- Callers must declare a credential purpose. Never read the legacy
  `TWITTERAPI_IO_API_KEY`, default a purpose, or fall back between keys.
- Owner-approved Chatter exception (2026-11-04): registered Chatter keyword
  searches and source lookups on the existing headline worker may use the
  scheduled key. Explicit staging validation uses the on-demand purpose and
  its authorized aggregate allowance.
- Secret values live only in Render-managed environment configuration (or an
  operator's untracked local secret store); never commit, print, or log them.

## MiniMax project credential

PushinWeight MiniMax requests, including agent experiments, must use
`PUSHINWEIGHT_MINIMAX_API_KEY`. The local secret store on fuchitalee is
`/Users/fuchitalee/.env.secrets`; the assignment may use `export`.
Read this exact variable from the request process's environment, or parse only
its literal assignment from that file without executing the file. Never print
the value, dump the secret file, or include credentials in saved requests.

If the project variable is absent or empty, stop before making the request.
Never fall back to `MINIMAX_API_TOKEN`, `MINIMAX_API_KEY`, or an Anthropic token:
the existing shared MiniMax credential belongs to other applications. Do not
replace it or change other apps' configuration. For H3, the project key must
have funded pay-as-you-go access.

This is agent discovery guidance, not an automatic application loader. Django
currently loads the repository `.env`, not `~/.env.secrets`; a caller must
explicitly resolve the project variable. If MiniMax is later deployed, configure
the same variable on the intended Render service under that task's authority.
Historical experiment scripts/receipts retain their original credential names
as evidence and must not be rerun unchanged.

## Plans and delivery

This section is PushinWeight's single statement of delivery policy. The Ollija
guide generated into each plan, `docs/operations/ollija.md`, and
`docs/ollija/README.md` point here instead of restating it.

Ollija's implementation lives in the standalone checkout at
`/Users/fuchitalee/development/ollija`. Keep that checkout's `main` current with
`origin/main`, then install or refresh its console command with
`uv tool install --force /Users/fuchitalee/development/ollija`. A tested branch
may be installed from its worktree before it lands; once it lands, reinstall
from the canonical checkout. This repository owns only its project-specific
`.ollija/` contract and ignored state.

Before selecting or creating a PushinWeight plan, run
`ollija annotate-plan`. Use the exact `plan_path` it returns and enrich
that same plan; do not create a parallel plan. After the final plan write or
document review, rerun `ollija annotate-plan <plan-path>`.

Read the installed `ollija` skill for the portable command contract.
Delivery follows the user's current requested endpoint, including LFG and goal. Preserve an existing explicit
selection across status questions and authorized continuations; ask only when the endpoint
is genuinely missing. Commit-and-push requests finish at remote branch verification and do
not imply staging, merge, or production. Record the request in the existing plan. Ordinary planning retains
`delivery_target: on-request`; it grants no deployment authority.

For managed staging/production delivery, record `delivery_target` and
`delivery_selected_by_user: true`. The default route is staged through the staging branch.
Explicit owner selection can instead use `delivery_route: direct` for production, or staged
`staging_transport: commit`, with `delivery_route_selected_by_user: true`. Direct delivery
omits `staging_transport`, and owner-selected direct production does not require staging.
An occupied staging branch is not a dependency between independent changes. Exact-commit
staging still requires checking the service/database is available.

**Occupied staging (owner default, 2026-11-09).** When production is authorized and a
staged route finds the shared `staging` branch, or its service or database, in use by an
unrelated release, go direct to production. Do not wait for staging or ask again. Record the
switch by rerunning `ollija annotate-plan <plan-path> --delivery-route direct --delivery-route-selected-by-user`
and adding a Delivery Exceptions line that cites this default. A staging-only target is
outside this default.

Current explicit owner instructions override local delivery defaults, including a saved
continuation. Record exceptions and reflect route changes in metadata; never recreate a waived requirement in a manual checklist.
To opt out, retain `ollija: {enabled: false, branch: <branch>}` and remove the generated guide.
Annotation/check and checkout discovery preserve that plan without creating a replacement.
Disabled plans need no generated-guide gate. Re-enable only on explicit owner direction.

Before following a managed guide for a Git or deployment mutation, read the selected scope,
route, and Delivery Exceptions, then run `ollija annotate-plan <plan-path> --check`.
Repair stale guidance within the authorized scope; after a template change, rerunning
`ollija annotate-plan <plan-path>` refreshes the guide. An annotation result supplies no new
permission and cannot cancel existing permission. Ollija does not execute delivery.

Project delivery owns the endpoint after implementation. For an explicitly authorized
production request, the parent continues through applicable review/checks, authorized merge
or non-forced production push, and observed deployment. An open PR is an intermediate result.
Carry scope and owner exceptions to child skills. If a plugin cannot carry the endpoint, use
this documented project continuation after its implementation/review result; do not reopen a
PR or ask for the same authorization. Missing credentials and occupied environments require
cause-specific repair, not empty commits. Waived checks remain waived, never passed.

**Checks and failures.** Complete the applicable, unwaived checks for the selected route.
Product defects return to the parent implementation workflow; after a fix, repeat only the
checks it invalidated. Environment failures require repairing the environment, not a new
source commit. Retry only after a relevant fact changes; never run an endless retry loop or
start a persistent Ollija process. SSH, shell, environment, or multi-machine failures use the
repository infra/multi-machine skill first. The change ledger in `docs/ollija/CHANGES.md` is
advisory; do not validate or enforce it.

After exact-SHA production verification, the generated guide directs the
parent workflow to run guarded `git worktree remove` cleanup only for the
canonical linked worktree. Require it to remain registered, clean, unlocked,
and at the verified candidate SHA; run from the authoritative root without
`--force` and preserve feature branches. Make removal the final filesystem
action. Never force-remove a worktree. Retain staging-only, failed,
unauthorized, dirty, locked, noncanonical, or candidate-mismatched worktrees.
Ollija provides guidance and does not remove the worktree itself.

## file names
'YYYY-MM-DD-HHMMSS-description' should overrule compound-engineering file naming rules

## Single-stack deployment (v2 Django on Render)

As of 2026-07-27 the v1 Flask + launchd + SQLite stack is **retired**.
There is one production stack: v2.

- **Web:** Django + gunicorn + WhiteNoise on Render, behind Google OAuth
  (URL: `https://pushinweight-web.onrender.com`).
- **Harvest:** One Render cron runs `python manage.py run_cycle --scheduled` every 15
  minutes. Celery beat is not a production scheduler.
- **Headline worker:** A dedicated queue-only Celery worker and owned broker
  are additive candidate resources; they never run harvesting or beat.
- **DB:** Managed PostgreSQL on Render (service-scoped `DATABASE_URL`). The v1 SQLite file at
  `data/x_monitoring.db` is read-only historical state; do not write to
  it.
- **Models:** `core/models.py` is the source of truth for DB schema.
- **Migrations:** `core/migrations/` (auto-generated from models).
- **Querying prod:** see `reference_pushinweight_prod_db_via_render_cli.md`
  in project memory — Render CLI auth lives on fuchitalee, queries route
  through `ssh fuchitalee 'render psql ...'`.

## Schema (v2 — Django ORM)

Django ORM migrations in `core/migrations/` are the single source of
truth for the DB schema. To generate a migration after editing
`core/models.py`:

```bash
python manage.py makemigrations core
python manage.py migrate
```

The legacy Graphviz schema image at
`docs/reference/images/xmonitor-schema-post-batch.png` (generated from
`docs/reference/schema.dot` via `scripts/build_schema_image.sh`) is
**retired**. Do not regenerate it; the v1 SQLite schema it depicts no
longer drives anything in production.

## Local Django dev

```bash
# Run the dev server (Google OAuth login wall)
python manage.py runserver 0.0.0.0:8000

# Run one harvest cycle
python manage.py run_cycle --dry-run --limit-per-call 20

# Run tests with pytest temporary files kept in this worktree
scripts/pytest-local

# Run Django system checks
python manage.py check --deploy
```

- **Harvest cost (TwitterAPI credits):** `scripts/harvest_cost/` — run `python -m scripts.harvest_cost` when pricing harvest spend, investigating credit burn, or producing a periodic cost report over recent cycles (search + one-shot metrics). See `scripts/harvest_cost/README.md`.

## Render deploy

Before creating, updating, rewriting, resizing, suspending, resuming, auditing,
or deleting Render resources—or editing `render.yaml` / `render-staging.yaml`—read
and follow `.claude/skills/manage-render-resources/SKILL.md` (also exposed at
`.agents/skills/manage-render-resources` for agents using that discovery path).
This applies to every agent working in this repository, including Claude Code,
Codex, and Antigravity.

The central Render hub lives in `docs/deploy/`:
- `docs/deploy/render.md` — live workspace inventory, topology, suspend/resume commands, and pointers to Blueprints, operations runbooks, and Render post-mortems.
- `docs/deploy/render-action-log.md` — append-only log of non-deploy Render state changes.
- `docs/deploy/YYYY-MM-DD-HHMMSS-render-resource-audit.md` — dated resource and cost audits.

### Protect the live web service

The production web service serves visitors and has limited memory. Commands
launched through `render ssh pushinweight-web` run inside the same service and
share its memory.

- Do not run imports, backfills, tests, batch scripts, large file transfers,
  media processing, or other substantial one-off work inside the live web
  service.
- Use Render logs and bounded, read-only database queries for diagnosis.
  Read-only scripts can still consume significant memory; do not assume they
  are safe merely because they make no writes.
- Run authorized one-off work outside the live web service, using an isolated,
  appropriately sized environment and the project's approved database and
  storage access.
- Before production work, identify the execution host, target database,
  expected resource use, and effect on active services.
- Do not pause or degrade the web service or harvesting to make a batch easier.
  If no suitable execution environment is available, stop that operation and
  arrange one; do not substitute the live web service.

Deployment candidates are described by `render.yaml`; applying a Blueprint is
an explicit release action. The current topology is:

- `pushinweight-web` (gunicorn + Django)
- `pushinweight-harvest` (the only scheduler, a 15-minute Render cron)
- managed PostgreSQL
- suspended legacy worker and beat services that must not be reactivated

The V22 headline candidate adds only `pushinweight-headlines` (a queue-isolated
worker) and `pushinweight-headlines-broker`; it does not add beat.

Full runbook: `docs/deploy/render.md`.

Deployment commands, when required by the release procedure, must run in an
appropriate isolated execution environment, not a shell inside the live web
service. Confirm the target database and release context before running them:
```bash
python manage.py migrate --noinput
python manage.py collectstatic --noinput
python manage.py load_seed
python manage.py seed_i18n_labels
```

## Documented solutions and shared vocabulary

`docs/solutions/` — documented solutions to past problems (bugs, best
practices, workflow patterns), organized by category with YAML
frontmatter (`module`, `tags`, `problem_type`). Relevant when
implementing or debugging in documented areas.

`CONCEPTS.md` — shared domain vocabulary (entities, named processes,
status concepts). Relevant when orienting to the codebase or
discussing domain concepts.

`docs/analysis/2026-09-09-112957-classification-analysis-contract.md` —
agent-facing contract and copyable CLI examples for provenance-aware Stage 1
analysis. Use it instead of inferring classification era from post dates or
mixing exact Stage 1 counts with approximate unversioned dashboard rows.

`docs/analysis/2026-09-10-203138-stage1c-contracts.md` —
agent-facing contract for taxonomy-v3, people, affiliation, job, event, and
opportunity analysis. Use it to keep taxonomy-v2 combined event/opportunity
history separate from taxonomy-v3 exact categories and to preserve observation
time, effective-date precision, review state, and counting units.

# pushin-weight-v2 Agent Rules

## ollija host authority

`fuchitalee` is the sole authoritative host for this repository and ollija's
runtime state. Do not create a checkout, worktree, cache, backup, receipt, or
other PushinWeight/ollija artifact on `allenwlee`; it is only a keyboard and
browser endpoint. Follow the authority-transfer procedure in
`docs/operations/ollija-rollout-baseline.md` before treating any replacement
host as writable.

## allenwlee GUI automation

`allenwlee` has macOS Accessibility permission for Apple's incoming SSH
wrapper (shown by macOS as `sshd-keygen-wrapper` or a shortened `sshkeygen`
label). Authenticated SSH sessions can therefore use `osascript` and System
Events to inspect or control its visible GUI. This does not change repository
authority or grant new filesystem/SSH-key access. Use it only for an explicit
owner-requested keyboard/browser action, identify the intended app/window
before sending input, and read
`docs/operations/2026-08-27-073626-allenwlee-ssh-gui-automation.md` first.

## Memory

Topic files live under `~/.claude/projects/-Users-allenwlee/memory/` and are loaded on demand. Each entry below has a corresponding detail file with the full context.

- `reference_pushinweight_prod_db_via_render_cli.md` — query prod via render psql dpg-d9go1njeo5us73cg5u00-a --command ... routed through fuchitalee
- `feedback_playwright_first_for_ui.md` — drive Playwright FIRST when fixing UI; do not reason from code
- `feedback_parallel_subagents_ximports.md` — budget a reconciliation subagent for cross-import drift in parallel dispatch
- `feedback_pkill_matches_all_dashboardapp.md` — pkill -f DashboardApp kills ALL host instances; use lsof -iTCP:port
- `feedback_worktree_hygiene_x_monitoring.md` — place x-monitoring worktrees at repo/worktrees/name/, symlink .venv + db
- `feedback_repeat_back_scope_before_acting.md` — when directive is ambiguous on scope, repeat keep/revert list back before acting
- `feedback_scoped_revert_specificity.md` — user revert X = ONLY X, read literal scope, not inferred
- `feedback_plan_filename_matches_repo.md` — plan filenames follow repo docs/plans/ convention, not skill generic guidance
- `feedback_port_module_checklist.md` — port plans need PORT/EXCLUDE/DEFER table per legacy file in scope
- `feedback_remote_path_shape_not_sshfs.md` — /Users/fuchitalee/... is LOCAL; no sshfs; use SSH to reach remote
- `feedback_reattribute_with_llm_required.md` — x-monitor v1.8 reattribute defaults anthropic_client=None; must pass explicitly
- `feedback_xmonitor_cron_v17_list_gate.md` — x-monitor v1.7 RunPipeline raises ValueError unless x_monitor_list_id set
- `feedback_xmonitor_fk_hot_path_2026-06-20.md` — x-monitor hot path IntegrityError FK; fix via OR IGNORE / SELECT-then-INSERT
- `feedback_fuchitalee_pytest_tmpdir_cleaned.md` — macOS cleaned TMPDIR mid-run; use `scripts/pytest-local` so pytest keeps a bounded set of temporary runs in this worktree's ignored `.pytest-tmp/`. Do not create `$HOME/pytest-*` directories.
- `minimax_marketing_harness_layout.md` — .harness/ at minimax-marketing root is local-only, no git; do not commit
- `feedback_no_oversell.md` — test must exercise the differentiator; do not claim stacks-can-match wins
- `feedback_artifact_arbiter.md` — for AI demos, artifact is final arbiter; skip pre-validation gates
- `feedback_regression_net_in_every_plan.md` — every plan that modifies existing behavior must include a regression-net unit

<!-- BEGIN SHARED LOCAL TEST DATABASE -->
## Reuse the permanent local test database

Whenever PushinWeight needs local PostgreSQL for tests, use the existing shared
instance at `/Users/fuchitalee/.local/share/pushinweight/test-db/` on fuchitalee.
Read the canonical [operating note](/Users/fuchitalee/infra/docs/reference/pushinweight-shared-test-database.md).
From this worktree, use `~/.local/bin/pushinweight-test-db pytest <test arguments>`
or `~/.local/bin/pushinweight-test-db run <command>`; the wrapper supplies the
connection and holds the exclusive-use lock. Do not create, clone, or restore
another full test database in a worktree, cache, or temporary directory.
If busy, wait or coordinate with the owner. Migrations, resets, and data-changing
tests require exclusive use. Never run tests against production. The database is
persistent infrastructure; do not delete it at task completion. A fresh production
restore or replacement requires a separate explicit request. Tests that create
additional databases must be adapted before running against this shared instance. The
pytest wrapper also refuses pending migrations so test setup cannot silently change the shared schema.

A refusal because the shared database has migrations absent from this worktree
(another session applied its branch) is not a blocker. Run the tests from a
disposable detached checkout of this change (`git worktree add --detach`) that
also holds exactly those migration files, copied from the branch that added
them (`git log --all -1 --format=%h -- core/migrations/<file>` finds it). Never
commit the copies, and never migrate, reset, or recreate the shared database to
get past the refusal. Remove the disposable checkout afterwards.
<!-- END SHARED LOCAL TEST DATABASE -->
