"""The settings page: session cookie, Origin check, atomic save and live apply.

Every request goes over `https://test`: a `Secure` cookie is never sent back over
`http://`, so the cookie round trip cannot be asserted on a plain base URL.
"""

from __future__ import annotations

import asyncio
import html
import json
import os
import re
import time
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from django.contrib.auth.models import User
from django.db import DatabaseError
from helpers import FakeSource, make_settings, owner

from health_mcp import priority
from health_mcp.asgi import create_app
from health_mcp.config import (
    CONTEXT_BLOCKS,
    SOURCE_DISPLAY,
    SOURCE_FIELDS,
    WRITE_COLLECTIONS,
    SettingsDocument,
    hash_token,
    load_settings,
    read_settings,
    save_settings,
)
from health_mcp.server import create_server
from health_mcp.sources import MODULES, plan_sources
from health_mcp.web import pages
from health_mcp.web.models import SettingsRow, SourceConfig
from health_mcp.web.source_config import get_source_config, set_source_config

# The session row is written here and read in Django's worker thread, so each test commits.
pytestmark = pytest.mark.django_db(transaction=True)

LOGIN_PATH = "/accounts/login/"
LOGOUT_PATH = "/accounts/logout/"
SETTINGS_PATH = "/settings"
TOKENS_PATH = "/tokens"
SOURCES_PATH = "/sources"
COOKIE = "sessionid"

SECRET = "synthetic-settings-key-0123456789abcdef"
TOKEN = "good-token"
USER = "synthetic-user"
PASSWORD = "synthetic-pw"
BASE = "https://test"
# A second valid Fernet key, so a row written under the suite key cannot be opened.
OTHER_KEY = "11x1nQbajnrPI0LIZ0UqDToAnatwT9UKJ7zM3YhR-E8="
CATEGORIES = list(priority.CODES)


def run(coro):
    return asyncio.run(coro)


def account() -> User:
    """The one account these page tests log in as; every row written here is its own."""
    return owner(USER)


