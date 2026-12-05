"""Symmetric encryption for the source tokens the database stores.

`MultiFernet` (authenticated AES), keyed by `HEALTH_MCP_ENCRYPTION_KEYS` and never by
`SECRET_KEY`: a leaked session key must not open a stored token. A value written under
a key this process does not hold raises instead of decrypting to nonsense. Saving a
token through `/sources` re-encrypts it under the first key, which is what retires an
old one.
"""

from __future__ import annotations

from cryptography.fernet import Fernet, MultiFernet

from .config import encryption_keys


def _cipher() -> MultiFernet:
    """The configured key ring: the first key encrypts, every key can decrypt."""
    return MultiFernet([Fernet(key) for key in encryption_keys()])


def encrypt_secret(value: str) -> str:
    """A token as stored: Fernet ciphertext under the first configured key."""
    return _cipher().encrypt(value.encode("utf-8")).decode("ascii")


def decrypt_secret(value: str) -> str:
    """The token back, from whichever configured key wrote it.

    `InvalidToken` propagates on purpose: a rotated-away key, a wrong key or a
    corrupted column must be loud, never an empty string and never the stored text
    read as the secret itself.
    """
    return _cipher().decrypt(value.encode("ascii")).decode("utf-8")
