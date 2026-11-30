---
name: avoiding-recurring-mistakes
description: Review known PushinWeight failure modes before changes involving harvest, provider limits, production operations, storage, or a handoff between stages.
---

# Avoiding recurring mistakes in PushinWeight

Use the rules relevant to the task. The project instructions govern scope and
delivery. Historical incident examples remain in Git history.

## M1 — Don't drift from canonical decisions

Read [the project instructions](../../../AGENTS.md) and [CONCEPTS.md](../../../CONCEPTS.md)
for settled decisions. Check the current code and effective configuration before
quoting a service, model, schema, or command.

## M2 — Don't add deliverables nobody asked for

Carry forward the owner's scope, authorized delivery endpoint, and later
exceptions. Use the [project delivery rules](../../../AGENTS.md#plans-and-delivery)
for Git and deployment.

## M3 — Repeat the user's scope back when ambiguous

If scope is ambiguous, state which behavior or records the request touches
and which it preserves. Resolve routine choices from the existing decision.

## M4 — Check parallel sessions and base branch state first

Before working on shared files, check the current base, worktree status,
and overlapping branches. Preserve other sessions' edits. Coordinate genuine
overlap and resolve disjoint work in isolation.

## M5 — Verification in the plan, not after the plan

Specify the risk-specific proof in the existing plan. Use M18 for application
handoffs and [fix-ui](../fix-ui/SKILL.md) for changes that affect a rendered view.
For production proof, follow the authorized delivery route and its checks.

## M6 — Don't ask "want me to do option 1 or option 2?" when one is correct

Recommend the option supported by the project rules and proceed within the
authority already given. Ask when a consequential choice remains unresolved.

## M7 — DRY: harvest / cycle / X post backfill share a core

Reuse the shared cycle for harvest and X post backfill. Reuse the normal
source adapters and numeric writer for historical measurement collection.
[Change-harvester](../change-harvester/SKILL.md) covers the cycle workflow.
[CONCEPTS.md](../../../CONCEPTS.md) distinguishes the backfill operations.

## M8 — Guard shared-resource concurrency **upfront**

Specify the relevant provider, database, scheduler and deployment limits
before testing overlapping work. Exercise the actual concurrent callers. For
concurrent DDL, verify the migration lock strategy and check index validity
and migration state before retrying a failed run. See
[change-harvester](../change-harvester/SKILL.md) and the [Render runbook](../../../docs/deploy/render.md).

## M9 — URLs / endpoint shape: idiomatic + versioned correctly

For new public API routes, use `/api/v2/` and slash-separated resource segments
with project vocabulary. Show the exact route in the existing plan when its
shape is part of the change.

## M10 — i18n catalog drift

For visible copy and locale behavior, follow [fix-ui](../fix-ui/SKILL.md) and
the [locale-toggle notes](../../../docs/solutions/workflow-issues/django-i18n-locale-toggle-debugging-journey.md).
Verify the rendered locale and the changed catalog entries. For translated data,
test the actual field contract and expected coverage, including permitted gaps.

## M11 — Reference docs reflect CURRENT state, not git history

Follow [updating-reference-docs](../updating-reference-docs/SKILL.md).
Describe the current behavior and use Git history for earlier versions.

## M12 — Set-model / classifier LLM mistakes

Resolve and pass the model explicitly from the current project configuration.
Verify which provider and base URL the ordinary caller uses. For classifier
and translation changes, use [change-harvester](../change-harvester/SKILL.md)
and check the actual call as in M18.

## M13 — 500 / server error: surface, don't bury

For a reported server error, check the affected service logs through the
[Render runbook](../../../docs/deploy/render.md). Match the request or run to
the traceback. Follow [fix-ui](../fix-ui/SKILL.md) to reproduce a visible failure.

## M14 — Plan filenames follow repo convention

Use the plan location and JST filename format in
[the project instructions](../../../AGENTS.md).

## M15 — Don't delete unrelated dirs

Preserve unrelated directories and artifacts. Verify ownership and scope
before cleanup. Use the project delivery procedure for worktree removal.

## M16 — When in doubt, don't make the LLM call yourself

Verify changeable external API facts against current authoritative
documentation before putting them into code, commands or instructions.

## M17 — Production pauses require current explicit authorization

A diagnostic request authorizes read-only inspection. Production pause or
resume requires current explicit owner authorization for the exact service and
action. Use the [continuity procedure](../../../docs/operations/pause-and-resume-harvest-cron.md)
to verify the target and resulting state, and reconcile missed windows. If
you made an unauthorized change, restore the prior state safely and report it.

## M18 — Function-only regression net is a regression waiting to happen

Keep the original failure in the existing plan. For a change used by a
production caller, test that caller and assert what reaches the next stage.
Saved external responses and fake transports can test the handoff. For example,
a model resolver can pass by itself while the normal caller still omits `cfg`.

If a test supplies the missing decision, ID, job selection or runtime setting,
put that fact in the same status line as its pass. Before reporting an
automatic handoff fixed or ready for a broader trial, show that the ordinary
path supplies those inputs itself and preserves the expected result. Keep
new gaps in the same plan. Verify live behavior when the authorized delivery
endpoint calls for it.

## M19 — Inspect storage before choosing tables and field types

Inspect `core/models.py`, migrations, actual writers and readers, and
representative queries. Check record meaning, owner, cardinality, counting
unit, source and observation time, lifecycle and constraints. Prefer shared
entities where their meaning fits. Document any added or retired tables and
why existing records cannot represent the new facts.

For new fields, test whether the value describes an entity or relationship
that needs its own type. For a new JSON column, obtain explicit owner/team
approval. Show representative shape variation, explain why typed storage is
unsuitable, and specify a versioned strict schema. Define required fields,
unknown keys, types, ranges and evolution. Enforce the contract in the database
or at every application write boundary, including background and bulk paths.
Test invalid writes. Verify the target supports pg_jsonschema before relying
on `jsonb_matches_schema`.

Use representative application queries and invariants to check that the
design supports its reads and writes. State what the database enforces and
what the application must validate. Capture the decision in the existing plan
or review.
