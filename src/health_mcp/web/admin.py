"""Django's admin is the account page: the three sibling apps already do the same.

Accounts live under Authentication and Authorization, so nothing here re-implements
creating, disabling, promoting or deleting a user. Settings are here too, because the
writes block has no other editor now that the document is a row.
"""

from __future__ import annotations

from typing import Any

from django import forms
from django.contrib import admin

from health_mcp.config import SettingsDocument

from .models import SettingsRow, Token


@admin.register(Token)
class TokenAdmin(admin.ModelAdmin):  # type: ignore[type-arg]
    list_display = ("name", "user", "prefix", "created", "expires", "revoked")
    list_filter = ("user",)
    search_fields = ("name", "user__username")
    readonly_fields = ("prefix", "digest", "created")

    def has_add_permission(self, request: Any) -> bool:
        return False


class SettingsRowForm(forms.ModelForm):
    """Validate through `SettingsDocument`, so the admin cannot store what the pages refuse."""

    class Meta:
        model = SettingsRow
        fields = ("document",)

    def clean_document(self) -> Any:
        value = self.cleaned_data["document"]
        try:
            return SettingsDocument.model_validate(value).model_dump(mode="json")
        except ValueError as exc:
            raise forms.ValidationError(str(exc)) from exc


@admin.register(SettingsRow)
class SettingsRowAdmin(admin.ModelAdmin):  # type: ignore[type-arg]
    form = SettingsRowForm
    readonly_fields = ("updated_at",)

    def has_add_permission(self, request: Any) -> bool:
        return False

    def has_delete_permission(self, request: Any, obj: Any = None) -> bool:
        return False
