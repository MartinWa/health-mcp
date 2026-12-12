# Deployment

One container, one SQLite database file, no external services: Health MCP is a single
process that serves the MCP endpoint and the settings pages, and everything it keeps
lives in one SQLite file in a host directory you mount. Run it over stdio for a local
MCP client, or as a container behind a TLS-terminating reverse proxy for a remote one.
The pages that configure sources and switches — `/sources` and `/settings` — exist only
in HTTP mode, so even a stdio-first installation points an HTTP run at the same database
once to enter its sources. See [Settings](usage.md#settings) for what the pages
write.

## Requirements

- Docker Engine with a current Docker Compose release (the compose file here is a
  development stack; a production deployment is a plain `docker run` or your own)
- a TLS-terminating reverse proxy (Caddy, nginx, Traefik, or a NAS proxy app) for HTTP
  mode; stdio needs none of this
- an `amd64` or `arm64` host
- a writable host directory for the database, on a local filesystem and not on NFS or
  SMB: SQLite locking is not safe on a network filesystem

## Image

The release workflow publishes multi-platform images (`linux/amd64` and `linux/arm64`)
to GHCR as `ghcr.io/<owner>/health-mcp:<version>` and `:latest`, attests provenance and
an SBOM, and verifies the package is anonymously pullable before it finishes. Pin a
version or, better, a digest for a deployment you do not want to change underneath you.
The reported version is the tag: `/healthz` and the image's
`org.opencontainers.image.version` label must agree, and the container check fails if
they do not. A build given no tag reports `0.0.0+unknown`, because nothing else names a
version: the package metadata is not consulted.

To build locally instead:

```sh
docker build -t health-mcp:dev .
```

The image is built from pinned `python:3.13-slim` and `uv:0.13.7` digests, applies the
Debian point-release fixes of the base image at build time, and defines two application
stages, `development` and `runtime`, over a `uv` and a `python-base` helper. The compose
file mounts the working copy into `development`; `runtime` installs the project
non-editable and drops `pip` and the ensurepip wheels, because the
server installs and runs through `uv` alone. It runs as `1000:100`, exposes port 8000,
disables FastMCP's update check and banner, and carries a `HEALTHCHECK` that calls
`GET /healthz` every 30 seconds. No secret is baked into the image.

## Configuration

Every setting is an environment variable, read in this order: the variable itself, then
the same name in the gitignored `.env` next to the working copy, then a `<NAME>_FILE`
companion whose file contents are the value. A blank value counts as unset.
[`.env.example`](../.env.example) is the copyable list.

Three of them are read from the process environment alone: no `.env` line and no
`_FILE` companion reaches `HEALTH_MCP_ALLOWED_HOSTS`,
`HEALTH_MCP_CSRF_TRUSTED_ORIGINS` or `HEALTH_MCP_SECURE_COOKIES`, and a blank
`HEALTH_MCP_ALLOWED_HOSTS` is an empty allow list, not `*`.

Two variables have no usable default, and both transports refuse to start without them —
including stdio, because the one boot path sets Django up and migrates the database
before it chooses a transport:

| Variable | Meaning |
| --- | --- |
| `HEALTH_MCP_SECRET_KEY` | Django session-signing key. Generate one per installation: `python -c "import secrets; print(secrets.token_urlsafe(48))"`. A value shorter than 32 characters or still one of the published placeholders is refused |
| `HEALTH_MCP_ENCRYPTION_KEYS` | Comma-separated Fernet keys that encrypt the source tokens stored in the database. Generate one with `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`. The first key encrypts, the rest only decrypt — see [rotating the encryption keys](#rotating-the-encryption-keys) |

Both have `_FILE` companions (`HEALTH_MCP_SECRET_KEY_FILE`,
`HEALTH_MCP_ENCRYPTION_KEYS_FILE`) for Docker or Podman secrets. The two are
deliberately independent: a leaked session key does not decrypt tokens.

Optional variables:

| Variable | Default | Meaning |
| --- | --- | --- |
| `MCP_TRANSPORT` | `stdio` | `stdio` or `http`. HTTP mode also requires an account or a bearer token, and refuses to start with neither |
| `MCP_HOST` | `0.0.0.0` | HTTP listen address |
| `MCP_PORT` | `8000` | HTTP listen port |
| `MCP_PATH` | `/mcp` | Path of the MCP endpoint. Must start with `/` and must not be or shadow `/healthz`, `/static`, `/accounts`, `/settings`, `/sources`, `/tokens` or `/admin` — a shadowed page is a page the owner cannot open, including the one that would fix it |
| `MCP_BEARER_TOKENS` | empty | `name:sha256(token)` or `name:sha256(token):username` entries, comma-separated, one per consumer. The username names the account whose sources the token reads; an entry without one binds to the only active account and refuses the start when there is more than one, because a guess would serve someone else's data. A name given twice, or one digest under two names, is refused. Hash a token with `printf %s "$TOKEN" \| sha256sum` |
| `MCP_BEARER_TOKEN` | empty | Single-consumer alias, hashed to the name `default`. HTTP mode fails closed when both token variables are empty |
| `HEALTH_MCP_USER` | the only active account | The account a stdio run serves: stdio has no request to read a token from, so it reads exactly one account's settings, sources and cache. One active account needs no value; with more than one the process refuses to start and names this variable rather than guessing. HTTP mode never reads it, because a request's bearer token already names its account |
| `HEALTH_MCP_DATA_DIR` | `data/` | Where the state lives: `db.sqlite3`, `registry.json` and the cache. Inside the container the default is `/app/data` |
| `HEALTH_MCP_DB` | `db.sqlite3` in the data directory | The database file itself; wins over the data directory |
| `HEALTH_MCP_TRUSTED_PROXY` | empty | Set to any non-empty value, other than `*`, to believe the `X-Forwarded-Proto` header. The value is not checked against the sender, so it is not an access control: keep the port reachable only through the proxy. `*` is treated as unset. See [Connecting a reverse proxy](#connecting-a-reverse-proxy) |
| `TZ` | `UTC` | IANA zone name: the deployment's day, and the fallback for every account. Every date crossing the tool boundary is a calendar date in the effective zone, which is the zone the account set on `/settings`, else the zone health-info keeps for that account, else `TZ` — a per-account day is the more specific statement, and a document that names one wins. Set `TZ` to the zone the sources record in |
| `LOG_LEVEL` | `INFO` | Log level. Logs go to stderr in stdio mode — stdout stays the JSON-RPC stream — and to stdout in HTTP mode |
| `CACHE_DIR` | `data/cache` | The response cache. Disposable; see [Backup and recovery](backup-and-recovery.md) |
| `HEALTH_MCP_ALLOWED_HOSTS` | `*` | Comma-separated hostnames for Django's Host check. This is not authorization — the bearer token gates `/mcp` and the session gates the pages |
| `HEALTH_MCP_CSRF_TRUSTED_ORIGINS` | empty | Comma-separated `https://` origins. Needed whenever the app sees `http` while the browser is on `https` and `X-Forwarded-Proto` is not believed: a proxy on the host, or one that rewrites the `Host` header. Without it an HTTPS `POST` — the login form first — is a `403` |
| `HEALTH_MCP_SECURE_COOKIES` | empty | Set to `1` to mark the session and CSRF cookies `Secure` without a trusted proxy. Behind a proxy that is named in `HEALTH_MCP_TRUSTED_PROXY` they are `Secure` anyway |
| `DEFAULT_MAX_POINTS`, `DEFAULT_PAGE_LIMIT`, `SIBLING_DEADLINE` | `200`, `50`, `25` | Tool output caps and the per-read deadline in seconds; the defaults are right for almost every installation |

**No environment variable configures a source.** A source's url, its user or owner id,
its `enabled` tick and its token are entered once on `/sources`, by the account they
belong to; the token is stored encrypted in the database, the rest in that account's
settings document. The old variable names (`OW_*`, `STRONG_*`, `RECORDS_*`, `OMRON_*`,
`CACHE_TTL_HOURS`) are read by nothing. An `.env` copied from one of the sibling services
sets their variable names instead — set both keys and the trusted proxy explicitly after
a transplant.

### Rotating the encryption keys

`HEALTH_MCP_ENCRYPTION_KEYS` is a key ring: the first key encrypts new values, every key
in the list decrypts. To rotate, prepend the new key, restart, re-save each source's
token on `/sources` so it moves under the new key, then remove the old key from the list
and restart again. Lose every key and the stored tokens cannot be recovered: they have
to be entered again on `/sources`.

## First start

The data directory is a bind mount, so the host owns it. Create it and give it to the
UID and GID the container runs as:

```sh
mkdir -p data
sudo chown -R 1000:100 data
docker run -d --name health-mcp \
  -p 127.0.0.1:8000:8000 \
  -v "$PWD/data:/app/data" \
  -e HEALTH_MCP_SECRET_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')" \
  -e HEALTH_MCP_ENCRYPTION_KEYS="$(python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')" \
  -e MCP_TRANSPORT=http \
  -e HEALTH_MCP_TRUSTED_PROXY=... \
  health-mcp:dev
docker logs -f health-mcp
```

The boot path is always the same: Django is set up, migrations run, and only then is the
transport started — so a new version migrates its own schema on the way up. An account's
settings are read when its server is built: at startup for each active account, or on the
first authenticated request for one created later. Create the first account next. The
image ships no `manage.py`, so the command runs through `python -m django` with the
settings module named explicitly; both keys come from the container's environment:

```sh
docker exec -it -e DJANGO_SETTINGS_MODULE=health_mcp.web.settings health-mcp \
  python -m django createsuperuser
```

HTTP mode refuses to start while there is neither an active account nor a configured
bearer token, so the misconfiguration is loud at boot rather than a 401 at the first
call.

## Accounts and tokens

The pages are behind a username and a password, and `/mcp` is behind a bearer token; the
two are separate on purpose, so revoking one leaves the other alone. Accounts,
sessions, the login lockout and the user admin are Django's (`contrib.auth` and
`django-axes`), not a second implementation.

- **Accounts.** There is no open registration: `createsuperuser` makes the first one,
  and `/admin/` opens for it — accounts and the login-lockout records, nothing else.
  That account's own settings document and tokens are on `/settings` and `/tokens`. The
  last active administrator cannot be disabled, demoted or deleted.
- **Lockout.** Five failed passwords lock that username or address for fifteen minutes;
  the counter is in the database, so a restart does not clear it.
- **Tokens.** `/tokens` is every signed-in person's own page: name a token, give it an
  expiry in days or none, and copy the secret it shows once. Only a sha256 digest and an
  8-character prefix are stored, so a lost secret is reissued rather than recovered, and
  a revoke takes effect on the next request.

A bearer token opens `/mcp` and nothing else; the pages take the session cookie only.

### One account, one server

An account is a whole configuration: its own settings document, its own source rows with
its own encrypted tokens, its own built sources and its own cache directory. Nothing is
shared, so two accounts may name the same source with different tokens and neither reads
the other's data.

HTTP mode builds one FastMCP server per active account at startup, each over that
account's settings and sources, and a request to `/mcp` goes to the server of the account
its bearer token names. An account created while the server runs gets its server on its
first authenticated request, and that server lives until the process shuts down.

A missing, malformed or unknown token is answered `401` by a default server, never `404`,
so a response never says whether a token exists. A digest in `MCP_BEARER_TOKENS` comes
from the environment rather than from `/tokens`, so its entry has to say which account it
reads, and an entry that cannot be bound refuses the start rather than guessing
([Configuration](#configuration)).

stdio has no request to read a token from, so it serves exactly one account, named by
`HEALTH_MCP_USER`.

## Connecting a reverse proxy

Two patterns cover the usual setups. Terminate TLS at the proxy and keep the container
unreachable from outside except through it.

### A proxy container on a shared Docker network

Create a network, run the server container on it (`--network health-mcp` on the
`docker run` above), attach your proxy container to the same network, and forward to
`health-mcp:8000` (or whatever you named the container):

```sh
docker network create health-mcp
docker network connect health-mcp caddy
```

Set `HEALTH_MCP_TRUSTED_PROXY` to any non-empty value, other than `*`, so the proxy's
`X-Forwarded-Proto` is believed. The value is not compared with the sender.

### A proxy on the host

Publish the port on loopback only, so it is never reachable from outside the host:

```sh
docker run -d --name health-mcp -p 127.0.0.1:8000:8000 ...
```

Point the proxy at `http://127.0.0.1:8000`. A host proxy reaches the published port as
the Docker bridge gateway rather than its own address, so leave `HEALTH_MCP_TRUSTED_PROXY`
empty, set `HEALTH_MCP_SECURE_COOKIES=1` so the cookies are still `Secure`, set
`HEALTH_MCP_CSRF_TRUSTED_ORIGINS=https://<the host>` so an HTTPS login passes the origin
check, and keep the port on loopback.

### Proxy headers and TLS

Only `X-Forwarded-Proto` is read, and only when `HEALTH_MCP_TRUSTED_PROXY` is non-empty.
Django then believes the header from whichever client sent it — the value is never
compared with the sender — so this is not an access control, and the port has to be
reachable only through the proxy. Setting it also marks the session and CSRF cookies
`Secure` on every response, and lets an HTTPS `POST` pass the CSRF origin check. Without
it the forwarded scheme is ignored, an HTTPS login fails the origin check, and the cookie
is not `Secure` — which is why the variable exists; when the scheme cannot be believed,
list the origin in `HEALTH_MCP_CSRF_TRUSTED_ORIGINS` instead.
`HEALTH_MCP_TRUSTED_PROXY=*` is accepted but treated as unset. Writes are
additionally checked against `Origin`, and a cross-origin `POST` is `403`.

TLS terminates at the proxy; the container serves plain HTTP on its private port and
holds no certificate. Caddy forwards the scheme on its own:

```caddyfile
health.example.com {
    reverse_proxy health-mcp:8000
}
```

nginx needs the header set explicitly:

```nginx
location / {
    proxy_pass http://health-mcp:8000;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto https;
}
```

Do not enable caching for this upstream: every page and answer is sent with
`Cache-Control: no-store` and a strict `Content-Security-Policy`, and the proxy should
pass both through untouched rather than add caching of its own.

Point the MCP client at `MCP_PATH` with a token from `/tokens`:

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

## Ownership and hardening

The container runs as `1000:100` and can never `chown` anything, inside or outside: the
data directory must belong to that pair on the host before the first start. The root
filesystem can be read-only — the container check runs it that way with tmpfs over
`/app/data` and the cache — because the process writes only in three places:

- `db.sqlite3` in the data directory — the database, created with `0700` on its
  directory and a `077` umask on the process, so nothing it writes is readable by
  another account
- `registry.json` beside it — a one-line marker recording the last registry version
- the cache directory (`CACHE_DIR`) — cached upstream responses, JSON or Parquet, under
  `CACHE_DIR/<account id>/<source>/`: each account caches into its own directory, and each
  source owns one namespace inside it. Every file there is re-fetched on demand, so the
  cache is regenerable and not part of a meaningful backup

Nothing authored lives here and nothing is fetched from a CDN; the only egress is to the
upstream APIs you configure. Run exactly one process against a data directory: the cache
has no cross-process locking, so multiple workers against one cache directory is not a
supported configuration. The development compose file adds `cap_drop: ALL`,
`no-new-privileges` and `init: true`; a production deployment should do the same.

Keep `.env` and `.env.dev` private: both are gitignored and must never be committed.

## Upgrading

Take a backup first — see [Backup and recovery](backup-and-recovery.md) — then replace
the container with the new tag. Migrations run at boot, so no migration step exists
outside the container. To roll back, run the previous tag and restore the database
backup together, because a newer schema may already have been applied. A source or
collection name the new build does not know is refused by name at validation, not
silently dropped; an older `data/settings.json` from a pre-database version is imported
once and deleted, and a `cache_ttl_hours` key still stored in the document is dropped on
read with one log line.

Migrations `0007` and `0008` re-create the settings and source-configuration tables so
every row belongs to an account instead of the installation. An upgrade from an earlier
build therefore starts with default page settings and no stored source tokens: each
account re-ticks its switches on `/settings` and enters its tokens again on `/sources`.
This repository has no deployed installation yet, so this is a one-time note rather than
a step in a live upgrade.

## Verifying an installation

`/healthz` is anonymous and answers without touching any upstream:

```sh
curl -fsS https://health.example.com/healthz
# {"status": "ok", "version": "...", "today": "2026-01-05"}
```

Then call `get_status` through the MCP endpoint: it names the live sources, the reason
each skipped one is missing (`skipped`), the disabled categories and context blocks
(`disabled_categories`, `disabled_blocks`), the cache age, and the context gaps
health-info itself reports. `get_data_quality` answers the cache question without
calling upstream, so it works with every source down. If a source shows `skipped` with
a token reason, re-enter the token on `/sources` — see
[Rotating the encryption keys](#rotating-the-encryption-keys).
