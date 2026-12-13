# Development

Local setup, the checks a change has to pass, and how the pieces fit. The project is a
FastMCP server factory (`server.py`) over a Django app (`web/`) that owns accounts,
tokens and the settings pages, four source modules under `sources/`, and a test suite
that builds every payload synthetically. Python is `>= 3.11` (`requires-python` in
[pyproject.toml](../pyproject.toml); the runtime image is 3.13).

## Setup

```sh
uv sync
export HEALTH_MCP_SECRET_KEY="$(uv run python -c 'import secrets; print(secrets.token_urlsafe(48))')"
export HEALTH_MCP_ENCRYPTION_KEYS="$(uv run python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')"
uv run python -m health_mcp.server        # stdio
MCP_TRANSPORT=http uv run python -m health_mcp.server   # HTTP on 0.0.0.0:8000; set MCP_HOST=127.0.0.1 for loopback
```

Both keys are needed in either transport, and for every `manage.py` command that touches
the database: there is one boot path — `prepare()`, `migrate`, `load_settings()` — and
`web/settings.py` refuses to import without them, before any command runs. stdio has no
page, so a source is entered in one HTTP-mode run against the same database; both
transports then read the same rows. Keep the keys out of `.env`: the suite's
"refuses to start without one" test fails on the host if one is there.

For accounts, in HTTP mode:

```sh
uv run python manage.py migrate          # the server also migrates at boot
uv run python manage.py createsuperuser  # the first account, and an administrator
```

The test suite needs none of this: `src/health_mcp/web/test_settings.py` supplies its
own fixed keys, an in-memory database and a switched-off lockout, and `tests/conftest.py`
keeps the data directory and the legacy settings path inside each test's temp directory.
`uv run pytest -q` never touches a real database.

## Commands

Run from the repository root. `bash scripts/check.sh` and `make check` are the same
five steps; the script works without `make`.

| Command | What it checks |
| --- | --- |
| `make lint` / `uv run ruff check .` | Lint, rule set in `pyproject.toml` |
| `make format` / `uv run ruff format .` | Reformat, 100 columns |
| `make format-check` / `uv run ruff format --check .` | Formatting only |
| `make type` / `uv run pyright` | Type check, `standard` mode over `src/` |
| `make test` / `uv run pytest -q` | The whole suite |
| `make audit` / `bash scripts/pii_audit.sh` | The PII / secret audit |
| `bash scripts/check.sh` | All five, in order |

### The PII audit

The repository is public, so `scripts/pii_audit.sh` scans every file in the tree with
ripgrep and fails on any hit it cannot justify. It looks for two classes: personal data
(absolute user paths, NAS volume paths, private
IP ranges, `.local`/`.lan`/`.internal` hostnames, private key blocks, e-mail addresses)
and secret values (assignments to names containing `api_key`, `token`, `secret` or
`password`, and bare bearer tokens). Every URL in the tree is checked against an
allowlist of public hosts, so a private deployment hostname cannot be added by habit; a
new host needs a deliberate line in `scripts/pii_allowlist.txt`, formatted
`<regex>|<reason>`. Host-specific terms — the owner's namespace, hostnames, personal
names — are read from `scripts/pii_terms.local`, which is gitignored, so the public
script never names them and CI runs the generic checks alone. The audit also fails when
one of its excluded paths (`.env`, `data/`, `planning/`) has been force-added to git,
because those are exactly the files the scan must stay quiet about.

## Layout

| Path | Contents |
| --- | --- |
| `src/health_mcp/server.py` | FastMCP server factory, composite tools, tool selection, the source reload behind a `/sources` save |
| `src/health_mcp/asgi.py` | The ASGI entrypoint: Django serves the pages, FastMCP serves `MCP_PATH`, and one `Gateway` dispatches a token to the server of the account it names |
| `src/health_mcp/web/` | The Django app: `settings.py`, `urls.py`, `views.py`, `models.py` (the `Token`, `SourceConfig` and `SettingsRow` tables and the last-administrator guard), `pages.py`, `templates/`, `migrations/` |
| `src/health_mcp/mcp_auth.py` | The `/mcp` verifier: FastMCP's `TokenVerifier` over the `Token` table and the `MCP_BEARER_TOKENS` digests |
| `src/health_mcp/runtime.py` | The running FastMCP instances, one per account and registered when built, that the Django views reach |
| `src/health_mcp/sources/` | One module per source, wired through the `MODULES` registry in `__init__.py` and the contract in `base.py` |
| `src/health_mcp/client.py` | Open Wearables API client |
| `src/health_mcp/strong_client.py` | `strong-data` API client |
| `src/health_mcp/sibling.py` | Shared client for the sibling apps: envelope, paging, GET, and the two write verbs `post` and `put` — no other verb |
| `src/health_mcp/store.py` | Cache primitives: paths, one fixed five-minute freshness window, the bounded sweep |
| `src/health_mcp/analysis.py` | Pure shaping and statistics, no I/O |
| `src/health_mcp/utils.py` | Date validation, filtering, caps |
| `src/health_mcp/config.py` | The one settings loader: each account's settings document in its `SettingsRow`, its save, the env/`_FILE`/document precedence, the legacy import |
| `src/health_mcp/priority.py` | The metric vocabulary, the per-day source resolver, the disabled-category filter; pure |
| `src/health_mcp/tools.py` | Tool-name generator for docs and agent config |
| `src/health_mcp/ui.py`, `log.py` | The stylesheet served at `/static/app.css`; JSON log configuration |
| `manage.py` | Django's commands: `migrate`, `createsuperuser`, the rest |
| `tools/` | Container, image-audit and release checks used by CI and releases |
| `scripts/` | `check.sh` and the PII audit |
| `tests/` | Unit tests with synthetic payloads |
| `docs/` | This documentation |

