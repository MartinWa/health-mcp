"""Streamable HTTP entrypoint: Django serves the pages, FastMCP serves `/mcp`.

`/mcp` takes a bearer header only, and the account that token names picks the server that
answers: one FastMCP app per active account, each built over that account's own settings,
sources and cache, so a token issued to one account cannot read another's data. Everything
else is Django's: `contrib.auth` accounts, sessions, the axes login lockout, the token
page, and the admin at `/admin/`.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from collections.abc import Mapping
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

from asgiref.sync import sync_to_async

from . import runtime
from .config import Settings, hash_token, load_settings, process_settings
from .log import configure_logging
from .mcp_auth import DatabaseTokenVerifier, account_is_active, stored_account
from .server import create_server
from .sources.base import Source
from .store import CacheStore

DJANGO_SETTINGS = "health_mcp.web.settings"

log = logging.getLogger(__name__)


def prepare() -> None:
    """Set Django up once, for both `manage.py` and the server."""
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", DJANGO_SETTINGS)
    # The database holds session keys and password hashes, so nothing the process
    # creates may be readable by another account.
    os.umask(0o077)
    import django

    django.setup()


def create_app(
    settings: Settings,
    *,
    sources: Mapping[str, Source] | None = None,
) -> Any:
    prepare()
    from django.contrib.auth.models import User
    from django.core.asgi import get_asgi_application

    # `django.setup()` installs Django's own logging config, which drops the JSON
    # handler, so this must run after it.
    configure_logging(settings.log_level, stream=sys.stdout)
    tokens = settings.bearer_tokens()
    accounts: list[Any] = list(User.objects.filter(is_active=True).order_by("pk"))
    if not tokens and not accounts:
        raise RuntimeError(
            "HTTP mode requires an account (python manage.py createsuperuser) or "
            "MCP_BEARER_TOKENS (name:sha256(token)); refusing to start without auth"
        )
    runtime.reset()
    runtime.settings = settings
    gateway = Gateway(
        get_asgi_application(),
        path=settings.mcp_path,
        settings=settings,
        accounts=accounts,
        tokens=tokens,
        bindings=_bound_accounts(tokens, accounts),
        sources=sources,
    )
    runtime.gateway = gateway
    return gateway


def _bound_accounts(
    tokens: Mapping[str, tuple[str, str | None]], accounts: list[Any]
) -> dict[str, Any]:
    """`MCP_BEARER_TOKENS` digest -> the account it serves, `None` when it names none.

    These are the only tokens with no account of their own, so an entry that cannot be
    bound refuses the start rather than guessing: a wrong guess serves someone else's data.
    """
    by_name = {user.username: user for user in accounts}
    bound: dict[str, Any] = {}
    for name, (digest, username) in tokens.items():
        if username is not None:
            account = by_name.get(username)
            if account is None:
                raise RuntimeError(
                    f"MCP_BEARER_TOKENS binds {name!r} to {username!r}, which is not an "
                    "active account"
                )
            bound[digest] = account
            continue
        if len(accounts) > 1:
            raise RuntimeError(
                f"MCP_BEARER_TOKENS entry {name!r} names no account, and this installation "
                f"has {len(accounts)} active accounts; write it as "
                f"{name}:{digest}:<username> so the token says whose sources it reads"
            )
        bound[digest] = accounts[0] if accounts else None
    return bound


class Gateway:
    """Django for everything but `/mcp`, which goes to the account its token names."""

    def __init__(
        self,
        django_app: Any,
        *,
        path: str,
        settings: Settings,
        accounts: list[Any],
        tokens: Mapping[str, tuple[str, str | None]],
        bindings: Mapping[str, Any],
        sources: Mapping[str, Source] | None = None,
    ) -> None:
        self.django = django_app
        self.path = path.rstrip("/") or "/"
        self.settings = settings
        self.sources = sources
        self.bindings = bindings
        self.tokens = tokens
        # The anonymous server is what a request that cannot be attributed reaches, and it
        # is never an account's server: it accepts no stored token and only the environment
        # digests bound to no account, so such a request can only be answered with 401.
        self.apps: dict[Any, Any] = {None: self._build(None)}
        for user in accounts:
            try:
                self.apps[user.pk] = self._build(user)
            except Exception as exc:
                # A row that no longer loads must not take every other account down: its
                # own pages say what is wrong, and its `/mcp` requests fail on the same read.
                log.error("no MCP app for %s: %s", user.username, exc)
        self.default: Any = self.apps[None]
        self.exit_stack = AsyncExitStack()
        self.hosts: list[asyncio.Task[None]] = []
        self.stopping = asyncio.Event()
        self.build_lock = asyncio.Lock()
        self.serving = False

    def _build(self, user: Any) -> Any:
        """One app, over that account's own settings, its own cache and its own verifier."""
        account = self.settings if user is None else load_settings(user)
        cache_dir = self.settings.cache_dir
        sources = self.sources
        if user is not None:
            cache_dir = str(Path(cache_dir) / str(user.pk))
        else:
            # Sources are per-account configuration, so the anonymous server has none: it
            # exists to answer an unattributable request with 401, never with data.
            sources = {}
        server = create_server(
            account,
            sources=sources,
            cache=CacheStore(cache_dir),
            auth=DatabaseTokenVerifier(self._bound_digests(user), account=user),
        )
        if user is not None:
            runtime.register(user, server)
        return server.http_app(path=self.settings.mcp_path, stateless_http=True)

    def _bound_digests(self, user: Any) -> dict[str, str]:
        """The environment digests that belong to this account, and to no other."""
        return {
            name: digest
            for name, (digest, _username) in self.tokens.items()
            if getattr(self.bindings.get(digest), "pk", None) == getattr(user, "pk", None)
        }

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") == "lifespan":
            await self._serve_lifespan(receive, send)
            return
        path = str(scope.get("path", ""))
        if path == self.path or path.startswith(f"{self.path}/"):
            app = await self._app_for(scope)
            await app(scope, receive, send)
            return
        await self.django(scope, receive, send)

    async def _serve_lifespan(self, receive: Any, send: Any) -> None:
        """Run every app's lifespan for the life of the server, in and out together.

        FastMCP assigns each app's session manager inside its own lifespan, so nothing
        answers `/mcp` until these are entered, and nothing may outlive the shutdown.
        """
        await receive()
        try:
            for app in self.apps.values():
                await self.exit_stack.enter_async_context(app.router.lifespan_context(app))
        except BaseException as exc:
            await send(
                {"type": "lifespan.startup.failed", "message": f"{type(exc).__name__}: {exc}"}
            )
            return
        self.serving = True
        await send({"type": "lifespan.startup.complete"})
        await receive()
        self.serving = False
        await self.exit_stack.aclose()
        self.stopping.set()
        await asyncio.gather(*self.hosts, return_exceptions=True)
        await send({"type": "lifespan.shutdown.complete"})

    async def _host(self, app: Any) -> None:
        """Hold a late app's lifespan open in a task of its own, until the shutdown.

        A lifespan is entered and exited by one task: entered from the lifespan task but
        exited later, the session manager's task group fails on its own cancel scope.
        """
        started: asyncio.Event = asyncio.Event()
        failure: list[BaseException] = []

        async def run() -> None:
            try:
                async with app.router.lifespan_context(app):
                    started.set()
                    await self.stopping.wait()
            except BaseException as exc:
                failure.append(exc)
                started.set()
                raise

        self.hosts.append(asyncio.create_task(run()))
        await started.wait()
        if failure:
            raise failure[0]

    async def _app_for(self, scope: dict[str, Any]) -> Any:
        """The app this request belongs to, or the default one when its token names none.

        A missing, malformed or unknown token goes to one app like any other: every app
        rejects it with the same 401, and answering 404 would say whether a token exists.
        """
        account = await self._account(scope)
        if account is None:
            return self.default
        return await self.ensure(account)

    async def ensure(self, account: Any) -> Any:
        """That account's server, built and hosted on first use.

        An account created after the server started has no server yet, and its own pages
        need one as much as its `/mcp` requests do, so both arrive here. The lifespan is
        hosted in a task of its own until the shutdown: a lifespan must be entered and
        exited by the same task.
        """
        app = self.apps.get(getattr(account, "pk", None))
        if app is not None:
            return app
        async with self.build_lock:
            app = self.apps.get(account.pk)
            if app is None:
                app = await sync_to_async(self._build, thread_sensitive=True)(account)
                # Hosting it means holding its lifespan open until the shutdown, which
                # only makes sense while this process is serving: outside one, the loop
                # that would hold it is torn down as soon as the caller returns.
                if self.serving:
                    await self._host(app)
                self.apps[account.pk] = app
            return app

    async def _account(self, scope: Mapping[str, Any]) -> Any:
        """The account this request's bearer token names, or `None` when it names none."""
        digest = _bearer_digest(scope)
        if digest is None:
            return None
        bound = self.bindings.get(digest)
        if bound is not None:
            # The binding holds the account this process started with, so a deactivation in
            # the admin has to be re-read rather than trusted from that object.
            if await sync_to_async(account_is_active, thread_sensitive=True)(bound.pk):
                return bound
            return None
        if digest in self.bindings:
            return None
        return await sync_to_async(stored_account, thread_sensitive=True)(digest)


def _bearer_digest(scope: Mapping[str, Any]) -> str | None:
    """`sha256` of this request's bearer token, or `None` when it carries no usable one."""
    for name, value in scope.get("headers") or ():
        if bytes(name).lower() == b"authorization":
            scheme, _, token = value.decode("latin-1").partition(" ")
            if scheme.lower() == "bearer" and token.strip():
                return hash_token(token.strip())
            return None
    return None


class LazyApp:
    """Build the real app on first use so importing the module needs no credentials."""

    def __init__(self) -> None:
        self._app: Any = None
        self._lock = asyncio.Lock()

    def _build(self) -> Any:
        # A bare `uvicorn health_mcp.asgi:app` skips the entrypoint that migrates,
        # so the tables have to exist before Django answers a page. Django's ORM is
        # synchronous and refuses to run inside the event loop, hence the executor.
        prepare()
        from django.core.management import call_command

        call_command("migrate", verbosity=0, interactive=False)
        return create_app(process_settings())

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if self._app is None:
            async with self._lock:
                if self._app is None:
                    self._app = await sync_to_async(self._build, thread_sensitive=True)()
        await self._app(scope, receive, send)


app = LazyApp()
