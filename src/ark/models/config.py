"""The backup configuration an app sends with PUT /v1/config, with its floors."""

from pydantic import BaseModel
from pydantic import ConfigDict
from pydantic import Field


class Schedule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    hour_utc: int = Field(3, ge=0, le=23)


class Retention(BaseModel):
    model_config = ConfigDict(extra="forbid")
    keep_days: int = Field(14, ge=3, le=3650)
    keep_min: int = Field(7, ge=3, le=365)
    pre_migration_revisions: int = Field(5, ge=1, le=100)


class RestoreTest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    weekday: int = Field(7, ge=1, le=7, description="1 is Monday, 7 is Sunday.")


class BackupConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schedule: Schedule = Field(default_factory=Schedule)
    retention: Retention = Field(default_factory=Retention)
    restore_test: RestoreTest = Field(default_factory=RestoreTest)
