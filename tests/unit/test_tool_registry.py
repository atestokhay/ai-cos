"""Tool definitions, argument validation, effective tool list, dispatcher."""

import uuid
from unittest.mock import MagicMock

import pytest

from apps.gateway.adapters.base import GovernanceDeniedError
from apps.gateway.execution.tools import ToolDispatcher
from core.agent_engine.domain.entities import AgentTier, AgentVersion, AgentVersionStatus
from core.contracts.governance import (
    Decision,
    EmergencyLevel,
    EmergencyStateDTO,
    GovernanceVerdict,
    PermissionLevel,
)
from core.contracts.tools import ToolCallRequest
from core.governance.domain.policy import Policy, evaluate
from core.tool_registry.application.handlers import ReadTaskHistory
from core.tool_registry.domain.builtin import BUILTIN_TOOLS, READ_TASK_HISTORY, read_task_history
from core.tool_registry.domain.tools import (
    RunBinding,
    ToolArgumentError,
    ToolContext,
    ToolDefinition,
    ToolRegistry,
    UnknownToolError,
    effective_tools,
)

L0, L4 = PermissionLevel.L0, PermissionLevel.L4


class TestEffectiveTools:
    def test_is_the_intersection(self):
        assert effective_tools({"a", "b"}, {"b", "c"}) == {"b"}

    def test_requesting_more_than_is_granted_narrows_the_list(self):
        requested = {READ_TASK_HISTORY, "deploy_production", "send_email"}
        assert effective_tools(requested, {READ_TASK_HISTORY}) == {READ_TASK_HISTORY}

    def test_tool_absent_from_policy_gives_the_empty_set(self):
        assert effective_tools({"deploy_production"}, {READ_TASK_HISTORY}) == frozenset()

    def test_a_grant_gives_nothing_to_a_definition_that_did_not_ask(self):
        assert effective_tools(set(), {READ_TASK_HISTORY}) == frozenset()

    def test_policy_grants_exclude_l4_entries(self):
        policy = Policy(rules={READ_TASK_HISTORY: L0, "change_policy": L4})
        assert policy.granted_tools() == {READ_TASK_HISTORY: L0}
        assert effective_tools({"change_policy", READ_TASK_HISTORY}, policy.granted_tools()) == {
            READ_TASK_HISTORY
        }


class TestDefinitions:
    def test_builtin_registry_holds_only_the_read_only_tool(self):
        assert BUILTIN_TOOLS.names() == {READ_TASK_HISTORY}
        assert read_task_history.permission_level is L0

    def test_tool_takes_no_task_argument(self):
        assert set(read_task_history.parameters["properties"]) == {"limit"}
        with pytest.raises(ToolArgumentError):
            read_task_history.validate_arguments({"task_id": str(uuid.uuid4())})

    @pytest.mark.parametrize("arguments", [{}, {"limit": 1}, {"limit": 50}])
    def test_valid_arguments(self, arguments):
        read_task_history.validate_arguments(arguments)

    @pytest.mark.parametrize("arguments", [{"limit": 0}, {"limit": 51}, {"limit": "5"}])
    def test_invalid_arguments(self, arguments):
        with pytest.raises(ToolArgumentError):
            read_task_history.validate_arguments(arguments)

    def test_unknown_tool(self):
        with pytest.raises(UnknownToolError):
            BUILTIN_TOOLS.get("deploy_production")

    def test_handler_reads_the_context_task_with_the_default_limit(self):
        reader = MagicMock()
        reader.read.return_value = {"records": []}
        context = ToolContext(
            run_id=uuid.uuid4(), task_id=uuid.uuid4(), agent_version_id=uuid.uuid4()
        )
        assert ReadTaskHistory(reader)(context, {}) == {"records": []}
        reader.read.assert_called_once_with(context.task_id, 20)


# --- dispatcher --------------------------------------------------------------

AGENT_ID = uuid.uuid4()
VERSION_ID = uuid.uuid4()
TASK_ID = uuid.uuid4()
RUN_ID = uuid.uuid4()
WORKER_ID = uuid.uuid4()


