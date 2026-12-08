# Concepts

Shared domain vocabulary for this project — entities, named processes, and status concepts with project-specific meaning. Seeded with core domain vocabulary, then accretes as ce-compound and ce-compound-refresh process learnings; direct edits are fine. Glossary only, not a spec or catch-all.

## General-page vocabulary

### Content

The atomic, independently addressable unit of the General experience and the
umbrella term for third-party **posts** and PushinWeight **original content**.
The two kinds remain distinguishable. Commentary on a source post belongs to
that post; several jobs, events or claims inside it do not create additional
atomic posts. This term does not prescribe a new database table.

### Graphics editor / graphicsed

Alternative names for **picture editor** or **pics editor**: the editorial role
that selects or creates an appropriate image/video for content. These names
refer to one role, not separate services.

### Story evidence

The source material supplied for a selected story, comprising **anchors** that
identify the story and **retrieved background** that explains its context.

Background availability does not establish that a claim is true. The material
supplied to the writer and the sources ultimately cited remain distinguishable.

### Cited support

The sources actually used to support a saved piece of original content, from
which its source count and citation links are derived.

Search matches and retrieved background do not automatically become cited
support; a repeated source is not an additional independent confirmation.

## Data-source collection

### Special-events searches

Two optional searches collect candidates beyond ordinary tracked-brand queries:
`SPECIALEVENTS1` covers personnel, jobs, events and opportunities;
`SPECIALEVENTS2` covers product announcements and Hugging Face links. Each has its
own search window and run identity, with one shared daily search allowance and
the existing shared decision allowance. Collection does not establish a release.

The new pack is selected by `discovery.rare_types.query_pack: special-events-v1`
and requires assessment evidence matching both exact queries and the configured
decision model. The default remains `legacy`; old `RARE_EXTRA` evidence cannot
enable the new pack. Historical ledger/table names and frozen queries retain
their original identities. See `x_monitor/special_events_search.py` for the exact
queries and provider-length check. This configuration does not authorize new
spending or production activation.

### X post backfill

Explicit historical collection of X posts for a bounded publication-time window,
with recovery progress tracked separately from recurring harvesting. It runs as
`manage.py backfill` (or `manage.py run_backfill` for month campaigns), searches
X through the same pipeline as the recurring harvest, and writes posts to the
production database. It is not the Backfiller data source.

Finishing the selected searches and enriching their saved posts are separate
outcomes; neither alone proves that every eligible historical post was found.

### Backfiller data source

The repeatable process for ingesting available historical and current provider
data into PushinWeight's shared collection and measurement storage. Its component
name is **backfiller-data-source**; the command is `backfiller_data_source`.
It shares acquisition, validation and numeric ingestion with normal source
collection. Committed database state allows interrupted work to resume. It is
separate from the X post backfill and does not imply complete provider history.
Moving its reviewed results into production is a separate Backfill transfer.

### Backfill transfer

Promotion of a reviewed backfill-database measurement contract into another
database by rebuilding the contract there and replaying its saved source
captures through the normal measurement writer, keeping the result only when
every replayed value matches the reviewed original.

Rows are never copied, because record identities differ between databases. A
rehearsal runs the same transfer and discards it. Measurements the target
already holds for the same source, metric and day are reported as equivalent or
conflicting, never overwritten, and days without source evidence stay empty.
Re-running a completed transfer changes nothing.

### Native-resource measurement

A measurement belonging to a provider resource, such as a repository, account
or release asset. It can be stored before a reviewed canonical model link exists.
Such values remain **native-only** until qualified for canonical attribution;
one shared repository's counter is not copied onto each model it supports.

### Harvest coverage

The latest moment through which a settled scheduled X harvest has finished
every ordinary tracked-brand search, rounded down to a closed five-minute slot.
Recent-activity charts end there rather than at the current time, because
slots after it have not been searched yet and would look like a collapse.

Coverage comes only from recurring scheduled runs, never from the newest post's
timestamp or from optional discovery searches; a search that completed with no
results still counts. With no settled scheduled run in range there is no
coverage, so a 1-day chart has nothing to draw, however many posts exist.

## Ollija plan guidance

### Standalone Ollija

