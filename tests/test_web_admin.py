"""Django's admin is the account page: the settings documents and the tokens are the pages' own."""

from __future__ import annotations

import pytest
from django.contrib import admin
from django.contrib.auth.models import User

from health_mcp.web.models import SettingsRow, Token

pytestmark = pytest.mark.django_db


def test_the_admin_carries_no_health_mcp_model() -> None:
    """The user admin stays; this app's tables are the pages' own, so none is registered."""
    assert "web" not in {model._meta.app_label for model in admin.site._registry}
    assert not admin.site.is_registered(SettingsRow)
    assert not admin.site.is_registered(Token)


def test_the_user_admin_is_still_there() -> None:
    assert admin.site.is_registered(User)
