"""Integration tests for the Agent Engine and Tool Registry against the real
PostgreSQL container.

Run inside the api container:
    sudo docker compose exec -T api pytest -q -p no:cacheprovider tests/integration/test_agent_engine.py

The gateway runs in this process (its real routes, governance, tool dispatcher,
cost ledger and model registry) with a scripted provider adapter in place of
DeepSeek. The Agent Engine talks to it only through HttpGatewayClient, exactly
as the worker does. The compose `worker` service must not be running.
"""

import json
import os
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import URL, Engine, create_engine, text
from sqlalchemy.exc import DBAPIError

from apps.gateway.adapters.base import BaseProviderAdapter
from apps.gateway.execution.pipeline import ExecutionPipeline
from apps.gateway.main import build_governance, build_tool_dispatcher, create_app
from apps.worker.executor import AgentExecutor
from apps.worker.loop import WorkerLoop
from core.agent_engine.application.run_agent import RunAgent
from core.agent_engine.domain.exceptions import GatewayDeniedError
from core.agent_engine.infrastructure.http_gateway import HttpGatewayClient
from core.agent_engine.infrastructure.sql_agents import SqlAgentStore
from core.contracts.governance import BudgetScope
from core.contracts.model_router import ModelCallResponse, UsageSummary
from core.contracts.records import EvidenceKind, RecordKind
from core.foundation.ids import new_uuid7
from core.governance.application.check_budget import CheckBudget
from core.governance.application.governance_service import GovernanceService
from core.governance.application.issue_verdict import IssueVerdict
from core.governance.domain.entities import Budget
from core.governance.infrastructure.sql_governance import (
    LoggingBudgetNotifier,
    SqlAuditLog,
    SqlEmergencyStateStore,
    SqlPolicyStore,
    SqlSpendReader,
    SqlVerdictStore,
)
from core.model_router.application.track_usage import TrackUsage
from core.model_router.domain.models import ProviderTier
from core.model_router.domain.pricing import worst_case_cost
from core.model_router.infrastructure.sql_registry import SqlModelRegistry
from core.model_router.infrastructure.sql_usage import SqlUsageStore
from core.task_queue.application.claim_job import ClaimJob, ownership_of
from core.task_queue.application.complete_job import CompleteJob
from core.task_queue.application.enqueue_job import EnqueueJob
from core.task_queue.application.execute_step import ExecuteStep
from core.task_queue.application.recover_expired import RecoverExpired
from core.task_queue.application.renew_lease import RenewLease
from core.task_queue.domain.lease import LeaseOwnership
from core.task_queue.infrastructure.sql_task_queue import (
    SqlHeartbeat,
    SqlJobClaimer,
    SqlJobCompletion,
    SqlJobEnqueuer,
    SqlJobReader,
    SqlRecovery,
    SqlStepStore,
    SqlWorkerRegistry,
)
from core.workflow_engine.application.dependencies import MarkReady
from core.workflow_engine.application.dispatch import DispatchReadyTasks
from core.workflow_engine.application.records import RecordEvidence, SubmitRecord
from core.workflow_engine.application.sync_jobs import SyncTasksWithJobs
from core.workflow_engine.infrastructure.sql_workflow import (
    SqlEvidenceStore,
    SqlRecordStore,
    SqlTaskStore,
)

SECRET = "integration-internal-secret"  # secret-scan: allow (test fixture)
INSUFFICIENT_PRIVILEGE = "42501"
FOREIGN_KEY_VIOLATION = "23503"
TOOL = "read_task_history"
REPORT = json.dumps({"kind": "report", "payload": {"summary": "implemented and tested"}})
BLOCKED = json.dumps({"kind": "blocked", "payload": {"reason": "no repository access"}})


def _make_engine(username: str, password: str) -> Engine:
    url = URL.create(
        "postgresql+psycopg",
        username=username,
        password=password,
        host=os.environ.get("DB_HOST", "db"),
        port=int(os.environ.get("DB_PORT", "5432")),
        database=os.environ.get("DB_NAME", "aicos"),
    )
    return create_engine(url, pool_size=5, pool_timeout=10, pool_pre_ping=True)


