"""`/mcp` answers with the account its bearer token was issued to, and with no other.

One FastMCP app runs per active account, so these tests ask two accounts' tokens the same
question and read the answer back: a source, a switch or a cache file that belongs to one
account must be invisible to the other.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from django.core.exceptions import ImproperlyConfigured
from helpers import FakeSource, make_settings, owner

from health_mcp import runtime
from health_mcp.asgi import Gateway, create_app
from health_mcp.config import (
    Settings,
    SettingsDocument,
    default_user,
    hash_token,
    process_settings,
    save_settings,
)
from health_mcp.sources import omron
from health_mcp.web import pages
from health_mcp.web.models import issue
from health_mcp.web.source_config import set_source_config

# The token check and the account lookup read the table from a worker thread.
pytestmark = pytest.mark.django_db(transaction=True)

SECRET = "synthetic-" * 4
A = "synthetic-identity-a"
B = "synthetic-identity-b"
ENV_TOKEN = "synth-env"


def run(coro):
    return asyncio.run(coro)


def prepared(tmp_path, monkeypatch, **overrides: Any) -> Settings:
    """The environment every app here boots in: a signing key and this test's cache."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HEALTH_MCP_SECRET_KEY", SECRET)
    return make_settings(tmp_path, **overrides)


def build(settings: Settings) -> Gateway:
    app = create_app(settings)
    assert isinstance(app, Gateway)
    return app


OMRON_URLS = {A: "https://omron-a.test", B: "https://omron-b.test"}
OW_URLS = {A: "https://ow-a.test", B: "https://ow-b.test"}
TOKENS = {A: "synth-a", B: "synth-b"}
OW_TOKENS = {A: "synth-ow-a", B: "synth-ow-b"}


def configured(username: str, *, openwearables: bool = False, off: str = "sleep") -> Any:
    """One account with its own omron, its own switches and, when asked, its own ow."""
    account = owner(username)
    sources: dict[str, Any] = {"omron": {"url": OMRON_URLS[username]}}
    if openwearables:
        sources["openwearables"] = {"url": OW_URLS[username], "user_id": "user-1"}
    save_settings(
        account,
        SettingsDocument.model_validate({"sources": sources, "categories": {"disabled": [off]}}),
    )
    set_source_config(account, "omron", token=TOKENS[username])
    if openwearables:
        set_source_config(account, "openwearables", token=OW_TOKENS[username])
    return account


def fake_sources(settings: Settings, cache: Any, *, plan: Any = None) -> dict[str, Any]:
    """What each account's own settings would build, named so the answer says whose it is."""
    built: dict[str, Any] = {
        "omron": FakeSource("omron", status={"ok": True, "url": settings.omron_api_url})
    }
    if settings.ow_base_url:
        built["openwearables"] = FakeSource("openwearables")
    return built


def cached_sources(settings: Settings, cache: Any, *, plan: Any = None) -> dict[str, Any]:
    """A real omron on the cache store it was handed, so a refresh has files to clear."""
    return {"omron": omron.OmronSource(settings, cache)}


def request(app, method: str, path: str, token: str | None = None, body: Any = None):
    """One request with every app's lifespan running, as uvicorn would run it."""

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
            headers = {"authorization": f"Bearer {token}"} if token else {}
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                return await client.request(method, path, headers=headers, json=body)
        finally:
            await queue.put({"type": "lifespan.shutdown"})
            await asyncio.wait_for(serving, 5)

    return run(go())


def call(app, token: str | None, tool: str, arguments: dict[str, Any] | None = None) -> Any:
    """One tool call's answer, as the account behind `token` gives it."""
    response = request(
        app,
        "POST",
        "/mcp",
        token,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments or {}},
        },
    )
    assert response.status_code == 200, response.text
    result = payload(response)["result"]
    if result.get("structuredContent") is not None:
        return result["structuredContent"]
    return json.loads(result["content"][0]["text"])


def payload(response) -> dict[str, Any]:
    """The JSON-RPC message in a response, whether it arrived as JSON or as an event."""
    for line in reversed(response.text.splitlines()):
        if line.startswith("data:"):
            return json.loads(line[len("data:") :].strip())
    return json.loads(response.text)


def initialize() -> dict[str, Any]:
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


def test_a_token_reads_only_its_own_accounts_sources(tmp_path, monkeypatch):
    settings = prepared(tmp_path, monkeypatch)
    a = configured(A, off="sleep")
    b = configured(B, openwearables=True, off="workout_sessions")
    monkeypatch.setattr("health_mcp.sources.build_sources", fake_sources)
    app = build(settings)
    _, token_a = issue(a, "laptop")
    _, token_b = issue(b, "laptop")

    status_a = call(app, token_a, "get_status")
    status_b = call(app, token_b, "get_status")

    assert list(status_a["sources"]) == ["omron"]
    assert status_a["sources"]["omron"]["url"] == OMRON_URLS[A]
    assert status_a["disabled_categories"] == ["sleep"]
    assert list(status_b["sources"]) == ["omron", "openwearables"]
    assert status_b["sources"]["omron"]["url"] == OMRON_URLS[B]
    assert status_b["disabled_categories"] == ["workout_sessions"]


