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
    """The tokens one server accepts: one account's own, and its configured digests.

    A verifier is bound to the account whose server it guards, and refuses every other
    account's token. That is what keeps a misrouted request from reading another account's
    data: `account=None` is the anonymous server, which accepts no stored token at all.
    """

    def __init__(self, digests: Mapping[str, str], account: Any | None = None) -> None:
        super().__init__()
        self.digests = {name: digest.lower() for name, digest in digests.items()}
        self.account = account

    async def verify_token(self, token: str) -> AccessToken | None:
        digest = hash_token(token)
        for candidate, expected in self.digests.items():
            if secrets.compare_digest(digest, expected):
                if self.account is not None and not await sync_to_async(
                    account_is_active, thread_sensitive=True
                )(self.account.pk):
                    return None
                return AccessToken(token=token, client_id=candidate, scopes=[])
        if self.account is None:
            return None
        identity = await sync_to_async(stored_identity_for, thread_sensitive=True)(
            digest, self.account.pk
        )
        if identity is None:
            return None
        return AccessToken(token=token, client_id=identity, scopes=[])


def account_is_active(pk: int) -> bool:
    """Whether this account is still an active one, read fresh from the table."""
    from django.contrib.auth.models import User

    return User.objects.filter(pk=pk, is_active=True).exists()


def stored_identity_for(digest: str, account_pk: int) -> str | None:
    """`username:token-name` for that account's live stored token, or None."""
    from health_mcp.web.models import token_identity_for

    return _read(token_identity_for, digest, account_pk)


def stored_account(digest: str) -> Any | None:
    """The account the live stored token with this digest belongs to, or None."""
    from health_mcp.web.models import token_account

    return _read(token_account, digest)


def _read(read: Callable[..., Any], digest: str, *args: Any) -> Any:
    """Read the token table in a worker thread and refuse it rather than raise.

    The connection is that thread's own, so it can be stale after a database restart
    and stay broken for the rest of the process without this.
    """
    from django.db import Error, close_old_connections

    try:
        close_old_connections()
        return read(digest, *args)
    except Error:
        log.warning("token table unavailable; refusing the tokens stored there")
        return None
