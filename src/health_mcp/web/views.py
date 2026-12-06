"""The pages Django owns: settings, tokens, and the small anonymous ones.

Accounts, sessions, the login lockout and the user admin are Django's; this module
only adds what is specific to health-mcp.
"""

from __future__ import annotations

import html
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

from asgiref.sync import async_to_sync
from django.contrib.auth.decorators import login_required
from django.db import DatabaseError, transaction
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseRedirect, JsonResponse
from django.middleware.csrf import get_token
from django.shortcuts import render
from django.views.decorators.http import require_http_methods

from health_mcp import __version__, runtime
from health_mcp.config import SettingsDocument, read_settings, save_settings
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
    request: HttpRequest,
    template: str,
    context: dict[str, Any],
    status: int = 200,
    *,
    title: str = "settings",
) -> HttpResponse:
    context.setdefault("version", __version__)
    context.setdefault("title", title)
    return render(request, template, context, status=status)


Build = Callable[..., SettingsDocument]
Render = Callable[..., str]
Store = Callable[..., None]


def _see_other(target: str) -> HttpResponse:
    """303: the browser follows with a GET, so a refresh cannot re-post."""
    response = HttpResponse(status=303)
    response["Location"] = target
    return response


def _with_marker(path: str, marker: str) -> str:
    return f"{path}?saved={quote(marker, safe='')}" if marker else path


def _saved_source(request: HttpRequest) -> str:
    """The source whose card was just saved, so the redirect can say which one it was."""
    return str(request.POST.get("source") or "")


def _refused(
    request: HttpRequest,
    document: SettingsDocument,
    render: Render,
    csrf: str,
    error: Any,
    *,
    status: int,
    title: str = "settings",
    edit: str | None = None,
) -> HttpResponse:
    availability = async_to_sync(pages.availability)(request.user)
    broken = f'<p role="alert" class="notice">{html.escape(str(error))}</p>'
    return _page(
        request,
        "settings.html",
        {"body": broken + render(document, availability, csrf, request.user, edit=edit)},
        status=status,
        title=title,
    )


@require_http_methods(["GET", "POST"])
@login_required
def settings_page(request: HttpRequest) -> HttpResponse:
    """`/settings`: the categories served, the source order, and the writes block."""
    return _section(
        request,
        pages.settings_from_form,
        pages.settings_form,
        saved=lambda _request: "settings",
    )


@require_http_methods(["GET", "POST"])
@login_required
def sources_page(request: HttpRequest) -> HttpResponse:
    """`/sources`: the four sources, their credentials and their reachability.

    `?edit=<name>` opens that one card. An unknown name opens nothing rather than erroring,
    so a stale link or a hand-edited URL still renders the page.
    """
    return _section(
        request,
        pages.sources_from_form,
        pages.sources_form,
        store=pages.store_token,
        title="sources",
        edit=request.GET.get("edit"),
        saved=_saved_source,
    )


def _section(
    request: HttpRequest,
    build: Build,
    render: Render,
    *,
    store: Store | None = None,
    title: str = "settings",
    edit: str | None = None,
    saved: Callable[[HttpRequest], str] | None = None,
) -> HttpResponse:
    """Read or write the signed-in account's settings row, for one page's section of it.

    `store` is the value that is not part of the document: a source token, which the
    sources page sends to its own table while the document stays token-free. Both writes
    run in one transaction, so a failure leaves neither table changed and the refusal can
    say so. `edit` is the card the page has open: a refusal keeps it open so the owner can
    fix it, a save closes it. `saved` names the marker a successful save redirects with,
    so the confirmation is rendered by a plain GET and a refresh cannot re-post.
    """
    csrf = get_token(request)
    try:
        current = read_settings(request.user)
    except (OSError, ValueError) as exc:
        broken = f'<p role="alert" class="notice">{html.escape(str(exc))}</p>'
        return _page(request, "settings.html", {"body": broken}, status=500, title=title)
    if request.method == "GET":
        availability = async_to_sync(pages.availability)(request.user)
        body = render(
            current, availability, csrf, request.user, edit=edit, saved=request.GET.get("saved")
        )
        return _page(request, "settings.html", {"body": body}, title=title)
    try:
        document = build(request.POST, current, request.user)
    except ValueError as exc:
        return _refused(request, current, render, csrf, exc, status=400, title=title, edit=edit)
    try:
        with transaction.atomic():
            if store is not None:
                store(request.POST, request.user)
            save_settings(request.user, document)
    except ValueError as exc:
        return _refused(request, current, render, csrf, exc, status=400, title=title, edit=edit)
    except (DatabaseError, OSError) as exc:
        error = f"Could not save the settings: {exc}. Nothing was applied."
        return _refused(request, current, render, csrf, error, status=500, title=title, edit=edit)
    try:
        mcp = runtime.mcp_for(request.user)
        if mcp is not None:
            # An account with no app yet has nothing to reload; the app built on its next
            # `/mcp` request reads this row.
            async_to_sync(mcp.reload_sources)(request.user)  # type: ignore[attr-defined]
    except Exception as exc:
        error = f"Saved, but it could not be applied: {exc}"
        return _refused(request, document, render, csrf, error, status=500, title=title, edit=edit)
    marker = saved(request) if saved is not None else ""
    return _see_other(_with_marker(request.path, marker))


def _days(value: Any) -> int | None:
    text = value.strip() if isinstance(value, str) else ""
    if not text:
        return None
    if not text.isdigit():
        raise ValueError("An expiry is a whole number of days")
    return int(text)


TOKEN_FLASH = "token-flash"


@login_required
def tokens_page(request: HttpRequest) -> HttpResponse:
    """`/tokens`: the account's tokens, and the one secret a create shows exactly once.

    A secret cannot ride a redirect in the query string, so it goes through the session:
    the POST stashes it, answers 303, and the GET that follows renders it and clears it.
    A refresh is then a plain GET with nothing left to show.
    """
    if request.method == "POST":
        action = str(request.POST.get("action") or "")
        name = str(request.POST.get("name") or "")
        try:
            if action == "create":
                token, secret = issue(request.user, name, _days(request.POST.get("days")))
                flash: dict[str, Any] = {"notice": f"Created {token.name}.", "secret": secret}
            elif action == "revoke":
                token = Token.objects.filter(user=request.user, name=name).first()
                if token is None:
                    raise Http404("That token no longer exists")
                revoke(token)
                flash = {
                    "notice": f"Revoked {token.name}. Clients using it stop working now.",
                    "secret": None,
                }
            else:
                raise ValueError("Unknown action")
        except Http404 as exc:
            return _tokens_page(request, notice=str(exc) or "not found", status=404)
        except ValueError as exc:
            return _tokens_page(request, notice=str(exc), status=400)
        request.session[TOKEN_FLASH] = flash
        return _see_other("/tokens")
    return _tokens_page(request)


def _tokens_page(request: HttpRequest, *, notice: str = "", status: int = 200) -> HttpResponse:
    """The token list; a GET also drains what the last POST left for it, once."""
    flash: dict[str, Any] = {}
    if status == 200:
        flash = request.session.pop(TOKEN_FLASH, None) or {}
        notice = flash.get("notice", "")
    context = {
        "tokens": Token.objects.filter(user=request.user),
        "secret": flash.get("secret"),
        "notice": notice,
        "ok": bool(notice) and status == 200,
        "title": "tokens",
    }
    return _page(request, "tokens.html", context, status=status)
