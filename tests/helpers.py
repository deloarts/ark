"""Shared helpers for building settings and state in temporary folders."""

from pathlib import Path

from ark.settings import Settings
from ark.settings import load_settings

TOKEN = "t" * 40
SECRET_KEY = "s" * 40


def make_settings(tmp: Path, **extra: str) -> Settings:
    env = {
        "ARK_TOKEN": TOKEN,
        "ARK_SECRET_KEY": SECRET_KEY,
        "ARK_BACKUP_DIR": str(tmp / "backups"),
        "ARK_STATE_DIR": str(tmp / "state"),
        "ARK_SOURCES_ROOT": str(tmp / "sources"),
        "ARK_APP": "test",
    }
    env.update(extra)
    return load_settings(env)


def write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path
