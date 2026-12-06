"""Tokens beside Django's own `User`; accounts and sessions are `contrib.auth`'s.

A token is kept as its sha256 digest and an 8-character prefix, so the secret exists
only in the response that created it. Nothing here deletes a row: revoking is the
security action, and the row stays as history.
"""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta
from typing import Any

from cryptography.fernet import InvalidToken
from django.conf import settings
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, models
from django.db.models.signals import pre_delete, pre_save
from django.dispatch import receiver
from django.utils import timezone

from health_mcp.config import hash_token
from health_mcp.crypto import decrypt_secret, encrypt_secret

TOKEN_PREFIX = 8
MAX_TOKEN_NAME = 64
MAX_TOKEN_DAYS = 3650


class Token(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="tokens"
    )
    name = models.CharField(max_length=MAX_TOKEN_NAME)
    prefix = models.CharField(max_length=TOKEN_PREFIX)
    digest = models.CharField(max_length=64, unique=True)
    created = models.DateTimeField(default=timezone.now)
    expires = models.DateTimeField(null=True, blank=True)
    revoked = models.DateTimeField(null=True, blank=True)

    class Meta:
        unique_together = [("user", "name")]
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name

    def is_active(self, moment: datetime | None = None) -> bool:
        if self.revoked is not None:
            return False
        return self.expires is None or self.expires > (moment or timezone.now())


def issue(user: Any, name: str, days: int | None = None) -> tuple[Token, str]:
    """A token and the only copy of its secret."""
    label = name.strip()
    if not label or len(label) > MAX_TOKEN_NAME:
        raise ValueError(f"A token name is 1-{MAX_TOKEN_NAME} characters")
    if Token.objects.filter(user=user, name=label).exists():
        raise ValueError(f"{label!r} already exists")
    if days is not None and not 1 <= days <= MAX_TOKEN_DAYS:
        raise ValueError(f"An expiry is 1-{MAX_TOKEN_DAYS} days")
    secret = secrets.token_urlsafe(32)
    try:
        token = Token.objects.create(
            user=user,
            name=label,
            prefix=secret[:TOKEN_PREFIX],
            digest=hash_token(secret),
            expires=timezone.now() + timedelta(days=days) if days else None,
        )
    except IntegrityError:
        raise ValueError(f"{label!r} already exists") from None
    return token, secret


def revoke(token: Token) -> Token:
    if token.revoked is None:
        token.revoked = timezone.now()
        token.save(update_fields=["revoked"])
    return token


def token_identity(digest: str) -> str | None:
    """`username:token-name` for the one live token with this digest, or None.

    `digest` is unique, so an unknown bearer token costs one indexed probe instead of
    a scan of every token in the table.
    """
    token = _live_token(digest)
    return None if token is None else f"{token.user.username}:{token.name}"


def token_identity_for(digest: str, account_pk: int) -> str | None:
    """`username:token-name` for this one account's live token with this digest, or None.

    A server verifies only the tokens of the account it serves, so one account's token can
    never authenticate against another account's server even if a request is misrouted.
    """
    token = _live_token(digest)
    if token is None or token.user.pk != account_pk:
        return None
    return f"{token.user.username}:{token.name}"


def token_account(digest: str) -> User | None:
    """The active account the one live token with this digest belongs to, or None.

    The `/mcp` gateway routes by this: a token decides which account's sources answer,
    so nothing else may stand in for it.
    """
    token = _live_token(digest)
    return None if token is None else token.user


def _live_token(digest: str) -> Token | None:
    token = (
        Token.objects.filter(digest=digest, user__is_active=True, revoked__isnull=True)
        .select_related("user")
        .first()
    )
    return token if token is not None and token.is_active() else None


def _other_admins(user: Any) -> int:
    return (
        User.objects.filter(is_active=True, is_superuser=True)
        .exclude(pk=getattr(user, "pk", None))
        .count()
    )


@receiver(pre_save, sender=User)
def _keep_an_administrator_on_save(sender: Any, instance: Any, **_: Any) -> None:
    if instance.pk is None:
        return
    previous = (
        sender.objects.filter(pk=instance.pk).values_list("is_superuser", "is_active").first()
    )
    if not previous or not (previous[0] and previous[1]):
        return
    if not (instance.is_superuser and instance.is_active) and not _other_admins(instance):
        raise PermissionDenied("This is the last active administrator; make another one first")


@receiver(pre_delete, sender=User)
def _keep_an_administrator_on_delete(sender: Any, instance: Any, **_: Any) -> None:
    if instance.is_superuser and instance.is_active and not _other_admins(instance):
        raise PermissionDenied("This is the last active administrator; make another one first")


# Source configuration models
SOURCE_NAMES = ("omron", "openwearables", "strong", "records")


class SourceConfig(models.Model):
    """One account's stored configuration for one source. Its token is `MultiFernet`
    ciphertext.

    The column is the only place a token exists, and `token` is the only way to read
    it: `__str__` and the default `__repr__` name the row and nothing else. Everything
    else about a source — its url, its ids, whether it is switched on — belongs to the
    settings document, and this table holds nothing that could disagree with it. A row
    belongs to one account, so two accounts can reach the same source name with their
    own credentials and neither can read the other's.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="source_configs"
    )
    name = models.CharField(max_length=32, choices=[(n, n) for n in SOURCE_NAMES])
    _encrypted_token = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [("user", "name")]
        verbose_name = "Source Configuration"
        verbose_name_plural = "Source Configurations"

    def __str__(self) -> str:
        return self.name

    @property
    def has_token(self) -> bool:
        return bool(self._encrypted_token)

    @property
    def token_readable(self) -> bool:
        """Whether this process holds a key that opens the stored token."""
        if not self._encrypted_token:
            return False
        try:
            decrypt_secret(self._encrypted_token)
        except InvalidToken:
            return False
        return True

    @property
    def token(self) -> str:
        """The stored token, decrypted. A value this key ring cannot open raises."""
        if not self._encrypted_token:
            return ""
        return decrypt_secret(self._encrypted_token)

    @token.setter
    def token(self, value: str | None) -> None:
        self._encrypted_token = encrypt_secret(value) if value else ""


class SettingsRow(models.Model):
    """The whole settings document, one row per account, as validated JSON.

    One row per account, enforced by the one-to-one column, so the table cannot hold a
    second document for the same account that would be silently ignored. The pydantic
    document stays the only reader and the only validator of this column.
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="settings_row"
    )
    document = models.JSONField(default=dict)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Settings"
        verbose_name_plural = "Settings"

    def __str__(self) -> str:
        return "settings"
