#!/usr/bin/env bash
# Start an image with synthetic configuration and check its HTTP contract:
# anonymous /healthz, bearer auth on /mcp, and a read-only non-root runtime.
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
# no label, so the assertion below only runs when one is present. A stale
# __version__ inside a tagged image is invisible otherwise: /healthz said 0.1.0 on
# the 0.1.1 and 0.1.2 releases.
image_version=$(docker image inspect "$image" \
  --format '{{ index .Config.Labels "org.opencontainers.image.version" }}' 2>/dev/null || true)

container=$(
  docker run --detach --name "$name" --network none --read-only \
    --cap-drop ALL --security-opt no-new-privileges:true \
    --tmpfs /tmp:rw,noexec,nosuid \
    --env CACHE_DIR=/tmp/cache \
    --env HEALTH_MCP_SETTINGS=/tmp/settings.json \
    --env HEALTH_MCP_SECRET_KEY=synthetic-ci-settings-key-0123456789abcdef \
    --env MCP_TRANSPORT=http \
    --env MCP_BEARER_TOKEN=synthetic-ci-token-never-used-for-runtime \
    --env OW_API_KEY=synthetic-ci-key \
    --env OW_USER_ID=synthetic-ci-user \
    --env OW_BASE_URL=http://127.0.0.1:9 \
    --env RECORDS_API_URL=http://127.0.0.1:9 \
    --env RECORDS_API_TOKEN=synthetic-ci-token-never-used-for-runtime \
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
        f"{expected_version!r}; the package version and the tag disagree",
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
    with opener.open(login, timeout=5) as response:
        page = response.read()
except urllib.error.HTTPError as error:
    print(f"FAIL: login answered {error.code}", file=sys.stderr)
    sys.exit(1)
if b"/accounts/logout/" not in page:
    print("FAIL: the cookie session did not reach the settings page", file=sys.stderr)
    sys.exit(1)

save_fields = [("metric", code) for code in (
    "blood_pressure",
    "body_fat_pct",
    "body_weight",
    "diastolic_bp",
    "pulse",
    "systolic_bp",
    "waist_cm",
    "workout_sessions",
)]
save_fields += [(f"sources.{name}.enabled", "on") for name in
                ("omron", "openwearables", "strong", "records")]
save_fields += [("csrfmiddlewaretoken", csrf_field(page))]
save = urllib.request.Request(
    f"{origin}/settings",
    data=urllib.parse.urlencode(save_fields).encode(),
    headers={"Origin": origin, "Referer": f"{origin}/settings"},
    method="POST",
)
try:
    with opener.open(save, timeout=5) as response:
        saved = response.read()
except urllib.error.HTTPError as error:
    print(f"FAIL: saving settings answered {error.code}", file=sys.stderr)
    sys.exit(1)
if b"Applied." not in saved:
    print("FAIL: saving settings was not confirmed", file=sys.stderr)
    sys.exit(1)

print(
    f"Container contract OK (authenticated /mcp returned {authenticated}, "
    f"settings saved, version {reported['version']})."
)
PY
