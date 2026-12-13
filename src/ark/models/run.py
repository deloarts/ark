"""The record of a run, as the state keeps it and the API shows it."""

from typing import Literal

from pydantic import BaseModel
from pydantic import Field
from pydantic import field_validator

from ark.logs import redact

Trigger = Literal["scheduled", "manual", "pre-migration", "restore-test", "verify", "pre-restore"]
RunState = Literal["queued", "running", "succeeded", "failed"]
Phase = Literal["dumping", "copying", "encrypting", "restore-test", "cloud", "pruning", "verifying"]


class Issue(BaseModel):
    """Something a run found that becomes a problem in the status."""

    code: str
    message: str
    source: str | None = None

    @field_validator("message")
    @classmethod
    def _redacted(cls, value: str) -> str:
        return redact(value)


class RunError(BaseModel):
    code: str
    message: str

    @field_validator("message")
    @classmethod
    def _redacted(cls, value: str) -> str:
        return redact(value)


class Progress(BaseModel):
    """How far the current phase is, refreshed every few seconds while a run copies or dumps.
    Copying counts the files of one source against its listing, so both totals are exact; a
    dump counts the bytes written against the previous dump's size, an estimate."""

    source: str | None = None
    files_done: int = 0
    files_total: int | None = None
    bytes_done: int = 0
    bytes_total: int | None = None
    estimate: bool = False
    updated: str


class RunRecord(BaseModel):
    id: str
    trigger: Trigger
    state: RunState = "queued"
    phase: Phase | None = None
    started: str
    finished: str | None = None
    error: RunError | None = None
    revision: str | None = None
    postgres_version: str | None = None
    dump_bytes: int | None = None
    files_total: int | None = None
    files_new: int | None = None
    restore_test: Literal["passed", "failed", "skipped"] | None = None
    cloud: Literal["pushed", "failed", "off"] | None = None
    progress: Progress | None = None
    issues: list[Issue] = Field(default_factory=list)

    def fail(self, code: str, message: str) -> None:
        """Records the first error; the state turns to failed when the run finishes."""
        if self.error is None:
            self.error = RunError(code=code, message=message)

    @property
    def failed(self) -> bool:
        return self.error is not None