def prepared(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HEALTH_MCP_SECRET_KEY", SECRET)
    user = account()
    user.is_superuser = True
    user.is_staff = True
    user.set_password(PASSWORD)
    user.save()
    return make_settings(tmp_path, mcp_bearer_tokens=f"test:{hash_token(TOKEN)}")


def build(tmp_path, monkeypatch, *, sources=None, base_url=BASE):
    settings = prepared(tmp_path, monkeypatch)
    app = create_app(settings, sources=sources or {"strong": FakeSource("strong")})
    return app, base_url


def store(tmp_path, document: dict[str, object]) -> None:
    """The document the pages read, written where they read it: the account's row."""
    save_settings(account(), SettingsDocument.model_validate(document))


def store_token(source: str = "strong", token: str = "synthetic-stored-token") -> None:
    """The only place a source token can come from: the database."""
    set_source_config(account(), source, token=token)


def saved(tmp_path) -> dict[str, object]:
    return SettingsRow.objects.get(user=account()).document


def card_of(page: str, name: str) -> str:
    """One source card's HTML, collapsed or expanded, from its section to its close."""
    marker = f'aria-labelledby="src-{name}">'
    return page.split(marker, 1)[1].split("</section>", 1)[0]


def head(card_html: str) -> str:
    """The card's head row: the toggle, the name and the badge, without the fields."""
    return card_html.split('<div class="card-head">', 1)[1].split("</div>", 1)[0]


def visible_text(fragment: str) -> str:
    """The text a browser shows, with the tags removed."""
    return " ".join(re.sub(r"<[^>]+>", " ", fragment).split())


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


def post_and_follow(app, path, data):
    """POST a form and follow its 303 the way a browser does: (post, landed page)."""
    post = request(app, "POST", path, headers={**session_headers(), "origin": BASE}, data=data)
    if post.status_code != 303:
        return post, post
    return post, request(app, "GET", post.headers["location"], headers=session_headers())


def sources_form(
    source: str = "strong", field: str = "token", **values: object
) -> dict[str, object]:
    """One field of one source card as the browser posts it: its name, that Save, its values."""
    filled: dict[str, object] = {"url": f"https://{source}.test", "token": "synthetic-token"}
    if source == "openwearables":
        filled["user_id"] = "synthetic-user-id"
    return {
        "source": source,
        "field": field,
        f"sources.{source}.enabled": "on",
        **{f"sources.{source}.{key}": value for key, value in filled.items()},
        **values,
    }


def categories_form(**values: object) -> dict[str, object]:
    """A complete settings form: the browser posts every ticked category, rank and box.

    Every context block is ticked too, since a form that posts none is a form that switches
    them all off; `**values` still overrides, so "all off" stays expressible.
    """
    ranks: dict[str, object] = {
        f"priority.{code}.{rank}": source
        for code, order in priority.ORDER.items()
        for rank, source in enumerate(order, start=1)
    }
    return {
        "category": CATEGORIES,
        **ranks,
        "context.block": list(CONTEXT_BLOCKS),
        **values,
    }


def category_box(page: str, code: str) -> str:
    """One category's checkbox tag: its state, and whether it can be ticked at all."""
    return page.split(f'id="category-{code}"', 1)[1].split(">", 1)[0]


def test_the_page_renders_without_echoing_a_stored_token(tmp_path, monkeypatch):
    store(tmp_path, {"sources": {"strong": {"url": "https://strong.test"}}})
    store_token()
    app, _ = build(tmp_path, monkeypatch)

    response = request(app, "GET", f"{SOURCES_PATH}?edit=strong", headers=session_headers())

    assert response.status_code == 200
    assert "https://strong.test" in response.text
    assert "synthetic-stored-token" not in response.text
    assert 'placeholder="set"' in response.text
    assert "form-action 'self'" in response.headers["content-security-policy"]
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["vary"] == "Cookie"


def test_the_priority_editors_render_the_default_orders_with_no_row(tmp_path, monkeypatch):
    """The page is the only editor, so an absent row must offer the orders in effect."""
    app, _ = build(tmp_path, monkeypatch)
    assert SettingsRow.objects.count() == 0

    response = request(app, "GET", SETTINGS_PATH, headers=session_headers())

    assert response.status_code == 200
    for code, order in priority.ORDER.items():
        for rank, source in enumerate(order, start=1):
            block = response.text.split(f'<select id="priority-{code}-{rank}"', 1)[1].split(
                "</select>", 1
            )[0]
            assert f'<option value="{source}" selected>' in block


def test_an_absent_row_renders_every_category_and_the_writes_block(tmp_path, monkeypatch):
    """A category is shown either way; only the ones a live source fills can be ticked."""
    app, _ = build(tmp_path, monkeypatch)

    response = request(app, "GET", SETTINGS_PATH, headers=session_headers())

    for code in CATEGORIES:
        assert f'id="category-{code}"' in response.text
    # Only strong runs here, so the categories the other three would fill cannot be ticked
    # and read clear: a tick would say this account serves what nothing fills.
    assert "disabled" not in category_box(response.text, "lifting")
    assert "checked" in category_box(response.text, "lifting")
    assert "disabled" in category_box(response.text, "body_weight")
    assert "checked" not in category_box(response.text, "body_weight")
    assert 'for="category-labs" title="No source that fills this is available"' in (response.text)
    assert "Allowed writes" in response.text
    # A proposal ignores this list, so the card has to say so where the list is.
    assert "A retraction proposal is a request, not a write" in response.text
    # Beside the grid, not a 16th cell in it: `.checks` is a CSS grid, so a paragraph left
    # inside it renders as one more 17rem column next to the last collection. Both bounds
    # matter — the page carries other hints, so the order alone does not place this one.
    writes = response.text.split('aria-labelledby="writes-h">', 1)[1]
    assert writes.index("</div>") < writes.index('class="hint"') < writes.index("</section>")
    for name in WRITE_COLLECTIONS:
        box = response.text.split(f'id="writes-{name}"', 1)[1].split(">", 1)[0]
        assert "checked" not in box


def test_writes_is_the_boxes_and_nothing_else(tmp_path, monkeypatch):
    """No master switch and no locked collection: each box is a collection, ticked or not."""
    app, _ = build(tmp_path, monkeypatch)

    page = request(app, "GET", SETTINGS_PATH, headers=session_headers()).text

    assert 'name="writes.enabled"' not in page
    assert "disabled" not in page.split('id="writes-memory"', 1)[1].split(">", 1)[0]


def test_a_writes_save_reaches_the_document(tmp_path, monkeypatch):
    """Ticking a box is what allows a write, so the list is the whole document block."""
    app, _ = build(tmp_path, monkeypatch)

    post, _ = post_and_follow(
        app,
        SETTINGS_PATH,
        categories_form(**{"writes.collection": ["memory", "checkins", "notes"]}),
    )

    assert post.status_code == 303
    assert read_settings(account()).writes.collections == ["checkins", "notes", "memory"]
    assert load_settings(account()).writes_enabled() is True


def test_the_context_card_renders_every_block_ticked(tmp_path, monkeypatch):
    """A read cannot lose data, so an install that never touched the card serves everything."""
    app, _ = build(tmp_path, monkeypatch)

    page = request(app, "GET", SETTINGS_PATH, headers=session_headers()).text

    assert page.count('name="context.block"') == len(CONTEXT_BLOCKS)
    for name in CONTEXT_BLOCKS:
        box = page.split(f'id="context-{name}"', 1)[1].split(">", 1)[0]
        assert "checked" in box


def test_a_stored_switch_shows_clear_on_the_page(tmp_path, monkeypatch):
    """The card reads the document, so a block switched off comes back unticked."""
    store(tmp_path, {"context": {"disabled": ["memory"]}})
    app, _ = build(tmp_path, monkeypatch)

    page = request(app, "GET", SETTINGS_PATH, headers=session_headers()).text

    assert "checked" not in page.split('id="context-memory"', 1)[1].split(">", 1)[0]
    assert "checked" in page.split('id="context-checkins"', 1)[1].split(">", 1)[0]


def test_a_context_save_reaches_the_document(tmp_path, monkeypatch):
    app, _ = build(tmp_path, monkeypatch)
    ticked = [name for name in CONTEXT_BLOCKS if name != "memory"]

    post, _ = post_and_follow(app, SETTINGS_PATH, categories_form(**{"context.block": ticked}))

    assert post.status_code == 303
    assert read_settings(account()).context.disabled == ["memory"]


def test_a_block_both_ticked_for_writing_and_unticked_for_reading_is_refused(tmp_path, monkeypatch):
    """Writing what cannot be read back is the one combination the document refuses."""
    app, _ = build(tmp_path, monkeypatch)
    form = categories_form(
        **{
            "context.block": [name for name in CONTEXT_BLOCKS if name != "memory"],
            "writes.collection": ["memory"],
        }
    )

    post = request(
        app,
        "POST",
        SETTINGS_PATH,
        headers={**session_headers(), "origin": BASE},
        data=form,
    )

    assert post.status_code == 400
    assert "context.disabled" in post.text
    assert "writes.collections" in post.text
    # The notice sits above the one form, and no card lost its inputs.
    assert post.text.index('role="alert"') < post.text.index('class="stack"')
    assert post.text.count('name="context.block"') == len(CONTEXT_BLOCKS)


def test_the_five_sections_render_in_order_and_every_jump_link_lands(tmp_path, monkeypatch):
    app, _ = build(tmp_path, monkeypatch)

    page = request(app, "GET", SETTINGS_PATH, headers=session_headers()).text

    headings = ("categories-h", "context-h", "priority-h", "tz-h", "writes-h")
    positions = [page.index(f'id="{name}"') for name in headings]
    assert positions == sorted(positions)
    # Every jump link lands on one of those five headings, and the day is editable there.
    assert re.findall(r'href="#([^"]+)"', page) == list(headings)
    assert 'id="tz" name="tz"' in page


def test_one_save_still_submits_every_card(tmp_path, monkeypatch):
    app, _ = build(tmp_path, monkeypatch)

    page = request(app, "GET", SETTINGS_PATH, headers=session_headers()).text
    form = page.split('<form class="stack"', 1)[1].split("</form>", 1)[0]

    assert page.count('<form class="stack"') == 1
    assert 'name="category"' in form
    assert 'name="context.block"' in form
    assert 'name="writes.collection"' in form
    assert 'name="priority.body_weight.1"' in form


def test_clearing_every_box_turns_writes_off(tmp_path, monkeypatch):
    store(tmp_path, {"writes": {"collections": ["memory", "notes"]}})
    app, _ = build(tmp_path, monkeypatch)

    post, _ = post_and_follow(app, SETTINGS_PATH, categories_form())

    assert post.status_code == 303
    assert read_settings(account()).writes.collections == []
    assert load_settings(account()).writes_enabled() is False


@pytest.mark.parametrize("path", [SETTINGS_PATH, SOURCES_PATH])
def test_settings_without_a_cookie_redirects_to_the_login_page(tmp_path, monkeypatch, path):
    app, _ = build(tmp_path, monkeypatch)
    response = request(app, "GET", path)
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


@pytest.mark.parametrize("path", [SETTINGS_PATH, SOURCES_PATH])
def test_a_post_without_csrf_is_refused(tmp_path, monkeypatch, path):
    app, _ = build(tmp_path, monkeypatch)
    response = request(app, "POST", path, headers=session_headers(), data={}, csrf=False)
    assert response.status_code == 403
    assert not (tmp_path / "settings.json").exists()


def test_a_head_request_cannot_save_the_settings(tmp_path, monkeypatch):
    """Django exempts HEAD from CSRF, so the view has to refuse it itself."""
    app, _ = build(tmp_path, monkeypatch)
    store(tmp_path, {"sources": {"strong": {"url": "https://strong.test"}}})
    before = saved(tmp_path)

    response = request(app, "HEAD", SETTINGS_PATH, headers=session_headers())

    assert response.status_code == 405
    assert saved(tmp_path) == before


def test_a_foreign_origin_is_refused(tmp_path, monkeypatch):
    app, _ = build(tmp_path, monkeypatch)
    headers = {**session_headers(), "origin": "https://elsewhere.example.com"}
    response = request(app, "POST", SETTINGS_PATH, headers=headers, data=categories_form())
    assert response.status_code == 403


def test_post_healthz_is_still_405(tmp_path, monkeypatch):
    app, _ = build(tmp_path, monkeypatch)
    assert request(app, "POST", "/healthz").status_code in {403, 405}


@pytest.mark.parametrize(
    ("path", "payload"),
    [(SETTINGS_PATH, categories_form()), (SOURCES_PATH, sources_form())],
)
def test_the_settings_form_carries_the_csrf_field_a_browser_posts(
    tmp_path, monkeypatch, path, payload
):
    """The page is hand-built HTML, so the hidden token is emitted by hand as well."""
    app, _ = build(tmp_path, monkeypatch)
    session = session_headers()
    page = request(app, "GET", path, headers=session)
    field = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', page.text)
    assert field is not None
    saved = request(
        app,
        "POST",
        path,
        headers={
            "cookie": f"{session['cookie']}; csrftoken={page.cookies['csrftoken']}",
            "referer": f"{BASE}{path}",
        },
        data={**payload, "csrfmiddlewaretoken": field.group(1)},
        csrf=False,
    )
    assert saved.status_code == 303
    landed = request(app, "GET", saved.headers["location"], headers=session)
    assert "Applied." in landed.text


def test_a_save_is_atomic_and_applied(tmp_path, monkeypatch):
    app, _ = build(tmp_path, monkeypatch)
    post, response = post_and_follow(
        app,
        SOURCES_PATH,
        sources_form("strong", field="url"),
    )

    assert post.status_code == 303
    stored = read_settings(account())
    assert stored.sources["strong"].url == "https://strong.test"
    assert list(tmp_path.glob(".settings-*")) == []


def test_a_blank_token_field_keeps_the_stored_token_and_clear_removes_it(tmp_path, monkeypatch):
    store(tmp_path, {"sources": {"strong": {"url": "https://strong.test"}}})
    store_token()
    app, _ = build(tmp_path, monkeypatch)
    headers = {**session_headers(), "origin": BASE}

    kept = request(
        app,
        "POST",
        SOURCES_PATH,
        headers=headers,
        data=sources_form(**{"sources.strong.token": ""}),
    )
    assert kept.status_code == 303
    assert SourceConfig.objects.get(user=account(), name="strong").token == "synthetic-stored-token"

    refused = request(
        app,
        "POST",
        SOURCES_PATH,
        headers=headers,
        data={
            "source": "strong",
            "field": "token",
            "sources.strong.token.clear": "on",
        },
    )
    assert refused.status_code == 400
    assert "strong needs Token before it can be enabled" in refused.text
    assert SourceConfig.objects.get(user=account(), name="strong").has_token is True

    request(
        app,
        "POST",
        SOURCES_PATH,
        headers=headers,
        data={"source": "strong", "field": "enabled"},
    )
    cleared = request(
        app,
        "POST",
        SOURCES_PATH,
        headers=headers,
        data={"source": "strong", "field": "token", "sources.strong.token.clear": "on"},
    )
    assert cleared.status_code == 303
    assert SourceConfig.objects.get(user=account(), name="strong").has_token is False
    assert saved(tmp_path)["sources"]["strong"]["enabled"] is False


def test_one_field_saves_alone(tmp_path, monkeypatch):
    """The form carries every field, but only the Save that was pressed writes one."""
    store(tmp_path, {"sources": {"strong": {"url": "https://strong.test"}}})
    store_token("strong", "synthetic-token")
    app, _ = build(tmp_path, monkeypatch)

    post, response = post_and_follow(
        app,
        SOURCES_PATH,
        sources_form(
            field="url",
            **{
                "sources.strong.url": "https://moved.test",
                "sources.strong.token": "synthetic-typed-elsewhere",
            },
        ),
    )

    assert post.status_code == 303
    stored = read_settings(account()).sources["strong"]
    assert stored.url == "https://moved.test"
    assert stored.enabled is True
    assert SourceConfig.objects.get(user=account(), name="strong").token == "synthetic-token"


def test_unticking_a_source_still_saves(tmp_path, monkeypatch):
    store(
        tmp_path,
        {
            "sources": {
                "omron": {"url": "https://omron.test"},
                "openwearables": {"url": "https://ow.test"},
                "strong": {"url": "https://strong.test"},
            },
            "priority": {"body_fat_pct": ["omron", "openwearables"]},
        },
    )
    for name in ("omron", "openwearables", "strong"):
        store_token(name)
    app, _ = build(
        tmp_path,
        monkeypatch,
        sources={name: FakeSource(name) for name in ("omron", "openwearables", "strong")},
    )
    # One card's Enabled box saves on its own; the priority order is pruned where it
    # named omron only.
    payload = {"source": "omron", "field": "enabled"}

    response = request(
        app, "POST", SOURCES_PATH, headers={**session_headers(), "origin": BASE}, data=payload
    )

    assert response.status_code == 303
    stored = read_settings(account())
    assert stored.sources["omron"].enabled is False
    assert stored.sources["omron"].url == "https://omron.test"
    assert stored.sources["openwearables"].url == "https://ow.test"
    assert stored.sources["strong"].url == "https://strong.test"
    assert stored.priority["body_fat_pct"] == ["openwearables"]


def test_enabling_a_source_without_its_token_is_refused(tmp_path, monkeypatch):
    store(tmp_path, {"sources": {"omron": {"url": "https://omron.test", "enabled": False}}})
    app, _ = build(tmp_path, monkeypatch)

    post, response = post_and_follow(
        app,
        SOURCES_PATH,
        {"source": "omron", "field": "enabled", "sources.omron.enabled": "on"},
    )

    assert response.status_code == 400
    assert "omron needs Token before it can be enabled" in response.text
    assert read_settings(account()).sources["omron"].enabled is False


def test_a_save_that_names_no_source_is_refused(tmp_path, monkeypatch):
    app, _ = build(tmp_path, monkeypatch)

    response = request(
        app, "POST", SOURCES_PATH, headers={**session_headers(), "origin": BASE}, data={}
    )

    assert response.status_code == 400
    assert "Unknown source" in response.text


def test_a_save_that_names_no_field_is_refused(tmp_path, monkeypatch):
    app, _ = build(tmp_path, monkeypatch)

    post, response = post_and_follow(
        app,
        SOURCES_PATH,
        {"source": "strong", "sources.strong.url": "https://strong.test"},
    )

    assert response.status_code == 400
    assert "Unknown field" in response.text
    assert not (tmp_path / "settings.json").exists()


def test_a_collapsed_card_shows_only_its_head_row_and_an_edit_link(tmp_path, monkeypatch):
    """Every card rests collapsed: no form, no fields, no checkbox — name, state, Edit."""
    app, _ = build(tmp_path, monkeypatch)

    page = request(app, "GET", SOURCES_PATH, headers=session_headers()).text

    for name in SOURCE_FIELDS:
        card = card_of(page, name)
        assert "<form" not in card
        assert "source-fields" not in card
        assert "Save" not in card
        assert f'<a class="action" href="/sources?edit={name}">Edit</a>' in card
    assert page.count("?edit=") == len(SOURCE_FIELDS)


def test_the_edit_parameter_expands_exactly_that_card(tmp_path, monkeypatch):
    app, _ = build(tmp_path, monkeypatch)

    page = request(app, "GET", f"{SOURCES_PATH}?edit=omron", headers=session_headers()).text

    opened = card_of(page, "omron")
    assert '<form class="source-form" method="post" action="/sources?edit=omron">' in opened
    assert 'id="src-omron-url"' in opened
    assert '<button class="primary" type="submit">Save</button>' in opened
    assert '<a class="action" href="/sources">Cancel</a>' in opened
    for name in ("openwearables", "strong", "records"):
        assert "<form" not in card_of(page, name)


def test_an_unknown_edit_parameter_renders_the_page_collapsed(tmp_path, monkeypatch):
    app, _ = build(tmp_path, monkeypatch)

    response = request(app, "GET", f"{SOURCES_PATH}?edit=hevy", headers=session_headers())

    assert response.status_code == 200
    for name in SOURCE_FIELDS:
        assert "<form" not in card_of(response.text, name)


def test_an_expanded_card_offers_the_enable_control_the_fields_and_the_actions(
    tmp_path, monkeypatch
):
    app, _ = build(tmp_path, monkeypatch)

    page = request(app, "GET", f"{SOURCES_PATH}?edit=strong", headers=session_headers()).text

    assert '<section class="card source-card expanded" aria-labelledby="src-strong">' in page
    card = card_of(page, "strong")
    box = re.search(r'<input id="src-strong-enabled"[^>]*>', card)
    assert box is not None
    # The box shows the document's switch, and a document that never named this source
    # leaves it on, so the one save that fills the fields also enables it.
    assert "checked" in box.group(0)
    assert "disabled" not in box.group(0)
    assert '</a></p><label class="check" for="src-strong-enabled">' in card
    assert ">not configured<" in card
    assert 'name="sources.strong.url" value=""' in card
    assert 'placeholder="not set"' in card
    assert '<div class="source-fields" id="src-strong-fields">' in card


def test_a_configured_card_shows_its_values_and_a_ticked_enable_box(tmp_path, monkeypatch):
    store(tmp_path, {"sources": {"strong": {"url": "https://strong.test"}}})
    store_token()
    app, _ = build(tmp_path, monkeypatch)

    page = request(app, "GET", f"{SOURCES_PATH}?edit=strong", headers=session_headers()).text

    card = card_of(page, "strong")
    box = re.search(r'<input id="src-strong-enabled"[^>]*>', card)
    assert box is not None
    assert "checked" in box.group(0)
    assert '<div class="source-fields" id="src-strong-fields">' in card
    assert 'class="badge off"' not in card
    assert 'name="sources.strong.url" value="https://strong.test"' in card
    assert 'placeholder="set"' in card


def test_a_source_configured_only_by_the_environment_is_not_configured(tmp_path, monkeypatch):
    """The environment no longer configures a source: the page is the only place."""
    monkeypatch.setenv("STRONG_API_URL", "https://strong.test")
    monkeypatch.setenv("STRONG_API_TOKEN", "synthetic-env-token")
    app, _ = build(tmp_path, monkeypatch)

    page = request(app, "GET", SOURCES_PATH, headers=session_headers()).text
    assert ">not configured<" in card_of(page, "strong")
    assert "source-fields" not in page
    assert "strong" not in plan_sources(load_settings(account())).names

    opened = request(app, "GET", f"{SOURCES_PATH}?edit=strong", headers=session_headers()).text
    box = re.search(r'<input id="src-strong-enabled"[^>]*>', card_of(opened, "strong"))
    assert box is not None
    assert "checked" in box.group(0)


def test_re_entering_a_token_keeps_the_switch_the_document_already_holds(tmp_path, monkeypatch):
    """The box shows the document's intent, so a save cannot silently switch a source off."""
    store(tmp_path, {"sources": {"strong": {"url": "https://strong.test", "enabled": True}}})
    app, _ = build(tmp_path, monkeypatch)

    opened = request(app, "GET", f"{SOURCES_PATH}?edit=strong", headers=session_headers()).text
    box = re.search(r'<input id="src-strong-enabled"[^>]*>', card_of(opened, "strong"))
    assert box is not None
    assert "checked" in box.group(0)

    post, landed = post_and_follow(
        app, SOURCES_PATH, sources_form(**{"sources.strong.token": "synthetic-typed-token"})
    )
    assert post.status_code == 303
    assert "Applied." in landed.text
    stored = read_settings(account())
    assert stored.sources["strong"].enabled is True
    assert stored.priority == SettingsDocument().priority
    assert get_source_config(account(), "strong").token == "synthetic-typed-token"


def test_a_source_entered_on_the_page_runs_with_no_environment(tmp_path, monkeypatch):
    for name in ("STRONG_API_URL", "STRONG_API_TOKEN", "OW_API_KEY", "OW_USER_ID", "OW_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    store(tmp_path, {"sources": {"strong": {"url": "https://strong.test"}}})
    store_token()
    app, _ = build(tmp_path, monkeypatch)

    assert "strong" in plan_sources(load_settings(account())).names
    page = request(app, "GET", f"{SOURCES_PATH}?edit=strong", headers=session_headers()).text
    card = card_of(page, "strong")
    box = re.search(r'<input id="src-strong-enabled"[^>]*>', card)
    assert box is not None and "checked" in box.group(0)
    assert '<div class="source-fields" id="src-strong-fields">' in card


def test_an_empty_card_is_ticked_filled_and_enabled_in_one_save(tmp_path, monkeypatch):
    app, _ = build(tmp_path, monkeypatch)

    post, response = post_and_follow(
        app,
        SOURCES_PATH,
        {
            "source": "strong",
            "field": "all",
            "sources.strong.enabled": "on",
            "sources.strong.url": "https://strong.test",
            "sources.strong.token": "synthetic-token",
        },
    )

    assert post.status_code == 303
    entry = read_settings(account()).sources["strong"]
    assert entry.enabled is True
    assert entry.url == "https://strong.test"
    row = get_source_config(account(), "strong")
    assert row is not None and row.has_token
    assert "strong" in plan_sources(load_settings(account())).names


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ({"ok": False, "error": "connection refused"}, "unreachable"),
        ({"ok": False}, "unknown"),
        ({"ok": None}, "unknown"),
        ({}, "unknown"),
        ("not a mapping", "unknown"),
        ({"ok": True}, "reachable"),
        ({"ok": True, "metric_codes": 12}, "reachable"),
        ({"ok": True, "metric_registry": {"codes": 7}}, "reachable"),
        ({"ok": True, "metric_codes": 16, "metric_registry": {"codes": 7}}, "reachable"),
    ],
)
def test_the_badge_reads_reachable_unreachable_or_unknown_and_nothing_else(status, expected):
    assert pages._availability_note(status) == expected


