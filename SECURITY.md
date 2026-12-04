# Security

Health MCP is an aggregation layer over personal health data. It holds no database
of its own: it reads its configured sources with `GET`, shapes the results and caches
raw responses on local disk, and can create a single row in `health-info` when the
settings file enables writes. Run it for a single trusted operator and never expose it
without the bearer-auth HTTP mode behind TLS.

## Reporting a vulnerability

Report vulnerabilities privately through GitHub advisory reporting:

<https://github.com/MartinWa/health-mcp/security/advisories/new>

Do not open a public issue for a security problem. Include the affected version,
the impact and a minimal reproduction with synthetic data. Reports are acknowledged
within 7 days; fixes are coordinated privately and the advisory is published after
disclosure.

## Personal data

The sources are personal health data and this repository is public, so it must contain
none of it:

- no real sleep, weight, activity, recovery, workout or lifting values
- no real wearables elements, medicine values, notes, dates or identifiers
- no goals, program intent, conditions, injuries, allergies, regimen, doses, symptoms or
  other authored context from `health-info` (person, labs, check-ins, notes)
- no real names, accounts, e-mail addresses, tokens or token hashes
- no real API endpoints, hostnames, volume paths, usernames or UIDs
- no cache directories, `health-info` exports or diagnostics from a live installation

Fixtures, screenshots, examples and documentation are wholly synthetic; redacting real
data is not sufficient. An optional test may read a live source when credentials are
present and is skipped otherwise; committed tests never do. CI fails if personal data
or a secret value is present (`bash scripts/pii_audit.sh`).

## What the server does and does not protect

- Sources read with `GET` only, except the one `post` in `sources/records.py`, and
  `tests/test_sources_readonly.py` fails the build if that changes. The one write path
  is `health_info_create`, create-only, and nothing issues `PUT` or `DELETE`. The
  `health-info` token does carry write scope upstream, which is why it is the
  credential to protect.
- HTTP mode fails closed: with neither `MCP_BEARER_TOKENS` nor `MCP_BEARER_TOKEN` set it
  refuses to start, and so does it without `HEALTH_MCP_SECRET_KEY`. Tokens are stored
  as SHA-256 digests, compared in constant time and never logged.
- Three routes are anonymous: `GET`/`HEAD /healthz`, `GET`+`POST /accounts/login/` and
  `POST /accounts/logout/`. `/settings` takes the session cookie or the bearer header;
  `/mcp` takes the header only.
- The `/settings` cookie is not a token digest but a signed session: `HttpOnly`,
  `SameSite=Strict`, `Path=/settings`, no `Max-Age`, and `Secure` only when the request
  is HTTPS or `HEALTH_MCP_TRUSTED_PROXY` names the proxy that said so. Rotating
  `HEALTH_MCP_SECRET_KEY` revokes every browser. A `POST` must carry a same-origin
  `Origin` or `Sec-Fetch-Site: same-origin`, so the page that rewrites credentials
  cannot be driven from another site. Anyone who can read the key or the bearer tokens
  can reach that page, so protect them like the source credentials.
- Tool arguments and results are never logged; only name, duration and status are.
- Returning data to a model moves it to that provider. Treat every consumer's logs,
  transcripts and memory as another copy of the same health data.
- Authored context lives in `health-info`, not here, and the cache is local. That
  service's token (`RECORDS_API_TOKEN`) is the credential to protect: it can write
  there, and a leaked one grants write access to the whole authored record, not only
  the reads made here. Cache files contain raw upstream responses: protect them like
  the data they came from, and clear them with `refresh_cache` or by deleting the
  directory.
- The image runs as `1000:100` and makes no egress beyond the configured source APIs;
  the FastMCP update check and banner are disabled. Pin base images by digest at
  deploy time. `data/` must be writable for the settings page to save: it holds the
  source tokens you entered there, so a volume backup is a credential backup. Prefer
  the environment or a `_FILE` for secrets, which win over the file.

## Self-hosting

Keep the service on a private network behind a TLS reverse proxy, with one bearer token
per consumer so a token can be revoked alone. Set `HEALTH_MCP_SECRET_KEY`, and name the
proxy in `HEALTH_MCP_TRUSTED_PROXY` so the settings cookie is `Secure`; `*` is refused.
Do not run multiple workers: the cache has no cross-process locking. Report problems
with `get_status`, which shows configured sources without printing credentials.