@pytest.fixture(scope="module")
def app_engine() -> Iterator[Engine]:
    engine = _make_engine("app", os.environ["APP_DB_PASSWORD"])
    yield engine
    engine.dispose()


@pytest.fixture(scope="module")
def worker_engine() -> Iterator[Engine]:
    engine = _make_engine("worker", os.environ["WORKER_DB_PASSWORD"])
    yield engine
    engine.dispose()


@pytest.fixture(scope="module")
def governance_engine() -> Iterator[Engine]:
    engine = _make_engine("governance", os.environ["GOVERNANCE_DB_PASSWORD"])
    with engine.begin() as conn:
        conn.execute(text("UPDATE emergency_lock SET is_active = false WHERE id = 1"))
        # admission needs an active policy version
        conn.execute(
            text(
                "INSERT INTO policy_version (id, git_commit, activation_time) "
                "VALUES (:id, 'test', :at)"
            ),
            {"id": str(new_uuid7()), "at": datetime.now(timezone.utc)},
        )
    yield engine
    engine.dispose()


@pytest.fixture(autouse=True)
def clean_slate(worker_engine: Engine) -> None:
    with worker_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE job SET state = 'cancelled', lease_expiry = NULL "
                "WHERE state IN ('queued', 'leased', 'running')"
            )
        )
        conn.execute(
            text(
                "UPDATE task SET state = 'cancelled' "
                "WHERE state NOT IN ('accepted', 'failed', 'cancelled')"
            )
        )


# --- scripted provider -------------------------------------------------------


def tool_call(name: str = TOOL, arguments: dict | None = None) -> dict:
    return {
        "id": f"call-{uuid.uuid4().hex[:8]}",
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments or {})},
    }


class ScriptedAdapter(BaseProviderAdapter):
    """Stands in for the provider: returns the scripted replies in order."""

    def __init__(self, replies: list, input_tokens: int = 100, output_tokens: int = 50) -> None:
        self.replies = list(replies)
        self.requests: list = []
        self._usage = UsageSummary(
            input_tokens=input_tokens, output_tokens=output_tokens,
            cache_read_tokens=0, cache_write_tokens=0,
        )

    def execute(self, request, spec) -> ModelCallResponse:
        self.requests.append(request)
        reply = self.replies.pop(0)
        content, calls = (reply, []) if isinstance(reply, str) else ("", reply)
        return ModelCallResponse(
            model_id=spec.model_id, provider=spec.provider,
            provider_model_id=spec.provider_model_id, content=content, tool_calls=calls,
            usage=self._usage, finish_reason="tool_calls" if calls else "stop",
        )

    def stream(self, request, spec):
        raise NotImplementedError


class AnyRunCap:
    """A budget cap on every run, in memory: no runtime role can write `budget`."""

    def __init__(self, cap: Decimal) -> None:
        self._cap = cap

    def get(self, scope: BudgetScope, scope_id: str) -> Budget | None:
        if scope is not BudgetScope.RUN:
            return None
        return Budget(id=new_uuid7(), scope=scope, scope_id=scope_id, cap=self._cap, set_by="test")


@dataclass(frozen=True)
class LiveRun:
    run_id: uuid.UUID
    worker_id: uuid.UUID
    job_id: uuid.UUID
    ownership: LeaseOwnership


