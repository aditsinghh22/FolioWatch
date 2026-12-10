"""Fernet symmetric encryption helpers for Zerodha broker credentials."""

from __future__ import annotations

from cryptography.fernet import Fernet, InvalidToken


def _get_fernet(key: str) -> Fernet:
    """Construct a Fernet instance without leaking the key in error messages."""
    if not key:
        raise ValueError("Encryption key is required")
    try:
        return Fernet(key.encode("utf-8"))
    except (ValueError, TypeError):
        raise ValueError("Invalid Fernet encryption key") from None


def encrypt_secret(plaintext: str, key: str) -> str:
    """Encrypt a plaintext secret with the provided base64 Fernet key."""
    fernet = _get_fernet(key)
    return fernet.encrypt(plaintext.encode("utf-8")).decode("utf-8")


def decrypt_secret(ciphertext: str, key: str) -> str:
    """Decrypt a Fernet ciphertext string, raising ValueError on invalid token."""
    fernet = _get_fernet(key)
    try:
        plaintext_bytes = fernet.decrypt(ciphertext.encode("utf-8"))
    except InvalidToken:
        raise ValueError("Failed to decrypt credential") from None
    return plaintext_bytes.decode("utf-8")
