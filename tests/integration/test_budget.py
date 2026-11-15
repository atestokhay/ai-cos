"""Integration tests for budget enforcement, the wired governance stack and the
audit chain under concurrent writers, against the real PostgreSQL container.

Run inside the api container:
    sudo docker compose exec -T api pytest -q -p no:cacheprovider tests/integration/test_budget.py

Budget caps come from an in-memory BudgetPort: no runtime role may write the
`budget` table (caps are set by the founder outside the application roles).
Spend aggregation, threshold events and the audit log run on real tables.

cost_ledger and audit_log are append-only, so tests cannot clean up. Day and
month tests therefore run in a randomly chosen historic period that holds no
ledger rows, and use a unique scope id so their audit subjects never collide
with an earlier run.
"""

import os
import random
import threading
import uuid
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import URL, Engine, create_engine, text

from apps.gateway.main import build_governance
from core.contracts.governance import (
    ActionContext,
    BudgetCheckRequest,
    BudgetScope,
    Decision,
    PermissionLevel,
)
from core.contracts.task_queue import EnqueueRequest
from core.foundation.ids import new_uuid7
from core.governance.application.check_budget import CheckBudget
from core.governance.domain.entities import AuditEntry, Budget
from core.governance.domain.policy import evaluate
from core.governance.infrastructure.sql_governance import (
    SqlAuditLog,
    SqlBudgetStore,
    SqlPolicyStore,
    SqlSpendReader,
    _audit_chain_hash,
)
from core.model_router.domain.usage import UsageRecord
from core.model_router.infrastructure.sql_usage import SqlUsageStore
from core.task_queue.application.enqueue_job import EnqueueJob
from core.task_queue.infrastructure.sql_task_queue import (
    SqlJobClaimer,
    SqlJobEnqueuer,
    SqlWorkerRegistry,
)


def _make_engine(username: str, password: str) -> Engine:
    url = URL.create(
        "postgresql+psycopg",
        username=username,
        password=password,
        host=os.environ.get("DB_HOST", "db"),
        port=int(os.environ.get("DB_PORT", "5432")),
        database=os.environ.get("DB_NAME", "aicos"),
    )
    return create_engine(url, pool_size=10, pool_timeout=10, pool_pre_ping=True)


@pytest.fixture(scope="module")
def app_engine() -> Iterator[Engine]:
    engine = _make_engine("app", os.environ["APP_DB_PASSWORD"])
    yield engine
    engine.dispose()


@pytest.fixture(scope="module")
def governance_engine() -> Iterator[Engine]:
    engine = _make_engine("governance", os.environ["GOVERNANCE_DB_PASSWORD"])
    yield engine
    engine.dispose()


@pytest.fixture(scope="module")
def worker_engine() -> Iterator[Engine]:
    engine = _make_engine("worker", os.environ["WORKER_DB_PASSWORD"])
    yield engine
    engine.dispose()


# --- helpers ----------------------------------------------------------------


class FixedBudgets:
    def __init__(self, caps: dict[tuple[BudgetScope, str], str]) -> None:
        self._caps = caps

    def get(self, scope: BudgetScope, scope_id: str) -> Budget | None:
        cap = self._caps.get((scope, scope_id))
        if cap is None:
            return None
        return Budget(
            id=new_uuid7(), scope=scope, scope_id=scope_id, cap=Decimal(cap), set_by="test"
        )


class RecordingAlerts:
    def __init__(self) -> None:
        self.sent: list[tuple[BudgetScope, str, int]] = []

    def notify_founder(self, scope, scope_id, threshold, subject) -> None:
        self.sent.append((scope, scope_id, threshold))


