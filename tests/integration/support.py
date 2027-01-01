"""Builders for engines and runs in integration tests."""

import hashlib
from collections.abc import Callable
from pathlib import Path

from pydantic import TypeAdapter

from ark.models.run import RunRecord
from ark.models.sources import Source
from ark.run.engine import CloudTier
from ark.run.engine import Engine
from ark.run.runner import run_once
from ark.state.secrets import SecretBox
from ark.state.store import StateStore
from ark.store import signed
from ark.store.layout import BackupIndex
from ark.store.layout import Manifest
from tests.helpers import SECRET_KEY
from tests.helpers import make_settings
from tests.helpers import write
from tests.integration.conftest import PG_BIN
from tests.integration.conftest import Database

SOURCES = TypeAdapter(list[Source])


def make_engine(
    tmp: Path, database: Database, cloud: CloudTier | None = None, **extra: str
) -> Engine:
    settings = make_settings(tmp, ARK_PG_BIN=str(PG_BIN), PGDATABASE=database.name, **extra)
    state = StateStore(settings.state_dir, SecretBox(SECRET_KEY))
    return Engine(settings, state, cloud)


def put_sources(engine: Engine, generation: int, *items: dict[str, object]) -> None:
    outcome = engine.state.put_sources(generation, SOURCES.validate_python(list(items)))
    assert outcome == "stored"


def local_source(immutable: bool = True) -> dict[str, object]:
    return {"id": "local", "kind": "dir", "path": "/sources/local", "immutable": immutable}


def seed_files(engine: Engine, count: int = 6) -> Path:
    root = engine.settings.sources_root / "local"
    for number in range(count):
        write(root / f"{number % 3}" / f"file-{number}", f"content {number}".encode() * 100)
    write(root / "dup", b"content 0" * 100)
    return root


def backup(engine: Engine, restore_test: bool = False) -> RunRecord:
    return run_once(engine, "manual", restore_test, engine.state.root / "run.lock")


def rewrite_manifest(
    engine: Engine, run_id: str, change: Callable[[Manifest], None]
) -> BackupIndex:
    """Changes the plaintext manifest of a backup and its hashes in the index, as someone with
    write access to the backup folder could, and returns the new index. A signature stays as
    it was, so it no longer matches."""
    stored = engine.layout.find(run_id)
    assert stored is not None and stored.index.manifest is not None
    path = stored.directory / "manifest.json"
    manifest = Manifest.model_validate_json(path.read_text())
    change(manifest)
    data = manifest.model_dump_json().encode()
    path.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    sizes = {"sha256": digest, "stored_sha256": digest, "size": len(data), "stored_size": len(data)}
    index = stored.index.model_copy(
        update={"manifest": stored.index.manifest.model_copy(update=sizes)}
    )
    (stored.directory / "index.json").write_bytes(signed.index_bytes(index))
    return index
