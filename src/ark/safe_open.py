"""Opening folders and files below a trusted folder without following symbolic links.

Sources and restore targets live in volumes the app writes, so any component of a path below
them may be a symbolic link planted to point elsewhere in Ark's container. Every component is
opened relative to the descriptor of its parent with `O_NOFOLLOW`, starting from a descriptor
on the trusted folder itself, so a link anywhere in the path makes the open fail with `ELOOP`
or `ENOTDIR` instead of being followed. Callers map those errors to their own error codes.
"""

import contextlib
import errno
import os
import stat
from pathlib import Path

DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
# The errors an open with O_NOFOLLOW raises for a link, or for a file where a folder belongs.
LINK_ERRNOS = (errno.ELOOP, errno.ENOTDIR)


class NotRegular(OSError):
    """The path names something other than a regular file, such as a FIFO or a device."""


def components(relative: str) -> list[str]:
    """The names of a relative path, refusing one that climbs out of its base."""
    parts = [part for part in relative.split("/") if part not in ("", ".")]
    if relative.startswith("/") or ".." in parts or any("\x00" in part for part in parts):
        raise ValueError(f"not a contained relative path: {relative!r}")
    return parts


def open_base(base: Path) -> int:
    """A descriptor on the trusted folder itself, such as `/sources` or the operator's
    restore folder. Only this folder may be reached through a link, because the operator
    chose it and the app cannot change it."""
    return os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)


def open_dir(dir_fd: int, parts: list[str], create: bool = False) -> int:
    """A descriptor on the folder `parts` below `dir_fd`, opening every component without
    following links and creating missing ones when `create` is set. The caller closes the
    returned descriptor; `dir_fd` stays open."""
    fd = os.dup(dir_fd)
    try:
        for part in parts:
            try:
                next_fd = os.open(part, DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, 0o755, dir_fd=fd)
                next_fd = os.open(part, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = next_fd
    except BaseException:
        os.close(fd)
        raise
    return fd


def open_regular(dir_fd: int, name: str) -> int:
    """A read descriptor on the regular file `name` in `dir_fd`. The open neither follows a
    link nor blocks on a FIFO, and anything that is not a regular file raises NotRegular."""
    fd = os.open(name, FILE_FLAGS, dir_fd=dir_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise NotRegular(errno.EINVAL, "not a regular file", name)
    except BaseException:
        os.close(fd)
        raise
    return fd
