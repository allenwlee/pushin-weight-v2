# Prepared reader launch workload

Revision `bcc16da82b17a74708ae108e1b34da4d25ff0460`. Cache state: primed; Home=true, General=false.
Standing visible tabs at end: 50/50.

[Navigation attempts](attempts.csv) · [Poll attempts](polls.jsonl) · [Conditions](conditions.json)

| Page | Profile | Attempts | First useful ≤ 2.5 s | Failures | Timeouts | TTFB p50 / p75 ms | Useful p50 / p75 ms | All panels p50 / p75 ms |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Homepage | desktop | 38 | 38 | 0 | 0 | 171.8 / 199.7 | 538.5 / 690.0 | — |
| Homepage | mobile | 38 | 38 | 0 | 0 | 162.0 / 183.7 | 467.0 / 643.0 | — |
| General | desktop | 37 | 37 | 0 | 0 | 195.3 / 238.6 | 414.0 / 632.0 | 421.0 / 633.0 |
| General | mobile | 37 | 37 | 0 | 0 | 168.8 / 191.2 | 347.0 / 485.0 | 352.0 / 485.0 |

Browser recorded 1500 chart/feed poll results, with 0 failures.
The SQL samples cover the request thread. General can also query in panel worker threads.

## Verification receipt

The two workers each ran a separate Gunicorn instance on loopback. Desktop and mobile are viewport profiles in headless Chromium. The 156-post fixture plus one 208-post replay demonstrates this controlled workload. Production database cardinality and user network latency are outside the measurement.

Each standing tab produced at least 15 chart polls and at least as many feed polls. Browser navigations returned 502 or 503 on 0 attempts. The two Gunicorn logs recorded 0 worker timeouts.

The fixture writes and completed scheduled ledger committed in 1361.9 ms starting two minutes into the test. The regular maintenance command completed in 1935.2 ms starting seven minutes into the test.

[Worker and coverage checks](verification.json) · [Harvest replay](harvest.json) · [Maintenance replay](maintenance.json) · [Request-thread SQL samples](request-sql.jsonl) · [Fixture digests](fixture-digests.json)

| Endpoint | Server duration p50 / p75 ms | SQL calls p50 / p75 | SQL wall time p50 / p75 ms |
| --- | ---: | ---: | ---: |
| `/` | 165.7 / 187.0 | 80.0 / 122.0 | 63.3 / 75.6 |
| `/general/` | 184.3 / 210.5 | 13.0 / 13.0 | 32.0 / 41.7 |
| `/chart.html` | 103.5 / 129.7 | 13.0 / 43.0 | 23.7 / 41.5 |
| `/feed/` | 97.8 / 113.8 | 51.0 / 63.0 | 41.2 / 48.8 |

[Primed scope checks at both HTTP instances](hit-and-scope.json)

The replayed harvest settled 300.3 seconds before its homepage chart was published. [Publication details](publication.json)
