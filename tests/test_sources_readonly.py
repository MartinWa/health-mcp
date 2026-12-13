"""Reads stay GET everywhere; writes live in exactly two modules and never DELETE.

`health-info` accepts writes from the same bearer token this server uses, so the limit
cannot come from upstream. It comes from here: only `sibling.py` (the client) and
`sources/records.py` (its call sites, one of which posts to the dry run that writes
nothing) may name a write verb, and no module may name `PATCH`, `DELETE` or reach around
the client. The one `PUT` is the client's own `put`, for the singleton state route: it is
a set on a document, never an edit to a row, so it stays out of every other module.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src" / "health_mcp"
WRITABLE = frozenset({"sibling.py", "sources/records.py"})
# Verb case and the generic request entry points both matter: `getattr(client, "post")`
# and `_client.request("post", ...)` reach httpx without naming an HTTP method and
# without adding a method to SiblingClient, and a saved bound method (`.put` with no
# call) or the stdlib (`urlopen`) skips both. A generic entry point has to be a call.
WRITE_VERBS = re.compile(
    r"""["'](POST|PUT|PATCH|DELETE)["']|\.(post|put|patch|delete)\b"""
    r"""|\.(request|send|stream)\s*\(""",
    re.IGNORECASE,
)
# Never allowed, in an allowed module or not: nothing here deletes, and nothing here
# leaves the shared client for a hand-rolled request.
NEVER = re.compile(
    r"""["'](PATCH|DELETE)["']|\.(patch|delete)\b|\.(request|send|stream)\s*\("""
    r"""|urlopen|urllib\.request|http\.client|import socket""",
    re.IGNORECASE,
)
# `PUT` is the one verb one route needs, so it is bound to the client and its single call
# site like `post`: a third module naming it is a second write path, which is the thing
# this scan is here to prevent.
NEVER_OUTSIDE_CLIENT = re.compile(r"""["']PUT["']|\.put\b""", re.IGNORECASE)
WRITE_ATTRIBUTES = frozenset({"put", "patch", "delete", "request", "send", "stream"})
# Django's request object is not an HTTP client: `request.method` and an HTML form's
# `method="post"` are form plumbing, `request.POST` is the submitted body, and a route
# decorator's method list names the verbs the browser may use. All are removed first.
DJANGO_REQUEST = re.compile(
    r"""request\.method\s*[!=]=\s*["'][A-Za-z]+["']|\bmethod\s*=\s*["'][A-Za-z]+["']"""
    r"""|request\.(POST|GET)\b|require_http_methods\(\[[^\]]*\]\)""",
    re.IGNORECASE,
)


def scan(
    pattern: re.Pattern[str], *, skip: frozenset[str] = frozenset()
) -> list[tuple[str, int, str]]:
    hits: list[tuple[str, int, str]] = []
    for path in sorted(SRC.rglob("*.py")):
        label = path.relative_to(SRC).as_posix()
        if label in skip:
            continue
        hits.extend(_scan(path, pattern))
    return hits


def _scan(path: Path, pattern: re.Pattern[str] = WRITE_VERBS) -> list[tuple[str, int, str]]:
    out: list[tuple[str, int, str]] = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        if pattern.search(DJANGO_REQUEST.sub("", line)):
            out.append((path.name, number, stripped))
    return out


def test_only_the_three_writable_modules_name_a_write_verb():
    # A moved `src/` would leave both scans empty and every assertion below vacuous.
    assert len(list(SRC.rglob("*.py"))) >= 19
    assert scan(WRITE_VERBS, skip=WRITABLE) == []


def test_nothing_anywhere_deletes_or_leaves_the_shared_client():
    assert scan(NEVER) == []
    assert scan(NEVER_OUTSIDE_CLIENT, skip=WRITABLE) == []


