# API

This is an MCP server, not a REST API. There is no endpoint per resource and no
generated schema: the surface is a tool catalogue, and an MCP client discovers it
with `tools/list` against `/mcp` (or reads it over stdio). The registered tool list,
not any table in these pages, is authoritative — it depends on which sources are
configured and which collections writes allow — and this command prints it:

```sh
uv run python -m health_mcp.tools --names --all-sources   # the full surface of this build
uv run python -m health_mcp.tools --names --agent health-coach   # one exposure set
```

This page covers what a tool list cannot express: authentication, which tool exists
for what, the conventions every answer follows, the profile contract, the write tools
and the cache.

## Authentication

`/mcp` takes the `Authorization: Bearer` header only; there is no session or query
parameter path in. A token resolves to an account, and its answers describe that
account's sources and nothing else: one FastMCP server runs per active account, and the
one whose account the token names is the one that answers. A token is verified in two
places, in order:

1. **Environment digests** — `MCP_BEARER_TOKENS` entries of `name:sha256(token)` or
   `name:sha256(token):username` (one per consumer, no name or digest repeated), or a
   single `MCP_BEARER_TOKEN` hashed to the name `default`. These install without a
   database and keep an installation with no account working; the entry's username is
   the account its requests read, and an entry naming none binds to the only active
   account. See [deployment](deployment.md#configuration).
2. **The Token table** — a per-user token issued on `/tokens`, stored as its SHA-256
   digest and an 8-character prefix; see [usage](usage.md#tokens). The client id the
   server records is the configured consumer name, or `username:token-name` for an
   issued token.

A missing, malformed, unknown, revoked or expired token is refused before any tool runs.
The answer is `401` from a default server, never `404`, so a response never says whether
a token exists. An HTTP-mode boot fails outright when it holds no digest and no active
account exists: the server does not start open.

`/healthz` answers without a token (`{"status": "ok", "version": ..., "today": ...}`);
so do `/static/app.css`, the login and logout views and the admin's static files.
Everything else under the Django pages needs a signed-in session, and `/mcp` never
accepts one. `MCP_PATH` defaults to `/mcp` and may not shadow the pages
(`/healthz`, `/static`, `/accounts`, `/settings`, `/sources`, `/tokens`, `/admin`).

## Exposure sets

Every tool is labelled for one or both of two exposure sets, `health` and
`health-coach`. The labels are for the client side: they say which subset a given
client persona should be given and auto-approve, and the command above prints exactly
that list. The server registers every tool of every configured source; narrowing a
client to its set is done in the client's tool selection, not by a server-side filter.

Both sets share the general composites and the per-day reads. The health-coach set adds
the coaching composites — adherence, goal progress, readiness, workload, medicine
impact — the deeper Open Wearables reads, medicine logs and labs, and two of the three
write tools. `set_domain_state` is in both sets, because recording that a domain holds
nothing is an answer either persona may need to give.
It is not a superset: `get_exercise_detail`, `get_lifting_records`, `get_lifting_sets`
and `get_yearly_progress` are `health` only.

## Tool catalogue

Composites, always registered and answering `missing` for whatever is not configured:

| Tool | Set | Purpose |
| --- | --- | --- |
| `get_overview` | both | One window: weight, sleep, activity, recovery, workouts, lifting; `missing` names absent sources |
| `get_daily_checkin` | both | One day: sleep hours, workout minutes, recovery score, weight, lifting, `subjective` check-in answers; the newest check-in wins a day that holds two |
| `get_sleep_training_correlation` | both | Lifting volume vs sleep, `lag_days` 0-7, default 1 |
| `get_profile` | both | Authored context from health-info; [the profile contract](#the-profile-contract) |
| `get_medication_adherence` | health-coach | Expected, taken, skipped, unlogged, coverage — as health-info computes it |
| `get_goal_progress` | health-coach | Progress toward a weight or workouts goal, or an explicit `target` override |
| `get_readiness` | health-coach | Per day: recovery, sleep, prior-day lifting volume, subjective 1-5 answers |
| `get_workload` | health-coach | Weekly lifting volume against its 4-week baseline (ACWR) |
| `get_medicine_impact` | health-coach | Dose days vs other days for sleep efficiency, recovery and resting HR |
| `get_status` | both | Today, the account's zone, version, `tool_names` and their count, per-source status, `skipped`, disabled categories and blocks, `writes_enabled` and `write_collections`, cache info, context gaps |
| `get_data_quality` | both | Per source: cache entries, newest entry age against the TTL, and why a skipped source is skipped |
| `refresh_cache` | both | Clear one source's cache namespace (`"all"` clears all of the caller's account); the one destructive tool |

Three further tools — `health_info_create`, `health_info_propose` and
`set_domain_state` — are registered only when `writes.collections` is non-empty and
health-info is configured, so they are absent from a read-only install and from this
table's counts; all three are documented under [the write tools](#the-write-tools).

Open Wearables tools (`openwearables` source):

| Tool | Set | Purpose |
| --- | --- | --- |
| `get_weight_trend` | both | Weight over the merged daily series, with resolver provenance |
| `get_sleep_summary`, `get_activity_summary`, `get_recovery_summary` | both | Per-metric summaries over a window |
| `get_workouts` | both | Workouts in a window |
| `get_health_scores` | both | Upstream health scores |
| `get_timeseries` | both | Raw series by type; a request for only switched-off types answers an empty `by_type` |
| `get_body` | health-coach | One undated body snapshot |
| `get_data_sources` | health-coach | Which sources the upstream sees |
| `get_sleep_sessions` | health-coach | Individual sleep sessions |
| `get_consistency` | health-coach | Logging consistency |

strong-data tools (`strong` source):

| Tool | Set | Purpose |
| --- | --- | --- |
| `get_lifting_summary`, `get_lifting_trend`, `get_lifting_breakdown`, `get_lifting_sessions` | both | Volume, trend, grouping and session list |
| `get_exercise_detail`, `get_lifting_records`, `get_lifting_sets`, `get_yearly_progress` | health | Per-exercise detail, records, raw sets and year-by-year progress |

health-info tools (`records` source):

| Tool | Set | Purpose |
| --- | --- | --- |
| `get_health_timeline`, `get_memory` | both | The event timeline, and the memory lookup (pinned first, `subject`/`contains`/`kind`/`status`/`pinned` filters, cap 25) |
| `get_vocabulary` | both | The closed values health-info publishes: `enums` keyed by registry tuple, `write_fields` pairing each writable enum field to its tuple, `units`, measurement `context`, check-in `anchors` |
| `health_info_rows` | both | One collection as it stands: a page of rows with their ids, newest local day first, so a second programme or appointment row is visible rather than ranked away. `window`, `truncated` and `fetch_truncated` say what was left out; a windowed route defaults to 30 days, and a year ahead for `appointments` and `events`, whose rows are authored before the day and lead the answer with the nearest upcoming one; a collection whose route takes no window says the dates were ignored; `labs` is window on demand — an undated read returns everything with `window` null, and a named date windows it |
| `health_info_schema` | both | health-info's own `/api/v1/openapi.json`, digested per collection it marks with `x-collection`: the POST body's fields, which of them are required, which collections take `corrects_id`, which tool posts to each writable root, whether this install allows a write, and the `validate` route it publishes for a dry run where there is one |
| `get_medicine_logs` | health-coach | Dose logs per substance, and one row per expected dose with its status |
| `get_labs` | health-coach | Lab panels as recorded, never interpreted. `analyte` is the route's own filter: it matches without case and answers a code's whole family. `start_date`/`end_date` window the read on `collected_at` (a start with no end ends today, an end with no start covers the 30 days before it, spanning at most 1830 days inclusive); an undated read returns everything. `analytes` lists one entry per test family from the full read before the row cap, newest first, with the newest row's value or value_text, qualifier, unit, bounds and code; a row with no `analyte_family` stays in `panels` but out of `analytes`; `fetch_truncated` says upstream paging stopped short, which is when an `analytes` count is incomplete. A row carries `value` or `value_text`, never both (upstream enforces exactly one), and a censor mark only ever belongs to a number, never to a text value: a censored print is always `value` with its mark in `qualifier` beside it — quote them together (`>90`, never the bare `90`) and compare it to nothing — while upstream serves a text result with no mark |
| `get_measurement_trend` | both | One metric's per-day series over the merged resolver, for a metric with no tool of its own (`waist_cm`) |

omron-data tools (`omron` source):

| Tool | Set | Purpose |
| --- | --- | --- |
| `get_blood_pressure` | both | Readings in a window, one source per day by the priority order |
| `get_body_composition` | both | Per-metric body panel, with weight and body fat from the merged series |

`get_weight_trend`, `get_body_composition`, `get_blood_pressure` and
`get_measurement_trend` are the per-day resolver's own tools: whatever their nominal
source, their figures come from the configured priority order across sources.
`get_weight_trend`, `get_blood_pressure` and `get_measurement_trend` register whenever
any enabled source supplies the metric (weight: Open Wearables, health-info,
omron-data; blood pressure: health-info, omron-data; waist: health-info);
`get_body_composition` registers only with omron-data, whose body panel it reads.
`get_measurement_trend` is the general form of the other two for a metric that has no
tool of its own. It validates `metric` against the per-day metrics the built sources
declare — `allowed` names them — and refuses anything else rather than answering an
empty window: an unknown code, and a panel metric such as `blood_pressure`, whose rows
carry no `value` and whose own tool is the one to ask.

## Answer conventions

Every tool answer is one JSON object.

**Dates** are `YYYY-MM-DD`, local to the installation's `TZ` (default UTC): a
"weight on 2025-03-04" question is answered against that calendar day where the
installation runs, not against UTC.

**Caps are reported, never silent.** A series kept short says so with `truncated`,
`capped` names a block cut to a row count in `get_profile`, and `fetch_truncated` means
upstream had more rows than were read. `truncated` and `capped` are this server's
answer-size budget, `fetch_truncated` is a page ceiling upstream. In `get_memory` the
pair appears as `truncated` (this read kept fewer rows than it matched) and
`fetch_truncated` (upstream had more pages), because one is a filter and the other a
ceiling.

**Errors are `{"error": ..., "reason": ...}`, not exceptions.** A switched-off
category, context block or goal metric answers:

```json
{
  "error": "memory is intentionally not recorded: it is switched off on the settings page",
  "reason": "disabled"
}
```

A source that could not be read answers `reason: "unavailable"` with the error; a
block health-info has never been filled with answers `reason: "unfilled"`, and a
source that is not set up answers `reason: "unconfigured"` — see
[usage](usage.md#settings). An answer that lost keys to switched-off categories
carries `suppressed_categories`: the disabled category codes whose answer keys were
dropped from this payload, so a missing field reads as a setting rather than a
defect.

**Resolver provenance.** `get_weight_trend`, and the `weight` block of `get_overview`,
carry the full set:

| Field | Meaning |
| --- | --- |
| `order` | The configured priority order for the metric |
| `rows_by_source` | Row count each source actually returned, including one outside the order |
| `sources_used` | The sources that won at least one day |
| `seams` | Boundaries where both sides span 2 or more days: `date`, `from_source`, `to_source`, `step` |
| `switches` | Count of single-day fallbacks — a missed sync, not a real change of device |
| `failed_sources` | Sources in the order that raised, with the reason |
| `unavailable_sources` | Sources in the order that do not hold the metric at all |

The other merged answers carry a subset: `get_blood_pressure` has `order`,
`rows_by_source` and `days_by_source`; each block of `get_body_composition` and
`get_measurement_trend` has `sources_used`, `order`, `rows_by_source`, `failed_sources`
and `unavailable_sources`; `get_daily_checkin` has `weight_sources`. `seams` and `switches` are the weight series'
own — do not branch on them for the per-day tools. `window_clamped` plus a `warning` (a
source stopped its window at the upstream cap) appear where they apply. The distinction
the table exists for: `unavailable_sources` is a mis-set setting, `failed_sources` is a
source that broke, and an empty `sources_used` with neither is a real gap.

**Range arguments are strict.** Dates must be `YYYY-MM-DD`; an invalid or reversed
range is refused with `{"error": ...}` rather than clamped.

**A blood-pressure answer reports the reading context it was given.** health-info
stores `posture`, `side` and `fasted` with a reading, flat on the `/measurements` row;
the source gathers them into one `context` object before the reading is shaped. `get_blood_pressure` never
filters or averages by posture — the reader decides what is comparable — but it says
what the window holds: `context.postures` counts each posture value, `without_context`
counts the readings that carried none, and `context.mixed_posture_days` names the days
holding more than one. A cast of all zeroes on `without_context` means every reading
stated its posture; a nonzero one means a comparison across this window is partly
between a seated and a standing measurement, and the answer must say so.

## The dose grid

`get_medicine_logs` joins the doses health-info holds with the schedule health-info
computes, so "two doses behind" becomes two named doses. `slots` holds one row per
expected dose — `scheduled_for`, `substance`, `strength`, `unit`, `status` — with a
status of:

- `taken` or `skipped` — a dose carrying the same `medication_id` and the same
  `scheduled_for` answered this slot. A duplicated answer counts once; the first row
  read wins.
- `unlogged` — the slot's time has passed and no dose answered it. This is the dose
  that is owed.
- `due` — the slot's time has not arrived. Not the same answer as `unlogged`, and the
  distinction is the point: a dose due at 20:00 is not a missed dose at 09:00.

A slot and the dose that answers it are matched on the instant they name, not on the
text of the stamp: `/expected-doses` writes the installation offset and `/doses` writes
`Z`, so the same dose is `2026-11-02T08:00:00+01:00` on one side and
`2026-11-02T07:00:00Z` on the other.

`unlogged_today` is the count of `unlogged` slots on the installation's current day, for
a client that only reads scalars. That day is health-info's own zone for the account
unless a zone is set on `/settings`, so the grid and this count are on one boundary; a
stored zone that differs from health-info's makes them two — `get_status` names both
zones in `timezone_note` when they differ, so a slot owed across that midnight is read
with it in view rather than as a contradiction. A health-info that does not serve the route
answers `slots: []` with `slots_unavailable` naming the error, and every other key of
the answer is unchanged. `truncated.expected_doses` means the grid read hit the page
ceiling, so `unlogged` is a lower bound.

The dose list and the grid are read uncached on every call, because a dose is logged in
health-info's own UI and only this server's own writes drop the cache: a dose logged at
20:01 is `taken` at 20:03. The other blocks of the answer come from the five-minute
cache as usual. `slots` keeps the newest `default_page_limit` (50) of the window's
slots — a two-year window holds thousands — while `slots_total` and `truncated.slots`
say how many there were and that this read kept the tail. `unlogged_today` counts the
whole window, not the rows shown.

## The profile contract

`get_profile(include)` reads health-info's authored context. `include` is a list of
blocks — `context`, `environment`, `memory`, `constraints` — defaulting to all four.
`context` is always fetched even when omitted: it is the one `/summary` call, and the
memory counts, the gap list and the person block come from it.

`context.domains` is one entry per domain an answer can settle — `state` is `present`,
`none` or `unknown`, with `updated_at` saying when the owner answered, and `enabled`
saying whether the owner still keeps that domain at all. It is the only
place a deliberate absence is readable: "no injuries" and "no symptoms" are the owner's
answer rather than a lack of rows, an answer stores no row at all, and `health_info_rows`
returns the same empty page whether the domain was answered `none` or never asked. A
domain that only reading can settle never appears there; the list is `none`-eligible
domains, which are the ones whose absence someone can state. A domain switched off in
health-info is not a gap to fill: it leaves that service's own gap list, and its block
answers `reason: "disabled"` here without a request.

Each block answers with a discriminator, so an omitted block, an empty one and a
broken one never look alike:

- `{"available": true, "state": "present", ...}` — the block was read and holds rows.
- `{"available": true, "state": "none", ...}` — the block was read and holds none.
- `{"available": true, "state": "unknown", ...}` — the environment block only, and only
  when nobody has said whether the page was ever filled: its `state` is health-info's
  standing answer for that domain, not row presence.
- `{"available": false, "reason": "unfilled"}` — the owner never recorded it.
- `{"available": false, "reason": "disabled"}` — switched off on `/settings`, or
  health-info switched off on `/sources`, or the owner switched that domain off in
  health-info's own pages; no request is made.
- `{"available": false, "reason": "unconfigured"}` — health-info is not set up on
  `/sources`.
- `{"available": false, "reason": "unavailable", "error": ...}` — the read failed.

A row-bearing block (an allergy, injury, condition, memory head) replaces its
`/summary` copy rather than sitting beside it, so a row is never reported twice at
two cache ages. `included` lists the blocks that answered. The constraint blocks and
the memory block are capped at a row count — 7 per block, 6 for memory — and `capped`
names a block that was cut. Every free-text string is cut at 400 characters, so one
long note cannot become the whole answer. The whole composite runs under one
25-second deadline — `unavailable` with an error naming the deadline means it ran
out, and the reason is an upstream that is slow, not missing.

The environment block serves `gym_access`, `equipment`, `work_pattern`, `work_load`,
`cooks_for`, `cooking_facilities` and `notes`. The substance and region fields of the
upstream page are deliberately never read. Its `state` is health-info's own answer about
the domain rather than a count of fields: `unknown` until the owner says something, and an
unfilled page still answers `available: true` with null fields.

## The write tools

There are three, and none deletes. All are registered only when
`writes.collections` is non-empty and health-info is configured. `health_info_create` and
`health_info_propose` belong to the `health-coach` set; `set_domain_state` belongs to
both. That label is metadata, like every other one, and not a filter: a
client given one of these tools can call it, so who *should* have it is the client's
selection, not the server's.

`health_info_create(fields, collection)` is the only path that adds a stored health row. It
POSTs one row into one health-info collection; it never updates and never deletes.

- `collection` is required, with no default: a write that omits it lands nowhere
  rather than in the one collection reserved for the agent's own conclusions. The
  tool's schema lists the whole set this build knows as an `enum`, and
  `get_status.write_collections` is the subset this install ticks — the settings page's
  own list, [usage](usage.md#writes). A collection it does not tick is refused naming
  the settings page, and an unknown name is refused with the whole list health-info
  accepts, with `enabled` beside it. The `enum` documents the set rather than replacing
  that answer: the refusal names the field and the list, which a schema error cannot.
- `fields` of `{"__probe__": true}` asks the shape instead of writing one: the answer
  is that collection's `required` fields, its `fields`, whether it takes `corrects_id`
  and the `rules` of any field health-info publishes as a union chosen by `type`, with
  `outcome: probed` and `created` null. The marker is this server's own and never
  reaches that service, and this answer reads nothing upstream. Everything it answers is
  read from that service's published document rather than a table here: the medicine
  schedule's five shapes are `components.schemas.ScheduleDaily` and its siblings, so
  `rules.types` lists the types the document lists, `rules.required` says what each shape
  needs beside its `type`, and `rules.shapes` carries that shape's own fields with their
  own bounds. A shape renamed or re-bounded upstream changes this answer on the next read.
- A probe may carry the row it means to send: every field of it is checked against that
  shape and refused here by name, all problems at once — `{"substance": "required",
  "strength": "type", "medication_id": "unknown", "schedule.every_days": "range"}` —
  rather than blessed. That is the closed set, the numeric bound, the string or array
  length, the array entry, a nested shape's own required fields, and then the checks a
  real write runs before sending: the metric code a `measurements` row names, and a
  `corrects_id` the schema does not declare. A row those checks let through is then a
  dry run, and `dry_run` says whose: `"health-info"` means the row went to that
  collection's own `/validate` — the create's schema, registry, unit and context checks,
  its warnings and its refusals, inside a transaction it rolls back — with `accepted` as
  the verdict, `warnings` as that service sent them and `would_create` the row a write
  would have stored. A refusal is that service's own `422`, carried untouched: `code`,
  `message`, `details`, `fields`, `allowed`, `required` and `unknown`, beside `accepted:
  false`. The route is read from the document, so an upstream that publishes none answers
  `dry_run: "local"` instead: the check is then this build's reading of the document, and
  a row it lets through can still be refused upstream. `created` is null either way, and
  `checked` plus the `check` sentence say which of the two answered.
- `pinned` in a `memory` row is refused: pinning is the owner's own gesture.
- `health_info_rows` is what is already stored and `health_info_schema` is the body a
  collection accepts, so a write can be built from the tool surface alone.
- A value from a closed set is whatever `get_vocabulary` lists for that field, and
  `write_fields` in its answer is the pairing, published by health-info itself: the tuple
  is not named after the field that uses it, so a measurement's `side` is `SIDE` and an
  injury's is `BODY_SIDE`. Read it first; a guessed value costs a `422`.
- A `measurements` row is validated locally against health-info's metric registry
  before anything is sent: the codes are `get_vocabulary`'s `metrics`, and an unknown
  code, or a shape (`log` vs `panel`) the registry does not allow for that code, is
  refused here, naming the field. An upstream `422` names the field too.
- A successful write answers `outcome: created` with `collection`, `location`,
  `created` and upstream `warnings`, and invalidates the affected cache.
- `idempotency_key` names one attempt, up to 64 characters, and is what makes a retry
  safe: resend it and health-info answers the row that attempt already wrote instead of
  appending a second. That answer is still `outcome: created` — the row is there — with
  `replayed: true` beside it, and nothing was written. A `200` with no key carries no
  `replayed`, because a keyless `200` says nothing about a replay. The key is per
  attempt, so a new attempt needs a new one, and it is never derived from the row: a
  correction is a second row naming the first, and a body-derived key would swallow it
  as a duplicate. A key that is blank, or longer than 64 characters, is refused here —
  the first would silently protect nothing, and health-info refuses the second with a
  `422` whose `fields` says `{"Idempotency-Key": "too_long"}`. It never shortens a key,
  so no two attempts can share a prefix; this side refuses first only so the caller gets
  this build's envelope instead of paying a round trip for the same answer.
- A row carrying `corrects_id` names an existing row for health-info to supersede.
  This is the only way data already stored is ever replaced, and it is still a POST —
  the correcting row is appended, the supersession is upstream's
  ([API in brief](../README.md#api)). Which collections take the field is that
  service's write schema, not a list kept here: `health_info_schema` answers
  `accepts_corrects_id` per collection, and a probe of one collection answers the same,
  so read it rather than assume. A row carrying it where the schema declares none is
  refused here by name instead of paying a `422`, and where that schema cannot be read
  the refusal says it could not be checked rather than claiming the field is undeclared.
- A failed write answers `error`, `source`, `status` and `code` when upstream sent
  them, `created: null`, and `outcome`: `refused` means nothing was stored, which is
  every `4xx` — a `429` past its retries included, since a throttled request is
  rejected before it reaches the view and re-sending cannot duplicate it — and `422`
  with `code: local_validation` is one this side refused, so nothing left it at all.
  `unanswered` is the case that may have committed with its answer lost: the POST
  answered with no status at all, or a `5xx`. A read-back then says what landed, but it
  cannot make a re-send safe — with no key a retry is a new row — so the safe retry is
  one carrying the same `idempotency_key` the first attempt sent. This side mints no key
  of its own: one the caller never sent would protect an attempt nobody named. `fields`
  maps each refused field to why, in health-info's own words: its `fields` map wherever
  it sent one, so a wrong type and an out-of-range value stay apart, and otherwise
  `invalid` for a field its `details` names, `unknown` for one of its `unknown` list and
  `required` for one of its `required` list. Those are the eleven words it emits —
  `required`, `unknown`, `type`, `member`, `range`, `format`, `precision`, `timezone`,
  `too_long`, `too_short`, `invalid` — and this build adds none of its own. That map is
  built from a pydantic table, so an unmapped kind can still arrive verbatim, as
  `finite_number` does for an infinity. There is no `cache_age_hours` in that answer: a
  write reads no cache.
- The environment is not writable from here at all: `PATCH /environment` (gym access,
  equipment) is the owner's own page in health-info, and a `memory` row is not a
  substitute for it. A domain's standing state is, through
  `set_domain_state(domain, state)` — see below.
- Tool annotations say what a client may assume: `health_info_create` and
  `health_info_propose` are `read_only: false`, non-destructive and not idempotent;
  `set_domain_state` is `read_only: false`, non-destructive and idempotent, because the
  same answer again changes nothing;
  `refresh_cache` is `read_only: false`, `destructive: true`, idempotent; every other
  tool is `read_only: true` and idempotent.
- `destructive: false` on the proposal tool describes the call, not what the call can lead
  to: it queues one request, and nothing is removed until the owner clicks. So a client
  that auto-approves non-destructive writes will send these without a prompt, which is
  intended — the gate that matters is that click rather than the prompt, and asking twice
  for one decision would teach a caller to approve retractions reflexively.

### Asking instead: `health_info_propose(collection, row_id, reason)`

A row that should not exist at all — a duplicate, a test row, one written into the
wrong collection — is not something either tool above can remove. This one asks the
owner to remove it: it POSTs one proposal to health-info, which queues the row on that
service's `/proposals` page, where the owner reads `reason` and clicks. The retraction
then runs in his own session under the row's own rules.

- Why not a delete: a `DELETE` destroys content, and an instruction injected through a
  note or a workout name would become destructive. This server's write verbs are `post`
  and `put`, and `tests/test_sources_readonly.py` fails the build if a `PATCH` or `DELETE`
  appears anywhere, or a `put` outside the client and its one call site. A proposal keeps the destructive click with the owner. That is
  this build's restriction rather than health-info's, which routes `DELETE` on each
  collection it writes — so the credential, not this tool, is what bounds a leak.
- One row per call, by design. Several targets in one ask would let a single injected
  line widen into a plan to empty a collection. `health_info_rows` lists the ids.
- It is not how a wrong row is fixed: that is `health_info_create` with `corrects_id`.
- `collection` is one of the same set `health_info_create` publishes, and it is not
  filtered by `writes.collections` — an ask to retract a row is not a write into that
  collection. An unknown name is refused here with the whole list beside it.
  `practitioners` is the one name `health_info_rows` reads and this route does not take:
  a practitioner row is readable here and cannot be proposed away, so that refusal names
  the real cause — the owner removes one on health-info's own page — rather than calling a
  collection the caller has just read from unknown.
- `reason` is what the owner decides on, so a blank one is refused rather than queued, and
  so is one past the 2000 characters health-info accepts — that service refuses a longer
  one with a `422` rather than shortening it. A `row_id` below 1 is the same refusal: rows
  are numbered from 1 there.
- The answer is the create shape — `outcome`, `collection`, `location`, `created`,
  `warnings`, `contract_version` — because it stored one proposal row. A second ask for
  a row that already has one open answers that proposal with `200` and `replayed: true`
  and writes nothing, so a retried ask never queues twice while the ask is still open.
  That is a row's answer, not a key's, which is why this tool takes no
  `idempotency_key`: asking again is already safe without one. Deduplication is the open
  ask alone, so once the owner has dismissed one, a fresh ask queues again — 201, and
  nothing in that answer says the owner already said no.
- An upstream `422` names the field instead of the list: a row id this account does not
  own, a blood-pressure panel's own component — those are measurements in their own right,
  `systolic_bp` and `diastolic_bp`, with no delete of their own, so the panel is the target —
  or a row a correction has already superseded, which is the create tool's to replace. A
  `5xx` is `unanswered`, and asking again finds the open proposal rather than queueing a
  second while that ask is still open.


### Recording that a domain is empty: `set_domain_state(domain, state)`

`set_domain_state(domain, state)` records the owner's standing answer about one domain: that
nobody has asked yet (`unknown`), or that he has nothing in it (`none`). It is the one write
here that stores no row — health-info keeps it as the domain's own state — so a collection
holding no rows reads `none` because the owner said so rather than because nothing was
found. The readback is already in `get_profile`'s `context.domains`, beside the state and
when it was set.

- The domains that take one are health-info's registry, not a list here. Any other domain is
  refused with `code: invalid_state` and that service's own `allowed` list, so the answer
  never drifts from the set it describes.
- `state` is `unknown` or `none`; anything else is the same refusal, naming the two.
- The same answer twice changes nothing, which is why the tool is annotated idempotent.
- Nothing else about a domain is written: no row is created, and no row's field is edited.
- A stored answer is `outcome: stored`, `domain`, `state`, `status` and `contract_version`.
  A refusal is `error`, `status`, `code`, `allowed` where that service sent one, and
  `outcome: refused`; an `unanswered` one is the same shape for a retried `5xx` or a
  connection error that outlasts the retries, where the answer was lost. An `unanswered`
  write is safe to send again: the same body leaves the same state. `state` is health-info's
  own derived answer, so it is what the domain now reads as rather than an echo of what was
  sent: `none` where the owner said so and nothing was recorded after, `present` where rows
  exist, `unknown` where nobody has answered. A `state` of `unknown` on a domain that holds
  rows therefore answers `present`, and `get_profile`'s `context.domains` says the same.


## Caching

Every source's responses are cached for `CACHE_TTL_MINUTES` = 5 minutes, fixed —
not a setting. The cache is per account, under `CACHE_DIR/<account id>/`, and namespaces
are per source inside it; a cache key embeds the query window, so one fresh entry says
nothing about another range. A frame source does not cache an empty result; health-info
stores a page as fetched, an empty one included, unless the read hit the page ceiling.
Two health-info windows are the exception and are not cached empty: `/measurements` and
`/expected-doses` are filled by a sync and by an authored schedule, so an empty answer
there may be a sync or a schedule that has not landed yet. Every health-info read goes
through that one cache, the timeline and the lab list included, so a repeated question
costs no upstream request.

`get_data_quality` reports, per source, the entry count and the newest entry's age
against that TTL; `refresh_cache(source)` clears a namespace and the next query
re-fetches, and `"all"` clears every namespace of the caller's own account, never another
account's files. A sweep on write keeps 30 days of entries and at most 500 files per
namespace, oldest beyond the cap dropped. One process owns one cache: never point two
servers at one data directory.
