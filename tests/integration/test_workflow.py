"""Integration tests for the workflow engine against the real PostgreSQL container.

Run inside the api container:
    sudo docker compose exec -T api pytest -q -p no:cacheprovider tests/integration/test_workflow.py

Two engines are used, as in the worker process: `app` creates tasks and
dependencies and enqueues jobs; `worker` writes task state, records and
evidence. Dispatch and sync sweep every task, and no role may DELETE queue or
task rows, so each test first cancels the tasks and jobs earlier tests left
open. The compose `worker` service must not be running.
"""

import os
import uuid
from collections.abc import Iterator

import pytest
from sqlalchemy import URL, Engine, create_engine, text
from sqlalchemy.exc import DBAPIError

from apps.worker.executor import StubExecutor
from apps.worker.loop import WorkerLoop
from apps.worker.stubs import STUB_AUTHOR_ID, StubReporter, StubReviewer
from core.contracts.records import EvidenceKind, RecordKind, ReviewDecision
from core.contracts.task_queue import EnqueueRequest, JobClaimResult
from core.agent_engine.infrastructure.sql_agents import SqlAgentStore
from core.task_queue.application.claim_job import ClaimJob
from core.task_queue.application.complete_job import CompleteJob
from core.task_queue.application.enqueue_job import EnqueueJob
from core.task_queue.application.execute_step import ExecuteStep
from core.task_queue.application.recover_expired import RecoverExpired
from core.task_queue.application.renew_lease import RenewLease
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
from core.workflow_engine.application.dependencies import AddDependency, MarkReady
from core.workflow_engine.application.dispatch import DispatchReadyTasks
from core.workflow_engine.application.records import RecordEvidence, SubmitRecord
from core.workflow_engine.application.sync_jobs import SyncTasksWithJobs
from core.workflow_engine.domain.exceptions import (
    DependenciesNotAcceptedError,
    DependencyCycleError,
    IndependentReviewError,
    MissingEvidenceError,
)
from core.workflow_engine.domain.rules import job_idempotency_key
from core.workflow_engine.infrastructure.sql_workflow import (
    SqlDependencyStore,
    SqlEvidenceStore,
    SqlRecordStore,
    SqlTaskStore,
)

INSUFFICIENT_PRIVILEGE = "42501"
CHECK_VIOLATION = "23514"
REVIEWER = "stub-reviewer"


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


@pytest.fixture(scope="module", autouse=True)
def emergency_inactive() -> Iterator[None]:
    engine = _make_engine("governance", os.environ["GOVERNANCE_DB_PASSWORD"])
    with engine.begin() as conn:
        conn.execute(text("UPDATE emergency_lock SET is_active = false WHERE id = 1"))
    engine.dispose()
    yield


@pytest.fixture(autouse=True)
def clean_slate(worker_engine: Engine) -> None:
    """Cancel every open task and job so sweeps only see this test's rows."""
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


