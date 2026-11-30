# Four release posts after five staging repairs

All four source posts produced a named card on the staging Pulse page. The five checks below cover classification, saving release evidence, collecting the cited repository and attaching an availability update to the existing release. The first trial still stands at two named cards out of four and zero measured charts within 15 minutes. These follow-up runs used the same four posts.

| Check | What staging proved |
|---|---|
| **ERNIE Evolve** · 2119798507867644076 | The original content answer failed validation in a shared batch while Kimi passed. The retry now gives the affected post its own model request for each of the two normal classifier roles. Fresh posts still share batches, and the existing call budget applies. Staging accepted both the ERNIE and Wenxin brand judgments. Pulse rendered ERNIE Evolve as a Baidu agent, linked to staging Product 2437. The release and Product produced zero model collection jobs. |
| **MiniMax H3-Image** · 2120158341229928576 | Feed classification had already succeeded. The failure was in the structure of the subsequent extraction answer, before the writer. The direct Pulse release request now asks the provider to return a bounded list of records. Each includes the source quote and a name that may be null. The existing writer still verifies the source. On the final run a single release request produced MiniMax H3-Image, linked to staging Product 2436. Pulse rendered it as a model. The release-only retry reused the completed feed classification. |
| **RealDenseFace publisher** · 2120350815869083908 | Replaying the original saved answer retained the exact source wording “Zhejiang University’s CAD&CG lab” as the reported publisher. The database keeps the reporter’s quote and post URL. The catalog still has an unresolved Brand and Company for this release. |
| **RealDenseFace repository** · same post | The GitHub collector fetched the exact repository, `LinzhouLi/RealDenseFace`, in one request. Staging has one successful repository job and a separate follow-up for the GitHub account. The source also linked a Hugging Face Space as a demo. The database has zero Hugging Face model mappings from that link. |
| **Kimi K3.1 Pro on Bedrock** · 2120344750003785801 | The availability report points to Product 2425 and original release `e1e76a59-60c7-4748-bcf4-105e85495002`. The source has exactly one active dossier. Pulse rendered the original card and omitted the superseded update card. This count is scoped to this post. |

## What the first failures tell us

The original ERNIE and MiniMax failures retained the role, timing and token usage. Their rejected answer bodies were unavailable. The failed steps are known. The exact fields that triggered rejection remain unknown. ERNIE’s three reconstructed two-post requests all passed. Their input was eight tokens longer than the original. Two retries of MiniMax’s original release input also passed before the change. One separate diagnostic request hit a provider rate limit.

The ERNIE fix addresses recovery. A regression test deliberately supplied an unsupported promotion quote for one of two posts. The test models a possible failure, and the original rejected quote is unknown. The classifier kept the completed sibling, marked only the affected post for retry and validated its new answer. In staging we reset only ERNIE’s work item to the recorded failure state, leaving its saved judgments intact, and observed the ordinary worker select it for an isolated retry. This establishes recovery under the existing budget. First-pass classification accuracy remains unmeasured.

For MiniMax, the provider accepted the stricter output format on its ordinary release request and supplied the category, repository, novelty and source evidence. An unnamed offering can still carry a null name. Empty results, malformed records and unsupported quotations remain subject to the existing validation. MiniMax used one extraction call on its final run.

## What remains

MiniMax still has no measured external chart on Pulse. Its extraction supplied unknown release-date precision. The chart reader reported incomplete release evidence. The next test is one first-party launch reaching a verified release date, exact datasource identity and a measured value on Pulse within 15 minutes of intake. The wider 20-candidate test follows that proof. RealDenseFace’s lab attribution provides evidence for future ownership verification.

## How to reproduce the checks

The guarded jobs ran on staging services with the staging database. They used an isolated copy of base `1e42a9ea6467c3c702c564f51fc857eaa2462620` and verified the hash of each changed file. The final patch SHA-256 is `d7dcc817341b3a4772624ee2d8a6898fd28ae6c4bedfeef06fbca1a3e1136364`. The work ran only in staging. Production stayed read-only and the staging harvest cron stayed suspended.

The final release writer finished at 13:45:01 JST on November 30. The web verification finished at 13:46:35 JST and found four named cards. It followed pagination to the actual rendered card on each page. Staging reserved $0.335010 during the five-fix investigation, bringing cumulative reservations to $1.768922 against Allen’s $20 cap. The final MiniMax request reported an estimated $0.00016644. Reservations and provider estimates measure different things.

The broader suite passed 462 tests with seven warnings about the local static-files directory. The feature branch passed 121 focused tests, and both saved-answer replays passed with the repository’s reference fixtures. These sets overlap. The final change allowing a null model name also passed the adapter and unnamed-release writer checks. A whole-file lint comparison returned the same 120 findings before and after. Two preliminary local test invocations used mismatched branch fixtures or omitted the reference data setup. Rerunning them with the matching database and fixtures passed. [Broad suite](/tmp/pw-five-fixes-1130/broad.txt) · [Feature suite](/tmp/pw-five-fixes-1130/final-feature.txt) · [Saved-answer replays](/tmp/pw-five-fixes-1130/final-saved-replays2.txt)

[Original first-pass results](2026-11-30-112032-pcpool-four-oneshot-results.md) · [Scoped staging evidence](2026-11-30-134051-pulse-five-fixes-staging-evidence.json)
