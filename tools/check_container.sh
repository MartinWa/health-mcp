#!/usr/bin/env bash
# Start an image with synthetic configuration and check its HTTP contract: anonymous
# /healthz, bearer auth on /mcp, and a read-only non-root runtime. HTTP mode refuses to
# start without a session key and an encryption key, so both are fixed below; the Fernet
# key is what opens the source token the /sources step stores. That step is the only way
# in: no environment variable configures a source, so the check writes one through the
# page and reads it back rather than expecting a source to appear by itself. The root
# filesystem is read-only, so the default data directory (data/, i.e. /app/data) and the
# cache are tmpfs mounts; mode=1777 because the mount replaces the image's 1000-owned
# directory.
set -euo pipefail

image=${1:?usage: check_container.sh IMAGE}
name=health-mcp-check-$$
container=
cleanup() {
  if [ -n "$container" ]; then
    docker rm --force "$container" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

# The release build stamps org.opencontainers.image.version; a local dev build has
# no label, so the assertion below only runs when one is present. The label is the
# tag and so is HEALTH_MCP_VERSION, which /healthz reports: a Dockerfile that stops
# plumbing the build arg says 0.0.0+unknown where it used to say the tag, and is
# invisible without this comparison.
image_version=$(docker image inspect "$image" \
  --format '{{ index .Config.Labels "org.opencontainers.image.version" }}' 2>/dev/null || true)

container=$(
  docker run --detach --name "$name" --network none --read-only \
    --cap-drop ALL --security-opt no-new-privileges:true \
    --tmpfs /tmp:rw,noexec,nosuid \
    --tmpfs /app/data:rw,noexec,nosuid,mode=1777 \
    --env CACHE_DIR=/tmp/cache \
    --env HEALTH_MCP_SECRET_KEY=synthetic-ci-settings-key-0123456789abcdef \
    --env HEALTH_MCP_ENCRYPTION_KEYS=c3ludGhldGljLWNpLWVuY3J5cHRpb24ta2V5LTMyYiE= \
    --env MCP_TRANSPORT=http \
    --env MCP_BEARER_TOKEN=synthetic-ci-token-never-used-for-runtime \
    "$image"
)

if ! docker exec "$container" python -c "import os,sys; sys.exit(0 if os.geteuid() else 1)"; then
  echo "The image runs as root." >&2
  exit 1
fi

attempts=60
until docker exec "$container" python -c "
import urllib.request
urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2).read()
" >/dev/null 2>&1; do
  attempts=$((attempts - 1))
  if [ "$attempts" -le 0 ]; then
    echo "Container did not become healthy; logs follow." >&2
    docker logs "$container" >&2 || true
    exit 1
  fi
  sleep 1
done

# The pages are Django's, so a session needs an account; the runtime image keeps no
# manage.py, so `python -m django` creates the CI account here.
docker exec   --env DJANGO_SETTINGS_MODULE=health_mcp.web.settings   --env "DJANGO_SUPERUSER_PASSWORD=synthetic-ci-passphrase"   "$container" python -m django createsuperuser --noinput --username ci --email ci@example.com

docker exec --interactive --env "EXPECTED_VERSION=$image_version" "$container" python - <<'PY'
import http.cookiejar
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

token = "synthetic-ci-token-never-used-for-runtime"
user = "ci"
password = "synthetic-ci-passphrase"

expected_version = os.environ.get("EXPECTED_VERSION", "")
with urllib.request.urlopen("http://127.0.0.1:8000/healthz", timeout=5) as response:
    reported = json.load(response)
if expected_version and reported.get("version") != expected_version:
    print(
        f"FAIL: /healthz reports {reported.get('version')!r} but the image label is "
        f"{expected_version!r}; the reported version and the tag disagree",
        file=sys.stderr,
    )
    sys.exit(1)


def status(path, *, token=None, method="GET"):
    request = urllib.request.Request(f"http://127.0.0.1:8000{path}", method=method)
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code


# `/mcp` is a POST endpoint: a GET is refused by the transport before the bearer check
# runs, so the boundary is only proved with the verb a client actually sends.
INITIALIZE = json.dumps(
    {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "container-check", "version": "1"},
        },
    }
).encode()


def mcp_status(*, token=None):
    request = urllib.request.Request(
        "http://127.0.0.1:8000/mcp",
        data=INITIALIZE,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
        method="POST",
    )
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code


expected = {
    "anonymous /healthz": (status("/healthz"), {200}),
    "POST /mcp without a token": (mcp_status(), {401}),
    "POST /mcp with a wrong token": (mcp_status(token="wrong-token"), {401}),
    # Django's CSRF middleware refuses the POST before any view or method check runs.
    "POST /healthz": (status("/healthz", method="POST"), {403, 405}),
}
for name, (actual, wanted) in expected.items():
    if actual not in wanted:
        print(f"FAIL: {name} returned {actual}, wanted {sorted(wanted)}", file=sys.stderr)
        sys.exit(1)

authenticated = mcp_status(token=token)
if authenticated != 200:
    print(f"FAIL: /mcp answered the configured bearer token with {authenticated}", file=sys.stderr)
    sys.exit(1)

def csrf_field(page):
    match = re.search(rb'name="csrfmiddlewaretoken" value="([^"]+)"', page)
    if match is None:
        print("FAIL: the page carries no CSRF field", file=sys.stderr)
        sys.exit(1)
    return match.group(1).decode()