def test_an_omron_shaped_and_a_strong_shaped_status_read_the_same():
    """One source probing a registry route must not give it a different badge."""
    assert pages._availability_note({"ok": True, "metric_codes": 16}) == "reachable"
    assert pages._availability_note({"ok": True, "source": "strong"}) == "reachable"
    assert pages._availability_note(
        {"ok": True, "metric_registry": {"available": True, "codes": 7}}
    ) == pages._availability_note({"ok": True})


def test_the_card_badge_shows_the_reading_it_was_given(tmp_path, monkeypatch):
    store(tmp_path, {"sources": {"strong": {"url": "https://strong.test"}}})
    store_token()
    document = read_settings(account())

    unreachable = pages.sources_form(
        document, {"strong": "unreachable"}, "synthetic-csrf", account()
    )
    card = card_of(unreachable, "strong")
    assert ">unreachable<" in card

    silent = pages.sources_form(document, {}, "synthetic-csrf", account())
    card = card_of(silent, "strong")
    assert ">unknown<" in card


def test_a_save_from_the_expanded_card_comes_back_collapsed(tmp_path, monkeypatch):
    """The owner's complaint: the form must close, even for a source that is now complete."""
    store(tmp_path, {"sources": {"strong": {"url": "https://strong.test"}}})
    store_token("strong", "synthetic-token")
    app, _ = build(tmp_path, monkeypatch)

    post, response = post_and_follow(
        app,
        f"{SOURCES_PATH}?edit=strong",
        {
            "source": "strong",
            "field": "all",
            "sources.strong.enabled": "on",
            "sources.strong.url": "https://strong.test",
        },
    )

    assert post.status_code == 303
    assert "Applied." in response.text
    card = card_of(response.text, "strong")
    assert "<form" not in card
    assert "source-fields" not in card
    assert '<a class="action" href="/sources?edit=strong">Edit</a>' in card
    assert read_settings(account()).sources["strong"].url == "https://strong.test"
    assert "strong" in plan_sources(load_settings(account())).names