class Workflow:
    """The workflow stack wired the way apps/worker/main.py wires it."""

    def __init__(self, app_engine: Engine, worker_engine: Engine) -> None:
        self.app_engine = app_engine
        self.worker_engine = worker_engine
        self.tasks = SqlTaskStore(worker_engine)
        self.records = SqlRecordStore(worker_engine)
        self.evidence = SqlEvidenceStore(worker_engine)
        self.enqueue = EnqueueJob(SqlJobEnqueuer(app_engine))
        self.add_dependency = AddDependency(SqlDependencyStore(app_engine))
        self.mark_ready = MarkReady(self.tasks)
        self.dispatch = DispatchReadyTasks(
            self.tasks, self.enqueue, SqlAgentStore(worker_engine)
        )
        self.owner_agent_id = self._new_agent()
        self.sync = SyncTasksWithJobs(self.tasks, SqlJobReader(worker_engine), self.records)
        self.submit = SubmitRecord(self.tasks, self.records, self.evidence)
        self.record_evidence = RecordEvidence(self.tasks, self.evidence)
        self.reporter = StubReporter(self.submit)
        self.reviewer = StubReviewer(self.submit, REVIEWER)

    def _new_agent(self) -> uuid.UUID:
        """An agent with an active version: dispatch needs one to pin on the job."""
        agent_id = uuid.uuid4()
        with self.app_engine.begin() as conn:
            conn.execute(
                text("INSERT INTO agent (id, role, department) VALUES (:id, 'engineer', 'engineering')"),
                {"id": str(agent_id)},
            )
            conn.execute(
                text(
                    "INSERT INTO agent_version (id, agent_id, instructions, tier, status) "
                    "VALUES (:id, :agent_id, 'test', 'fast', 'active')"
                ),
                {"id": str(uuid.uuid4()), "agent_id": str(agent_id)},
            )
        return agent_id

    def new_task(self) -> uuid.UUID:
        task_id = uuid.uuid4()
        with self.app_engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO task (id, department, owner_agent_id) "
                    "VALUES (:id, 'engineering', :owner)"
                ),
                {"id": str(task_id), "owner": str(self.owner_agent_id)},
            )
        return task_id

    def loop(self, *, hook: bool = True, idle: bool = True) -> WorkerLoop:
        engine = self.worker_engine

        def on_job_succeeded(claim: JobClaimResult) -> None:
            self.reporter.report(claim.task_id, claim.run_id)
            self.sync.execute_for(claim.task_id)

        return WorkerLoop(
            worker_id=SqlWorkerRegistry(engine).register("workflow-test", os.getpid()).id,
            claim_job=ClaimJob(SqlJobClaimer(engine)),
            renew_lease=RenewLease(SqlHeartbeat(engine)),
            execute_step=ExecuteStep(SqlStepStore(engine)),
            complete_job=CompleteJob(SqlJobCompletion(engine)),
            recover_expired=RecoverExpired(SqlRecovery(engine)),
            executor=StubExecutor(),
            heartbeat_seconds=0.05,
            poll_seconds=0.05,
            on_job_succeeded=on_job_succeeded if hook else None,
            idle_steps=(self.dispatch.execute, self.sync.execute) if idle else (),
        )

    def work(self, **loop_options) -> None:
        """Run a worker until it has nothing left to do."""
        loop = self.loop(**loop_options)
        for _ in range(50):
            if not loop.run_once():
                return
        raise AssertionError("worker loop did not settle")

    def add_evidence(self, task_id: uuid.UUID) -> None:
        self.record_evidence.execute(
            task_id, EvidenceKind.TEST, "pytest", "ci/run/1", "sha256:abc", exit_code=0
        )

    def to_review(self, task_id: uuid.UUID) -> None:
        self.mark_ready.execute(task_id)
        self.work()
        assert self.state(task_id) == "in_review"

    def accept(self, task_id: uuid.UUID) -> None:
        self.to_review(task_id)
        self.add_evidence(task_id)
        self.reviewer.review(task_id, ReviewDecision.APPROVED)
        assert self.state(task_id) == "accepted"

    # --- reads

    def state(self, task_id: uuid.UUID) -> str:
        return self.task_row(task_id).state

    def task_row(self, task_id: uuid.UUID):
        with self.worker_engine.connect() as conn:
            return conn.execute(
                text("SELECT state, revision_round FROM task WHERE id = :id"),
                {"id": str(task_id)},
            ).one()

    def jobs(self, task_id: uuid.UUID) -> list[tuple[str, str]]:
        with self.worker_engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT idempotency_key, state FROM job WHERE task_id = :id "
                    "ORDER BY created_at, id"
                ),
                {"id": str(task_id)},
            ).all()
        return [(r.idempotency_key, r.state) for r in rows]

    def record_rows(self, task_id: uuid.UUID) -> list[tuple[str, str, str]]:
        with self.worker_engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT kind, sender, status FROM record WHERE task_id = :id "
                    "ORDER BY created_at, id"
                ),
                {"id": str(task_id)},
            ).all()
        return [(r.kind, r.sender, r.status) for r in rows]