## Tests

The suite runs under pytest-django with
`DJANGO_SETTINGS_MODULE = health_mcp.web.test_settings`: an in-memory SQLite database,
fixed keys, the axes lockout off. Every payload is synthetic — a fixture derived from a
real export, a real token or a real database file must never be committed, and the PII
audit is the backstop. `tests/conftest.py` points `HEALTH_MCP_DATA_DIR` and
`HEALTH_MCP_SETTINGS` at each test's temp directory, so a test cannot read or delete the
repository's own data.

The `live` marker (`tests/test_live.py`) runs contract checks against a live
strong-data API and is skipped unless `HEALTH_MCP_LIVE=1` is set along with credentials;
CI never runs it.

`tests/test_sources_readonly.py` is the guard worth knowing before you touch a client:
it scans every module under `src/health_mcp/` for write verbs and fails the build if a
read becomes a write. Only `sibling.py` and `sources/records.py` may name `post` or
`put`, and nothing anywhere may name `PATCH`, `DELETE`, `urlopen` or a raw socket; `put`
belongs to the client and its one call site. The three tools that reach them are
`health_info_create`, `health_info_propose` and `set_domain_state`; the build fails if
either verb appears anywhere else.

Two accounts are an ordinary fixture, so a test says which account it acts as. `owner()`
in `tests/helpers.py` returns that account, creating it on first use, and
`write_settings` stores the document on its row: a test that needs settings or tokens
asks `owner("<name>")` for the account they belong to rather than writing for "the
installation". `tests/test_isolation.py` and `tests/test_loader_isolation.py` check the
storage half — one account's document and tokens never reach another's.

Per-account servers are driven end to end through `Gateway` with `httpx.ASGITransport`:
`tests/test_identity.py` builds the real app, runs every server's lifespan, and asks two
accounts' tokens the same question over `/mcp`, so a source, a switch or a cache file that
belongs to one account must be invisible to the other.

## Sources architecture

One module per upstream under `src/health_mcp/sources/` — `openwearables`, `strong`,
`records` (health-info), `omron`. A module owns its client, its cache namespace and its
tools, and implements the contract in `base.py`: a `NAME` (also the cache namespace), a
`SERIES` set of the metric codes it can answer as a per-day series, and `tools()`,
`refresh()`, `status()` and `close()`.

`sources/__init__.py` holds the `MODULES` registry: one `SourceSpec` per module naming
its exposure sets, how to tell it is configured, how to build it and why it was skipped.
The server asks the registry which sources to build, and `get_status.skipped` reports
the rest with the spec's own reason. A new source is a module plus three registrations:
its `SourceSpec` in `MODULES`, its fields and `SOURCE_FIELDS` line in `config.py`, and —
when it overlaps a metric another source answers — an order in `priority.ORDER`.

Reads are GET everywhere, and that is a property of this repository rather than of the
upstream APIs: `sibling.py` exposes `get`, `post` and `put` and nothing else, and
`tests/test_sources_readonly.py` fails if that changes. The write call sites are all
in `sources/records.py`: `create_record`, reached only from `health_info_create`, posts
one row into a collection the settings document enables; `create_proposal`, reached
only from `health_info_propose`, posts one ask for the owner to retract a row he already
has; and `set_domain_state`, reached only from the tool of that name, puts one domain's
standing answer and stores no row. None deletes anything: a retraction is health-info's
own, run from the owner's click on its `/proposals` page. A `measurements` row is
validated locally against health-info's own metric registry before anything is sent, and
the upstream 422 names the field. A memory row carrying `corrects_id` makes health-info
itself supersede the row it names; this code still posts one row and never patches one.
Nothing updates a row and nothing deletes.

## Settings precedence

A plain setting takes the first of its environment variable, the same name in the
gitignored `.env`, then a `<NAME>_FILE` companion; a blank value counts as unset. The
switches — categories, priority, writes and context — come from one account's settings
document, stored in that account's `SettingsRow`, which no environment variable reaches.
Source fields are the one exception: the environment does not reach them at all, so a
source's url and ids come from the document, its token from that account's encrypted
`SourceConfig` row, and `/sources` is the only place either is entered.

