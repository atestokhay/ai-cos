"""Workflow use cases against in-memory ports."""

import uuid

import pytest

from apps.worker.stubs import STUB_AUTHOR_ID, StubReporter, StubReviewer
from core.contracts.records import EvidenceKind, RecordKind, RecordStatus, ReviewDecision
from core.contracts.task_queue import EnqueueResult
from core.task_queue.application.enqueue_job import EnqueueJob
from core.task_queue.domain.states import JobState
from core.workflow_engine.application.dependencies import AddDependency, MarkReady
from core.workflow_engine.application.dispatch import DispatchReadyTasks
from core.workflow_engine.application.records import RecordEvidence, SubmitRecord
from core.workflow_engine.application.sync_jobs import SyncTasksWithJobs
from core.workflow_engine.domain.entities import Task
from core.workflow_engine.domain.exceptions import (
    DependenciesNotAcceptedError,
    DependencyCycleError,
    IndependentReviewError,
    InvalidTransitionError,
    MissingEvidenceError,
    RecordValidationError,
    TaskNotFoundError,
)
from core.workflow_engine.domain.rules import job_idempotency_key
from core.workflow_engine.domain.states import TaskState

S = TaskState


class World:
    """In-memory tasks, dependencies, records, evidence and job queue."""

    def __init__(self) -> None:
        self.tasks: dict[uuid.UUID, Task] = {}
        self.deps: set[tuple[uuid.UUID, uuid.UUID]] = set()
        self.records: list = []
        self.evidence: list = []
        self.jobs: dict[str, JobState] = {}
        self.enqueue_calls: list[str] = []
        self.pins: dict[str, uuid.UUID | None] = {}
        self.active_versions = {self.OWNER: self.ACTIVE_VERSION}

    OWNER = uuid.UUID("00000000-0000-7000-8000-00000000a9e1")
    ACTIVE_VERSION = uuid.UUID("00000000-0000-7000-8000-0000000000a1")

    def new_task(
        self,
        state: TaskState = S.PROPOSED,
        revision_round: int = 0,
        owner: uuid.UUID | None = OWNER,
    ) -> uuid.UUID:
        task_id = uuid.uuid4()
        self.tasks[task_id] = Task(
            id=task_id, department="eng", state=state, acceptance_criteria="",
            revision_round=revision_round, owner_agent_id=owner,
        )
        return task_id

    # AgentVersionResolverPort
    def active_version_for(self, agent_id):
        return self.active_versions.get(agent_id)

    def state(self, task_id: uuid.UUID) -> TaskState:
        return self.tasks[task_id].state

    # TaskStorePort
    def get(self, task_id):
        return self.tasks.get(task_id)

    def list_in_states(self, states):
        return [t for t in self.tasks.values() if t.state in states]

    def transition(self, task_id, expected, new, revision_round=None):
        task = self.tasks[task_id]
        if task.state is not expected:
            return False
        self.tasks[task_id] = Task(
            id=task.id, department=task.department, state=new,
            acceptance_criteria=task.acceptance_criteria,
            revision_round=task.revision_round if revision_round is None else revision_round,
            owner_agent_id=task.owner_agent_id,
        )
        return True

    def unaccepted_dependencies(self, task_id):
        return [d for t, d in self.deps if t == task_id and self.state(d) is not S.ACCEPTED]

    # DependencyStorePort
    def add(self, *args):
        if len(args) == 2:
            self.deps.add(args)
        else:  # EvidenceStorePort.add
            self.evidence.append(args[0])

    def would_create_cycle(self, task_id, depends_on):
        seen, frontier = set(), {depends_on}
        while frontier:
            current = frontier.pop()
            if current == task_id:
                return True
            seen.add(current)
            frontier |= {d for t, d in self.deps if t == current} - seen
        return False

    # RecordStorePort
    def append(self, record):
        self.records.append(record)

    def append_with_transition(self, record, expected, new, revision_round=None):
        if not self.transition(record.task_id, expected, new, revision_round):
            return False
        self.records.append(record)
        return True

    def authors(self, task_id):
        return frozenset(
            r.sender for r in self.records
            if r.task_id == task_id and r.kind is RecordKind.REPORT
            and r.status is not RecordStatus.REJECTED
        )

    # EvidenceStorePort
    def exists_for(self, task_id):
        return any(e.task_id == task_id for e in self.evidence)

    # JobStatusPort
    def state_by_idempotency_key(self, key):
        return self.jobs.get(key)

    # JobEnqueuePort
    def enqueue(self, request, max_attempts):
        self.enqueue_calls.append(request.idempotency_key)
        self.pins.setdefault(request.idempotency_key, request.pinned_agent_version)
        created = request.idempotency_key not in self.jobs
        self.jobs.setdefault(request.idempotency_key, JobState.QUEUED)
        return EnqueueResult(job_id=uuid.uuid4(), created=created)


