"""The pages Django owns: settings, tokens, and the small anonymous ones.

Accounts, sessions, the login lockout and the user admin are Django's; this module
only adds what is specific to health-mcp.
"""

from __future__ import annotations

import html
from collections.abc import Callable
from typing import Any

from asgiref.sync import async_to_sync
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseRedirect, JsonResponse
from django.middleware.csrf import get_token
from django.shortcuts import render
from django.views.decorators.http import require_http_methods

from health_mcp import __version__, runtime
from health_mcp.config import read_settings_file, save_settings_file
from health_mcp.ui import STYLES
from health_mcp.utils import today_local

from . import pages
from .models import Token, issue, revoke

CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "form-action 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'"
)


def security_headers(get_response: Callable[[HttpRequest], HttpResponse]) -> Any:
    def middleware(request: HttpRequest) -> HttpResponse:
        response = get_response(request)
        response.headers.setdefault("content-security-policy", CSP)
        response.headers.setdefault("cache-control", "no-store")
        response.headers.setdefault("vary", "Cookie")
        return response

    return middleware


def root(request: HttpRequest) -> HttpResponse:
    target = "/settings" if request.user.is_authenticated else "/accounts/login/"
    return HttpResponseRedirect(target)


def healthz(request: HttpRequest) -> JsonResponse:
    tz = runtime.settings.tz if runtime.settings is not None else "UTC"
    return JsonResponse({"status": "ok", "version": __version__, "today": today_local(tz)})


@require_http_methods(["GET", "HEAD"])
def stylesheet(request: HttpRequest) -> HttpResponse:
    return HttpResponse(STYLES, content_type="text/css", headers={"cache-control": "no-cache"})


def _page(
    request: HttpRequest, template: str, context: dict[str, Any], status: int = 200
) -> HttpResponse:
    context.setdefault("version", __version__)
    return render(request, template, context, status=status)


@require_http_methods(["GET", "POST"])
@login_required
def settings_page(request: HttpRequest) -> HttpResponse:
    """Read or write `data/settings.json`; the run of the form is unchanged by the port."""
    csrf = get_token(request)
    try:
        current = read_settings_file()
    except (OSError, ValueError) as exc:
        broken = f'<p role="alert" class="notice">{html.escape(str(exc))}</p>'
        return _page(request, "settings.html", {"body": broken}, status=500)
    if request.method == "GET":
        availability = async_to_sync(pages.availability)()
        return _page(
            request, "settings.html", {"body": pages.settings_form(current, availability, csrf)}
        )
    form = request.POST
    try:
        document = pages.document_from_form(form, current)
    except ValueError as exc:
        availability = async_to_sync(pages.availability)()
        broken = f'<p role="alert" class="notice">{html.escape(str(exc))}</p>'
        body = broken + pages.settings_form(current, availability, csrf)
        return _page(request, "settings.html", {"body": body}, status=400)
    try:
        save_settings_file(document)
    except OSError as exc:
        availability = async_to_sync(pages.availability)()
        broken = (
            f'<p role="alert" class="notice">Could not save the settings: '
            f"{html.escape(str(exc))}</p>"
        )
        body = broken + pages.settings_form(current, availability, csrf)
        return _page(request, "settings.html", {"body": body}, status=500)
    applied = (
        '<p class="notice ok" role="status">Applied. '
        "Reconnect the client if it still shows the old tools.</p>"
    )
    try:
        if runtime.mcp is None:
            raise RuntimeError("the server is not running")
        async_to_sync(runtime.mcp.reload_sources)()  # type: ignore[attr-defined]
    except Exception as exc:
        availability = async_to_sync(pages.availability)()
        broken = (
            f'<p role="alert" class="notice">Saved, but it could not be applied: '
            f"{html.escape(str(exc))}</p>"
        )
        body = broken + pages.settings_form(document, availability, csrf)
        return _page(request, "settings.html", {"body": body}, status=500)
    availability = async_to_sync(pages.availability)()
    body = applied + pages.settings_form(document, availability, csrf)
    return _page(request, "settings.html", {"body": body})


def _days(value: Any) -> int | None:
    text = value.strip() if isinstance(value, str) else ""
    if not text:
        return None
    if not text.isdigit():
        raise ValueError("An expiry is a whole number of days")
    return int(text)


@login_required
def tokens_page(request: HttpRequest) -> HttpResponse:
    secret, notice, ok, status = None, "", False, 200
    if request.method == "POST":
        action = str(request.POST.get("action") or "")
        name = str(request.POST.get("name") or "")
        try:
            if action == "create":
                token, secret = issue(request.user, name, _days(request.POST.get("days")))
                notice, ok = f"Created {token.name}.", True
            elif action == "revoke":
                token = Token.objects.filter(user=request.user, name=name).first()
                if token is None:
                    raise Http404("That token no longer exists")
                revoke(token)
                notice, ok = (
                    f"Revoked {token.name}. Clients using it stop working now.",
                    True,
                )
            else:
                raise ValueError("Unknown action")
        except Http404 as exc:
            notice, status = str(exc) or "not found", 404
        except ValueError as exc:
            notice, status = str(exc), 400
    tokens = Token.objects.filter(user=request.user)
    context = {"tokens": tokens, "secret": secret, "notice": notice, "ok": ok, "title": "tokens"}
    return _page(request, "tokens.html", context, status=status)