class System:
    """Gateway (in-process) + worker-side Agent Engine, wired as in production."""

    def __init__(
        self,
        app_engine: Engine,
        worker_engine: Engine,
        governance_engine: Engine,
        adapter: ScriptedAdapter,
        run_cap: Decimal | None = None,
    ) -> None:
        self.app_engine, self.worker_engine = app_engine, worker_engine
        self.governance_engine = governance_engine
        self.adapter = adapter

        # --- gateway side
        if run_cap is None:
            governance = build_governance(app_engine, governance_engine)
        else:
            governance = GovernanceService(
                issue_verdict=IssueVerdict(
                    SqlPolicyStore(governance_engine), SqlVerdictStore(governance_engine)
                ),
                emergency=SqlEmergencyStateStore(governance_engine),
                check_budget=CheckBudget(
                    budgets=AnyRunCap(run_cap),
                    spend=SqlSpendReader(app_engine),
                    audit=SqlAuditLog(governance_engine),
                    alerts=LoggingBudgetNotifier(),
                ),
            )
        app = create_app(
            internal_secret=SECRET, deepseek_api_key="unused", deepseek_base_url="http://unused",
            deepseek_timeout=1.0, registry=SqlModelRegistry(app_engine), governance=governance,
            tool_dispatcher=build_tool_dispatcher(app_engine, governance),
        )
        app.state.pipeline = ExecutionPipeline(
            adapters={"deepseek": adapter},
            governance=governance,
            track_usage=TrackUsage(SqlUsageStore(app_engine)),
        )
        self.gateway = HttpGatewayClient(TestClient(app, raise_server_exceptions=False), SECRET)

        # --- worker side
        self.agents = SqlAgentStore(worker_engine)
        self.tasks = SqlTaskStore(worker_engine)
        self.records = SqlRecordStore(worker_engine)
        self.evidence = SqlEvidenceStore(worker_engine)
        self.submit = SubmitRecord(self.tasks, self.records, self.evidence)
        self.mark_ready = MarkReady(self.tasks)
        self.dispatch = DispatchReadyTasks(
            self.tasks, EnqueueJob(SqlJobEnqueuer(app_engine)), self.agents
        )
        self.sync = SyncTasksWithJobs(self.tasks, SqlJobReader(worker_engine), self.records)
        self.run_agent = RunAgent(self.agents, self.tasks, self.records, self.gateway, self.submit)

    # --- setup helpers (app role creates definitions and tasks)

    def new_agent(self, tools=(TOOL,), status: str = "active") -> tuple[uuid.UUID, uuid.UUID]:
        agent_id, version_id = uuid.uuid4(), uuid.uuid4()
        with self.app_engine.begin() as conn:
            conn.execute(
                text("INSERT INTO agent (id, role, department) VALUES (:id, 'engineer', 'engineering')"),
                {"id": str(agent_id)},
            )
            conn.execute(
                text(
                    "INSERT INTO agent_version "
                    "(id, agent_id, instructions, requested_tools, tier, status) "
                    "VALUES (:id, :agent_id, 'You are a careful engineer.', :tools, 'fast', :status)"
                ),
                {"id": str(version_id), "agent_id": str(agent_id), "tools": list(tools), "status": status},
            )
        return agent_id, version_id

    def new_task(self, owner: uuid.UUID | None) -> uuid.UUID:
        task_id = uuid.uuid4()
        with self.app_engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO task (id, department, acceptance_criteria, owner_agent_id) "
                    "VALUES (:id, 'engineering', 'Tests pass.', :owner)"
                ),
                {"id": str(task_id), "owner": str(owner) if owner else None},
            )
        return task_id

    def claimed_run(self, task_id: uuid.UUID, running: bool = True) -> "LiveRun":
        """Dispatch the task, claim its job and (by default) mark it running:
        the state a worker is in when its agent calls a tool."""
        self.mark_ready.execute(task_id)
        self.dispatch.execute()
        worker = SqlWorkerRegistry(self.worker_engine).register("agent-test", os.getpid())
        claim = SqlJobClaimer(self.worker_engine).claim(worker.id)
        assert claim is not None and claim.task_id == task_id
        ownership = ownership_of(claim, worker.id)
        if running:
            SqlJobCompletion(self.worker_engine).mark_running(ownership)
        return LiveRun(claim.run_id, worker.id, claim.job_id, ownership)

    def call(self, version_id: uuid.UUID, run: "LiveRun", arguments: dict | None = None,
             tool: str = TOOL, worker_id: uuid.UUID | None = None) -> dict:
        return self.gateway.call_tool(
            version_id, run.run_id, worker_id or run.worker_id, tool, arguments or {}
        )

    def work(self) -> None:
        engine = self.worker_engine
        worker_id = SqlWorkerRegistry(engine).register("agent-test", os.getpid()).id
        loop = WorkerLoop(
            worker_id=worker_id,
            claim_job=ClaimJob(SqlJobClaimer(engine)),
            renew_lease=RenewLease(SqlHeartbeat(engine)),
            execute_step=ExecuteStep(SqlStepStore(engine)),
            complete_job=CompleteJob(SqlJobCompletion(engine)),
            recover_expired=RecoverExpired(SqlRecovery(engine)),
            executor=AgentExecutor(self.run_agent, worker_id),
            heartbeat_seconds=0.05,
            poll_seconds=0.05,
            on_job_succeeded=lambda claim: self.sync.execute_for(claim.task_id),
            idle_steps=(self.dispatch.execute, self.sync.execute),
        )
        for _ in range(50):
            if not loop.run_once():
                return
        raise AssertionError("worker loop did not settle")

    # --- reads

    def one(self, engine: Engine, sql: str, **params):
        with engine.connect() as conn:
            return conn.execute(text(sql), params).one()

    def all(self, engine: Engine, sql: str, **params) -> list:
        with engine.connect() as conn:
            return conn.execute(text(sql), params).all()

    def task_state(self, task_id: uuid.UUID) -> str:
        return self.one(self.worker_engine, "SELECT state FROM task WHERE id = :id", id=str(task_id)).state

    def job(self, task_id: uuid.UUID):
        return self.one(
            self.worker_engine,
            "SELECT id, state, pinned_agent_version FROM job WHERE task_id = :id",
            id=str(task_id),
        )

    def run_id(self, task_id: uuid.UUID) -> uuid.UUID:
        return self.one(
            self.worker_engine,
            "SELECT r.id FROM run r JOIN job j ON j.id = r.job_id WHERE j.task_id = :id",
            id=str(task_id),
        ).id

    def verdicts(self, tool: str) -> int:
        return self.one(
            self.governance_engine, "SELECT count(*) AS n FROM verdict WHERE tool = :tool", tool=tool
        ).n


