"""The gateway: Django answers the pages, FastMCP answers `/mcp`, and nothing else leaks."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest
from django.contrib.auth.models import User
from helpers import FakeSource, both_settings, owner

from health_mcp.asgi import Gateway, create_app
from health_mcp.config import hash_token, secret_key

# The token check reads the table from a worker thread, so each test commits.
pytestmark = pytest.mark.django_db(transaction=True)

SECRET = "synthetic-settings-key-0123456789abcdef"
TOKEN = "synthetic-token"


def run(coro):
    return asyncio.run(coro)


def build(tmp_path, monkeypatch, *, token: str | None = TOKEN, sources=None):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HEALTH_MCP_SECRET_KEY", SECRET)
    settings = both_settings(
        tmp_path,
        **({"mcp_bearer_tokens": f"test:{hash_token(token)}"} if token else {}),
    )
    return create_app(settings, sources=sources or {"strong": FakeSource("strong")})


def request(app, method: str, path: str, token: str | None = None, **kwargs) -> httpx.Response:
    """One request with the MCP app's lifespan running, as uvicorn would run it."""

    async def go():
        queue: asyncio.Queue = asyncio.Queue()
        await queue.put({"type": "lifespan.startup"})
        started = asyncio.Event()

        async def receive():
            return await queue.get()

        async def send(message):
            if str(message["type"]).endswith("startup.complete"):
                started.set()

        serving = asyncio.create_task(app({"type": "lifespan"}, receive, send))
        try:
            await asyncio.wait_for(started.wait(), 5)
            transport = httpx.ASGITransport(app=app)
            headers = dict(kwargs.pop("headers", {}))
            if token:
                headers["authorization"] = f"Bearer {token}"
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                return await client.request(method, path, headers=headers, **kwargs)
        finally:
            await queue.put({"type": "lifespan.shutdown"})
            serving.cancel()

    return run(go())


def test_healthz_is_anonymous(tmp_path, monkeypatch) -> None:
    app = build(tmp_path, monkeypatch)
    response = request(app, "GET", "/healthz")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_non_get_on_healthz_is_not_an_auth_bypass(tmp_path, monkeypatch) -> None:
    """CSRF refuses the POST before the method check: 403 rather than 405, either way shut."""
    app = build(tmp_path, monkeypatch)
    assert request(app, "POST", "/healthz").status_code in {403, 405}


def test_a_page_belongs_to_django(tmp_path, monkeypatch) -> None:
    app = build(tmp_path, monkeypatch)
    response = request(app, "GET", "/settings")
    assert response.status_code == 302
    assert response.headers["location"].startswith("/accounts/login/")


def test_the_gateway_routes_by_path(tmp_path, monkeypatch) -> None:
    app = build(tmp_path, monkeypatch)
    assert isinstance(app, Gateway)
    assert app.path == "/mcp"


def test_mcp_requires_a_bearer_token(tmp_path, monkeypatch) -> None:
    app = build(tmp_path, monkeypatch)
    response = request(app, "POST", "/mcp", json={})
    assert response.status_code == 401


def test_wrong_token_is_rejected_without_detail(tmp_path, monkeypatch) -> None:
    app = build(tmp_path, monkeypatch)
    response = request(app, "POST", "/mcp", token="nope", json={})
    assert response.status_code == 401
    assert TOKEN not in response.text


def test_a_configured_token_reaches_the_mcp_endpoint(tmp_path, monkeypatch) -> None:
    app = build(tmp_path, monkeypatch)
    response = request(app, "POST", "/mcp", token=TOKEN, json=initialize())
    assert response.status_code == 200
    assert "health" in response.text


def test_an_account_token_reaches_the_mcp_endpoint(tmp_path, monkeypatch) -> None:
    user = User.objects.create_user("synthetic-user", password="synthetic-passphrase")
    from health_mcp.web.models import issue

    _, secret = issue(user, "laptop-agent")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HEALTH_MCP_SECRET_KEY", SECRET)
    app = create_app(both_settings(tmp_path), sources={"strong": FakeSource("strong")})

    assert request(app, "POST", "/mcp", token=secret, json=initialize()).status_code == 200


def test_a_revoked_account_token_is_refused(tmp_path, monkeypatch) -> None:
    user = User.objects.create_user("synthetic-user", password="synthetic-passphrase")
    from health_mcp.web.models import issue, revoke

    token, secret = issue(user, "laptop-agent")
    revoke(token)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HEALTH_MCP_SECRET_KEY", SECRET)
    app = create_app(both_settings(tmp_path), sources={"strong": FakeSource("strong")})

    assert request(app, "POST", "/mcp", token=secret, json=initialize()).status_code == 401


