"""Readers that list and open the files of a source.

A `dir` source is walked by descriptor below `/sources` without following links; `s3` and
`azure` sources go through rclone with the source's credentials in the child's environment,
never on its command line.
"""

import contextlib
import ipaddress
import json
import logging
import os
import socket
import stat
import subprocess
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import IO
from typing import Protocol
from urllib.parse import urlsplit

from ark.errors import ArkError
from ark.models.sources import AzureSource
from ark.models.sources import DirSource
from ark.models.sources import S3Source
from ark.models.sources import SourceBase
from ark.proc import child_env
from ark.proc import finish_reading
from ark.proc import last_line
from ark.proc import run_rclone
from ark.proc import start_rclone
from ark.proc import stop
from ark.safe_open import LINK_ERRNOS
from ark.safe_open import NotRegular
from ark.safe_open import components
from ark.safe_open import open_base
from ark.safe_open import open_dir
from ark.safe_open import open_regular

log = logging.getLogger(__name__)

# rclone's exit codes for a missing directory and a missing file.
RCLONE_NOT_FOUND = (3, 4)

# The fixed messages for what can go wrong reading a bucket. Responses and run records carry
# only one of these; rclone's own error line can quote whatever the endpoint answered, so it
# goes to the (redacted) log alone.
ACCESS_DENIED = "access denied; check the key or SAS URL and its permissions"
NOT_FOUND = "the bucket or container does not exist"
TLS_FAILED = "the TLS handshake or the certificate check failed"
TIMED_OUT = "no answer in time"
CONNECT_FAILED = "the endpoint cannot be reached"
READ_FAILED = "the read failed; see Ark's log"
LOCAL_REFUSED = "the endpoint resolves to a loopback or link-local address, which Ark refuses"
TLS_OFF_REFUSED = "tls_verify false is allowed only for a host with a private address"
DOES_NOT_RESOLVE = "the endpoint's host does not resolve"
ERROR_CLASSES = (
    (
        ACCESS_DENIED,
        (
            "403",
            "401",
            "accessdenied",
            "access denied",
            "forbidden",
            "unauthorized",
            "invalidaccesskeyid",
            "signaturedoesnotmatch",
            "authorization",
            "authenticationfailed",
        ),
    ),
    (NOT_FOUND, ("nosuchbucket", "containernotfound", "404", "not found")),
    (TLS_FAILED, ("x509", "certificate", "tls")),
    (TIMED_OUT, ("timeout", "timed out", "deadline exceeded")),
    (
        CONNECT_FAILED,
        (
            "connection refused",
            "no such host",
            "dial tcp",
            "connection reset",
            "network is unreachable",
            "no route to host",
            "eof",
        ),
    ),
)


def error_class(line: str) -> str:
    """The fixed message for one error line of rclone."""
    lowered = line.lower()
    for message, needles in ERROR_CLASSES:
        if any(needle in lowered for needle in needles):
            return message
    return READ_FAILED


def endpoint_host(source: S3Source | AzureSource) -> tuple[str, int]:
    url = source.endpoint if isinstance(source, S3Source) else source.sas_url
    parts = urlsplit(url)
    try:
        port = parts.port
    except ValueError:
        port = None
    return (parts.hostname or "").lower(), port or (443 if parts.scheme == "https" else 80)