@pytest.fixture
def make_system(app_engine: Engine, worker_engine: Engine, governance_engine: Engine):
    def make(replies=(), **options) -> System:
        return System(
            app_engine, worker_engine, governance_engine, ScriptedAdapter(list(replies)), **options
        )

    return make


# --- AgentVersion pinning ----------------------------------------------------


def test_dispatch_pins_the_owners_active_version_on_the_job(make_system) -> None:
    system = make_system()
    agent_id, version_id = system.new_agent()
    task_id = system.new_task(agent_id)
    system.mark_ready.execute(task_id)

    assert system.dispatch.execute() == 1

    job = system.job(task_id)
    assert job.pinned_agent_version == version_id
    assert system.task_state(task_id) == "running"


def test_task_without_a_runnable_owner_is_not_dispatched(make_system) -> None:
    system = make_system()
    draft_agent, _ = system.new_agent(status="draft")
    retired_agent, _ = system.new_agent(status="retired")
    tasks = [system.new_task(None), system.new_task(draft_agent), system.new_task(retired_agent)]
    for task_id in tasks:
        system.mark_ready.execute(task_id)

    assert system.dispatch.execute() == 0

    for task_id in tasks:
        assert system.task_state(task_id) == "ready"
        assert system.all(
            system.worker_engine, "SELECT 1 FROM job WHERE task_id = :id", id=str(task_id)
        ) == []


def test_job_cannot_be_pinned_to_a_version_that_does_not_exist(make_system, app_engine) -> None:
    system = make_system()
    task_id = system.new_task(None)
    with pytest.raises(DBAPIError) as exc_info:
        with app_engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO job (id, task_id, type, idempotency_key, pinned_agent_version) "
                    "VALUES (:id, :task_id, 'task_run', :key, :version)"
                ),
                {
                    "id": str(uuid.uuid4()), "task_id": str(task_id),
                    "key": f"pin-{uuid.uuid4()}", "version": str(uuid.uuid4()),
                },
            )
    assert exc_info.value.orig.sqlstate == FOREIGN_KEY_VIOLATION