def test_a_source_only_one_account_owns_answers_unconfigured_for_the_other(tmp_path, monkeypatch):
    settings = prepared(tmp_path, monkeypatch)
    a = configured(A)
    b = configured(B, openwearables=True, off="workout_sessions")
    monkeypatch.setattr("health_mcp.sources.build_sources", fake_sources)
    app = build(settings)
    _, token_a = issue(a, "laptop")
    _, token_b = issue(b, "laptop")

    quality_a = call(app, token_a, "get_data_quality")
    quality_b = call(app, token_b, "get_data_quality")

    assert quality_a["sources"]["openwearables"]["enabled"] is False
    assert "sources page" in quality_a["sources"]["openwearables"]["skip_reason"]
    assert quality_b["sources"]["openwearables"]["enabled"] is True
    assert "skip_reason" not in quality_b["sources"]["openwearables"]


def test_a_token_for_an_account_created_after_the_apps_were_built_is_served(tmp_path, monkeypatch):
    settings = prepared(tmp_path, monkeypatch)
    configured(A)
    monkeypatch.setattr("health_mcp.sources.build_sources", fake_sources)
    app = build(settings)
    late = configured(B, off="workout_sessions")
    _, token = issue(late, "laptop")

    status = call(app, token, "get_status")

    assert status["disabled_categories"] == ["workout_sessions"]
    assert status["sources"]["omron"]["url"] == OMRON_URLS[B]
    assert runtime.mcp_for(late) is not None


def test_an_unknown_bearer_token_is_refused_by_the_endpoint(tmp_path, monkeypatch):
    settings = prepared(tmp_path, monkeypatch)
    configured(A)
    app = build(settings)

    response = request(app, "POST", "/mcp", "synthetic-token-nobody-issued", initialize())

    assert response.status_code == 401
    assert "synthetic-token-nobody-issued" not in response.text


def test_a_missing_bearer_token_is_refused_by_the_same_endpoint(tmp_path, monkeypatch):
    settings = prepared(tmp_path, monkeypatch)
    configured(A)
    app = build(settings)

    assert request(app, "POST", "/mcp", None, initialize()).status_code == 401


def test_refresh_cache_clears_only_the_callers_files(tmp_path, monkeypatch):
    settings = prepared(tmp_path, monkeypatch)
    a = configured(A)
    b = configured(B, off="workout_sessions")
    monkeypatch.setattr("health_mcp.sources.build_sources", cached_sources)
    app = build(settings)
    mine = Path(settings.cache_dir) / str(a.pk) / "omron" / "synthetic-a.json"
    theirs = Path(settings.cache_dir) / str(b.pk) / "omron" / "synthetic-b.json"
    for path in (mine, theirs):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}", encoding="utf-8")
    _, token_a = issue(a, "laptop")

    answer = call(app, token_a, "refresh_cache", {"source": "all"})

    assert answer["cleared_files"] == 1
    assert not mine.exists()
    assert theirs.exists()


def test_an_environment_token_naming_no_account_refuses_two_accounts(tmp_path, monkeypatch):
    digest = hash_token(ENV_TOKEN)
    settings = prepared(tmp_path, monkeypatch, mcp_bearer_tokens=f"agent:{digest}")
    configured(A)
    configured(B)

    with pytest.raises(RuntimeError, match="names no account") as refused:
        create_app(settings)

    assert f"agent:{digest}:<username>" in str(refused.value)


def test_an_environment_token_naming_its_account_reaches_that_account(tmp_path, monkeypatch):
    digest = hash_token(ENV_TOKEN)
    settings = prepared(tmp_path, monkeypatch, mcp_bearer_tokens=f"agent:{digest}:{A}")
    configured(A, off="sleep")
    configured(B, off="workout_sessions")
    monkeypatch.setattr("health_mcp.sources.build_sources", fake_sources)
    app = build(settings)

    status = call(app, ENV_TOKEN, "get_status")

    assert status["disabled_categories"] == ["sleep"]
    assert status["sources"]["omron"]["url"] == OMRON_URLS[A]


def test_an_environment_token_binds_the_only_account(tmp_path, monkeypatch):
    digest = hash_token(ENV_TOKEN)
    settings = prepared(tmp_path, monkeypatch, mcp_bearer_tokens=f"agent:{digest}")
    configured(A, off="sleep")
    monkeypatch.setattr("health_mcp.sources.build_sources", fake_sources)
    app = build(settings)

    status = call(app, ENV_TOKEN, "get_status")

    assert status["disabled_categories"] == ["sleep"]
    assert status["sources"]["omron"]["url"] == OMRON_URLS[A]


