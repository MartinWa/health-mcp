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

docker exec --interactive --env "EXPECTED_VERSION=$image_version" "$container" python - <<'PY'
import http.cookiejar
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

token = "synthetic-ci-token-never-used-for-runtime"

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


expected = {
    "anonymous /healthz": (status("/healthz"), 200),
    "/mcp without a token": (status("/mcp"), 401),
    "/mcp with a wrong token": (status("/mcp", token="wrong-token"), 401),
    "POST /healthz": (status("/healthz", method="POST"), 405),
}
for name, (actual, wanted) in expected.items():
    if actual != wanted:
        print(f"FAIL: {name} returned {actual}, wanted {wanted}", file=sys.stderr)
        sys.exit(1)

authenticated = status("/mcp", token=token)
if authenticated == 401:
    print("FAIL: /mcp rejected the configured bearer token", file=sys.stderr)
    sys.exit(1)

origin = "http://127.0.0.1:8000"
opener = urllib.request.build_opener(
    urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
)
login = urllib.request.Request(
    f"{origin}/accounts/login/",
    data=urllib.parse.urlencode({"token": token}).encode(),
    headers={"Origin": origin},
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
save = urllib.request.Request(
    f"{origin}/settings",
    data=urllib.parse.urlencode(save_fields).encode(),
    headers={"Origin": origin},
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