@pytest.fixture
def world() -> World:
    return World()


def _submit(world: World) -> SubmitRecord:
    return SubmitRecord(world, world, world)


def _in_review(world: World, revision_round: int = 0, with_evidence: bool = True) -> uuid.UUID:
    task_id = world.new_task(S.IN_REVIEW, revision_round)
    StubReporter(_submit(world)).report(task_id)
    if with_evidence:
        RecordEvidence(world, world).execute(
            task_id, EvidenceKind.TEST, "pytest", "run/1", "abc", exit_code=0
        )
    return task_id


class TestDependencies:
    def test_task_without_dependencies_becomes_ready(self, world):
        task_id = world.new_task()
        MarkReady(world).execute(task_id)
        assert world.state(task_id) is S.READY

    @pytest.mark.parametrize(
        "dependency_state", [s for s in S if s is not S.ACCEPTED]
    )
    def test_ready_is_refused_until_the_dependency_is_accepted(self, world, dependency_state):
        dependency, task_id = world.new_task(dependency_state), world.new_task()
        AddDependency(world).execute(task_id, dependency)

        with pytest.raises(DependenciesNotAcceptedError) as exc_info:
            MarkReady(world).execute(task_id)

        assert exc_info.value.pending == [dependency]
        assert world.state(task_id) is S.PROPOSED

    def test_ready_once_every_dependency_is_accepted(self, world):
        first, second, task_id = world.new_task(S.ACCEPTED), world.new_task(), world.new_task()
        AddDependency(world).execute(task_id, first)
        AddDependency(world).execute(task_id, second)
        with pytest.raises(DependenciesNotAcceptedError):
            MarkReady(world).execute(task_id)
        world.transition(second, S.PROPOSED, S.ACCEPTED)
        MarkReady(world).execute(task_id)
        assert world.state(task_id) is S.READY

    def test_only_a_proposed_task_can_be_marked_ready(self, world):
        task_id = world.new_task(S.RUNNING)
        with pytest.raises(InvalidTransitionError):
            MarkReady(world).execute(task_id)

    def test_unknown_task(self, world):
        with pytest.raises(TaskNotFoundError):
            MarkReady(world).execute(uuid.uuid4())

    def test_self_dependency_is_rejected(self, world):
        task_id = world.new_task()
        with pytest.raises(DependencyCycleError):
            AddDependency(world).execute(task_id, task_id)

    def test_cycle_is_rejected(self, world):
        a, b, c = world.new_task(), world.new_task(), world.new_task()
        AddDependency(world).execute(b, a)
        AddDependency(world).execute(c, b)
        with pytest.raises(DependencyCycleError):
            AddDependency(world).execute(a, c)
        assert (a, c) not in world.deps