@pytest.fixture
def wf(app_engine: Engine, worker_engine: Engine) -> Workflow:
    return Workflow(app_engine, worker_engine)


# --- dependency gate --------------------------------------------------------


def test_task_is_not_ready_until_its_dependency_is_accepted(wf: Workflow) -> None:
    dependency, task_id = wf.new_task(), wf.new_task()
    wf.add_dependency.execute(task_id, dependency)

    with pytest.raises(DependenciesNotAcceptedError) as exc_info:
        wf.mark_ready.execute(task_id)
    assert exc_info.value.pending == [dependency]
    assert wf.state(task_id) == "proposed"

    # in_review is not enough either
    wf.to_review(dependency)
    with pytest.raises(DependenciesNotAcceptedError):
        wf.mark_ready.execute(task_id)

    wf.add_evidence(dependency)
    wf.reviewer.review(dependency, ReviewDecision.APPROVED)
    assert wf.state(dependency) == "accepted"

    wf.mark_ready.execute(task_id)
    assert wf.state(task_id) == "ready"


def test_proposed_tasks_are_never_promoted_automatically(wf: Workflow) -> None:
    task_id = wf.new_task()
    wf.work()
    assert wf.state(task_id) == "proposed"
    assert wf.jobs(task_id) == []


def test_dependency_cycles_are_rejected(wf: Workflow, app_engine: Engine) -> None:
    a, b, c = wf.new_task(), wf.new_task(), wf.new_task()
    wf.add_dependency.execute(b, a)
    wf.add_dependency.execute(c, b)

    with pytest.raises(DependencyCycleError):
        wf.add_dependency.execute(a, c)  # a -> c -> b -> a
    with pytest.raises(DependencyCycleError):
        wf.add_dependency.execute(a, a)

    # the database refuses a self-dependency even without the application check
    with pytest.raises(DBAPIError) as exc_info:
        with app_engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO task_dependency (task_id, depends_on_task_id) "
                    "VALUES (:id, :id)"
                ),
                {"id": str(a)},
            )
    assert exc_info.value.orig.sqlstate == CHECK_VIOLATION


# --- dispatch ---------------------------------------------------------------


def test_dispatch_creates_one_job_however_often_it_runs(wf: Workflow) -> None:
    task_id = wf.new_task()
    wf.mark_ready.execute(task_id)

    assert wf.dispatch.execute() == 1
    assert wf.dispatch.execute() == 0
    assert wf.dispatch.execute() == 0

    assert wf.state(task_id) == "running"
    assert wf.jobs(task_id) == [(job_idempotency_key(task_id, 0), "queued")]


def test_crash_between_enqueue_and_task_update_is_healed(wf: Workflow) -> None:
    task_id = wf.new_task()
    wf.mark_ready.execute(task_id)
    # Dispatch got as far as the enqueue, then died: task still ready, job exists.
    wf.enqueue.execute(
        EnqueueRequest(
            task_id=task_id, type="task_run", idempotency_key=job_idempotency_key(task_id, 0)
        )
    )
    assert wf.state(task_id) == "ready"

    assert wf.dispatch.execute() == 1

    assert wf.state(task_id) == "running"
    assert len(wf.jobs(task_id)) == 1


def test_job_that_ran_while_the_task_still_said_ready_is_not_lost(wf: Workflow) -> None:
    task_id = wf.new_task()
    wf.mark_ready.execute(task_id)
    wf.enqueue.execute(
        EnqueueRequest(
            task_id=task_id, type="task_run", idempotency_key=job_idempotency_key(task_id, 0)
        )
    )
    wf.work(hook=False, idle=False)  # a worker runs the job; nobody updated the task
    assert wf.state(task_id) == "ready"
    assert wf.jobs(task_id)[0][1] == "succeeded"

    assert wf.sync.execute() == 1
    assert wf.state(task_id) == "in_review"


