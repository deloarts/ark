"""Where a restore writes files: a folder, or a bucket through rclone.

Every write verifies the content's SHA-256 before the file becomes visible. A folder write goes
to a partial file and is renamed into place, opening every path component without following
symbolic links from the trusted folder down, so a link planted in the app's folder or a path in
a manifest cannot redirect a write elsewhere in the container. A bucket write is killed before
rclone sees the end of its input when the hash does not match, so a damaged content never
replaces a good object.
"""

import contextlib
import hashlib
import os
import posixpath
import subprocess
import tempfile
import uuid
from collections.abc import Iterable
from collections.abc import Iterator
from pathlib import Path
from typing import IO
from typing import Any
from typing import Literal
from typing import Protocol

from pydantic import ValidationError

from ark.errors import ArkError
from ark.models.sources import SOURCE_ID
from ark.models.sources import DirSource
from ark.proc import CHUNK
from ark.proc import child_env
from ark.proc import file_chunks
from ark.proc import last_line
from ark.proc import run_rclone
from ark.proc import sha256_stream
from ark.proc import start_rclone
from ark.proc import stop
from ark.proc import written
from ark.safe_open import LINK_ERRNOS
from ark.safe_open import components
from ark.safe_open import open_base
from ark.safe_open import open_dir
from ark.safe_open import open_regular

FileMode = Literal["all", "missing"]
PARTIAL_PREFIX = ".ark-restore-"
PARTIAL_SUFFIX = ".partial"
WRITE_TIMEOUT = 3600
NOT_FOUND = 3  # rclone's exit code for a missing directory
Outcome = Literal["written", "identical", "present"]


def safe_relative(path: str) -> str:
    normal = posixpath.normpath(path)
    if normal.startswith(("/", "../")) or normal in ("..", ".") or "\x00" in normal:
        raise ArkError("restore_failed", f"The manifest names an unsafe path: {path!r}.")
    return normal


def require_safe_paths(paths: Iterable[str]) -> None:
    """Refuses a manifest that names an unsafe path among the files to restore, before
    anything changes, so a damaged manifest cannot stop a restore after the database swap.
    The targets check every path again when they write it."""
    for path in paths:
        try:
            safe_relative(path)
        except ArkError as exc:
            raise ArkError("restore_failed", f"{exc.message} Nothing was changed.") from exc


def checked_source(source: dict[str, Any]) -> str:
    """The id of a manifest source after the rules the API applies to a reported source, so a
    crafted manifest cannot name a folder outside `/sources` or an id that is a path. A `dir`
    source is validated as a whole; for the other kinds the id is checked."""
    try:
        if source.get("kind") == "dir":
            return DirSource.model_validate(source).id
        return SOURCE_ID.validate_python(source.get("id"))
    except ValidationError as exc:
        raise ArkError(
            "restore_failed", f"The manifest names an invalid source {source.get('id')!r}."
        ) from exc


def source_folder(source: dict[str, Any]) -> str:
    """The folder of a validated `dir` manifest source, relative to `/sources`."""
    return DirSource.model_validate(source).relative_path()


class Target(Protocol):
    description: str

    def preflight(self) -> None: ...

    def write(
        self, relative: str, handle: IO[bytes], sha256: str, size: int, mode: FileMode
    ) -> Outcome: ...


