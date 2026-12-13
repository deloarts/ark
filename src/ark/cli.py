"""The ark command: the server and the one-off commands of the same image."""

import argparse
import contextlib
import dataclasses
import logging
import os
import signal
import sys
import tempfile
from collections.abc import Iterator
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from ark import __version__
from ark.errors import ArkError
from ark.logs import redact
from ark.logs import register_secret
from ark.logs import setup_logging
from ark.proc import locked_tmp_dir
from ark.proc import private_dir
from ark.settings import Settings
from ark.settings import load_settings

if TYPE_CHECKING:
    # Only for annotations: the commands import these lazily so `ark --help` stays fast.
    from ark.models.run import RunRecord
    from ark.restore.request import Request
    from ark.run.engine import Engine

log = logging.getLogger("ark")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ark", description="Backup sidecar for Postgres apps.")
    parser.add_argument("--version", action="version", version=f"ark {__version__}")
    commands = parser.add_subparsers(dest="command", metavar="command")

    commands.add_parser("serve", help="run the HTTP API and the nightly schedule (default)")

    run = commands.add_parser("run", help="run one backup now, in the foreground")
    run.add_argument("--restore-test", action="store_true", help="include the restore test")

    verify = commands.add_parser("verify", help="check every complete backup against its index")
    verify.add_argument("--root", type=Path, help="check a copy of the backup folder, no /state")
    verify.add_argument("--max-age", help="fail when the newest backup is older, such as 26h")
    verify.add_argument(
        "--identity", type=Path, action="append", default=[], help="age identity file"
    )
    verify.add_argument("--cloud", action="store_true", help="check the cloud tier instead")
    _trusted_argument(verify)

    restore = commands.add_parser("restore", help="restore a backup into the database")
    restore.add_argument("backup", nargs="?", help="the backup id, see --list")
    restore.add_argument("--list", action="store_true", help="list the complete backups")
    restore.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    restore.add_argument(
        "--identity", type=Path, action="append", default=[], help="age identity file"
    )
    restore.add_argument("--files-to", type=Path, help="write every file to DIR/<source id>/")
    restore.add_argument(
        "--files-target",
        action="append",
        default=[],
        metavar="ID=TARGET",
        help="write the files of one source to a folder or an rclone remote",
    )
    restore.add_argument("--no-database", action="store_true", help="restore the files only")
    restore.add_argument("--root", type=Path, help="restore from a copy of the backup folder")
    restore.add_argument("--from-cloud", action="store_true", help="read the backup from the cloud")
    restore.add_argument(
        "--index-sha256",
        type=_sha256_argument,
        help="with --from-cloud, restore from the index version with this SHA-256",
    )
    _trusted_argument(restore)

    key = commands.add_parser(
        "signing-key", help="create the signing key if missing and print its public key"
    )
    key.add_argument(
        "--rotate", action="store_true", help="replace the signing key with a new one first"
    )

    commands.add_parser(
        "restore-request",
        help="carry out the restore the ARK_RESTORE_ variables request, once (ark-restore service)",
    )

    test = commands.add_parser("restore-test", help="restore a stored backup into a throwaway db")
    test.add_argument("backup", nargs="?", help="the backup id; the newest by default")
    test.add_argument("--root", type=Path, help="test from a copy of the backup folder")
    test.add_argument(
        "--identity", type=Path, action="append", default=[], help="age identity file"
    )
    return parser


def _trusted_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--trusted-key",
        action="append",
        default=[],
        metavar="KEY",
        help="accept only indexes signed by this public key (repeatable, adds to"
        " ARK_TRUSTED_SIGNING_KEYS)",
    )


