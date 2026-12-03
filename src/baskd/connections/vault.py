"""Encryption of provider tokens at rest (``cryptography``'s Fernet: AES-128-CBC + HMAC).

The key comes from ``BASKD_TOKEN_ENCRYPTION_KEYS`` (Secret Manager when deployed), never from
the database that holds the ciphertext. Several comma-separated keys allow rotation: the
first encrypts, all of them decrypt; drop an old key once ``rotate`` has rewritten every row.

It protects against someone who reads the database or a backup. It does not protect against
someone who can read the API service's environment: that process must be able to decrypt.
"""

from __future__ import annotations

from cryptography.fernet import Fernet, InvalidToken, MultiFernet


class TokenUnreadable(Exception):
    """A stored token cannot be decrypted with any configured key."""


class TokenCipher:
    def __init__(self, keys: str) -> None:
        """``keys``: one or more Fernet keys (``Fernet.generate_key()``), comma separated."""
        parts = [part.strip() for part in keys.split(",") if part.strip()]
        if not parts:
            raise ValueError("at least one token-encryption key is required")
        try:
            self._fernet = MultiFernet([Fernet(part.encode()) for part in parts])
        except (ValueError, TypeError) as error:
            raise ValueError(
                "token-encryption keys must be url-safe base64 of 32 bytes (Fernet keys)"
            ) from error

    def encrypt(self, secret: str) -> str:
        return self._fernet.encrypt(secret.encode()).decode()

    def decrypt(self, ciphertext: str) -> str:
        try:
            return self._fernet.decrypt(ciphertext.encode()).decode()
        except (InvalidToken, ValueError, TypeError) as error:
            raise TokenUnreadable("stored token cannot be decrypted") from error

    def rotate(self, ciphertext: str) -> str:
        """The same secret re-encrypted under the first (newest) key."""
        return self.encrypt(self.decrypt(ciphertext))


def generate_key() -> str:
    """A new key for ``BASKD_TOKEN_ENCRYPTION_KEYS``."""
    return Fernet.generate_key().decode()
