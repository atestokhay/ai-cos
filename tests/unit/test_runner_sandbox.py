"""apps/runner sandbox mechanics with developer-controlled payloads.

Production use is forbidden until the Runner has its own host (§4.2). Unit
tests check the docker invocation, workspace handling and the isolation
guard without Docker. The live tests at the end run real containers only
when AICOS_TEST_DOCKER=1 and Docker is reachable; they were NOT run on the
night of 2026-11-20/21 (no Docker access without sudo)."""

import os
import shutil
import subprocess
import uuid

import pytest
from fastapi.testclient import TestClient

from apps.runner.guard import RunnerStartRefused, check_isolated_host
from apps.runner.sandbox import (
    SANDBOX_USER,
    Sandbox,
    SandboxConfig,
    SandboxRefused,
    docker_run_args,
    safe_relative,
)
from apps.runner.server import build_app, create_app
from core.contracts.runner import RunRequest, SandboxLimits
from core.runner_protocol.domain.signing import ReplayGuard
from core.runner_protocol.infrastructure.ed25519 import RequestSigner, RequestVerifier, generate_keys

IMAGE = "python:3.12-slim"
CONFIG = SandboxConfig(frozenset({IMAGE}))


def _request(**overrides) -> RunRequest:
    values = dict(request_id=uuid.uuid4(), image=IMAGE, command=["python", "main.py"],
                  files={"main.py": "print('hi')"}, collect=["out.txt"])
    values.update(overrides)
    return RunRequest(**values)


class TestDockerInvocation:
    def test_isolation_flags(self, tmp_path):
        request = _request(limits=SandboxLimits(cpus=0.5, memory_mb=256, pids=64, timeout_seconds=30,
                                                tmpfs_mb=32))
        args = docker_run_args(CONFIG, request, tmp_path, "aicos-run-x")
        joined = " ".join(args)
        for flag in ("--rm", "--network none", "--read-only", f"--user {SANDBOX_USER}",
                     "--cap-drop ALL", "--security-opt no-new-privileges", "--pids-limit 64",
                     "--memory 256m", "--memory-swap 256m", "--cpus 0.5",
                     "--tmpfs /tmp:rw,noexec,nosuid,nodev,size=32m"):
            assert flag in joined, flag
        assert f"type=bind,source={tmp_path},target=/workspace" in joined
        assert "docker.sock" not in joined and "--privileged" not in joined
        assert args[-3:] == [IMAGE, "python", "main.py"]

    def test_image_must_be_allowed(self, tmp_path):
        with pytest.raises(SandboxRefused, match="allow-list"):
            docker_run_args(CONFIG, _request(image="evil/miner:latest"), tmp_path, "n")

    @pytest.mark.parametrize("path", ["/etc/passwd", "../x", "a/../../b", "", ".", "a//b", "a\\b"])
    def test_unsafe_paths(self, path):
        with pytest.raises(SandboxRefused):
            safe_relative(path)

    def test_safe_path(self):
        assert str(safe_relative("src/app/main.py")) == "src/app/main.py"


class FakeProcess:
    """Stands in for `docker run`: writes outputs into the mounted workspace."""

    def __init__(self, behaviour="ok"):
        self.behaviour = behaviour
        self.calls = []

    def __call__(self, args, timeout):
        self.calls.append((list(args), timeout))
        if args[1] == "kill":
            return 0, b"", b""
        workspace = next(a for a in args if a.startswith("type=bind")).split("source=")[1].split(",")[0]
        assert open(os.path.join(workspace, "main.py")).read() == "print('hi')"
        if self.behaviour == "timeout":
            raise subprocess.TimeoutExpired(args, timeout, output=b"partial")
        if self.behaviour == "symlink":
            os.symlink("/etc/hostname", os.path.join(workspace, "out.txt"))
        else:
            with open(os.path.join(workspace, "out.txt"), "w") as f:
                f.write("result")
        return 3, b"x" * (300 * 1024), b"warn"


class TestSandbox:
    def test_run_collects_and_cleans_up(self, tmp_path):
        process = FakeProcess()
        result = Sandbox(CONFIG, process, str(tmp_path)).run(_request())
        assert result.exit_code == 3 and not result.timed_out
        assert result.files == {"out.txt": "result"}
        assert len(result.stdout) == 256 * 1024  # bounded
        assert list(tmp_path.iterdir()) == []  # workspace removed

    def test_timeout_kills_the_container(self, tmp_path):
        process = FakeProcess("timeout")
        result = Sandbox(CONFIG, process, str(tmp_path)).run(_request(limits=SandboxLimits(timeout_seconds=5)))
        assert result.timed_out and result.exit_code is None and result.stdout == "partial"
        run_args, kill_args = process.calls[0][0], process.calls[1][0]
        assert process.calls[0][1] == 5
        assert kill_args[1:] == ["kill", run_args[run_args.index("--name") + 1]]

    def test_links_out_of_the_workspace_are_not_collected(self, tmp_path):
        result = Sandbox(CONFIG, FakeProcess("symlink"), str(tmp_path)).run(_request())
        assert result.files == {}

    def test_unsafe_input_runs_nothing(self, tmp_path):
        process = FakeProcess()
        with pytest.raises(SandboxRefused):
            Sandbox(CONFIG, process, str(tmp_path)).run(_request(files={"../evil.py": "x"}))
        assert process.calls == []


