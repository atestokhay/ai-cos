"""SQL-backed governance infrastructure adapters.

All adapters use raw SQLAlchemy Engine connections (no ORM), following the
pattern established in core.model_router.infrastructure.
"""

import hashlib
import logging
import uuid
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import Connection, Engine, text

from core.contracts.governance import BudgetScope, EmergencyLevel
from core.foundation.ids import new_uuid7
from core.governance.domain.entities import (
    ApprovalRequest,
    AuditEntry,
    Budget,
    EmergencyState,
    PolicyVersion,
    Verdict,
)
from core.governance.domain.enums import (
    ApprovalStatus,
    Decision,
    PermissionLevel,
)
from core.governance.domain.budget import day_window, month_window
from core.governance.domain.policy import Policy

_log = logging.getLogger(__name__)


# SHA-256 of the empty string — sentinel for the first audit_log row.
_SENTINEL_HASH = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"

# Transaction-level advisory lock key that serialises all audit_log writers.
# Fixed: the first 8 bytes of SHA-256("audit_log") as a signed 64-bit integer.
_AUDIT_LOCK_KEY = int.from_bytes(
    hashlib.sha256(b"audit_log").digest()[:8], "big", signed=True
)

# The only rules until Git-backed policy storage exists: a model call and the
# read-only read_task_history tool, both L0. Every other tool stays unknown,
# which evaluate() treats as L4/deny.
_BASELINE_RULES = {
    "model_call": PermissionLevel.L0,
    "read_task_history": PermissionLevel.L0,
}


def _audit_chain_hash(entry: AuditEntry) -> str:
    """Compute SHA-256 of this row's canonical fields for the NEXT row's previous_row_hash."""
    canonical = (
        str(entry.id)
        + entry.event
        + entry.actor
        + entry.subject
        + entry.previous_row_hash
    ).encode()
    return hashlib.sha256(canonical).hexdigest()


class SqlVerdictStore:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def write(self, verdict: Verdict) -> None:
        with self._engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO verdict (
                        id, step_id, action_hash, tool, redacted_arguments,
                        permission_level, decision, reason, policy_version_id, issued_at
                    ) VALUES (
                        :id, :step_id, :action_hash, :tool, :redacted_arguments,
                        :permission_level, :decision, :reason, :policy_version_id, :issued_at
                    )
                    """
                ),
                {
                    "id": str(verdict.id),
                    "step_id": str(verdict.step_id) if verdict.step_id else None,
                    "action_hash": verdict.action_hash,
                    "tool": verdict.tool,
                    "redacted_arguments": verdict.redacted_arguments,
                    "permission_level": verdict.permission_level.value,
                    "decision": verdict.decision.value,
                    "reason": verdict.reason,
                    "policy_version_id": str(verdict.policy_version_id),
                    "issued_at": datetime.now(timezone.utc),
                },
            )


class SqlApprovalStore:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def create_request(self, request: ApprovalRequest) -> None:
        with self._engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO approval (
                        id, verdict_id, payload_hash, risk_summary, status,
                        expiry, consumed_time, passkey_assertion_reference, created_at
                    ) VALUES (
                        :id, :verdict_id, :payload_hash, :risk_summary, :status,
                        :expiry, :consumed_time, :passkey_assertion_reference, :created_at
                    )
                    """
                ),
                {
                    "id": str(request.id),
                    "verdict_id": str(request.verdict_id),
                    "payload_hash": request.payload_hash,
                    "risk_summary": request.risk_summary,
                    "status": request.status.value,
                    "expiry": request.expiry,
                    "consumed_time": request.consumed_time,
                    "passkey_assertion_reference": request.passkey_assertion_reference,
                    "created_at": datetime.now(timezone.utc),
                },
            )

    def get_by_id(self, request_id: uuid.UUID) -> ApprovalRequest | None:
        with self._engine.connect() as conn:
            row = conn.execute(
                text(
                    """
                    SELECT id, verdict_id, payload_hash, risk_summary, status,
                           expiry, consumed_time, passkey_assertion_reference
                    FROM approval WHERE id = :id
                    """
                ),
                {"id": str(request_id)},
            ).one_or_none()
        if row is None:
            return None
        return ApprovalRequest(
            id=uuid.UUID(str(row.id)),
            verdict_id=uuid.UUID(str(row.verdict_id)),
            payload_hash=row.payload_hash,
            risk_summary=row.risk_summary,
            status=ApprovalStatus(row.status),
            expiry=row.expiry.replace(tzinfo=timezone.utc)
            if row.expiry.tzinfo is None
            else row.expiry,
            consumed_time=row.consumed_time,
            passkey_assertion_reference=row.passkey_assertion_reference,
        )

    def consume(self, request_id: uuid.UUID, consumed_time: datetime) -> None:
        with self._engine.begin() as conn:
            result = conn.execute(
                text(
                    "UPDATE approval SET status = 'consumed', consumed_time = :ct "
                    "WHERE id = :id AND status = 'approved' AND consumed_time IS NULL"
                ),
                {"id": str(request_id), "ct": consumed_time},
            )
        # rowcount == 0 means a concurrent caller already consumed or the approval
        # was not in the expected state — treat as a failed single-use check.
        if result.rowcount == 0:
            raise ValueError(
                f"approval {request_id} could not be consumed: "
                "already consumed, not approved, or does not exist"
            )

    def reject(self, request_id: uuid.UUID) -> None:
        with self._engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE approval SET status = 'rejected' "
                    "WHERE id = :id AND status IN ('pending', 'approved')"
                ),
                {"id": str(request_id)},
            )

    def expire_before(self, cutoff: datetime) -> int:
        with self._engine.begin() as conn:
            result = conn.execute(
                text(
                    "UPDATE approval SET status = 'expired' "
                    "WHERE expiry < :cutoff AND status IN ('pending', 'approved')"
                ),
                {"cutoff": cutoff},
            )
            return result.rowcount