# --- end to end through the worker loop -------------------------------------


def test_worker_idle_loop_dispatches_runs_and_moves_the_task_to_review(wf: Workflow) -> None:
    task_id = wf.new_task()
    wf.mark_ready.execute(task_id)

    wf.work()

    assert wf.state(task_id) == "in_review"
    assert wf.jobs(task_id) == [(job_idempotency_key(task_id, 0), "succeeded")]
    assert wf.record_rows(task_id) == [
        ("report", STUB_AUTHOR_ID, "recorded"),
        ("review_request", "workflow_engine", "applied"),
    ]
    with wf.worker_engine.connect() as conn:
        report_run = conn.execute(
            text("SELECT run_id FROM record WHERE task_id = :id AND kind = 'report'"),
            {"id": str(task_id)},
        ).scalar_one()
    assert report_run is not None  # the Report is tied to the run that produced it


def test_sweep_catches_a_job_whose_worker_never_reported_back(wf: Workflow) -> None:
    task_id = wf.new_task()
    wf.mark_ready.execute(task_id)
    wf.dispatch.execute()
    wf.work(hook=False, idle=False)  # job succeeds; the hook never runs
    assert wf.state(task_id) == "running"

    wf.work(idle=True)  # any worker's next idle turn

    assert wf.state(task_id) == "in_review"
    assert wf.sync.execute() == 0  # idempotent
    assert [r for r in wf.record_rows(task_id) if r[0] == "review_request"] == [
        ("review_request", "workflow_engine", "applied")
    ]


def test_dead_job_fails_the_task(wf: Workflow, worker_engine: Engine) -> None:
    task_id = wf.new_task()
    wf.mark_ready.execute(task_id)
    wf.dispatch.execute()
    with worker_engine.begin() as conn:
        conn.execute(text("UPDATE job SET state = 'dead' WHERE task_id = :id"), {"id": str(task_id)})

    wf.sync.execute()

    assert wf.state(task_id) == "failed"
    assert wf.record_rows(task_id) == []


# --- records and review -----------------------------------------------------


def test_blocked_record_blocks_a_running_task(wf: Workflow) -> None:
    task_id = wf.new_task()
    wf.mark_ready.execute(task_id)
    wf.dispatch.execute()

    wf.submit.execute(task_id, RecordKind.BLOCKED, {"reason": "no repository access"}, sender="a")

    assert wf.state(task_id) == "blocked"
    assert wf.record_rows(task_id) == [("blocked", "a", "applied")]


def test_author_cannot_review_own_work(wf: Workflow) -> None:
    task_id = wf.new_task()
    wf.to_review(task_id)
    wf.add_evidence(task_id)

    with pytest.raises(IndependentReviewError):
        StubReviewer(wf.submit, STUB_AUTHOR_ID).review(task_id, ReviewDecision.APPROVED)

    assert wf.state(task_id) == "in_review"
    assert wf.record_rows(task_id)[-1] == ("review_result", STUB_AUTHOR_ID, "rejected")


def test_acceptance_needs_evidence_and_an_independent_review(wf: Workflow) -> None:
    task_id = wf.new_task()
    wf.to_review(task_id)

    with pytest.raises(MissingEvidenceError):
        wf.reviewer.review(task_id, ReviewDecision.APPROVED)
    assert wf.state(task_id) == "in_review"

    wf.add_evidence(task_id)
    wf.reviewer.review(task_id, ReviewDecision.APPROVED)

    assert wf.state(task_id) == "accepted"
    assert wf.record_rows(task_id)[-2:] == [
        ("review_result", REVIEWER, "rejected"),
        ("review_result", REVIEWER, "applied"),
    ]