class TestGuard:
    def test_refuses_without_the_isolation_flag(self):
        with pytest.raises(RunnerStartRefused, match="own host"):
            check_isolated_host({})

    @pytest.mark.parametrize("leak", ["DB_PASSWORD", "APP_DB_PASSWORD", "INTERNAL_SECRET",
                                      "DEEPSEEK_API_KEY", "RUNNER_SIGNING_KEY", "GITHUB_TOKEN"])
    def test_refuses_secrets(self, leak, monkeypatch):
        monkeypatch.setattr(os.path, "exists", lambda p: False)
        with pytest.raises(RunnerStartRefused, match="no secrets"):
            check_isolated_host({"AICOS_RUNNER_ISOLATED_HOST": "1", leak: "x"})

    def test_rootful_docker_needs_explicit_acceptance(self, monkeypatch):
        monkeypatch.setattr(os.path, "exists", lambda p: p == "/var/run/docker.sock")
        env = {"AICOS_RUNNER_ISOLATED_HOST": "1"}
        with pytest.raises(RunnerStartRefused, match="rootless"):
            check_isolated_host(env)
        check_isolated_host(env | {"AICOS_RUNNER_ROOTFUL_DOCKER": "1"})

    def test_the_service_refuses_to_start_on_this_host(self, monkeypatch):
        monkeypatch.delenv("AICOS_RUNNER_ISOLATED_HOST", raising=False)
        with pytest.raises(RunnerStartRefused):
            create_app()


class TestService:
    def _client(self, tmp_path, process):
        private, public = generate_keys()
        app = build_app(RequestVerifier({"gateway-1": public}, ReplayGuard(lambda: 1_800_000_000.0)),
                        Sandbox(CONFIG, process, str(tmp_path)))
        return TestClient(app), RequestSigner("gateway-1", private, clock=lambda: 1_800_000_000.0)

    def _post(self, client, signer, request, sign=True):
        body = request.model_dump_json().encode()
        headers = signer.headers("POST", "/v1/runs", body) if sign else {}
        return client.post("/v1/runs", content=body, headers=headers)

    def test_signed_request_runs(self, tmp_path):
        client, signer = self._client(tmp_path, FakeProcess())
        response = self._post(client, signer, _request())
        assert response.status_code == 200 and response.json()["files"] == {"out.txt": "result"}

    def test_unsigned_request_runs_nothing(self, tmp_path):
        process = FakeProcess()
        client, signer = self._client(tmp_path, process)
        assert self._post(client, signer, _request(), sign=False).status_code == 401
        assert process.calls == []

    def test_disallowed_image_is_refused(self, tmp_path):
        client, signer = self._client(tmp_path, FakeProcess())
        assert self._post(client, signer, _request(image="other:1")).status_code == 422


LIVE = os.environ.get("AICOS_TEST_DOCKER") == "1" and shutil.which("docker") is not None


@pytest.mark.skipif(not LIVE, reason="live sandbox: set AICOS_TEST_DOCKER=1 on a host with Docker")
class TestLiveSandbox:
    """Developer-controlled payloads only; never agent-generated code."""

    def _run(self, tmp_path, code, **limits):
        return Sandbox(CONFIG, workspace_root=str(tmp_path)).run(_request(
            files={"main.py": code}, collect=["out.txt"], limits=SandboxLimits(**limits)))

    def test_runs_as_non_root_and_writes_the_workspace(self, tmp_path):
        result = self._run(tmp_path, "import os; open('out.txt','w').write(str(os.getuid()))")
        assert result.exit_code == 0 and result.files["out.txt"] == "65534"

    def test_no_network(self, tmp_path):
        code = "import socket\ntry:\n socket.create_connection(('1.1.1.1', 53), 3)\n print('net')\nexcept OSError:\n print('none')"
        assert self._run(tmp_path, code).stdout.strip() == "none"

    def test_root_filesystem_is_read_only(self, tmp_path):
        code = "try:\n open('/etc/x','w')\n print('rw')\nexcept OSError:\n print('ro')"
        assert self._run(tmp_path, code).stdout.strip() == "ro"

    def test_wall_clock_limit(self, tmp_path):
        result = self._run(tmp_path, "import time; time.sleep(30)", timeout_seconds=2)
        assert result.timed_out