def _insert_ledger(app_engine: Engine, cost: str, recorded_at: datetime) -> None:
    """Insert a charge at a chosen time (SqlUsageStore always uses the current time)."""
    with app_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO cost_ledger (id, provider, model_id, provider_model_id, "
                "cost_usd, price_table_version, recorded_at) "
                "VALUES (:id, 'test', 'budget-test', 'budget-test', :cost, 'test', :at)"
            ),
            {"id": str(new_uuid7()), "cost": cost, "at": recorded_at},
        )


def _empty_period(app_engine: Engine) -> datetime:
    """A historic instant whose UTC day and month hold no ledger rows."""
    reader = SqlSpendReader(app_engine)
    for _ in range(50):
        candidate = datetime(
            random.randint(1000, 1999), random.randint(1, 12), random.randint(1, 28),
            12, tzinfo=timezone.utc,
        )
        if (
            reader.spent(BudgetScope.DAY, "x", candidate) == 0
            and reader.spent(BudgetScope.MONTH, "x", candidate) == 0
        ):
            return candidate
    raise AssertionError("could not find an empty historic period")


def _audit_events(governance_engine: Engine, subject: str) -> list[str]:
    with governance_engine.connect() as conn:
        return list(
            conn.execute(
                text(
                    "SELECT event FROM audit_log WHERE subject = :subject "
                    "ORDER BY recorded_at, id"
                ),
                {"subject": subject},
            ).scalars()
        )


def _check_budget(
    app_engine: Engine,
    governance_engine: Engine,
    caps: dict[tuple[BudgetScope, str], str],
    now: datetime,
) -> tuple[CheckBudget, RecordingAlerts]:
    alerts = RecordingAlerts()
    use_case = CheckBudget(
        budgets=FixedBudgets(caps),
        spend=SqlSpendReader(app_engine),
        audit=SqlAuditLog(governance_engine),
        alerts=alerts,
        clock=lambda: now,
    )
    return use_case, alerts


def _reserve(cost: str, scope: BudgetScope, scope_id: str) -> BudgetCheckRequest:
    return BudgetCheckRequest(worst_case_cost=Decimal(cost), scope_ids={scope: scope_id})


def _real_run(app_engine: Engine, worker_engine: Engine) -> uuid.UUID:
    """Create a real run row through the Group 1 queue: enqueue, then claim."""
    with worker_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE job SET state = 'cancelled', lease_expiry = NULL "
                "WHERE state IN ('queued', 'leased', 'running')"
            )
        )
    task_id = uuid.uuid4()
    with app_engine.begin() as conn:
        conn.execute(
            text("INSERT INTO task (id, department) VALUES (:id, 'engineering')"),
            {"id": str(task_id)},
        )
    EnqueueJob(SqlJobEnqueuer(app_engine)).execute(
        EnqueueRequest(task_id=task_id, type="stub", idempotency_key=f"budget-{uuid.uuid4()}")
    )
    worker = SqlWorkerRegistry(worker_engine).register("budget-test", os.getpid())
    claim = SqlJobClaimer(worker_engine).claim(worker.id)
    assert claim is not None
    return claim.run_id


def _usage(cost: str, run_id: uuid.UUID | None, model_id: str = "budget-test") -> UsageRecord:
    return UsageRecord(
        model_id=model_id,
        provider="test",
        provider_model_id=model_id,
        price_table_version="test",
        usage=None,
        cost_usd=Decimal(cost),
        error_code=None,
        run_id=run_id,
    )


# --- day and month ----------------------------------------------------------