def test_switching_a_source_off_through_the_expanded_form_works(tmp_path, monkeypatch):
    store(tmp_path, {"sources": {"strong": {"url": "https://strong.test"}}})
    store_token("strong", "synthetic-token")
    app, _ = build(tmp_path, monkeypatch)
    assert "strong" in plan_sources(load_settings(account())).names

    post, response = post_and_follow(
        app,
        f"{SOURCES_PATH}?edit=strong",
        {"source": "strong", "field": "all", "sources.strong.url": "https://strong.test"},
    )

    assert post.status_code == 303
    assert "Applied." in response.text
    assert read_settings(account()).sources["strong"].enabled is False
    assert "strong" not in plan_sources(load_settings(account())).names
    assert 'class="badge off">off<' in card_of(response.text, "strong")


def test_a_refused_save_keeps_the_card_open(tmp_path, monkeypatch):
    app, _ = build(tmp_path, monkeypatch)

    post, response = post_and_follow(
        app,
        f"{SOURCES_PATH}?edit=strong",
        {
            "source": "strong",
            "field": "all",
            "sources.strong.enabled": "on",
            "sources.strong.url": "https://strong.test",
        },
    )

    assert response.status_code == 400
    assert "strong needs Token before it can be enabled" in response.text
    assert 'id="src-strong-url"' in card_of(response.text, "strong")


