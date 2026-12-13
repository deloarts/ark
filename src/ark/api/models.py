"""Request and response bodies of the HTTP API."""

import unicodedata
from typing import Any
from typing import Literal

from pydantic import BaseModel
from pydantic import ConfigDict
from pydantic import Field
from pydantic import field_validator
from pydantic import model_validator

from ark.models.run import RunRecord
from ark.models.sources import DatabaseSource
from ark.models.sources import Source


class ErrorBody(BaseModel):
    code: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class Health(BaseModel):
    healthy: bool
    problems: list[str] = Field(default_factory=list)


class ProblemOut(BaseModel):
    code: str
    severity: Literal["error", "warning"]
    message: str


class RestoreTestOut(BaseModel):
    finished: str | None
    ok: bool
    error: str | None


class RestoreOut(BaseModel):
    """The newest one-shot restore, as the app's backup tab shows it."""

    request: str
    backup: str
    files: str
    state: Literal[
        "started",
        "loaded",
        "swapped",
        "files_failed",
        "awaiting_app_start",
        "completed",
        "failed",
    ]
    started: str
    updated: str
    finished: str | None
    error: str | None
    pre_restore_backup: str | None
    kept_database: str | None
    files_written: int


class PauseIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    minutes: int = Field(ge=1, le=360, description="How long the pause lasts; renew it to extend.")
    reason: str = Field(min_length=1, max_length=200)

    @field_validator("reason")
    @classmethod
    def _printable(cls, value: str) -> str:
        # The reason reaches the log and the status; a line break in it could forge a log line,
        # and a format character such as a bidi control could make it read differently.
        if any(unicodedata.category(char) in ("Cc", "Cf") for char in value):
            raise ValueError("reason must not contain control characters")
        return value


class PauseOut(BaseModel):
    """The pause in force. While run_in_progress is true, a run that started before the pause
    still reads the sources; wait until it is false before moving files."""

    paused: bool
    since: str | None = None
    until: str | None = None
    reason: str | None = None
    run_in_progress: bool


class EncryptionOut(BaseModel):
    enabled: bool
    recipient: str | None


class CloudOut(BaseModel):
    enabled: bool
    endpoint: str | None = None
    bucket: str | None = None
    prefix: str | None = None
    lock_days: int | None = None


class Status(BaseModel):
    api_version: int
    ark_version: str
    configured: bool
    healthy: bool
    problems: list[ProblemOut]
    running: RunRecord | None
    last_run: RunRecord | None
    last_success: str | None
    last_restore_test: RestoreTestOut | None
    last_restore: RestoreOut | None
    paused: PauseOut
    sources_generation: int | None
    sources_confirmed: str | None
    next_run: str | None
    encryption: EncryptionOut
    cloud: CloudOut


MAX_SOURCES = 64


class SourcesIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    generation: int = Field(ge=0)
    sources: list[Source] = Field(max_length=MAX_SOURCES)

    @model_validator(mode="after")
    def _unique_ids(self) -> "SourcesIn":
        ids = [source.id for source in self.sources]
        if len(ids) != len(set(ids)):
            raise ValueError("source ids must be unique")
        if sum(isinstance(source, DatabaseSource) for source in self.sources) > 1:
            raise ValueError("at most one database source is allowed")
        return self


class SourceOut(BaseModel):
    """A stored source without its secrets, with the result of the newest check."""

    model_config = ConfigDict(extra="allow")
    id: str
    kind: str
    immutable: bool
    reachable: bool | None
    error: str | None
    checked: str | None


class SourcesOut(BaseModel):
    generation: int | None
    received: str | None
    confirmed: str | None
    sources: list[SourceOut]
    accept_shrink: list[str] = Field(default_factory=list)


class RunIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    trigger: Literal["manual", "restore-test", "verify", "pre-migration"]
    revision: str | None = Field(None, pattern=r"^[A-Za-z0-9_.-]{1,64}$")

    @model_validator(mode="after")
    def _revision(self) -> "RunIn":
        if (self.trigger == "pre-migration") != (self.revision is not None):
            raise ValueError("revision is required for pre-migration runs and only for them")
        return self


class BackupOut(BaseModel):
    id: str
    trigger: str
    created: str
    revision: str | None
    postgres_version: str
    dump_bytes: int
    encrypted: bool
    files: int
    restore_tested: bool
    verified: str | None
    in_cloud: bool


class CloudTestOut(BaseModel):
    ok: bool
    code: str | None = None
    message: str | None = None
