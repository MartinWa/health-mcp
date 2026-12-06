<p align="center">
  <a href="https://github.com/MartinWa/health-mcp/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/MartinWa/health-mcp/actions/workflows/ci.yml/badge.svg?branch=main"></a>
  <a href="https://github.com/MartinWa/health-mcp/releases/latest"><img alt="Latest release" src="https://img.shields.io/github/v/release/MartinWa/health-mcp?label=release"></a>
  <a href="https://github.com/MartinWa/health-mcp/pkgs/container/health-mcp"><img alt="Container image on GHCR" src="https://img.shields.io/badge/ghcr.io-health--mcp%3Alatest-2496ED?logo=docker&amp;logoColor=white"></a>
  <a href="LICENSE"><img alt="License: PolyForm Noncommercial 1.0.0" src="https://img.shields.io/badge/license-PolyForm%20Noncommercial%201.0.0-blue"></a>
</p>

# Health MCP

A small [Model Context Protocol](https://modelcontextprotocol.io) server for
personal health data. It exposes stats-first tools over the sources you configure
and is designed to run locally (stdio) or as a container behind a reverse proxy
(streamable HTTP with bearer auth).

## Data sources

| Source | Data | Configured on |
| --- | --- | --- |
| [Open Wearables](https://openwearables.io) | sleep, weight, activity, recovery, workouts, health scores, time series, identity/body data | `/sources` |
| [strong-data](https://github.com/MartinWa/strong-data) | lifting sessions, sets, volume, records, yearly progress | `/sources` |
| [health-info](https://github.com/MartinWa/health-info) | authored context: person, goals, programme, conditions, injuries, regimen, doses, measurements, symptoms, check-ins, notes, labs | `/sources` |
| [omron-data](https://github.com/MartinWa/omron-data) | blood pressure (systolic, diastolic, pulse) and body composition (weight, BMI, fat, muscle, water, visceral fat, metabolism, impedance, temperature) | `/sources` |

Every source is optional and switched on in one way, on `/sources`: its url, ids and
token, plus the `enabled` tick (see [Settings](#settings)). No environment variable
configures a source. With no source configured the server still starts: every
composite reports what is missing, `get_status` answers `sources: {}` with the reason each
one is absent, and `/sources` is the page that repairs an empty install. A new source is a
module under `sources/` that implements the `base.py` contract, plus three registrations:
its entry in `MODULES` in `sources/__init__.py`, its fields and `SOURCE_FIELDS` line in
`config.py`, and — when it overlaps a metric another source already answers — an order in
`priority.ORDER`.

Reads are `GET` everywhere by construction, not by trust: `sources/` reads with GET
only, except the one `post` in `sources/records.py`, and
`tests/test_sources_readonly.py` fails the build if a read becomes a write. The one
write path is aimed at `health-info`: `health_info_create` creates a single row in one
of its collections when the stored settings document enables writes, through the same
client.
Nothing anywhere issues PUT or DELETE, and a bug can add a wrong row but never remove
the row it came from. Two of the APIs reject a non-GET themselves; `health-info` does
not, which is exactly why the rule lives in this repository.

Sources are resolved from the database, and nothing else. One `INFO` line and
`get_status.skipped` name what is live and why the rest is missing:

```json
{"message": "sources", "enabled": ["openwearables", "strong"],
 "skipped": {"records": "..."}}
```

A skipped source carries the fields it still needs, and they are all filled in on
`/sources`.

A cached upstream response is reused for five minutes and then fetched again, for every
source and every query window. That is fixed: there is no TTL field on `/sources`, no key
for it in the settings document and no variable, because freshness should not be a knob.
The interval is deliberately short for local sources — an export added to omron-data is in
the next answer within five minutes, with no restart and no cache purge. `refresh_cache`
does clear one source's namespace before that, without touching the others, and the files
themselves are swept on write: one older than `max(4 × 5 minutes, 30 days)` goes, which is
thirty days in practice, and a namespace is capped at 500 files.

The server keeps no authored data and does no lifting CSV parsing — `strong-data` imports
the Strong export, and this server only reads its API.

## Setup

```bash
cp .env.example .env   # the server's own settings; sources are entered on /sources
uv sync
```

Dates: every date crossing the tool boundary is `YYYY-MM-DD` and is an
installation-local calendar date (`TZ`; UTC is the neutral default, and a
deployment sets its own zone). Open Wearables UTC timestamps are converted to
`TZ` before truncation, never formatted from UTC.

## Run

Local stdio, for an MCP client such as pi or OpenCode:

```bash
export HEALTH_MCP_SECRET_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')"
export HEALTH_MCP_ENCRYPTION_KEYS="$(python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')"
uv run python -m health_mcp.server
```

Both keys are needed here too: one boot path migrates the database and reads the stored
settings row before the transport is chosen, so stdio starts exactly as a `manage.py`
command does. Generate each key once and keep it — a new `HEALTH_MCP_ENCRYPTION_KEYS`
leaves the stored source tokens unreadable. stdio has no page, so a source is entered
in one HTTP-mode run against the same database; both transports then read the same
`SourceConfig` rows, and no environment variable configures a source.

Streamable HTTP, for the container or a remote client:

```bash
MCP_TRANSPORT=http \
MCP_BEARER_TOKENS="pi:$(printf %s "$TOKEN" | sha256sum | cut -d' ' -f1)" \
HEALTH_MCP_SECRET_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')" \
HEALTH_MCP_ENCRYPTION_KEYS="$(python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')" \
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
- Django answers every path but `MCP_PATH`. Anonymous: `GET /` (a redirect to `/settings`
  when signed in, the login page otherwise), `GET`/`HEAD` on `/healthz` and
  `/static/app.css`, the `/static/admin/…` assets, and the login and logout views.
  `/sources`, `/settings` and `/tokens` take the session cookie only — a bearer token does
  not open a page — `/admin/` takes a staff session, and an anonymous visit is redirected
  to the login page. `/mcp` takes the bearer header only. HTTP mode refuses to start with
  neither an account nor a token.
- `HEALTH_MCP_DATA_DIR` (default `data/`) is where the state lives: `db.sqlite3` —
  accounts, sessions, bearer tokens, source configurations and the settings document —
  and `registry.json`. `HEALTH_MCP_DB` names the database file itself and wins over the
  directory.
- One process, one cache. Do not run multiple workers: the cache has no
  cross-process locking.

## Settings

The settings surface is one row in the database, `web_settingsrow`, holding the whole document as
JSON: URLs, `enabled`, source ids, categories, priority, writes. Each source's API
token is not in it — that lives in `SourceConfig`, encrypted (see [the encryption
key](#the-encryption-key)). There is no settings file any more: a `settings.json` an older version
wrote — `data/settings.json`, or the path in `HEALTH_MCP_SETTINGS` — is imported into that row on
the first read, while no row exists yet, and then deleted; a malformed one is left where it is
with an error rather than destroyed. An environment variable, its `_FILE` companion (a path whose
contents are the value), then the stored document, highest first. A source field is the one
exception: the environment does not reach it at all, so its url and ids come from the
document and its token from `SourceConfig`. A field the environment owns is shown read-only on the
page: a save that silently did nothing would be worse than a page that says who owns it.

Two pages write that row in HTTP mode, each holding its own part of it:

- `/sources` is one collapsed card per source — `omron-data`, `Open Wearables`,
  `strong-data` and `health-info` — each a single row with the name as plain text, a badge
  for how reachable it is, and an `Edit` link. `Edit` opens that one card at
  `/sources?edit=<source>`: a `Project page` link to that source's own project, an
  `Enabled` box, the url and token, plus `user_id` for Open Wearables and `owner_id` for
  strong-data, and `Save` beside `Cancel`. `Save` writes that whole card and redirects to
  the plain list — no `?edit=`, so a refresh cannot resend it — with `Applied.` at the
  top; `Cancel` goes back without writing, and a refused save keeps the card open naming
  what is missing. An unknown `?edit=` opens nothing. Switching a source
  off is `Edit`, untick `Enabled`, `Save`. The token lives in the database, encrypted: its
  field only reports whether one is stored — `set`, `not set`, or `unreadable with this
  key` — and when one is stored a `Clear the stored token` box removes it on the next
  save. Every other field goes to the settings document.
- `/settings` edits the other four blocks, and saving applies the change live.
  **Categories** is one box per category under body, activity and sleep, training, and
  records: unticking one refuses the tools whose whole answer it is and drops its keys
  from every other answer, so the agent stops asking. A category no running source fills
  is a disabled box, shown clear with the reason on hover; the row keeps it, so it comes
  back ticked once its source does. **Priority** is one rank per source that can win a
  local day, best first: a switched-off source takes no rank, every rank is filled, and a
  save that leaves one blank, ranks a source twice or names a switched-off one is refused
  with the reason at the top of the page. **Context** is one box per health-info block —
  allergies, conditions, injuries, check-ins, environment, memory: unticking one makes the
  block answer `available: false` with `reason: "disabled"` instead of reading anything, and
  a block never ticked is served. A name ticked for writing here and unticked for reading
  is refused, because the agent could then write what it cannot read back. **Allowed
  writes** is one box per health-info collection: a ticked box is one `health_info_create`
  may fill, and none ticked is writes off.

Either page writes the whole row, carrying the other page's section over unchanged, and
reloads the running server: the next tool call uses the new credentials and the tool list
is reconciled without a restart. A client that keeps its old tool list needs to reconnect;
the page says so. A source with an empty url, token or user id cannot be saved as enabled:
the save is refused, the card stays open, and the refusal names what is still missing.

The session cookie is signed with `HEALTH_MCP_SECRET_KEY` (or
`HEALTH_MCP_SECRET_KEY_FILE`), which HTTP mode requires: without it the process refuses
to start. Rotating the key logs every browser out. Behind a proxy that terminates TLS,
name its address in `HEALTH_MCP_TRUSTED_PROXY`; only then is `X-Forwarded-Proto: https`
believed and the cookie marked `Secure`. `*` buys no trust here. Writes are additionally
checked against `Origin` (or `Sec-Fetch-Site: same-origin`), and a cross-origin `POST` is
`403`.

The document holds four switches worth knowing:

- `categories.disabled` — the data categories this installation does not serve. The
  tools whose whole answer is one category refuse, the category's keys are dropped from
  every other answer, and `get_profile`/`get_status` list them so the agent stops asking.
  `summary.missing` keeps meaning "not filled yet". The eight health-info metrics are
  also categories; the other eight are one source's data that a metric registry has no
  code for. A document that still says `metrics` is read and rewritten as `categories`.
- `priority` — per category, the source order. The first source with a value for a
  local day wins it; two readings on a day are not averaged. A change of source is
  reported as a `seam` with its step, so a scale swap shows up as a change instead of
  a silent jump. Everything else has one owner and is not a choice.
- `writes` — the health-info collections `health_info_create` may fill. That list is the
  switch: empty, and the tool is not registered. `enabled` was the master switch, and a
  document that still carries it keeps its list when it was on and loses it when it was
  off. Writing `measurements` needs health-info to serve `/api/v1/metrics`; a metric code
  it does not list, or one it does not accept as `log`, is refused here before anything is
  sent.
- `context.disabled` — the health-info blocks `get_profile`, `get_daily_checkin`,
  `get_readiness` and `get_memory` may read. A deny list, not an allow list, because a read
  cannot lose data: a document with no `context` key serves every block. A block in it
  answers `available: false` with `reason: "disabled"` and makes no request. One name in
  both this list and `writes.collections` is refused, because the agent could then write
  what it cannot read back.

In stdio mode there is no page, but the same row is read: `prepare()`, `migrate` and
`load_settings()` run before the transport is chosen. An unknown source, metric or
collection in the stored document is refused by name.

### The encryption key

A source token is not in that document. It lives in `web.SourceConfig._encrypted_token`,
encrypted with Fernet (AES-128-CBC + HMAC-SHA256) from `cryptography`. The key comes from
`HEALTH_MCP_ENCRYPTION_KEYS`, or from `HEALTH_MCP_ENCRYPTION_KEYS_FILE`, read the way the
other secrets are, so `.env` works too. Generate one and export it wherever the server
runs:

```bash
export HEALTH_MCP_ENCRYPTION_KEYS="$(python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')"
```

Keep the value: it has to be the same on the next start, or the stored tokens no longer
open. A run without a valid key refuses to start, exactly as it does without
`HEALTH_MCP_SECRET_KEY`. It is deliberately not derived from the session key: rotating
one leaves the other alone, and a leaked `HEALTH_MCP_SECRET_KEY` does not decrypt tokens.
The variable takes a comma-separated list: the first key encrypts new values, the rest
only decrypt, which is what makes rotation a list edit. To rotate, prepend the new key,
restart, re-save each source's token on `/sources` so it moves under the new key, then
remove the old key from the list. Lose every key and the stored tokens cannot be
recovered: they have to be entered again on `/sources`.

A `settings.json` from an older version is imported once and deleted, but the `token` it
carries is not: it is dropped, with a log line naming the source. Enter it again on
`/sources`, which is the only place a token is kept.

## Accounts and tokens

The pages are behind a username and a password, and `/mcp` is behind a bearer token.
The two are separate on purpose: a password signs a browser in, a token authorizes a
client, and revoking one leaves the other alone.

Accounts, sessions, the login lockout and the user admin are Django's
(`contrib.auth` and `django-axes`) — the same stack the sibling services run, rather
than a fourth implementation of the same four features. There is no open registration,
so the first account comes from the command line:

```bash
uv run python manage.py migrate            # first run only; the server also does it at boot
uv run python manage.py createsuperuser    # prompts for a name, an e-mail and a password
```

Both import the Django settings, so they need `HEALTH_MCP_SECRET_KEY` and
`HEALTH_MCP_ENCRYPTION_KEYS` (or their `_FILE` companions) in the environment, exactly as
the server does; without them the command stops with an error rather than creating an
account. Keep the keys out of `.env` — the suite's "refuses to start without one" test
fails on the host if one is there — and export them, or put them in `.env.dev` for the
container.

That account is an administrator, so `/admin/` opens for it: create, disable, promote and
delete accounts, and set a password. The admin holds accounts and the login-lockout
records; the settings row and the tokens are on `/settings` and `/tokens`. The last active
administrator cannot be disabled, demoted or deleted, so the admin cannot lock itself out.
Accounts, sessions, bearer tokens, source configurations and the settings row all live in
one SQLite file: `db.sqlite3` in `HEALTH_MCP_DATA_DIR` (`data/` by default), or wherever
`HEALTH_MCP_DB` points. Django hashes the passwords, `/tokens` keeps only a digest of each
bearer token, and the source tokens in `SourceConfig` are encrypted at rest.

- `/tokens` is every signed-in person's own page: name a token, give it an expiry in
  days or none, and copy the secret that is shown once. Only a sha256 digest and an
  8-character prefix are stored, so a lost secret is reissued rather than recovered.
  Revoking takes effect on the next request; the row stays as history.

Point an MCP client at `MCP_PATH` with the secret from `/tokens`:

```json
{
  "mcpServers": {
    "health": {
      "url": "https://health.example.com/mcp",
      "headers": { "Authorization": "Bearer <the secret from /tokens>" }
    }
  }
}
```

Five failed passwords lock that username or address for fifteen minutes. The counter
is in the database, so a restart does not clear it.

## Upgrading

From a release that still had `SOURCES`: the variable is replaced by `enabled` per
source in the settings document, or on the sources page, and the old variable is ignored
without a word. An installation that used it to serve one source now serves every
source whose credentials are present.

Every start now requires `HEALTH_MCP_SECRET_KEY` (or its `_FILE`) and
`HEALTH_MCP_ENCRYPTION_KEYS`, in either transport, and refuses without them. The
container check in `tools/check_container.sh` passes a synthetic pair, alongside a tmpfs
over the data directory, so a local copy of that command needs the same variables.
`HEALTH_MCP_TRUSTED_PROXY` must be an address, and `*` buys no trust here, unlike one of
the sibling apps. The sibling apps' variable names have no counterpart: their
`*_TRUSTED_PROXY` and `<APP>_SECRET_KEY` are different names, so a `.env` copied from
omron-data or strong-data starts with no `Secure` cookie and no signing key.
`HEALTH_MCP_DATA_DIR`, `HEALTH_MCP_DB`, `HEALTH_MCP_SECRET_KEY`,
`HEALTH_MCP_TRUSTED_PROXY` and `HEALTH_MCP_ENCRYPTION_KEYS` are read from `.env` as well
as from the real environment.

Two moves land together. Source tokens left `data/settings.json` for `SourceConfig`,
encrypted with the new `HEALTH_MCP_ENCRYPTION_KEYS`; and the rest of the document left
the file for the settings row. Generate the key and export it, or point
`HEALTH_MCP_ENCRYPTION_KEYS_FILE` at a key file, before the first start: a run without a
valid key refuses to start, in either transport, because both now boot the same way. A
`data/settings.json` (or the path in `HEALTH_MCP_SETTINGS`) is imported once on that
start and deleted, so a later start reads the row; a token in it is dropped rather than
moved, and is entered again on `/sources`. Nothing writes a settings file any more.

The environment no longer configures a source either: `OW_*`, `STRONG_*`, `RECORDS_*` and
`OMRON_*` are read by nothing, and no `_FILE` companion is read for them. The cache TTL
went the same way: `CACHE_TTL_HOURS` and the per-source `*_CACHE_TTL_HOURS` names are
read by nothing, a `cache_ttl_hours` still stored in the settings document is dropped on
read with one log line naming the source, and the next save writes the document without
it. An installation
that relied on `.env` for a source enters its url, its user or owner id and its token once
on `/sources`, where both transports then find them.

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
| `health-info` | `get_medicine_logs`, `get_labs`, `get_health_timeline`, `get_memory` |
| `omron-data` | `get_blood_pressure`, `get_body_composition` |
| Composite | `get_overview`, `get_daily_checkin`, `get_sleep_training_correlation`, `get_profile`, `get_medication_adherence`, `get_goal_progress`, `get_readiness`, `get_workload`, `get_medicine_impact` |
| Any source | `get_status`, `get_data_quality`, `refresh_cache` |
| health-info writes | `health_info_create` (registered only when a collection is allowed) |

Open Wearables tools need an Open Wearables source, the lifting tools need `strong-data`,
the context tools need `health-info`, the blood-pressure and body tools need `omron-data`,
and the composites use whichever of them are configured on `/sources`. `get_status` and
`refresh_cache` are registered whenever the server starts.

`get_profile` always answers from `health-info`'s own `/summary`, so goals, programme,
the constraint state and the list of what is *not* recorded yet come from that one call.
`include` adds up to four blocks — `context`, `environment`, `constraints`, `memory` — and
the three that are not `context` cost at most five further reads, each behind a switch on
`/settings`: the environment page, the full allergy, injury and condition rows, and six
memory rows. A block that is served replaces its `/summary` copy, so one allergy is never
reported twice at two cache ages; `included` names the blocks that answered, so a block
nobody asked for never looks like an empty one. Each block says `available: true` with
`state: present` or `none`, or `available: false` with a `reason`: `unfilled` (never
recorded), `disabled` (switched off on `/settings`, or health-info switched off on
`/sources`), `unconfigured` (health-info is not set up on `/sources`) or `unavailable`
with the error. Free text is cut at 400 characters per field, so one long note cannot
become the whole answer. `get_medication_adherence` reports the numbers that service
computes rather than re-deriving a second schedule grid. An empty window is reported with
its source and period, never as a zero.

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
source, how many cached queries it holds, how old the newest entry is and the fixed
`cache_ttl_minutes`, plus the `skip_reason` of a source this deployment does not serve.
Each cached query is keyed by its own window, so the age is the newest entry the source
holds and not a promise that the next call is a cache hit.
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
separate self-hosted service, and read here over its API. Authoring stays in that
service's own UI. This server stores nothing of its own, and its one write tool,
`health_info_create`, creates rows in the collections the settings document allows —
memory for conclusions, symptoms and check-ins for events, measurements for numbers.
Nothing is allowed by default: a collection is written only when it is ticked on
`/settings`. Nothing is ever deleted.

`get_profile` starts with one call to its `/summary`, which returns the person block (age,
sex, height — never the name or birth date), the goals, the programme, the
constraints it holds, the active regimen and a computed `missing` list, so an
answer can say "I do not have labs" instead of asking for something already
recorded. It adds, on request and never by default, the environment page (what equipment
the owner has), the full allergy, injury and condition rows (`reaction`, `rehab`, `since`
and an injury's `limits[]`, which `/summary` truncates), and six memory rows. `get_memory`
is the lookup for what was concluded before — pinned first, then open follow-ups by due
date, then newest — filtered by subject, text, kind or pinned, capped at 25 rows.
`get_labs` returns analytes with the report's own reference bounds,
never interpreted. `get_health_timeline` merges events, notes, symptoms, doses,
appointments and vaccinations by local day, and `get_daily_checkin` and `get_readiness`
carry the owner's own 1-5 ratings for that local day beside the measured numbers, the
newest check-in winning a day that holds more than one.

Because the API is force-English, response keys and metric codes are the stable
identifiers; `error.message` and `warnings[]` are display text. Windows default to
the last 30 days upstream, so every call sends an explicit range, and the 1830-day
cap is enforced once, up front, in `health_mcp.utils.validate_range`: an over-long
range is refused rather than split into windows.

## Container

```bash
docker build -t health-mcp:dev .
```

The image runs as `1000:100`, exposes port 8000, and writes only under the
`CACHE_DIR` mount and the data directory (`HEALTH_MCP_DATA_DIR`, `data/` by default),
which has to be a writable volume for `/sources` and `/settings` to save. That directory
holds `db.sqlite3` — the accounts, sessions, source configurations and the settings
row — and `registry.json`. It mounts no authored data at all, and disables FastMCP's
update check and banner (`FASTMCP_CHECK_FOR_UPDATES=off`), so the service makes no egress
beyond its configured upstream APIs. The build applies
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

### Development container

`compose.development.yaml` runs the server from the working copy in HTTP mode, with
the dev dependencies and the `check.sh` tooling in the image:

```bash
docker compose -f compose.development.yaml up --build      # then http://127.0.0.1:8040/settings
docker compose -f compose.development.yaml exec app bash   # then the commands above
docker compose -f compose.development.yaml restart app     # after editing src/
```

`/` redirects to `/settings`, which sends a browser without a session to the login page;
`/healthz` stays anonymous and `/mcp` takes the bearer header.

The container reads the gitignored `.env` from the working copy, so the server's own
settings and `TZ` come from there; the sources do not, they are configured on `/sources`.
Three more values go in `.env.dev`, which compose passes as the
environment and which takes the same names the HTTP example above sets:
`HEALTH_MCP_SECRET_KEY`, without which HTTP mode refuses to start,
`HEALTH_MCP_ENCRYPTION_KEYS`, which it also refuses to start without and cannot read a
stored token without, and `MCP_BEARER_TOKEN`, a token `/mcp` accepts without any
account existing. Keep them out of `.env`: a key there makes the suite's "refuses to
start without one" test fail on the host. The venv lives at `/opt/venv`, outside the
bind mount, so the mounted `src/` is the editable install and `data/` stays on the host.
`HEALTH_MCP_DEV_PORT` moves the published port off 8040.

`planning/` is private working material and is not tracked. Tests use synthetic
payloads only; never commit `.env`, caches or real health data. [SECURITY.md](SECURITY.md)
says what counts as personal data and how to report a vulnerability privately;
[CONTRIBUTING.md](CONTRIBUTING.md) covers the rules, the release process and the
contributor agreement.

## License

PolyForm Noncommercial License 1.0.0 — **source-available, not OSI open
source**. Noncommercial use is permitted; commercial use needs a separate
licence. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
