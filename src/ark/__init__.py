"""Ark, the backup sidecar for Postgres databases and the files that belong to them."""

from importlib.metadata import PackageNotFoundError
from importlib.metadata import version

try:
    __version__ = version("ark")
except PackageNotFoundError:  # pragma: no cover, only when run from a bare checkout
    __version__ = "0.0.0"

API_VERSION = 1