def test_sources_records_holds_the_one_put_call_site():
    """`put` is bound to the client and this one call, so a second is a second write path."""
    hits = _scan(SRC / "sources" / "records.py", NEVER_OUTSIDE_CLIENT)
    assert len(hits) == 1, hits


def test_the_shared_client_exposes_get_put_and_post_and_nothing_else():
    import health_mcp.sibling as sibling

    client = sibling.SiblingClient("records", "https://records.test", "token")
    public = {name for name in dir(client) if not name.startswith("_")}
    assert {"get", "put", "post"} <= public
    assert not public & (WRITE_ATTRIBUTES - {"put"})


def test_write_refusal_is_reported_with_the_method_and_the_path():
    """A 405 from a source names what we sent, so the caller can see which route refused."""
    import httpx

    import health_mcp.sibling as sibling

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(405, json={"error": {"code": "method_not_allowed"}})

    client = sibling.SiblingClient(
        "records",
        "https://records.test",
        "token",
        transport=httpx.MockTransport(handler),
        backoff=0,
    )
    error = None
    try:
        import asyncio

        asyncio.run(client.get("doses"))
    except sibling.SiblingError as exc:  # pragma: no cover - asserted below
        error = exc
    assert error is not None
    assert "GET /api/v1/doses" in str(error)


@pytest.mark.parametrize(
    "line",
    [
        'client.post("/api/v1/doses", json={})',
        '_client.request("post", url)',
        "put = client._client.put",
        'urllib.request.urlopen(Request(url, data=b"{}"))',
        "import http.client",
        "import socket",
        'if request.method == "POST":\n    client.post("/api/v1/doses", json={})',
    ],
)
def test_the_write_scan_catches_every_way_to_issue_one(tmp_path, line):
    source = tmp_path / "module.py"
    source.write_text(line + "\n", encoding="utf-8")
    assert _scan(source) or _scan(source, NEVER)


@pytest.mark.parametrize(
    "line", ['await client.delete("/api/v1/notes/1")', "await self.app(scope)"]
)
def test_the_never_scan_catches_a_delete_and_leaves_an_app_call_alone(tmp_path, line):
    source = tmp_path / "module.py"
    source.write_text(line + "\n", encoding="utf-8")
    assert bool(_scan(source, NEVER)) is line.startswith("await client.delete")


def test_the_write_scan_leaves_djangos_method_branch_alone(tmp_path):
    source = tmp_path / "module.py"
    source.write_text('if request.method == "POST":\n    save(form)\n', encoding="utf-8")
    assert _scan(source) == []


@pytest.mark.parametrize(
    "line",
    [
        'getattr(client, "post")("/api/v1/doses", json={})',
        "getattr(client, 'delete')('/api/v1/notes/1')",
    ],
)
def test_the_write_scan_catches_a_verb_hidden_behind_getattr(tmp_path, line):
    source = tmp_path / "module.py"
    source.write_text(line + "\n", encoding="utf-8")
    assert _scan(source) or _scan(source, NEVER)


def test_the_write_scan_leaves_an_html_form_method_alone(tmp_path):
    source = tmp_path / "module.py"
    source.write_text('<form class="stack" method="post" action="/settings">\n', encoding="utf-8")
    assert _scan(source) == []
    assert _scan(source, NEVER) == []


def test_the_write_scan_leaves_a_route_decorator_and_a_posted_body_alone(tmp_path):
    source = tmp_path / "module.py"
    source.write_text(
        '@require_http_methods(["GET", "POST"])\ndef page(request):\n'
        '    return issue(request.user, request.POST.get("name"))\n',
        encoding="utf-8",
    )
    assert _scan(source) == []
    assert _scan(source, NEVER) == []


def test_the_write_scan_leaves_a_plain_get_and_urllib_parse_alone(tmp_path):
    source = tmp_path / "module.py"
    source.write_text(
        "from urllib.parse import quote\n\nawait client.get(path, params)\n", encoding="utf-8"
    )
    assert _scan(source) == []
