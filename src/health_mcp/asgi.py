"""Streamable HTTP entrypoint: Django serves the pages, FastMCP serves `/mcp`.

`/mcp` takes a bearer header only, verified by FastMCP against the Token table and the
`MCP_BEARER_TOKENS` digests. Everything else is Django's: `contrib.auth` accounts,
sessions, the axes login lockout, the token page, and the admin at `/admin/`.
"""

from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import Mapping
from typing import Any

from asgiref.sync import sync_to_async

from . import runtime
from .config import Settings, load_settings
from .log import configure_logging
from .server import create_server
from .sources.base import Source
from .store import CacheStore

DJANGO_SETTINGS = "health_mcp.web.settings"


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
    cache: CacheStore | None = None,
) -> Any:
    prepare()
    from django.contrib.auth.models import User
    from django.core.asgi import get_asgi_application

    from .mcp_auth import DatabaseTokenVerifier

    # `django.setup()` installs Django's own logging config, which drops the JSON
    # handler, so this must run after it.
    configure_logging(settings.log_level, stream=sys.stdout)
    digests = settings.bearer_digests()
    if not digests and not User.objects.filter(is_active=True).exists():
        raise RuntimeError(
            "HTTP mode requires an account (python manage.py createsuperuser) or "
            "MCP_BEARER_TOKENS (name:sha256(token)); refusing to start without auth"
        )
    runtime.reset()
    mcp = create_server(settings, sources=sources, cache=cache, auth=DatabaseTokenVerifier(digests))
    runtime.mcp, runtime.settings = mcp, settings
    mcp_app = mcp.http_app(path=settings.mcp_path, stateless_http=True)
    return Gateway(get_asgi_application(), mcp_app, settings.mcp_path)


class Gateway:
    """Django for everything but `/mcp`, and the MCP app's lifespan, which nothing else runs."""

    def __init__(self, django_app: Any, mcp_app: Any, path: str) -> None:
        self.django = django_app
        self.mcp = mcp_app
        self.path = path.rstrip("/") or "/"

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") == "lifespan":
            await self.mcp(scope, receive, send)
            return
        path = str(scope.get("path", ""))
        if path == self.path or path.startswith(f"{self.path}/"):
            await self.mcp(scope, receive, send)
            return
        await self.django(scope, receive, send)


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
        return create_app(load_settings())

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if self._app is None:
            async with self._lock:
                if self._app is None:
                    self._app = await sync_to_async(self._build, thread_sensitive=True)()
        await self._app(scope, receive, send)


app = LazyApp()
