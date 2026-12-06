"""Backwards-compatible security wrapper delegating to SecretCipher without import-time side effects."""

from typing import Optional

from app.backend.security import SecretCipher, is_encrypted_value

_default_cipher = SecretCipher()


def encrypt_password(password: str) -> Optional[str]:
    """Encrypts a password string using the default SecretCipher."""
    return _default_cipher.encrypt(password)


def decrypt_password(encrypted_password: str) -> Optional[str]:
    """Decrypts an encrypted password string using the default SecretCipher."""
    return _default_cipher.decrypt(encrypted_password)


__all__ = ["SecretCipher", "encrypt_password", "decrypt_password", "is_encrypted_value"]
