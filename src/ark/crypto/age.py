"""Streaming encryption and decryption through the age command line tool.

Ark only ever holds the recipient, a public key, so the server can write archives it cannot
read. Decryption needs an identity file, which the operator mounts for a restore or a verify
on a trusted machine.
"""

import contextlib
import hashlib
import os
import subprocess
import tempfile
import threading
from collections.abc import Iterable
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import IO
from typing import Protocol

from ark.errors import ArkError
from ark.proc import CHUNK
from ark.proc import child_env
from ark.proc import finish_reading
from ark.proc import last_line
from ark.proc import stop

AGE = "age"


@dataclass(frozen=True)
class Written:
    """What a stream write produced: the plaintext and the stored form, each hashed."""

    sha256: str
    size: int
    stored_sha256: str
    stored_size: int


class Sink(Protocol):
    """Where the plaintext copy of a stream goes; it handles its own write errors."""

    def write(self, chunk: bytes, /) -> object: ...


class _TargetError(Exception):
    """Writing the output file failed, as opposed to reading the input or encrypting it."""

    def __init__(self, cause: OSError) -> None:
        super().__init__(str(cause))
        self.cause = cause


class _Output:
    """The partial file, hashing what it stores and turning its write errors into
    _TargetError, so a full or failing disk is told apart from a failing source or age."""

    def __init__(self, handle: IO[bytes]) -> None:
        self.handle = handle
        self.digest = hashlib.sha256()
        self.size = 0

    def write(self, chunk: bytes) -> None:
        try:
            self.handle.write(chunk)
        except OSError as exc:
            raise _TargetError(exc) from exc
        self.digest.update(chunk)
        self.size += len(chunk)

    def sync(self) -> None:
        try:
            self.handle.flush()
            os.fsync(self.handle.fileno())
        except OSError as exc:
            raise _TargetError(exc) from exc


def _write_failed(target: Path, exc: _TargetError) -> ArkError:
    reason = exc.cause.strerror or type(exc.cause).__name__
    return ArkError("write_failed", f"Writing {target.name} failed: {reason}.")


def check_recipient(recipient: str) -> None:
    """Fails when age does not accept the recipient; `serve` calls it at start, so a typo
    stops Ark there instead of failing the first run."""
    try:
        result = subprocess.run(
            [AGE, "-r", recipient],
            input=b"",
            capture_output=True,
            env=child_env(),
            timeout=30,
            check=False,
        )
    except FileNotFoundError as exc:
        raise ArkError("age_missing", "The age tool is not installed.") from exc
    except subprocess.TimeoutExpired as exc:
        raise ArkError(
            "invalid_settings", "age did not check ARK_AGE_RECIPIENT within 30 seconds."
        ) from exc
    if result.returncode != 0:
        raise ArkError("invalid_settings", "ARK_AGE_RECIPIENT is not a valid age recipient.")


def write_stream(
    chunks: Iterable[bytes],
    target: Path,
    recipient: str | None,
    tee: Sink | None = None,
) -> Written:
    """Writes the chunks to target, encrypted for the recipient when one is given.

    The data goes to a partial file that is synced and renamed only when complete, so no
    plaintext and no half-written file ever appears under the final name. The optional tee
    receives the plaintext as well (the restore test keeps it in /state/tmp); it must not
    raise, so its own failure never stops the stream. A failing write
    to the target is `write_failed`, a failing age is `encryption_failed`, and an error raised
    by the chunks passes through unchanged; age is killed in every failure, so none of them
    can leave the run waiting.
    """
    partial = target.with_name(target.name + ".partial")
    plain = hashlib.sha256()
    plain_size = 0
    try:
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            handle = partial.open("wb")
        except OSError as exc:
            raise _TargetError(exc) from exc
        with handle:
            out = _Output(handle)
            if recipient is None:
                for chunk in chunks:
                    out.write(chunk)
                    plain.update(chunk)
                    plain_size += len(chunk)
                    if tee is not None:
                        tee.write(chunk)
            else:
                plain_size = _encrypt(chunks, out, recipient, plain, tee)
            out.sync()
        try:
            partial.replace(target)
        except OSError as exc:
            raise _TargetError(exc) from exc
    except _TargetError as exc:
        raise _write_failed(target, exc) from exc.cause
    finally:
        with contextlib.suppress(OSError):
            partial.unlink()
    return Written(plain.hexdigest(), plain_size, out.digest.hexdigest(), out.size)


def _encrypt(
    chunks: Iterable[bytes],
    out: _Output,
    recipient: str,
    plain: "hashlib._Hash",
    tee: Sink | None,
) -> int:
    """Pipes the chunks through age into out and returns the plaintext size. A thread copies
    age's output while this thread feeds its input; age's stderr goes to a temporary file, so
    no third pipe can fill up and block either side."""
    with tempfile.TemporaryFile() as errors:
        try:
            proc = subprocess.Popen(
                [AGE, "-r", recipient],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=errors,
                env=child_env(),
            )
        except FileNotFoundError as exc:
            raise ArkError("age_missing", "The age tool is not installed.") from exc
        assert proc.stdin is not None and proc.stdout is not None
        stdout = proc.stdout
        failure: list[BaseException] = []

        def drain() -> None:
            try:
                while chunk := stdout.read(CHUNK):
                    out.write(chunk)
            except BaseException as exc:
                failure.append(exc)
                # age blocks on its full output pipe once nobody reads it; killing it lets
                # the writer's next write fail instead of waiting forever.
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()

        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        size = 0
        broken = False
        try:
            for chunk in chunks:
                try:
                    proc.stdin.write(chunk)
                except BrokenPipeError:
                    broken = True
                    break
                plain.update(chunk)
                size += len(chunk)
                if tee is not None:
                    tee.write(chunk)
        except BaseException:
            stop(proc)
            raise
        finally:
            with contextlib.suppress(OSError):
                proc.stdin.close()
            reader.join()
            code = proc.wait()
            stdout.close()
        if failure:
            if isinstance(failure[0], _TargetError):
                raise failure[0]
            raise ArkError("encryption_failed", "Reading age's output failed.") from failure[0]
        if broken or code != 0:
            errors.seek(0)
            detail = last_line(errors.read(64 * 1024), "it stopped early")
            raise ArkError("encryption_failed", f"age failed: {detail}")
        return size


@contextlib.contextmanager
def open_plain(path: Path, identities: list[Path]) -> Iterator[IO[bytes]]:
    """Opens a stored file as plaintext, decrypting an .age file with the given identities.
    A consumer that stops before the end kills age instead of draining the rest."""
    if path.suffix != ".age":
        with path.open("rb") as handle:
            yield handle
        return
    if not identities:
        raise ArkError("identity_required", f"{path.name} is encrypted; give --identity.")
    args = [AGE, "-d"]
    for identity in identities:
        args += ["-i", str(identity)]
    args.append(str(path))
    with tempfile.TemporaryFile() as errors:
        try:
            proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=errors, env=child_env())
        except FileNotFoundError as exc:
            raise ArkError("age_missing", "The age tool is not installed.") from exc
        assert proc.stdout is not None
        complete = False
        try:
            yield proc.stdout
            complete = finish_reading(proc, proc.stdout)
        finally:
            if not complete and proc.poll() is None:
                stop(proc)
            proc.stdout.close()
            code = proc.wait()
        if complete and code != 0:
            errors.seek(0)
            raise ArkError(
                "decryption_failed",
                f"{path.name} cannot be decrypted: {last_line(errors.read(64 * 1024), 'error')}",
            )