def test_an_agent_has_at_most_one_active_version(make_system, app_engine) -> None:
    system = make_system()
    agent_id, _ = system.new_agent()
    with pytest.raises(DBAPIError):
        with app_engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO agent_version (id, agent_id, instructions, tier, status) "
                    "VALUES (:id, :agent_id, 'second', 'fast', 'active')"
                ),
                {"id": str(uuid.uuid4()), "agent_id": str(agent_id)},
            )


# --- effective tool list, through the real policy ----------------------------


def test_effective_tools_is_requested_intersect_granted(make_system) -> None:
    system = make_system()
    _, wants_more = system.new_agent(tools=(TOOL, "deploy_production", "send_email"))
    _, wants_only_ungranted = system.new_agent(tools=("deploy_production",))
    _, wants_nothing = system.new_agent(tools=())

    assert [t.name for t in system.gateway.effective_tools(wants_more)] == [TOOL]
    assert system.gateway.effective_tools(wants_only_ungranted) == []
    assert system.gateway.effective_tools(wants_nothing) == []


# --- the tool: admitted and executed / refused -------------------------------


def test_read_task_history_passes_admission_and_returns_real_history(make_system) -> None:
    system = make_system()
    agent_id, version_id = system.new_agent()
    task_id = system.new_task(agent_id)
    run = system.claimed_run(task_id)
    system.submit.execute(
        task_id, RecordKind.REPORT, {"summary": "earlier attempt"}, sender="previous-author"
    )
    RecordEvidence(system.tasks, system.evidence).execute(
        task_id, EvidenceKind.TEST, "pytest", "ci/run/7", "sha256:abc", exit_code=0
    )
    before = system.verdicts(TOOL)

    result = system.call(version_id, run, {"limit": 10})

    assert result["task_id"] == str(task_id)
    assert [(r["kind"], r["sender"], r["payload"]) for r in result["records"]] == [
        ("report", "previous-author", {"summary": "earlier attempt", "deliverable": ""})
    ]
    assert [(e["kind"], e["source"], e["exit_code"]) for e in result["evidence"]] == [
        ("test", "pytest", 0)
    ]
    # the call went through governance: an allow verdict was written for it
    assert system.verdicts(TOOL) == before + 1
    last = system.one(
        system.governance_engine,
        "SELECT decision, permission_level FROM verdict WHERE tool = :tool "
        "ORDER BY issued_at DESC LIMIT 1",
        tool=TOOL,
    )
    assert (last.decision, last.permission_level) == ("allow", "l0")


def test_unauthorised_tool_calls_are_refused(make_system) -> None:
    system = make_system()
    # granted by policy, but this definition never asked for it
    agent_a, version_without_tools = system.new_agent(tools=())
    run_a = system.claimed_run(system.new_task(agent_a))
    with pytest.raises(GatewayDeniedError) as not_requested:
        system.call(version_without_tools, run_a)
    assert not_requested.value.code == "governance_denied"
    assert "not requested" in not_requested.value.detail

    # requested by the definition, but policy does not know the tool: L4/deny
    agent_b, version_wanting_deploy = system.new_agent(tools=("deploy_production",))
    run_b = system.claimed_run(system.new_task(agent_b))
    before = system.verdicts("deploy_production")
    with pytest.raises(GatewayDeniedError) as unknown_tool:
        system.call(version_wanting_deploy, run_b, tool="deploy_production")
    assert unknown_tool.value.code == "governance_denied"
    assert system.verdicts("deploy_production") == before + 1
    denied = system.one(
        system.governance_engine,
        "SELECT decision, permission_level FROM verdict WHERE tool = 'deploy_production' "
        "ORDER BY issued_at DESC LIMIT 1",
    )
    assert (denied.decision, denied.permission_level) == ("deny", "l4")


def test_tool_reads_only_the_task_of_the_calling_run(make_system) -> None:
    system = make_system()
    agent_id, version_id = system.new_agent()
    mine, other = system.new_task(agent_id), system.new_task(agent_id)
    system.submit.execute(other, RecordKind.REPORT, {"summary": "other task secret"}, sender="x")
    my_run = system.claimed_run(mine)

    result = system.call(version_id, my_run)
    assert result["task_id"] == str(mine)
    assert result["records"] == []

    # the task cannot be chosen through an argument
    for smuggled in ({"task_id": str(other)}, {"run_id": str(uuid.uuid4())}):
        with pytest.raises(GatewayDeniedError) as exc_info:
            system.call(version_id, my_run, smuggled)
        assert exc_info.value.code == "invalid_arguments"


