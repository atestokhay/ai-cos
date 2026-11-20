"""Gateway → Runner request signing (architecture §4.2/§4.3), against a mock
Runner that lives only in the test suite."""

import uuid

import httpx
import pytest
from fastapi.testclient import TestClient

from apps.gateway.admin import main as gateway_admin
from apps.gateway.execution.runner_client import (
    RunnerClient,
    RunnerRejectedError,
    RunnerUnavailableError,
)
from core.contracts.runner import RunRequest, RunResult
from core.runner_protocol.domain.signing import (
    HEADER_NONCE,
    HEADER_SIGNATURE,
    HEADER_TIMESTAMP,
    ReplayGuard,
    SignatureRejected,
    canonical_string,
)
from core.runner_protocol.infrastructure.ed25519 import (
    RequestSigner,
    RequestVerifier,
    generate_keys,
)
from tests.support.mock_runner import mock_runner

NOW = 1_800_000_000.0


def _request() -> RunRequest:
    return RunRequest(request_id=uuid.uuid4(), image="python:3.12-slim",
                      command=["python", "-c", "print('ok')"])


def _setup(clock=lambda: NOW, respond=None):
    private, public = generate_keys()
    runner = mock_runner({"gateway-1": public}, clock=clock, respond=respond)
    http = TestClient(runner)
    return RunnerClient(http, RequestSigner("gateway-1", private, clock=clock)), runner, private, public


class TestEndToEnd:
    def test_signed_request_is_accepted(self):
        client, runner, _, _ = _setup()
        request = _request()
        result = client.run(request)
        assert result.exit_code == 0 and runner.state.received == [request]

    def test_a_key_the_runner_does_not_know_is_refused(self):
        _, runner, _, _ = _setup()
        other_private, _ = generate_keys()
        stranger = RunnerClient(TestClient(runner), RequestSigner("gateway-1", other_private, clock=lambda: NOW))
        with pytest.raises(RunnerRejectedError):
            stranger.run(_request())
        assert runner.state.received == []

    def test_response_for_another_request_is_refused(self):
        client, _, _, _ = _setup(respond=lambda run: RunResult(
            request_id=uuid.uuid4(), exit_code=0, timed_out=False, stdout="", stderr="",
            duration_seconds=0))
        with pytest.raises(RunnerRejectedError, match="different request"):
            client.run(_request())

    def test_unreachable_runner_is_transient(self):
        private, _ = generate_keys()
        client = RunnerClient(
            httpx.Client(transport=httpx.MockTransport(lambda r: (_ for _ in ()).throw(
                httpx.ConnectError("down"))), base_url="http://runner"),
            RequestSigner("gateway-1", private))
        with pytest.raises(RunnerUnavailableError):
            client.run(_request())


class TestVerifier:
    def _signed(self, body=b'{"x":1}', path="/v1/runs", clock=lambda: NOW):
        private, public = generate_keys()
        headers = RequestSigner("k", private, clock=clock).headers("POST", path, body)
        verifier = RequestVerifier({"k": public}, ReplayGuard(lambda: NOW))
        return verifier, headers, body

    def test_valid(self):
        verifier, headers, body = self._signed()
        assert verifier.verify("POST", "/v1/runs", headers, body) == "k"

    def test_tampered_body(self):
        verifier, headers, _ = self._signed()
        with pytest.raises(SignatureRejected, match="bad signature"):
            verifier.verify("POST", "/v1/runs", headers, b'{"x":2}')

    def test_other_path(self):
        verifier, headers, body = self._signed()
        with pytest.raises(SignatureRejected):
            verifier.verify("POST", "/v1/admin", headers, body)

    def test_replay(self):
        verifier, headers, body = self._signed()
        verifier.verify("POST", "/v1/runs", headers, body)
        with pytest.raises(SignatureRejected, match="nonce already used"):
            verifier.verify("POST", "/v1/runs", headers, body)

    @pytest.mark.parametrize("skew", [-61, 61])
    def test_stale_or_future(self, skew):
        verifier, headers, body = self._signed(clock=lambda: NOW + skew)
        with pytest.raises(SignatureRejected, match="window"):
            verifier.verify("POST", "/v1/runs", headers, body)

    def test_missing_headers(self):
        verifier, headers, body = self._signed()
        for name in (HEADER_SIGNATURE, HEADER_NONCE, HEADER_TIMESTAMP):
            partial = {k: v for k, v in headers.items() if k != name}
            with pytest.raises(SignatureRejected):
                verifier.verify("POST", "/v1/runs", partial, body)

    def test_canonical_string_binds_every_part(self):
        base = canonical_string("POST", "/v1/runs", 1, "n" * 22, b"body")
        assert base != canonical_string("PUT", "/v1/runs", 1, "n" * 22, b"body")
        assert base != canonical_string("POST", "/v1/runs", 2, "n" * 22, b"body")
        assert base != canonical_string("POST", "/v1/runs", 1, "m" * 22, b"body")
        assert base != canonical_string("POST", "/v1/runs", 1, "n" * 22, b"Body")


def test_key_generation_cli_prints_the_split(capsys):
    assert gateway_admin(["runner-keys"]) == 0
    out = capsys.readouterr().out
    assert "RUNNER_SIGNING_KEY=" in out and "RUNNER_VERIFY_KEY=" in out


def test_contract_refuses_unexpected_fields():
    with pytest.raises(ValueError):
        RunRequest.model_validate({"request_id": str(uuid.uuid4()), "image": "x", "command": ["a"],
                                   "privileged": True})
