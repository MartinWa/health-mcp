<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/wordmark-on-dark.png">
    <img src="docs/images/wordmark-on-light.png" alt="health-mcp" width="260">
  </picture>
</p>

<p align="center">
  <a href="https://github.com/MartinWa/health-mcp/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/MartinWa/health-mcp/actions/workflows/ci.yml/badge.svg?branch=main"></a>
  <a href="https://github.com/MartinWa/health-mcp/releases/latest"><img alt="Latest release" src="https://img.shields.io/github/v/release/MartinWa/health-mcp?label=release"></a>
  <a href="https://github.com/MartinWa/health-mcp/pkgs/container/health-mcp"><img alt="Container image on GHCR" src="https://img.shields.io/badge/ghcr.io-health--mcp%3Alatest-2496ED?logo=docker&amp;logoColor=white"></a>
  <a href="LICENSE"><img alt="License: PolyForm Noncommercial 1.0.0" src="https://img.shields.io/badge/license-PolyForm%20Noncommercial%201.0.0-blue"></a>
</p>

Ask your own health data a question. Health MCP is a
[Model Context Protocol](https://modelcontextprotocol.io) server that puts the health
services you already self-host behind one set of tools, so an assistant you talk to
answers from your records, on your host: how the night after a hard session went, what
your blood pressure has done this month, which doses you still owe today.

It sits in front of four optional upstream APIs — [Open Wearables](https://github.com/the-momentum/open-wearables),
[strong-data](https://github.com/MartinWa/strong-data), [health-info](https://github.com/MartinWa/health-info)
and [omron-data](https://github.com/MartinWa/omron-data) — and answers over about forty tools, three of which write
and none of which deletes. It runs over stdio for an MCP client on the same machine, or
as a container behind a reverse proxy taking bearer tokens.

Nothing is authored here and nothing is rendered here: sources are entered on
[`/sources`](docs/usage.md#configuring-sources), the switches that shape every answer
live on [`/settings`](docs/usage.md#settings), and both belong to the signed-in account,
so a bearer token reaches one account's data and no other
([accounts](docs/deployment.md#accounts-and-tokens)). Everything else is reading and
arithmetic.

## What you can ask

"Was I recovered enough to train today" is `get_readiness`; "how does the last month of
lifting compare with the four before it" is `get_workload`; "what did I conclude about my
knee in March" is `get_memory`; "which doses do I still owe today" is `get_medicine_logs`.
The composites answer across sources in one call, and they name what is missing, capped or
switched off instead of returning a quiet subset —
[the composite tools](docs/usage.md#composite-tools).

- One container, one database file: accounts, sessions, bearer tokens and every
  account's settings and source tokens in one SQLite file, no sidecar, no telemetry
  ([backup and recovery](docs/backup-and-recovery.md))
- Sources are optional and entered per account in one place, `/sources`: url, ids, an
  `enabled` tick and a token stored encrypted at rest — no environment variable
  configures a source, and a `reachable` badge tells you whether it answers
  ([configuring sources](docs/usage.md#configuring-sources))
- One account is one tenant: its own settings document, its own tokens, its own built
  sources and its own cache, and an account's server never answers another's token
  ([accounts and tokens](docs/deployment.md#accounts-and-tokens))
- Per-day source priority for a metric several sources hold: the first source with a
  local day wins it and nothing is averaged, while a change of source is reported as a
  `seam` or a `switch` rather than hiding as a silent jump
  ([priority](docs/usage.md#priority-and-resolver))
- An account's own day: the zone on `/settings` decides what a calendar date means for
  every source at once ([the day](docs/usage.md#day))
- Two exposure sets, `health` and `health-coach`, so each client persona gets the tools
  it should have ([exposure sets](docs/api.md#exposure-sets))
- Three write tools, no delete: one health-info row, one proposal for the owner to
  retract, and a domain's standing state ([the write tools](docs/api.md#the-write-tools))

## What it looks like

The browser side is small on purpose: an account signs in, and the three pages behind it
configure the server. The MCP client is the reader, so nothing here renders health data —
[accounts](docs/usage.md#accounts).

![The sign-in page: one card with a username field, a password field and a sign-in button](docs/images/login.png)

`/sources` holds one card per upstream with its status badge, and a card opens into the
form that carries its url, its ids, its token and the `enabled` switch — no environment
variable configures a source ([configuring sources](docs/usage.md#configuring-sources)).

![The sources page: a card per source with a status badge, the omron-data card open as a form with Enabled, URL, Token and Save](docs/images/sources.png)

## Quick start

Docker Engine with a current Compose release, on `amd64` or `arm64`, behind a
TLS-terminating reverse proxy. The data directory is a bind mount the host owns, so give
it to the UID and GID the container runs as:

```sh
mkdir -p data && sudo chown -R 1000:100 data
docker run -d --name health-mcp \
  -p 127.0.0.1:8000:8000 \
  -v "$PWD/data:/app/data" \
  -e MCP_TRANSPORT=http \
  -e HEALTH_MCP_TRUSTED_PROXY=... \
  -e HEALTH_MCP_SECRET_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')" \
  -e HEALTH_MCP_ENCRYPTION_KEYS="$(python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')" \
  ghcr.io/<owner>/health-mcp:latest
docker exec -it -e DJANGO_SETTINGS_MODULE=health_mcp.web.settings health-mcp \
  python -m django createsuperuser
```

Both keys are required in either transport, stdio included, because one boot path
migrates the database before the transport is chosen. Then sign in at
`http://127.0.0.1:8000/`, enter your sources on `/sources`
([configuring sources](docs/usage.md#configuring-sources)), issue a token on `/tokens` and
point your MCP client at `/mcp` ([connecting a client](docs/usage.md#connecting-an-mcp-client)).
A reverse proxy, stdio and the remaining proxy variables are in
[deployment](docs/deployment.md) and [usage](docs/usage.md).

## API

The surface is a tool catalogue, not one endpoint per resource, and the registered list is
authoritative: `uv run python -m health_mcp.tools --names --all-sources` prints it. Reads
are `GET` by construction and the build fails if a source read becomes a write.
`health_info_create` posts one row into a collection the account's settings document
allows, and a `corrects_id` in it is the only way stored data is ever replaced — the
correcting row is appended and health-info supersedes the old one.
`health_info_propose` queues one proposal for the owner to retract instead, so the
destructive click stays his; `set_domain_state` records that a domain was never asked
about or holds nothing, a standing answer rather than a row. `refresh_cache` is the only
destructive tool. [docs/api.md](docs/api.md) has the catalogue, the exposure sets, the
answer conventions and the write contract.

## Documentation

**Using the server**

- [Usage](docs/usage.md) — accounts, sources, settings, tokens, connecting a client, and
  the tools: the composites, the authored context, the write tools
- [API](docs/api.md) — the tool catalogue, the conventions every answer follows, the
  profile contract, the write tools, the cache

**Deploying and running the server**

- [Deployment](docs/deployment.md) — every variable, the image, the reverse proxy,
  accounts and tokens, upgrades
- [Backup and recovery](docs/backup-and-recovery.md) — what lives in the data directory,
  and how to take and restore a copy

**Developing**

- [Development](docs/development.md) — setup, the checks, the layout, the source
  architecture, the development container
- [Contributing](CONTRIBUTING.md) and the [security policy](SECURITY.md)

## Personal data

This repository holds no health data and must never receive any: tests run on synthetic
payloads and every example in the documentation is synthetic. Never commit an export, a
database or backup file, a token, a `.env` file or a real hostname. [SECURITY.md](SECURITY.md#personal-data)
says what counts as personal data and how to report a vulnerability privately.

## License

PolyForm Noncommercial 1.0.0: source-available, not OSI open source. Run, modify and
share it for any noncommercial purpose, including a home lab, a nonprofit or research
use. Commercial use needs a separate license. See [LICENSE](LICENSE) and [NOTICE](NOTICE).

You keep your copyright and grant the project the rights to license your contributions
under other terms when you sign the [CLA](CLA.md).
