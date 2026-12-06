"""The FastMCP instances the pages talk to, one per account, registered when they are built.

A Django view cannot reach the objects `create_app` built, so this module holds them: the
sources page's checklist and its live reload read the signed-in account's own server, so
nothing a page does can reach another account's sources.

`settings` is the process's own, not an account's: the anonymous `/healthz` needs a
timezone and has no account to read one from.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from fastmcp import FastMCP

    from health_mcp.config import Settings

apps: dict[int, FastMCP] = {}
settings: Settings | None = None
gateway: Any = None


def register(user: Any, app: FastMCP) -> None:
    apps[user.pk] = app


def mcp_for(user: Any) -> FastMCP | None:
    """That account's server, or `None` before one is built: a page must still render."""
    pk = getattr(user, "pk", None)
    return apps.get(pk) if isinstance(pk, int) else None


def reset() -> None:
    global settings, gateway
    apps.clear()
    settings = None
    gateway = None
