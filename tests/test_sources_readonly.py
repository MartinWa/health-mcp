"""The server is read-only by construction, and this is the assertion for it.

`health-info` accepts writes from the same bearer token the server uses, so the
guarantee cannot come from the upstream API. It comes from this repository: no
module under `src/health_mcp/` may build a non-GET request, and the shared client
may not grow a write helper.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src" / "health_mcp"
# Verb case and the generic request entry points both matter: `_client.request("post", ...)`
# reaches httpx without naming an HTTP method and without adding a method to SiblingClient,
# and a saved bound method (`.put` with no call) or the stdlib (`urlopen`) skips both.
WRITE_VERBS = re.compile(
    r"""["'](POST|PUT|PATCH|DELETE)["']|\.(post|put|patch|delete|request|send|stream)\b"""
    r"""|urlopen|urllib\.request|http\.client|import socket""",
    re.IGNORECASE,
)
WRITE_ATTRIBUTES = frozenset({"post", "put", "patch", "delete", "request", "send", "stream"})


def read_only_sources() -> list[tuple[str, int, str]]:
    hits: list[tuple[str, int, str]] = []
    for path in sorted(SRC.rglob("*.py")):
        hits.extend(_scan(path))
    return hits


def _scan(path: Path) -> list[tuple[str, int, str]]:
    out: list[tuple[str, int, str]] = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        if WRITE_VERBS.search(line):
            label = path.relative_to(SRC).as_posix() if path.is_relative_to(SRC) else path.name
            out.append((label, number, stripped))
    return out


def test_no_source_module_issues_a_write_request():
    assert read_only_sources() == []


def test_the_shared_client_only_exposes_get():
    import health_mcp.sibling as sibling

    client = sibling.SiblingClient("records", "https://records.test", "token")
    public = {name for name in dir(client) if not name.startswith("_")}
    assert "get" in public
    assert not public & WRITE_ATTRIBUTES


def test_write_refusal_is_reported_with_somewhere_to_look():
    """A 405 from a source means our code tried something it may not do."""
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
    assert "read-only" in str(error)


@pytest.mark.parametrize(
    "line",
    [
        'client.post("/api/v1/doses", json={})',
        '_client.request("post", url)',
        "put = client._client.put",
        'urllib.request.urlopen(Request(url, data=b"{}"))',
        "import http.client",
        "import socket",
    ],
)
def test_the_write_scan_catches_every_way_to_issue_one(tmp_path, line):
    source = tmp_path / "module.py"
    source.write_text(line + "\n", encoding="utf-8")
    assert _scan(source)


def test_the_write_scan_leaves_a_plain_get_and_urllib_parse_alone(tmp_path):
    source = tmp_path / "module.py"
    source.write_text(
        "from urllib.parse import quote\n\nawait client.get(path, params)\n", encoding="utf-8"
    )
    assert _scan(source) == []