# --- lease binding: a run id alone opens nothing -----------------------------


def _assert_not_live(system: System, version_id: uuid.UUID, run: LiveRun, **kwargs) -> None:
    with pytest.raises(GatewayDeniedError) as exc_info:
        system.call(version_id, run, **kwargs)
    assert exc_info.value.code == "governance_denied"
    assert "not a live run leased by worker" in exc_info.value.detail


def test_unknown_run_is_refused(make_system) -> None:
    system = make_system()
    agent_id, version_id = system.new_agent()
    run = system.claimed_run(system.new_task(agent_id))
    ghost = LiveRun(uuid.uuid4(), run.worker_id, run.job_id, run.ownership)
    _assert_not_live(system, version_id, ghost)


def test_another_worker_cannot_use_a_run_it_does_not_hold(make_system) -> None:
    system = make_system()
    agent_id, version_id = system.new_agent()
    run = system.claimed_run(system.new_task(agent_id))
    intruder = SqlWorkerRegistry(system.worker_engine).register("intruder", os.getpid()).id

    _assert_not_live(system, version_id, run, worker_id=intruder)
    _assert_not_live(system, version_id, run, worker_id=uuid.uuid4())
    assert system.call(version_id, run)["records"] == []  # the holder still can


def test_claimed_but_not_yet_running_job_is_refused(make_system) -> None:
    system = make_system()
    agent_id, version_id = system.new_agent()
    run = system.claimed_run(system.new_task(agent_id), running=False)
    _assert_not_live(system, version_id, run)


def test_finished_run_can_no_longer_read_its_task(make_system) -> None:
    system = make_system()
    agent_id, version_id = system.new_agent()
    task_id = system.new_task(agent_id)
    run = system.claimed_run(task_id)
    assert system.call(version_id, run)["task_id"] == str(task_id)

    SqlJobCompletion(system.worker_engine).succeed(run.ownership)

    _assert_not_live(system, version_id, run)


def test_expired_lease_is_refused_even_before_anyone_recovers_the_job(make_system) -> None:
    system = make_system()
    agent_id, version_id = system.new_agent()
    run = system.claimed_run(system.new_task(agent_id))
    with system.worker_engine.begin() as conn:
        conn.execute(
            text("UPDATE job SET lease_expiry = now() - interval '1 second' WHERE id = :id"),
            {"id": str(run.job_id)},
        )
    _assert_not_live(system, version_id, run)


def test_run_taken_over_by_another_worker_is_refused_for_the_old_holder(make_system) -> None:
    system = make_system()
    agent_id, version_id = system.new_agent()
    task_id = system.new_task(agent_id)
    zombie = system.claimed_run(task_id)
    with system.worker_engine.begin() as conn:
        conn.execute(
            text("UPDATE job SET lease_expiry = now() - interval '1 second' WHERE id = :id"),
            {"id": str(zombie.job_id)},
        )
    SqlRecovery(system.worker_engine).recover_expired()
    new_worker = SqlWorkerRegistry(system.worker_engine).register("successor", os.getpid())
    claim = SqlJobClaimer(system.worker_engine).claim(new_worker.id)
    assert claim is not None and claim.job_id == zombie.job_id
    successor_ownership = ownership_of(claim, new_worker.id)
    SqlJobCompletion(system.worker_engine).mark_running(successor_ownership)
    successor = LiveRun(claim.run_id, new_worker.id, claim.job_id, successor_ownership)

    _assert_not_live(system, version_id, zombie)  # old run, old worker
    _assert_not_live(system, version_id, zombie, worker_id=new_worker.id)  # old run, new worker
    assert system.call(version_id, successor)["task_id"] == str(task_id)


