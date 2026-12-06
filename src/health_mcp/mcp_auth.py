"""The `/mcp` gate: who a bearer token is, for FastMCP and for the gateway that routes it.

`DatabaseTokenVerifier` is FastMCP's own verifier, backed by the Token table.
`MCP_BEARER_TOKENS` from the environment still counts, so an installation that never
creates an account keeps working. `stored_account` answers the same question for the
gateway, which has to pick an account's app before any verifier runs.

The `client_id` of the granted token names the consumer: the configured name for an
environment token, `username:token-name` for one issued on `/tokens`.
"""

from __future__ import annotations

import logging
import secrets
from collections.abc import Callable, Mapping
from typing import Any

from asgiref.sync import sync_to_async
from fastmcp.server.auth import AccessToken, TokenVerifier

from health_mcp.config import hash_token

log = logging.getLogger(__name__)


class DatabaseTokenVerifier(TokenVerifier):
    """An account token issued on `/tokens`, or one of the configured digests."""

    def __init__(self, digests: Mapping[str, str]) -> None:
        super().__init__()
        self.digests = {name: digest.lower() for name, digest in digests.items()}

    async def verify_token(self, token: str) -> AccessToken | None:
        digest = hash_token(token)
        name: str | None = None
        for candidate, expected in self.digests.items():
            if secrets.compare_digest(digest, expected):
                name = candidate
        if name is not None:
            return AccessToken(token=token, client_id=name, scopes=[])
        stored = await sync_to_async(stored_identity, thread_sensitive=True)(digest)
        if stored is None:
            return None
        return AccessToken(token=token, client_id=stored, scopes=[])


def stored_identity(digest: str) -> str | None:
    """`username:token-name` for the live stored token with this digest, or None."""
    from health_mcp.web.models import token_identity

    return _read(token_identity, digest)


def stored_account(digest: str) -> Any | None:
    """The account the live stored token with this digest belongs to, or None."""
    from health_mcp.web.models import token_account

    return _read(token_account, digest)


def _read(read: Callable[[str], Any], digest: str) -> Any:
    """Read the token table in a worker thread and refuse it rather than raise.

    The connection is that thread's own, so it can be stale after a database restart
    and stay broken for the rest of the process without this.
    """
    from django.db import Error, close_old_connections

    try:
        close_old_connections()
        return read(digest)
    except Error:
        log.warning("token table unavailable; refusing the tokens stored there")
        return None
