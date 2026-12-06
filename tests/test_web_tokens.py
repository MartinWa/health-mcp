"""The token page and the Token table: the secret is shown once, and a digest is what stays."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from datetime import timedelta

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from health_mcp.web.models import Token, issue, revoke, token_identity

pytestmark = pytest.mark.django_db

PASSWORD = "synthetic-passphrase"
USER = "synthetic-user"


@pytest.fixture
def member() -> User:
    return User.objects.create_user(USER, password=PASSWORD)


def test_the_secret_is_not_stored_and_the_digest_is(member: User) -> None:
    token, secret = issue(member, "laptop-agent", days=90)

    assert secret not in token.digest
    assert token.digest == hashlib.sha256(secret.encode()).hexdigest()
    assert token.prefix == secret[:8]
    assert token.is_active()


def test_a_name_cannot_be_reused(member: User) -> None:
    issue(member, "laptop-agent")
    with pytest.raises(ValueError, match="already exists"):
        issue(member, "laptop-agent")


def test_a_bad_expiry_is_refused(member: User) -> None:
    with pytest.raises(ValueError, match="1-3650 days"):
        issue(member, "laptop-agent", days=0)


def test_an_expired_token_is_not_active(member: User) -> None:
    token, _ = issue(member, "old")
    token.expires = timezone.now() - timedelta(days=1)
    token.save()
    assert not token.is_active()


def test_a_revoked_token_leaves_the_active_set(member: User) -> None:
    token, _ = issue(member, "laptop-agent")
    assert token_identity(token.digest) == f"{USER}:laptop-agent"

    revoke(token)

    assert token.revoked is not None
    assert token_identity(token.digest) is None


def test_a_disabled_account_takes_its_tokens_with_it(member: User) -> None:
    token, _ = issue(member, "laptop-agent")
    member.is_active = False
    member.save()
    assert token_identity(token.digest) is None


def test_the_page_shows_a_new_secret_once(member: User) -> None:
    client = Client()
    assert client.login(username=USER, password=PASSWORD)

    posted = client.post("/tokens", {"action": "create", "name": "laptop-agent"})
    assert posted.status_code == 303
    created = client.get(posted.headers["location"])
    secret = created.context["secret"]

    assert secret and created.context["ok"] is True
    again = client.get("/tokens")
    assert again.context["secret"] is None
    assert "laptop-agent" in again.content.decode()


def test_the_page_revokes_a_token(member: User) -> None:
    token, _ = issue(member, "laptop-agent")
    client = Client()
    client.login(username=USER, password=PASSWORD)

    posted = client.post("/tokens", {"action": "revoke", "name": "laptop-agent"})
    assert posted.status_code == 303

    response = client.get(posted.headers["location"])
    assert response.context["ok"] is True
    token.refresh_from_db()
    assert token.revoked is not None


def test_another_users_token_is_not_reachable(member: User) -> None:
    other = User.objects.create_user("someone-else", password=PASSWORD)
    issue(other, "their-token")
    client = Client()
    client.login(username=USER, password=PASSWORD)

    response = client.post("/tokens", {"action": "revoke", "name": "their-token"})

    assert response.status_code == 404
    assert Token.objects.get(name="their-token").revoked is None


def test_a_bad_expiry_is_reported_on_the_page(member: User) -> None:
    client = Client()
    client.login(username=USER, password=PASSWORD)

    response = client.post("/tokens", {"action": "create", "name": "x", "days": "0"})

    assert response.status_code == 400
    assert "1-3650 days" in response.content.decode()


def test_an_environment_token_survives_an_unreadable_table(monkeypatch, caplog, member) -> None:
    from django.db import OperationalError

    from health_mcp.mcp_auth import DatabaseTokenVerifier

    def unreadable(digest, account_pk):
        raise OperationalError("unable to open database file")

    monkeypatch.setattr("health_mcp.web.models.token_identity_for", unreadable)
    verifier = DatabaseTokenVerifier(
        {"ci": hashlib.sha256(b"synthetic-token").hexdigest()}, account=member
    )

    assert asyncio.run(verifier.verify_token("synthetic-token")) is not None
    with caplog.at_level(logging.WARNING):
        assert asyncio.run(verifier.verify_token("wrong-token")) is None
    assert "token table unavailable" in caplog.text


def test_a_name_taken_by_a_racing_insert_is_a_refusal_not_a_500(monkeypatch, member: User) -> None:
    """The page checks the name first, but a double submit can pass both checks."""
    from django.db import IntegrityError

    def raced(**fields):
        raise IntegrityError("UNIQUE constraint failed: web_token.name")

    monkeypatch.setattr(Token.objects, "create", raced)

    with pytest.raises(ValueError, match="already exists"):
        issue(member, "laptop-agent")