def _with_trusted(settings: Settings, given: list[str]) -> Settings:
    """The settings with the keys of --trusted-key added to ARK_TRUSTED_SIGNING_KEYS."""
    from ark.crypto.signing import parse_trusted

    if not given:
        return settings
    keys = parse_trusted(",".join([*(settings.trusted_signing_keys or ()), *given]))
    return dataclasses.replace(settings, trusted_signing_keys=keys)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    command = args.command or "serve"
    try:
        settings = load_settings()
        setup_logging(settings.log_level)
        if command == "serve":
            return _serve(settings)
        if command == "run":
            return _run(settings, args.restore_test)
        if command == "restore-request":
            return _restore_request(settings)
        if command == "signing-key":
            return _signing_key(settings, args.rotate)
        settings = _with_trusted(settings, getattr(args, "trusted_key", []))
        with _identities(settings, getattr(args, "identity", [])) as identities:
            if command == "verify":
                args.identity = identities
                return _verify(settings, args)
            if command == "restore":
                args.identity = identities
                return _restore(settings, args)
            if command == "restore-test":
                args.identity = identities
                return _restore_test(settings, args)
    except ArkError as exc:
        print(f"ark: {exc.message}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    return 2


@contextlib.contextmanager
def _identities(settings: Settings, given: list[Path]) -> Iterator[list[Path]]:
    """The identity files from --identity, plus RESTORE_AGE_IDENTITY written to a private
    temporary file for the length of the command, for installations without a shell."""
    content = os.environ.get("RESTORE_AGE_IDENTITY", "").strip()
    if not content:
        yield list(given)
        return
    register_secret(content)
    for line in content.splitlines():
        register_secret(line.strip())
    base = _tmp_base(settings) or Path(tempfile.gettempdir())
    fd, name = tempfile.mkstemp(prefix="identity-", dir=base)
    path = Path(name)
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(content + "\n")
        yield [*given, path]
    finally:
        path.unlink(missing_ok=True)


def _serve(settings: Settings) -> int:
    import uvicorn

    from ark.api.app import build_services
    from ark.api.app import create_app
    from ark.crypto.age import check_recipient

    if settings.age_recipient is not None:
        check_recipient(settings.age_recipient)
    services = build_services(settings)
    app = create_app(services)
    uvicorn.run(app, host="0.0.0.0", port=settings.port, log_config=None, access_log=False)
    return 0


def _signing_key(settings: Settings, rotate: bool) -> int:
    """Prints the public signing key, created when missing, or rotates it and prints both.
    Creating the key is what turns on signed indexes."""
    from ark.crypto import signing

    if rotate:
        old, new = signing.rotate(settings.state_dir)
        if old is not None:
            print(f"Previous key, keep trusting it until its backups are pruned: {old}")
        print(f"New key: {new}")
        return 0
    print(signing.public_text(signing.load_or_create(settings.state_dir).public_key()))
    return 0


def _engine(settings: Settings) -> "Engine":
    from ark.cloud.s3 import S3Cloud
    from ark.run.engine import Engine
    from ark.state.secrets import SecretBox
    from ark.state.store import StateStore

    settings.require_state_key()
    assert settings.secret_key is not None
    register_secret(settings.secret_key)
    box = SecretBox(settings.secret_key, settings.secret_key_previous)
    state = StateStore(settings.state_dir, box)
    cloud = S3Cloud(settings.cloud) if settings.cloud else None
    return Engine(settings, state, cloud)


def _run(settings: Settings, restore_test: bool) -> int:
    from ark.run.runner import run_once

    engine = _engine(settings)
    engine.on_change = _print_progress
    run = run_once(engine, "manual", restore_test, engine.state.root / "run.lock")
    print(run.model_dump_json(indent=2))
    return 0 if run.state == "succeeded" else 1


def _print_progress(run: "RunRecord") -> None:
    """Prints the phase and its progress, for `ark run` in a console."""
    progress = run.progress
    if run.phase is None:
        return
    if progress is None:
        print(f"{run.phase}", file=sys.stderr, flush=True)
        return
    where = f" {progress.source}" if progress.source else ""
    files = f" {progress.files_done}/{progress.files_total} files" if progress.files_total else ""
    total = progress.bytes_total
    size = f" {progress.bytes_done // 2**20}" + (
        f"/{'~' if progress.estimate else ''}{total // 2**20} MiB" if total else " MiB"
    )
    print(f"{run.phase}{where}{files}{size}", file=sys.stderr, flush=True)


def _verify(settings: Settings, args: argparse.Namespace) -> int:
    from ark.store.layout import Layout
    from ark.timeutil import parse_duration
    from ark.timeutil import utcnow
    from ark.verify.verify import describe
    from ark.verify.verify import verify

    max_age = parse_duration(args.max_age) if args.max_age else None
    if args.cloud:
        return _verify_cloud(settings, args.identity, max_age)
    if args.root is not None:
        report = verify(
            Layout(args.root),
            args.identity,
            utcnow(),
            max_age,
            transit_grace=True,
            trusted=settings.trusted_signing_keys,
        )
        for line in describe(report):
            print(line)
        return 0 if report.ok else 1

    from ark.run.runner import Runner
    from ark.run.runner import busy

    engine = _engine(settings)
    runner = Runner(engine)
    lock = engine.state.lock
    if not lock.acquire():
        raise busy()
    try:
        run = engine.new_run("verify")
        run, verify_report = runner.verify_now(run, args.identity, max_age)
    finally:
        lock.release()
    if verify_report is not None:
        for line in describe(verify_report):
            print(line)
    elif run.error is not None:
        print(f"Error: {run.error.message}")
    return 0 if run.state == "succeeded" else 1


def _verify_cloud(settings: Settings, identities: list[Path], max_age: float | None) -> int:
    """Checks every backup in the cloud tier. It fails when the tier holds no backup, so a
    wrong prefix or a push that never ran does not pass, and with max_age when the newest
    backup that passed is older."""
    from ark.cloud.s3 import S3Cloud
    from ark.cloud.s3 import recorded_indexes
    from ark.timeutil import parse_iso
    from ark.timeutil import utcnow
    from ark.verify.verify import describe
    from ark.verify.verify import verify

    if settings.cloud is None:
        raise ArkError("cloud_off", "No cloud tier is configured.")
    cloud = S3Cloud(settings.cloud)
    recorded = recorded_indexes(settings.state_dir)
    failures = 0
    checked = 0
    newest_ok: datetime | None = None
    for _, relative, _ in cloud.cloud_indexes():
        checked += 1
        backup_id = relative.rsplit("/", 1)[-1]
        with _cloud_folder(settings) as tmp:
            try:
                layout = cloud.download_backup(
                    backup_id, tmp, recorded, trusted=settings.trusted_signing_keys
                )
                report = verify(layout, identities, utcnow(), trusted=settings.trusted_signing_keys)
                ok = report.ok
                created = parse_iso(report.newest_complete)
                if ok and created is not None and (newest_ok is None or created > newest_ok):
                    newest_ok = created
                print(f"{backup_id}: {'OK' if ok else 'FAILED'}")
                if not ok:
                    for line in describe(report):
                        print(f"  {line}")
            except ArkError as exc:
                ok = False
                print(f"{backup_id}: FAILED ({exc.message})")
        failures += 0 if ok else 1
    if checked == 0:
        print("Error: the cloud tier holds no backup.")
        return 1
    if max_age is not None and (
        newest_ok is None or (utcnow() - newest_ok).total_seconds() > max_age
    ):
        print("Error: the newest complete backup in the cloud tier is too old, or there is none.")
        failures += 1
    return 0 if failures == 0 else 1


def _sha256_argument(value: str) -> str:
    value = value.strip().lower()
    if len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
        raise argparse.ArgumentTypeError("a SHA-256 is 64 hex digits")
    return value


@contextlib.contextmanager
def _cloud_folder(settings: Settings) -> Iterator[Path]:
    """A locked private folder for a backup copied from the cloud tier, removed afterwards;
    a run's sweep removes one that a killed command left."""
    from ark.cloud.result import CLOUD_COPY

    base = _tmp_base(settings) or Path(tempfile.gettempdir())
    with locked_tmp_dir(base, CLOUD_COPY) as folder:
        yield folder


def _tmp_base(settings: Settings) -> Path | None:
    try:
        private_dir(settings.tmp_dir)
    except OSError:
        return None
    return settings.tmp_dir


def _parse_targets(values: list[str]) -> dict[str, str]:
    targets = {}
    for value in values:
        source_id, sep, target = value.partition("=")
        if not sep or not source_id or not target:
            raise ArkError("invalid_arguments", f"--files-target needs ID=TARGET, not {value!r}.")
        targets[source_id] = target
    return targets


def _restore(settings: Settings, args: argparse.Namespace) -> int:
    if args.index_sha256 and not args.from_cloud:
        raise ArkError("invalid_arguments", "--index-sha256 needs --from-cloud.")
    if not args.from_cloud:
        return _restore_from(settings, args, args.root or settings.backup_dir)
    from ark.cloud.s3 import S3Cloud
    from ark.cloud.s3 import recorded_indexes

    if settings.cloud is None:
        raise ArkError("cloud_off", "No cloud tier is configured.")
    cloud = S3Cloud(settings.cloud)
    if args.list:
        for _, relative, count in cloud.cloud_indexes():
            note = f"  ({count} index versions)" if count > 1 else ""
            print(relative.rsplit("/", 1)[-1] + note)
        return 0
    if not args.backup:
        raise ArkError("invalid_arguments", "Name the backup to restore, see --list.")
    with _cloud_folder(settings) as folder:
        root = cloud.download_backup(
            args.backup,
            folder,
            recorded_indexes(settings.state_dir),
            args.index_sha256,
            settings.trusted_signing_keys,
        ).root
        return _restore_from(settings, args, root)


def _restore_from(settings: Settings, args: argparse.Namespace, root: Path) -> int:
    from ark.restore.restore import Restore
    from ark.store.layout import Layout

    lock_path = settings.state_dir / "run.lock" if settings.state_dir.is_dir() else None
    restore = Restore(settings, Layout(root), args.identity)
    if args.list:
        restore.list()
        return 0
    if not args.backup:
        raise ArkError("invalid_arguments", "Name the backup to restore, see --list.")
    restore.run(
        args.backup,
        args.files_to,
        _parse_targets(args.files_target),
        args.yes,
        database=not args.no_database,
        lock_path=lock_path,
    )
    return 0


def _restore_request(settings: Settings) -> int:
    """Carries out the requested restore. Exits 0 when nothing is requested or the request
    was carried out before, and 1 on any failure, so the stack shows it."""
    from ark.restore.request import OneShotRestore
    from ark.restore.request import parse_request
    from ark.run.runner import execute_backup

    def stop(*_: object) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    try:
        request = parse_request(os.environ)
        if request is None:
            print(
                "No restore is requested: ARK_RESTORE_BACKUP, ARK_RESTORE_CONFIRM and"
                " ARK_RESTORE_REQUEST are unset."
            )
            return 0
        for name in ("RESTORE_PGPASSWORD",):
            if os.environ.get(name):
                register_secret(os.environ[name])

        def backup_runner() -> "RunRecord":
            engine = _engine(settings)
            run = engine.new_run("pre-restore")
            return execute_backup(engine, run, housekeeping=False)

        with _identities(settings, []) as identities, _cloud_copy(settings, request) as root:
            restore = OneShotRestore(
                settings,
                request,
                identities,
                backup_runner,
                out=lambda line: print(redact(line), flush=True),
                backup_root=root,
            )
            return restore.execute()
    except ArkError as exc:
        print(f"ark: {redact(exc.message)}", file=sys.stderr, flush=True)
        return 1
    except KeyboardInterrupt:
        print(
            "ark: the restore was stopped; see the journal state in Ark's status.",
            file=sys.stderr,
            flush=True,
        )
        return 1
    except Exception:
        log.exception("The restore failed unexpectedly.")
        print(
            "ark: the restore failed unexpectedly; see Ark's log and the journal state in"
            " Ark's status.",
            file=sys.stderr,
            flush=True,
        )
        return 1


@contextlib.contextmanager
def _cloud_copy(settings: Settings, request: "Request") -> Iterator[Path | None]:
    """For ARK_RESTORE_FROM=cloud, the requested backup copied from the cloud tier into a
    temporary folder, every object checked against its index, and removed afterwards."""
    if not request.from_cloud:
        yield None
        return
    from ark.restore.request import copy_from_cloud

    print(f"Copying backup {request.backup} from the cloud tier.", flush=True)
    with _cloud_folder(settings) as folder:
        yield copy_from_cloud(settings, request, folder)


def _restore_test(settings: Settings, args: argparse.Namespace) -> int:
    from ark.recovery.check import damaged_contents
    from ark.recovery.check import restore_into_cluster
    from ark.store.layout import Layout

    layout = Layout(args.root or settings.backup_dir)
    backups = [backup for backup in layout.backups() if backup.index.kind == "run"]
    backup = layout.find(args.backup) if args.backup else (backups[-1] if backups else None)
    if backup is None:
        raise ArkError("not_found", "No such complete backup.")
    base = _tmp_base(settings) or Path(tempfile.gettempdir())
    index = backup.index
    restore_into_cluster(
        settings.pg_bin,
        base,
        backup.directory / index.dump.name,
        args.identity,
        index.row_counts,
        index.database_bytes,
    )
    damaged = damaged_contents(layout, index)
    if damaged:
        print(f"Restore test of {index.id} FAILED: {len(damaged)} contents missing or damaged.")
        return 1
    print(f"Restore test of {index.id} passed: row counts match, every content is intact.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
