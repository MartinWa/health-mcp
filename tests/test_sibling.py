"""The shared client for the sibling apps: envelope, paging, errors."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from health_mcp.sibling import (
    SiblingAuthError,
    SiblingError,
    SiblingNotFound,
    SiblingUnavailable,
    SiblingValidationError,
    page_count,
    parse_major_minor,
)


def run(coro):
    return asyncio.run(coro)


def client(handler, **kwargs):
    from health_mcp.sibling import SiblingClient

    defaults = {"transport": httpx.MockTransport(handler), "backoff": 0}
    defaults.update(kwargs)
    return SiblingClient("records", "https://records.test", "token", **defaults)


def body(**values):
    return {"contract_version": "1.0", "generated_at": "2026-12-01T00:00:00Z", **values}


def test_parse_major_minor_tolerates_a_bare_major():
    assert parse_major_minor("1.0") == (1, 0)
    assert parse_major_minor("2") == (2, 0)
    with pytest.raises(ValueError):
        parse_major_minor("x")


def test_a_missing_envelope_is_an_error_not_a_payload():
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"items": []})

    with pytest.raises(SiblingError, match="envelope"):
        run(client(handler).get("doses"))


def test_a_contract_minor_mismatch_warns_once_and_keeps_the_reading():
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body(contract_version="1.2", items=[]))

    reader = client(handler)
    payload = run(reader.get("doses"))
    assert payload["items"] == []
    assert reader.contract_degraded is True
    assert "does not match" in (reader.contract_warning or "")


def test_a_contract_major_mismatch_is_an_error_not_a_payload():
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body(contract_version="2.0", items=[]))

    with pytest.raises(SiblingError, match="different major"):
        run(client(handler).get("doses"))


def test_a_body_that_is_not_json_is_an_unavailable_sibling():
    attempts = {"count": 0}

    def handler(_: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        return httpx.Response(200, text="<html><body>proxy</body></html>")

    with pytest.raises(SiblingUnavailable, match="not JSON"):
        run(client(handler).get("doses"))
    assert attempts["count"] == 1


def test_registry_version_is_remembered():
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body(registry_version=1))

    reader = client(handler)
    run(reader.get("person"))
    assert reader.registry_version == 1


def test_status_codes_map_to_the_error_a_caller_can_act_on():
    def make(status: int):
        def handler(_: httpx.Request) -> httpx.Response:
            return httpx.Response(status, json=body(error={"code": "x", "message": "detail"}))

        return handler

    with pytest.raises(SiblingAuthError):
        run(client(make(401)).get("doses"))
    with pytest.raises(SiblingNotFound):
        run(client(make(404)).get("doses"))
    with pytest.raises(SiblingValidationError):
        run(client(make(422)).get("doses"))


def test_paging_follows_has_more_and_stops_at_the_cap():
    pages = [
        [{"id": 1}, {"id": 2}],
        [{"id": 3}, {"id": 4}],
        [{"id": 5}],
    ]
    calls: list[str] = []
    windows: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        offset = int(request.url.params.get("offset", "0"))
        index = offset // 2
        calls.append(str(offset))
        windows.append(request.url.params.get("start"))
        page = pages[index]
        more = index < len(pages) - 1
        return httpx.Response(
            200,
            json=body(items=page, count=5, has_more=more, next=None, previous=None),
        )

    reader = client(handler)
    items, truncated = run(reader.pages("doses", {"start": "2026-01-01"}, page_size=2))
    assert [row["id"] for row in items] == [1, 2, 3, 4, 5]
    assert truncated is False
    assert calls == ["0", "2", "4"]
    # A filter that rode only the first request would answer another window from page two.
    assert windows == ["2026-01-01"] * 3

    capped, truncated = run(client(handler).pages("doses", {}, page_size=2, max_pages=1))
    assert len(capped) == 2
    assert truncated is True


def test_a_transient_503_is_retried_then_succeeds():
    attempts = {"count": 0}

    def handler(_: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] == 1:
            return httpx.Response(503, json=body(error={"code": "service_unavailable"}))
        return httpx.Response(200, json=body(items=[{"id": 1}]))

    payload = run(client(handler).get("doses"))
    assert payload["items"] == [{"id": 1}]
    assert attempts["count"] == 2


def test_a_put_is_retried_on_a_transient_503_because_it_is_a_set():
    """`post` refuses to retry a lost answer; a `put` can, since the same body is the same state."""
    attempts = {"count": 0}

    def handler(_: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] == 1:
            return httpx.Response(503, json=body(error={"code": "service_unavailable"}))
        return httpx.Response(200, json=body(state={"domain": "injuries", "state": "none"}))

    payload, status = run(client(handler).put("state/injuries", {"state": "none"}))

    assert payload["state"]["state"] == "none"
    assert status == 200
    assert attempts["count"] == 2


def test_paging_reports_truncation_when_has_more_is_unusable():
    def full_page(request: httpx.Request) -> httpx.Response:
        offset = int(request.url.params.get("offset", "0"))
        return httpx.Response(200, json=body(items=[{"id": offset}, {"id": offset + 1}]))

    items, truncated = run(client(full_page).pages("doses", {}, page_size=2, max_pages=2))
    assert len(items) == 4
    assert truncated is True

    def last_short_page(request: httpx.Request) -> httpx.Response:
        offset = int(request.url.params.get("offset", "0"))
        page = [{"id": offset}] if offset == 2 else [{"id": offset}, {"id": offset + 1}]
        return httpx.Response(200, json=body(items=page))

    items, truncated = run(client(last_short_page).pages("doses", {}, page_size=2))
    assert len(items) == 3
    assert truncated is False


def test_page_count_clamps_to_the_upstream_cap():
    assert page_count(None, 50) == 50
    assert page_count(5, 50) == 5
    assert page_count(5000, 50) == 500
    assert page_count(0, 50) == 1


def test_a_contract_mismatch_clears_when_the_version_returns():
    versions = iter(["1.2", "1.0"])

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body(contract_version=next(versions), items=[]))

    reader = client(handler)
    run(reader.get("doses"))
    assert reader.contract_degraded is True
    run(reader.get("doses"))
    assert reader.contract_degraded is False
    assert reader.contract_warning is None


def test_page_count_clamps_the_default_as_well_as_an_explicit_limit():
    assert page_count(None, 5000) == 500


def test_paging_raises_when_the_deadline_is_gone_before_the_first_page():
    """An unread collection is not an empty one: the caller must see the deadline, not zero."""
    calls = {"count": 0}

    def handler(_: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(200, json=body(items=[{"id": 1}], has_more=True))

    with pytest.raises(SiblingUnavailable):
        run(client(handler, deadline=0).pages("doses", {}, page_size=1))
    assert calls["count"] == 0


def test_paging_holds_one_budget_across_pages_not_one_per_page():
    import time

    calls = {"count": 0}

    def handler(_: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        time.sleep(0.06)
        return httpx.Response(200, json=body(items=[{"id": calls["count"]}], has_more=True))

    items, truncated = run(
        client(handler, deadline=0.1).pages("doses", {}, page_size=1, max_pages=50)
    )
    assert truncated is True
    assert len(items) == calls["count"]
    assert calls["count"] < 50


def test_the_client_ignores_ambient_proxy_settings():
    """The bearer token can write upstream, so it must not follow HTTP_PROXY."""
    reader = client(lambda _: httpx.Response(200, json=body(items=[])))
    assert reader._client.trust_env is False
    run(reader.aclose())


def test_every_outbound_client_ignores_ambient_proxy_settings():
    """Each of these carries a credential, and health-info accepts writes with ours."""
    from tests.helpers import ow_client, strong_client

    records = client(lambda _: httpx.Response(200, json=body(items=[])))
    assert records._client.trust_env is False
    assert ow_client(lambda _: httpx.Response(200, json={}))._client.trust_env is False
    assert strong_client(lambda _: httpx.Response(200, json={}))._client.trust_env is False
    for reader in (records,):
        run(reader.aclose())
