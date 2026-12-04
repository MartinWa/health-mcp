"""Django's admin is the account page: the three sibling apps already do the same.

Accounts live under Authentication and Authorization, so nothing here re-implements
creating, disabling, promoting or deleting a user.
"""

from __future__ import annotations

from typing import Any

from django.contrib import admin

from .models import Token


@admin.register(Token)
class TokenAdmin(admin.ModelAdmin):  # type: ignore[type-arg]
    list_display = ("name", "user", "prefix", "created", "expires", "revoked")
    list_filter = ("user",)
    search_fields = ("name", "user__username")
    readonly_fields = ("prefix", "digest", "created")

    def has_add_permission(self, request: Any) -> bool:
        return False