class TestDispatch:
    def _dispatch(self, world):
        return DispatchReadyTasks(world, EnqueueJob(world), world)

    def test_ready_task_gets_a_job_and_runs(self, world):
        task_id = world.new_task(S.READY)
        assert self._dispatch(world).execute() == 1
        assert world.state(task_id) is S.RUNNING
        assert world.jobs == {job_idempotency_key(task_id, 0): JobState.QUEUED}

    def test_job_is_pinned_to_the_owners_active_version(self, world):
        task_id = world.new_task(S.READY)
        self._dispatch(world).execute()
        assert world.pins[job_idempotency_key(task_id, 0)] == World.ACTIVE_VERSION

    def test_pin_is_fixed_at_first_dispatch(self, world):
        task_id = world.new_task(S.READY)
        key = job_idempotency_key(task_id, 0)
        world.jobs[key] = JobState.QUEUED  # enqueued earlier, with the old version
        world.pins[key] = World.ACTIVE_VERSION
        world.active_versions[World.OWNER] = uuid.uuid4()  # a newer version is active now
        self._dispatch(world).execute()
        assert world.pins[key] == World.ACTIVE_VERSION

    def test_task_without_an_owner_is_not_dispatched(self, world, caplog):
        task_id = world.new_task(S.READY, owner=None)
        with caplog.at_level("WARNING"):
            assert self._dispatch(world).execute() == 0
        assert world.state(task_id) is S.READY
        assert world.jobs == {}
        assert "reason=no_owner" in caplog.text

    def test_task_whose_owner_has_no_active_version_is_not_dispatched(self, world, caplog):
        task_id = world.new_task(S.READY, owner=uuid.uuid4())
        with caplog.at_level("WARNING"):
            assert self._dispatch(world).execute() == 0
        assert world.state(task_id) is S.READY
        assert world.jobs == {}
        assert "reason=no_active_agent_version" in caplog.text

    def test_other_states_are_not_dispatched(self, world):
        for state in (S.PROPOSED, S.RUNNING, S.IN_REVIEW, S.BLOCKED, S.ACCEPTED):
            world.new_task(state)
        assert self._dispatch(world).execute() == 0
        assert world.jobs == {}

    def test_repeat_dispatch_creates_no_second_job(self, world):
        world.new_task(S.READY)
        dispatch = self._dispatch(world)
        dispatch.execute()
        assert dispatch.execute() == 0
        assert len(world.jobs) == 1

    def test_crash_between_enqueue_and_update_is_healed_by_running_again(self, world):
        task_id = world.new_task(S.READY)
        world.jobs[job_idempotency_key(task_id, 0)] = JobState.QUEUED  # enqueued, then crash

        assert self._dispatch(world).execute() == 1

        assert world.state(task_id) is S.RUNNING
        assert len(world.jobs) == 1

    def test_revision_goes_back_through_ready_with_a_new_job(self, world):
        task_id = world.new_task(S.REVISION, revision_round=1)
        world.jobs[job_idempotency_key(task_id, 0)] = JobState.SUCCEEDED
        self._dispatch(world).execute()
        assert world.state(task_id) is S.RUNNING
        assert world.jobs[job_idempotency_key(task_id, 1)] is JobState.QUEUED


class TestSync:
    def _sync(self, world):
        return SyncTasksWithJobs(world, world, world)

    def test_succeeded_job_moves_the_task_to_review_with_a_review_request(self, world):
        task_id = world.new_task(S.RUNNING)
        world.jobs[job_idempotency_key(task_id, 0)] = JobState.SUCCEEDED

        assert self._sync(world).execute() == 1

        assert world.state(task_id) is S.IN_REVIEW
        [request] = world.records
        assert (request.kind, request.sender, request.status) == (
            RecordKind.REVIEW_REQUEST, "workflow_engine", RecordStatus.APPLIED,
        )

    @pytest.mark.parametrize("job_state", [JobState.FAILED, JobState.DEAD])
    def test_failed_or_dead_job_fails_the_task(self, world, job_state):
        task_id = world.new_task(S.RUNNING)
        world.jobs[job_idempotency_key(task_id, 0)] = job_state
        self._sync(world).execute()
        assert world.state(task_id) is S.FAILED
        assert world.records == []

    @pytest.mark.parametrize("job_state", [JobState.QUEUED, JobState.LEASED, JobState.RUNNING])
    def test_job_in_progress_changes_nothing(self, world, job_state):
        task_id = world.new_task(S.RUNNING)
        world.jobs[job_idempotency_key(task_id, 0)] = job_state
        assert self._sync(world).execute() == 0
        assert world.state(task_id) is S.RUNNING

    def test_sync_is_idempotent(self, world):
        task_id = world.new_task(S.RUNNING)
        world.jobs[job_idempotency_key(task_id, 0)] = JobState.SUCCEEDED
        sync = self._sync(world)
        sync.execute()
        assert sync.execute() == 0
        assert sync.execute_for(task_id) is False
        assert len(world.records) == 1

    def test_ready_task_whose_job_already_finished_is_caught(self, world):
        """The dispatch crash window: the job ran while the task still said ready."""
        task_id = world.new_task(S.READY)
        world.jobs[job_idempotency_key(task_id, 0)] = JobState.SUCCEEDED
        assert self._sync(world).execute_for(task_id) is True
        assert world.state(task_id) is S.IN_REVIEW

    def test_only_the_current_rounds_job_counts(self, world):
        task_id = world.new_task(S.RUNNING, revision_round=1)
        world.jobs[job_idempotency_key(task_id, 0)] = JobState.SUCCEEDED  # previous round
        assert self._sync(world).execute() == 0
        assert world.state(task_id) is S.RUNNING


