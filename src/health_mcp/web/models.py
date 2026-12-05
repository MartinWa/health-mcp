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

from health_mcp.config import SETTINGS_ROW, hash_token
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
    token = (
        Token.objects.filter(digest=digest, user__is_active=True, revoked__isnull=True)
        .select_related("user")
        .first()
    )
    if token is None or not token.is_active():
        return None
    return f"{token.user.username}:{token.name}"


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
    """One source's stored configuration. Its token is `MultiFernet` ciphertext.

    The column is the only place a token exists, and `token` is the only way to read
    it: `__str__` and the default `__repr__` name the row and nothing else. Everything
    else about a source — its url, its ids, whether it is switched on — belongs to the
    settings document, and this table holds nothing that could disagree with it.
    """

    name = models.CharField(max_length=32, unique=True, choices=[(n, n) for n in SOURCE_NAMES])
    _encrypted_token = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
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
    """The whole settings document, as `config.SettingsDocument` validated JSON.

    One row, pinned to `SETTINGS_ROW` in `save`, so the table cannot hold a second
    document that would be silently ignored. The pydantic document stays the only
    reader and the only validator of this column.
    """

    id = models.PositiveSmallIntegerField(primary_key=True, default=SETTINGS_ROW, editable=False)
    document = models.JSONField(default=dict)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Settings"
        verbose_name_plural = "Settings"

    def __str__(self) -> str:
        return "settings"

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.pk = SETTINGS_ROW
        super().save(*args, **kwargs)
