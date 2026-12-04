"""The settings page: session cookie, Origin check, atomic save and live apply.

Every request goes over `https://test`: a `Secure` cookie is never sent back over
`http://`, so the cookie round trip cannot be asserted on a plain base URL.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from django.contrib.auth.models import User
from helpers import FakeSource, make_settings

from health_mcp.asgi import create_app
from health_mcp.config import hash_token, load_settings, read_settings_file
from health_mcp.server import create_server

# The session row is written here and read in Django's worker thread, so each test commits.
pytestmark = pytest.mark.django_db(transaction=True)

LOGIN_PATH = "/accounts/login/"
LOGOUT_PATH = "/accounts/logout/"
SETTINGS_PATH = "/settings"
COOKIE = "sessionid"

SECRET = "synthetic-settings-key-0123456789abcdef"
TOKEN = "good-token"
USER = "synthetic-user"
PASSWORD = "synthetic-pw"
BASE = "https://test"
METRICS = [
    "blood_pressure",
    "body_fat_pct",
    "body_weight",
    "diastolic_bp",
    "pulse",
    "systolic_bp",
    "waist_cm",
    "workout_sessions",
]


def run(coro):
    return asyncio.run(coro)


def prepared(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HEALTH_MCP_SECRET_KEY", SECRET)
    monkeypatch.setenv("HEALTH_MCP_SETTINGS", str(tmp_path / "settings.json"))
    User.objects.get_or_create(username=USER)
    User.objects.filter(username=USER).update(is_superuser=True, is_staff=True)
    account = User.objects.get(username=USER)
    account.set_password(PASSWORD)
    account.save()
    return make_settings(tmp_path, mcp_bearer_tokens=f"test:{hash_token(TOKEN)}")


def build(tmp_path, monkeypatch, *, sources=None, base_url=BASE):
    settings = prepared(tmp_path, monkeypatch)
    app = create_app(settings, sources=sources or {"strong": FakeSource("strong")})
    return app, base_url


def store(tmp_path, document: dict[str, object]) -> None:
    (tmp_path / "settings.json").write_text(json.dumps(document), encoding="utf-8")


def session_headers(username: str = USER) -> dict[str, str]:
    """A real Django session row, so the page sees `request.user`."""
    from django.contrib.auth import BACKEND_SESSION_KEY, HASH_SESSION_KEY, SESSION_KEY
    from django.contrib.sessions.backends.db import SessionStore

    user = User.objects.get(username=username)
    store = SessionStore()
    store[SESSION_KEY] = str(user.pk)
    store[BACKEND_SESSION_KEY] = "django.contrib.auth.backends.ModelBackend"
    store[HASH_SESSION_KEY] = user.get_session_auth_hash()
    store.create()
    return {"cookie": f"{COOKIE}={store.session_key}"}


def csrf_headers(extra: dict[str, str]) -> dict[str, str]:
    """Django wants the header and the cookie to agree; the value itself is opaque here."""
    token = "0123456789abcdef0123456789abcdef"
    cookie = extra.get("cookie", "")
    return {**extra, "x-csrftoken": token, "cookie": f"{cookie}; csrftoken={token}".strip("; ")}


def request(app, method, path, *, base_url=BASE, headers=None, data=None, csrf=True):
    headers = dict(headers or {})
    if method == "POST" and csrf:
        headers = csrf_headers(headers)

    async def go():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=base_url) as client:
            return await client.request(method, path, headers=headers, data=data)

    return run(go())


def form(**values: object) -> dict[str, object]:
    """A complete submitted form: the browser always posts every checkbox."""
    payload: dict[str, object] = {"sources.strong.enabled": "on"}
    payload["metric"] = METRICS
    payload.update(values)
    return payload


def test_the_page_renders_without_echoing_a_stored_token(tmp_path, monkeypatch):
    store(
        tmp_path,
        {"sources": {"strong": {"url": "https://strong.test", "token": "synthetic-stored-token"}}},
    )
    app, _ = build(tmp_path, monkeypatch)

    response = request(app, "GET", SETTINGS_PATH, headers=session_headers())

    assert response.status_code == 200
    assert "https://strong.test" in response.text
    assert "synthetic-stored-token" not in response.text
    assert "form-action 'self'" in response.headers["content-security-policy"]
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["vary"] == "Cookie"


def test_settings_without_a_cookie_redirects_to_the_login_page(tmp_path, monkeypatch):
    app, _ = build(tmp_path, monkeypatch)
    response = request(app, "GET", SETTINGS_PATH)
    assert response.status_code == 302
    assert response.headers["location"].startswith(LOGIN_PATH)


def test_a_wrong_password_does_not_sign_in_and_the_right_one_redirects(tmp_path, monkeypatch):
    app, _ = build(tmp_path, monkeypatch)
    wrong = request(
        app,
        "POST",
        LOGIN_PATH,
        headers={"origin": BASE},
        data={"username": USER, "password": "wrong-pw"},
    )
    assert wrong.status_code == 200
    assert PASSWORD not in wrong.text
    assert "sessionid=" not in wrong.headers.get("set-cookie", "")

    granted = request(
        app,
        "POST",
        LOGIN_PATH,
        headers={"origin": BASE},
        data={"username": USER, "password": PASSWORD},
    )
    assert granted.status_code == 302
    assert granted.headers["location"] == SETTINGS_PATH
    assert COOKIE in granted.headers["set-cookie"].lower()


def test_the_cookie_opens_settings_and_not_mcp(tmp_path, monkeypatch):
    app, _ = build(tmp_path, monkeypatch)
    assert request(app, "GET", SETTINGS_PATH, headers=session_headers()).status_code == 200
    refused = request(app, "POST", "/mcp", headers=session_headers())
    assert refused.status_code == 401


def test_a_post_without_csrf_is_refused(tmp_path, monkeypatch):
    app, _ = build(tmp_path, monkeypatch)
    response = request(
        app, "POST", SETTINGS_PATH, headers=session_headers(), data=form(), csrf=False
    )
    assert response.status_code == 403
    assert not (tmp_path / "settings.json").exists()


def test_a_head_request_cannot_save_the_settings(tmp_path, monkeypatch):
    """Django exempts HEAD from CSRF, so the view has to refuse it itself."""
    app, _ = build(tmp_path, monkeypatch)
    store(tmp_path, {"sources": {"strong": {"url": "https://strong.test"}}})
    before = (tmp_path / "settings.json").read_text(encoding="utf-8")

    response = request(app, "HEAD", SETTINGS_PATH, headers=session_headers())

    assert response.status_code == 405
    assert (tmp_path / "settings.json").read_text(encoding="utf-8") == before


def test_a_foreign_origin_is_refused(tmp_path, monkeypatch):
    app, _ = build(tmp_path, monkeypatch)
    headers = {**session_headers(), "origin": "https://elsewhere.example.com"}
    response = request(app, "POST", SETTINGS_PATH, headers=headers, data=form())
    assert response.status_code == 403


def test_post_healthz_is_still_405(tmp_path, monkeypatch):
    app, _ = build(tmp_path, monkeypatch)
    assert request(app, "POST", "/healthz").status_code in {403, 405}


def test_the_settings_form_carries_the_csrf_field_a_browser_posts(tmp_path, monkeypatch):
    """The page is hand-built HTML, so the hidden token is emitted by hand as well."""
    app, _ = build(tmp_path, monkeypatch)
    session = session_headers()
    page = request(app, "GET", SETTINGS_PATH, headers=session)
    field = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', page.text)
    assert field is not None
    saved = request(
        app,
        "POST",
        SETTINGS_PATH,
        headers={
            "cookie": f"{session['cookie']}; csrftoken={page.cookies['csrftoken']}",
            "referer": f"{BASE}/settings",
        },
        data={**form(), "csrfmiddlewaretoken": field.group(1)},
        csrf=False,
    )
    assert saved.status_code == 200
    assert "Applied." in saved.text


def test_a_save_is_atomic_and_applied(tmp_path, monkeypatch):
    app, _ = build(tmp_path, monkeypatch)
    response = request(
        app,
        "POST",
        SETTINGS_PATH,
        headers={**session_headers(), "origin": BASE},
        data=form(**{"sources.strong.url": "https://strong.test", "sources.strong.token": "t"}),
    )

    assert response.status_code == 200
    stored = read_settings_file(tmp_path / "settings.json")
    assert stored.sources["strong"].url == "https://strong.test"
    assert list(tmp_path.glob(".settings-*")) == []


def test_a_blank_token_field_keeps_the_stored_token_and_clear_removes_it(tmp_path, monkeypatch):
    store(
        tmp_path,
        {"sources": {"strong": {"url": "https://strong.test", "token": "synthetic-stored-token"}}},
    )
    app, _ = build(tmp_path, monkeypatch)
    headers = {**session_headers(), "origin": BASE}

    kept = request(
        app, "POST", SETTINGS_PATH, headers=headers, data=form(**{"sources.strong.token": ""})
    )
    assert kept.status_code == 200
    assert read_settings_file(tmp_path / "settings.json").sources["strong"].token == (
        "synthetic-stored-token"
    )

    cleared = request(
        app,
        "POST",
        SETTINGS_PATH,
        headers=headers,
        data=form(**{"sources.strong.token.clear": "on"}),
    )
    assert cleared.status_code == 200
    assert read_settings_file(tmp_path / "settings.json").sources["strong"].token is None


def test_an_environment_field_is_read_only_and_offers_no_clear(tmp_path, monkeypatch):
    store(
        tmp_path,
        {"sources": {"strong": {"url": "https://strong.test", "token": "synthetic-stored-token"}}},
    )
    monkeypatch.setenv("STRONG_API_TOKEN", "synthetic-from-the-environment")
    app, _ = build(tmp_path, monkeypatch)

    response = request(app, "GET", SETTINGS_PATH, headers=session_headers())

    assert 'name="sources.strong.token.clear"' not in response.text
    assert 'name="sources.strong.token" value="" readonly' in response.text
    assert "synthetic-from-the-environment" not in response.text


def test_a_save_keeps_the_stored_value_of_an_environment_owned_field(tmp_path, monkeypatch):
    store(
        tmp_path,
        {"sources": {"strong": {"url": "https://strong.test", "token": "synthetic-stored-token"}}},
    )
    monkeypatch.setenv("STRONG_API_TOKEN", "synthetic-from-the-environment")
    app, _ = build(tmp_path, monkeypatch)

    response = request(
        app,
        "POST",
        SETTINGS_PATH,
        headers={**session_headers(), "origin": BASE},
        data=form(**{"sources.strong.token": ""}),
    )

    assert response.status_code == 200
    assert read_settings_file(tmp_path / "settings.json").sources["strong"].token == (
        "synthetic-stored-token"
    )


def test_unticking_a_source_still_saves(tmp_path, monkeypatch):
    store(
        tmp_path,
        {
            "sources": {
                "omron": {"url": "https://omron.test", "token": "synthetic-token"},
                "openwearables": {"url": "https://ow.test", "token": "synthetic-token"},
                "strong": {"url": "https://strong.test", "token": "synthetic-token"},
            }
        },
    )
    app, _ = build(
        tmp_path,
        monkeypatch,
        sources={name: FakeSource(name) for name in ("omron", "openwearables", "strong")},
    )
    # The page preselects body_fat_pct as omron then openwearables, and a select
    # submits its choice whether or not its source is still ticked.
    payload = form(
        **{
            "sources.openwearables.enabled": "on",
            "sources.omron.url": "https://omron.test",
            "priority.body_fat_pct.1": "omron",
            "priority.body_fat_pct.2": "openwearables",
        }
    )

    response = request(
        app, "POST", SETTINGS_PATH, headers={**session_headers(), "origin": BASE}, data=payload
    )

    assert response.status_code == 200
    stored = read_settings_file(tmp_path / "settings.json")
    assert stored.sources["omron"].enabled is False
    assert stored.sources["omron"].url == "https://omron.test"
    assert stored.priority["body_fat_pct"] == ["openwearables"]


def test_a_save_that_cannot_write_reports_it_on_the_page(tmp_path, monkeypatch):
    app, _ = build(tmp_path, monkeypatch)

    def refuse(document, path=None):
        raise OSError("read-only file system")

    monkeypatch.setattr("health_mcp.web.views.save_settings_file", refuse)
    response = request(
        app, "POST", SETTINGS_PATH, headers={**session_headers(), "origin": BASE}, data=form()
    )

    assert response.status_code == 500
    assert "read-only file system" in response.text
    assert 'name="sources.strong.enabled"' in response.text


def test_a_corrupt_settings_file_renders_the_error_instead_of_raising(tmp_path, monkeypatch):
    (tmp_path / "settings.json").write_text("{not json", encoding="utf-8")
    app, _ = build(tmp_path, monkeypatch)

    response = request(app, "GET", SETTINGS_PATH, headers=session_headers())

    assert response.status_code == 500
    assert 'role="alert"' in response.text


def test_a_secure_cookie_is_set_when_the_settings_ask_for_one(tmp_path, monkeypatch):
    """`HEALTH_MCP_TRUSTED_PROXY` (or HEALTH_MCP_SECURE_COOKIES=1) is what marks it Secure."""
    from django.test import override_settings

    app, _ = build(tmp_path, monkeypatch, base_url="http://test")
    with override_settings(SESSION_COOKIE_SECURE=True, CSRF_COOKIE_SECURE=True):
        granted = request(
            app,
            "POST",
            LOGIN_PATH,
            base_url="http://test",
            headers={"origin": "http://test"},
            data={"username": USER, "password": PASSWORD},
        )
    assert granted.status_code == 302
    assert "secure" in granted.headers["set-cookie"].lower()


def test_logout_clears_the_cookie(tmp_path, monkeypatch):
    app, _ = build(tmp_path, monkeypatch)
    response = request(
        app,
        "POST",
        LOGOUT_PATH,
        headers={**session_headers(), "origin": BASE},
    )
    assert response.status_code == 302
    assert response.headers["location"] == LOGIN_PATH
    assert "max-age=0" in response.headers["set-cookie"].lower()


def test_reload_adds_a_source_that_was_never_registered(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HEALTH_MCP_SETTINGS", str(tmp_path / "settings.json"))
    mcp = create_server(make_settings(tmp_path))
    assert "get_lifting_summary" not in tool_names(mcp)
    notify = AsyncMock()
    mcp.notify_tools_changed = notify

    store(
        tmp_path,
        {"sources": {"strong": {"url": "https://strong.test", "token": "synthetic-token"}}},
    )
    out = run(mcp.reload_sources())  # type: ignore[attr-defined]

    assert out["sources"] == ["strong"]
    assert "get_lifting_summary" in tool_names(mcp)
    notify.assert_awaited_once()


def test_reload_removes_a_source_the_file_switches_off(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HEALTH_MCP_SETTINGS", str(tmp_path / "settings.json"))
    store(
        tmp_path,
        {"sources": {"strong": {"url": "https://strong.test", "token": "synthetic-token"}}},
    )
    mcp = create_server(load_settings())
    assert "get_lifting_summary" in tool_names(mcp)

    store(
        tmp_path,
        {
            "sources": {
                "strong": {
                    "url": "https://strong.test",
                    "token": "synthetic-token",
                    "enabled": False,
                }
            }
        },
    )
    out = run(mcp.reload_sources())  # type: ignore[attr-defined]

    assert out["sources"] == []
    assert "get_lifting_summary" not in tool_names(mcp)
    assert "disabled in the settings file" in out["skipped"]["strong"]


def test_reload_returns_a_switched_off_source_its_tools(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HEALTH_MCP_SETTINGS", str(tmp_path / "settings.json"))
    store(
        tmp_path,
        {"sources": {"strong": {"url": "https://strong.test", "token": "synthetic-token"}}},
    )
    mcp = create_server(load_settings())
    assert "get_lifting_summary" in tool_names(mcp)

    for enabled in (False, True):
        store(
            tmp_path,
            {
                "sources": {
                    "strong": {
                        "url": "https://strong.test",
                        "token": "synthetic-token",
                        "enabled": enabled,
                    }
                }
            },
        )
        run(mcp.reload_sources())  # type: ignore[attr-defined]

    assert "get_lifting_summary" in tool_names(mcp)


def test_the_page_is_served_by_a_server_with_no_sources_at_all(tmp_path, monkeypatch):
    settings = prepared(tmp_path, monkeypatch)
    app = create_app(settings)

    assert request(app, "GET", SETTINGS_PATH, headers=session_headers()).status_code == 200


def test_stdio_mode_has_no_settings_route(tmp_path, monkeypatch):
    monkeypatch.setenv("HEALTH_MCP_SETTINGS", str(tmp_path / "settings.json"))
    mcp = create_server(make_settings(tmp_path))
    paths = [getattr(route, "path", "") for route in mcp._additional_http_routes]
    assert SETTINGS_PATH not in paths


def tool_names(mcp) -> list[str]:
    return [tool.name for tool in run(mcp.list_tools())]


@pytest.mark.parametrize("path", [LOGIN_PATH, SETTINGS_PATH])
def test_the_login_and_settings_pages_are_plain_html(tmp_path, monkeypatch, path):
    app, _ = build(tmp_path, monkeypatch)
    headers = session_headers() if path == SETTINGS_PATH else {}
    response = request(app, "GET", path, headers=headers)
    assert response.headers["content-type"].startswith("text/html")


def test_the_root_sends_an_anonymous_visitor_to_the_login_page(tmp_path, monkeypatch):
    app, _ = build(tmp_path, monkeypatch)

    response = request(app, "GET", "/")

    assert response.status_code == 302
    assert response.headers["location"] == LOGIN_PATH
    signed_in = request(app, "GET", "/", headers=session_headers())
    assert signed_in.headers["location"] == SETTINGS_PATH
    assert request(app, "POST", "/").status_code in {403, 405}


def test_the_stylesheet_needs_no_token(tmp_path, monkeypatch):
    app, _ = build(tmp_path, monkeypatch)

    response = request(app, "GET", "/static/app.css")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/css")
    assert "--accent" in response.text


def test_every_control_on_the_page_is_labelled(tmp_path, monkeypatch):
    app, _ = build(tmp_path, monkeypatch)

    page = request(app, "GET", SETTINGS_PATH, headers=session_headers()).text

    for ident in ("src-strong-url", "src-strong-token", "metric-body_weight"):
        assert f'id="{ident}"' in page
        assert f'for="{ident}"' in page


class SlowSource(FakeSource):
    async def status(self) -> dict[str, Any]:
        await asyncio.sleep(1.0)
        return {"ok": True, "source": self.NAME}


def test_a_slow_source_does_not_hold_the_page(tmp_path, monkeypatch):
    """The page is what an operator opens because a source is broken, so it cannot wait."""
    monkeypatch.setattr("health_mcp.web.pages.AVAILABILITY_BUDGET", 0.05)
    app, _ = build(tmp_path, monkeypatch, sources={"records": SlowSource("records")})

    started = time.monotonic()
    response = request(app, "GET", SETTINGS_PATH, headers=session_headers())

    assert response.status_code == 200
    assert time.monotonic() - started < 0.9
    assert "records: unknown" in response.text


def test_a_forged_session_cookie_is_rejected(tmp_path, monkeypatch):
    """Django's session id is a random key looked up in the table, not a signed username."""
    app, _ = build(tmp_path, monkeypatch)
    forged = {"cookie": f"{COOKIE}=forged-session-key"}
    response = request(app, "GET", SETTINGS_PATH, headers=forged)
    assert response.status_code == 302
    assert response.headers["location"].startswith(LOGIN_PATH)