def test_two_revision_rounds_then_blocked(wf: Workflow, worker_engine: Engine) -> None:
    task_id = wf.new_task()
    wf.to_review(task_id)

    for expected_round in (1, 2):
        wf.reviewer.review(task_id, ReviewDecision.CHANGES_REQUESTED)
        row = wf.task_row(task_id)
        assert (row.state, row.revision_round) == ("revision", expected_round)
        wf.work()  # revision -> ready -> running (new job) -> in_review
        assert wf.state(task_id) == "in_review"

    # every round ran its own job
    assert wf.jobs(task_id) == [
        (job_idempotency_key(task_id, 0), "succeeded"),
        (job_idempotency_key(task_id, 1), "succeeded"),
        (job_idempotency_key(task_id, 2), "succeeded"),
    ]

    wf.reviewer.review(task_id, ReviewDecision.CHANGES_REQUESTED)
    row = wf.task_row(task_id)
    assert (row.state, row.revision_round) == ("blocked", 2)

    # a blocked task is not picked up again
    wf.work()
    assert wf.state(task_id) == "blocked"
    assert len(wf.jobs(task_id)) == 3

    # the database itself refuses a third round
    with pytest.raises(DBAPIError) as exc_info:
        with worker_engine.begin() as conn:
            conn.execute(
                text("UPDATE task SET revision_round = 3 WHERE id = :id"), {"id": str(task_id)}
            )
    assert exc_info.value.orig.sqlstate == CHECK_VIOLATION


def test_full_flow_to_accepted_unlocks_the_dependent_task(wf: Workflow) -> None:
    first, second = wf.new_task(), wf.new_task()
    wf.add_dependency.execute(second, first)

    wf.accept(first)
    wf.accept(second)

    assert (wf.state(first), wf.state(second)) == ("accepted", "accepted")


# --- privileges -------------------------------------------------------------

_SOME_ID = "00000000-0000-7000-8000-000000000001"


@pytest.mark.parametrize(
    "statement",
    [
        # app creates tasks and dependencies but never moves a task
        "UPDATE task SET state = 'accepted'",
        f"INSERT INTO record (id, task_id, kind, payload, sender, status) "
        f"VALUES ('{_SOME_ID}', '{_SOME_ID}', 'report', '{{}}', 'a', 'recorded')",
        f"INSERT INTO evidence (id, task_id, kind, source, reference, hash) "
        f"VALUES ('{_SOME_ID}', '{_SOME_ID}', 'test', 's', 'r', 'h')",
        "UPDATE record SET status = 'applied'",
        "DELETE FROM record",
        "DELETE FROM evidence",
        "DELETE FROM task_dependency",
    ],
)
def test_app_role_cannot_write_workflow_results(app_engine: Engine, statement: str) -> None:
    with pytest.raises(DBAPIError) as exc_info:
        with app_engine.begin() as conn:
            conn.execute(text(statement))
    assert exc_info.value.orig.sqlstate == INSUFFICIENT_PRIVILEGE


@pytest.mark.parametrize(
    "statement",
    [
        # records and evidence are append-only for everyone
        "UPDATE record SET status = 'applied'",
        "DELETE FROM record",
        "UPDATE evidence SET exit_code = 0",
        "DELETE FROM evidence",
        # the worker cannot reshape the task graph or create work
        f"INSERT INTO task_dependency (task_id, depends_on_task_id) "
        f"VALUES ('{_SOME_ID}', '{_SOME_ID}')",
        "DELETE FROM task_dependency",
        f"INSERT INTO task (id, department) VALUES ('{_SOME_ID}', 'eng')",
    ],
)
def test_worker_role_cannot_rewrite_history_or_the_task_graph(
    worker_engine: Engine, statement: str
) -> None:
    with pytest.raises(DBAPIError) as exc_info:
        with worker_engine.begin() as conn:
            conn.execute(text(statement))
    assert exc_info.value.orig.sqlstate == INSUFFICIENT_PRIVILEGE


def test_app_role_can_read_records_and_evidence(app_engine: Engine) -> None:
    with app_engine.connect() as conn:
        conn.execute(text("SELECT id FROM record LIMIT 1"))
        conn.execute(text("SELECT id FROM evidence LIMIT 1"))