class Governance:
    """Real policy evaluation over a fixed rule set; records what it was asked."""

    def __init__(self, rules, emergency=None, approval_required=False) -> None:
        self.policy = Policy(rules=rules)
        self.emergency = emergency
        self.approval_required = approval_required
        self.admitted: list = []

    def emergency_state(self):
        return self.emergency

    def admit(self, ctx):
        self.admitted.append(ctx)
        verdict = evaluate(ctx, self.policy)
        return GovernanceVerdict(
            decision=verdict.decision,
            permission_level=verdict.permission_level,
            reason=verdict.reason,
            approval_required=self.approval_required and verdict.decision == Decision.ALLOW,
        )

    def granted_tools(self):
        return self.policy.granted_tools()


def _dispatcher(
    governance, requested=(READ_TASK_HISTORY,), registry=BUILTIN_TOOLS, task=TASK_ID,
    pinned=VERSION_ID,
):
    handler = MagicMock(return_value={"records": [], "evidence": []})
    versions = MagicMock()
    versions.get_version.return_value = AgentVersion(
        id=VERSION_ID,
        agent_id=AGENT_ID,
        instructions="x",
        requested_tools=frozenset(requested),
        tier=AgentTier.FAST,
        status=AgentVersionStatus.ACTIVE,
    )
    live_runs = MagicMock()
    live_runs.resolve.return_value = (
        None if task is None else RunBinding(task_id=task, pinned_agent_version=pinned)
    )
    dispatcher = ToolDispatcher(
        governance=governance,
        registry=registry,
        handlers={name: handler for name in registry.names()},
        agent_versions=versions,
        live_runs=live_runs,
    )
    dispatcher.live_runs = live_runs
    return dispatcher, handler, versions


def _call(tool=READ_TASK_HISTORY, arguments=None) -> ToolCallRequest:
    return ToolCallRequest(
        agent_version_id=VERSION_ID, run_id=RUN_ID, worker_id=WORKER_ID, tool=tool,
        arguments=arguments or {},
    )


GRANTED = {READ_TASK_HISTORY: L0}


