"""Integration tests for the worker role permission model and emergency_lock protocol.

Tests run inside the Docker container with real PostgreSQL connections.
Two roles are exercised: governance (activation) and worker (claim-side checks).

All engines use NullPool so every connection is opened fresh and closed
immediately on return — no pooled state can leak across tests.
"""

import os
from collections.abc import Iterator

import pytest
from pydantic import SecretStr
from sqlalchemy import Connection, URL, create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import NullPool

from core.foundation.config import DatabaseSettings

INSUFFICIENT_PRIVILEGE = "42501"


def _make_engine(user: str, password: str):
    """Create a NullPool engine for a specific role.

    NullPool is intentional: each connection is opened fresh and closed
    immediately on return, eliminating cross-test pool state.
    """
    settings = DatabaseSettings(
        db_host=os.environ["DB_HOST"],
        db_port=int(os.environ.get("DB_PORT", "5432")),
        db_name=os.environ["DB_NAME"],
        db_user=user,
        db_password=SecretStr(password),
    )
    url = URL.create(
        "postgresql+psycopg",
        username=settings.db_user,
        password=settings.db_password.get_secret_value(),
        host=settings.db_host,
        port=settings.db_port,
        database=settings.db_name,
    )
    return create_engine(
        url,
        poolclass=NullPool,
        connect_args={"connect_timeout": settings.db_connect_timeout_seconds},
    )


def _worker_engine():
    return _make_engine("worker", os.environ["WORKER_DB_PASSWORD"])


def _governance_engine():
    return _make_engine("governance", os.environ["GOVERNANCE_DB_PASSWORD"])


@pytest.fixture(scope="session", autouse=True)
def reset_emergency_lock_state() -> Iterator[None]:
    """Ensure emergency_lock.is_active = false before and after the test session.

    Handles stale state left by a crashed previous test run. Uses NullPool so
    the connection is closed immediately after each block — no idle connection
    remains alive during the session.
    """
    engine = _governance_engine()
    with engine.begin() as conn:
        conn.execute(text("UPDATE emergency_lock SET is_active = false WHERE id = 1"))
    engine.dispose()
    yield
    engine2 = _governance_engine()
    with engine2.begin() as conn:
        conn.execute(text("UPDATE emergency_lock SET is_active = false WHERE id = 1"))
    engine2.dispose()


@pytest.fixture
def worker_conn() -> Iterator[Connection]:
    engine = _worker_engine()
    with engine.connect() as conn:
        yield conn
        conn.rollback()
    engine.dispose()


@pytest.fixture
def governance_conn() -> Iterator[Connection]:
    engine = _governance_engine()
    with engine.connect() as conn:
        yield conn
        conn.rollback()
    engine.dispose()


# ---------------------------------------------------------------------------
# Worker role isolation: prohibited tables
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT * FROM emergency_lock",
        "UPDATE emergency_lock SET is_active = false WHERE id = 1",
        "SELECT * FROM emergency_state",
        "SELECT * FROM verdict",
        "SELECT * FROM approval",
        "SELECT * FROM policy_version",
        "SELECT * FROM audit_log",
        "SELECT * FROM budget",
        "SELECT * FROM model_registry",
        "SELECT * FROM cost_ledger",
    ],
)
def test_worker_cannot_access_governance_and_shared_tables(
    worker_conn: Connection, statement: str
) -> None:
    with pytest.raises(DBAPIError) as exc_info:
        worker_conn.execute(text(statement))
    assert exc_info.value.orig.sqlstate == INSUFFICIENT_PRIVILEGE


# ---------------------------------------------------------------------------
# Worker can call fn_worker_check_emergency() — returns is_active
# ---------------------------------------------------------------------------


def test_worker_can_call_emergency_check_function(worker_conn: Connection) -> None:
    result = worker_conn.execute(
        text("SELECT fn_worker_check_emergency() AS is_active")
    ).scalar_one()
    assert result is False  # sentinel row initialised to false


def test_emergency_check_function_not_callable_by_public(
    governance_conn: Connection,
) -> None:
    # governance role does not have EXECUTE on the function — only worker does.
    with pytest.raises(DBAPIError) as exc_info:
        governance_conn.execute(text("SELECT fn_worker_check_emergency()"))
    assert exc_info.value.orig.sqlstate == INSUFFICIENT_PRIVILEGE


# ---------------------------------------------------------------------------
# Emergency lock state reflects governance activation
# ---------------------------------------------------------------------------


def test_emergency_active_flag_seen_by_worker_after_governance_activates(
    worker_conn: Connection,
    governance_conn: Connection,
) -> None:
    # governance activates: FOR UPDATE + UPDATE is_active = true, then commits
    with governance_conn.begin():
        governance_conn.execute(
            text("SELECT id FROM emergency_lock WHERE id = 1 FOR UPDATE")
        )
        governance_conn.execute(
            text("UPDATE emergency_lock SET is_active = true WHERE id = 1")
        )

    # worker reads through the function — this acquires FOR SHARE inside the
    # worker_conn transaction
    is_active = worker_conn.execute(
        text("SELECT fn_worker_check_emergency()")
    ).scalar_one()

    # Release FOR SHARE immediately so the finally block can acquire FOR UPDATE
    # without deadlocking. FOR UPDATE and FOR SHARE are incompatible; if we held
    # FOR SHARE into the finally block it would wait for fixture cleanup, which
    # waits for finally to complete — a circular wait.
    worker_conn.rollback()

    try:
        assert is_active is True
    finally:
        # restore sentinel to false regardless of assertion outcome
        with governance_conn.begin():
            governance_conn.execute(
                text("SELECT id FROM emergency_lock WHERE id = 1 FOR UPDATE")
            )
            governance_conn.execute(
                text("UPDATE emergency_lock SET is_active = false WHERE id = 1")
            )


