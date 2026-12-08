# Prepared reader first-load measurements

Revision `e862a06ac598093acdb1e9989fbfff2e0145a86c`. Cache state: pre-change fixed fixture, fresh browser context per navigation.
This single-instance fixture comparison measures first navigations. The concurrent launch workload is a separate acceptance run.

[Raw attempts](attempts.csv) · [Conditions](conditions.json)

| Page | Profile | Attempts | Failures | Timeouts | TTFB p50 / p75 (ms) | Useful p50 / p75 (ms) | All panels p50 / p75 (ms) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Homepage | desktop | 20 | 0 | 0 | 90.9 / 93.2 | 301.5 / 312.0 | — |
| Homepage | mobile | 20 | 0 | 0 | 91.4 / 93.7 | 301.0 / 306.0 | — |
| General | desktop | 20 | 0 | 0 | 98.4 / 99.6 | 245.5 / 248.0 | 250.5 / 258.0 |
| General | mobile | 20 | 0 | 0 | 97.7 / 98.8 | 243.0 / 249.0 | 251.5 / 259.0 |
| Dashboard Each | desktop | 20 | 0 | 0 | 87.6 / 90.2 | 276.0 / 277.0 | — |
| Dashboard Each | mobile | 20 | 0 | 0 | 85.4 / 87.9 | 274.0 / 276.0 | — |
| Chatter | desktop | 20 | 0 | 0 | 24.6 / 24.9 | 119.5 / 122.0 | — |
| Chatter | mobile | 20 | 0 | 0 | 24.4 / 25.0 | 117.0 / 121.0 | — |
| Pulse | desktop | 20 | 0 | 0 | 34.8 / 36.3 | 151.5 / 156.0 | — |
| Pulse | mobile | 20 | 0 | 0 | 34.9 / 35.3 | 151.0 / 153.0 | — |

## Reproduce the comparison

Use the [first-load harness](../2026-12-03-090000-prepared-reader-first-load-harness.py) from the repository worktree. The isolated fixture has 156 posts and includes a recorded scheduled harvest, in-window chart data, all four General panels, one published Chatter story, and one Pulse release. The Django and Chromium clocks are set to December 3 at 13:00 JST. The default route choices and English locale are held constant. The mobile profile uses a 390 × 844 viewport in the same desktop Chromium build.

Keep the same task-specific PostgreSQL fixture for the candidate. To recreate it from scratch on fuchitalee, create a fresh, uniquely named database on the local test server, apply the tested revision's migrations, and run the seed step once. No production credentials or data are involved.

```sh
repo_venv=/Users/fuchitalee/development/pushin-weight-v2/.venv
fixture_assets=/Users/fuchitalee/development/pushin-weight-v2/.pytest-tmp/local-preview-assets
harness=docs/analysis/2026-12-03-090000-prepared-reader-first-load-harness.py
export DATABASE_URL=postgresql://fuchitalee@127.0.0.1:55436/pw_prepared_reader_baseline_20261203
export DEBUG=True ORIGINAL_CONTENT_STORAGE=shared
```

For a new empty fixture, run:

```sh
createdb -h 127.0.0.1 -p 55436 pw_prepared_reader_baseline_20261203
"$repo_venv/bin/python" manage.py migrate --noinput
"$repo_venv/bin/python" "$harness" seed
```

Start the fixture server in one shell. For the final run, start a fresh process from the committed candidate on a free loopback port, provide the task-local shared cache settings, and prime the candidate's prepared components at the fixture timestamp. Record the cache readiness in the measurement command.

```sh
"$repo_venv/bin/python" "$harness" serve --port 58631
```

Run the browser sweep in a second shell with the same variables. Use a new report directory for each sweep.

```sh
"$repo_venv/bin/python" "$harness" measure http://127.0.0.1:58631 \
  docs/analysis/2026-12-03-090000-prepared-reader-first-load-baseline-repeat \
  --attempts 20 --cache-state 'pre-change fixed fixture, fresh browser context per navigation' \
  --assets-dir "$fixture_assets"
```

Chromium reports the document response start as time to first byte. The content timestamp comes from the browser frame after the route's visible, populated marker appears. A General attempt must complete all four panels within the deadline. The individual times and HTTP status for every attempt are in the CSV. Loopback times omit the visitor's network and production database load.