def test_save_renders_post_reload_availability(tmp_path, monkeypatch):
    store(
        tmp_path,
        {"sources": {"omron": {"url": "https://omron.test", "token": "synthetic-token"}}},
    )
    app, _ = build(tmp_path, monkeypatch, sources={"omron": FakeSource("omron")})

    # Disable omron on save: after reload_sources(), the checklist must show not configured,
    # not the stale pre-save "reachable".
    response = request(
        app,
        "POST",
        SETTINGS_PATH,
        headers={**session_headers(), "origin": BASE},
        data=form(**{"sources.omron.url": "https://omron.test"}),
    )

    assert response.status_code == 200
    assert "Applied." in response.text
    assert "omron: not configured" in response.text


def test_an_unreadable_settings_file_renders_an_alert_instead_of_raising(tmp_path, monkeypatch):
    (tmp_path / "settings.json").mkdir()
    app, _ = build(tmp_path, monkeypatch)

    response = request(app, "GET", SETTINGS_PATH, headers=session_headers())

    assert response.status_code == 500
    assert 'role="alert"' in response.text


def test_priority_dropdowns_only_offer_sources_for_that_metric(tmp_path, monkeypatch):
    app, _ = build(tmp_path, monkeypatch)
    response = request(app, "GET", SETTINGS_PATH, headers=session_headers())

    assert response.status_code == 200
    assert 'name="priority.blood_pressure.1"' in response.text
    assert 'name="priority.blood_pressure.3"' not in response.text
    bp_section = response.text.split('name="priority.blood_pressure.1"')[1].split("</select>")[0]
    assert 'value="omron"' in bp_section
    assert 'value="records"' in bp_section
    assert 'value="strong"' not in bp_section