def settings_fields(page):
    """Every field the settings page would post: its ticked boxes and each select's choice.

    Read out of the rendered page rather than written out here, so a form the page cannot
    re-post — a rank with no source, a box with no name — fails this gate instead of
    passing it. The page refuses a save that leaves a rank empty, and a hand-written body
    would be exactly that.
    """
    fields = [("csrfmiddlewaretoken", csrf_field(page))]

    for tag in re.findall(rb"<input[^>]*>", page):
        name = re.search(rb'name="([^"]+)"', tag)
        value = re.search(rb'value="([^"]*)"', tag)
        wanted = (b"category", b"writes.collection")
        if name is None or value is None or name.group(1) not in wanted:
            continue
        if b'type="hidden"' in tag or b"checked" in tag:
            fields.append((name.group(1).decode(), value.group(1).decode()))

    for name, body in re.findall(rb'<select[^>]*name="([^"]+)"[^>]*>(.*?)</select>', page, re.S):
        chosen = re.search(rb'value="([^"]+)" selected', body)
        if chosen is None:
            print(f"FAIL: {name.decode()} holds no source", file=sys.stderr)
            sys.exit(1)
        fields.append((name.decode(), chosen.group(1).decode()))

    return fields


origin = "http://127.0.0.1:8000"
opener = urllib.request.build_opener(
    urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
)
with opener.open(f"{origin}/accounts/login/", timeout=5) as response:
    login_form = response.read()
login = urllib.request.Request(
    f"{origin}/accounts/login/",
    data=urllib.parse.urlencode(
        {
            "csrfmiddlewaretoken": csrf_field(login_form),
            "username": user,
            "password": password,
        }
    ).encode(),
    headers={"Origin": origin, "Referer": f"{origin}/accounts/login/"},
    method="POST",
)
try:
    # This POST pays Django's password hash and then the settings page it redirects to,
    # which builds the account's server on first use. Both are CPU-bound, and one hash
    # takes 0.2s natively but 5.6s in the emulated arm64 image -- more than the 5 seconds
    # this step had, which is how the 0.3.6 release failed.
    with opener.open(login, timeout=30) as response:
        page = response.read()
except urllib.error.HTTPError as error:
    print(f"FAIL: login answered {error.code}", file=sys.stderr)
    sys.exit(1)
if b"/accounts/logout/" not in page:
    print("FAIL: the cookie session did not reach the settings page", file=sys.stderr)
    sys.exit(1)

save_fields = settings_fields(page)
save = urllib.request.Request(
    f"{origin}/settings",
    data=urllib.parse.urlencode(save_fields).encode(),
    headers={"Origin": origin, "Referer": f"{origin}/settings"},
    method="POST",
)
# A save answers 303 and the browser follows with a GET of ?saved=<marker>, so the
# confirmation is rendered by that GET: the opener follows the redirect, and the URL it
# ends on is asserted too, because a 200 with the notice straight from the POST would be
# the resubmission this flow exists to prevent.
try:
    with opener.open(save, timeout=30) as response:
        saved = response.read()
        saved_url = response.geturl()
except urllib.error.HTTPError as error:
    print(f"FAIL: saving settings answered {error.code}", file=sys.stderr)
    sys.exit(1)
if not saved_url.endswith("/settings?saved=settings"):
    print(f"FAIL: saving settings ended at {saved_url}, not the redirect's GET", file=sys.stderr)
    sys.exit(1)
if b"Applied." not in saved:
    print("FAIL: saving settings was not confirmed", file=sys.stderr)
    sys.exit(1)

# A source is configured on /sources and nowhere else: the page writes its url and ids
# into the settings document and its token, encrypted, into its own row. A card there is
# collapsed until ?edit= names it, so the list is read for the Edit link and the form for
# its fields. Saving one here proves that path works in the image — the save answers 303
# to /sources?saved=<source>, and the notice is rendered by that GET — and reading the card
# back proves the container's key ring opens the stored token rather than failing at the
# first request.
listing = opener.open(f"{origin}/sources", timeout=10).read()
if b"/sources?edit=omron" not in listing:
    print("FAIL: the collapsed omron-data card offers no Edit link", file=sys.stderr)
    sys.exit(1)
sources_page = opener.open(f"{origin}/sources?edit=omron", timeout=10).read()
source_fields = [
    ("csrfmiddlewaretoken", csrf_field(sources_page)),
    ("source", "omron"),
    ("field", "all"),
    ("sources.omron.enabled", "on"),
    ("sources.omron.url", "https://omron.test"),
    ("sources.omron.token", "synthetic-ci-omron-token"),
]
store = urllib.request.Request(
    f"{origin}/sources",
    data=urllib.parse.urlencode(source_fields).encode(),
    headers={"Origin": origin, "Referer": f"{origin}/sources"},
    method="POST",
)
try:
    with opener.open(store, timeout=30) as response:
        stored = response.read()
        stored_url = response.geturl()
except urllib.error.HTTPError as error:
    print(f"FAIL: configuring a source answered {error.code}", file=sys.stderr)
    sys.exit(1)
if not stored_url.endswith("/sources?saved=omron"):
    print(f"FAIL: saving the source ended at {stored_url}, not the redirect's GET", file=sys.stderr)
    sys.exit(1)
if b"Applied." not in stored:
    print("FAIL: configuring a source was not confirmed", file=sys.stderr)
    sys.exit(1)
readback = opener.open(f"{origin}/sources?edit=omron", timeout=30).read()
if b'placeholder="set"' not in readback:
    print(
        "FAIL: the stored source token did not read back as set; the container cannot "
        "open what it wrote",
        file=sys.stderr,
    )
    sys.exit(1)
if b'value="https://omron.test"' not in readback:
    print("FAIL: the source url did not land in the settings document", file=sys.stderr)
    sys.exit(1)

print(
    f"Container contract OK (authenticated /mcp returned {authenticated}, "
    f"settings saved, a source configured on /sources and its token read back, "
    f"version {reported['version']})."
)
PY
