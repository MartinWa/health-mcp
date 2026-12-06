"""Two accounts' documents and source tokens never reach each other."""

from __future__ import annotations

import json
from typing import Any

import pytest
from django.core.exceptions import ImproperlyConfigured
from helpers import owner

from health_mcp.config import SettingsDocument, default_user, read_settings, save_settings
from health_mcp.web.models import SettingsRow, SourceConfig
from health_mcp.web.source_config import get_source_config, set_source_config

pytestmark = pytest.mark.django_db

A = "synthetic-account-a"
B = "synthetic-account-b"


def accounts() -> tuple[Any, Any]:
    return owner(A), owner(B)


def test_reading_settings_returns_that_accounts_document():
    a, b = accounts()
    document_a = SettingsDocument.model_validate({"categories": {"disabled": ["sleep"]}})
    document_b = SettingsDocument.model_validate({"writes": {"collections": ["notes"]}})

    save_settings(a, document_a)
    save_settings(b, document_b)

    assert read_settings(a) == document_a
    assert read_settings(b) == document_b


def test_a_save_leaves_the_other_accounts_row_byte_identical():
    a, b = accounts()
    save_settings(
        b,
        SettingsDocument.model_validate({"sources": {"strong": {"url": "https://b.test"}}}),
    )
    row_b = SettingsRow.objects.get(user=b)
    before = (json.dumps(row_b.document, sort_keys=True), row_b.updated_at)

    save_settings(a, SettingsDocument.model_validate({"categories": {"disabled": ["sleep"]}}))

    row_b.refresh_from_db()
    assert (json.dumps(row_b.document, sort_keys=True), row_b.updated_at) == before
    assert read_settings(b).sources["strong"].url == "https://b.test"


def test_a_token_written_for_one_account_is_not_read_for_the_other():
    a, b = accounts()

    set_source_config(a, "omron", token="synthetic-a-token")

    row = get_source_config(a, "omron")
    assert row is not None
    assert row.token == "synthetic-a-token"
    assert get_source_config(b, "omron") is None


def test_the_same_source_name_may_exist_for_both_accounts():
    a, b = accounts()

    set_source_config(a, "omron", token="synthetic-a-token")
    set_source_config(b, "omron", token="synthetic-b-token")

    assert get_source_config(a, "omron").token == "synthetic-a-token"
    assert get_source_config(b, "omron").token == "synthetic-b-token"
    assert SourceConfig.objects.filter(name="omron").count() == 2
    assert (
        SourceConfig.objects.get(user=a, name="omron")._encrypted_token
        != SourceConfig.objects.get(user=b, name="omron")._encrypted_token
    )


def test_clearing_one_accounts_token_leaves_the_other_stored():
    a, b = accounts()
    set_source_config(a, "omron", token="synthetic-a-token")
    set_source_config(b, "omron", token="synthetic-b-token")

    set_source_config(a, "omron", token=None)

    assert get_source_config(a, "omron").has_token is False
    assert get_source_config(b, "omron").token == "synthetic-b-token"


def test_default_user_refuses_when_no_account_exists():
    with pytest.raises(ImproperlyConfigured, match="No account exists"):
        default_user()


def test_default_user_is_the_only_active_account():
    a = owner(A)

    assert default_user() == a


def test_default_user_refuses_to_guess_between_two_accounts():
    accounts()

    with pytest.raises(ImproperlyConfigured, match="HEALTH_MCP_USER"):
        default_user()


def test_default_user_follows_the_variable_when_two_accounts_exist(monkeypatch):
    a, b = accounts()

    monkeypatch.setenv("HEALTH_MCP_USER", B)
    assert default_user() == b

    monkeypatch.setenv("HEALTH_MCP_USER", A)
    assert default_user() == a


def test_default_user_refuses_a_variable_naming_no_account(monkeypatch):
    owner(A)
    monkeypatch.setenv("HEALTH_MCP_USER", "synthetic-account-missing")

    with pytest.raises(ImproperlyConfigured, match="synthetic-account-missing"):
        default_user()


def test_default_user_refuses_a_variable_naming_an_inactive_account(monkeypatch):
    owner(A)
    inactive = owner("synthetic-account-inactive")
    inactive.is_active = False
    inactive.save()
    monkeypatch.setenv("HEALTH_MCP_USER", "synthetic-account-inactive")

    with pytest.raises(ImproperlyConfigured, match="synthetic-account-inactive"):
        default_user()