@pytest.mark.parametrize("scope", [BudgetScope.DAY, BudgetScope.MONTH])
def test_thresholds_on_real_ledger_data(
    app_engine: Engine, governance_engine: Engine, scope: BudgetScope
) -> None:
    now = _empty_period(app_engine)
    scope_id = f"test-{uuid.uuid4()}"
    period = now.strftime("%Y-%m-%d" if scope is BudgetScope.DAY else "%Y-%m")
    subject = f"budget:{scope.value}:{scope_id}:{period}"
    check, alerts = _check_budget(app_engine, governance_engine, {(scope, scope_id): "100"}, now)

    # 10% used: nothing is recorded
    assert check.execute(_reserve("10", scope, scope_id)).allowed is True
    assert _audit_events(governance_engine, subject) == []

    # 45 spent + 5 reserved = 50%
    _insert_ledger(app_engine, "45", now)
    assert check.execute(_reserve("5", scope, scope_id)).allowed is True
    assert _audit_events(governance_engine, subject) == ["budget.threshold_50"]
    assert alerts.sent == []

    # 75 spent + 5 reserved = 80%
    _insert_ledger(app_engine, "30", now)
    assert check.execute(_reserve("5", scope, scope_id)).allowed is True
    assert _audit_events(governance_engine, subject) == [
        "budget.threshold_50",
        "budget.threshold_80",
    ]
    assert alerts.sent == [(scope, scope_id, 80)]

    # the same thresholds are not recorded twice in one period
    assert check.execute(_reserve("5", scope, scope_id)).allowed is True
    assert len(_audit_events(governance_engine, subject)) == 2
    assert len(alerts.sent) == 1

    # 75 spent + 25 reserved = exactly 100%: still allowed
    assert check.execute(_reserve("25", scope, scope_id)).allowed is True

    # 75 spent + 25.01 reserved > 100%: blocked
    verdict = check.execute(_reserve("25.01", scope, scope_id))
    assert verdict.allowed is False
    assert (verdict.scope, verdict.scope_id) == (scope, scope_id)
    assert _audit_events(governance_engine, subject)[-1] == "budget.exceeded"


def test_day_window_excludes_the_neighbouring_days(app_engine: Engine) -> None:
    now = _empty_period(app_engine)
    reader = SqlSpendReader(app_engine)
    start = now.replace(hour=0)
    _insert_ledger(app_engine, "1", start - timedelta(microseconds=1))  # previous day
    _insert_ledger(app_engine, "2", start)  # first instant of the day
    _insert_ledger(app_engine, "4", start + timedelta(days=1) - timedelta(microseconds=1))
    _insert_ledger(app_engine, "8", start + timedelta(days=1))  # next day

    assert reader.spent(BudgetScope.DAY, "x", now) == Decimal("6")


def test_failed_attempts_without_a_cost_do_not_break_the_sum(app_engine: Engine) -> None:
    now = _empty_period(app_engine)
    with app_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO cost_ledger (id, provider, model_id, provider_model_id, "
                "cost_usd, error_code, price_table_version, recorded_at) "
                "VALUES (:id, 'test', 'm', 'm', NULL, 'ProviderServerError', 'test', :at)"
            ),
            {"id": str(new_uuid7()), "at": now},
        )
    assert SqlSpendReader(app_engine).spent(BudgetScope.DAY, "x", now) == Decimal("0")


def test_current_day_spend_grows_by_what_the_usage_store_records(app_engine: Engine) -> None:
    reader = SqlSpendReader(app_engine)
    now = datetime.now(timezone.utc)
    if (now + timedelta(seconds=30)).date() != now.date():
        pytest.skip("too close to the UTC day boundary")
    before_day = reader.spent(BudgetScope.DAY, "global", now)
    before_month = reader.spent(BudgetScope.MONTH, "global", now)

    SqlUsageStore(app_engine).record(_usage("0.125", run_id=None))

    assert reader.spent(BudgetScope.DAY, "global", now) - before_day == Decimal("0.125")
    assert reader.spent(BudgetScope.MONTH, "global", now) - before_month == Decimal("0.125")


# --- run --------------------------------------------------------------------


