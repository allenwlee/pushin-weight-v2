# Prepared reader launch workload

Revision `e862a06ac598093acdb1e9989fbfff2e0145a86c`. Cache state: live-original.
Standing visible tabs at end: 50/50.

[Navigation attempts](attempts.csv) · [Poll attempts](polls.jsonl) · [Conditions](conditions.json)

| Page | Profile | Attempts | First useful ≤ 2.5 s | Failures | Timeouts | TTFB p50 / p75 ms | Useful p50 / p75 ms | All panels p50 / p75 ms |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Homepage | desktop | 38 | 38 | 0 | 0 | 158.6 / 196.1 | 462.5 / 594.0 | — |
| Homepage | mobile | 38 | 38 | 0 | 0 | 155.4 / 176.1 | 449.0 / 546.0 | — |
| General | desktop | 37 | 37 | 0 | 0 | 172.0 / 181.6 | 331.0 / 515.0 | 353.0 / 516.0 |
| General | mobile | 37 | 37 | 0 | 0 | 144.7 / 155.0 | 309.0 / 345.0 | 325.0 / 364.0 |

Browser recorded 1500 chart/feed poll results, with 0 failures.
The SQL samples cover the request thread. General can also query in panel worker threads.

## Verification receipt

The two workers each ran a separate Gunicorn instance on loopback. Desktop and mobile are viewport profiles in headless Chromium. The 156-post fixture plus one 208-post replay demonstrates this controlled workload. Production database cardinality and user network latency are outside the measurement.

Each standing tab produced at least 15 chart polls and at least as many feed polls. Browser navigations returned 502 or 503 on 0 attempts. The two Gunicorn logs recorded 0 worker timeouts.

The fixture writes and completed scheduled ledger committed in 1158.5 ms starting two minutes into the test. The regular maintenance command completed in 805.7 ms starting seven minutes into the test.

[Worker and coverage checks](verification.json) · [Harvest replay](harvest.json) · [Maintenance replay](maintenance.json) · [Request-thread SQL samples](request-sql.jsonl) · [Fixture digests](fixture-digests.json)

| Endpoint | Server duration p50 / p75 ms | SQL calls p50 / p75 | SQL wall time p50 / p75 ms |
| --- | ---: | ---: | ---: |
| `/` | 155.4 / 181.6 | 84.0 / 96.0 | 55.8 / 61.0 |
| `/general/` | 156.1 / 172.5 | 13.0 / 13.0 | 29.2 / 34.9 |
| `/chart.html` | 55.9 / 63.2 | 13.0 / 13.0 | 21.0 / 23.0 |
| `/feed/` | 65.3 / 74.2 | 26.0 / 26.0 | 30.9 / 34.7 |
