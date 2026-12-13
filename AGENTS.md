# AGENTS.md

Instructions for automated agents working in this repository.

## Ground rules

- Follow `planning/plan.md` phase by phase. `planning/` is private: never commit
  it or copy infrastructure details, hostnames or personal data into tracked
  files.
- **No private host or personal identifier in a tracked file.** This repository is
  public. Tracked files may name only hosts on the allowlist in
  `scripts/pii_audit.sh` (`github.com`, `example.com`, `.test`, and the public
  project/docs domains); a new host needs a deliberate allowlist line with a
  reason, never a paste. The owner's namespace, deployment hostnames, locational
  or clinical specifics belong in `scripts/pii_terms.local`, which is gitignored
  and read by the audit only when present — so do not name them in the audit
  script, a test, a doc or a code constant either. `planning/` is the one place
  such a host may appear. Also: no region-specific defaults in code (`TZ`
  defaults to `UTC`; a deployment sets its own zone).
- All health data is personal. Never commit `.env`, data files, caches, tokens,
  real workout/medicine values or fixtures derived from them. Examples and tests
  must be synthetic.
- Reads are `GET` everywhere, and that is a property of this repository rather than of
  the upstream APIs: `sources/` reads with `GET` only, except the four write call sites
  in `sources/records.py` — the row and the proposal, which are `post`; the probe's dry run,
  which posts a row to health-info's `/validate` and writes nothing; and the domain state,
  the one `put`, which sets a document and writes no row — and
  `tests/test_sources_readonly.py` fails the build if that
  changes. Two write verbs, both named only in `sibling.py`: `post` and `put`. `post` is
  reached only from `health_info_create` and `health_info_propose`; the first
  creates a row in a collection the settings document enables, the second queues one
  proposal for the owner to retract. `put` is reached only from `set_domain_state`, and
  records that a domain was never asked about or holds nothing: a standing answer, not a
  row. Nothing updates a row and nothing deletes. One carve-out: a memory
  row carrying `corrects_id` makes health-info itself supersede the row it names, in that
  service's transaction from the same token — this code still posts one row and never
  patches one. `health-info` accepts writes from the same token we use, so do not add a
  second write path — a proposal is not one, since it writes a proposal row and no health
  data, and the domain state is not one, since it replaces a standing answer and no row —
  and do not add a source whose client can write. Authoring stays in
  that service's own UI. That is settled for `PATCH /environment` (gym access, equipment)
  rather than left open: it is authored on health-info's own pages, no tool here writes it,
  and no `memory` row stands in for one. A record collection is corrected by
  appending a row that carries `corrects_id`; a singleton cannot be corrected by
  appending at all, so the one singleton this server sets is the domain state, which no
  correction can express and no row records.
- Accounts, sessions, the login lockout and the user admin are Django's — `contrib.auth`,
  `django-axes` and `django.contrib.admin`, as in the three sibling services. Do not
  hand-roll a password hash, a session cookie, a lockout or a user page beside them.
- **Every configuration row belongs to an account.** A `SettingsRow` or a `SourceConfig`
  row names the account it belongs to, and no tool may resolve a source from an account
  other than the caller's: HTTP mode answers with the server of the account its bearer
  token names, stdio with the one account `HEALTH_MCP_USER` names. A source built for one
  account is never handed to another, and the cache stays under `CACHE_DIR/<account id>/`.
- Dates crossing the tool boundary are `YYYY-MM-DD` and are validated once in
  `health_mcp.utils`. Dates are installation-local calendar dates (`TZ`), never
  UTC-truncated.
- No comments in code unless they explain a non-obvious decision.

## Commands

Run from the repository root:

```bash
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
uv run pyright
bash scripts/check.sh        # lint + format + types + tests + PII audit
```

Local server:

```bash
export HEALTH_MCP_SECRET_KEY=...        # generate one, keep it
export HEALTH_MCP_ENCRYPTION_KEYS=...   # generate one, keep it
export HEALTH_MCP_USER=...              # only when the database holds several accounts
uv run python -m health_mcp.server
```

Accounts, for HTTP mode:

```bash
uv run python manage.py migrate          # the server also migrates at boot
uv run python manage.py createsuperuser  # the first account, and an administrator
```

One boot path (`prepare()`, `migrate`, `load_settings()`) means stdio needs both keys and
the migrated database exactly as these commands do: `web/settings.py` refuses to import
without them, so export both first.

## Layout

- `src/health_mcp/server.py` — FastMCP server factory, composite tools, lifespan
- `src/health_mcp/asgi.py` — the ASGI entrypoint: Django serves the pages, FastMCP
  serves `MCP_PATH`, and one `Gateway` sends each request to the server of the account
  its token names
- `src/health_mcp/web/` — the Django app: `settings.py`, `urls.py`, `views.py` (the
  settings, tokens and small anonymous pages), `models.py` (the `Token`, `SourceConfig`
  and `SettingsRow` tables, each keyed to its account, and the last-administrator
  guard), `pages.py`, `templates/`, `migrations/`
- `src/health_mcp/mcp_auth.py` — the `/mcp` verifier: FastMCP's `TokenVerifier` over
  the `Token` table and the `MCP_BEARER_TOKENS` digests, plus the account a stored token
  belongs to
- `src/health_mcp/runtime.py` — the running FastMCP instances, one per account, that the
  Django views reach
- `src/health_mcp/ui.py` — the one stylesheet served at `/static/app.css`
- `manage.py` — `createsuperuser`, `migrate` and the rest of Django's commands
- `src/health_mcp/log.py` — JSON log configuration
- `src/health_mcp/sources/` — one module per source; a source owns its client,
  cache namespace and tools (`openwearables`, `strong`, `records`, `omron`), all wired
  through the `MODULES` registry in `__init__.py` and the contract in `base.py`
- `src/health_mcp/client.py` — Open Wearables API client
- `src/health_mcp/strong_client.py` — `strong-data` API client
- `src/health_mcp/sibling.py` — shared client for the sibling apps (envelope,
  paging, GET, and the two write verbs `post` and `put`; no other verb)
- `src/health_mcp/store.py` — cache primitives: paths, one fixed five-minute freshness
  window, and the bounded sweep
- `src/health_mcp/analysis.py` — pure shaping/statistics, no I/O
- `src/health_mcp/utils.py` — date validation, filtering, caps
- `src/health_mcp/config.py` — the one settings loader: the settings document stored in
  the `SettingsRow`, its save, the env/`_FILE`/document precedence, and the one-time
  import of a legacy `settings.json`
- `src/health_mcp/priority.py` — the metric vocabulary, the per-day source resolver
  and the disabled-metric filter; pure
- `src/health_mcp/tools.py` — tool-name generator for docs and agent config
- `tools/` — container, image-audit and release checks used by CI and releases
- `tests/` — unit tests with synthetic payloads
- `planning/` — private notes (gitignored), the only place a deployment
  hostname may appear

## Repository policy

`main` only moves through a squash-merged pull request; the required checks are
`Checks (Linux)`, `Container (Linux)` and `Dependency review`. Never move or delete a
published `X.Y.Z` tag, never add a workflow secret, and never add a write verb outside
`sibling.py` and `sources/records.py`.

## Definition of done

`bash scripts/check.sh` passes, the PII audit reports no private host or
identifier, no secrets or personal data are present, the affected tool still returns
`{"error": ...}` instead of a traceback when a source is unavailable, and HTTP mode
still refuses to start without `HEALTH_MCP_SECRET_KEY`.
