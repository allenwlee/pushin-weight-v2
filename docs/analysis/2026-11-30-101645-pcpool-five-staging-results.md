# Five fresh Pulse candidates through staging

November 30, 2026 · 09:57–10:14 JST · Three iterations on the same five source posts

**One of five cases met its full expectation.** Pulse correctly withheld the speculative GLM release. Three other posts reached Pulse, but none of the four genuine announcements or availability updates linked a post to its Product. The known Kimi Product was already in staging. The new Sulphur Product appeared in the catalog during the test. Neither acquired the expected post link. No cohort chart showed a measured value.

## What each post proved

| Frozen candidate | Expected | Observed on staging |
|---|---|---|
| Sulphur-3, 2125416389184024719 | Resolve a previously unknown video model and its publisher, distinguish MiniMax as the base model, and produce a chart measurement within 15 minutes. | The first pass fetched the exact Hugging Face repository about 22 seconds after intake. At the deadline of 10:13:22 JST, the post had zero Product links, zero confirmed publisher-identity claims of the tested kind and zero joined metric values. Later, catalog Product 2435 had the exact repository and an empty Brand and Product type. Pulse still showed “language model” and pending ownership. |
| Seedance 2.5 Flash on Clico, 2122881675810234636 | Recognize distribution, retain the full name and attach the update to the offering once. | The feed classifier called the post marketing. Targeted processing of the known candidate recognized availability. Replaying its saved answer recovered the adjacent `@seedance` from the post. Both “2.5 Flash” and “seedance 2.5 Flash” were visible on the same Pulse page, with separate dossiers and no linked Product. |
| Kimi K3.1 Pro on Amazon Bedrock, 2120322827555647713 | Attach the hosting update to existing Moonshot Product 2425. | The final model answer gave the right name, publisher and availability. The validator returned `targeted_release_excerpt_ambiguous`. The source repeats the name and contains an invisible separator. No release finding reached Pulse. The exact cause of the ambiguity still needs an offline replay. |
| Angelo 2.0, 2122898846581985565 | Identify the Blender agent, retain its software identity and exclude it from model measurement. | The final pass produced an agent release card and zero model measurement jobs. Product, Brand and Company remained unresolved. Pulse did not attach the offering to NVIDIA, the tracked brand on the feed post. |
| GLM-5.5 rumor, 2122892086857138487 | Withhold a launch inferred from a tool credit in someone else's code change. | The first two extraction attempts failed validation. The third succeeded with an explicit empty record list. No release dossier or Product link was created. |

## What changed over the three passes

1. The ordinary classification path produced a Sulphur card with the wrong category and no Product link. Its separate Hugging Face acquisition job fetched the repository. The chart collector selected one dossier and qualified zero.
2. Targeted processing recognized the Clico availability update using the incomplete product name. Kimi and Angelo hit HTTP 429 rate limits. The GLM answer failed the expected response format. The chart collector selected two dossiers and qualified zero.
3. The candidate added source-bound name completion, explicit instructions for rumors, distributor updates and media models, and a route from an exact repo to a publisher named on its model card. This pass reused Clico's saved answer, retried the three unresolved extractions and ran the scoped acquisition and chart paths. The four displayed cards rendered on the paginated Pulse pages, and all four chart requests returned HTTP 400 with incomplete release evidence. There were four visible cards across three posts because Clico appeared twice.

The final recovery fetched Sulphur's pinned model card and searched the account it named. Both HTTP requests returned 200. The successful connection alone does not establish what the X search returned. Five related Hugging Face acquisition runs each recorded one successful request. Four retained an observation. No cohort-linked metric values were recorded. The missing ranking credential limits conclusions about that particular source. The observed failures occurred before chart eligibility.

## What to fix using the saved evidence

Start with three reproducible cases. Replay Kimi's answer against the literal post and isolate where the excerpt becomes ambiguous. Replay both Seedance names against the same source and require a single current Pulse card while retaining the earlier evidence. Trace Sulphur's saved repository and model card through Product 2435 and the owner check, distinguishing a known repository owner from an independently verified X account. A known Product identifier should survive the wait for publisher verification. Keep Angelo's exclusion and the GLM rumor as regression cases.

## Verification and spending

The five real posts and their expected outcomes were frozen before reading their Pulse outcomes. This was a deliberately varied test of failure modes. Its 1/5 result does not estimate success across the whole pool. The 15-minute observation includes time between guarded staging jobs and does not measure ordinary production scheduling.

The local regression suites passed 294 tests, with one warning. The staging runner reserved an additional $0.410611 across 31 request slots. The shared allowance stood at $1.157029 reserved against Allen's $20 cumulative cap. Reservations are budget accounting, not provider invoices. Production access was read-only. The changes remain uncommitted.

The last three Render staging one-offs were `job-dc6cq4gu01pc73bvafn0` for extraction, `job-dc6cr995efls73b9rm4g` for recovery, and `job-dc6crlnf3r2c739maik0` for the Pulse and chart checks. The local evidence directory contains the original five post IDs, fixture expectations, source checks, job receipts, database snapshots, timed measurement, verified source digests and test output. [Round receipts](/tmp/pw-pcpool-five-20261130/receipts.json) · [Final database audit](/tmp/pw-pcpool-five-20261130/full-audit-final.json) · [Pulse page and chart checks](/tmp/pw-pcpool-five-20261130/verify-3-brief) · [15-minute check](/tmp/pw-pcpool-five-20261130/timed-sulphur.json)
