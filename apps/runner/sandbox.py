"""Disposable Docker sandboxes for generated code (architecture §4.2).

PRODUCTION USE IS FORBIDDEN UNTIL THE RUNNER IS DEPLOYED ON ITS OWN HOST
(§4.2: "this separation is mandatory before generated code is executed").
`apps/runner/guard.py` refuses to start the Runner service anywhere else.

Every sandbox: no network, read-only root filesystem, a non-root user, all
capabilities dropped, no privilege escalation, CPU / memory / process / time
limits, a size-limited /tmp, and removal when it ends. Only the per-run
workspace directory is writable; it lives on the Runner host and is deleted
after the result is collected. The Docker socket is never mounted into a
sandbox, and the Runner holds no secrets or database route.
"""

import os
import shutil
import subprocess
import tempfile
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from core.contracts.runner import MAX_FILE_BYTES, MAX_OUTPUT_BYTES, RunRequest, RunResult

WORKSPACE = "/workspace"
# uid/gid inside the sandbox: "nobody", never root.
SANDBOX_USER = "65534:65534"


class SandboxRefused(Exception):
    """The request breaks a sandbox rule; nothing was run."""


def safe_relative(path: str) -> PurePosixPath:
    """A workspace-relative path: no absolute paths, no '..', no empty parts."""
    # Checked on the raw string: PurePosixPath would quietly normalise "a//b" and ".".
    raw_parts = path.split("/")
    candidate = PurePosixPath(path)
    if (not path or path.startswith("/") or "\\" in path or "\x00" in path
            or any(part in ("", ".", "..") for part in raw_parts)):
        raise SandboxRefused(f"path '{path}' is not a plain relative path")
    return candidate


@dataclass(frozen=True)
class SandboxConfig:
    allowed_images: frozenset[str]
    docker: str = "docker"


def docker_run_args(config: SandboxConfig, request: RunRequest, workspace: Path, name: str) -> list[str]:
    """The exact `docker run` invocation. Pure, so every flag is testable."""
    if request.image not in config.allowed_images:
        raise SandboxRefused(f"image '{request.image}' is not on the Runner's allow-list")
    limits = request.limits
    return [
        config.docker, "run", "--rm", "--name", name,
        "--network", "none",
        "--read-only",
        "--user", SANDBOX_USER,
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--pids-limit", str(limits.pids),
        "--memory", f"{limits.memory_mb}m",
        "--memory-swap", f"{limits.memory_mb}m",
        "--cpus", str(limits.cpus),
        "--ulimit", "nofile=1024:1024",
        "--tmpfs", f"/tmp:rw,noexec,nosuid,nodev,size={limits.tmpfs_mb}m",
        "--mount", f"type=bind,source={workspace},target={WORKSPACE}",
        "--workdir", WORKSPACE,
        "--env", "HOME=/tmp",
        request.image,
        *request.command,
    ]


def _bounded(data: bytes) -> str:
    return data[:MAX_OUTPUT_BYTES].decode("utf-8", errors="replace")


# (args, timeout) -> (exit code, stdout, stderr); raises TimeoutExpired.
ProcessRunner = Callable[[Sequence[str], float], tuple[int, bytes, bytes]]


def run_process(args: Sequence[str], timeout: float) -> tuple[int, bytes, bytes]:
    completed = subprocess.run(list(args), capture_output=True, timeout=timeout, check=False)
    return completed.returncode, completed.stdout, completed.stderr


class Sandbox:
    def __init__(self, config: SandboxConfig, process: ProcessRunner = run_process,
                 workspace_root: str | None = None) -> None:
        self._config = config
        self._process = process
        self._root = workspace_root

    def run(self, request: RunRequest) -> RunResult:
        files = {safe_relative(p): content for p, content in request.files.items()}
        collect = [safe_relative(p) for p in request.collect]
        for content in request.files.values():
            if len(content.encode()) > MAX_FILE_BYTES:
                raise SandboxRefused("an input file is larger than the limit")
        workspace = Path(tempfile.mkdtemp(prefix="aicos-run-", dir=self._root))
        name = f"aicos-run-{uuid.uuid4().hex[:12]}"
        try:
            os.chmod(workspace, 0o777)  # writable by the sandbox's unprivileged user
            for path, content in files.items():
                target = workspace.joinpath(*path.parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content)
            args = docker_run_args(self._config, request, workspace, name)
            started = time.monotonic()
            try:
                code, out, err = self._process(args, request.limits.timeout_seconds)
                timed_out = False
            except subprocess.TimeoutExpired as exc:
                # Kill the container itself; --rm then removes it.
                self._process([self._config.docker, "kill", name], 10)
                code, out, err = None, exc.stdout or b"", exc.stderr or b""
                timed_out = True
            duration = time.monotonic() - started
            return RunResult(
                request_id=request.request_id, exit_code=code, timed_out=timed_out,
                stdout=_bounded(out), stderr=_bounded(err),
                files=self._collect(workspace, collect), duration_seconds=round(duration, 3),
            )
        finally:
            shutil.rmtree(workspace, ignore_errors=True)

    @staticmethod
    def _collect(workspace: Path, paths: list[PurePosixPath]) -> dict[str, str]:
        out: dict[str, str] = {}
        for path in paths:
            target = workspace.joinpath(*path.parts)
            # Code in the sandbox controls the workspace: refuse links out of it.
            if target.is_symlink() or not target.is_file():
                continue
            if workspace.resolve() not in target.resolve().parents:
                continue
            if target.stat().st_size > MAX_FILE_BYTES:
                continue
            out[str(path)] = target.read_text(errors="replace")
        return out
