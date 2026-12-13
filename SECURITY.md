# Security

Health MCP is an aggregation layer over personal health data. It holds no database
of health data: it reads its configured sources with `GET`, shapes the results and
caches raw responses on local disk, and — when an account's settings document enables
writes — can create a single row in `health-info`, or queue one proposal for the owner to
retract a row himself. Its SQLite database holds accounts,
sessions, bearer-token digests, every account's encrypted source tokens and every
account's settings document, so one copy of it is several people's credentials — and the
key that opens those tokens is not in it.

Every account is its own tenant. HTTP mode runs one FastMCP server per active account,
over that account's settings, sources and cache, and a bearer token on `/mcp` reaches the
server of the account it names and no other; a missing, malformed or unknown token is a
`401`, never a `404`, so a response never says whether a token exists. Never expose the
service without the bearer-auth HTTP mode behind TLS.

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

## Source tokens at rest

- Each account's source token is stored in SQLite in that account's own row of
  `web.SourceConfig._encrypted_token`, encrypted with Fernet (AES-128-CBC + HMAC-SHA256)
  from `cryptography`. The settings document carries no token and no environment variable
  supplies one: a `settings.json` from an older version is imported once and deleted, a
  token in it is dropped rather than imported, and the token is entered on `/sources`, the
  only place one is kept. Both transports boot the same way and read the same rows, and
  one account's token is never handed to another account's server.
- The key comes from `HEALTH_MCP_ENCRYPTION_KEYS` — comma-separated, the first key
  encrypting and the rest only decrypting — or from `HEALTH_MCP_ENCRYPTION_KEYS_FILE`,
  read like the other secrets. A run refuses to start without a valid key, in either
  transport. It is deliberately not derived from `HEALTH_MCP_SECRET_KEY`, so a leaked
  session key decrypts nothing.
- `db.sqlite3` is the one sensitive file: accounts, password hashes, live sessions,
  bearer-token digests, every account's encrypted source tokens and every account's
  settings document. A stolen copy on its own shows all of that configuration — source
  URLs, what is enabled, the categories and priority orders — and every account's source
  tokens only as ciphertext, but it also carries sessions that stay live credentials until
  they expire or the session key rotates. Add the encryption key and it is all the tokens
  in plaintext, so keep the key out of the directory you back up: that database plus that
  key is every account's credentials.
- Losing every key corrupts nothing, but the stored tokens are then unrecoverable and
  have to be entered again on `/sources`. Rotate by prepending a new key, restarting,
  re-saving each token on `/sources` and then dropping the old key.
- A stored token this process's key ring cannot open is logged against its own source and
  that source runs without a token, instead of stopping the server; `/sources` reports it
  as `unreadable with this key` and is where it is entered again.

## What the server does and does not protect

- Sources read with `GET` only, except the three `post` call sites and the one `put`
  in `sources/records.py`, and `tests/test_sources_readonly.py` fails the build if that
  changes. The write paths are `health_info_create`, `health_info_propose` and
  `set_domain_state`: the first creates one row, the second queues one retraction proposal,
  the third records a domain's standing answer and writes no row, and none issues `PATCH`
  or `DELETE`. A proposal deletes nothing by itself — the owner's own click in
  `health-info` performs the retraction — so a leaked token cannot remove a row through
  this server, only ask.
  `PATCH /environment` is not exposed: gym access and equipment are authored on that
  service's own pages. `PUT /state/{domain}` is, through `set_domain_state`, and it writes
  no health row: it replaces the owner's standing answer for a domain that can be empty. The `health-info` token does carry write scope upstream — `DELETE` on each
  of the fifteen collections it can write, included — which is why it is the credential to
  protect.
- HTTP mode fails closed: with neither `MCP_BEARER_TOKENS` nor `MCP_BEARER_TOKEN` set it
  refuses to start, and so does it without `HEALTH_MCP_SECRET_KEY` or a valid
  `HEALTH_MCP_ENCRYPTION_KEYS`. Bearer tokens are stored as SHA-256 digests, compared in
  constant time and never logged.
- Anonymous: `GET /` (a redirect to `/settings` when signed in, the login page
  otherwise), `GET`/`HEAD /healthz`, `GET`/`HEAD /static/app.css`, the `/static/admin/…`
  asset files, `GET`+`POST /accounts/login/` and `POST /accounts/logout/`. `/sources`,
  `/settings` and `/tokens` are `@login_required`: the session cookie opens them and a
  bearer token does not. `/admin/` wants a staff session, and `/mcp` takes the bearer
  header only.
- The pages' cookie is not a token digest but a signed session: `HttpOnly`,
  `SameSite=Strict`, `Path=/`, no `Max-Age`, and `Secure` only when the request
  is HTTPS or `HEALTH_MCP_TRUSTED_PROXY` names the proxy that said so. Rotating
  `HEALTH_MCP_SECRET_KEY` revokes every browser. A `POST` must carry a same-origin
  `Origin` or `Sec-Fetch-Site: same-origin`, so the page that rewrites credentials
  cannot be driven from another site. The session key signs that cookie, so protect it
  like the source credentials; a bearer token reaches the same data through `/mcp`, never
  through a page.
- Tool arguments and results are never logged; only name, duration and status are.
- Returning data to a model moves it to that provider. Treat every consumer's logs,
  transcripts and memory as another copy of the same health data.
- Authored context lives in `health-info`, not here, and the cache is local. The token
  stored for that source on `/sources` is the credential to protect: it can write there,
  and a leaked one grants write access to the whole authored record, not only the reads
  made here. Cache files contain raw upstream responses: protect them like
  the data they came from, and clear them with `refresh_cache` or by deleting the
  directory.
- The image runs as `1000:100` and makes no egress beyond the configured source APIs;
  the FastMCP update check and banner are disabled. Pin base images by digest at
  deploy time. The data directory (`HEALTH_MCP_DATA_DIR`, `data/` by default) must be
  writable for the settings pages to save: it holds `db.sqlite3`, `registry.json` and the
  per-account cache. A backup of that one database is every account's credentials,
  sessions, settings and ciphertext; add the encryption key and it is every account's
  source tokens too, so keep the key in the environment or a `_FILE` outside that
  directory rather than beside the file it protects.

## Self-hosting

Keep the service on a private network behind a TLS reverse proxy, with one bearer token
per consumer so a token can be revoked alone. Set `HEALTH_MCP_SECRET_KEY` and
`HEALTH_MCP_ENCRYPTION_KEYS`, and name the proxy in `HEALTH_MCP_TRUSTED_PROXY` so the
settings cookie is `Secure`; `*` is refused.
Do not run multiple workers: the cache has no cross-process locking. Report problems
with `get_status`, which shows configured sources without printing credentials.
