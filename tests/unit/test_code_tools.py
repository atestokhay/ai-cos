"""Code tools end to end, inside the test suite only: an agent run writes files
and runs its tests through the real ToolDispatcher (governance verdicts,
requested-tools check, argument schemas) and the signed RunnerClient, against
the mock Runner. Nothing here executes code; the mock answers from the files.

The tools are not registered in the running system: the last tests assert it.
"""

import json
import uuid

import pytest
from fastapi.testclient import TestClient

from apps.gateway.adapters.base import GovernanceDeniedError
from apps.gateway.execution.runner_client import RunnerClient
from apps.gateway.execution.tools import ToolDispatcher
from core.agent_engine.domain.exceptions import GatewayDeniedError
from core.contracts.governance import PermissionLevel
from core.contracts.records import RecordKind
from core.contracts.runner import RunResult
from core.contracts.tools import ToolCallRequest
from core.governance.application.governance_service import GovernanceService
from core.governance.application.issue_verdict import IssueVerdict
from core.governance.domain.policy import Policy
from core.runner_protocol.infrastructure.ed25519 import RequestSigner, generate_keys
from core.tool_registry.application.code_handlers import (
    ReadFile,
    RunTests,
    TestProfile as Profile,
    WriteFile,
)
from core.tool_registry.domain.builtin import BUILTIN_TOOLS
from core.tool_registry.domain.code_tools import CODE_TOOLS, READ_FILE, RUN_TESTS, WRITE_FILE
from core.tool_registry.domain.tools import RunBinding, ToolRegistry
from tests.support.mock_runner import mock_runner
from tests.unit.test_agent_engine import (
    VERSION_ID,
    FakeGateway,
    Harness,
    _response,
    _tool_call,
    _version,
)

CALC = "def add(a, b):\n    return a + b\n"
TEST = "import unittest\nfrom calc import add\n\nclass T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n"


class MemoryWorkspace:
    def __init__(self):
        self.data: dict = {}

    def write(self, task_id, path, content):
        self.data.setdefault(task_id, {})[path] = content

    def read(self, task_id, path):
        return self.data.get(task_id, {}).get(path)

    def files(self, task_id):
        return dict(self.data.get(task_id, {}))


class MemoryPolicy:
    def __init__(self, rules):
        self._policy = Policy(rules=rules)

    def load_policy(self):
        return self._policy

    def active_version(self):  # pragma: no cover - not used by IssueVerdict
        raise NotImplementedError


class MemoryVerdicts:
    def __init__(self):
        self.verdicts = []

    def write(self, verdict):
        self.verdicts.append(verdict)


class NoEmergency:
    def current(self):
        return None


class Versions:
    def __init__(self, tools):
        self.version = _version(tools=tools)

    def get_version(self, version_id):
        return self.version if version_id == self.version.id else None


class Live:
    def __init__(self, task_id):
        self.task_id = task_id

    def resolve(self, run_id, worker_id):
        return RunBinding(task_id=self.task_id, pinned_agent_version=VERSION_ID)


def _answer_from_files(run):
    # Reads the request, executes nothing.
    ok = "tests/test_calc.py" in run.files and "return a + b" in run.files.get("calc.py", "")
    return RunResult(request_id=run.request_id, exit_code=0 if ok else 1, timed_out=False,
                     stdout="Ran 1 test\n\nOK\n" if ok else "", stderr="" if ok else "FAILED",
                     duration_seconds=0.1)


class DispatcherGateway(FakeGateway):
    """The agent's GatewayPort, served by the real ToolDispatcher in-process."""

    def __init__(self, responses, dispatcher):
        super().__init__(responses, tools=())
        self.dispatcher = dispatcher

    def effective_tools(self, agent_version_id):
        return self.dispatcher.effective_tools(agent_version_id)

    def call_tool(self, agent_version_id, run_id, worker_id, tool, arguments):
        self.tool_calls.append((tool, arguments, run_id, worker_id))
        try:
            return self.dispatcher.execute_tool(ToolCallRequest(
                agent_version_id=agent_version_id, run_id=run_id, worker_id=worker_id,
                tool=tool, arguments=arguments)).result
        except GovernanceDeniedError as exc:
            raise GatewayDeniedError("governance_denied", str(exc)) from exc


def _system(requested=(WRITE_FILE, READ_FILE, RUN_TESTS), granted=(WRITE_FILE, READ_FILE, RUN_TESTS)):
    private, public = generate_keys()
    runner_app = mock_runner({"gateway-1": public}, respond=_answer_from_files)
    runner = RunnerClient(TestClient(runner_app), RequestSigner("gateway-1", private))
    workspace = MemoryWorkspace()
    verdicts = MemoryVerdicts()
    governance = GovernanceService(
        issue_verdict=IssueVerdict(MemoryPolicy({t: PermissionLevel.L0 for t in granted}), verdicts),
        emergency=NoEmergency(), check_budget=None)
    registry = ToolRegistry.of(list(CODE_TOOLS.definitions.values()))
    profiles = {"python-unittest": Profile("python:3.12-slim", ("python", "-m", "unittest", "-v"))}
    harness_task = Harness(FakeGateway([])).task
    dispatcher = ToolDispatcher(
        governance=governance, registry=registry,
        handlers={WRITE_FILE: WriteFile(workspace), READ_FILE: ReadFile(workspace),
                  RUN_TESTS: RunTests(workspace, runner, profiles)},
        agent_versions=Versions(requested), live_runs=Live(harness_task.id),
    )
    return dispatcher, runner_app, workspace, verdicts, harness_task