class TestRecords:
    def test_report_is_stored_and_does_not_change_state(self, world):
        task_id = world.new_task(S.RUNNING)
        record = StubReporter(_submit(world)).report(task_id)
        assert (record.status, record.sender) == (RecordStatus.RECORDED, STUB_AUTHOR_ID)
        assert world.state(task_id) is S.RUNNING

    def test_blocked_record_blocks_a_running_task(self, world):
        task_id = world.new_task(S.RUNNING)
        record = _submit(world).execute(
            task_id, RecordKind.BLOCKED, {"reason": "missing access"}, sender="agent-1"
        )
        assert record.status is RecordStatus.APPLIED
        assert world.state(task_id) is S.BLOCKED

    def test_blocked_record_on_a_task_that_is_not_running_is_rejected_but_kept(self, world):
        task_id = world.new_task(S.IN_REVIEW)
        with pytest.raises(InvalidTransitionError):
            _submit(world).execute(task_id, RecordKind.BLOCKED, {"reason": "x"}, sender="a")
        assert world.state(task_id) is S.IN_REVIEW
        assert [r.status for r in world.records] == [RecordStatus.REJECTED]

    def test_invalid_payload_is_not_stored(self, world):
        task_id = world.new_task(S.RUNNING)
        with pytest.raises(RecordValidationError):
            _submit(world).execute(task_id, RecordKind.REPORT, {"summary": ""}, sender="a")
        assert world.records == []

    def test_payload_cannot_set_the_task_state(self, world):
        task_id = world.new_task(S.RUNNING)
        with pytest.raises(RecordValidationError):
            _submit(world).execute(
                task_id, RecordKind.REPORT, {"summary": "done", "state": "accepted"}, sender="a"
            )
        assert world.state(task_id) is S.RUNNING

    def test_report_alone_never_accepts_a_task(self, world):
        """An agent's own claim of success is not completion."""
        task_id = world.new_task(S.IN_REVIEW)
        StubReporter(_submit(world)).report(task_id)
        assert world.state(task_id) is S.IN_REVIEW

    def test_record_for_unknown_task(self, world):
        with pytest.raises(TaskNotFoundError):
            _submit(world).execute(uuid.uuid4(), RecordKind.REPORT, {"summary": "x"}, sender="a")


class TestReview:
    def test_independent_approval_with_evidence_accepts(self, world):
        task_id = _in_review(world)
        record = StubReviewer(_submit(world), "reviewer-1").review(
            task_id, ReviewDecision.APPROVED
        )
        assert record.status is RecordStatus.APPLIED
        assert world.state(task_id) is S.ACCEPTED

    def test_author_cannot_approve_own_work(self, world):
        task_id = _in_review(world)
        with pytest.raises(IndependentReviewError):
            StubReviewer(_submit(world), STUB_AUTHOR_ID).review(task_id, ReviewDecision.APPROVED)
        assert world.state(task_id) is S.IN_REVIEW
        assert world.records[-1].status is RecordStatus.REJECTED

    def test_review_without_a_report_is_rejected(self, world):
        task_id = world.new_task(S.IN_REVIEW)
        with pytest.raises(IndependentReviewError):
            StubReviewer(_submit(world), "reviewer-1").review(task_id, ReviewDecision.APPROVED)

    def test_approval_without_evidence_is_rejected(self, world):
        task_id = _in_review(world, with_evidence=False)
        with pytest.raises(MissingEvidenceError):
            StubReviewer(_submit(world), "reviewer-1").review(task_id, ReviewDecision.APPROVED)
        assert world.state(task_id) is S.IN_REVIEW

    def test_changes_requested_starts_a_revision_round(self, world):
        task_id = _in_review(world)
        StubReviewer(_submit(world), "reviewer-1").review(
            task_id, ReviewDecision.CHANGES_REQUESTED
        )
        assert (world.state(task_id), world.tasks[task_id].revision_round) == (S.REVISION, 1)

    def test_third_change_request_blocks_the_task(self, world, caplog):
        task_id = _in_review(world, revision_round=2)
        with caplog.at_level("ERROR"):
            StubReviewer(_submit(world), "reviewer-1").review(
                task_id, ReviewDecision.CHANGES_REQUESTED
            )
        assert (world.state(task_id), world.tasks[task_id].revision_round) == (S.BLOCKED, 2)
        assert "workflow.revision_limit_reached" in caplog.text

    def test_review_of_a_task_not_in_review_is_rejected(self, world):
        task_id = world.new_task(S.RUNNING)
        StubReporter(_submit(world)).report(task_id)
        with pytest.raises(InvalidTransitionError):
            StubReviewer(_submit(world), "reviewer-1").review(task_id, ReviewDecision.APPROVED)
        assert world.state(task_id) is S.RUNNING


class TestEvidence:
    def test_evidence_for_unknown_task(self, world):
        with pytest.raises(TaskNotFoundError):
            RecordEvidence(world, world).execute(
                uuid.uuid4(), EvidenceKind.TEST, "pytest", "ref", "hash"
            )