def _address(address: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def check_endpoint(source: S3Source | AzureSource) -> None:
    """Refuses a bucket endpoint Ark must not talk to, before rclone does: a host that
    resolves to a loopback, link-local or unspecified address, which keeps a source from
    reaching Ark's own container or a cloud metadata service. Turning off the certificate
    check is allowed only for a host whose addresses are all private, such as a bucket
    server on the stack's network."""
    host, port = endpoint_host(source)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        addresses = [_address(str(info[4][0])) for info in infos]
    except (OSError, UnicodeError, ValueError) as exc:
        raise ArkError("source_unreachable", f"Source {source.id}: {DOES_NOT_RESOLVE}.") from exc
    if any(ip.is_loopback or ip.is_link_local or ip.is_unspecified for ip in addresses):
        raise ArkError("source_unreachable", f"Source {source.id}: {LOCAL_REFUSED}.")
    tls_off = isinstance(source, S3Source) and not source.tls_verify
    if tls_off and any(ip.is_global for ip in addresses):
        raise ArkError("source_unreachable", f"Source {source.id}: {TLS_OFF_REFUSED}.")


class Vanished(Exception):
    """The file was deleted between the listing and the copy; the run skips it."""


LIST_TIMEOUT = 3600
CHECK_TIMEOUT = 30


@dataclass(frozen=True)
class Entry:
    """One file of a source. The key changes whenever the file may have changed."""

    path: str
    size: int
    key: tuple[str | int, ...]


class SourceReader(Protocol):
    def check(self, timeout: float = CHECK_TIMEOUT) -> None: ...

    def list(self) -> list[Entry]: ...

    def open(self, entry: Entry) -> contextlib.AbstractContextManager[IO[bytes]]: ...

    def read_key(self, entry: Entry, size: int) -> tuple[str | int, ...] | None: ...


def _excluded(path: str, exclude: list[str]) -> bool:
    return any(path == prefix.rstrip("/") or path.startswith(prefix) for prefix in exclude)


class DirReader:
    """Walks a folder below `/sources` by descriptor, refusing symbolic links anywhere in the
    source's path and skipping those met inside it, so the app cannot point Ark at a file
    outside its volume, not even by swapping a folder for a link during a run."""

    def __init__(self, source: DirSource, sources_root: Path) -> None:
        self.source = source
        self.sources_root = sources_root
        self.parts = components(source.relative_path())
        # The key of every file whose descriptor did not change while it was read, for
        # read_key().
        self._opened: dict[str, tuple[int, ...]] = {}

    def _unreachable(self, what: str, exc: OSError) -> ArkError:
        if exc.errno in LINK_ERRNOS:
            reason = "is a symbolic link or not a folder; links are not followed"
        elif isinstance(exc, FileNotFoundError):
            reason = "is missing"
        else:
            reason = "cannot be read"
        return ArkError("source_unreachable", f"Source {self.source.id}: {what} {reason}.")

    @contextlib.contextmanager
    def _root(self) -> Iterator[int]:
        try:
            base = open_base(self.sources_root)
        except OSError as exc:
            raise self._unreachable("the sources folder", exc) from exc
        try:
            fd = open_dir(base, self.parts)
        except OSError as exc:
            raise self._unreachable(f"folder {self.source.path}", exc) from exc
        finally:
            os.close(base)
        try:
            yield fd
        finally:
            os.close(fd)

    def check(self, timeout: float = CHECK_TIMEOUT) -> None:
        with self._root() as fd:
            try:
                with os.scandir(fd) as scanned:
                    next(scanned, None)
            except OSError as exc:
                raise self._unreachable(f"folder {self.source.path}", exc) from exc

    def list(self) -> list[Entry]:
        entries: list[Entry] = []
        with self._root() as root:
            stack: list[str] = [""]
            while stack:
                relative = stack.pop()
                try:
                    fd = open_dir(root, components(relative))
                    try:
                        scanned = list(os.scandir(fd))
                        found = [(item.name, item.stat(follow_symlinks=False)) for item in scanned]
                    finally:
                        os.close(fd)
                except OSError as exc:
                    raise self._unreachable(relative or ".", exc) from exc
                for name, info in found:
                    path = f"{relative}/{name}" if relative else name
                    if stat.S_ISDIR(info.st_mode):
                        if not _excluded(path + "/", self.source.exclude):
                            stack.append(path)
                        continue
                    if not stat.S_ISREG(info.st_mode) or name.endswith(".partial"):
                        continue
                    if _excluded(path, self.source.exclude):
                        continue
                    entries.append(Entry(path, info.st_size, self._key(info)))
        entries.sort(key=lambda entry: entry.path)
        return entries

    @staticmethod
    def _key(info: os.stat_result) -> tuple[int, ...]:
        # The inode tells a file replaced by rename from the listed one even when the clock
        # is too coarse to give the replacement another mtime or ctime.
        return (info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino)

    def _open_file(self, root: int, path: str) -> int:
        *parents, name = components(path)
        directory = open_dir(root, parents)
        try:
            return open_regular(directory, name)
        finally:
            os.close(directory)

    @contextlib.contextmanager
    def open(self, entry: Entry) -> Iterator[IO[bytes]]:
        self._opened.pop(entry.path, None)
        with self._root() as root:
            try:
                fd = self._open_file(root, entry.path)
            except FileNotFoundError as exc:
                raise Vanished(entry.path) from exc
            except NotRegular as exc:
                raise ArkError(
                    "source_unreachable",
                    f"Source {self.source.id}: {entry.path} is not a regular file.",
                ) from exc
            except OSError as exc:
                raise self._unreachable(entry.path, exc) from exc
        with os.fdopen(fd, "rb") as handle:
            before = self._key(os.fstat(handle.fileno()))
            yield handle
            if self._key(os.fstat(handle.fileno())) == before:
                self._opened[entry.path] = before

    def read_key(self, entry: Entry, size: int) -> tuple[int, ...] | None:
        """The key of the file read last for this entry, taken from the descriptor that was
        read, or None when the file changed while it was read or `size`, the number of bytes
        read, is not its size. It may differ from the listed key: a file the app changed or
        replaced after the listing is taken as it was read."""
        key = self._opened.pop(entry.path, None)
        return key if key is not None and key[0] == size else None


class RcloneReader:
    """Lists and reads a bucket through rclone, configured entirely through its environment."""

    def __init__(self, source: S3Source | AzureSource) -> None:
        self.source = source
        self.base = f"src:{self._root()}"

    def _failure(self, stderr: bytes, what: str = "") -> str:
        """Logs rclone's last error line and returns its fixed class."""
        line = last_line(stderr, "rclone failed")
        log.warning("Source %s: rclone failed%s: %s", self.source.id, what, line)
        return error_class(line)

    def _root(self) -> str:
        source = self.source
        root = source.bucket if isinstance(source, S3Source) else source.container
        prefix = source.prefix.strip("/")
        return f"{root}/{prefix}" if prefix else root

    def env(self) -> dict[str, str]:
        env = child_env({"RCLONE_CONFIG": "/nonexistent/rclone.conf"})
        source = self.source
        if isinstance(source, S3Source):
            env.update(
                RCLONE_CONFIG_SRC_TYPE="s3",
                RCLONE_CONFIG_SRC_PROVIDER="Other",
                RCLONE_CONFIG_SRC_ENV_AUTH="false",
                RCLONE_CONFIG_SRC_ACCESS_KEY_ID=source.access_key_id,
                RCLONE_CONFIG_SRC_SECRET_ACCESS_KEY=source.secret_access_key,
                RCLONE_CONFIG_SRC_ENDPOINT=source.endpoint,
                RCLONE_CONFIG_SRC_REGION=source.region,
                RCLONE_CONFIG_SRC_FORCE_PATH_STYLE="true" if source.path_style else "false",
            )
            if not source.tls_verify:
                env["RCLONE_NO_CHECK_CERTIFICATE"] = "true"
        else:
            env.update(
                RCLONE_CONFIG_SRC_TYPE="azureblob",
                RCLONE_CONFIG_SRC_SAS_URL=source.sas_url,
            )
        return env

    def _run(self, args: list[str], timeout: float) -> bytes:
        """Runs one rclone listing. The endpoint is checked first, so a source is checked
        when the app reports it and once more when a run lists it."""
        check_endpoint(self.source)
        try:
            result = run_rclone(args, self.env(), timeout)
        except subprocess.TimeoutExpired as exc:
            raise ArkError("source_unreachable", f"Source {self.source.id}: {TIMED_OUT}.") from exc
        if result.returncode != 0:
            raise ArkError(
                "source_unreachable", f"Source {self.source.id}: {self._failure(result.stderr)}."
            )
        return result.stdout

    def check(self, timeout: float = CHECK_TIMEOUT) -> None:
        """Lists the top of the bucket; rclone is killed once `timeout` seconds have passed."""
        self._run(["lsjson", "--max-depth", "1", "--no-mimetype", self.base], timeout)

    def list(self) -> list[Entry]:
        raw = self._run(
            ["lsjson", "-R", "--files-only", "--no-mimetype", "--hash", self.base], LIST_TIMEOUT
        )
        entries = []
        for item in json.loads(raw or b"[]"):
            path = str(item["Path"])
            if path.endswith(".partial") or _excluded(path, self.source.exclude):
                continue
            hashes = item.get("Hashes") or {}
            digest = str(hashes.get("md5") or hashes.get("MD5") or "")
            size = int(item["Size"])
            entries.append(Entry(path, size, (size, str(item.get("ModTime", "")), digest)))
        entries.sort(key=lambda entry: entry.path)
        return entries

    @contextlib.contextmanager
    def open(self, entry: Entry) -> Iterator[IO[bytes]]:
        """Streams one object through `rclone cat`. rclone's own timeouts end a stalled
        transfer; a consumer that stops before the end kills rclone instead of draining it."""
        with tempfile.TemporaryFile() as errors:
            proc = start_rclone(
                ["cat", f"{self.base}/{entry.path}"],
                self.env(),
                stdout=subprocess.PIPE,
                stderr=errors,
            )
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
            if not complete:
                return
            if code in RCLONE_NOT_FOUND:
                raise Vanished(entry.path)
            if code != 0:
                errors.seek(0)
                reason = self._failure(errors.read(64 * 1024), f" reading {entry.path}")
                raise ArkError(
                    "source_unreachable",
                    f"Source {self.source.id}: {entry.path} cannot be read ({reason}).",
                )

    def read_key(self, entry: Entry, size: int) -> tuple[str | int, ...] | None:
        """An object is read in one request, which returns one complete version, so what was
        read is always taken. The key is the listed one when the size matches; otherwise the
        app replaced the object after the listing and the key holds only the size read, so
        the next listing differs and the next run reads the object again."""
        return entry.key if size == entry.size else (size, "", "")


def reader_for(source: SourceBase, sources_root: Path) -> SourceReader | None:
    """The reader for a source, or None for the database kind, which needs no copy."""
    if isinstance(source, DirSource):
        return DirReader(source, sources_root)
    if isinstance(source, S3Source | AzureSource):
        return RcloneReader(source)
    return None