class DirTarget:
    """A folder `relative` below the trusted folder `base`, which is `/sources`, the CLI's
    `--files-to` folder or a folder the operator named. Only `base` may be reached through a
    link; every component of `relative` and of the restored paths is opened without following
    one, so a manifest or the app's volume cannot redirect a write outside `base`."""

    def __init__(self, base: Path, relative: str = "", create: bool = False) -> None:
        try:
            self.parts = components(relative)
        except ValueError as exc:
            raise ArkError(
                "restore_failed", f"The target {relative!r} is not a folder below {base}."
            ) from exc
        self.base = base
        self.create = create
        self.root = base.joinpath(*self.parts)
        self.description = str(self.root)

    @contextlib.contextmanager
    def _root(self, code: str) -> Iterator[int]:
        try:
            base = open_base(self.base)
            try:
                fd = open_dir(base, self.parts, create=self.create)
            finally:
                os.close(base)
        except FileNotFoundError as exc:
            raise ArkError(code, f"{self.root} does not exist ({exc.strerror}).") from exc
        except OSError as exc:
            if exc.errno in LINK_ERRNOS:
                raise ArkError(
                    code,
                    f"{self.root} passes through a symbolic link or a file; not following it.",
                ) from exc
            raise ArkError(code, f"{self.root} cannot be opened ({exc.strerror}).") from exc
        try:
            yield fd
        finally:
            os.close(fd)

    def preflight(self) -> None:
        with self._root("target_unusable") as fd:
            probe = f".ark-restore-probe-{uuid.uuid4().hex}"
            try:
                probe_fd = os.open(
                    probe, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=fd
                )
                os.close(probe_fd)
                os.unlink(probe, dir_fd=fd)
            except OSError as exc:
                raise ArkError(
                    "target_unusable",
                    f"{self.root} is not writable ({exc.strerror}); mount it read-write into"
                    " ark-restore.",
                ) from exc

    def owner_warning(self) -> str | None:
        with self._root("target_unusable") as fd:
            uid = os.fstat(fd).st_uid
        if uid != os.getuid():
            return f"{self.root} belongs to UID {uid}, not {os.getuid()}; restored files will not."
        return None

    @contextlib.contextmanager
    def _directory(self, parts: list[str]) -> Iterator[int]:
        with self._root("restore_failed") as root:
            try:
                fd = open_dir(root, parts, create=True)
            except OSError as exc:
                if exc.errno in LINK_ERRNOS:
                    raise ArkError(
                        "restore_failed",
                        f"{'/'.join(parts)} in {self.root} passes through a link or a file;"
                        " not following it.",
                    ) from exc
                raise
        try:
            yield fd
        finally:
            os.close(fd)

    def _matches(self, fd: int, name: str, sha256: str, size: int) -> bool:
        try:
            handle_fd = open_regular(fd, name)
        except OSError:
            return False
        with os.fdopen(handle_fd, "rb") as handle:
            if os.fstat(handle.fileno()).st_size != size:
                return False
            return sha256_stream(file_chunks(handle))[0] == sha256

    def write(
        self, relative: str, handle: IO[bytes], sha256: str, size: int, mode: FileMode
    ) -> Outcome:
        *parents, name = safe_relative(relative).split("/")
        with self._directory(parents) as fd:
            if mode == "all" and self._matches(fd, name, sha256, size):
                return "identical"
            if mode == "missing" and _present(fd, name):
                return "present"
            partial = partial_name(name)
            try:
                return self._write_partial(fd, partial, name, relative, handle, sha256, mode)
            except OSError as exc:
                reason = exc.strerror or type(exc).__name__
                raise ArkError("restore_failed", f"{relative}: {reason}") from exc
            finally:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(partial, dir_fd=fd)

    @staticmethod
    def _write_partial(
        fd: int,
        partial: str,
        name: str,
        relative: str,
        handle: IO[bytes],
        sha256: str,
        mode: FileMode,
    ) -> Outcome:
        """Writes the content to the partial file, checks its hash and puts it in place: by a
        link that fails when the name exists in missing mode, by a rename otherwise."""
        out_fd = os.open(
            partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644, dir_fd=fd
        )
        with os.fdopen(out_fd, "wb") as out:
            digest = sha256_stream(written(file_chunks(handle), out))[0]
            out.flush()
            os.fsync(out.fileno())
        if digest != sha256:
            raise ArkError("restore_failed", f"{relative} does not match its hash.")
        if mode == "missing":
            try:
                os.link(partial, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
            except FileExistsError:
                return "present"
        else:
            os.rename(partial, name, src_dir_fd=fd, dst_dir_fd=fd)
        os.fsync(fd)
        return "written"


def partial_name(name: str) -> str:
    """The partial file a restore writes before a file gets its name, in the same folder. It
    is named by a hash of the name, so it fits whatever the length of the name and a retry
    after an interrupted restore truncates the same file instead of leaving another one."""
    digest = hashlib.sha256(name.encode("utf-8", "surrogateescape")).hexdigest()[:16]
    return f"{PARTIAL_PREFIX}{digest}{PARTIAL_SUFFIX}"


def _present(fd: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


class RcloneTarget:
    """A bucket written through rclone, configured entirely through the child's environment."""

    def __init__(self, base: str, env: dict[str, str], description: str) -> None:
        self.base = base.rstrip("/")
        self.env = env
        self.description = description
        self._listing: set[str] | None = None

    def _run(
        self,
        args: list[str],
        timeout: int = 300,
        stdin: bytes | None = None,
        missing_ok: bool = False,
    ) -> bytes:
        try:
            proc = run_rclone(args, self.env, timeout, stdin)
        except subprocess.TimeoutExpired as exc:
            raise ArkError(
                "target_unusable", f"{self.description} did not answer in time."
            ) from exc
        if proc.returncode == NOT_FOUND and missing_ok:
            return b""
        if proc.returncode != 0:
            raise ArkError(
                "target_unusable", f"{self.description}: {last_line(proc.stderr, 'rclone failed')}"
            )
        return proc.stdout

    def preflight(self) -> None:
        self._run(["lsf", "--max-depth", "1", self.base], missing_ok=True)
        probe = f"{self.base}/.ark-restore-probe-{uuid.uuid4().hex}"
        self._run(["rcat", probe], stdin=b"ark")
        self._run(["deletefile", probe])

    def _present(self) -> set[str]:
        if self._listing is None:
            output = self._run(
                ["lsf", "-R", "--files-only", self.base], timeout=3600, missing_ok=True
            )
            self._listing = set(output.decode(errors="replace").splitlines())
        return self._listing

    def write(
        self, relative: str, handle: IO[bytes], sha256: str, size: int, mode: FileMode
    ) -> Outcome:
        """Streams the content to rclone, holding back the last chunk until the hash matched,
        so rclone never receives all the bytes of a damaged content and cannot complete it."""
        relative = safe_relative(relative)
        if mode == "missing" and relative in self._present():
            return "present"
        with tempfile.TemporaryFile() as errors:
            proc = start_rclone(
                ["rcat", "--size", str(size), f"{self.base}/{relative}"],
                self.env,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=errors,
            )
            code = self._feed(proc, relative, handle, sha256)
            if code != 0:
                errors.seek(0)
                detail = last_line(errors.read(64 * 1024), "rclone failed")
                raise ArkError("restore_failed", f"Writing {relative} failed: {detail}")
        return "written"

    def _feed(
        self, proc: "subprocess.Popen[bytes]", relative: str, handle: IO[bytes], sha256: str
    ) -> int:
        assert proc.stdin is not None
        digest = hashlib.sha256()
        held: bytes | None = None
        try:
            while chunk := handle.read(CHUNK):
                digest.update(chunk)
                if held is not None:
                    proc.stdin.write(held)
                held = chunk
            if digest.hexdigest() != sha256:
                raise ArkError("restore_failed", f"{relative} does not match its hash.")
            if held is not None:
                proc.stdin.write(held)
            proc.stdin.close()
            code = proc.wait(timeout=WRITE_TIMEOUT)
        except BrokenPipeError:
            return stop(proc)
        except subprocess.TimeoutExpired as exc:
            stop(proc)
            raise ArkError("restore_failed", f"Writing {relative} did not finish in time.") from exc
        except BaseException:
            # Killed before the last chunk, rclone never completes the upload.
            stop(proc)
            raise
        return code


def spec_target(spec: str) -> Target:
    """A target from the command line: a folder, created when missing, or an rclone remote
    such as `name:bucket/prefix` configured by RCLONE_CONFIG_<NAME>_* variables."""
    if spec.startswith("/") or ":" not in spec:
        Path(spec).mkdir(parents=True, exist_ok=True)
        return DirTarget(Path(spec))
    rclone = {key: value for key, value in os.environ.items() if key.startswith("RCLONE_")}
    return RcloneTarget(spec, child_env(rclone), spec)
