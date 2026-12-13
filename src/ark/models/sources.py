"""Source definitions: the places an app keeps its files, as it reports them to Ark."""

import posixpath
import unicodedata
from typing import Annotated
from typing import Any
from typing import Literal
from urllib.parse import parse_qs
from urllib.parse import urlsplit

from pydantic import BaseModel
from pydantic import ConfigDict
from pydantic import Field
from pydantic import TypeAdapter
from pydantic import field_validator

SOURCES_PREFIX = "/sources/"
SECRET_FIELDS = ("secret_access_key", "sas_url")
# The SAS permissions Ark accepts: read and list. Ark never writes to a source.
READ_PERMISSIONS = frozenset("rl")
SOURCE_ID_PATTERN = r"^[a-z0-9-]{1,32}$"
# The id rule on its own, for values that do not arrive as a whole source, such as a manifest.
SOURCE_ID: TypeAdapter[str] = TypeAdapter(Annotated[str, Field(pattern=SOURCE_ID_PATTERN)])
MAX_EXCLUDE = 256


def _no_control(value: str, what: str) -> str:
    """Refuses NUL and other control characters, which no folder or key name needs and which
    the path handling would otherwise reject in the middle of every run."""
    if any(unicodedata.category(char) == "Cc" for char in value):
        raise ValueError(f"{what} must not contain control characters")
    return value


def _clean_prefixes(values: list[str]) -> list[str]:
    cleaned = []
    for value in values:
        value = _no_control(value, "exclude entries").strip().lstrip("/")
        if not value or ".." in value.split("/"):
            raise ValueError("exclude entries are non-empty relative path prefixes")
        cleaned.append(value)
    return cleaned


class SourceBase(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=SOURCE_ID_PATTERN)
    immutable: bool = False


class DatabaseSource(SourceBase):
    kind: Literal["database"]


class DirSource(SourceBase):
    kind: Literal["dir"]
    path: str = Field(description="A folder below /sources/, mounted read-only.")
    exclude: list[str] = Field(default_factory=list, max_length=MAX_EXCLUDE)

    @field_validator("path")
    @classmethod
    def _below_sources(cls, value: str) -> str:
        normal = posixpath.normpath(_no_control(value, "path"))
        if not (normal + "/").startswith(SOURCES_PREFIX) or normal == SOURCES_PREFIX.rstrip("/"):
            raise ValueError("path must be a folder below /sources/")
        return normal

    @field_validator("exclude")
    @classmethod
    def _exclude(cls, value: list[str]) -> list[str]:
        return _clean_prefixes(value)

    def relative_path(self) -> str:
        return self.path[len(SOURCES_PREFIX) :]


class S3Source(SourceBase):
    kind: Literal["s3"]
    endpoint: str = Field(min_length=1)
    bucket: str = Field(min_length=1)
    prefix: str = ""
    exclude: list[str] = Field(default_factory=list, max_length=MAX_EXCLUDE)
    region: str = "us-east-1"
    path_style: bool = False
    tls_verify: bool = True
    access_key_id: str = Field(min_length=1)
    secret_access_key: str = Field(min_length=1, repr=False)

    @field_validator("exclude")
    @classmethod
    def _exclude(cls, value: list[str]) -> list[str]:
        return _clean_prefixes(value)

    @field_validator("prefix")
    @classmethod
    def _prefix(cls, value: str) -> str:
        return _no_control(value, "prefix")

    @field_validator("endpoint")
    @classmethod
    def _endpoint(cls, value: str) -> str:
        if urlsplit(value).scheme not in ("http", "https"):
            raise ValueError("endpoint must be an http or https URL")
        return value.rstrip("/")


class AzureSource(SourceBase):
    kind: Literal["azure"]
    account: str = Field(min_length=1)
    container: str = Field(min_length=1)
    prefix: str = ""
    exclude: list[str] = Field(default_factory=list, max_length=MAX_EXCLUDE)
    sas_url: str = Field(min_length=1, repr=False)

    @field_validator("exclude")
    @classmethod
    def _exclude(cls, value: list[str]) -> list[str]:
        return _clean_prefixes(value)

    @field_validator("prefix")
    @classmethod
    def _prefix(cls, value: str) -> str:
        return _no_control(value, "prefix")

    @field_validator("sas_url")
    @classmethod
    def _sas_only(cls, value: str) -> str:
        if "accountkey=" in value.lower():
            raise ValueError("account keys are refused; give a read-only SAS URL")
        parts = urlsplit(value)
        query = parse_qs(parts.query)
        if parts.scheme != "https" or "sig" not in query:
            raise ValueError("sas_url must be an https SAS URL")
        if len(query.get("sp", [])) > 1:
            raise ValueError("sas_url must name its permissions (sp) once")
        permissions = query.get("sp", [""])[-1]
        if not permissions or not set(permissions) <= READ_PERMISSIONS:
            raise ValueError("sas_url must grant read and list only (sp=rl)")
        return value


Source = Annotated[DatabaseSource | DirSource | S3Source | AzureSource, Field(discriminator="kind")]


def public_view(source: SourceBase) -> dict[str, Any]:
    """The source as responses and manifests show it: secrets replaced by flags."""
    data = source.model_dump()
    for name in SECRET_FIELDS:
        if name in data:
            data[f"{name}_configured"] = bool(data.pop(name))
    return data


def secrets_of(source: SourceBase) -> list[str]:
    return [str(getattr(source, name)) for name in SECRET_FIELDS if getattr(source, name, None)]
