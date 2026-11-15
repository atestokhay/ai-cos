"""Worker settings. The worker holds only its own database credentials."""

from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from core.task_queue.domain.policy import HEARTBEAT_SECONDS, LEASE_SECONDS


class WorkerSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=None,
        extra="ignore",
        frozen=True,
        hide_input_in_errors=True,
    )

    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    worker_lease_seconds: float = Field(default=LEASE_SECONDS, gt=0)
    worker_heartbeat_seconds: float = Field(default=HEARTBEAT_SECONDS, gt=0)
    # Fallback check interval while idle. The architecture also calls for a DB
    # notification wake-up; that is not implemented in this group.
    worker_poll_seconds: float = Field(default=5.0, gt=0)