def _model_script():
    return [
        _response(tool_calls=[
            _tool_call(WRITE_FILE, json.dumps({"path": "calc.py", "content": CALC}), "c1"),
            _tool_call(WRITE_FILE, json.dumps({"path": "tests/test_calc.py", "content": TEST}), "c2")]),
        _response(tool_calls=[_tool_call(RUN_TESTS, json.dumps({"profile": "python-unittest"}), "c3")]),
        _response(json.dumps({"kind": "report", "payload": {
            "summary": "add() implemented; its test passes in the sandbox",
            "deliverable": "calc.py and tests/test_calc.py"}})),
    ]


def test_agent_writes_code_and_runs_its_tests_in_the_sandbox():
    dispatcher, runner_app, workspace, verdicts, task = _system()
    gateway = DispatcherGateway(_model_script(), dispatcher)
    harness = Harness(gateway)
    harness.task = task
    harness.versions[VERSION_ID] = _version(tools=(WRITE_FILE, READ_FILE, RUN_TESTS))

    assert harness.run() is RecordKind.REPORT

    [run] = runner_app.state.received
    assert run.command == ["python", "-m", "unittest", "-v"] and run.image == "python:3.12-slim"
    assert run.files == {"calc.py": CALC, "tests/test_calc.py": TEST}
    tool_results = [json.loads(m["content"]) for m in gateway.model_requests[-1].messages
                    if m["role"] == "tool"]
    assert tool_results[-1]["passed"] is True and "OK" in tool_results[-1]["stdout"]
    assert [v.tool for v in verdicts.verdicts] == [WRITE_FILE, WRITE_FILE, RUN_TESTS]
    assert all(v.decision.value == "allow" for v in verdicts.verdicts)
    offered = {t.name for t in gateway.model_requests[0].tools}
    assert offered == {WRITE_FILE, READ_FILE, RUN_TESTS}


def test_a_tool_the_policy_does_not_grant_is_denied_and_recorded():
    dispatcher, runner_app, _, verdicts, task = _system(granted=(WRITE_FILE,))
    with pytest.raises(GovernanceDeniedError):
        dispatcher.execute_tool(ToolCallRequest(
            agent_version_id=VERSION_ID, run_id=uuid.uuid4(), worker_id=uuid.uuid4(),
            tool=RUN_TESTS, arguments={"profile": "python-unittest"}))
    assert verdicts.verdicts[-1].decision.value == "deny"
    assert runner_app.state.received == []


def test_a_tool_the_agent_did_not_request_is_denied():
    dispatcher, runner_app, _, _, _ = _system(requested=(WRITE_FILE,))
    with pytest.raises(GovernanceDeniedError, match="not requested"):
        dispatcher.execute_tool(ToolCallRequest(
            agent_version_id=VERSION_ID, run_id=uuid.uuid4(), worker_id=uuid.uuid4(),
            tool=RUN_TESTS, arguments={"profile": "python-unittest"}))
    assert runner_app.state.received == []


@pytest.mark.parametrize("arguments", [
    {"path": "../etc/passwd", "content": "x"},
    {"path": "/abs", "content": "x"},
    {"path": "a.py", "content": "x", "mode": "755"},
])
def test_paths_and_extra_arguments_are_refused(arguments):
    from core.tool_registry.domain.tools import ToolArgumentError
    dispatcher, *_ = _system()
    with pytest.raises(ToolArgumentError):
        dispatcher.execute_tool(ToolCallRequest(
            agent_version_id=VERSION_ID, run_id=uuid.uuid4(), worker_id=uuid.uuid4(),
            tool=WRITE_FILE, arguments=arguments))


def test_unknown_profile_cannot_choose_a_command():
    from core.tool_registry.domain.tools import ToolArgumentError
    dispatcher, runner_app, *_ = _system()
    with pytest.raises(ToolArgumentError, match="unknown test profile"):
        dispatcher.execute_tool(ToolCallRequest(
            agent_version_id=VERSION_ID, run_id=uuid.uuid4(), worker_id=uuid.uuid4(),
            tool=RUN_TESTS, arguments={"profile": "bash"}))
    assert runner_app.state.received == []


def test_code_tools_are_not_in_the_running_system():
    from core.governance.infrastructure import sql_governance
    assert BUILTIN_TOOLS.names() == {"read_task_history"}
    assert not set(CODE_TOOLS.names()) & set(sql_governance._BASELINE_RULES)
    import apps.gateway.main as gateway_main
    import apps.worker.main as worker_main
    import inspect
    for module in (gateway_main, worker_main):
        source = inspect.getsource(module)
        assert "code_handlers" not in source and "CODE_TOOLS" not in source