The separately installed planning tool whose source lives in the standalone
Ollija repository. Humans, agents, and the tracked Git hook invoke its
`ollija` console command. PushinWeight does not carry an Ollija runtime; it
retains the consumer-specific `.ollija/` delivery contract and ignored state.

### Authoritative host

`fuchitalee`, the authoritative host for PushinWeight's repository and Ollija
installation, configuration, and runtime state. `allenwlee` is a
keyboard/browser endpoint, not a second authoritative checkout.

### Ollija delivery guide

The generated section of a shared plan that describes the parent workflow's
delivery actions using Ollija's built-in defaults and project configuration.

Ollija supplies instructions rather than executing releases. Owner exceptions
belong outside the generated section; route choices are recorded in managed metadata, while an explicit plan opt-out
leaves its content unmanaged. Exceptions remain subject to the current owner’s scope.

### Ollija release worktree area

The repository's designated path for delivery worktrees:
`<authoritative-repo>/.worktrees/<branch>`. A worktree outside it receives
relocation guidance in its delivery guide; Ollija does not move or reject it.

### Delivery target

The owner-selected endpoint for a change, such as staging or production,
which determines when the parent workflow has finished delivery.

The delivery route describes how that endpoint is reached. Selecting
production alone does not waive staging, while an explicit owner exception
can change the route without changing the endpoint. Opening a pull request
does not fulfill a production target.

### Production worktree cleanup

The parent-owned final filesystem action after the remote production ref and
Render service both prove the unchanged candidate SHA. The generated guide
emits `git worktree remove` only for the canonical linked worktree and requires
it to remain registered, clean, unlocked, and at that SHA. Staging-only,
failed, unsafe, or noncanonical worktrees are retained. Ollija supplies the
guidance but performs no cleanup itself.

### Exact-SHA candidate

The immutable Git revision to which a release's verification and deployment
evidence refer.

A later release can contain that revision as an ancestor while deploying a
different revision. Ancestry proves inclusion in history; it does not prove
that subsequent changes preserved the feature or that a service deployed it.

### Ops-preflight failure

A failed release-readiness check attributed to deployment configuration,
credentials, service availability, or acceptance-command setup rather than
an established defect in the candidate's application behavior.

This diagnosis does not establish that the code is correct or that production
is ready. The same missing prerequisite may affect both staging and
production; a staging-only obstacle may instead require a different
authorized delivery route.

## Homepage visual system

### Cyber-Quan

The owner-approved 24×24 SVG icon family for the public PushinWeight homepage.
It extends the rough, uneven stroke character of the Qin weight mark into
familiar pictograms while preserving the production page's utilitarian type,
layout, spacing, controls, and non-icon colors. `mark-quiet` is the selected
company mark (mark A); small-seal studies, alternative marks, and the Qin
chisel remain design history rather than runtime symbols.

## x-monitor pipeline

### Atomic commentary

Faithful commentary on one source post. It preserves that source's meaning and
tone. Each locale derives directly from original evidence; a house voice belongs
to an aggregation, even when that aggregation uses only one source post.

### Chatter and Pulse

Two editorial tracks built from one or more atomic sources. Chatter covers AI
human interest, memes and insider news with a crafted voice. Pulse reports
factual developments and separately states whether chart evidence supports them.
A major event can qualify for both tracks.

### Editor-in-chief

The bounded editorial decision service that groups developments, judges each
track's newsworthiness, and compares a worthy Chatter challenger with the aging
current hero. Missing chart movement is not an exclusion rule.

### OriginalContent

The owner-selected name for authored aggregate content, including trend headlines,
Chatter and Pulse. It is distinct from a collected source post. A saved publication
can have a headline, byline, body and citations, with workflow provenance that stays
stable when its public label changes. The [storage contract](docs/reference/original-content.md)
uses headline tables with compatibility mappings and one shared citation join.
Legacy editorial writes remain during the rollback window.

### Packet-maker

