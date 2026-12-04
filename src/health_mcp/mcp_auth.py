"""The `/mcp` gate: FastMCP's own verifier, backed by the Token table.

`MCP_BEARER_TOKENS` from the environment still counts, so an installation that never
creates an account keeps working.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from collections.abc import Mapping

from asgiref.sync import sync_to_async
from fastmcp.server.auth import AccessToken, TokenVerifier

log = logging.getLogger(__name__)


class DatabaseTokenVerifier(TokenVerifier):
    """An account token issued on `/tokens`, or one of the configured digests."""

    def __init__(self, digests: Mapping[str, str]) -> None:
        super().__init__()
        self.digests = tuple(digest.lower() for digest in digests.values())

    async def verify_token(self, token: str) -> AccessToken | None:
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        matched = False
        for expected in self.digests:
            matched |= secrets.compare_digest(digest, expected)
        if not matched:
            from django.db import DatabaseError

            from health_mcp.web.models import active_digests

            try:
                stored = await sync_to_async(active_digests, thread_sensitive=True)()
            except DatabaseError:
                log.warning("token table unavailable; refusing the tokens stored there")
                return None
            for expected in stored.values():
                matched |= secrets.compare_digest(digest, expected.lower())
        if not matched:
            return None
        return AccessToken(token=token, client_id="health-mcp", scopes=[])
