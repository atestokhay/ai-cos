# ADR-0004 — Phase 4, Group 1: Task Queue and Worker Skeleton

- **Status:** Implemented. Unit tests and import contracts pass; integration tests and the migration cycle must be run against PostgreSQL before this is treated as verified.
- **Decided by:** Founder
- **Date:** 2026-11-15
- **Scope:** Job queue, lease protocol, `apps/worker` skeleton. No agent, model or tool execution. Items marked deferred are addressed by later groups.

## Context

Architecture `§6` and business rules `§6.3` require a PostgreSQL-backed job queue with leases, `SKIP LOCKED` claiming, heartbeats, at most 3 attempts, idempotent effects and a dead state. Data model `§4` defines Job, Run and Step conceptually and leaves SQL types, keys and indexes open (`§10`).

## Decisions

### 1. Package: `core/task_queue`

Queue, lease and claim logic lives in `core/task_queue` with the usual `domain` / `application` / `infrastructure` layers.

Architecture `§3.2` does not list this package, and `§3.3` assigns "queue, lease" to the Event System. That document is unchanged by this ADR; the discrepancy is recorded here and should be resolved when `core/event_system` is introduced (either the queue moves under it or `§3.2`/`§3.3` are updated).

### 2. Database role: `worker`

A separate `worker` login role is used instead of `app`, following the role separation in architecture `§3.1` and ADR-0003 §5.

| Table / function | `worker` | `app` |
|---|---|---|
| `task` | SELECT, UPDATE | INSERT, SELECT |
| `task_requirement` | SELECT | — |
| `job` | SELECT, UPDATE | INSERT, SELECT |
| `run` | SELECT, INSERT, UPDATE | — |
| `step` | SELECT, INSERT | — |
| `worker` | SELECT, INSERT, UPDATE | — |
| `fn_worker_check_emergency()` | EXECUTE | — |
| governance and model-router tables | — | unchanged |

The worker cannot create jobs or tasks; `app` enqueues. No role has DELETE on any queue table. `step` is append-only: no role has UPDATE or DELETE on it.

### 3. Schema

- **Primary keys:** UUIDv7 via `core/foundation/ids.new_uuid7()`, stored as `UUID`, consistent with ADR-0002 and ADR-0003. `verdict.step_id`, `cost_ledger.run_id` and `cost_ledger.step_id` stay `UUID` and now have foreign keys (migrations 0018–0021, added `NOT VALID` then validated).
- **`job.task_id`:** `NOT NULL` FK to `task`. The `task` table is created in this group (migration 0013) with only the fields needed here; `project_id` and `task_requirement.requirement_id` have no FK until those tables exist.
- **`job.pinned_agent_version`:** nullable `UUID`, no FK until the Agent schema exists.
- **Lease owner:** `job.worker_id` (FK to `worker`) with `job.lease_expiry`.
- **`job.idempotency_key`:** `UNIQUE`.
- **`job.fencing_generation`:** incremented on every claim and every release; copied to `run.fencing_generation`.
- **`step.result`:** `JSONB`, stores the step result for reuse (see §6). `UNIQUE (run_id, sequence)`.
- **Indexes:** `idx_job_claimable (run_after) WHERE state = 'queued'`; `idx_job_recovery (lease_expiry) WHERE state IN ('leased','running')`.

Job states: `queued`, `leased`, `running`, `succeeded`, `failed`, `dead`, `cancelled`. Run states follow data model `§8`.

### 4. Claim

One short transaction: emergency check (`fn_worker_check_emergency()`, `FOR SHARE` on `emergency_lock`), `SELECT … FOR UPDATE SKIP LOCKED LIMIT 1`, `UPDATE job` (state, `worker_id`, `lease_expiry`, `attempt_count + 1`, `fencing_generation + 1`), `INSERT run`. The transaction commits before any work starts; no row lock is held while a job runs.

All lease times are set and compared with the database clock.

### 5. Heartbeat, recovery, fencing

- Heartbeat extends `lease_expiry`. Initial values (architecture `§6.1`): lease 60 s, heartbeat 15 s, 3 attempts.
- Recovery takes jobs in `leased` or `running` with an expired lease, marks the active run `lost`, and either re-queues the job or, at the attempt limit, marks it `dead`. Every worker runs recovery before each claim.
- Every write on behalf of a claimed job (heartbeat, step insert, run state, final job state) is conditional on five guards: job id, worker id, fencing generation, state in (`leased`, `running`), `lease_expiry > now()`. A write matching no row raises `LeaseLostError` and is rolled back. A worker that lost its lease therefore writes nothing, including when its lease has merely expired and nobody has recovered the job yet.

### 6. Idempotency

- **Enqueue:** `INSERT … ON CONFLICT (idempotency_key) DO NOTHING`; a repeated key returns the existing job.
- **Steps:** before executing a step, the worker looks for a committed step of any earlier run of the same job with the same `sequence` and `request_hash`. If one exists, its stored result is returned with its `(run_id, step_id)` and the step is not executed. This implements "continue from the last committed step" (architecture `§6`). Execution remains at-least-once: a step that ran but was not committed before the worker died runs again.

### 7. Dead jobs

A job at its attempt limit becomes `dead` and one `job.dead` error log line is written. No Event or Escalation row is written; the Escalation record type belongs to the Orchestrator group (`TODO(orchestrator)` in `sql_task_queue.py`).

### 8. Worker process

`apps/worker` (`python -m apps.worker.main`) registers itself, then loops: recover, claim, run under a heartbeat thread, fenced completion. The only executor is `StubExecutor`, a deterministic simulation. The compose service is behind the `worker` profile so it does not race the integration tests.

### 9. Import-linter contracts added

- `task_queue module layering`, `task_queue domain and application stay framework free`, `task_queue must not depend on apps`.
- `worker makes no policy decisions and holds no gateway code`: `apps.worker` may not import `core.governance`, `core.model_router`, `apps.gateway` or `apps.api`.

## Deferred

- **Retry backoff.** Architecture `§6` requires exponential backoff with jitter but gives no parameters. A re-queued job is claimable immediately.
- **Escalation record** for dead jobs (Orchestrator group).
- **DB notification wake-up** for idle workers; the worker polls (default 5 s, an unreviewed starting value).
- **Cancel flag**, run wall-clock limit, max steps per run, cancelling current leases on emergency stop. Emergency stop currently only halts new leases.
- **Real execution** through the Agent Engine and gateway.
- **Token and cost totals** on `run` (set by the Agent Engine).
- **Off-peak scheduling** (`job.off_peak_preference` is stored, not acted on).