The shared preparation process that queries stored posts, collects relevant
context and facts, and projects bounded evidence for a writing workflow. Preparation
runs in code; the workflow's prompt and language-model call follow it. Different
writing workflows can reuse preparation while retaining their own selection and
copy requirements. Its [contract](docs/reference/original-content.md#code-only-packet-maker)
includes immutable packets, UTF-8 bounds and revision-aware reuse.

### Story and edition

A story is a stable development identity and permanent URL. An edition is an
immutable accepted headline, supporting line and article in one track and locale.
Shared links can pin an exact edition even after the current hero changes.

### Picture editor

An optional shared service that selects relevant verified source imagery, then
can create a separate derivative with the track's treatment. Bindings independently
enable it for atomic commentary, existing headlines, Chatter or Pulse. G1 owns
the underlying people, affiliations, photo verification and source bytes.

The current contracts and commands are in
[Chatter, Pulse and the picture editor](docs/reference/editorial-stories.md).

The x-monitor service ingests social-media posts about AI/LLM brands, classifies them, and persists the results. The vocabulary below is scoped to the run-summary layer that operators read at the end of each pipeline run.

### Run summary

The JSON document emitted by `x_monitor run` after one pipeline execution. It carries the per-call result rows, the run totals, and a `degraded` block that flags known-acceptable operational degradations (for example, a brand whose keyword table is empty). Operators read this to decide whether a run succeeded.

A `degraded` block with entries is a *signal*, not a failure — entries name known conditions the pipeline tolerated, and an empty block is the cleanest signal.

### Call

One execution of a fetch+classify cycle. Calls are identified by short string codes (`A`, `B1`, `B2`, `B3`, `C1`, `C2`) chosen at planning time. The run-summary's per-row `query_id` field carries the same code.

The codes partition into three shapes by intent: `A` is a curated-list pull, the `B` family is a wide-net brand-token search, and the `C` family is a co-occurrence (AND-filter) search over polysemous brands.

*Avoid:* query id, query_id — these were the legacy names that carried `Q`-string ids before the planner adopted the current short-code scheme.

### Meta brand identity

Meta uses the retained internal brand key `llama`, linked to company `meta`.
Its visible name is Meta; the key covers Llama and Muse product families.
Hugging Face publishers remain distinct account identities linked to the same
company, including `meta-llama` and `meta-models`. Product and repository names
retain their own identities. The `apply_homepage_brand_updates` command previews
curated names, recognition aliases, publisher ownership and colors; `--commit`
applies those data changes without importing models or calling providers.

### Brand keyword

A token (or token OR-chain) associated with a single brand, used by the pipeline's keyword index to match candidate posts. Each brand has one primary keyword chain used by default, and may carry additional non-primary chains.

The primary chain is what the pipeline reads for a brand-wide call; non-primary chains exist for future routing needs.

### Brand keyword gap

A state where a brand listed in the pipeline's enabled-models set has no primary brand-keyword row. A gap surfaces in the run summary as a per-brand `missing_brand_keywords:<brand>` entry rather than blocking the run.

The pipeline tolerates gaps so a partial keyword table still produces a run summary; closing a gap requires adding the row, not relaxing the check.

### Stage 1 classification publication

The atomic publication of one complete, versioned classification result for
every attributed brand on a post. Each brand result records either
`classified` or `context_missing`. A classified result has one or more
independent post types, zero or more product labels, sentiment, and nullable
China/US nationalism values. A context-missing result has no type or product
edges and preserves only independently supported scalar judgments.

Malformed, missing, duplicate, or extra brand results publish nothing. A
successful publication replaces the current type/product edges for the
covered brands and records the contract, taxonomy, prompt, model, source
language, and non-reversible input-context fingerprint. It never writes a
current discourse judgment.

### Post-fetch classification

The durable classification stage that runs after collection and translation.
It claims a bounded set of persisted posts, classifies every already attributed
brand from stored source/quote/local-parent context, and publishes through the
Stage 1 classification boundary. Translation and classification retry states
remain independent, so a translation failure does not fabricate a
classification result or prevent a separately valid classification.

`n_classifications_published` counts successful Stage 1 post publications.
Legacy SQLite `n_discourse` counters are historical compatibility evidence and
do not indicate current classifier health.

### Official company account discovery

Recognition of an AI company or lab's official social account from stored author and post evidence. Its identity follows the provider's stable account ID, while handles and profile descriptions are dated observations. Organization registration and confirmation of membership in the collection list are separate outcomes.

### Jev / 0731 classification evaluation

The September–October 2026 comparison of TypeSafe Jev's typed decisions with
DeepSeek V4 Flash 0731. The owner retained 0731 for classification while leaving
newer Jev versions open for reevaluation. The
[evaluation closeout](docs/analysis/2026-10-01-193945-jev-classification-closeout.md)
is the entry point for results, limitations, evidence locations and reopening
conditions; it is not a classifier-switch instruction.

### Operator-degraded entry

A named key in the `degraded` block of the run summary, signaling that a known condition was tolerated rather than treated as a failure. Naming convention: `<condition>:<detail>` so operators can pattern-match by condition prefix.

The pattern matters because operators triaging failures want to grep a stable prefix (e.g., `missing_brand_keywords:`) rather than read full messages.

## Flagged ambiguities

- "query id" was used for both the v1.6 `Q`-string ids (`Q1`..`Q6`) and the current short-code call ids (`A`, `B1`..`B3`, `C1`..`C3`). The short-code call id is canonical; `Q`-string references in older docs are historical-only.
- "call" was used for both the *plan* unit (one fetch+classify cycle) and the *type* (account vs brand-wide). Both are in use; the type is named "call kind" to disambiguate.
- "Backfill" alone had named three things: X post backfill, Backfiller data source collection into the backfill database, and Backfill transfer into production. Use the specific term. Schema migrations that fill new columns (for example migration `0006` of the posts denormalization) are a separate, generic use; name the migration instead.
- "Through production" had been used for both a Git push and a verified deployment. It names the delivery endpoint; the selected route governs intermediate steps, and service deployment evidence establishes that the endpoint was reached.

## Enrichment provider routing

The rule that keeps scheduled translation, classification, relevancy, and
signal work on the intended provider.

### Rule

**A non-null role value in `config.yaml` wins. A null or omitted value may use
the matching `X_MONITOR_*` role override, followed by the committed DeepSeek
default. Shared Anthropic environment values do not redirect enrichment.**

The rule keeps model and endpoint selection in the same role-specific config
object and prevents a stale process-wide key or URL from silently changing the
provider.

### Resolution chain (translator client)

`build_translator_client_from_env` resolves the translator's base URL as:

1. `cfg.llm.translator_base_url` when non-null
2. otherwise `X_MONITOR_TRANSLATOR_BASE_URL`
3. otherwise `https://api.deepseek.com/anthropic`

The production model name is `cfg.llm.translator_model`, whose committed yaml
value is `deepseek-v4-flash`. A non-null YAML value wins over
`X_MONITOR_TRANSLATOR_MODEL`; the environment value applies when the yaml field
is omitted or null, and the Pydantic default is also `deepseek-v4-flash`. The
model name and base URL are independent — a yaml `null` for one does not block
the environment fallback for the other. Production classification follows the
same rule through `cfg.llm.classifier_model` and
`cfg.llm.classifier_base_url`; relevancy and signal roles are also pinned to
`deepseek-v4-flash`.

### Translator base URL

The endpoint the translator pipeline calls for the message-translate stage.
Set it through `config.yaml llm.translator_base_url`, or through
`X_MONITOR_TRANSLATOR_BASE_URL` when the YAML field is omitted/null. The
classifier has the parallel `classifier_base_url` field and
`X_MONITOR_CLASSIFIER_BASE_URL` override.

*Avoid:* `translator_endpoint` — the canonical name is base URL, matching the Anthropic SDK's `base_url` parameter.

## Trend narratives

Vocabulary for the all-brand, why-first headline system generated after
eligible committed harvest cycles. The detailed behavioral contract is in
`docs/reference/headline-trend-narratives.md`.

### Trend analysis snapshot

The immutable, bounded all-brand result for one source-cycle, fixed window,
and fact cutoff. It contains one compact dossier per tracked brand: baseline
quality, quantitative facts, shape summaries, aggregate corpus phrases, and a
bounded evidence sample. The complete snapshot is persisted on
`TrendNarrativeRun`; only closed stage-specific projections cross the LLM
boundary.

### Brand dossier

The compact, Python-computed account of one tracked brand in a snapshot. It
keeps arithmetic and eligibility deterministic while giving the editor the
dated post text needed to infer why conversation changed. Every tracked brand
receives an explicit eligible, no-content, or data-quality-unavailable outcome.

### Rank, editor, and critic calls

The three bounded LLM stages for one run. Rank orders every eligible brand
without dropping any. Editor calls process deterministic batches of at most
five brands and draft bilingual headline and secondary copy. Matching critic
calls approve, repair, or hold each brand using the same closed packet. Python
validates schema, IDs, exact numeric ownership, completeness, and budgets; the
critic owns semantic support, causality, proportionality, quote fidelity, and
translation equivalence.

### Provider-call entitlement

The append-only `TrendNarrativeProviderCall` reservation for one unique
`(run, stage, batch)` before network transport starts. Reservation, send,
completion, ambiguity, and failure are distinct states. A 20-brand run needs
one rank call plus four editor and four critic calls: nine total, with no repair
or browser-triggered calls.

### Work slot

The per-window `TrendNarrativeWorkSlot` that owns one active source-cycle and
at most one newer queued cutoff. Its expiring claim and monotonic fence prevent
duplicate workers from publishing the same work and let a newer cutoff replace
older queued work without unbounded backlog growth.

### Visible run and last-good brand narrative

`TrendNarrativeVisibleRun` points to the one monotonic visible all-brand run
for a window. Each approved `BrandTrendNarrative` is immutable. A held or
failed new attempt keeps its previous brand-specific `last_good`, so one bad
brand cannot erase the other brands or the prior good copy.

### Why-first trend headline

A trend headline whose primary claim explains what people are discussing and
why the selected brand is notable when recurring content supports that
judgment. Quantity, rate, sentiment, engagement, and trajectory shape provide
validation or additional color; they do not automatically lead the headline
merely because they are easier to measure. A quiet or unsupported window still
gets a candid headline without a fabricated reason.

### Relative leader and absolute materiality

The relative leader is the strongest supported story among eligible brands for
a window, even when every brand is quiet. Absolute materiality describes the
size of that leader's movement using window-specific language such as flat,
small, meaningful, or sharp. Ranking a relative leader never authorizes the
headline to exaggerate its absolute materiality. The default view shows the
top two supported brands; explicit brand filters show those brands from the
same already-generated run.

## Provider measurements

### Model history cohort

A dated, fixed selection of canonical models whose history is being collected or compared.
Membership records the selection rule, model identities, date basis and cutoff so a resumed collection uses the same models.
Provider coverage gaps do not remove a model from the selection.

### Provider crosswalk

A reviewed link between a provider's identifier and our canonical product, account or other measurement subject.
The link records ownership and evidence; matching display names alone does not establish identity.
A family repository can support several model versions without making those versions one product.

### Smart-Matcher

The single entry point that resolves a name against our own records instantly, and for a newly discovered release queues one bounded outside search whose match goes through Crosswalk admission.
Its internal stages are identify (SmartIdentifier), search and connect (Smart-Connector); names it holds are graded confirmed, corroborated or observed by their evidence.
Each empty field on a release is triaged as fillable, not applicable, blocked or unknown before any search, so a gap always ends with a value or a recorded reason.
First build (December 8, 2026, `core/smart_matcher.py`): identify links a finding to an existing Product only through a confirmed or corroborated name under the finding's verified brand (a bare token such as "M4" counts only when that brand qualifies it, "MiniMax M4"; a name without a brand is a lead, not a link), or as the observed alias of the one named sibling finding on the same brand and category within six hours; it never creates a Product or calls a provider. The follow-up (gap triage and the re-check) runs from the detection drain after identity, once per release.
Gap decisions are dated `release_context` claims on the finding's source (`pulse-gap-triage-v1`); the one delayed re-check for expected open weights is a `release-hf-search` collection job linked to the finding claim and due at the earlier of a source-stated weights date or three days after discovery.

### Subscription plan

Commercial terms (price, quota, tier) on top of an access channel such as `hosted_app` or `api`; not a Product and not a channel of its own (owner rule, December 7, 2026).
A plan is an offering of category `other` whose whole name includes its tier ("Kimi Go", "Higgsfield Plus"); `variant` is a model concept and stays empty on it.
The model a plan delivers, when the source names it, is its own model-category finding on the same channel, related to the plan as a tier.

### Collection job

Reviewed instructions for a collection, including its source, scope, schedule and limits.
Execution records describe what happened when those instructions were attempted, while scoped checkpoints record committed progress for recovery.
This separates the intended collection from its individual attempts.

### Reference week

The earliest seven consecutive completed post-launch dates for which all three
selected release-response lines have actual data. Each line uses its own raw
mean over those same dates. Display smoothing and date-range controls do not
change those means. A correction to source evidence changes the reference revision.

### Net rolling-counter change

The signed difference between adjacent observed HF 30-day download counters.
An increase does not establish the number of newly generated downloads: old
downloads are also leaving the rolling window. Missing adjacent snapshots create
a gap rather than an estimated daily allocation.

### Endpoint revision

A provider's update of an exported report, identified by source update time and
canonical JSON body hash. OpenCode updates UTC daily totals hourly. Repeated
snapshots are revisions of one daily window, not independent hourly usage.
Unchanged values retain the original observation; each successful check retains
references and its own retrieval time. Current-day reports have an incomplete end.

### Measurement contract

A reviewed, immutable definition of which provider identifiers map to which
measurement subjects and which metric definitions are collected for them,
identified by a hash of that definition.
*Avoid:* collection contract, numeric contract

Every stored measurement belongs to the contract it was collected under, and
readers select values through a contract's reviewed mappings, so values
collected under one contract are not visible through another. Changing a
reviewed input creates a new contract instead of editing the old one. The
identity hash also covers database-local references, so the same reviewed
definition rebuilt in another database gets a different hash while its catalog,
mapping and methodology digests still match.

### Measurement contract pin

A reviewed comparison's explicit reference to an immutable measurement contract
by ID and hash. It reuses retained evidence under identical source definitions
and identities. The current comparison still needs its own review and use rights;
an operational forecast cutoff must exclude later reviews and imports.

## x-monitor deployment

Vocabulary scoped to the launchd-based deployment story — the two LaunchAgents, the pause sentinel, and the in-process lockfile that prevents overlapping cycles.

### LaunchAgent

A macOS launchd unit file (`.plist`) registered in `~/Library/LaunchAgents/` that launchd runs on a trigger. The x-monitor service uses two agents whose names describe what they fire on: `com.fuchitalee.x-monitor.harvest` (quarter-hour `StartCalendarInterval`) and `com.fuchitalee.x-monitor.config-reload` (`WatchPaths` on `config.yaml`).

The agent's name is the operator's first point of orientation — it determines which log file to read, which plist to unload, and which wrapper script's behavior to inspect. Agents are renamed by editing the plist's `Label` key and the install scripts that `cp` it into `~/Library/LaunchAgents/`; the operator must `launchctl unload` the old Label before the new one can take effect.

### Pipeline lock

A `fcntl.flock` advisory lock held on `data/runs/LOCK` for the duration of one `python -m x_monitor run` cycle. A second concurrent cycle sees the lock held and exits 0 with `degraded:already_running: true` in its run JSON rather than double-spending the daily TwitterAPI.io budget.

The lock file is opened as FD 3 by the running process; `lsof data/runs/LOCK` shows the owner. If a cycle hangs (e.g. on the TwitterAPI.io SSL read), the lock is held until the process is killed. SIGTERM releases the FD cleanly; SIGKILL also works but skips Python's atexit cleanup.

### Pause sentinel

A zero-byte file at `/tmp/x-monitor-paused` whose presence gates all pipeline runs. Both wrapper scripts (`deploy/run-pipeline-watchpaths.sh`, `deploy/run-pipeline-with-notify.sh`) check for it as the first action and `exit 0` without touching TwitterAPI.io if present.

The sentinel is invisible from `launchctl list` output — a paused pipeline looks like a quiet one to launchd. `touch /tmp/x-monitor-paused` halts both agents cleanly without unloading them; `rm /tmp/x-monitor-paused` resumes. `/tmp` is persistent across reboots on macOS unless explicitly purged, so the sentinel survives restarts.
