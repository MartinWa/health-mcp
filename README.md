<p align="center">
  <a href="https://github.com/MartinWa/health-mcp/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/MartinWa/health-mcp/actions/workflows/ci.yml/badge.svg?branch=main"></a>
  <a href="https://github.com/MartinWa/health-mcp/releases/latest"><img alt="Latest release" src="https://img.shields.io/github/v/release/MartinWa/health-mcp?label=release"></a>
  <a href="https://github.com/MartinWa/health-mcp/pkgs/container/health-mcp"><img alt="Container image on GHCR" src="https://img.shields.io/badge/ghcr.io-health--mcp%3Alatest-2496ED?logo=docker&amp;logoColor=white"></a>
  <a href="LICENSE"><img alt="License: PolyForm Noncommercial 1.0.0" src="https://img.shields.io/badge/license-PolyForm%20Noncommercial%201.0.0-blue"></a>
</p>

# Health MCP

A [Model Context Protocol](https://modelcontextprotocol.io) server for personal
health data. It sits in front of four optional upstream APIs — Open Wearables,
strong-data, health-info and omron-data — and unifies what they hold into about
forty analysis tools — three of them write, and none deletes — one SQLite file and
three Django pages. It runs
over stdio for a local MCP client, or as a container behind a reverse proxy
taking bearer tokens.

The server keeps no authored data of its own: sources are configured on
[`/sources`](docs/usage.md#configuring-sources) and the switches that shape every
answer live on [`/settings`](docs/usage.md#settings). Everything else is reading
and arithmetic. Each account has its own copy of both and its own MCP server, so a
bearer token reaches one account's data and no other
([accounts](docs/deployment.md#accounts-and-tokens)).

- One container, one database file: accounts, sessions, bearer tokens and every
  account's settings document and source tokens in one SQLite file, no sidecar, no
  telemetry ([backup and recovery](docs/backup-and-recovery.md))
- Sources are optional and entered per account in one place, `/sources`: url, ids, an
  `enabled` tick and a token stored encrypted at rest — no environment variable
  configures a source ([configuring sources](docs/usage.md#configuring-sources))
- Composite tools that answer across sources: `get_overview`,
  `get_daily_checkin`, `get_profile`, `get_readiness`, `get_workload` (ACWR),
  `get_sleep_training_correlation` and the rest
  ([composite tools](docs/usage.md#composite-tools))
- Per-day source priority for multi-source metrics: the first source holding a
  local day wins it, never averaged, and a change of source is reported as a
  `seam` or a `switch` instead of hiding as a silent jump
  ([priority](docs/usage.md#priority-and-resolver))
- `context.disabled` on `/settings` switches individual health-info blocks off —
  allergies, conditions, injuries, check-ins, environment, memory — so a block
  answers `available: false` and makes no request ([settings](docs/usage.md#settings))
- `get_memory` looks up what was concluded before: pinned rows first, then open
  follow-ups by due date, filtered by subject, text, kind or pinned
  ([authored context](docs/usage.md#authored-context))
- `get_vocabulary` answers the value sets health-info publishes — event kinds, injury
  statuses and the rest, keyed by registry tuple, plus `write_fields` pairing each
  enum field a write can send to its tuple — so a write checks a value instead of
  guessing at one ([authored context](docs/usage.md#authored-context))
- `health_info_rows` lists one collection as it stands — a page of rows with their ids,
  newest local day first (for `appointments` and `events`, whose window reaches a year
  ahead, the nearest upcoming one first), and the window and truncation flags saying what
  it left out —
  so a duplicate row is visible instead of ranked away, and `health_info_schema` digests
  health-info's own OpenAPI document into the body each collection accepts
  ([the write tools](docs/api.md#the-write-tools))
- `health_info_create` is one of three write tools, aimed at health-info and only
  registered when a collection is allowed; a row carrying `corrects_id` is the
  one way existing data is superseded, and everything is otherwise append-only
  ([the write tools](docs/api.md#the-write-tools))
- `health_info_propose` queues one row for the owner to retract. It writes a
  proposal and never a delete: the destructive click stays his, and one row per
  call means a single injected line cannot widen into a plan to empty a
  collection ([the write tools](docs/api.md#the-write-tools))
- An account's own day: `tz` on `/settings` decides what a calendar date means for
  every source at once; left blank, health-info's own zone for that account is the
  default, and `TZ` is the deployment's fallback
  ([settings](docs/usage.md#day))
- Two exposure sets, `health` and `health-coach`: a client's tool list is its set
  alone, which `uv run python -m health_mcp.tools --names --agent <set>` prints
  ([exposure sets](docs/api.md#exposure-sets))
- Django accounts, a login lockout and per-user bearer tokens on `/tokens`;
  `/mcp` takes the bearer header only ([accounts and tokens](docs/deployment.md#accounts-and-tokens))

## Quick start

Docker Engine with a current Compose release. The stack is the development one:
HTTP on `127.0.0.1:8040`, the working copy bound in, `data/` on the host.

```sh
mkdir -p data
cp .env.example .env         # TZ and the server's own settings; sources are entered on /sources
cp .env.example .env.dev     # add HEALTH_MCP_SECRET_KEY, HEALTH_MCP_ENCRYPTION_KEYS and MCP_BEARER_TOKEN
docker compose -f compose.development.yaml up --build
```

Both keys are required in either transport: one boot path migrates the database
before the transport is chosen, so even stdio refuses to start without them.
Stdio, for an MCP client on the same machine:

```sh
HEALTH_MCP_SECRET_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')" \
HEALTH_MCP_ENCRYPTION_KEYS="$(python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')" \
uv run python -m health_mcp.server
```

Then create the first account and configure sources on `/sources`:

```sh
docker compose -f compose.development.yaml exec app python manage.py createsuperuser
```

[Deployment](docs/deployment.md) covers the production container, the reverse
proxy, bearer tokens and upgrades.

## API

Every range tool reads: reads are `GET` by construction, and the build fails if
a source read becomes a write. The composites and the per-source tools report
what is missing, capped or switched off instead of answering with a quiet
subset, and `refresh_cache` — clearing one source's namespace — is the only
destructive tool. There are three write tools, none of which deletes.
`health_info_create(fields, collection)` writes one health-info row when the
settings document allows that collection; a `corrects_id` in the fields makes
health-info supersede the named row, which is the only way stored data is ever
replaced. `health_info_propose(collection, row_id, reason)` asks the owner to
retract a row instead: it queues one proposal on health-info's `/proposals`
page, and the retraction runs in his own session when he clicks. `set_domain_state(domain,
state)` records that a domain was never asked about or holds nothing — a standing answer,
not a row — and nothing else about the singletons is here: `PATCH /environment` (gym
access, equipment) is the owner's own page in health-info, no tool writes it, and a
`memory` row is not a stand-in for it. The generated tool list, not any table in
these pages, is authoritative — see [the API](docs/api.md).

## Documentation

**Using the server**

- [Usage](docs/usage.md): the tools, the settings page, priority and categories
- [API](docs/api.md): the tool surface, exposure sets and the write tools

**Deploying and running the server**

- [Deployment](docs/deployment.md): environment variables, proxy, accounts, tokens
- [Backup and recovery](docs/backup-and-recovery.md): what lives in the data directory

**Developing**

- [Development](docs/development.md): checks, tests, the development container

## Personal data

This repository contains no health data and must never receive any: tests run on
synthetic payloads, and every example in the documentation is synthetic. Keep
`.env`, caches, database files and real exports out of the repository.
[SECURITY.md](SECURITY.md) says what counts as personal data and how to report a
vulnerability privately.

## License

PolyForm Noncommercial 1.0.0: source-available, not OSI open source. Run, modify
and share it for any noncommercial purpose, including a home lab, a nonprofit or
research use. Commercial use needs a separate license. See [LICENSE](LICENSE)
and [NOTICE](NOTICE).

You keep your copyright and grant the project the rights to license your
contributions under other terms when you sign the [CLA](CLA.md).
[CONTRIBUTING.md](CONTRIBUTING.md) covers the rules and the release process.