class SqlPolicyStore:
    """Read-only policy store. Governance role has SELECT on policy_version."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def active_version(self) -> PolicyVersion:
        with self._engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT id, git_commit, activation_time "
                    "FROM policy_version ORDER BY activation_time DESC LIMIT 1"
                )
            ).one()
        return PolicyVersion(
            id=uuid.UUID(str(row.id)),
            git_commit=row.git_commit,
            activation_time=row.activation_time.replace(tzinfo=timezone.utc)
            if row.activation_time.tzinfo is None
            else row.activation_time,
        )

    def load_policy(self) -> Policy:
        """Stub until policy storage is implemented: allows model_call and
        read_task_history at L0 and nothing else. The rule is a code constant, not founder-managed policy;
        policy rules will be loaded from Git in a future phase."""
        version = self.active_version()
        return Policy(rules=dict(_BASELINE_RULES), policy_version_id=version.id)


class SqlEmergencyStateStore:
    """Emergency state store. Governance role has SELECT on emergency_state."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def current(self) -> EmergencyState | None:
        with self._engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT id, level, scope, who, reason, cleared_by "
                    "FROM emergency_state WHERE cleared_by IS NULL "
                    "ORDER BY created_at DESC LIMIT 1"
                )
            ).one_or_none()
        if row is None:
            return None
        return EmergencyState(
            id=uuid.UUID(str(row.id)),
            level=EmergencyLevel(row.level),
            scope=row.scope,
            who=row.who,
            reason=row.reason,
            cleared_by=row.cleared_by,
        )

    def activate(
        self,
        level: EmergencyLevel,
        scope: str,
        who: str,
        reason: str,
    ) -> EmergencyState:
        """Record a new active emergency.

        MUST acquire FOR UPDATE on emergency_lock BEFORE inserting into
        emergency_state, then UPDATE emergency_lock.is_active = true in the
        same transaction. This serialises against worker claim transactions
        that hold FOR SHARE on emergency_lock via fn_worker_check_emergency().
        """
        entry_id = new_uuid7()
        with self._engine.begin() as conn:
            # Lock the sentinel row to serialise against worker claim.
            conn.execute(
                text("SELECT id FROM emergency_lock WHERE id = 1 FOR UPDATE")
            )
            conn.execute(
                text(
                    """
                    INSERT INTO emergency_state (id, level, scope, who, reason, created_at)
                    VALUES (:id, :level, :scope, :who, :reason, :created_at)
                    """
                ),
                {
                    "id": str(entry_id),
                    "level": level.value,
                    "scope": scope,
                    "who": who,
                    "reason": reason,
                    "created_at": datetime.now(timezone.utc),
                },
            )
            conn.execute(
                text("UPDATE emergency_lock SET is_active = true WHERE id = 1")
            )
        return EmergencyState(
            id=entry_id,
            level=level,
            scope=scope,
            who=who,
            reason=reason,
            cleared_by=None,
        )

    def deactivate(self, cleared_by: str) -> None:
        """Clear the active emergency.

        MUST acquire FOR UPDATE on emergency_lock BEFORE updating emergency_state,
        then UPDATE emergency_lock.is_active = false in the same transaction.
        """
        with self._engine.begin() as conn:
            # Lock the sentinel row to serialise against worker claim.
            conn.execute(
                text("SELECT id FROM emergency_lock WHERE id = 1 FOR UPDATE")
            )
            conn.execute(
                text(
                    "UPDATE emergency_state SET cleared_by = :cleared_by "
                    "WHERE cleared_by IS NULL"
                ),
                {"cleared_by": cleared_by},
            )
            conn.execute(
                text("UPDATE emergency_lock SET is_active = false WHERE id = 1")
            )


