"""Atomic file writes: a reader sees the old content or the new one, never a mix."""

import contextlib
import json
import os
from pathlib import Path
from typing import Any


def fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_bytes(path: Path, data: bytes) -> None:
    """Writes to a partial file, syncs it, renames it into place and syncs the directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".partial")
    try:
        with partial.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        partial.replace(path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            partial.unlink()
    fsync_dir(path.parent)


def write_json(path: Path, value: Any) -> None:
    write_bytes(path, json.dumps(value, indent=2, sort_keys=True).encode() + b"\n")


def read_json(path: Path) -> Any | None:
    """Reads a JSON file; a missing or damaged file reads as None so callers can recover."""
    try:
        return json.loads(path.read_bytes())
    except (FileNotFoundError, ValueError, OSError):
        return None


def read_json_strict(path: Path) -> Any | None:
    """Reads a JSON file; a missing file reads as None, while a read error or invalid JSON
    raises, so a caller can tell a damaged file from an absent one."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return None
    return json.loads(data)
