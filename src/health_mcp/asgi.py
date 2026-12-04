"""Streamable HTTP entrypoint: bearer auth for `/mcp`, a cookie session for `/settings`.

`/healthz`, `/accounts/login/` and `/accounts/logout/` are anonymous; every other
path needs the bearer header, and `/settings*` also accepts a session cookie signed
with `HEALTH_MCP_SECRET_KEY`. The cookie is not the token's digest: a digest in a
cookie would let anyone who can read it rewrite where every credential is sent.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import logging
import secrets
import sys
import time
from collections.abc import Mapping
from typing import Any, cast

from fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from . import __version__, priority
from .config import (
    SOURCE_FIELDS,
    Settings,
    SettingsFile,
    environment_owned,
    load_settings,
    read_settings_file,
    save_settings_file,
    secret_key,
    trusted_proxy,
)
from .log import configure_logging
from .server import create_server
from .sources.base import Source
from .store import CacheStore
from .utils import today_local

log = logging.getLogger("health_mcp.access")

COOKIE = "health_mcp_session"
LOGIN_PATH = "/accounts/login/"
LOGOUT_PATH = "/accounts/logout/"
SETTINGS_PATH = "/settings"
EXEMPT: dict[str, frozenset[str]] = {
    "/healthz": frozenset({"GET", "HEAD"}),
    LOGIN_PATH: frozenset({"GET", "POST"}),
    LOGOUT_PATH: frozenset({"POST"}),
}
CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "form-action 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'"
)
UNKNOWN = "unknown"
NOT_CONFIGURED = "not configured"
# A source that cannot be reached is retried upstream, which can take longer than a
# browser or a healthcheck will wait; the checklist reads "unknown" rather than blocking
# the one page an operator opens when a source is broken.
AVAILABILITY_BUDGET = 2.0
SESSION_MAX_AGE = 24 * 3600


class BearerAuthMiddleware:
    def __init__(
        self,
        app: Any,
        digests: Mapping[str, str],
        *,
        key: str | None = None,
        trusted_proxy: str | None = None,
    ):
        self.app = app
        self.digests = tuple(digest.lower() for digest in digests.values())
        self.key = key
        self.trusted_proxy = trusted_proxy

    def _matches(self, token: str) -> bool:
        return _token_matches(token, self.digests)

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        method = scope.get("method", "GET")
        started = time.perf_counter()
        status = 500

        async def send_wrapper(message: dict[str, Any]) -> None:
            nonlocal status
            if message.get("type") == "http.response.start":
                status = int(message.get("status", 500))
            await send(message)

        try:
            await self._dispatch(scope, receive, send_wrapper)
        finally:
            log.info(
                "request",
                extra={
                    "fields": {
                        "method": method,
                        "path": path,
                        "status": status,
                        "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                    }
                },
            )

    async def _dispatch(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        path = scope.get("path", "")
        method = scope.get("method", "GET")
        exempt = EXEMPT.get(path)
        if exempt is not None:
            if method not in exempt:
                await _json_response(send, 405, {"error": "method not allowed"})
                return
            await self.app(scope, receive, send)
            return

        settings_request = path == SETTINGS_PATH or path.startswith(f"{SETTINGS_PATH}/")
        if settings_request and self._cookie_matches(scope):
            await self.app(scope, receive, send)
            return
        token = _bearer_token(scope)
        if token and self._matches(token):
            await self.app(scope, receive, send)
            return
        if settings_request and method in ("GET", "HEAD"):
            await _redirect(send, LOGIN_PATH)
            return
        await _json_response(
            send,
            401,
            {"error": "unauthorized"},
            headers=[(b"www-authenticate", b"Bearer")],
        )

    def _cookie_matches(self, scope: Mapping[str, Any]) -> bool:
        value = _cookie(scope, COOKIE)
        return bool(value) and session_valid(value, self.key)


def create_app(
    settings: Settings,
    *,
    sources: Mapping[str, Source] | None = None,
    cache: CacheStore | None = None,
) -> Any:
    configure_logging(settings.log_level, stream=sys.stdout)
    digests = settings.bearer_digests()
    if not digests:
        raise RuntimeError(
            "HTTP mode requires MCP_BEARER_TOKENS (name:sha256(token)) or MCP_BEARER_TOKEN; "
            "refusing to start without auth"
        )
    key = secret_key()
    proxy = trusted_proxy()
    mcp: FastMCP = create_server(settings, sources=sources, cache=cache)

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(request: Request) -> Response:
        return JSONResponse(
            {
                "status": "ok",
                "version": __version__,
                "today": today_local(settings.tz),
            }
        )

    @mcp.custom_route(LOGIN_PATH, methods=["GET", "POST"])
    async def login(request: Request) -> Response:
        if request.method == "GET":
            return _page(_login_form())
        refusal = _origin_problem(request, proxy)
        if refusal:
            return JSONResponse({"error": refusal}, status_code=403)
        form = await request.form()
        token = _text(form.get("token"))
        if not token or not _token_matches(token, digests):
            return _page(_login_form("That token is not valid."), status=401)
        response = RedirectResponse(SETTINGS_PATH, status_code=303)
        response.set_cookie(
            COOKIE,
            session_value(key),
            path=SETTINGS_PATH,
            httponly=True,
            samesite="strict",
            secure=_secure(request, proxy),
        )
        return response

    @mcp.custom_route(LOGOUT_PATH, methods=["POST"])
    async def logout(request: Request) -> Response:
        refusal = _origin_problem(request, proxy)
        if refusal:
            return JSONResponse({"error": refusal}, status_code=403)
        response = RedirectResponse(LOGIN_PATH, status_code=303)
        response.delete_cookie(COOKIE, path=SETTINGS_PATH)
        return response

    @mcp.custom_route(SETTINGS_PATH, methods=["GET", "POST"])
    async def settings_page(request: Request) -> Response:
        try:
            current = read_settings_file()
        except (OSError, ValueError) as exc:
            return _page(f'<p role="alert">{html.escape(str(exc))}</p>', status=500)
        if request.method == "GET":
            return _page(_settings_form(current, await _availability(mcp)))
        refusal = _origin_problem(request, proxy)
        if refusal:
            return JSONResponse({"error": refusal}, status_code=403)
        form = await request.form()
        try:
            document = _document_from_form(form, current)
        except ValueError as exc:
            broken = f'<p role="alert">{html.escape(str(exc))}</p>'
            return _page(broken + _settings_form(current, await _availability(mcp)), status=400)
        try:
            save_settings_file(document)
        except OSError as exc:
            broken = f'<p role="alert">Could not save the settings: {html.escape(str(exc))}</p>'
            return _page(broken + _settings_form(current, await _availability(mcp)), status=500)
        try:
            await cast(Any, mcp).reload_sources()
        except Exception as exc:
            broken = (
                f'<p role="alert">Saved, but it could not be applied: {html.escape(str(exc))}</p>'
            )
            return _page(broken + _settings_form(document, await _availability(mcp)), status=500)
        applied = "<p>Applied. Reconnect the client if it still shows the old tools.</p>"
        return _page(applied + _settings_form(document, await _availability(mcp)))

    app = mcp.http_app(path=settings.mcp_path, stateless_http=True)
    return BearerAuthMiddleware(app, digests, key=key, trusted_proxy=proxy)


class LazyApp:
    """Build the real app on first use so importing the module needs no credentials."""

    def __init__(self) -> None:
        self._app: Any = None

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if self._app is None:
            self._app = create_app(load_settings())
        await self._app(scope, receive, send)


app = LazyApp()


def session_value(key: str) -> str:
    issued = str(int(time.time()))
    signature = hmac.new(key.encode("utf-8"), issued.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{issued}.{signature}"


def session_valid(value: str, key: str | None) -> bool:
    if not key:
        return False
    issued, _, signature = value.partition(".")
    if not issued.isdigit() or not signature:
        return False
    age = time.time() - int(issued)
    if age < -60 or age > SESSION_MAX_AGE:
        return False
    expected = hmac.new(key.encode("utf-8"), issued.encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(signature, expected)


def _token_matches(token: str, digests: Mapping[str, str] | tuple[str, ...]) -> bool:
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    expected = digests.values() if isinstance(digests, Mapping) else digests
    matched = False
    for item in expected:
        matched |= secrets.compare_digest(digest, item.lower())
    return matched


def _secure(request: Request, proxy: str | None) -> bool:
    if request.url.scheme == "https":
        return True
    peer = request.client.host if request.client else None
    if proxy and peer == proxy:
        forwarded = request.headers.get("x-forwarded-proto", "").split(",")[0].strip()
        return forwarded == "https"
    return False


def _origin_problem(request: Request, proxy: str | None) -> str | None:
    if request.headers.get("sec-fetch-site") == "same-origin":
        return None
    origin = request.headers.get("origin")
    scheme = "https" if _secure(request, proxy) else "http"
    if origin and origin == f"{scheme}://{request.headers.get('host', '')}":
        return None
    return "cross-origin POST refused; set HEALTH_MCP_TRUSTED_PROXY if a proxy terminates TLS"


def _page(body: str, *, status: int = 200) -> HTMLResponse:
    response = HTMLResponse(
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>health-mcp settings</title></head><body>{body}</body></html>",
        status_code=status,
    )
    response.headers["content-security-policy"] = CSP
    response.headers["cache-control"] = "no-store"
    response.headers["vary"] = "Cookie"
    return response


def _login_form(error: str | None = None) -> str:
    notice = f'<p role="alert">{html.escape(error)}</p>' if error else ""
    return (
        "<h1>health-mcp</h1>"
        f"{notice}"
        f'<form method="post" action="{LOGIN_PATH}">'
        '<label>Bearer token <input type="password" name="token" '
        'autocomplete="off" required></label> '
        '<button type="submit">Log in</button></form>'
        "<p>Your administrator creates tokens. There is no open registration.</p>"
    )


def _source_inputs(name: str, entry: Any) -> str:
    parts: list[str] = [f"<fieldset><legend>{html.escape(name)}</legend>"]
    enabled = entry is None or entry.enabled
    parts.append(
        f'<label><input type="checkbox" name="sources.{name}.enabled"'
        f"{' checked' if enabled else ''}> enabled</label>"
    )
    for key, field in SOURCE_FIELDS[name].items():
        target = f"sources.{name}.{key}"
        value = getattr(entry, key, None) if entry is not None else None
        if environment_owned(field):
            parts.append(
                f'<label>{key} <input name="{target}" value="" readonly>'
                " set by the environment</label>"
            )
            continue
        if key == "token":
            parts.append(
                f'<label>{key} <input type="password" name="{target}" '
                f'placeholder="{"set" if value else "not set"}" autocomplete="off"></label>'
            )
            if value:
                parts.append(f'<label><input type="checkbox" name="{target}.clear"> clear</label>')
            continue
        if key == "cache_ttl_hours":
            shown = "" if value is None else str(value)
            parts.append(
                f'<label>{key} <input type="number" min="1" name="{target}" '
                f'value="{shown}"></label>'
            )
            continue
        parts.append(
            f'<label>{key} <input name="{target}" value="{html.escape(str(value or ""))}"></label>'
        )
    parts.append("</fieldset>")
    return "".join(parts)


async def _availability(mcp: FastMCP) -> dict[str, str]:
    """Per source availability for the checklist, from each source's own `status()`.

    `get_status` already gathers every built source's `status()` and turns one that
    raises into `{"ok": False}`, so a source that is down, slow or missing reads
    "unknown" here instead of failing the page.
    """
    try:
        result = await asyncio.wait_for(
            mcp.call_tool("get_status", {}, run_middleware=False),
            timeout=AVAILABILITY_BUDGET,
        )
        payload = result.structured_content or {}
        statuses = payload.get("sources")
        skipped = payload.get("skipped")
    except Exception:
        return {}
    if not isinstance(statuses, Mapping):
        return {}
    notes: dict[str, str] = {}
    if isinstance(skipped, Mapping):
        notes.update({str(name): NOT_CONFIGURED for name in skipped})
    notes.update({str(name): _availability_note(status) for name, status in statuses.items()})
    return notes


def _availability_note(status: Any) -> str:
    if not isinstance(status, Mapping) or status.get("ok") is not True:
        return UNKNOWN
    codes = status.get("metric_codes")
    registry = status.get("metric_registry")
    if isinstance(codes, int):
        return f"{codes} metric codes"
    if isinstance(registry, Mapping) and isinstance(registry.get("codes"), int):
        return f"{registry['codes']} metric codes"
    return "reachable"


def _sources_note(code: str, availability: Mapping[str, str]) -> str:
    """`(omron: 12 metric codes; openwearables: reachable)`, for a metric with a choice."""
    order = priority.ORDER.get(code, ())
    if not order:
        return ""
    labels = "; ".join(f"{name}: {availability.get(name, UNKNOWN)}" for name in order)
    return f" ({labels})"


def _settings_form(document: SettingsFile, availability: Mapping[str, str]) -> str:
    parts: list[str] = ["<h1>Settings</h1>", '<form method="post" action="/settings">']
    for name in SOURCE_FIELDS:
        parts.append(_source_inputs(name, document.sources.get(name)))

    parts.append("<fieldset><legend>Metrics</legend>")
    parts.append("<p>Unticked means intentionally not recorded, so the agent stops asking.</p>")
    for code in priority.CODES:
        checked = "" if code in document.metrics.disabled else " checked"
        note = _sources_note(code, availability)
        parts.append(
            f'<label><input type="checkbox" name="metric" value="{code}"{checked}>'
            f" {html.escape(code)}{html.escape(note)}</label>"
        )
    parts.append("</fieldset>")

    parts.append("<fieldset><legend>Priority</legend>")
    parts.append(
        "<p>The first source that has a value for a day wins it (applied live to body_weight).</p>"
    )
    for code, defaults in priority.ORDER.items():
        order = list(document.priority.get(code) or defaults)
        choices = list(dict.fromkeys([*defaults, *order]))
        parts.append(f"<p>{html.escape(code)}")
        for rank in range(1, len(choices) + 1):
            chosen = order[rank - 1] if rank <= len(order) else ""
            options = ['<option value=""></option>']
            for source in choices:
                mark = " selected" if source == chosen else ""
                options.append(f'<option value="{source}"{mark}>{source}</option>')
            parts.append(
                f'<label> {rank}. <select name="priority.{code}.{rank}">'
                f"{''.join(options)}</select></label>"
            )
        parts.append("</p>")
    parts.append("</fieldset>")

    parts.append(
        "<p>Writes: "
        + ("enabled" if document.writes.enabled else "off")
        + " ("
        + html.escape(", ".join(document.writes.collections))
        + "); edited in the settings file.</p>"
    )
    parts.append('<button type="submit">Save</button></form>')
    parts.append(
        f'<form method="post" action="{LOGOUT_PATH}"><button type="submit">Log out</button></form>'
    )
    return "".join(parts)


def _document_from_form(form: Any, current: SettingsFile) -> SettingsFile:
    raw: dict[str, Any] = {
        "version": current.version,
        "sources": {},
        "metrics": {
            "disabled": [code for code in priority.CODES if code not in form.getlist("metric")]
        },
        "priority": {},
        "writes": current.writes.model_dump(),
    }
    for name, fields in SOURCE_FIELDS.items():
        entry = current.sources.get(name)
        source: dict[str, Any] = {"enabled": form.get(f"sources.{name}.enabled") == "on"}
        for key, field in fields.items():
            if environment_owned(field):
                source[key] = getattr(entry, key, None)
                continue
            target = f"sources.{name}.{key}"
            if key == "token":
                if form.get(f"{target}.clear"):
                    source["token"] = None
                else:
                    source["token"] = _text(form.get(target)) or (entry.token if entry else None)
                continue
            text = _text(form.get(target))
            if key == "cache_ttl_hours":
                source[key] = int(text) if text else None
            else:
                source[key] = text or None
        raw["sources"][name] = source
    enabled = {name for name, source in raw["sources"].items() if source["enabled"]}
    for code, defaults in priority.ORDER.items():
        slots = max(len(defaults), len(current.priority.get(code) or ()))
        chosen = (_text(form.get(f"priority.{code}.{rank}")) for rank in range(1, slots + 1))
        order = list(dict.fromkeys(name for name in chosen if name in enabled))
        if order:
            raw["priority"][code] = order
    return SettingsFile.model_validate(raw)


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _bearer_token(scope: Mapping[str, Any]) -> str:
    for key, value in scope.get("headers") or []:
        if key.lower() == b"authorization":
            header = value.decode("latin-1").strip()
            if header.lower().startswith("bearer "):
                return header[7:].strip()
            return ""
    return ""


def _cookie(scope: Mapping[str, Any], name: str) -> str:
    for key, value in scope.get("headers") or []:
        if key.lower() != b"cookie":
            continue
        for part in value.decode("latin-1").split(";"):
            key_name, _, cookie_value = part.strip().partition("=")
            if key_name == name:
                return cookie_value.strip()
    return ""


async def _json_response(
    send: Any,
    status: int,
    body: dict[str, Any],
    headers: list[tuple[bytes, bytes]] | None = None,
) -> None:
    payload = json.dumps(body).encode("utf-8")
    raw_headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(payload)).encode("ascii")),
        *(headers or []),
    ]
    await send({"type": "http.response.start", "status": status, "headers": raw_headers})
    await send({"type": "http.response.body", "body": payload})


async def _redirect(send: Any, location: str, status: int = 303) -> None:
    headers = [
        (b"location", location.encode("ascii")),
        (b"content-length", b"0"),
        (b"cache-control", b"no-store"),
    ]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": b""})