def test_only_the_version_pinned_on_the_job_may_call_tools(make_system) -> None:
    system = make_system()
    agent_id, _pinned = system.new_agent()
    _, other_version = system.new_agent()  # also requests the tool, but is not pinned here
    run = system.claimed_run(system.new_task(agent_id))

    with pytest.raises(GatewayDeniedError) as exc_info:
        system.call(other_version, run)

    assert exc_info.value.code == "governance_denied"
    assert "not the version pinned" in exc_info.value.detail


# --- end to end --------------------------------------------------------------


def test_agent_run_uses_the_tool_reports_and_moves_the_task_to_review(make_system) -> None:
    system = make_system([[tool_call(arguments={"limit": 5})], REPORT])
    agent_id, version_id = system.new_agent()
    task_id = system.new_task(agent_id)
    system.mark_ready.execute(task_id)

    system.work()

    assert system.task_state(task_id) == "in_review"
    assert system.job(task_id).state == "succeeded"
    run_id = system.run_id(task_id)

    # the Report was written by the agent, tied to its run
    records = system.all(
        system.worker_engine,
        "SELECT kind, sender, status, run_id, payload FROM record WHERE task_id = :id "
        "ORDER BY created_at, id",
        id=str(task_id),
    )
    assert [(r.kind, r.sender, r.status) for r in records] == [
        ("report", str(agent_id), "recorded"),
        ("review_request", "workflow_engine", "applied"),
    ]
    assert records[0].run_id == run_id
    assert records[0].payload == {"summary": "implemented and tested", "deliverable": ""}

    # model call, tool call, model call — each a step of the run
    steps = system.all(
        system.worker_engine,
        "SELECT kind FROM step WHERE run_id = :run ORDER BY sequence",
        run=str(run_id),
    )
    assert [s.kind for s in steps] == ["model_call", "tool_call", "model_call"]

    # the model was offered exactly the effective tool list, and saw the tool result
    first, second = system.adapter.requests
    assert [t.name for t in first.tools] == [TOOL]
    assert second.messages[-1]["role"] == "tool"
    assert str(task_id) in second.messages[-1]["content"]


def test_run_id_reaches_the_gateway_and_the_cost_ledger(make_system) -> None:
    system = make_system([[tool_call()], REPORT])
    agent_id, _ = system.new_agent()
    task_id = system.new_task(agent_id)
    system.mark_ready.execute(task_id)

    system.work()

    run_id = system.run_id(task_id)
    assert [request.run_id for request in system.adapter.requests] == [run_id, run_id]
    ledger = system.all(
        system.app_engine,
        "SELECT cost_usd, error_code FROM cost_ledger WHERE run_id = :run",
        run=str(run_id),
    )
    assert len(ledger) == 2
    assert all(row.error_code is None and row.cost_usd > 0 for row in ledger)
    spent = SqlSpendReader(system.app_engine).spent(
        BudgetScope.RUN, str(run_id), datetime.now(timezone.utc)
    )
    assert spent == sum(Decimal(str(row.cost_usd)) for row in ledger)


def test_run_budget_stops_the_agents_next_model_call(make_system, app_engine) -> None:
    """Group 2's run-scope budget, enforced for the first time on a real run."""
    spec = SqlModelRegistry(app_engine).list_by_tier(ProviderTier.FAST)[0]
    reserve = worst_case_cost(spec, None)
    # The first call fits (0 spent + reserve <= cap). It then records a cost
    # larger than the cap, so the reserve for the second call cannot fit.
    system = make_system(
        [[tool_call()], REPORT], run_cap=reserve * Decimal("1.5")
    )
    system.adapter._usage = UsageSummary(
        input_tokens=5_000_000, output_tokens=8_192, cache_read_tokens=0, cache_write_tokens=0
    )
    agent_id, _ = system.new_agent()
    task_id = system.new_task(agent_id)
    system.mark_ready.execute(task_id)

    system.work()

    run_id = system.run_id(task_id)
    assert len(system.adapter.requests) == 1  # the second call never reached the provider
    assert system.job(task_id).state == "failed"  # a budget stop is not retried
    assert system.task_state(task_id) == "failed"
    assert system.all(
        system.worker_engine, "SELECT 1 FROM record WHERE task_id = :id", id=str(task_id)
    ) == []
    assert len(system.all(
        system.app_engine, "SELECT 1 FROM cost_ledger WHERE run_id = :run", run=str(run_id)
    )) == 1
    events = [
        row.event for row in system.all(
            system.governance_engine,
            "SELECT event FROM audit_log WHERE subject = :subject ORDER BY recorded_at, id",
            subject=f"budget:run:{run_id}",
        )
    ]
    assert events[-1] == "budget.exceeded"


