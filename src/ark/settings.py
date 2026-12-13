"""Ark's settings, read from the environment only.

The settings fall into two groups. The server needs the token and the secret key; the offline
commands (verify against a copy, restore) need neither, so every command validates only what
it uses. The age recipient and the cloud tier live here and nowhere else, which is what keeps
an app from redirecting or re-keying its backups.
"""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path

from ark.crypto.signing import parse_trusted
from ark.errors import ArkError

MIN_KEY_LENGTH = 32
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


@dataclass(frozen=True)
class CloudSettings:
    endpoint: str
    region: str
    bucket: str
    prefix: str
    access_key_id: str
    secret_access_key: str = field(repr=False)
    lock_days: int


@dataclass(frozen=True)
class Settings:
    app: str
    backup_dir: Path
    state_dir: Path
    sources_root: Path
    pg_bin: Path
    port: int
    log_level: str
    pg_database: str
    token: str | None = field(default=None, repr=False)
    token_previous: str | None = field(default=None, repr=False)
    secret_key: str | None = field(default=None, repr=False)
    secret_key_previous: str | None = field(default=None, repr=False)
    age_recipient: str | None = None
    cloud: CloudSettings | None = None
    # The public keys whose index signatures verify and restore accept, from
    # ARK_TRUSTED_SIGNING_KEYS, an optional hardening; None accepts unsigned indexes.
    trusted_signing_keys: tuple[str, ...] | None = None

    @property
    def tmp_dir(self) -> Path:
        return self.state_dir / "tmp"

    def require_server(self) -> None:
        """Checks what the long-running server needs, so a bad env fails at start."""
        if not self.token or len(self.token) < MIN_KEY_LENGTH:
            raise ArkError("invalid_settings", "ARK_TOKEN must have at least 32 characters.")
        if self.token_previous is not None and len(self.token_previous) < MIN_KEY_LENGTH:
            raise ArkError(
                "invalid_settings", "ARK_TOKEN_PREVIOUS must have at least 32 characters."
            )
        self.require_state_key()

    def require_state_key(self) -> None:
        if not self.secret_key or len(self.secret_key) < MIN_KEY_LENGTH:
            raise ArkError("invalid_settings", "ARK_SECRET_KEY must have at least 32 characters.")


def _optional(env: Mapping[str, str], name: str) -> str | None:
    value = env.get(name, "").strip()
    return value or None


def _cloud(env: Mapping[str, str], recipient: str | None, app: str) -> CloudSettings | None:
    names = [
        "ARK_CLOUD_ENDPOINT",
        "ARK_CLOUD_BUCKET",
        "ARK_CLOUD_ACCESS_KEY_ID",
        "ARK_CLOUD_SECRET_ACCESS_KEY",
    ]
    present = [name for name in names if _optional(env, name)]
    if not present:
        return None
    missing = [name for name in names if name not in present]
    if missing:
        raise ArkError("invalid_settings", f"The cloud tier needs {', '.join(missing)} as well.")
    if recipient is None:
        raise ArkError("invalid_settings", "The cloud tier requires ARK_AGE_RECIPIENT.")
    try:
        lock_days = int(_optional(env, "ARK_CLOUD_LOCK_DAYS") or "30")
    except ValueError as exc:
        raise ArkError("invalid_settings", "ARK_CLOUD_LOCK_DAYS must be a number.") from exc
    if lock_days < 1:
        raise ArkError("invalid_settings", "ARK_CLOUD_LOCK_DAYS must be at least 1.")
    prefix = (_optional(env, "ARK_CLOUD_PREFIX") or f"{app}/").lstrip("/")
    if prefix and not prefix.endswith("/"):
        prefix += "/"
    return CloudSettings(
        endpoint=env["ARK_CLOUD_ENDPOINT"].strip(),
        region=_optional(env, "ARK_CLOUD_REGION") or "us-east-1",
        bucket=env["ARK_CLOUD_BUCKET"].strip(),
        prefix=prefix,
        access_key_id=env["ARK_CLOUD_ACCESS_KEY_ID"].strip(),
        secret_access_key=env["ARK_CLOUD_SECRET_ACCESS_KEY"].strip(),
        lock_days=lock_days,
    )


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    env = os.environ if env is None else env
    app = _optional(env, "ARK_APP") or "app"
    recipient = _optional(env, "ARK_AGE_RECIPIENT")
    try:
        port = int(_optional(env, "ARK_PORT") or "8080")
    except ValueError as exc:
        raise ArkError("invalid_settings", "ARK_PORT must be a number.") from exc
    log_level = (_optional(env, "ARK_LOG_LEVEL") or "INFO").upper()
    if log_level not in LOG_LEVELS:
        raise ArkError("invalid_settings", f"ARK_LOG_LEVEL must be one of {', '.join(LOG_LEVELS)}.")
    return Settings(
        app=app,
        backup_dir=Path(_optional(env, "ARK_BACKUP_DIR") or "/backups"),
        state_dir=Path(_optional(env, "ARK_STATE_DIR") or "/state"),
        sources_root=Path(_optional(env, "ARK_SOURCES_ROOT") or "/sources"),
        pg_bin=Path(_optional(env, "ARK_PG_BIN") or "/usr/lib/postgresql/18/bin"),
        port=port,
        log_level=log_level,
        pg_database=_optional(env, "PGDATABASE") or _optional(env, "PGUSER") or "postgres",
        token=_optional(env, "ARK_TOKEN"),
        token_previous=_optional(env, "ARK_TOKEN_PREVIOUS"),
        secret_key=_optional(env, "ARK_SECRET_KEY"),
        secret_key_previous=_optional(env, "ARK_SECRET_KEY_PREVIOUS"),
        age_recipient=recipient,
        cloud=_cloud(env, recipient, app),
        trusted_signing_keys=parse_trusted(_optional(env, "ARK_TRUSTED_SIGNING_KEYS")),
    )