class TestToolDispatcher:
    def test_granted_and_requested_tool_runs_with_the_runs_task(self):
        governance = Governance(GRANTED)
        dispatcher, handler, _ = _dispatcher(governance)

        response = dispatcher.execute_tool(_call(arguments={"limit": 5}))

        assert response.result == {"records": [], "evidence": []}
        context, arguments = handler.call_args[0]
        assert (context.task_id, context.run_id, arguments) == (TASK_ID, RUN_ID, {"limit": 5})
        assert governance.admitted[0].tool == READ_TASK_HISTORY
        assert governance.admitted[0].actor_id == str(AGENT_ID)

    def test_tool_not_in_policy_is_denied_and_the_attempt_is_still_admitted(self):
        governance = Governance(GRANTED)
        dispatcher, handler, _ = _dispatcher(governance, requested=("deploy_production",))

        with pytest.raises(GovernanceDeniedError, match="unknown tools are L4"):
            dispatcher.execute_tool(_call("deploy_production"))

        handler.assert_not_called()
        assert [ctx.tool for ctx in governance.admitted] == ["deploy_production"]

    def test_granted_tool_the_definition_did_not_request_is_denied(self):
        dispatcher, handler, _ = _dispatcher(Governance(GRANTED), requested=())
        with pytest.raises(GovernanceDeniedError, match="not requested"):
            dispatcher.execute_tool(_call())
        handler.assert_not_called()

    def test_requested_tool_policy_does_not_grant_is_denied(self):
        dispatcher, handler, _ = _dispatcher(Governance({}))
        with pytest.raises(GovernanceDeniedError):
            dispatcher.execute_tool(_call())
        handler.assert_not_called()

    def test_emergency_stop_blocks_before_policy_and_handler(self):
        governance = Governance(
            GRANTED,
            emergency=EmergencyStateDTO(level=EmergencyLevel.COMPANY_WIDE_STOP, scope="all"),
        )
        dispatcher, handler, _ = _dispatcher(governance)
        with pytest.raises(GovernanceDeniedError, match="emergency"):
            dispatcher.execute_tool(_call())
        handler.assert_not_called()
        assert governance.admitted == []

    def test_approval_required_is_denied(self):
        dispatcher, handler, _ = _dispatcher(Governance(GRANTED, approval_required=True))
        with pytest.raises(GovernanceDeniedError, match="approval"):
            dispatcher.execute_tool(_call())
        handler.assert_not_called()

    def test_invalid_arguments_never_reach_the_handler(self):
        dispatcher, handler, _ = _dispatcher(Governance(GRANTED))
        with pytest.raises(ToolArgumentError):
            dispatcher.execute_tool(_call(arguments={"task_id": str(uuid.uuid4())}))
        handler.assert_not_called()

    def test_run_that_is_not_live_under_the_callers_lease_is_denied(self):
        dispatcher, handler, _ = _dispatcher(Governance(GRANTED), task=None)
        with pytest.raises(GovernanceDeniedError, match="not a live run leased by worker"):
            dispatcher.execute_tool(_call())
        handler.assert_not_called()
        # the lease is looked up with the caller's worker id, not just the run
        dispatcher.live_runs.resolve.assert_called_once_with(RUN_ID, WORKER_ID)

    @pytest.mark.parametrize("pinned", [uuid.uuid4(), None])
    def test_version_other_than_the_one_pinned_on_the_job_is_denied(self, pinned):
        dispatcher, handler, _ = _dispatcher(Governance(GRANTED), pinned=pinned)
        with pytest.raises(GovernanceDeniedError, match="not the version pinned"):
            dispatcher.execute_tool(_call())
        handler.assert_not_called()

    def test_unknown_agent_version_is_denied(self):
        dispatcher, handler, versions = _dispatcher(Governance(GRANTED))
        versions.get_version.return_value = None
        with pytest.raises(GovernanceDeniedError, match="agent version"):
            dispatcher.execute_tool(_call())
        with pytest.raises(GovernanceDeniedError):
            dispatcher.effective_tools(VERSION_ID)
        handler.assert_not_called()

    def test_tool_granted_by_policy_but_not_registered_cannot_run(self):
        governance = Governance({**GRANTED, "ghost_tool": L0})
        dispatcher, handler, _ = _dispatcher(governance, requested=("ghost_tool",))
        with pytest.raises(GovernanceDeniedError, match="not registered"):
            dispatcher.execute_tool(_call("ghost_tool"))
        handler.assert_not_called()

    def test_effective_tools_is_requested_intersect_granted_intersect_registered(self):
        governance = Governance({**GRANTED, "ghost_tool": L0})
        requested = (READ_TASK_HISTORY, "ghost_tool", "deploy_production")
        dispatcher, _, _ = _dispatcher(governance, requested=requested)
        assert [t.name for t in dispatcher.effective_tools(VERSION_ID)] == [READ_TASK_HISTORY]

    def test_effective_tools_is_empty_when_nothing_requested_is_granted(self):
        dispatcher, _, _ = _dispatcher(Governance(GRANTED), requested=("deploy_production",))
        assert dispatcher.effective_tools(VERSION_ID) == []

    def test_dispatcher_cannot_be_built_without_governance_or_handlers(self):
        with pytest.raises(ValueError, match="GovernancePort"):
            ToolDispatcher(
                governance=None, registry=BUILTIN_TOOLS, handlers={READ_TASK_HISTORY: MagicMock()},
                agent_versions=MagicMock(), live_runs=MagicMock(),
            )
        extra = ToolRegistry.of(
            [read_task_history, ToolDefinition("other", "", {"type": "object"}, L0)]
        )
        with pytest.raises(ValueError, match="no handler"):
            ToolDispatcher(
                governance=Governance(GRANTED), registry=extra,
                handlers={READ_TASK_HISTORY: MagicMock()},
                agent_versions=MagicMock(), live_runs=MagicMock(),
            )