# ---------------------------------------------------------------------------
# Worker can read and write task-queue tables per permission matrix
# ---------------------------------------------------------------------------


def test_worker_can_select_task(worker_conn: Connection) -> None:
    worker_conn.execute(text("SELECT id FROM task LIMIT 1"))


def test_worker_cannot_insert_task(worker_conn: Connection) -> None:
    with pytest.raises(DBAPIError) as exc_info:
        worker_conn.execute(
            text(
                "INSERT INTO task (id, department, state, acceptance_criteria, created_at) "
                "VALUES ('00000000-0000-7000-8000-000000000001', 'eng', 'proposed', '', now())"
            )
        )
    assert exc_info.value.orig.sqlstate == INSUFFICIENT_PRIVILEGE


def test_worker_can_select_job(worker_conn: Connection) -> None:
    worker_conn.execute(text("SELECT id FROM job LIMIT 1"))


def test_worker_cannot_insert_job(worker_conn: Connection) -> None:
    with pytest.raises(DBAPIError) as exc_info:
        worker_conn.execute(
            text(
                "INSERT INTO job (id, task_id, type, state, attempt_count, max_attempts, "
                "idempotency_key, run_after, off_peak_preference, fencing_generation, created_at) "
                "VALUES ('00000000-0000-7000-8000-000000000002','00000000-0000-7000-8000-000000000001','run_agent','queued',0,3,'ik-probe',now(),false,0,now())"
            )
        )
    assert exc_info.value.orig.sqlstate == INSUFFICIENT_PRIVILEGE


def test_worker_can_select_worker_table(worker_conn: Connection) -> None:
    worker_conn.execute(text("SELECT id FROM worker LIMIT 1"))


def test_worker_can_select_run(worker_conn: Connection) -> None:
    worker_conn.execute(text("SELECT id FROM run LIMIT 1"))


def test_worker_cannot_update_step(worker_conn: Connection) -> None:
    # step is append-only; worker has SELECT and INSERT but not UPDATE or DELETE
    with pytest.raises(DBAPIError) as exc_info:
        worker_conn.execute(
            text("UPDATE step SET kind = 'tool_call' WHERE id = '00000000-0000-7000-8000-000000000001'")
        )
    assert exc_info.value.orig.sqlstate == INSUFFICIENT_PRIVILEGE


def test_worker_cannot_delete_step(worker_conn: Connection) -> None:
    with pytest.raises(DBAPIError) as exc_info:
        worker_conn.execute(text("DELETE FROM step WHERE id = '00000000-0000-7000-8000-000000000001'"))
    assert exc_info.value.orig.sqlstate == INSUFFICIENT_PRIVILEGE


def test_worker_can_select_step(worker_conn: Connection) -> None:
    # needed to return a stored step result instead of executing the step again
    worker_conn.execute(text("SELECT id FROM step LIMIT 1"))


# ---------------------------------------------------------------------------
# app enqueues: INSERT and SELECT on task and job, nothing else on the queue
# ---------------------------------------------------------------------------


@pytest.fixture
def app_conn() -> Iterator[Connection]:
    engine = _make_engine("app", os.environ["APP_DB_PASSWORD"])
    with engine.connect() as conn:
        yield conn
        conn.rollback()
    engine.dispose()


def test_app_can_insert_and_select_task_and_job(app_conn: Connection) -> None:
    # Rolled back by the fixture; nothing is left behind.
    task_id = app_conn.execute(
        text(
            "INSERT INTO task (id, department) VALUES (gen_random_uuid(), 'eng') "
            "RETURNING id"
        )
    ).scalar_one()
    job_id = app_conn.execute(
        text(
            "INSERT INTO job (id, task_id, type, idempotency_key) "
            "VALUES (gen_random_uuid(), :task_id, 'probe', gen_random_uuid()::text) "
            "RETURNING id"
        ),
        {"task_id": task_id},
    ).scalar_one()
    found = app_conn.execute(
        text("SELECT task_id FROM job WHERE id = :id"), {"id": job_id}
    ).scalar_one()
    assert found == task_id


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE job SET state = 'succeeded'",
        "DELETE FROM job",
        "UPDATE task SET state = 'accepted'",
        "DELETE FROM task",
        # run is readable by app since 0032 (gateway resolves run -> task)
        "UPDATE run SET state = 'succeeded'",
        "SELECT * FROM step",
        "SELECT * FROM worker",
        "SELECT fn_worker_check_emergency()",
    ],
)
def test_app_cannot_change_or_read_the_rest_of_the_queue(
    app_conn: Connection, statement: str
) -> None:
    with pytest.raises(DBAPIError) as exc_info:
        app_conn.execute(text(statement))
    assert exc_info.value.orig.sqlstate == INSUFFICIENT_PRIVILEGE


# ---------------------------------------------------------------------------
# Worker role has no elevated attributes
# ---------------------------------------------------------------------------


def test_worker_role_has_no_elevated_attributes(worker_conn: Connection) -> None:
    attributes = worker_conn.execute(
        text(
            "SELECT rolsuper, rolcreaterole, rolcreatedb, rolreplication, rolbypassrls "
            "FROM pg_roles WHERE rolname = 'worker'"
        )
    ).one()
    assert not any(attributes)