def test_a_page_reads_the_signed_in_accounts_own_server(tmp_path, monkeypatch):
    settings = prepared(tmp_path, monkeypatch)
    a = configured(A)
    b = configured(B, openwearables=True, off="workout_sessions")
    monkeypatch.setattr("health_mcp.sources.build_sources", fake_sources)
    build(settings)

    checklist_a = run(pages.availability(a))
    checklist_b = run(pages.availability(b))

    assert checklist_a["omron"] == pages.REACHABLE
    assert checklist_a["openwearables"] == pages.NOT_CONFIGURED
    assert checklist_b["omron"] == pages.REACHABLE
    assert checklist_b["openwearables"] == pages.REACHABLE


def test_a_page_still_answers_for_an_account_with_no_app_yet(tmp_path, monkeypatch):
    """With no gateway at all there is nothing to ask, and the page must still render."""
    settings = prepared(tmp_path, monkeypatch)
    configured(A)
    monkeypatch.setattr("health_mcp.sources.build_sources", fake_sources)
    build(settings)
    late = configured(B)
    runtime.reset()

    assert run(pages.availability(late)) == {}


def test_the_process_boots_with_two_accounts_and_no_pinned_account(tmp_path, monkeypatch):
    """`HEALTH_MCP_USER` is for stdio: HTTP serves every active account, so it cannot need one."""
    prepared(tmp_path, monkeypatch)
    monkeypatch.delenv("HEALTH_MCP_USER", raising=False)
    a = configured(A)
    b = configured(B, openwearables=True)
    monkeypatch.setattr("health_mcp.sources.build_sources", fake_sources)

    with pytest.raises(ImproperlyConfigured):
        default_user()

    app = build(process_settings())
    _, token_a = issue(a, "laptop")
    _, token_b = issue(b, "laptop")

    assert list(call(app, token_a, "get_status")["sources"]) == ["omron"]
    assert list(call(app, token_b, "get_status")["sources"]) == ["omron", "openwearables"]


def test_process_settings_never_carry_an_accounts_source(tmp_path, monkeypatch):
    """The process's own settings are the environment's, not any one account's document."""
    prepared(tmp_path, monkeypatch)
    configured(A)

    settings = process_settings()

    assert settings.omron_api_url is None
    assert settings.omron_api_token is None


def test_a_tokens_server_refuses_another_accounts_token(tmp_path, monkeypatch):
    """Server A must reject B's token, even if a request is routed to it by mistake."""
    settings = prepared(tmp_path, monkeypatch)
    a = configured(A)
    b = configured(B, openwearables=True)
    monkeypatch.setattr("health_mcp.sources.build_sources", fake_sources)
    app = build(settings)
    _, token_b = issue(b, "laptop")

    response = request(app.apps[a.pk], "POST", "/mcp", token_b, initialize())

    assert response.status_code == 401


def test_the_anonymous_server_accepts_no_account_token(tmp_path, monkeypatch):
    """The default server is never an account's: a valid token there is still 401.

    This is the fail-open path: a request the gateway cannot attribute used to reach the
    first account's live server, where that account's verifier accepted any live token.
    """
    settings = prepared(tmp_path, monkeypatch)
    a = configured(A)
    configured(B, openwearables=True)
    monkeypatch.setattr("health_mcp.sources.build_sources", fake_sources)
    app = build(settings)
    _, token_a = issue(a, "laptop")

    assert request(app.default, "POST", "/mcp", token_a, initialize()).status_code == 401


def test_a_deactivated_accounts_environment_token_is_refused(tmp_path, monkeypatch):
    """An environment token bound to an account stops working when the account is disabled."""
    digest = hash_token(ENV_TOKEN)
    settings = prepared(tmp_path, monkeypatch, mcp_bearer_tokens=f"agent:{digest}:{A}")
    a = configured(A)
    monkeypatch.setattr("health_mcp.sources.build_sources", fake_sources)
    app = build(settings)

    assert request(app, "POST", "/mcp", ENV_TOKEN, initialize()).status_code == 200

    from django.contrib.auth.models import User

    User.objects.filter(pk=a.pk).update(is_active=False)

    assert request(app, "POST", "/mcp", ENV_TOKEN, initialize()).status_code == 401


def test_a_page_builds_a_late_accounts_server(tmp_path, monkeypatch):
    """The sources page builds an account's server, so its badges are not all "unknown"."""
    settings = prepared(tmp_path, monkeypatch)
    configured(A)
    monkeypatch.setattr("health_mcp.sources.build_sources", fake_sources)
    build(settings)
    late = configured(B)
    assert runtime.mcp_for(late) is None

    checklist = run(pages.availability(late))

    assert runtime.mcp_for(late) is not None
    assert checklist["omron"] == pages.REACHABLE