def test_blocked_output_blocks_the_task(make_system) -> None:
    system = make_system([BLOCKED])
    agent_id, _ = system.new_agent()
    task_id = system.new_task(agent_id)
    system.mark_ready.execute(task_id)

    system.work()

    assert system.task_state(task_id) == "blocked"
    record = system.one(
        system.worker_engine,
        "SELECT kind, status, payload FROM record WHERE task_id = :id",
        id=str(task_id),
    )
    assert (record.kind, record.status) == ("blocked", "applied")
    assert record.payload == {"reason": "no repository access"}


@pytest.mark.parametrize(
    "output",
    [
        "The task is complete.",
        json.dumps({"kind": "report", "payload": {"summary": "x", "state": "accepted"}}),
        json.dumps({"kind": "review_result", "payload": {"decision": "approved"}}),
    ],
)
def test_invalid_output_writes_no_record_and_fails_the_job(make_system, output: str) -> None:
    system = make_system([output])
    agent_id, _ = system.new_agent()
    task_id = system.new_task(agent_id)
    system.mark_ready.execute(task_id)

    system.work()

    assert system.all(
        system.worker_engine, "SELECT 1 FROM record WHERE task_id = :id", id=str(task_id)
    ) == []
    assert system.job(task_id).state == "failed"
    assert system.task_state(task_id) == "failed"
    assert len(system.adapter.requests) == 1  # validation failures are not retried


def test_tool_the_model_invents_is_refused_by_governance_and_the_run_continues(
    make_system,
) -> None:
    system = make_system([[tool_call(name="deploy_production")], REPORT])
    agent_id, _ = system.new_agent()
    task_id = system.new_task(agent_id)
    system.mark_ready.execute(task_id)
    before = system.verdicts("deploy_production")

    system.work()

    assert system.verdicts("deploy_production") == before + 1  # denied in the gateway
    refusal = json.loads(system.adapter.requests[1].messages[-1]["content"])
    assert refusal["error"] == "governance_denied"
    assert system.task_state(task_id) == "in_review"


# --- privileges --------------------------------------------------------------

_ID = "00000000-0000-7000-8000-000000000001"


@pytest.mark.parametrize(
    "statement",
    [
        f"INSERT INTO agent (id, role, department) VALUES ('{_ID}', 'r', 'd')",
        f"INSERT INTO agent_version (id, agent_id, instructions, tier) VALUES ('{_ID}', '{_ID}', 'i', 'fast')",
        "UPDATE agent SET role = 'admin'",
        "UPDATE agent_version SET requested_tools = '{deploy_production}'",
        "UPDATE agent_version SET status = 'active'",
        "DELETE FROM agent_version",
    ],
)
def test_worker_cannot_change_agent_definitions(worker_engine: Engine, statement: str) -> None:
    with pytest.raises(DBAPIError) as exc_info:
        with worker_engine.begin() as conn:
            conn.execute(text(statement))
    assert exc_info.value.orig.sqlstate == INSUFFICIENT_PRIVILEGE


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE agent_version SET status = 'active'",
        "UPDATE agent_version SET requested_tools = '{deploy_production}'",
        "DELETE FROM agent_version",
        "DELETE FROM agent",
        "UPDATE run SET state = 'succeeded'",
    ],
)
def test_app_cannot_change_a_version_once_written(app_engine: Engine, statement: str) -> None:
    with pytest.raises(DBAPIError) as exc_info:
        with app_engine.begin() as conn:
            conn.execute(text(statement))
    assert exc_info.value.orig.sqlstate == INSUFFICIENT_PRIVILEGE
