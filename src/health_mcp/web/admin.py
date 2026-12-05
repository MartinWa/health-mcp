"""Django's admin is the account page: the three sibling apps already do the same.

Accounts live under Authentication and Authorization, so nothing here re-implements
creating, disabling, promoting or deleting a user. Settings are here too, because the
writes block has no other editor now that the document is a row.
"""

from __future__ import annotations

import logging
from typing import Any

from asgiref.sync import async_to_sync
from django import forms
from django.contrib import admin

from health_mcp import runtime
from health_mcp.config import SettingsDocument

from .models import SettingsRow, Token

log = logging.getLogger(__name__)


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
        """Only before the first row exists: the table is a singleton.

        A fresh install has no document until a page saves one, and the writes block is
        the one thing only this form can edit, so the first row has to be creatable here.
        """
        return not SettingsRow.objects.exists()

    def has_delete_permission(self, request: Any, obj: Any = None) -> bool:
        return False

    def save_model(self, request: Any, obj: Any, form: Any, change: Any) -> None:
        super().save_model(request, obj, form, change)
        _apply_live()


def _apply_live() -> None:
    """Apply a saved document to the running server, so a writes change needs no restart."""
    mcp = runtime.mcp
    if mcp is None:
        return
    try:
        async_to_sync(mcp.reload_sources)()  # type: ignore[attr-defined]
    except Exception as exc:
        log.warning("the settings were saved but could not be applied: %s", exc)
