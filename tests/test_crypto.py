"""Unit tests for app.crypto and Settings encryption key validation."""

from __future__ import annotations

import pytest
from cryptography.fernet import Fernet

from app.config import Settings, get_settings
from app.crypto import decrypt_secret, encrypt_secret


def test_fernet_round_trip() -> None:
    key = Fernet.generate_key().decode("utf-8")
    plaintext = "zerodha_super_secret_access_token_123"

    ciphertext = encrypt_secret(plaintext, key)

    assert ciphertext != plaintext
    assert decrypt_secret(ciphertext, key) == plaintext


def test_decrypt_invalid_token_raises_without_leaking_secrets() -> None:
    key = Fernet.generate_key().decode("utf-8")
    other_key = Fernet.generate_key().decode("utf-8")
    plaintext = "sensitive_api_secret_xyz"
    ciphertext = encrypt_secret(plaintext, key)

    with pytest.raises(ValueError, match="^Failed to decrypt credential$") as exc_info:
        decrypt_secret(ciphertext, other_key)

    message = str(exc_info.value)
    assert plaintext not in message
    assert key not in message
    assert other_key not in message


def test_decrypt_corrupted_ciphertext_raises_value_error() -> None:
    key = Fernet.generate_key().decode("utf-8")

    with pytest.raises(ValueError, match="^Failed to decrypt credential$"):
        decrypt_secret("not-a-valid-fernet-token", key)


def test_invalid_or_empty_key_rejected() -> None:
    with pytest.raises(ValueError):
        encrypt_secret("secret", "")

    with pytest.raises(ValueError):
        encrypt_secret("secret", "invalid-base64-key")


def test_settings_encryption_key_validation() -> None:
    valid_key = Fernet.generate_key().decode("utf-8")

    # Empty ENCRYPTION_KEY is allowed until explicitly required.
    empty_settings = Settings(_env_file=None, ENCRYPTION_KEY="")
    with pytest.raises(ValueError, match="ENCRYPTION_KEY is required"):
        empty_settings.require_encryption_key()

    # Non-empty invalid ENCRYPTION_KEY fails validation immediately.
    with pytest.raises(ValueError, match="valid base64 Fernet key"):
        Settings(_env_file=None, ENCRYPTION_KEY="bad-key-value")

    # Valid key passes both construction and require_encryption_key().
    valid_settings = Settings(_env_file=None, ENCRYPTION_KEY=valid_key)
    assert valid_settings.require_encryption_key() == valid_key


def test_get_settings_is_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    get_settings.cache_clear()
    monkeypatch.setenv("DRY_RUN", "true")
    first = get_settings()
    second = get_settings()
    assert first is second
    get_settings.cache_clear()
