# Prepared reader launch workload

Revision `aa57a30808934ca0343444457c9b425d59e27f1d`. Cache state: primed; Home=true, General=true.
Standing visible tabs at end: 50/50.

[Navigation attempts](attempts.csv) · [Poll attempts](polls.jsonl) · [Conditions](conditions.json)

| Page | Profile | Attempts | First useful ≤ 2.5 s | Failures | Timeouts | TTFB p50 / p75 ms | Useful p50 / p75 ms | All panels p50 / p75 ms |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Homepage | desktop | 38 | 38 | 0 | 0 | 120.9 / 124.2 | 385.0 / 418.0 | — |
| Homepage | mobile | 38 | 38 | 0 | 0 | 121.3 / 123.6 | 385.0 / 420.0 | — |
| General | desktop | 37 | 37 | 0 | 0 | 147.9 / 154.1 | 306.0 / 379.0 | 334.0 / 383.0 |
| General | mobile | 37 | 37 | 0 | 0 | 127.9 / 130.8 | 269.0 / 292.0 | 305.0 / 320.0 |

Browser recorded 1500 chart/feed poll results, with 0 failures.
The SQL samples cover the request thread. General can also query in panel worker threads.

## Verification receipt

The two workers each ran a separate Gunicorn instance on loopback. Desktop and mobile are viewport profiles in headless Chromium. The 156-post fixture plus one 208-post replay demonstrates this controlled workload. Production database cardinality and user network latency are outside the measurement.

Each standing tab produced at least 15 chart polls and at least as many feed polls. Browser navigations returned 502 or 503 on 0 attempts. The two Gunicorn logs recorded 0 worker timeouts.

The fixture writes and completed scheduled ledger committed in 1256.6 ms starting two minutes into the test. The regular maintenance command completed in 1558.5 ms starting seven minutes into the test.

[Worker and coverage checks](verification.json) · [Harvest replay](harvest.json) · [Maintenance replay](maintenance.json) · [Request-thread SQL samples](request-sql.jsonl) · [Fixture digests](fixture-digests.json)

| Endpoint | Server duration p50 / p75 ms | SQL calls p50 / p75 | SQL wall time p50 / p75 ms |
| --- | ---: | ---: | ---: |
| `/` | 120.3 / 122.4 | 80.0 / 92.0 | 42.9 / 44.6 |
| `/general/` | 138.8 / 149.4 | 19.0 / 19.0 | 31.5 / 36.7 |
| `/chart.html` | 73.0 / 76.3 | 13.0 / 13.0 | 17.1 / 18.7 |
| `/feed/` | 77.2 / 82.5 | 51.0 / 63.0 | 34.0 / 36.1 |

[Primed scope checks at both HTTP instances](hit-and-scope.json)

The replayed harvest settled 300.0 seconds before its homepage chart was published. [Publication details](publication.json)

[Source generation after fixture harvest and before publication](source-transition.json)

Redis lookup counters include priming and metadata. They measure key presence separately from application-level acceptance against the source generation. [Redis counters](redis-keyspace.json)

A separate loopback fixture invalidated the prepared chart and delayed each live chart build by 1.25 seconds in PostgreSQL. The initial page kept the feed visible. The browser requested the chart automatically and reached useful content in 2730 ms while three further source updates committed. [Chart recovery proof](chart-churn.json)

## Paired comparison

Both workloads used matching [baseline fixtures](../2026-12-03-191000-prepared-reader-normal-load-baseline/fixture-digests.json), timings, browser profiles and two separate loopback app instances.

| Page | Viewport | Baseline useful p50 / p75 ms | Candidate useful p50 / p75 ms | p50 delta ms | p75 delta ms | Failures before → after |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Homepage | desktop | 462.5 / 594.0 | 385.0 / 418.0 | -77.5 (-16.8%) | -176.0 (-29.6%) | 0 → 0 |
| Homepage | mobile | 449.0 / 546.0 | 385.0 / 420.0 | -64.0 (-14.3%) | -126.0 (-23.1%) | 0 → 0 |
| General | desktop | 331.0 / 515.0 | 306.0 / 379.0 | -25.0 (-7.6%) | -136.0 (-26.4%) | 0 → 0 |
| General | mobile | 309.0 / 345.0 | 269.0 / 292.0 | -40.0 (-12.9%) | -53.0 (-15.4%) | 0 → 0 |
