"""Signed indexes, an optional hardening: once the operator creates an Ed25519 key in /state
with `ark signing-key`, Ark signs every index it writes with it.

The index holds the hashes of the dump, the manifest and every content, so a valid signature
on it authenticates the whole backup. The signature sits next to the index as index.json.sig,
a one line text naming the public key and carrying the signature over the index's exact bytes.
Verify and restore accept an index only when a key from ARK_TRUSTED_SIGNING_KEYS signed it,
when that list is set; whoever can write the backup folder but not read /state cannot produce
such a signature.

The private key never leaves /state and is never logged. Its public half in text form
(`ark-ed25519:` followed by the unpadded URL-safe base64 of the 32 key bytes) is what the
operator stores offline and lists as trusted.
"""

import base64
import binascii
import contextlib
import logging
import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from ark.errors import ArkError
from ark.state.atomic import fsync_dir

log = logging.getLogger(__name__)

KEY_FILE = "signing-key.pem"
PUBLIC_PREFIX = "ark-ed25519:"
SIGNATURE_TAG = "ark-signature-v1"
# Signed bytes start with this context, so an index signature can never be reused as a
# signature over anything else Ark might sign later.
CONTEXT = b"ark-index-v1\x00"
MAX_SIGNATURE_BYTES = 4096

Status = Literal["valid", "unsigned", "invalid", "untrusted"]


@dataclass(frozen=True)
class SignatureCheck:
    """The outcome of checking an index's signature, with the key that signed it if known."""

    status: Status
    key: str | None = None

    @property
    def valid(self) -> bool:
        return self.status == "valid"

    def describe(self) -> str:
        if self.status == "unsigned":
            return "index.json.sig is missing"
        if self.status == "untrusted":
            return f"index.json is signed by {self.key}, which is not a trusted key"
        if self.status == "invalid":
            return "index.json does not match its signature"
        return "index.json is signed"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def public_text(key: Ed25519PublicKey) -> str:
    raw = key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return PUBLIC_PREFIX + _b64(raw)


def parse_public(text: str) -> Ed25519PublicKey:
    """Reads a public key in Ark's text form; raises ValueError when it is not one."""
    text = text.strip()
    if not text.startswith(PUBLIC_PREFIX):
        raise ValueError("not an Ark signing key")
    try:
        raw = _unb64(text[len(PUBLIC_PREFIX) :])
    except (binascii.Error, ValueError) as exc:
        raise ValueError("not an Ark signing key") from exc
    if len(raw) != 32:
        raise ValueError("not an Ark signing key")
    return Ed25519PublicKey.from_public_bytes(raw)


def parse_trusted(value: str | None) -> tuple[str, ...] | None:
    """The trusted keys of a comma separated list in canonical text form, or None when the
    list is empty. Raises ArkError on a value that is not a key."""
    if value is None:
        return None
    keys: list[str] = []
    for item in value.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            canonical = public_text(parse_public(item))
        except ValueError:
            raise ArkError(
                "invalid_settings",
                "ARK_TRUSTED_SIGNING_KEYS lists public keys such as ark-ed25519:..., separated"
                " by commas.",
            ) from None
        if canonical not in keys:
            keys.append(canonical)
    return tuple(keys) or None


# The key in /state


def key_path(state_dir: Path) -> Path:
    return state_dir / KEY_FILE


def _private_pem(key: Ed25519PrivateKey) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


def _write_private(path: Path, key: Ed25519PrivateKey) -> Path:
    """Writes a new key to a private partial file next to path, synced, and returns it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(f"{path.name}.{os.getpid()}.partial")
    with contextlib.suppress(FileNotFoundError):
        partial.unlink()
    fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(_private_pem(key))
        handle.flush()
        os.fsync(handle.fileno())
    return partial


def _read_private(path: Path) -> Ed25519PrivateKey:
    try:
        key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    except (ValueError, TypeError) as exc:
        raise ArkError("signing_failed", f"The signing key {path.name} is damaged.") from exc
    if not isinstance(key, Ed25519PrivateKey):
        raise ArkError("signing_failed", f"The signing key {path.name} is not an Ed25519 key.")
    return key


def load(state_dir: Path) -> Ed25519PrivateKey | None:
    """The signing key in state_dir, or None when the operator has not created one. A key file
    that is present but unusable raises signing_failed, since the operator opted in."""
    path = key_path(state_dir)
    try:
        return _read_private(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ArkError("signing_failed", f"The signing key cannot be read: {exc.strerror}") from exc


def load_or_create(state_dir: Path) -> Ed25519PrivateKey:
    """The signing key in state_dir, created when missing. Creation links the new file into
    place, so of two processes creating it at once both end up with the same key."""
    path = key_path(state_dir)
    key = load(state_dir)
    if key is not None:
        return key
    try:
        partial = _write_private(path, Ed25519PrivateKey.generate())
        try:
            os.link(partial, path)
            log.info("Created a new signing key in %s.", path.parent)
        except FileExistsError:
            pass
        finally:
            partial.unlink()
        fsync_dir(path.parent)
        return _read_private(path)
    except OSError as exc:
        raise ArkError(
            "signing_failed", f"The signing key cannot be created: {exc.strerror}"
        ) from exc


def rotate(state_dir: Path) -> tuple[str | None, str]:
    """Replaces the signing key with a new one and returns the old and the new public key.
    Signatures made with the old key stay valid for whoever still trusts its public key."""
    path = key_path(state_dir)
    old: str | None = None
    with contextlib.suppress(FileNotFoundError):
        old = public_text(_read_private(path).public_key())
    key = Ed25519PrivateKey.generate()
    partial = _write_private(path, key)
    partial.replace(path)
    fsync_dir(path.parent)
    return old, public_text(key.public_key())


# Signing and checking


def sign(key: Ed25519PrivateKey, data: bytes) -> bytes:
    """The content of index.json.sig for an index of these bytes."""
    signature = key.sign(CONTEXT + data)
    return f"{SIGNATURE_TAG} {public_text(key.public_key())} {_b64(signature)}\n".encode()


def check(data: bytes, signature: bytes | None, trusted: Sequence[str] | None) -> SignatureCheck:
    """Checks a signature file against the index bytes. Without trusted keys a signature
    that verifies under the key it names is valid; with them that key must be listed too."""
    if signature is None:
        return SignatureCheck("unsigned")
    try:
        tag, named, encoded = signature.decode("ascii").split()
        if tag != SIGNATURE_TAG:
            return SignatureCheck("invalid")
        public = parse_public(named)
        public.verify(_unb64(encoded), CONTEXT + data)
    except (UnicodeDecodeError, ValueError, binascii.Error, InvalidSignature):
        return SignatureCheck("invalid")
    key = public_text(public)
    if trusted is not None and key not in trusted:
        return SignatureCheck("untrusted", key)
    return SignatureCheck("valid", key)