def test_run_budget_on_a_real_run(
    app_engine: Engine, governance_engine: Engine, worker_engine: Engine
) -> None:
    run_id = _real_run(app_engine, worker_engine)
    other_run = _real_run(app_engine, worker_engine)
    store = SqlUsageStore(app_engine)
    store.record(_usage("3", run_id))
    store.record(_usage("4", run_id))
    store.record(_usage("100", other_run))  # another run's cost is not counted

    reader = SqlSpendReader(app_engine)
    now = datetime.now(timezone.utc)
    assert reader.spent(BudgetScope.RUN, str(run_id), now) == Decimal("7")

    scope_id = str(run_id)
    subject = f"budget:run:{scope_id}"
    check, alerts = _check_budget(
        app_engine, governance_engine, {(BudgetScope.RUN, scope_id): "10"}, now
    )

    # 7 spent + 2 reserved = 90%
    assert check.execute(_reserve("2", BudgetScope.RUN, scope_id)).allowed is True
    assert _audit_events(governance_engine, subject) == [
        "budget.threshold_50",
        "budget.threshold_80",
    ]
    assert alerts.sent == [(BudgetScope.RUN, scope_id, 80)]

    # 7 spent + 4 reserved > 10
    verdict = check.execute(_reserve("4", BudgetScope.RUN, scope_id))
    assert (verdict.allowed, verdict.scope) == (False, BudgetScope.RUN)
    assert _audit_events(governance_engine, subject)[-1] == "budget.exceeded"


def test_charge_for_an_unknown_run_is_kept_without_a_run(app_engine: Engine) -> None:
    marker = f"unknown-run-{uuid.uuid4()}"
    missing_run = uuid.uuid4()

    SqlUsageStore(app_engine).record(_usage("0.5", missing_run, model_id=marker))

    with app_engine.connect() as conn:
        rows = conn.execute(
            text("SELECT run_id, cost_usd FROM cost_ledger WHERE model_id = :m"),
            {"m": marker},
        ).all()
    assert len(rows) == 1
    assert rows[0].run_id is None
    assert Decimal(str(rows[0].cost_usd)) == Decimal("0.5")


# --- scopes that cannot be attributed yet -----------------------------------


@pytest.mark.parametrize(
    "scope", [BudgetScope.TASK, BudgetScope.PROJECT, BudgetScope.DEPARTMENT]
)
def test_task_project_department_spend_is_not_attributable(
    app_engine: Engine,
    governance_engine: Engine,
    scope: BudgetScope,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """cost_ledger carries only run_id, so these scopes have no spend figure.
    A cap on them is not enforced; that is recorded in the audit log and logged."""
    now = datetime.now(timezone.utc)
    scope_id = f"test-{uuid.uuid4()}"
    assert SqlSpendReader(app_engine).spent(scope, scope_id, now) is None

    check, alerts = _check_budget(app_engine, governance_engine, {(scope, scope_id): "0"}, now)
    with caplog.at_level("WARNING"):
        verdict = check.execute(_reserve("5", scope, scope_id))

        check.execute(_reserve("5", scope, scope_id))

    assert verdict.allowed is True
    assert alerts.sent == []
    # durable trace that this cap is not enforced, written once
    assert _audit_events(governance_engine, f"budget:{scope.value}:{scope_id}") == [
        "budget.scope_not_enforced"
    ]
    assert f"budget.scope_skipped scope={scope.value}" in caplog.text


# --- budget store, policy, wired service ------------------------------------


def test_budget_store_returns_none_when_no_cap_is_set(governance_engine: Engine) -> None:
    store = SqlBudgetStore(governance_engine)
    assert store.get(BudgetScope.RUN, str(uuid.uuid4())) is None


def _seed_policy_version(governance_engine: Engine) -> None:
    with governance_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO policy_version (id, git_commit, activation_time) "
                "VALUES (:id, 'test', :at)"
            ),
            {"id": str(new_uuid7()), "at": datetime.now(timezone.utc)},
        )


def _ctx(tool: str) -> ActionContext:
    return ActionContext(
        tool=tool, arguments={}, actor_id="test", permission_level=PermissionLevel.L0
    )


