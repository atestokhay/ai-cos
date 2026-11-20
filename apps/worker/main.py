"""Worker composition root. Run with `python -m apps.worker.main`."""

import logging
import os
import signal
import socket
import threading

import httpx

from apps.worker.config import WorkerSettings

from apps.worker.executor import AgentExecutor, JobExecutor, StubExecutor
from apps.worker.loop import WorkerLoop
from apps.worker.notifications import TaskNotifier
from apps.worker.stubs import StubReporter
from core.agent_engine.application.run_agent import RunAgent
from core.agent_engine.infrastructure.http_gateway import HttpGatewayClient
from core.agent_engine.infrastructure.sql_agents import SqlAgentStore
from core.contracts.task_queue import JobClaimResult
from core.foundation.config import DatabaseSettings
from core.foundation.database import create_database_engine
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
from core.workflow_engine.application.dispatch import DispatchReadyTasks
from core.memory_engine.application.use_cases import RecordMemory, RetrieveContext
from core.notifications.application.use_cases import Notify
from core.notifications.infrastructure.sql_notifications import SqlNotificationOutbox
from core.memory_engine.infrastructure.sql_memory import SqlMemoryStore
from core.orchestrator.application.analysis import RunAnalysis
from core.orchestrator.application.commands import ProcessCommands
from core.orchestrator.application.plans import ResolvePlans
from core.orchestrator.application.progress import (
    CompleteProjects,
    DispatchReviews,
    PromoteReadyTasks,
    RecordAcceptedWork,
)
from core.orchestrator.infrastructure.http_approvals import HttpApprovalGateway
from core.orchestrator.infrastructure.review_jobs import QueueReviewJobs
from core.orchestrator.infrastructure.sql_orchestrator import SqlOrchestratorStore, SqlPauseReader
from core.workflow_engine.application.records import RecordEvidence, SubmitRecord
from core.workflow_engine.application.sync_jobs import SyncTasksWithJobs
from core.workflow_engine.infrastructure.sql_workflow import (
    SqlEvidenceStore,
    SqlRecordStore,
    SqlTaskStore,
)

_log = logging.getLogger(__name__)


def main() -> None:
    settings = WorkerSettings()
    logging.basicConfig(level=settings.log_level)
    db_settings = DatabaseSettings()
    engine = create_database_engine(db_settings)
    # Used for exactly one thing: enqueuing the jobs of dispatched tasks.
    enqueue_engine = create_database_engine(
        db_settings.model_copy(
            update={
                "db_user": settings.enqueue_db_user,
                "db_password": settings.enqueue_db_password,
            }
        )
    )

    registry = SqlWorkerRegistry(engine)
    worker = registry.register(socket.gethostname(), os.getpid())
    _log.info("worker.started worker_id=%s", worker.id)

    tasks = SqlTaskStore(engine)
    records = SqlRecordStore(engine)
    agents = SqlAgentStore(engine)
    sync = SyncTasksWithJobs(tasks, SqlJobReader(engine), records)
    # Blocked and accepted tasks are pushed to the founder (architecture §8).
    submit_record = SubmitRecord(
        tasks, records, SqlEvidenceStore(engine),
        TaskNotifier(Notify(SqlNotificationOutbox(engine))),
    )

    pauses = SqlPauseReader(engine)
    dispatch = DispatchReadyTasks(
        tasks, EnqueueJob(SqlJobEnqueuer(enqueue_engine)), agents, pauses
    )
    record_evidence = RecordEvidence(tasks, SqlEvidenceStore(engine))
    idle_steps: list = []

    gateway_http: httpx.Client | None = None
    executor: JobExecutor
    if settings.worker_executor == "agent":
        gateway_http = httpx.Client(
            base_url=settings.gateway_url, timeout=settings.gateway_timeout_seconds
        )
        secret = settings.internal_secret.get_secret_value()
        gateway = HttpGatewayClient(gateway_http, secret)
        memory = RetrieveContext(SqlMemoryStore(engine))
        orchestrator = SqlOrchestratorStore(engine)
        run_analysis = RunAnalysis(
            agents=agents, tasks=tasks, records=records, projects=orchestrator,
            gateway=gateway, submit_record=submit_record, record_evidence=record_evidence,
            events=orchestrator, memory=memory,
        )
        executor = AgentExecutor(
            RunAgent(agents, tasks, records, gateway, submit_record,
                     memory=memory, record_evidence=record_evidence),
            worker.id,
            run_analysis,
        )

        def on_job_succeeded(claim: JobClaimResult) -> None:
            # The agent wrote its own record during the run.
            sync.execute_for(claim.task_id)

        # The Orchestrator's steps, in dependency order: commands create work,
        # approved plans become tasks, ready tasks run, finished work is reviewed.
        idle_steps = [
            ProcessCommands(commands=orchestrator, projects=orchestrator, tasks=tasks,
                            submit_record=submit_record, events=orchestrator).execute,
            ResolvePlans(projects=orchestrator,
                         approvals=HttpApprovalGateway(gateway_http, secret),
                         submit_record=submit_record, events=orchestrator).execute,
            PromoteReadyTasks(orchestrator, tasks).execute,
            dispatch.execute,
            DispatchReviews(orchestrator, agents,
                            QueueReviewJobs(EnqueueJob(SqlJobEnqueuer(enqueue_engine)))).execute,
            sync.execute,
            CompleteProjects(orchestrator, orchestrator).execute,
            RecordAcceptedWork(orchestrator, RecordMemory(SqlMemoryStore(engine))).execute,
        ]

    else:
        _log.warning("worker.stub_executor jobs are simulated; no agent runs")
        executor = StubExecutor()
        reporter = StubReporter(submit_record)

        def on_job_succeeded(claim: JobClaimResult) -> None:
            reporter.report(claim.task_id, claim.run_id)
            sync.execute_for(claim.task_id)

        idle_steps = [dispatch.execute, sync.execute]

    loop = WorkerLoop(
        worker_id=worker.id,
        claim_job=ClaimJob(SqlJobClaimer(engine, settings.worker_lease_seconds)),
        renew_lease=RenewLease(SqlHeartbeat(engine, settings.worker_lease_seconds)),
        execute_step=ExecuteStep(SqlStepStore(engine)),
        complete_job=CompleteJob(SqlJobCompletion(engine)),
        recover_expired=RecoverExpired(SqlRecovery(engine)),
        executor=executor,
        heartbeat_seconds=settings.worker_heartbeat_seconds,
        poll_seconds=settings.worker_poll_seconds,
        on_job_succeeded=on_job_succeeded,
        # Run only when there is no job to claim.
        idle_steps=idle_steps,
    )

    stop = threading.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stop.set())
    try:
        loop.run_forever(stop)
    finally:
        registry.mark_dead(worker.id)
        engine.dispose()
        enqueue_engine.dispose()
        if gateway_http is not None:
            gateway_http.close()
        _log.info("worker.stopped worker_id=%s", worker.id)


if __name__ == "__main__":
    main()