def test_clearing_a_stored_token_from_the_expanded_card(tmp_path, monkeypatch):
    store(tmp_path, {"sources": {"strong": {"url": "https://strong.test"}}})
    store_token("strong", "synthetic-token")
    app, _ = build(tmp_path, monkeypatch)

    opened = request(app, "GET", f"{SOURCES_PATH}?edit=strong", headers=session_headers()).text
    assert "Clear the stored token" in card_of(opened, "strong")

    post, response = post_and_follow(
        app,
        f"{SOURCES_PATH}?edit=strong",
        {
            "source": "strong",
            "field": "all",
            "sources.strong.url": "https://strong.test",
            "sources.strong.token.clear": "on",
        },
    )

    assert post.status_code == 303
    row = get_source_config(account(), "strong")
    assert row is not None and row.has_token is False
    assert read_settings(account()).sources["strong"].url == "https://strong.test"


@pytest.mark.parametrize("name", list(SOURCE_FIELDS))
def test_each_card_head_names_the_source_as_plain_text(tmp_path, monkeypatch, name):
    """The name is text, not a link: the only link in the head is Edit."""
    app, _ = build(tmp_path, monkeypatch)

    page = request(app, "GET", SOURCES_PATH, headers=session_headers()).text

    label, home = SOURCE_DISPLAY[name]
    card = card_of(page, name)
    assert f'<h3 id="src-{name}">{html.escape(label)}</h3>' in card
    assert head(card).count("<a ") == 1
    assert ">Edit</a>" in head(card)
    assert html.escape(home) not in head(card)
    assert visible_text(head(card)).count(label) == 1
    assert visible_text(page).count(label) == 1
    assert "Enable " not in page
    if name not in label.lower():
        assert name not in visible_text(head(card)).lower()


@pytest.mark.parametrize("name", list(SOURCE_FIELDS))
def test_the_expanded_card_links_to_its_project_as_reference(tmp_path, monkeypatch, name):
    app, _ = build(tmp_path, monkeypatch)

    page = request(app, "GET", f"{SOURCES_PATH}?edit={name}", headers=session_headers()).text

    label, home = SOURCE_DISPLAY[name]
    card = card_of(page, name)
    assert (
        f'<a class="action" href="{html.escape(home)}" target="_blank" '
        f'rel="noopener noreferrer">Project page</a>'
    ) in card
    assert "Project page" in visible_text(card)


@pytest.mark.parametrize("name", list(SOURCE_FIELDS))
def test_a_collapsed_card_carries_no_fields_and_no_save(tmp_path, monkeypatch, name):
    """Nothing but the head row: the form is not rendered until Edit opens the card."""
    app, _ = build(tmp_path, monkeypatch)

    page = request(app, "GET", SOURCES_PATH, headers=session_headers()).text

    card = card_of(page, name)
    for absent in ("<form", "<input", "source-fields", "Save", "Enabled"):
        assert absent not in card
    assert "cache_ttl" not in page
    assert 'type="number"' not in page


def test_a_successful_save_answers_a_redirect_and_no_page(tmp_path, monkeypatch):
    """PRG: the POST answers 303 with no body, so a refresh cannot resubmit the form."""
    app, _ = build(tmp_path, monkeypatch)

    post, landed = post_and_follow(
        app,
        SOURCES_PATH,
        {"source": "strong", "field": "all", "sources.strong.url": "https://strong.test"},
    )

    assert post.status_code == 303
    assert post.headers["location"] == f"{SOURCES_PATH}?saved=strong"
    assert "<form" not in post.text
    assert "Applied." in landed.text
    assert "<form" not in card_of(landed.text, "strong")


def test_the_settings_save_carries_its_own_marker(tmp_path, monkeypatch):
    app, _ = build(tmp_path, monkeypatch)

    post, landed = post_and_follow(app, SETTINGS_PATH, categories_form())

    assert post.status_code == 303
    assert post.headers["location"] == f"{SETTINGS_PATH}?saved=settings"
    assert "Applied." in landed.text


def test_refreshing_the_confirmation_get_changes_nothing(tmp_path, monkeypatch):
    """The GET the redirect lands on is a plain read: a refresh must not save again."""
    app, _ = build(tmp_path, monkeypatch)

    post, landed = post_and_follow(
        app,
        SOURCES_PATH,
        {"source": "strong", "field": "all", "sources.strong.url": "https://strong.test"},
    )
    assert post.status_code == 303
    before = read_settings(account())

    again = request(
        app, "GET", landed.request.url.path + "?saved=strong", headers=session_headers()
    )

    assert again.status_code == 200
    assert read_settings(account()) == before
    assert SettingsRow.objects.get(user=account()).document == before.model_dump(mode="json")


def test_an_unknown_saved_marker_renders_no_notice(tmp_path, monkeypatch):
    app, _ = build(tmp_path, monkeypatch)
    session = session_headers()

    for path in (
        f"{SOURCES_PATH}?saved=hevy",
        f"{SETTINGS_PATH}?saved=hevy",
        f"{SOURCES_PATH}?saved=",
    ):
        page = request(app, "GET", path, headers=session)
        assert page.status_code == 200
        assert "Applied." not in page.text


def test_a_new_token_is_shown_once_through_the_redirect(tmp_path, monkeypatch):
    app, _ = build(tmp_path, monkeypatch)
    session = session_headers()

    post = request(
        app,
        "POST",
        TOKENS_PATH,
        headers={**session, "origin": BASE},
        data={"action": "create", "name": "synthetic-client", "days": ""},
    )

    assert post.status_code == 303
    assert post.headers["location"] == TOKENS_PATH
    landed = request(app, "GET", TOKENS_PATH, headers=session)
    card = landed.text.split('<section class="card secret">', 1)[1].split("</section>", 1)[0]
    secret = re.search(r"<code>([^<]+)</code>", card)
    assert secret is not None
    assert "Created synthetic-client." in landed.text

    refreshed = request(app, "GET", TOKENS_PATH, headers=session)
    assert secret.group(1) not in refreshed.text
    assert "Created synthetic-client." not in refreshed.text
    assert "synthetic-client" in refreshed.text

    revoked = request(
        app,
        "POST",
        TOKENS_PATH,
        headers={**session, "origin": BASE},
        data={"action": "revoke", "name": "synthetic-client"},
    )
    assert revoked.status_code == 303
    after = request(app, "GET", TOKENS_PATH, headers=session)
    assert "Revoked synthetic-client." in after.text
    assert '<section class="card secret">' not in after.text


def test_a_source_needs_the_fields_its_own_module_needs(tmp_path):
    filled = {
        "omron": {"omron_api_url": "https://omron.test", "omron_api_token": "synthetic-token"},
        "openwearables": {
            "ow_base_url": "https://ow.test",
            "ow_api_key": "synthetic-key",
            "ow_user_id": "synthetic-user",
        },
        "strong": {"strong_api_url": "https://strong.test", "strong_api_token": "synthetic-token"},
        "records": {
            "records_api_url": "https://records.test",
            "records_api_token": "synthetic-token",
        },
    }
    for spec in MODULES:
        assert spec.configured(make_settings(tmp_path, **filled[spec.name])) is True
        for key in pages.REQUIRED_FIELDS[spec.name]:
            without = {**filled[spec.name], SOURCE_FIELDS[spec.name][key]: None}
            assert spec.configured(make_settings(tmp_path, **without)) is False, (
                f"{spec.name} runs without its {key}"
            )


