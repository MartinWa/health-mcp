"""The one FastMCP instance the pages talk to, set when the app is built.

A Django view cannot reach the object `create_app` built, so this module holds it for
the settings page's source checklist and its live reload.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from fastmcp import FastMCP

    from health_mcp.config import Settings

mcp: FastMCP | None = None
settings: Settings | None = None


def reset() -> None:
    global mcp, settings
    mcp, settings = None, None