class SqlBudgetStore:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def get(self, scope: BudgetScope, scope_id: str) -> Budget | None:
        with self._engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT id, scope, scope_id, cap, set_by FROM budget "
                    "WHERE scope = :scope AND scope_id = :scope_id"
                ),
                {"scope": scope.value, "scope_id": scope_id},
            ).one_or_none()
        if row is None:
            return None
        return Budget(
            id=uuid.UUID(str(row.id)),
            scope=BudgetScope(row.scope),
            scope_id=row.scope_id,
            cap=Decimal(str(row.cap)),
            set_by=row.set_by,
        )


class SqlSpendReader:
    """Sums recorded cost per budget scope.

    Reads cost_ledger, so it takes an engine for a role with SELECT on that
    table (`app`), not the governance engine.
    """

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def spent(self, scope: BudgetScope, scope_id: str, now: datetime) -> Decimal | None:
        if scope is BudgetScope.DAY:
            return self._spent_between(*day_window(now))
        if scope is BudgetScope.MONTH:
            return self._spent_between(*month_window(now))
        if scope is BudgetScope.RUN:
            return self._spent_by_run(scope_id)
        # TODO(orchestrator): task, project and department spend. cost_ledger
        # carries only run_id; attributing cost to these scopes needs the
        # Project and Department schema. Until then their caps are not enforced.
        return None

    def _spent_between(self, start: datetime, end: datetime) -> Decimal:
        with self._engine.connect() as conn:
            total = conn.execute(
                text(
                    "SELECT COALESCE(SUM(cost_usd), 0) FROM cost_ledger "
                    "WHERE recorded_at >= :start AND recorded_at < :end"
                ),
                {"start": start, "end": end},
            ).scalar_one()
        return Decimal(str(total))

    def _spent_by_run(self, run_id: str) -> Decimal:
        with self._engine.connect() as conn:
            total = conn.execute(
                text(
                    "SELECT COALESCE(SUM(cost_usd), 0) FROM cost_ledger "
                    "WHERE run_id = :run_id"
                ),
                {"run_id": run_id},
            ).scalar_one()
        return Decimal(str(total))


class LoggingBudgetNotifier:
    """Placeholder for the founder alert at 80% of a budget."""

    def notify_founder(
        self, scope: BudgetScope, scope_id: str, threshold: int, subject: str
    ) -> None:
        # TODO: deliver through the founder notification channel and wake the
        # relevant Manager (business-rules §10). No channel is defined yet.
        _log.warning(
            "budget.founder_alert scope=%s scope_id=%s threshold=%s subject=%s",
            scope.value,
            scope_id,
            threshold,
            subject,
        )


class SqlAuditLog:
    """Append-only, hash-chained audit log writer.

    Writers are serialised with a transaction-level advisory lock, so two
    concurrent appends can never read the same "last row" and fork the chain.
    recorded_at is taken from the database clock after the lock is held, which
    makes (recorded_at, id) follow lock order across processes and hosts.
    """

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def _last_hash(self, conn: Connection) -> str:
        row = conn.execute(
            text(
                "SELECT previous_row_hash, event, actor, subject, id "
                "FROM audit_log ORDER BY recorded_at DESC, id DESC LIMIT 1"
            )
        ).one_or_none()
        if row is None:
            return _SENTINEL_HASH
        last = AuditEntry(
            id=uuid.UUID(str(row.id)),
            event=row.event,
            actor=row.actor,
            subject=row.subject,
            previous_row_hash=row.previous_row_hash,
        )
        return _audit_chain_hash(last)

    def _append_locked(
        self, conn: Connection, event: str, actor: str, subject: str
    ) -> AuditEntry:
        """Insert the next chain row. The caller holds the advisory lock."""
        entry = AuditEntry(
            id=new_uuid7(),
            event=event,
            actor=actor,
            subject=subject,
            previous_row_hash=self._last_hash(conn),
        )
        conn.execute(
            text(
                """
                INSERT INTO audit_log (id, event, actor, subject, previous_row_hash, recorded_at)
                VALUES (:id, :event, :actor, :subject, :previous_row_hash, clock_timestamp())
                """
            ),
            {
                "id": str(entry.id),
                "event": entry.event,
                "actor": entry.actor,
                "subject": entry.subject,
                "previous_row_hash": entry.previous_row_hash,
            },
        )
        return entry

    @staticmethod
    def _lock(conn: Connection) -> None:
        conn.execute(
            text("SELECT pg_advisory_xact_lock(:key)"), {"key": _AUDIT_LOCK_KEY}
        )

    def append(self, event: str, actor: str, subject: str) -> AuditEntry:
        with self._engine.begin() as conn:
            self._lock(conn)
            return self._append_locked(conn, event, actor, subject)

    def append_once(self, event: str, actor: str, subject: str) -> bool:
        """Append unless a row with this event and subject already exists."""
        with self._engine.begin() as conn:
            self._lock(conn)
            exists = conn.execute(
                text(
                    "SELECT 1 FROM audit_log "
                    "WHERE event = :event AND subject = :subject LIMIT 1"
                ),
                {"event": event, "subject": subject},
            ).one_or_none()
            if exists is not None:
                return False
            self._append_locked(conn, event, actor, subject)
            return True
