"""Requests from the gateway to the Runner and its results (v1).

The Runner executes generated code in a disposable sandbox on a separate
host (architecture §4.2). It holds no secrets and no database access; it
trusts only requests signed by the gateway. What it returns is untrusted
data: output of code nobody has reviewed.
"""

import uuid

from pydantic import BaseModel, ConfigDict, Field

# Files go in and out as text; binary artifacts are out of scope for v1.
MAX_FILES = 200
MAX_FILE_BYTES = 512 * 1024
MAX_OUTPUT_BYTES = 256 * 1024


class SandboxLimits(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    cpus: float = Field(default=1.0, gt=0, le=4)
    memory_mb: int = Field(default=512, ge=64, le=4096)
    pids: int = Field(default=128, ge=16, le=1024)
    timeout_seconds: int = Field(default=120, ge=1, le=1200)  # run wall-clock, architecture §6.1
    tmpfs_mb: int = Field(default=256, ge=16, le=2048)


class RunRequest(BaseModel):
    """One command in a fresh sandbox. `files` are written into the
    workspace before the command runs; `collect` names files to return."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    request_id: uuid.UUID
    image: str = Field(min_length=1, max_length=200, pattern=r"^[a-z0-9./_:@-]+$")
    command: list[str] = Field(min_length=1, max_length=64)
    files: dict[str, str] = Field(default_factory=dict, max_length=MAX_FILES)
    collect: list[str] = Field(default_factory=list, max_length=MAX_FILES)
    limits: SandboxLimits = Field(default_factory=SandboxLimits)


class RunResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    request_id: uuid.UUID
    exit_code: int | None
    timed_out: bool
    stdout: str
    stderr: str
    files: dict[str, str] = Field(default_factory=dict)
    duration_seconds: float
