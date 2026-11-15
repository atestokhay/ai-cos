"""Worker composition root. Run with `python -m apps.worker.main`."""

import logging
import os
import signal
import socket
import threading

from apps.worker.config import WorkerSettings
from apps.worker.executor import StubExecutor
from apps.worker.loop import WorkerLoop
from core.foundation.config import DatabaseSettings
from core.foundation.database import create_database_engine
from core.task_queue.application.claim_job import ClaimJob
from core.task_queue.application.complete_job import CompleteJob
from core.task_queue.application.execute_step import ExecuteStep
from core.task_queue.application.recover_expired import RecoverExpired
from core.task_queue.application.renew_lease import RenewLease
from core.task_queue.infrastructure.sql_task_queue import (
    SqlHeartbeat,
    SqlJobClaimer,
    SqlJobCompletion,
    SqlRecovery,
    SqlStepStore,
    SqlWorkerRegistry,
)

_log = logging.getLogger(__name__)


def main() -> None:
    settings = WorkerSettings()
    logging.basicConfig(level=settings.log_level)
    engine = create_database_engine(DatabaseSettings())

    registry = SqlWorkerRegistry(engine)
    worker = registry.register(socket.gethostname(), os.getpid())
    _log.info("worker.started worker_id=%s", worker.id)

    loop = WorkerLoop(
        worker_id=worker.id,
        claim_job=ClaimJob(SqlJobClaimer(engine, settings.worker_lease_seconds)),
        renew_lease=RenewLease(SqlHeartbeat(engine, settings.worker_lease_seconds)),
        execute_step=ExecuteStep(SqlStepStore(engine)),
        complete_job=CompleteJob(SqlJobCompletion(engine)),
        recover_expired=RecoverExpired(SqlRecovery(engine)),
        executor=StubExecutor(),
        heartbeat_seconds=settings.worker_heartbeat_seconds,
        poll_seconds=settings.worker_poll_seconds,
    )

    stop = threading.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stop.set())
    try:
        loop.run_forever(stop)
    finally:
        registry.mark_dead(worker.id)
        engine.dispose()
        _log.info("worker.stopped worker_id=%s", worker.id)


if __name__ == "__main__":
    main()
