"""Worker composition root. Run with `python -m apps.worker.main`."""

import logging
import os
import signal
import socket
import threading

from apps.worker.config import WorkerSettings
import httpx

from apps.worker.executor import AgentExecutor, JobExecutor, StubExecutor
from apps.worker.loop import WorkerLoop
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
from core.workflow_engine.application.records import SubmitRecord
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
    dispatch = DispatchReadyTasks(tasks, EnqueueJob(SqlJobEnqueuer(enqueue_engine)), agents)
    sync = SyncTasksWithJobs(tasks, SqlJobReader(engine), records)
    submit_record = SubmitRecord(tasks, records, SqlEvidenceStore(engine))

    gateway_http: httpx.Client | None = None
    executor: JobExecutor
    if settings.worker_executor == "agent":
        gateway_http = httpx.Client(
            base_url=settings.gateway_url, timeout=settings.gateway_timeout_seconds
        )
        gateway = HttpGatewayClient(
            gateway_http, settings.internal_secret.get_secret_value()
        )
        executor = AgentExecutor(
            RunAgent(agents, tasks, records, gateway, submit_record), worker.id
        )

        def on_job_succeeded(claim: JobClaimResult) -> None:
            # The agent wrote its own record during the run.
            sync.execute_for(claim.task_id)

    else:
        _log.warning("worker.stub_executor jobs are simulated; no agent runs")
        executor = StubExecutor()
        reporter = StubReporter(submit_record)

        def on_job_succeeded(claim: JobClaimResult) -> None:
            reporter.report(claim.task_id, claim.run_id)
            sync.execute_for(claim.task_id)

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
        # Run only when there is no job to claim. TODO(orchestrator): the
        # Orchestrator may take over dispatch; nothing else triggers it today.
        idle_steps=(dispatch.execute, sync.execute),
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
