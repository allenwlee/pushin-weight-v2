# Prepared reader first-load measurements

Revision `aa57a30808934ca0343444457c9b425d59e27f1d` served primed homepage and General components at the fixture cutoff. Each navigation opened a fresh browser context.
This single-instance fixture comparison measures first navigations. The concurrent launch workload is a separate acceptance run.

[Raw attempts](attempts.csv) · [Conditions](conditions.json)

| Page | Profile | Attempts | Failures | Timeouts | TTFB p50 / p75 (ms) | Useful p50 / p75 (ms) | All panels p50 / p75 (ms) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Homepage | desktop | 20 | 0 | 0 | 80.9 / 81.6 | 279.5 / 281.0 | — |
| Homepage | mobile | 20 | 0 | 0 | 80.5 / 81.1 | 279.5 / 281.0 | — |
| General | desktop | 20 | 0 | 0 | 93.3 / 93.7 | 237.5 / 242.0 | 240.5 / 246.0 |
| General | mobile | 20 | 0 | 0 | 92.0 / 93.4 | 236.0 / 238.0 | 239.0 / 241.0 |
| Dashboard Each | desktop | 20 | 0 | 0 | 82.0 / 83.8 | 275.0 / 277.0 | — |
| Dashboard Each | mobile | 20 | 0 | 0 | 81.3 / 81.6 | 275.0 / 276.0 | — |
| Chatter | desktop | 20 | 0 | 0 | 23.2 / 23.4 | 115.0 / 121.0 | — |
| Chatter | mobile | 20 | 0 | 0 | 23.0 / 23.2 | 115.0 / 115.0 | — |
| Pulse | desktop | 20 | 0 | 0 | 32.3 / 32.8 | 145.0 / 145.0 | — |
| Pulse | mobile | 20 | 0 | 0 | 31.9 / 32.3 | 142.5 / 144.0 | — |

## Paired first-load comparison

Base revision `e862a06ac598093acdb1e9989fbfff2e0145a86c` and measured application revision `aa57a30808934ca0343444457c9b425d59e27f1d`.
[Baseline report and raw attempts](../2026-12-03-090000-prepared-reader-first-load-baseline/README.md) · [Candidate raw attempts](attempts.csv)

Each timing cell shows baseline → candidate for p50 / p75 in milliseconds, followed by absolute and percentage changes. Unsuccessful visits are counted in the last column.

| Page | Profile | First byte | First useful content | All General panels | Errors |
| --- | --- | --- | --- | --- | --- |
| Homepage | desktop | 90.9 / 93.2 → 80.9 / 81.6 (-10.0 / -11.7 ms, -11.0% / -12.5%) | 301.5 / 312.0 → 279.5 / 281.0 (-22.0 / -31.0 ms, -7.3% / -9.9%) | — | 0 → 0 (+0) |
| Homepage | mobile | 91.4 / 93.7 → 80.5 / 81.1 (-10.8 / -12.7 ms, -11.9% / -13.5%) | 301.0 / 306.0 → 279.5 / 281.0 (-21.5 / -25.0 ms, -7.1% / -8.2%) | — | 0 → 0 (+0) |
| General | desktop | 98.4 / 99.6 → 93.3 / 93.7 (-5.2 / -5.9 ms, -5.3% / -5.9%) | 245.5 / 248.0 → 237.5 / 242.0 (-8.0 / -6.0 ms, -3.3% / -2.4%) | 250.5 / 258.0 → 240.5 / 246.0 (-10.0 / -12.0 ms, -4.0% / -4.7%) | 0 → 0 (+0) |
| General | mobile | 97.7 / 98.8 → 92.0 / 93.4 (-5.7 / -5.4 ms, -5.8% / -5.5%) | 243.0 / 249.0 → 236.0 / 238.0 (-7.0 / -11.0 ms, -2.9% / -4.4%) | 251.5 / 259.0 → 239.0 / 241.0 (-12.5 / -18.0 ms, -5.0% / -6.9%) | 0 → 0 (+0) |
| Dashboard Each | desktop | 87.6 / 90.2 → 82.0 / 83.8 (-5.6 / -6.4 ms, -6.4% / -7.1%) | 276.0 / 277.0 → 275.0 / 277.0 (-1.0 / +0.0 ms, -0.4% / +0.0%) | — | 0 → 0 (+0) |
| Dashboard Each | mobile | 85.4 / 87.9 → 81.3 / 81.6 (-4.0 / -6.3 ms, -4.7% / -7.2%) | 274.0 / 276.0 → 275.0 / 276.0 (+1.0 / +0.0 ms, +0.4% / +0.0%) | — | 0 → 0 (+0) |
| Chatter | desktop | 24.6 / 24.9 → 23.2 / 23.4 (-1.5 / -1.5 ms, -5.9% / -6.1%) | 119.5 / 122.0 → 115.0 / 121.0 (-4.5 / -1.0 ms, -3.8% / -0.8%) | — | 0 → 0 (+0) |
| Chatter | mobile | 24.4 / 25.0 → 23.0 / 23.2 (-1.4 / -1.8 ms, -5.8% / -7.3%) | 117.0 / 121.0 → 115.0 / 115.0 (-2.0 / -6.0 ms, -1.7% / -5.0%) | — | 0 → 0 (+0) |
| Pulse | desktop | 34.8 / 36.3 → 32.3 / 32.8 (-2.5 / -3.5 ms, -7.3% / -9.7%) | 151.5 / 156.0 → 145.0 / 145.0 (-6.5 / -11.0 ms, -4.3% / -7.1%) | — | 0 → 0 (+0) |
| Pulse | mobile | 34.9 / 35.3 → 31.9 / 32.3 (-2.9 / -3.0 ms, -8.4% / -8.6%) | 151.0 / 153.0 → 142.5 / 144.0 (-8.5 / -9.0 ms, -5.6% / -5.9%) | — | 0 → 0 (+0) |

Fixture comparisons use loopback Chromium, the same pinned external scripts, the same PostgreSQL data and clock, and the same web worker count. Production timing also depends on the visitor’s network, database size, and serving load.

## Homepage window transitions

The same fixture opened at 365 days and exercised five window changes in each browser profile. The timing starts at the click and ends when the chart and Pulse both report the selected window. Each cell is one observed transition per revision.

| Profile | Window change | Baseline | Candidate | Candidate HTTP |
| --- | --- | ---: | ---: | ---: |
| desktop | 365d → 30d | 269 ms | 174 ms | 200 |
| desktop | 30d → 7d | 145 ms | 125 ms | 200 |
| desktop | 7d → 1d | 186 ms | 124 ms | 200 |
| desktop | 1d → 365d | 154 ms | 88 ms | 200 |
| desktop | 365d → 1d | 157 ms | 124 ms | 200 |
| mobile | 365d → 30d | 190 ms | 112 ms | 200 |
| mobile | 30d → 7d | 156 ms | 122 ms | 200 |
| mobile | 7d → 1d | 118 ms | 77 ms | 200 |
| mobile | 1d → 365d | 99 ms | 83 ms | 200 |
| mobile | 365d → 1d | 98 ms | 81 ms | 200 |
