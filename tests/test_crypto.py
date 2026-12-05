"""Token encryption: the ciphertext is not the secret, and only a held key opens it."""

from __future__ import annotations

import pytest
from cryptography.fernet import InvalidToken

from health_mcp.config import encryption_keys
from health_mcp.crypto import decrypt_secret, encrypt_secret

FIRST = "EuQD9NGoN0cBBR-Llr6bX6xLPo7p_dljwf1YMkhGTMQ="
SECOND = "11x1nQbajnrPI0LIZ0UqDToAnatwT9UKJ7zM3YhR-E8="
THIRD = "_ik3RCSWrw3RkNwAv17hUjPEQb3ey7AiU7GPWDUCdrU="
PLAINTEXT = "synthetic-source-token"


def keys(monkeypatch, *values: str) -> None:
    monkeypatch.setenv("HEALTH_MCP_ENCRYPTION_KEYS", ",".join(values))


def test_a_token_round_trips_and_the_ciphertext_does_not_hold_it(monkeypatch):
    keys(monkeypatch, FIRST)

    sealed = encrypt_secret(PLAINTEXT)

    assert PLAINTEXT not in sealed
    assert decrypt_secret(sealed) == PLAINTEXT


def test_the_same_token_encrypts_differently_twice(monkeypatch):
    keys(monkeypatch, FIRST)

    assert encrypt_secret(PLAINTEXT) != encrypt_secret(PLAINTEXT)


def test_a_second_key_opens_what_the_first_wrote(monkeypatch):
    keys(monkeypatch, FIRST)
    sealed = encrypt_secret(PLAINTEXT)

    keys(monkeypatch, SECOND, FIRST)

    assert decrypt_secret(sealed) == PLAINTEXT


def test_a_key_that_did_not_write_the_value_raises_instead_of_answering(monkeypatch):
    keys(monkeypatch, FIRST)
    sealed = encrypt_secret(PLAINTEXT)

    keys(monkeypatch, THIRD)

    with pytest.raises(InvalidToken):
        decrypt_secret(sealed)


def test_a_missing_key_ring_is_refused_by_name(monkeypatch):
    monkeypatch.delenv("HEALTH_MCP_ENCRYPTION_KEYS", raising=False)
    monkeypatch.setenv("HEALTH_MCP_ENCRYPTION_KEYS_FILE", "")

    with pytest.raises(RuntimeError, match="HEALTH_MCP_ENCRYPTION_KEYS"):
        encryption_keys()


def test_a_value_that_is_not_a_fernet_key_is_refused(monkeypatch):
    keys(monkeypatch, "not-a-key")

    with pytest.raises(RuntimeError, match="not a Fernet key"):
        encryption_keys()


def test_blank_entries_are_dropped_and_order_is_kept(monkeypatch):
    keys(monkeypatch, f" {FIRST} ", "", f"{SECOND},")

    assert encryption_keys() == (FIRST, SECOND)
