# Ollija operations

This is PushinWeight's operating guide for the standalone Ollija command. The
command annotates plans; the parent workflow owns all implementation and
delivery actions.

## Install or refresh standalone Ollija

On the authoritative host, install the private-preview checkout as an isolated
user command:

```bash
uv tool install --force /Users/fuchitalee/development/ollija
command -v ollija
uv tool list --show-paths
ollija --help
```

The executable must resolve outside PushinWeight. Confirm the installed
distribution's `direct_url.json` names
`/Users/fuchitalee/development/ollija`.

Run `ollija init` from the primary checkout only when the managed neutral
skill under `~/.agents/skills/ollija` needs installation or refresh. The
command preserves PushinWeight's existing delivery profile and templates.

## Start or resume planning

From the active worktree, run:

```bash
ollija annotate-plan
```

Read the returned `plan_path`. Use that exact path for the whole change,
including CE, goal, Superpowers, Codex, or Claude planning. Enrich the stub in
place, then rerun annotation after the final plan write or review:

```bash
ollija annotate-plan <plan-path>
```

The generated Ollija Delivery Guide is read-only. Add an owner-directed change
under `## Delivery Exceptions`; do not edit between its markers.

## Enable the tracked worktree hook

Once per fresh clone, configure Git from the primary checkout:

```bash
git config core.hooksPath "$(git rev-parse --show-toplevel)/.ollija/hooks"
```

Thereafter a named linked worktree starts or refreshes its shared plan stub.
The hook invokes the installed command through `PATH`, passes the linked
worktree and authoritative root as quoted data, and never blocks Git when
annotation is unavailable, busy, or fails. Primary and detached checkouts do
nothing.

## Set delivery authority once

Record the selected endpoint in the existing plan. Use the flags under
[Persist routes and opt-outs](#persist-routes-and-opt-outs).

## Delivery policy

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

## Deliver from the plan

Before a Git or deployment mutation, the parent workflow reads the selected
target, guide, and Delivery Exceptions, then confirms freshness:

```bash
ollija annotate-plan <plan-path> --check
```

A stale result after a template or contract change is repaired by rerunning
`ollija annotate-plan <plan-path>`. The generated guide lists the delivery
steps for the plan's route; follow them under the [delivery policy](#delivery-policy).

Worktrees intended for delivery belong under
`<authoritative-repo>/.worktrees/<branch>`. Outside worktrees receive
relocation guidance only; annotation never moves or blocks them.

## Correct errors

When a guide has a wrong path, environment fact, or instruction, correct the
tracked consumer source in `.ollija/project.yaml`, the delivery template, or
`AGENTS.md`, then rerun annotation. Engine or packaging defects belong in
the standalone Ollija repository.

For shell, SSH, environment, or multi-machine failures, use the repository's
infra/multi-machine skill first. For a material PushinWeight delivery-policy
change, add a concise advisory entry to `docs/ollija/CHANGES.md`.

## Persist routes and opt-outs

Use `--delivery-route direct --delivery-route-selected-by-user` with owner-selected production.
For staging without a branch update, use `--delivery-route staged
--delivery-route-selected-by-user --staging-transport commit`. These are arguments to
`ollija annotate-plan <plan-path>`. Existing plans retain branch-based staged delivery.

An opted-out plan retains only `ollija: {enabled: false, branch: <branch>}`; remove its old
guide. Discovery, normal annotation and `--check` return disabled without rewriting the file
or creating a replacement. Record owner exceptions in the existing plan's Delivery
Exceptions, not another approval ledger.

When installing a tested Ollija branch before it lands on main, install from its authoritative
fuchitalee worktree with `uv tool install --force <ollija-worktree>`, record the source commit,
and run `ollija init` to refresh the managed skill. Do not overwrite unrelated local skill
edits if initialization reports a conflict. Once it lands, fast-forward the canonical
checkout's `main` and reinstall from the canonical checkout; an install left pointing at the
worktree drifts from released code when that worktree is later removed or reused.