def test_a_save_that_cannot_write_reports_it_on_the_page(tmp_path, monkeypatch):
    app, _ = build(tmp_path, monkeypatch)

    def refuse(user, document):
        raise DatabaseError("database is locked")

    monkeypatch.setattr("health_mcp.web.views.save_settings", refuse)
    post, response = post_and_follow(
        app,
        SETTINGS_PATH,
        categories_form(),
    )

    assert response.status_code == 500
    assert "database is locked" in response.text
    assert 'name="category"' in response.text


@pytest.mark.parametrize("path", [SETTINGS_PATH, SOURCES_PATH])
def test_a_row_that_no_longer_validates_renders_the_error_instead_of_raising(
    tmp_path, monkeypatch, path
):
    """A hand-edited row is the one way the document can arrive unvalidated."""
    SettingsRow.objects.create(
        user=account(), document={"sources": {"hevy": {"url": "https://hevy.test"}}}
    )
    app, _ = build(tmp_path, monkeypatch)

    response = request(app, "GET", path, headers=session_headers())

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

    store(tmp_path, {"sources": {"strong": {"url": "https://strong.test"}}})
    store_token("strong", "synthetic-token")
    out = run(mcp.reload_sources(account()))  # type: ignore[attr-defined]

    assert out["sources"] == ["strong"]
    assert "get_lifting_summary" in tool_names(mcp)
    notify.assert_awaited_once()


