"""The loader builds one account's `Settings` from that account's row and tokens alone."""

from __future__ import annotations

from typing import Any

import pytest
from helpers import owner

from health_mcp.config import SettingsDocument, load_settings, save_settings
from health_mcp.web.source_config import set_source_config

pytestmark = pytest.mark.django_db

A = "synthetic-loader-a"
B = "synthetic-loader-b"


def omron_document(url: str) -> SettingsDocument:
    return SettingsDocument.model_validate({"sources": {"omron": {"url": url}}})


def configured(username: str, url: str, token: str) -> Any:
    account = owner(username)
    save_settings(account, omron_document(url))
    set_source_config(account, "omron", token=token)
    return account


def test_each_account_loads_its_own_document_and_its_own_token():
    a = configured(A, "https://omron-a.test", "synthetic-omron-a-token")
    b = configured(B, "https://omron-b.test", "synthetic-omron-b-token")

    loaded_a = load_settings(a)
    loaded_b = load_settings(b)

    assert loaded_a is not loaded_b
    assert loaded_a.omron_api_url == "https://omron-a.test"
    assert loaded_a.omron_api_token.get_secret_value() == "synthetic-omron-a-token"
    assert loaded_b.omron_api_url == "https://omron-b.test"
    assert loaded_b.omron_api_token.get_secret_value() == "synthetic-omron-b-token"


def test_one_accounts_token_never_fills_anothers_source():
    a = configured(A, "https://omron-a.test", "synthetic-omron-a-token")
    b = owner(B)
    save_settings(b, omron_document("https://omron-b.test"))

    assert load_settings(a).omron_api_token.get_secret_value() == "synthetic-omron-a-token"
    assert load_settings(b).omron_api_url == "https://omron-b.test"
    assert load_settings(b).omron_api_token is None


def test_clearing_one_accounts_token_leaves_the_other_loadable():
    a = configured(A, "https://omron-a.test", "synthetic-omron-a-token")
    b = configured(B, "https://omron-b.test", "synthetic-omron-b-token")

    set_source_config(b, "omron", token=None)

    assert load_settings(a).omron_api_token.get_secret_value() == "synthetic-omron-a-token"
    assert load_settings(b).omron_api_token is None