def test_no_account_and_no_token_refuses_to_start(tmp_path, monkeypatch) -> None:
    with pytest.raises(RuntimeError, match="refusing to start without auth"):
        build(tmp_path, monkeypatch, token=None)


def test_a_missing_secret_key_is_refused(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("HEALTH_MCP_SECRET_KEY", raising=False)
    monkeypatch.delenv("HEALTH_MCP_SECRET_KEY_FILE", raising=False)
    with pytest.raises(RuntimeError, match="HEALTH_MCP_SECRET_KEY"):
        secret_key()


def test_a_placeholder_secret_key_is_refused(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HEALTH_MCP_SECRET_KEY", "changeme")
    with pytest.raises(RuntimeError, match="placeholder"):
        secret_key()


def test_the_mcp_app_lifespan_is_started(tmp_path, monkeypatch) -> None:
    app = build(tmp_path, monkeypatch)
    sent: list[dict] = []

    async def go():
        async def receive():
            return {"type": "lifespan.startup"}

        async def send(message):
            sent.append(message)

        await app({"type": "lifespan"}, receive, send)

    run(go())
    assert any(message["type"].endswith("startup.complete") for message in sent)


def initialize() -> dict:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        },
    }


def test_the_lazy_app_builds_the_real_app_outside_the_event_loop(monkeypatch) -> None:
    from health_mcp import asgi as entrypoint

    built: list[str] = []

    def fake_create_app(settings):
        with pytest.raises(RuntimeError):
            asyncio.get_running_loop()
        built.append(settings)
        return app

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    monkeypatch.setattr(entrypoint, "prepare", lambda: None)
    monkeypatch.setattr(entrypoint, "create_app", fake_create_app)
    monkeypatch.setattr(entrypoint, "process_settings", lambda: "process")
    monkeypatch.setattr("django.core.management.call_command", lambda *a, **k: None)

    async def go():
        lazy = entrypoint.LazyApp()
        sent = []

        async def receive():
            return {"type": "http.request"}

        async def send(message):
            sent.append(message)

        await lazy({"type": "http", "path": "/healthz"}, receive, send)
        return sent

    assert run(go())[0]["status"] == 204
    assert built == ["process"]


def test_the_entrypoint_boots_without_reading_an_accounts_settings(tmp_path, monkeypatch) -> None:
    """`prepare` and `migrate` come first, and the process picks no account to start.

    HTTP serves every active account, so the boot may not depend on one of them: reading a
    pinned account's document here used to refuse the start as soon as a second account
    existed. The account documents are read per server, inside `create_app`.
    """
    from django.apps import apps

    from health_mcp import server as entry
    from health_mcp.config import SettingsDocument, save_settings
    from health_mcp.web.source_config import set_source_config

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MCP_TRANSPORT", "http")
    monkeypatch.delenv("HEALTH_MCP_USER", raising=False)
    for name in ("STRONG_API_TOKEN", "OMRON_API_TOKEN", "OW_API_KEY", "RECORDS_API_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    first = owner("synthetic-first")
    second = owner("synthetic-second")
    save_settings(
        first,
        SettingsDocument.model_validate(
            {
                "sources": {"strong": {"url": "https://strong.test"}},
                "categories": {"disabled": ["sleep"]},
            }
        ),
    )
    set_source_config(first, "strong", token="synthetic-stored-token")
    save_settings(second, SettingsDocument())

    captured: list[Any] = []
    order: list[str] = []

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    def fake_create_app(settings):
        order.append("create_app")
        captured.append(settings)
        return app

    def fake_prepare():
        order.append("prepare")
        apps.ready = True

    monkeypatch.setattr(apps, "ready", False)
    monkeypatch.setattr("health_mcp.asgi.create_app", fake_create_app)
    monkeypatch.setattr("health_mcp.asgi.prepare", fake_prepare)
    monkeypatch.setattr("django.core.management.call_command", lambda *a, **k: None)
    monkeypatch.setattr("uvicorn.run", lambda *a, **k: None)
    monkeypatch.setattr(entry, "configure_logging", lambda *a, **k: None)
    try:
        entry.main()
    finally:
        apps.ready = True

    assert order == ["prepare", "create_app"]
    assert captured, "create_app was never called"
    assert captured[0].disabled_categories() == []
    assert captured[0].strong_api_token is None
