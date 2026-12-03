<p align="center">
  <a href="https://github.com/MartinWa/health-mcp/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/MartinWa/health-mcp/actions/workflows/ci.yml/badge.svg?branch=main"></a>
  <a href="https://github.com/MartinWa/health-mcp/releases/latest"><img alt="Latest release" src="https://img.shields.io/github/v/release/MartinWa/health-mcp?label=release"></a>
  <a href="https://github.com/MartinWa/health-mcp/pkgs/container/health-mcp"><img alt="Container image on GHCR" src="https://img.shields.io/badge/ghcr.io-health--mcp%3Alatest-2496ED?logo=docker&amp;logoColor=white"></a>
  <a href="LICENSE"><img alt="License: PolyForm Noncommercial 1.0.0" src="https://img.shields.io/badge/license-PolyForm%20Noncommercial%201.0.0-blue"></a>
</p>

# Health MCP

A small [Model Context Protocol](https://modelcontextprotocol.io) server for
personal health data. It exposes stats-first tools over read-only sources and is
designed to run locally (stdio) or as a container behind a reverse proxy
(streamable HTTP with bearer auth).

## Data sources

| Source | Data | Access |
| --- | --- | --- |
| [Open Wearables](https://openwearables.io) | sleep, weight, activity, recovery, workouts, health scores, time series, identity/body data | `OW_API_KEY`, `OW_USER_ID`, `OW_BASE_URL` |
| [strong-data](https://github.com/MartinWa/strong-data) | lifting sessions, sets, volume, records, yearly progress | `STRONG_API_URL`, `STRONG_API_TOKEN` |
| health-info | authored context: person, goals, programme, conditions, injuries, regimen, doses, measurements, symptoms, check-ins, notes, labs | `RECORDS_API_URL`, `RECORDS_API_TOKEN` |
| omron-data | blood pressure (systolic, diastolic, pulse) and body composition (weight, BMI, fat, muscle, water, visceral fat, metabolism, impedance, temperature) | `OMRON_API_URL`, `OMRON_API_TOKEN` |

Every source is optional: enable it by setting its credentials, or restrict the
set explicitly with `SOURCES`. With no source configured the server refuses to
start; with one configured the others' tools are simply not registered and
composites report them in `missing`. Enabling a source is a new module under
`sources/` only.

The server is read-only by construction, not by trust: `sources/` issues GET only
and `tests/test_sources_readonly.py` fails the build if that changes. Two of the
APIs reject a non-GET themselves; `health-info` does not, which is exactly why the
rule lives in this repository.

The set is resolved once, at startup. One `INFO` line and `get_status.skipped`
name what is live and why the rest is missing:

```json
{"message": "sources", "enabled": ["openwearables", "strong"],
 "skipped": {"records": "RECORDS_API_URL and RECORDS_API_TOKEN must both be set"}}
```

A source that `SOURCES` lists but that is not configured is logged as a warning,
and `refresh_cache` clears one namespace without touching the others.

Everything the server reads is read-only: the upstream APIs and any source. It has
no write path to a source and no database access, and it does no lifting CSV
parsing — `strong-data` imports the Strong export, and this server only reads its
API.

## Setup

```bash
cp .env.example .env   # fill in whichever sources you have
uv sync
```

Dates: every date crossing the tool boundary is `YYYY-MM-DD` and is an
installation-local calendar date (`TZ`; UTC is the neutral default, and a
deployment sets its own zone). Open Wearables UTC timestamps are converted to
`TZ` before truncation, never formatted from UTC.

## Run

Local stdio, for an MCP client such as pi or OpenCode:

```bash
uv run python -m health_mcp.server
```

Streamable HTTP, for the container or a remote client:

```bash
MCP_TRANSPORT=http \
MCP_BEARER_TOKENS="pi:$(printf %s "$TOKEN" | sha256sum | cut -d' ' -f1)" \
uv run python -m health_mcp.server
```

(`uvicorn health_mcp.asgi:app` also works, but `python -m health_mcp.server` is
the supported entrypoint: JSON logs from the first line, no uvicorn banner or access
log, and `MCP_HOST`/`MCP_PORT`/`MCP_PATH` honoured. Logs go to **stderr** in stdio
mode — stdout stays the JSON-RPC stream — and to stdout in HTTP mode, the only mode
where the stream carries nothing else.)

- `MCP_BEARER_TOKENS` is `name:sha256(token)` pairs, one per consumer; the
  single-consumer `MCP_BEARER_TOKEN` alias is hashed to `default`. HTTP mode
  fails closed when both are empty.
- The MCP endpoint is `MCP_PATH` (default `/mcp`).
- `GET /healthz` is the only anonymous route; any other method on it is `405`.
- One process, one cache. Do not run multiple workers: the cache has no
  cross-process locking.

## Tools

All range tools take `start_date`/`end_date` as `YYYY-MM-DD`. They return
aggregates by default and include a capped series only with `include_series=true`
(plus `total_points` and `truncated`). `get_timeseries` takes ISO timestamps and
a `resolution` level instead, and translates its type names to Open Wearables'
own: `hrv` is `heart_rate_variability_rmssd`, `spo2` is `oxygen_saturation`,
`calories` is `active_energy`, `temperature` is `body_temperature`; the response
reports `types_requested` and `types_resolved`. **Sleep is not a timeseries
type** in Open Wearables — `sleep` there is a 400, so use `get_sleep_summary` or
`get_sleep_sessions`.

| Source | Tools |
| --- | --- |
| Open Wearables | `get_weight_trend`, `get_sleep_summary`, `get_activity_summary`, `get_recovery_summary`, `get_workouts`, `get_health_scores`, `get_timeseries`, `get_body`, `get_data_sources`, `get_sleep_sessions`, `get_consistency` |
| `strong-data` | `get_lifting_summary`, `get_lifting_trend`, `get_lifting_breakdown`, `get_lifting_sessions`, `get_exercise_detail`, `get_lifting_records`, `get_lifting_sets`, `get_yearly_progress` |
| `health-info` | `get_medicine_logs`, `get_labs`, `get_health_timeline` |
| `omron-data` | `get_blood_pressure`, `get_body_composition` |
| Composite | `get_overview`, `get_daily_checkin`, `get_sleep_training_correlation`, `get_profile`, `get_medication_adherence`, `get_goal_progress`, `get_readiness`, `get_workload`, `get_medicine_impact` |
| Any source | `get_status`, `get_data_quality`, `refresh_cache` |

Open Wearables tools need the `OW_*` variables, the lifting tools need
`STRONG_API_*`, the context tools need `RECORDS_API_*`, the blood-pressure and
body tools need `OMRON_API_*`, and the composites use whichever of them are
configured. `get_status` and `refresh_cache` are registered
whenever the server starts.

`get_profile` answers from `health-info`'s own `/summary`, so goals, programme,
constraints and the list of what is *not* recorded yet all come from one call, and
`get_medication_adherence` reports the numbers that service computes rather than
re-deriving a second schedule grid. An empty window is reported with its source
and period, never as a zero.

`get_overview` and `get_daily_checkin` draw on both sources; without one they
return the partial answer plus `"missing": [...]`, while
`get_sleep_training_correlation` returns an error naming the missing source.
A locally rejected argument (a reversed range, a range over 1830 days) answers
`source: "local"` with a hint that no upstream call was made, and its message names
both the requested span and the cap — an upstream failure keeps
`source: openwearables`/`strong` and its `cache_age_hours`. In
`get_status`, `cache_age_hours: null` means nothing is cached yet and the source
block says so with `cache_empty: true`. `get_data_quality` answers the cache
question without calling upstream, so it replies with every source down: per
source, how many cached queries it holds and how old the newest one is against
its TTL, plus the `skip_reason` of a source this deployment does not serve. Each
cached query is keyed by its own window, so the age is the newest entry the
source holds and not a promise that the next call is a cache hit.
A single Open Wearables block that fails (for example an upstream 500 on activity)
is named in `missing` as `openwearables.<block>` and carries the upstream message
in its `error` field, so a broken source never reads as "no data". A block whose
page is capped is listed in `capped` (with `returned`/`has_more` and a note), which
is a display limit, not a fetch ceiling — `fetch_truncated` keeps that meaning.
`get_sleep_training_correlation` defaults to `lag_days=1` (lifting volume on day
D vs sleep on D+1) and always reports `n`, `lag_days`, `definition` and
`period`; `r` is added once there are at least three overlapping days.

The lifting detail tools stay opt-in: `get_exercise_detail` returns one exercise's
progress plus its best sets by rep count (an empty result also carries
`suggestions` from the exercise list, so `Squatt` is told apart from a genuinely
untrained exercise), `get_lifting_records` ranks estimated
1RM (Epley) or bodyweight sets, `get_lifting_sets` returns raw sets capped at 200
rows, and `get_yearly_progress` takes `year`/`as_of` instead of a date range and
only fetches the cumulative curve with `include_curve=true`.

The omron-data tools are panel-aware. `get_blood_pressure` counts one reading per
blood-pressure panel — its systolic, diastolic and pulse components are that one
reading, never three — and reports the averages and min/max, AHA systolic bands,
the morning/evening split, the first and last reading, the last seven days against
the seven before them, and how many days of the window carry a reading. A panel
that arrives without one of the two pressures is still one reading: its present
values are averaged, `partial_readings` counts those, and a panel with neither is
not a reading at all. A window with no readings says `no readings in this range`
and carries no averages instead of a row of zeros. Upstream caps a request at
1830 days of *elapsed* time, so a maximal window that crosses a clock change is
trimmed to the cap: `window_clamped.until` reports the instant the request really
stops, and a `warning` says the final local day was cut. `get_body_composition`
reports the nine unambiguous body metrics the upstream registry lists, and says
why `fat_mass`, `average_weight_reported` and `average_fat_mass` are skipped:
that export's own labels are wrong about what those columns hold. A break of more
than 45 days splits a metric into `parts`, each with its own first, last, change
and weekly rate, so nothing is compared across the break and nothing is averaged.

The coaching tools (Tier C/D) are stateless wrappers over the same data and say
what they compute: `get_body` splits latest values from averaged vitals and says
that the static fields carry no per-field timestamp upstream (`static_dating`;
`get_weight_trend` has a dated series),
`get_data_sources` merges devices, connections and per-type counts,
`get_sleep_sessions` summarises sessions and naps (at most 25 rows),
`get_consistency` reports logging percentages, missing days and streaks,
`get_medication_adherence` reports the adherence `health-info` computes for its
own schedules (`expected`, `taken`, `skipped`, `unlogged`, `coverage`) rather than
re-deriving the grid here, and `get_goal_progress` reads its target from
`health-info`'s active goal for the metric (an explicit `target` is labelled as an
override),
`get_readiness` returns per-day inputs and no score,
`get_workload` flags weekly volume against its 4-week ACWR baseline, and
`get_medicine_impact` compares same-day metrics — an association, not causality.
Goal targets come from `health-info`, whose weight target is always kilograms and
whose session target is a count. `get_activity_summary` reports totals and averages for
active minutes, distance and floors alongside steps and calories; Workout counts also collapse the same
session imported from two devices (identical type and start time to the minute),
reported as `duplicates_collapsed` — Open Wearables stores one record per source,
so an uncollapsed count double-counts a synced session. `weekly_volume`
in `get_lifting_summary` marks weeks the requested range clipped (`partial`), so
a short first or last week is not read as a real drop. When a source is unavailable
or an upstream fetch hits the page ceiling, the affected answer returns an error or an
`exact: false` warning instead of a quiet subset.

Open Wearables answers a repeated cursor with `500` on some summary endpoints
(activity among them), so a cursor page that 5xxes is not retried; the client
re-reads the same rows as disjoint date windows instead. `429` and network
errors keep their retries, and endpoints without a window fallback (timeseries,
health scores, sleep sessions) keep every retry. A range longer than the page
size therefore still returns every day; only a window that fails on its own first
page is reported as incomplete.

Incompleteness is never silent: the per-source tools report `fetch_truncated`,
`get_overview` and `get_daily_checkin` report it per block
(`{"activity": true, ...}`), and `get_sleep_training_correlation` reports
`fetch_truncated: {"sleep": true}` when its sleep series was incomplete. Workout
windows overlap by a day when a split happens, so a session crossing midnight is
fetched once and never dropped. Recovery, readiness and stress scores exist only
if the wearables that produce them are connected — without one, those blocks
answer `No data for this period`, which is data availability, not a failure.

Generate the exact list for a deployment (this is the only sanctioned source for
the README table and for the ZeroClaw `auto_approve` list):

```bash
uv run python -m health_mcp.tools --names --all-sources
uv run python -m health_mcp.tools --names --agent health --prefix health__
uv run python -m health_mcp.tools --names --agent health-coach --prefix health__
```

`--agent` selects the `health` or `health-coach` exposure set. Tier A, the core
composites and `get_profile` are on both; Tier B (lifting detail/records) is
`health` only, and Tier C/D (body, data sources, sleep sessions, consistency,
medicine, coaching composites) is `health-coach` only. The omron-data tools are
on both: blood pressure and body composition are not lifted detail. The generated names, not
this table, are authoritative.

## Authored context

Goals, environment, programme, constraints, the regimen, doses, measurements,
symptoms, check-ins, notes, labs and memory are authored in `health-info`, a
separate self-hosted service, and read here over its API. This server stores
nothing and writes nothing: authoring is that service's own UI, and the token it
issues for this server is used for GET only.

`get_profile` is one call to its `/summary`, which returns the person block (age,
sex, height — never the name or birth date), the goals, the programme, the
constraints it holds, the active regimen and a computed `missing` list, so an
answer can say "I do not have labs" instead of asking for something already
recorded. `get_labs` returns analytes with the report's own reference bounds,
never interpreted. `get_health_timeline` merges events, notes, symptoms, doses,
appointments and vaccinations by local day.

Because the API is force-English, response keys and metric codes are the stable
identifiers; `error.message` and `warnings[]` are display text. Windows default to
the last 30 days upstream, so every call sends an explicit range, and the 1830-day
cap is enforced once, up front, in `health_mcp.utils.validate_range`: an over-long
range is refused rather than split into windows.

## Container

```bash
docker build -t health-mcp:dev .
```

The image runs as `1000:100`, exposes port 8000, writes only under the
`CACHE_DIR` mount and mounts no authored data at all. It disables
FastMCP's update check and banner (`FASTMCP_CHECK_FOR_UPDATES=off`), so the
service makes no egress beyond its configured upstream APIs. The build applies
Debian point-release fixes and drops pip and the ensurepip wheels, because the
server installs and runs through uv alone. Pin the base images by digest at
deploy time via `--build-arg PYTHON_IMAGE=... --build-arg UV_IMAGE=...`. The
compose stack, reverse-proxy host and DNS rewrite live in a private deployment
repository, not here.

## Continuous integration and releases

`.github/workflows/ci.yml` runs the full check on every push, pull request, weekly
schedule and manual dispatch: lockfile, lint, formatting, types, tests, the PII audit,
a dependency audit, workflow linting, plus a production image build whose container is
started with synthetic configuration to verify the `/healthz` and bearer-auth contract
and scanned for known vulnerabilities. `dependency-review` blocks new high-severity
dependencies, zizmor audits the workflows and Scorecard publishes the OpenSSF result.

`main` is protected: squash-only pull requests, resolved review threads and the
`Checks (Linux)`, `Container (Linux)` and `Dependency review` checks; `X.Y.Z` tags are
protected against moving or deletion. Dependabot updates the Python, action and Docker
dependencies, and policy-compliant patch updates merge automatically.

`.github/workflows/release.yml` publishes a release: pushing a bare `X.Y.Z` tag on a
tested `main` commit builds `linux/amd64` and `linux/arm64`, checks both images,
publishes the multi-platform index to `ghcr.io/<owner>/health-mcp` as `<version>` and
`latest`, and attests provenance and a per-platform SBOM before creating the GitHub
Release. GHCR package visibility is independent of the repository, and the release job
ends by verifying that an anonymous client can pull the package. Visibility itself is a
package setting, not an API call (the packages API has no endpoint for it), so a first
release whose package GitHub created private needs it flipped once under Packages →
health-mcp → Package settings. The `latest` tag only moves for the current stable
release.

The reported version is the tag: the release build passes it as the
`HEALTH_MCP_VERSION` build arg, and the container check fails if `/healthz` and the
`org.opencontainers.image.version` label disagree. `pyproject.toml`'s
`project.version` only feeds package metadata, so bumping it is optional. A run takes
~10 minutes because arm64 is emulated, and `latest` only moves on success — wait for
green or deploy the version tag, then confirm what runs:

```bash
docker inspect --format '{{ index .Config.Labels "org.opencontainers.image.version" }}' \
  ghcr.io/<owner>/health-mcp:<version>
```

## Development

```bash
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
uv run pyright
bash scripts/pii_audit.sh    # PII / secret scan
bash scripts/check.sh        # all of the above
```

`planning/` is private working material and is not tracked. Tests use synthetic
payloads only; never commit `.env`, caches or real health data. [SECURITY.md](SECURITY.md)
says what counts as personal data and how to report a vulnerability privately;
[CONTRIBUTING.md](CONTRIBUTING.md) covers the rules, the release process and the
contributor agreement.

## License

PolyForm Noncommercial License 1.0.0 — **source-available, not OSI open
source**. Noncommercial use is permitted; commercial use needs a separate
licence. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