def test_reload_removes_a_source_the_file_switches_off(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HEALTH_MCP_SETTINGS", str(tmp_path / "settings.json"))
    store(tmp_path, {"sources": {"strong": {"url": "https://strong.test"}}})
    store_token("strong", "synthetic-token")
    mcp = create_server(load_settings(account()))
    assert "get_lifting_summary" in tool_names(mcp)

    store(
        tmp_path,
        {"sources": {"strong": {"url": "https://strong.test", "enabled": False}}},
    )
    out = run(mcp.reload_sources(account()))  # type: ignore[attr-defined]

    assert out["sources"] == []
    assert "get_lifting_summary" not in tool_names(mcp)
    assert "turned off on the sources page" in out["skipped"]["strong"]


def test_reload_returns_a_switched_off_source_its_tools(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HEALTH_MCP_SETTINGS", str(tmp_path / "settings.json"))
    store(tmp_path, {"sources": {"strong": {"url": "https://strong.test"}}})
    store_token("strong", "synthetic-token")
    mcp = create_server(load_settings(account()))
    assert "get_lifting_summary" in tool_names(mcp)

    for enabled in (False, True):
        store(
            tmp_path,
            {"sources": {"strong": {"url": "https://strong.test", "enabled": enabled}}},
        )
        run(mcp.reload_sources(account()))  # type: ignore[attr-defined]

    assert "get_lifting_summary" in tool_names(mcp)


@pytest.mark.parametrize("path", [SETTINGS_PATH, SOURCES_PATH])
def test_the_page_is_served_by_a_server_with_no_sources_at_all(tmp_path, monkeypatch, path):
    settings = prepared(tmp_path, monkeypatch)
    app = create_app(settings)

    assert request(app, "GET", path, headers=session_headers()).status_code == 200


def test_stdio_mode_has_no_settings_route(tmp_path, monkeypatch):
    monkeypatch.setenv("HEALTH_MCP_SETTINGS", str(tmp_path / "settings.json"))
    mcp = create_server(make_settings(tmp_path))
    paths = [getattr(route, "path", "") for route in mcp._additional_http_routes]
    assert SETTINGS_PATH not in paths and SOURCES_PATH not in paths


def tool_names(mcp) -> list[str]:
    return [tool.name for tool in run(mcp.list_tools())]


@pytest.mark.parametrize("path", [LOGIN_PATH, SETTINGS_PATH, SOURCES_PATH])
def test_the_login_and_settings_pages_are_plain_html(tmp_path, monkeypatch, path):
    app, _ = build(tmp_path, monkeypatch)
    headers = {} if path == LOGIN_PATH else session_headers()
    response = request(app, "GET", path, headers=headers)
    assert response.headers["content-type"].startswith("text/html")
    # A tag that ends twice leaves a stray ">" as text at the top of the body.
    assert '%3C/svg%3E">\n' in response.text
    assert '%3C/svg%3E">>' not in response.text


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
    session = session_headers()

    sources = request(app, "GET", f"{SOURCES_PATH}?edit=strong", headers=session).text
    for ident in ("src-strong-url", "src-strong-token", "src-strong-enabled"):
        assert f'id="{ident}"' in sources
        assert f'for="{ident}"' in sources

    settings = request(app, "GET", SETTINGS_PATH, headers=session).text
    for ident in ("category-body_weight", "category-sleep"):
        assert f'id="{ident}"' in settings
        assert f'for="{ident}"' in settings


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
    # The reading timed out, so the page says nothing about what can run instead of
    # switching a category off on a guess.
    assert "disabled" not in category_box(response.text, "labs")


def test_a_forged_session_cookie_is_rejected(tmp_path, monkeypatch):
    """Django's session id is a random key looked up in the table, not a signed username."""
    app, _ = build(tmp_path, monkeypatch)
    forged = {"cookie": f"{COOKIE}=forged-session-key"}
    response = request(app, "GET", SETTINGS_PATH, headers=forged)
    assert response.status_code == 302
    assert response.headers["location"].startswith(LOGIN_PATH)


def test_save_renders_post_reload_availability(tmp_path, monkeypatch):
    store(tmp_path, {"sources": {"omron": {"url": "https://omron.test"}}})
    store_token("omron")
    app, _ = build(tmp_path, monkeypatch, sources={"omron": FakeSource("omron")})

    # Disable omron on save: after reload_sources(), the card must name the file's switch,
    # not repeat the stale pre-save "reachable".
    post, response = post_and_follow(
        app,
        SOURCES_PATH,
        {"source": "omron", "field": "enabled"},
    )

    assert post.status_code == 303
    assert "Applied." in response.text
    card = card_of(response.text, "omron")
    assert 'class="badge off">off<' in card
    assert 'class="hint"' not in card
    assert (
        plan_sources(load_settings(account())).skipped["omron"] == "turned off on the sources page"
    )

    # The settings page greys the categories omron filled instead of naming them.
    page = request(app, "GET", SETTINGS_PATH, headers=session_headers()).text
    assert "disabled" in category_box(page, "body_weight")
    assert 'for="category-body_weight" title="No source that fills this is available"' in (page)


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


def test_the_two_pages_hold_their_own_section(tmp_path, monkeypatch):
    app, _ = build(tmp_path, monkeypatch)
    session = session_headers()

    settings = request(app, "GET", SETTINGS_PATH, headers=session).text
    sources = request(app, "GET", f"{SOURCES_PATH}?edit=strong", headers=session).text

    assert 'name="category"' in settings and "sources." not in settings
    assert 'name="sources.strong.enabled"' in sources and 'name="category"' not in sources


def test_a_categories_save_leaves_the_sources_block_alone(tmp_path, monkeypatch):
    store(tmp_path, {"sources": {"strong": {"url": "https://strong.test"}}})
    store_token("strong", "synthetic-token")
    app, _ = build(tmp_path, monkeypatch)

    post, response = post_and_follow(
        app,
        SETTINGS_PATH,
        categories_form(**{"category": [code for code in CATEGORIES if code != "sleep"]}),
    )

    assert post.status_code == 303
    stored = read_settings(account())
    assert stored.categories.disabled == ["sleep"]
    assert stored.sources["strong"].url == "https://strong.test"
    assert SourceConfig.objects.get(user=account(), name="strong").token == "synthetic-token"


def test_a_sources_save_leaves_the_categories_alone(tmp_path, monkeypatch):
    store(
        tmp_path,
        {
            "sources": {"strong": {"url": "https://strong.test"}},
            "categories": {"disabled": ["sleep", "labs"]},
        },
    )
    app, _ = build(tmp_path, monkeypatch)

    post, response = post_and_follow(
        app,
        SOURCES_PATH,
        sources_form(**{"sources.strong.url": "https://strong.test"}),
    )

    assert post.status_code == 303
    stored = read_settings(account())
    assert stored.categories.disabled == ["sleep", "labs"]
    assert stored.sources["strong"].enabled is True


def test_an_unticked_category_is_written_under_its_own_key(tmp_path, monkeypatch):
    app, _ = build(tmp_path, monkeypatch)

    request(
        app,
        "POST",
        SETTINGS_PATH,
        headers={**session_headers(), "origin": BASE},
        data=categories_form(**{"category": [code for code in CATEGORIES if code != "lifting"]}),
    )

    stored = SettingsRow.objects.get(user=account()).document
    assert stored["categories"] == {"disabled": ["lifting"]}
    assert "metrics" not in stored


def test_a_priority_order_saves_with_no_sources_block_in_the_file(tmp_path, monkeypatch):
    """Credentials from the environment leave `sources` empty; the order still persists."""
    app, _ = build(tmp_path, monkeypatch)

    post, response = post_and_follow(
        app,
        SETTINGS_PATH,
        categories_form(
            **{
                "priority.body_weight.1": "records",
                "priority.body_weight.2": "openwearables",
                "priority.body_weight.3": "omron",
            }
        ),
    )

    assert post.status_code == 303
    stored = read_settings(account())
    assert stored.priority["body_weight"] == ["records", "openwearables", "omron"]


def test_a_rank_left_empty_is_refused(tmp_path, monkeypatch):
    """A save cannot leave a day's order short: the metric needs a source at every rank."""
    app, _ = build(tmp_path, monkeypatch)

    refused = request(
        app,
        "POST",
        SETTINGS_PATH,
        headers={**session_headers(), "origin": BASE},
        data=categories_form(**{"priority.body_weight.3": ""}),
    )

    assert refused.status_code == 400
    assert "body_weight needs a source at every rank; unset: 3" in refused.text
    assert SettingsRow.objects.count() == 0


def test_a_source_ranked_twice_is_refused(tmp_path, monkeypatch):
    app, _ = build(tmp_path, monkeypatch)

    refused = request(
        app,
        "POST",
        SETTINGS_PATH,
        headers={**session_headers(), "origin": BASE},
        data=categories_form(**{"priority.blood_pressure.2": "omron"}),
    )

    assert refused.status_code == 400
    assert "blood_pressure ranks omron twice; each source takes one rank" in refused.text
    assert SettingsRow.objects.count() == 0


def test_a_rank_for_a_switched_off_source_is_refused(tmp_path, monkeypatch):
    store(tmp_path, {"sources": {"records": {"enabled": False}}})
    app, _ = build(tmp_path, monkeypatch)

    refused = request(
        app,
        "POST",
        SETTINGS_PATH,
        headers={**session_headers(), "origin": BASE},
        data=categories_form(**{"priority.blood_pressure.1": "records"}),
    )

    assert refused.status_code == 400
    assert "blood_pressure ranks records, which no enabled source fills" in refused.text


def test_a_switched_off_source_is_no_rank_on_the_page(tmp_path, monkeypatch):
    """The priority editors rank what runs, so a source the row switches off is no choice."""
    store(tmp_path, {"sources": {"records": {"enabled": False}}})
    app, _ = build(tmp_path, monkeypatch)

    page = request(app, "GET", SETTINGS_PATH, headers=session_headers()).text

    assert 'name="priority.blood_pressure.1"' in page
    assert 'name="priority.blood_pressure.2"' not in page
    assert 'value="records"' not in page.split('id="priority-h"', 1)[1]


def test_a_stored_source_that_cannot_fill_a_metric_is_offered_no_rank_and_a_save_prunes_it(
    tmp_path, monkeypatch
):
    """An order saved before `openwearables` lost body_fat_pct must not trap the owner.

    The stale name is no rank, so the save needs none for it and the rebuilt map drops it.
    """
    store(tmp_path, {"priority": {"body_fat_pct": ["omron", "openwearables"]}})
    app, _ = build(tmp_path, monkeypatch)

    page = request(app, "GET", SETTINGS_PATH, headers=session_headers()).text

    block = page.split('name="priority.body_fat_pct.1"', 1)[1].split("</select>", 1)[0]
    assert 'value="omron"' in block
    assert 'value="records"' in block
    assert 'value="openwearables"' not in block
    assert 'name="priority.body_fat_pct.3"' not in page

    post, _ = post_and_follow(app, SETTINGS_PATH, categories_form())

    assert post.status_code == 303
    assert saved(tmp_path)["priority"]["body_fat_pct"] == ["omron", "records"]


def test_a_custom_order_among_offered_sources_survives_a_save(tmp_path, monkeypatch):
    """Ranking only the sources that can fill a metric leaves the owner's order alone."""
    app, _ = build(tmp_path, monkeypatch)

    post, _ = post_and_follow(
        app,
        SETTINGS_PATH,
        categories_form(
            **{
                "priority.body_fat_pct.1": "records",
                "priority.body_fat_pct.2": "omron",
                "priority.body_weight.1": "records",
                "priority.body_weight.2": "omron",
                "priority.body_weight.3": "openwearables",
            }
        ),
    )

    assert post.status_code == 303
    stored = read_settings(account())
    assert stored.priority["body_fat_pct"] == ["records", "omron"]
    assert stored.priority["body_weight"] == ["records", "omron", "openwearables"]


def test_a_category_no_source_fills_reads_clear_and_keeps_the_state_the_row_holds(
    tmp_path, monkeypatch
):
    """Clear because nothing fills it, and carried by a hidden field so a save keeps it."""
    app, _ = build(tmp_path, monkeypatch)
    page = request(app, "GET", SETTINGS_PATH, headers=session_headers()).text
    assert "disabled" in category_box(page, "labs")
    assert "checked" not in category_box(page, "labs")

    live = [code for code in CATEGORIES if "disabled" not in category_box(page, code)]
    carried = re.findall(r'<input type="hidden" name="category" value="([a-z_]+)">', page)
    post, _ = post_and_follow(
        app, SETTINGS_PATH, categories_form(**{"category": [*live, *carried]})
    )

    assert post.status_code == 303
    assert read_settings(account()).categories.disabled == []


def test_a_submitted_token_reaches_the_database_and_never_the_document(tmp_path, monkeypatch):
    store(tmp_path, {"sources": {"strong": {"url": "https://strong.test"}}})
    app, _ = build(tmp_path, monkeypatch)

    post, response = post_and_follow(
        app,
        SOURCES_PATH,
        sources_form(**{"sources.strong.token": "synthetic-typed-token"}),
    )

    assert post.status_code == 303
    assert "synthetic-typed-token" not in json.dumps(saved(tmp_path))
    assert "token" not in saved(tmp_path)["sources"]["strong"]
    row = SourceConfig.objects.get(user=account(), name="strong")
    assert row._encrypted_token != "synthetic-typed-token"
    assert "synthetic-typed-token" not in row._encrypted_token
    assert row.token == "synthetic-typed-token"


def test_a_source_with_no_stored_token_cannot_be_enabled(tmp_path, monkeypatch):
    """The page reads the token's presence from the database, not from the file."""
    store(tmp_path, {"sources": {"strong": {"url": "https://strong.test"}}})
    app, _ = build(tmp_path, monkeypatch)

    refused = request(
        app,
        "POST",
        SOURCES_PATH,
        headers={**session_headers(), "origin": BASE},
        data={"source": "strong", "field": "enabled", "sources.strong.enabled": "on"},
    )

    assert refused.status_code == 400
    assert "strong needs Token before it can be enabled" in refused.text

    store_token()
    granted = request(
        app,
        "POST",
        SOURCES_PATH,
        headers={**session_headers(), "origin": BASE},
        data={"source": "strong", "field": "enabled", "sources.strong.enabled": "on"},
    )

    assert granted.status_code == 303
    landed = request(app, "GET", granted.headers["location"], headers=session_headers())
    assert "Applied." in landed.text
    stored = read_settings(account()).sources["strong"]
    assert stored.enabled is True


def test_an_unreadable_stored_token_does_not_pass_the_enable_gate(tmp_path, monkeypatch):
    """A token this key ring cannot open is no token, so the save must be refused."""
    store(tmp_path, {"sources": {"strong": {"url": "https://strong.test"}}})
    suite_key = os.environ["HEALTH_MCP_ENCRYPTION_KEYS"]
    monkeypatch.setenv("HEALTH_MCP_ENCRYPTION_KEYS", OTHER_KEY)
    store_token("strong", "synthetic-stored-token")
    monkeypatch.setenv("HEALTH_MCP_ENCRYPTION_KEYS", suite_key)
    app, _ = build(tmp_path, monkeypatch)
    before = saved(tmp_path)

    refused = request(
        app,
        "POST",
        SOURCES_PATH,
        headers={**session_headers(), "origin": BASE},
        data={"source": "strong", "field": "enabled", "sources.strong.enabled": "on"},
    )

    assert refused.status_code == 400
    assert "strong needs Token before it can be enabled" in refused.text
    assert "Applied." not in refused.text
    assert saved(tmp_path) == before
    assert "strong" not in plan_sources(load_settings(account())).names


def test_a_new_token_replaces_an_unreadable_one_and_the_source_then_runs(tmp_path, monkeypatch):
    store(tmp_path, {"sources": {"strong": {"url": "https://strong.test"}}})
    suite_key = os.environ["HEALTH_MCP_ENCRYPTION_KEYS"]
    monkeypatch.setenv("HEALTH_MCP_ENCRYPTION_KEYS", OTHER_KEY)
    store_token("strong", "synthetic-stored-token")
    monkeypatch.setenv("HEALTH_MCP_ENCRYPTION_KEYS", suite_key)
    app, _ = build(tmp_path, monkeypatch)
    assert "strong" not in plan_sources(load_settings(account())).names

    post, landed = post_and_follow(
        app, SOURCES_PATH, sources_form(**{"sources.strong.token": "synthetic-typed-token"})
    )

    assert post.status_code == 303
    assert "Applied." in landed.text
    row = get_source_config(account(), "strong")
    assert row is not None and row.token_readable
    assert row.token == "synthetic-typed-token"
    assert "strong" in plan_sources(load_settings(account())).names


def test_the_card_says_a_stored_token_cannot_be_read_with_this_key(tmp_path, monkeypatch):
    store(tmp_path, {"sources": {"strong": {"url": "https://strong.test"}}})
    store_token()
    app, _ = build(tmp_path, monkeypatch)
    monkeypatch.setenv("HEALTH_MCP_ENCRYPTION_KEYS", OTHER_KEY)

    page = request(app, "GET", f"{SOURCES_PATH}?edit=strong", headers=session_headers()).text

    card = card_of(page, "strong")
    assert 'placeholder="unreadable with this key"' in card
    assert 'placeholder="set"' not in page
    assert "synthetic-stored-token" not in page


def test_one_unreadable_token_does_not_hide_a_healthy_source_from_the_page(tmp_path, monkeypatch):
    """One bad row degrades that source; the page and the plan keep the working ones."""
    store(
        tmp_path,
        {
            "sources": {
                "strong": {"url": "https://strong.test"},
                "omron": {"url": "https://omron.test"},
            }
        },
    )
    suite_key = os.environ["HEALTH_MCP_ENCRYPTION_KEYS"]
    store_token("strong", "synthetic-strong-token")
    monkeypatch.setenv("HEALTH_MCP_ENCRYPTION_KEYS", OTHER_KEY)
    store_token("omron", "synthetic-omron-token")
    monkeypatch.setenv("HEALTH_MCP_ENCRYPTION_KEYS", suite_key)
    app, _ = build(tmp_path, monkeypatch)

    page = request(app, "GET", SOURCES_PATH, headers=session_headers())

    assert page.status_code == 200
    assert "strong" in pages.plan(account()).names
    assert "omron" not in pages.plan(account()).names
    assert "not configured" not in head(card_of(page.text, "strong"))
    assert "not configured" in head(card_of(page.text, "omron"))


def test_a_failed_save_leaves_neither_table_changed(tmp_path, monkeypatch):
    """One transaction holds both writes, so a failure undoes the token as well."""
    store(tmp_path, {"sources": {"strong": {"url": "https://strong.test"}}})
    app, _ = build(tmp_path, monkeypatch)

    def refuse(user, document):
        raise DatabaseError("database is locked")

    monkeypatch.setattr("health_mcp.web.views.save_settings", refuse)
    headers = {**session_headers(), "origin": BASE}
    refused = request(
        app,
        "POST",
        SOURCES_PATH,
        headers=headers,
        data=sources_form(**{"sources.strong.token": "synthetic-typed-token"}),
    )

    assert refused.status_code == 500
    assert "database is locked" in refused.text
    assert "Nothing was applied." in refused.text
    assert "was stored" not in refused.text
    assert get_source_config(account(), "strong") is None
    assert read_settings(account()).sources["strong"].enabled is True


def test_a_token_write_that_fails_leaves_the_document_alone(tmp_path, monkeypatch):
    store(tmp_path, {"sources": {"strong": {"url": "https://strong.test"}}})
    app, _ = build(tmp_path, monkeypatch)

    def refuse(form, user):
        raise DatabaseError("database is locked")

    monkeypatch.setattr("health_mcp.web.views.pages.store_token", refuse)
    response = request(
        app,
        "POST",
        SOURCES_PATH,
        headers={**session_headers(), "origin": BASE},
        data=sources_form(field="all", **{"sources.strong.url": "https://moved.test"}),
    )

    assert response.status_code == 500
    assert "database is locked" in response.text
    assert read_settings(account()).sources["strong"].url == "https://strong.test"


def test_the_day_is_saved_and_a_zone_that_does_not_exist_is_refused(tmp_path, monkeypatch):
    """The one editor for the document, so the account's own day is editable here."""
    app, _ = build(tmp_path, monkeypatch)

    saved, _ = post_and_follow(app, SETTINGS_PATH, categories_form(tz="Pacific/Auckland"))

    assert saved.status_code == 303
    assert read_settings(account()).tz == "Pacific/Auckland"

    refused, _ = post_and_follow(app, SETTINGS_PATH, categories_form(tz="Mars/Olympus"))

    assert refused.status_code == 400
    assert "Unknown timezone" in refused.text
    assert read_settings(account()).tz == "Pacific/Auckland"

    cleared, _ = post_and_follow(app, SETTINGS_PATH, categories_form(tz=""))

    assert cleared.status_code == 303
    assert read_settings(account()).tz is None