def test_baseline_policy_allows_only_model_call(governance_engine: Engine) -> None:
    _seed_policy_version(governance_engine)
    policy = SqlPolicyStore(governance_engine).load_policy()

    allowed = evaluate(_ctx("model_call"), policy)
    assert (allowed.decision, allowed.permission_level) == (Decision.ALLOW, PermissionLevel.L0)

    denied = evaluate(_ctx("deploy_production"), policy)
    assert (denied.decision, denied.permission_level) == (Decision.DENY, PermissionLevel.L4)


def test_wired_governance_admits_a_model_call_and_records_the_verdict(
    app_engine: Engine, governance_engine: Engine
) -> None:
    _seed_policy_version(governance_engine)
    governance = build_governance(app_engine, governance_engine)
    with governance_engine.connect() as conn:
        before = conn.execute(text("SELECT count(*) FROM verdict")).scalar_one()

    verdict = governance.admit(_ctx("model_call"))
    denied = governance.admit(_ctx("deploy_production"))

    assert (verdict.decision, verdict.approval_required) == (Decision.ALLOW, False)
    assert denied.decision == Decision.DENY
    with governance_engine.connect() as conn:
        after = conn.execute(text("SELECT count(*) FROM verdict")).scalar_one()
    assert after - before == 2

    # No cap rows exist for a fresh run, so the real budget path allows the call.
    budget = governance.check_budget(
        _reserve("1", BudgetScope.RUN, str(uuid.uuid4()))
    )
    assert budget.allowed is True


# --- audit chain under concurrent writers -----------------------------------


def _chain(governance_engine: Engine) -> list[AuditEntry]:
    with governance_engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT id, event, actor, subject, previous_row_hash "
                "FROM audit_log ORDER BY recorded_at, id"
            )
        ).all()
    return [
        AuditEntry(
            id=uuid.UUID(str(r.id)),
            event=r.event,
            actor=r.actor,
            subject=r.subject,
            previous_row_hash=r.previous_row_hash,
        )
        for r in rows
    ]


def test_concurrent_appends_do_not_fork_the_chain(governance_engine: Engine) -> None:
    threads_count, per_thread = 8, 10
    marker = f"concurrency-{uuid.uuid4()}"
    audit = SqlAuditLog(governance_engine)
    audit.append("test.concurrency.start", "test", marker)  # anchor row

    barrier = threading.Barrier(threads_count)
    errors: list[BaseException] = []

    def writer(index: int) -> None:
        try:
            barrier.wait(timeout=10)
            for n in range(per_thread):
                audit.append("test.concurrency", f"writer-{index}", f"{marker}:{index}:{n}")
        except BaseException as exc:  # surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(threads_count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert errors == []

    chain = _chain(governance_engine)
    start = next(i for i, e in enumerate(chain) if e.subject == marker)
    tail = chain[start:]

    ours = [e for e in tail if e.subject.startswith(marker)]
    assert len(ours) == 1 + threads_count * per_thread

    # Every row points at exactly the row before it ...
    for previous, current in zip(tail, tail[1:]):
        assert current.previous_row_hash == _audit_chain_hash(previous), (
            f"chain broken at {current.id}"
        )
    # ... and no two rows share a predecessor (no fork).
    predecessors = [e.previous_row_hash for e in tail]
    assert len(predecessors) == len(set(predecessors))


def test_concurrent_append_once_writes_a_single_row(governance_engine: Engine) -> None:
    subject = f"once-{uuid.uuid4()}"
    audit = SqlAuditLog(governance_engine)
    barrier = threading.Barrier(8)
    results: list[bool] = []
    lock = threading.Lock()

    def writer() -> None:
        barrier.wait(timeout=10)
        appended = audit.append_once("test.once", "test", subject)
        with lock:
            results.append(appended)

    threads = [threading.Thread(target=writer) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert sorted(results) == [False] * 7 + [True]
    assert _audit_events(governance_engine, subject) == ["test.once"]
