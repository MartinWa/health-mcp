# Usage

Health MCP is a FastMCP server over Django that unifies personal health data from four
optional upstream APIs — Open Wearables, strong-data, health-info and omron-data —
behind about forty read-only analysis tools and three write tools. It runs over stdio for
an MCP client on the same machine, or as a container behind a reverse proxy taking
bearer tokens. The browser side is small on purpose: three pages that configure the
server, and nothing that renders the health data itself — the MCP client is the reader.

This page follows the order a new installation meets them: an account, the sources
page, the settings page, a token, a connected client, and then the tools themselves.
[API](api.md) is the contract behind every tool name this page mentions.

## Accounts

Every account is created by an administrator. The first one is made from the machine
that runs the server, with both key environment variables set:

```sh
uv run python manage.py migrate
uv run python manage.py createsuperuser
```

Log in at `/accounts/login/`. Sessions are Django's own, stored in the database; there
is no self-service registration and no password reset by e-mail.

**An account is a whole configuration.** Each account has its own settings document —
categories, priority, context blocks and the writes allow list — its own source rows with
its own encrypted tokens, its own built sources and its own cache directory. Nothing on
`/sources` or `/settings` is shared: two accounts may name the same source with different
tokens, and neither can read the other's data.

What that means for a client: a bearer token names an account, so the answers it gets
describe that account's sources and nothing else, and a missing or unknown token is
refused before any tool runs. stdio, which has no request to take an account from,
serves the one account `HEALTH_MCP_USER` names — one active account needs no value,
and with several the process refuses to start and says why.
[Accounts and tokens](deployment.md#accounts-and-tokens) owns the mechanism.

Five wrong passwords for one username, or from one address, pause sign-in for 15
minutes, and the right password is refused until the pause ends
([django-axes](https://github.com/jazzband/django-axes), DB-backed). `/admin/` is for
staff only and holds the accounts and the lockout records — nothing else; each
account's configuration lives on `/sources` and `/settings`, not in the admin.

The site root `/` redirects: to `/settings` when you are signed in, to the login page
when you are not. `/healthz`, `/static/app.css`, the admin's static files and the
login and logout views are the only anonymous paths.

## What the server is

One process serves both halves. In HTTP mode a single ASGI app routes `/mcp` to the MCP
server of the account the request's token names, and everything else to Django; in stdio
mode the same boot path migrates the database and then hands one account's server to the
client. Both transports refuse to start without `HEALTH_MCP_SECRET_KEY` and
`HEALTH_MCP_ENCRYPTION_KEYS` ([quick start](../README.md#quick-start)); the boot migrates
the database first, so even stdio needs them.

Accounts, sessions, bearer tokens, every account's source tokens and every account's
settings document all live in one SQLite file under the data directory. No environment
variable configures a source: a source is entered on `/sources` and nowhere else, so a
rotated credential cannot hide in a `.env` the page does not show.

## Configuring sources

`/sources` configures the signed-in account's own sources, and holds one card per
upstream: `omron` (omron-data), `openwearables` (Open Wearables), `strong` (strong-data)
and `records` (health-info). Each card is collapsed until you follow its *Edit* link,
which opens the form for that one source.

A card carries:

- **URL** — the upstream API's base URL. Every source needs one.
- **User ID** (Open Wearables) or **Owner ID** (strong-data) — the identity to read
  as, where the upstream requires one.
- **Token** — the API token, typed into a password field. It is written to that
  account's own database row, encrypted at rest with Fernet under the first key of
  `HEALTH_MCP_ENCRYPTION_KEYS`; the settings document itself never holds a token. An
  empty box keeps the token already stored; *Clear the stored token* removes it.
- **Enabled** — the switch. Saving an enabled source without its required fields is
  refused and names what is missing.

The card head shows one badge: `reachable` or `unreachable` from that account's running
server's own status check, `not configured` when the source cannot run, `off` when the
switch is off, and `unknown` when the check did not answer in time. A stored token the
current key ring cannot decrypt reads as `unreadable with this key`, not `set`: this
happens after the key list was rotated, and the remedy is to enter the token again.

A save reloads the sources live — that account's server rebuilds its tool list without a
restart, and no other account's server changes — and the page answers *Applied. Reconnect
the client if it still shows the old tools.* A source switched off is skipped, and the
reason it is skipped shows up in `get_status` under `skipped`.

## Settings

`/settings` edits the signed-in account's settings document: validated JSON in that
account's own row, written by this page and by `/sources`, and read whenever the server
serves that account. The page is one form with five sections — Categories, Context,
Priority, Day, Writes — and a single *Save changes* button; *Saving applies the change
to the running server.*

### Day

The zone every date in this account's answers is a calendar date in. A stored zone
(`tz` in the document) wins over everything else, because one account's day is the most
specific statement. Blank takes health-info's own zone for this account — the one its
expected-dose grid and its adherence render in — and only falls back to the deployment's
`TZ` when that service cannot be read or keeps no zone. It applies to every source at
once — the cache is already per account, so nothing is left on the old day — and
`get_status` is honest about what was used: `timezone` and `timezone_source`
(`settings document`, `health-info account`, `environment` or `default`), plus
`environment_timezone` when the deployment's `TZ` says something else. A name that is not
an IANA zone is refused at save.

health-info keeps a zone of its own per account, and its expected-dose grid and its
adherence render in it, so `get_status` names that one too: `account_timezone`, with
`timezone_note` saying which answer is bucketed in which zone when the two disagree. That
is what a stored zone other than health-info's does — set `Pacific/Auckland` on an account
whose service keeps `Europe/Berlin` and the two answers are not on one boundary:
`get_medicine_logs` carries that account's grid and, from the same call, an
`unlogged_today` counted by this server's day, and the note names both zones rather than
implying the one. Bucketing a dose into our day while the grid says another is the
mistake it exists to prevent.

### Categories

Categories are the kinds of data this account serves. Sixteen codes exist; the
page groups them as Body, Activity and sleep, Training, and Records. A ticked box is
served; unticked means intentionally not recorded.

A switched-off category costs more than its own tools: the tools whose whole payload
is that category refuse with `reason: "disabled"`, and its answer keys are dropped
from every other answer, with `suppressed_categories` naming what was lost. The point
is that the agent stops asking: an answer with the field missing reads as a setting,
not as a defect.

The document stores this as `categories.disabled`, a deny list of category codes.
The spelling `metrics` is accepted as the older name for the same block.

### Context

Context is the health-info half of the same idea: six blocks — `allergies`,
`conditions`, `injuries`, `checkins`, `environment`, `memory` — each with its own
tick. Polarity is the opposite of the categories card: here the document stores
`context.disabled`, and an account that lists nothing serves every block,
because a read cannot lose data.

A disabled block makes no request at all: tools that would read it answer
`available: false` with `reason: "disabled"`, and `get_status` names the switched-off
blocks in top-level `disabled_blocks`.

One conflict is refused at validation: a block in both `context.disabled` and
`writes.collections` fails the save with *the agent could write what it cannot read
back*. Allow a write only to a block the agent can also read.

### Priority and resolver

Three categories can be filled by more than one source: `body_weight` (omron,
openwearables, records), `body_fat_pct` (omron, records) and `blood_pressure`
(omron, records). The Priority section holds one rank per source for each of them,
best first, and a one-owner metric with a configured order — `waist_cm`, which only
health-info stores — is listed with its single rank.

The resolver is per local day, never an average: the first source in the order that
has a value for that day wins the whole day. Two devices' readings on one day never
merge into one figure, and a change of winning source mid-window is reported rather
than smoothed — a multi-day change of source surfaces as a `seam` with the step
between the two sides, and a single-day fallback (a missed sync, say) is counted in
`switches`. The weight trend, and the `weight` block of `get_overview`, carry the full
set of provenance fields — `order`, `rows_by_source`, `seams` and `switches`; the other
merged answers carry a subset, which [API](api.md#answer-conventions) lists. `seams` and
`switches` are information, not errors: the scale measures, the other source stores, and
the series says which did what.

A source the order names but that cannot supply the metric is reported in
`unavailable_sources` or `failed_sources` rather than read as a gap, so a mis-set
setting never looks like missing data. A switched-off source drops out of the ranks
the page offers; a rank left empty or a source ranked twice is refused at save.

Two resolver tools read the whole vocabulary rather than one metric: `get_weight_trend`
is the weight series, and `get_measurement_trend(metric, ...)` answers any per-day
metric the built sources declare — `waist_cm` and a logged `pulse` are the ones with no
tool of their own. Both
carry the same provenance, and an unknown metric comes back with the codes this
installation can serve rather than an empty window — as does a panel metric such as
`blood_pressure`, which has its own tool because its rows carry no single value.

### Writes

`writes.collections` is the allow list of health-info collections `health_info_create`
may fill. It is exactly the collections that service accepts a POST on, and the names are
in one place: `get_status.write_collections` is what this install ticks, and the write
tool's own schema lists the same closed set as an `enum`, so neither page repeats them
([API](api.md#the-write-tools)). A proposal names a row in any of that set rather than
being limited to the ticked subset, because it writes no health data. health-info's
`practitioners` and `labs` are read-only with no write schema at all, and its
`environment` page is the owner's own rather than a row, so no amount of work here makes
either of those writable; a domain's standing state is the one singleton that does have a
tool, and it sets no row. The list
is the switch: an empty list means writes are off — `get_status.writes_enabled` says so
— and no write tool is registered at all. There is no separate on/off key; a legacy
`writes.enabled` in an old document is dropped, and an install that had it off keeps
zero collections.

The write/read conflict rule from the Context section applies here: name a collection
in both lists and the save is refused.

### Saving

A save writes the document and, when the page is `/sources`, the token, in one
transaction; that account's running server then reloads its sources and reconciles the
registered tool list — tools of sources that went away are disabled, tools of new
ones appear. Clients are told the list changed; reconnect to pick it up.
A refusal re-renders the page with the reason and changes nothing.

## Tokens

`/tokens` issues the signed-in account's bearer tokens for `/mcp`. Give a token a name
you will recognise (unique per account, at most 64 characters) and an optional expiry of
1 to 3650 days; leave the expiry empty for one that does not expire on its own.

A token belongs to the account that issued it and reaches that account's sources and
nothing else, so issue one per client rather than sharing one between people: revoking it
stops that one client and leaves the account's other tokens alone. The routing behind
that — and the environment tokens that name their account instead of being issued here —
is in [Accounts and tokens](deployment.md#accounts-and-tokens).

Only a SHA-256 digest of the secret and its first 8 characters are stored, so the
secret exists only in the response that created it: it is shown once, through the
session, and cannot be recovered afterwards. Replace a lost secret with a new token.

Revoke stops a token on its next request; the row stays as history. There is no
delete, because the row is the record that the token existed.

## Connecting an MCP client

Two transports:

```sh
# stdio: the client on the same machine spawns the server, for the one account
# HEALTH_MCP_USER names
uv run python -m health_mcp.server

# streamable HTTP: the container behind a proxy, bearer auth on /mcp, the token's
# account answering
# http://127.0.0.1:8000/mcp  with  Authorization: Bearer <secret>
```

`/mcp` takes the `Authorization: Bearer` header only. The token is verified against
the environment digests first (`MCP_BEARER_TOKENS`, as `name:sha256hex` entries or
`name:sha256hex:username` when it has to say whose data it reads, or a single
`MCP_BEARER_TOKEN` hashed to the name `default`), then against the Token table behind
`/tokens`; the client id a server log sees is the configured name or
`username:token-name`. Anonymous access is limited to `/healthz` and the static and
login paths. `MCP_PATH` defaults to `/mcp` and may not shadow the Django pages.

Which tools a client should see is decided per client, not per connection: the server
registers every tool of every configured source, and the two exposure sets — `health`
and `health-coach` — say which subset each client persona gets. The health-coach set
adds adherence, goals, readiness, workload, medicine impact, the deeper Open
Wearables reads and two of the three write tools — `set_domain_state` is in both sets,
since either persona may need to record that a domain holds nothing;
[API](api.md#exposure-sets) lists both sets and the command that prints them.

## Composite tools

Start with the composites; they answer the questions the per-source tools would need
several calls for, and they say what is missing instead of answering with a quiet
subset:

- `get_overview` — one window, one answer: weight, sleep, activity, recovery,
  workouts, lifting. `missing` names the sources that are not configured; a block
  that failed is reported, not dropped.
- `get_daily_checkin` — one day: sleep hours, workout minutes, recovery score,
  weight, lifting volume, and the day's own check-in answers under `subjective`.
- `get_readiness` — per day: recovery, sleep, prior-day lifting volume, and how the
  day felt on the owner's own 1-5 scale, so a hard session against soreness 5 is
  visible as the trade it is.
- `get_profile` — the authored context, below.
- `get_sleep_training_correlation` — lifting volume against sleep, with the lag in
  days (0-7, default 1).
- `get_goal_progress` — one goal's progress, and it names what decided the count:
  `programme` carries the `id`, `name` and `started` of the health-info programme row
  the workout types came from, plus how many programme rows exist, and `sources_used`
  names the feed that counted. A second programme row is a duplicate upstream rather
  than a version, so a count that changed shape between two calls is visible there;
  `health_info_rows` lists the rows themselves. A window outside the goal's own period
  reports `target_applies: false` and withholds `progress_pct` rather than printing a
  percentage of a period it is not measuring.

When data looks stale, call `refresh_cache`. Cached responses are fresh for 5
minutes — a fixed policy, not a setting — and `refresh_cache` clears one source's
namespace in the caller's own cache (`source: "all"` clears every one of them, and no
other account's files); the next query re-fetches. It is the one destructive tool, and
its annotations say so. `get_data_quality` reports, per source, how old the newest
cached entry is against that 5-minute window, which is a hint about freshness and not a
promise about the entry a particular query will read.

Two fields tell you what a setting removed rather than what failed:

- `suppressed_categories` — the switched-off categories whose answer keys were
  dropped from this answer. The rest of the payload is intact; the named categories
  are the gap.
- `disabled_blocks` (on `get_status`, top level) — the context blocks switched off on
  the settings page. Tools that would read one answer `available: false`,
  `reason: "disabled"`, and make no request.

## Authored context

`get_profile` reads what health-info holds about the person rather than the body:
goals, the current programme, regimen, the constraint state, the memory counts, and
what is not recorded yet. `include` selects blocks — `context`, `environment`,
`memory`, `constraints` — and defaults to all four; `context` is always fetched,
because the memory counts, the gap list and the person block come from that one call.

Each block answers with a discriminator: `available: true` and `state: "present"` or
`"none"` when it was read, or `available: false` with a `reason` — `unfilled` (the
owner never recorded it), `disabled` (switched off on the settings page),
`unconfigured` (health-info is not set up on `/sources`) or `unavailable` (with the
error). An omitted block and an empty one therefore never look alike, and `included`
names the blocks that answered. Rows are capped, and `capped` names a block this
server cut; `fetch_truncated` means upstream had more rows than were read. The whole
composite runs under one 25-second deadline. The environment block serves gym access,
equipment, work pattern and load, cooking facilities and notes; the substance and
region fields of the upstream page are deliberately never read.

`get_memory` is the lookup into what was concluded before: pinned rows first, then
open follow-ups by due date, then newest, filtered by `subject`, `contains`, `kind`,
`status` (`active`, `superseded` or `done`) or `pinned`. A superseded row stays in the
list upstream, so `status` is how one is told from a live one without reading every
statement. It keeps at most 25 rows; `truncated` means this read kept fewer rows than
it matched and `fetch_truncated` means upstream had more pages, and the two are kept
apart because one is a filter and the other is a page ceiling.

`get_vocabulary` answers the closed values health-info publishes. `enums` is keyed by
registry tuple, never by the field that accepts one, so the answer carries
`write_fields` — the field-to-tuple pairing for every enum-typed field a write can send,
not only the obvious ones, because a measurement's `side` is `SIDE` while an injury's is
`BODY_SIDE`. Look the field up there rather than guess a value and pay a `422`; a field
that service's write schema refuses, an appointment's `status` among them, is absent by
design. `units` is `{display, aliases}`: the printed form of a unit and the spellings
accepted on input, while the unit a metric is stored in is the metric registry's
business. `context` holds the `posture`, `side` and `fasted` a measurement can record,
and `fasted` arrives as `"true"`/`"false"` where the body takes a boolean. `anchors`
labels each check-in field's low and high end rather than listing codes to send. The
document is forwarded as that service publishes it, so the
`contract_version` and `registry_version` it stamps on the document arrive with it and a
value refused elsewhere can be checked against the version in hand.

## Medicine and the doses that are owed

`get_medicine_logs` answers what was logged, per substance, and `get_medicine_impact`
compares dose days against the days around them. Ask the first one "what do I still
owe today": its `slots` list is health-info's own schedule joined with the doses it
holds, one row per expected dose with a status of `taken`, `skipped`, `unlogged` (the
time passed and nothing answered it) or `due` (the time has not arrived). A dose owed
at 20:00 is not a missed dose at 09:00, and `unlogged_today` is the count of the first
for a client that reads only scalars. The dose list and the schedule are read uncached
on every call, so a dose logged at 20:01 is `taken` at 20:03 — the one pair of reads in
this server that never come from the five-minute cache, because a dose is authored in
health-info's own UI and only this server's writes drop it. A slot matches its dose on
the instant, not on the stamp's text: the two endpoints render one moment as `+01:00`
and as `Z`.

`get_blood_pressure` reports the context a reading was taken in — `posture`, `side`,
`fasted` where health-info stores them — in its `context` block: the postures the
window holds, how many readings carried none, and which days hold more than one. It
never filters or averages by posture. Data with a silent mix of seated and standing
readings is not comparable, so the answer states the mix and leaves the judgement to
the person reading it.

## Writing with health_info_create

`health_info_create(fields, collection)` is the only tool that adds a stored health row, and
it exists only when `writes.collections` is non-empty and health-info is configured. It
POSTs one row into one collection; nothing in this server updates a row or deletes
anything.

`collection` has no default: a write that omits it lands nowhere rather than in the one
collection reserved for an agent's own conclusions. Three reads make a row buildable
without guessing: the tool's schema lists every collection this build knows as an
`enum`, `get_status.write_collections` is the subset this install ticks, and
`health_info_schema` digests health-info's own OpenAPI document into each collection's
POST body — its fields, which are required, which nests what, and which collections take
`corrects_id` — while `health_info_rows` lists what is already stored, ids in hand.

A probe is the cheap version of the same question: `fields` of `{"__probe__": true}`
answers one collection's shape and, for a field health-info publishes as a union, that
union's own rules, without reading or posting anything. Send the row you mean to write
beside it and every field of it is checked against that shape rather than blessed, all
problems named at once: a `cycle` with no `on_days` comes back as `{"schedule.on_days":
"required"}`, an unknown key as `{"medication_id": "unknown"}`, and a value outside its
bound as `{"schedule.every_days": "range"}`, a weekday outside 1..7 as
`{"schedule.days_of_week": "range"}`. It also runs what a write checks before sending —
the metric code a `measurements` row names, a `corrects_id` the schema does not declare —
so a row the probe refuses is a row the write would have refused, and costs no call.

A row that survives those checks is a dry run, and `dry_run` says whose it was.
`"health-info"` means the row went to that collection's own `/validate`: the create's
checks, warnings and refusals, inside a transaction that is rolled back, so `accepted` is
that service's verdict, `warnings` are its own words, and `would_create` the row a write
would have stored. A refusal is carried untouched — `code`, `message`, `details`,
`fields`, `allowed`, `required`, `unknown` — with `accepted: false`. An upstream that
publishes no such route answers `dry_run: "local"`: the check is then this build's reading
of the document, so a row it lets through can still be refused upstream. `created` is null
either way, because a probe writes nothing.

What belongs where: `memory` holds the agent's own conclusions, `symptoms` and
`checkins` hold events, `measurements` holds numbers, and the rest follow health-info's
own documentation. The environment and a domain's standing state are the owner's own:
gym access and equipment are edited on health-info's environment page, "no injuries" is
a domain state set there, and neither has a tool here. A `memory` row is not a stand-in
for either. Four refusals are worth knowing before the first write:

- A collection the settings document does not allow is refused with an error that
  names the settings page. This is the allow list at work, not a bug.
- `corrects_id` where that collection's write schema does not declare it is refused by
  name, before anything is sent. Which collections those are is the document's answer,
  not a list to memorise: `health_info_schema` reports `accepts_corrects_id` per
  collection, and a probe reports the same for one, so a collection that has since
  gained the field is written. Where the schema cannot be read the refusal says it could
  not be checked rather than claiming the field is undeclared.
- A `memory` row carrying `pinned` is refused: pinning is the owner's own gesture,
  and the agent does not make it. Write the row without the field.
- A `measurements` row is validated locally before anything is sent: a metric code
  health-info does not list, or a shape the registry does not allow for that code,
  comes back as a refusal naming the field, not as an upstream traceback. The codes are
  `get_vocabulary`'s `metrics`, each with its unit and the `use` it accepts. An upstream
  `422` names the field too.

One carve-out lets stored data change: a row carrying `corrects_id` names an existing
row, and health-info supersedes that row. This is the only way data already written is
ever replaced, and it is still a POST — the server appends a correcting row and lets
health-info do the superseding. Which collections take the field is that service's own
write schema: `accepts_corrects_id` in `health_info_schema`, or in a probe of the one
collection, is the answer to read. Without it, a correction is a second row beside the
first, and the newest wins on every read.

A refused write answers `status` and `code` when upstream sent them, and `outcome`:
`refused` means nothing was stored — every `4xx`, including a `429` past its retries,
which is rejected before the view runs, and a `422` with `code: local_validation`, which
is one this side refused — and `unanswered` means the row may have committed with its
answer lost, which is the POST answering with no status at all or a `5xx`. A read-back
after `unanswered` says what landed; it does not make a re-send safe, because with no key
a retry is a new row. The safe retry is one carrying the same `idempotency_key` the first
attempt sent, and this side mints none: a key nobody sent would protect an attempt nobody
named. `fields` splits a refusal per field, in health-info's own words where it sent
them — a wrong type and an out-of-range value stay apart — and otherwise `invalid` for a
field its `details` names, `unknown` for its `unknown` list, `required` for its
`required` list. Those are the eleven words it emits — `required`, `unknown`, `type`,
`member`, `range`, `format`, `precision`, `timezone`, `too_long`, `too_short`, `invalid`
— and no word here is invented; an unmapped pydantic kind can still arrive verbatim, as
`finite_number` does for an infinity.
A successful write is `outcome: created` with the row under `created`, and every refusal
carries `created: null`, so one key answers "did it land". The answer carries no
`cache_age_hours`, because a write reads no cache — that figure belongs to a read.

A write may carry `idempotency_key`, which names one attempt and is what makes a retry
safe. Resend it and health-info answers the row that attempt already wrote instead of
appending a second; that answer is still `outcome: created`, with `replayed: true` beside
it, and nothing was written twice. A `200` with no key says no such thing, and carries no
`replayed`. It is per attempt, so a new attempt needs a new key, and it is never derived
from the row: a correction is a second row naming the first, and a body-derived key would
swallow the correction as a duplicate. A blank key is refused here, because it would
silently protect nothing. One longer than 64 characters is refused here too — health-info
would answer it with a `422` whose `fields` says `{"Idempotency-Key": "too_long"}`, and
would never shorten it, so refusing first only saves a round trip for the same answer.

## Asking for a retraction

`health_info_propose(collection, row_id, reason)` asks the owner to retract one row, and
is registered on the same switch as the create tool. It writes no health data: it queues
a proposal, which appears on health-info's `/proposals` page, and the retraction runs in
the owner's own session when he clicks. This server deletes nothing: its two write verbs
are `post` and `put`, and an injected instruction in a note or a workout name cannot turn
into a deletion here. That is this build's restriction rather than health-info's — that service exposes
`DELETE` on each of the fifteen collections to the same bearer token, so a token that
leaked is worth revoking whatever this side offers.

Use it for a row that should not exist at all: a duplicate, a test row, a row written into
the wrong collection. It is not how a wrong row is fixed — that is `health_info_create`
with `corrects_id`, which supersedes the row and leaves both in the audit. One row per
call, because several targets in one ask would let a single injected line widen into a
plan to empty a collection.

`reason` is what the owner decides on, so it is required and a blank one is refused rather
than queued. Asking twice for a row that already has an open proposal answers that
proposal with `replayed: true` and queues nothing, so a retry is safe without an
`idempotency_key` — this tool takes none. That covers the open ask only: once the owner has
dismissed one, a fresh ask queues again without telling you he already said no, so read the
row and the reason before repeating a question he has answered. The rest of the answer is
the create shape, and a `422` names what was wrong.

## Recording that a domain is empty

`set_domain_state(domain, state)` records a standing answer about one domain, registered on
the same switch as the other two write tools. `unknown` means nobody has asked yet, `none`
means the owner knows he has nothing in it. It is the one write here that stores no row:
health-info keeps it as the domain's own state, so a domain with no rows reads `none`
because he said so rather than because nothing was found. `get_profile` serves it back in
`context.domains`.

Give it the domain name health-info itself uses. The ones that take an answer are that
service's registry, not a list in this server, so a domain that cannot be empty — identity,
the environment, the programme — is refused with `invalid_state` and the list of the ones
that can. The same answer twice changes nothing.

A stored answer carries `outcome: stored`, `domain`, `state`, `status` and
`contract_version`; a refusal or an `unanswered` write carries `error`, `status`, `code`
and `allowed` where health-info sent one, and no `domain`. An `unanswered` write is safe
to send again, since the same body leaves the same state. That `state` is health-info's
own derived answer rather than an echo of what was sent: `none` where the owner said so
and nothing was recorded after, `present` where rows exist, `unknown` where nobody has
answered. Sending `unknown` for a domain that holds rows therefore answers `present`.

## From a token

```sh
# list the tools this deployment registers, for one exposure set
uv run python -m health_mcp.tools --names --agent health-coach

# the authoritative full surface, whatever is configured right now
uv run python -m health_mcp.tools --names --all-sources
```

A minimal client conversation over streamable HTTP:

```sh
curl -fsS -H "Authorization: Bearer <secret>" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  https://health-mcp.example.com/mcp \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

Every tool answer is JSON; the conventions it follows — dates, caps, the resolver
provenance fields, the error shape — are in [API](api.md#answer-conventions). The
settings page this document describes writes the document the tools read; when an
answer says `disabled`, the fix is a tick on `/settings` or `/sources`, not a retry.
