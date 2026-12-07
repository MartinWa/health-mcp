"""The `/mcp` verifier: which consumer a bearer token belongs to, and what a miss costs."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

import pytest
from django.contrib.auth.models import User
from django.utils import timezone

from health_mcp.config import hash_token
from health_mcp.mcp_auth import DatabaseTokenVerifier
from health_mcp.web.models import issue, revoke, token_identity_for

# The token check reads the table from a worker thread, so each test commits.
pytestmark = pytest.mark.django_db(transaction=True)

USER = "synthetic-user"
PASSWORD = "synthetic-pw"
ENV_TOKEN = "synthetic-env"
ENV_NAME = "synthetic-consumer"
WRONG = "synthetic-wrong-token"


@pytest.fixture
def member() -> User:
    return User.objects.create_user(USER, password=PASSWORD)


@pytest.fixture
def verifier(member: User) -> DatabaseTokenVerifier:
    """One account's verifier: its environment digest, and the rows the table holds for it."""
    return DatabaseTokenVerifier({ENV_NAME: hash_token(ENV_TOKEN)}, account=member)


def verify(verifier: DatabaseTokenVerifier, token: str):
    return asyncio.run(verifier.verify_token(token))


def test_an_environment_token_names_its_consumer(verifier: DatabaseTokenVerifier) -> None:
    granted = verify(verifier, ENV_TOKEN)

    assert granted is not None
    assert granted.client_id == ENV_NAME
    assert granted.token == ENV_TOKEN
    assert granted.scopes == []


def test_a_table_token_names_its_account_and_token_name(
    verifier: DatabaseTokenVerifier, member: User
) -> None:
    _, secret = issue(member, "synthetic-laptop")

    granted = verify(verifier, secret)

    assert granted is not None
    assert granted.client_id == f"{USER}:synthetic-laptop"


def test_a_wrong_token_is_refused(verifier: DatabaseTokenVerifier, member: User) -> None:
    issue(member, "synthetic-laptop")

    assert verify(verifier, WRONG) is None


def test_a_revoked_token_is_refused(verifier: DatabaseTokenVerifier, member: User) -> None:
    token, secret = issue(member, "synthetic-laptop")
    assert verify(verifier, secret) is not None

    revoke(token)

    assert verify(verifier, secret) is None


def test_an_expired_token_is_refused(verifier: DatabaseTokenVerifier, member: User) -> None:
    token, secret = issue(member, "synthetic-laptop")
    token.expires = timezone.now() - timedelta(days=1)
    token.save(update_fields=["expires"])

    assert verify(verifier, secret) is None


def test_a_disabled_account_is_refused(verifier: DatabaseTokenVerifier, member: User) -> None:
    _, secret = issue(member, "synthetic-laptop")
    member.is_active = False
    member.save(update_fields=["is_active"])

    assert verify(verifier, secret) is None


def test_another_accounts_token_is_refused(member: User) -> None:
    """A verifier serves one account: another account's live token is not a pass."""
    other = User.objects.create_user("synthetic-other", password=PASSWORD)
    _token, secret = issue(other, "synthetic-laptop")
    verifier = DatabaseTokenVerifier({}, account=member)

    assert verify(verifier, secret) is None


def test_a_verifier_without_an_account_refuses_every_stored_token(member: User) -> None:
    """The anonymous server's verifier: no account, so no stored token is ever a pass."""
    _token, secret = issue(member, "synthetic-laptop")
    verifier = DatabaseTokenVerifier({})

    assert verify(verifier, secret) is None


def test_a_database_error_is_refused_not_raised(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    verifier: DatabaseTokenVerifier,
) -> None:
    """`InterfaceError` is a sibling of `DatabaseError`, and both have to end as a 401."""
    from django.db import InterfaceError

    def unusable(digest: str, account_pk: int) -> str | None:
        raise InterfaceError("connection already closed")

    monkeypatch.setattr("health_mcp.web.models.token_identity_for", unusable)

    with caplog.at_level(logging.WARNING):
        assert verify(verifier, WRONG) is None

    assert "was unavailable while authorizing" in caplog.text


def test_a_failed_account_read_answers_not_active(monkeypatch) -> None:
    """A liveness check that cannot read the table refuses, not raises.

    A raise here would be a 500 on an environment token whose account cannot be read.
    """
    from django.contrib.auth.models import User
    from django.db import OperationalError

    from health_mcp.mcp_auth import account_is_active

    def unreadable(*args, **kwargs):
        raise OperationalError("unable to open database file")

    monkeypatch.setattr(User.objects, "filter", unreadable)

    assert account_is_active(1) is False


def test_an_environment_token_asks_the_token_table_nothing(
    django_assert_num_queries, verifier: DatabaseTokenVerifier
) -> None:
    with django_assert_num_queries(0):
        assert verify(verifier, ENV_TOKEN) is not None


def test_the_lookup_is_one_indexed_probe_rather_than_a_scan(
    django_assert_num_queries, member: User
) -> None:
    """The read runs in a worker thread, out of reach of the query capture, so the
    lookup a miss costs is pinned here: one row, however many tokens the table holds."""
    for index in range(20):
        issue(member, f"synthetic-token-{index}")
    _, secret = issue(member, "synthetic-laptop")
    digest = hash_token(secret)

    with django_assert_num_queries(1) as captured:
        assert token_identity_for(digest, member.pk) == f"{USER}:synthetic-laptop"

    assert "digest" in captured.captured_queries[0]["sql"]


def test_the_lookup_of_an_unknown_digest_is_one_probe(
    django_assert_num_queries, member: User
) -> None:
    with django_assert_num_queries(1):
        assert token_identity_for(hash_token(WRONG), member.pk) is None


def test_the_verifier_asks_the_table_once_per_token_and_never_scans_it(
    monkeypatch, member: User
) -> None:
    """A scan would call the lookup once per request too, so the lookup itself is counted:
    the guarantee is that the verifier reaches the table exactly once and reads one row."""
    from health_mcp.web import models

    seen: list[str] = []
    lookup = models.token_identity_for

    def counted(digest: str, account_pk: int) -> str | None:
        seen.append(digest)
        return lookup(digest, account_pk)

    monkeypatch.setattr("health_mcp.web.models.token_identity_for", counted)
    verifier = DatabaseTokenVerifier({}, account=member)
    _token, secret = issue(member, "synthetic-laptop")

    assert verify(verifier, secret) is not None
    assert verify(verifier, WRONG) is None

    assert seen == [hash_token(secret), hash_token(WRONG)]
