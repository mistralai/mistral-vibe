from __future__ import annotations

from pydantic import Field, field_validator, model_validator

from vibe.app_server._model import ProtocolModel
from vibe.core.loop import MIN_INTERVAL_SECONDS

_CRON_FIELD_COUNT = 5


def normalize_cron(cron: str) -> str:
    """A cron's fields joined by single spaces, so spacing never reads as a change."""
    return " ".join(cron.split())


class ScheduledLoopSchedule(ProtocolModel):
    interval_seconds: int | None = Field(strict=True, ge=MIN_INTERVAL_SECONDS)
    cron: str | None

    @field_validator("cron")
    @classmethod
    def normalize_cron(cls, cron: str | None) -> str | None:
        if cron is None:
            return None
        if len(cron.split()) != _CRON_FIELD_COUNT:
            raise ValueError("Cron must be a standard 5-field expression.")
        return normalize_cron(cron)

    @model_validator(mode="after")
    def validate_schedule(self) -> ScheduledLoopSchedule:
        if (self.interval_seconds is None) == (self.cron is None):
            raise ValueError("Exactly one of intervalSeconds or cron is required.")
        return self