The document is validated by the pydantic `SettingsDocument` in `config.py` and written
only by `/sources` and `/settings`, always for the signed-in account. A
`settings.json` left by an older version (`data/settings.json`, or the path in
`HEALTH_MCP_SETTINGS`) is imported into an account's row on the first read while that
account has no row, then deleted; a malformed file, or one that does not read back equal,
is left in place with an error, and a token in it is dropped — tokens are not imported
and are entered again on `/sources`. A retired `cache_ttl_hours` key in a stored document
is dropped on read with one warning.

## Definition of done

From [AGENTS.md](../AGENTS.md): `bash scripts/check.sh` passes; the PII audit reports no
private host, identifier, secret or personal data; the affected tool still returns
`{"error": ...}` instead of a traceback when a source is unavailable; and HTTP mode
still refuses to start without `HEALTH_MCP_SECRET_KEY`. Beyond the checks,
`README.md` and `docs/` are expected to describe the behaviour that is actually there.
[CONTRIBUTING.md](../CONTRIBUTING.md) covers the paperwork, including the contributor
agreement.

## Development container

`compose.development.yaml` runs the server from the working copy in HTTP mode, with the
dev dependencies and the `check.sh` tooling baked into the `development` image stage:

```sh
docker compose -f compose.development.yaml up --build      # then http://127.0.0.1:8040/settings
docker compose -f compose.development.yaml exec app bash   # then the commands above
```

It publishes `127.0.0.1:${HEALTH_MCP_DEV_PORT:-8040}:8000` only and bind-mounts the
working copy at `/app`, so an edit needs a restart, not a rebuild. The container reads
the gitignored `.env` from the working copy for the server's own settings and `TZ`;
three values go in `.env.dev` instead, which compose passes as the environment —
`HEALTH_MCP_SECRET_KEY`, `HEALTH_MCP_ENCRYPTION_KEYS` and `MCP_BEARER_TOKEN`, without
the first two of which HTTP mode refuses to start. The virtualenv lives at `/opt/venv`,
outside the bind mount, so the mounted `src/` is the editable install and `data/` stays
on the host. Rebuild after a dependency change so the baked venv is refreshed.

## Documentation images

`docs/images/` holds the pictures `README.md` and `docs/usage.md` show, and `tools/` holds
the two generators. Every picture comes from synthetic data or from the app's own styling,
never from a real account: no health value, no real hostname and no credential is ever
captured.

```sh
uv run python tools/wordmark.py                     # the README wordmark pair
export HEALTH_MCP_SECRET_KEY="$(uv run python -c 'import secrets; print(secrets.token_urlsafe(48))')"
export HEALTH_MCP_ENCRYPTION_KEYS="$(uv run python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')"
uv run python tools/seed_demo.py --data-dir data/demo
```

Both keys are refused when absent, short or a placeholder, so generate them as in
[setup](#setup); the demo account encrypts its source tokens with the second one.

`tools/wordmark.py` draws the header brand as `ui.py` styles it — the word in `--text`
with `mcp` in `--brand`, on a transparent background, cropped to the glyphs — with 96
pixels of type in a file the README shows at `260` pixels wide, so the `<picture>` element
can swap the two files with `prefers-color-scheme`. The face is Segoe UI Bold where it
exists, the bold DejaVu face otherwise, which moves the metrics by a hair.

`tools/seed_demo.py` writes a disposable account into a directory that must be thrown away
afterwards: three sources on `example.com` and one left unconfigured, so the cards show the
badge states, plus a settings document and two tokens. The account is a superuser so
`/admin/` opens for it, and its password is generated and printed unless `--password`
names one.

Serve that data, then capture with Playwright, one screenshot per page, at 1280 CSS pixels
wide with the device pixel ratio at 2, halving the result back down so the text keeps its
antialiasing:

```sh
MCP_TRANSPORT=http MCP_HOST=127.0.0.1 MCP_PORT=8055 \
  HEALTH_MCP_DATA_DIR=data/demo uv run python -m health_mcp.server
```

| File | Page |
| --- | --- |
| `login.png` | `/accounts/login/`, signed out |
| `sources.png` | `/sources?edit=omron`, the card open |
| `settings.png` | `/settings`, the whole page |
| `tokens.png` | `/tokens` |

Keep every file under 300 KB; a palette of 256 colours is invisible on these flat pages
and is what keeps the tall one there. `tests/test_repo_hygiene.py` fails a heavier file, a
picture the documentation names but the directory does not hold, and a picture that
nothing names.

## Releasing

Releasing is tag-driven and documented in [CONTRIBUTING.md](../CONTRIBUTING.md#releases):
a bare `X.Y.Z` tag on a tested `main` commit starts
[`.github/workflows/release.yml`](../.github/workflows/release.yml), which builds both
platforms, verifies them, publishes to GHCR and creates the GitHub Release. The tag is
the only version the service reports: an image carries it in the `HEALTH_MCP_VERSION`
build arg, because `.git` is not in the build context, and a checkout asks
`git describe --tags --dirty`, which names how far past the tag it sits and marks a
modified tree. A tree with neither reports `0.0.0+unknown`, and `pyproject.toml`'s
`project.version` is metadata only, never read at runtime.
