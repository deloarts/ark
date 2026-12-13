"""Encryption of the secrets Ark keeps in /state, keyed from ARK_SECRET_KEY."""

import base64

from cryptography.fernet import Fernet
from cryptography.fernet import InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from ark.errors import ArkError


def _fernet(key: str) -> Fernet:
    derived = HKDF(
        algorithm=hashes.SHA256(), length=32, salt=b"ark-state", info=b"ark-state-secrets-v1"
    ).derive(key.encode())
    return Fernet(base64.urlsafe_b64encode(derived))


class SecretBox:
    """Encrypts with the current key and decrypts with the current or the previous one."""

    def __init__(self, key: str, previous: str | None = None) -> None:
        self._current = _fernet(key)
        self._previous = _fernet(previous) if previous else None
        self.used_previous = False

    def encrypt(self, value: str) -> str:
        return self._current.encrypt(value.encode()).decode()

    def decrypt(self, token: str) -> str:
        try:
            return self._current.decrypt(token.encode()).decode()
        except InvalidToken:
            if self._previous is None:
                raise ArkError("state_key", "A stored secret cannot be decrypted.") from None
        try:
            value = self._previous.decrypt(token.encode()).decode()
        except InvalidToken:
            raise ArkError("state_key", "A stored secret cannot be decrypted.") from None
        self.used_previous = True
        return value
