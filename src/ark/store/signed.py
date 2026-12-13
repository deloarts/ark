"""Backup indexes on disk: writing index.json, with its signature when a signing key exists,
and checking a backup's index against it with the key primitives of ark.crypto.signing."""

import json
from collections.abc import Sequence
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from ark.crypto.signing import MAX_SIGNATURE_BYTES
from ark.crypto.signing import SignatureCheck
from ark.crypto.signing import check
from ark.crypto.signing import sign
from ark.errors import ArkError
from ark.state.atomic import write_bytes
from ark.store.layout import INDEX
from ark.store.layout import SIGNATURE
from ark.store.layout import Backup
from ark.store.layout import BackupIndex


def index_bytes(index: BackupIndex) -> bytes:
    """The exact bytes Ark writes as index.json."""
    return json.dumps(index.model_dump(), indent=2, sort_keys=True).encode() + b"\n"


def write_index(directory: Path, index: BackupIndex, key: Ed25519PrivateKey | None) -> None:
    """Writes index.json.sig when there is a key, then index.json, each atomically. A signed
    directory whose index is under its final name therefore always holds its signature too,
    and one without the index is incomplete and removed by the next run."""
    data = index_bytes(index)
    if key is not None:
        write_bytes(directory / SIGNATURE, sign(key, data))
    write_bytes(directory / INDEX, data)


def read_signature(directory: Path) -> bytes | None:
    """The signature file of a backup directory, None when there is none. A file too large to
    be a signature reads as an invalid one."""
    try:
        with (directory / SIGNATURE).open("rb") as handle:
            data = handle.read(MAX_SIGNATURE_BYTES + 1)
    except FileNotFoundError:
        return None
    return data if len(data) <= MAX_SIGNATURE_BYTES else b"too large"


def check_backup(backup: Backup, trusted: Sequence[str] | None) -> SignatureCheck:
    """Checks the signature of a backup's index as it is on disk now, and that those bytes are
    the index the caller already parsed, so the index used afterwards is the one checked."""
    try:
        data = (backup.directory / INDEX).read_bytes()
        signature = read_signature(backup.directory)
    except OSError:
        return SignatureCheck("invalid")
    result = check(data, signature, trusted)
    if result.status in ("valid", "untrusted"):
        try:
            same = BackupIndex.model_validate_json(data) == backup.index
        except ValueError:
            same = False
        if not same:
            return SignatureCheck("invalid")
    return result


def require_trusted(backup: Backup, trusted: Sequence[str] | None) -> None:
    """Refuses a backup whose index no trusted key signed, when trusted keys are set."""
    if trusted is None:
        return
    result = check_backup(backup, trusted)
    if not result.valid:
        raise ArkError(
            "index_unsigned",
            f"Backup {backup.id} is refused: {result.describe()}. Only indexes signed by a key"
            " in ARK_TRUSTED_SIGNING_KEYS are restored.",
        )
