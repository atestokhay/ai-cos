# ADR-0006 — Phase 4, Group 3: Workflow Engine

- **Status:** Implemented and verified (Phase 4, Group 3 complete).
- **Decided by:** Founder
- **Date:** 2026-11-15
- **Scope:** Task lifecycle, dependency gate, task → job dispatch, Record and Evidence write paths, independent review. No agent logic (Agent Engine), no Plan/Requirement/Project (Orchestrator).

## Context

ADR-0004 created the job queue and a minimal `task` table, but nothing moved a task out of `proposed`. Data model `§3`, `§4`, `§8` and business rules `§6.1`, `§7` item 12 define the task states, typed records, evidence and independent review conceptually.

## Decisions

### 1. Package boundary

`core/workflow_engine` is a new package layered **above** the other core packages:

```
workflow_engine
health | model_router | governance | task_queue
contracts | foundation
```

- `core/task_queue` owns Job, Run, Step, Worker, leases and fencing. It knows nothing about task state.
- `core/workflow_engine` owns the Task lifecycle, dependencies, Record and Evidence. It reaches the queue only through `EnqueueJob` and `JobStatusPort` (`SqlJobReader`, added to `task_queue`), never by writing queue tables itself. An import contract forbids it from importing governance, the model router or `apps`.

`TaskState`, the task transition table, `Task` and `TaskRequirement` moved from `core/task_queue/domain` to `core/workflow_engine/domain`.

### 2. Task transitions

| State | May go to |
|---|---|
| proposed | ready, cancelled |
| ready | running, cancelled |
| running | in_review, blocked, failed, cancelled |
| in_review | accepted, revision, blocked, failed |
| blocked | ready, cancelled |
| revision | ready, cancelled |
| accepted, failed, cancelled | terminal |

The documents name the side states but not their edges; this table is the implemented interpretation. Only the runtime changes task state: the use cases below are the only writers, and record payloads reject unknown fields, so a payload cannot name a state.

### 3. Schema (migrations 0023–0026)

- `task.revision_round` — `INTEGER NOT NULL DEFAULT 0`, `CHECK (0..2)`. A third revision round is unrepresentable.
- `task_dependency(task_id, depends_on_task_id)` — composite PK, `CHECK (task_id <> depends_on_task_id)`. Cycles are rejected by the application (recursive query) before insert.
- `record` — `kind` accepts the seven kinds named in data model `§4`; `payload JSONB`; `sender`, `receiver`, `run_id` (nullable: the runtime also writes records outside a run); `status`.
- `evidence` — the fields of data model `§4` (`kind`, `source`, `exit_code`, `reference`, `hash`).

Two points are interpretations, because the documents give no value sets:

- **`record.status`** is `recorded` (no state effect), `applied` (caused a transition) or `rejected` (broke a rule). The row is written once with its final status, so `record` is append-only and rejected attempts (for example a self-review) leave a trace.
- **Payload schemas** (`core/contracts/records.py`) are minimal: `Report{summary}`, `Blocked{reason}`, `ReviewRequest{}`, `ReviewResult{decision, comments}`. `TaskAssignment`, `Escalation` and `Proposal` have no schema yet and are refused by the write path.

### 4. Database roles: no new role, no widened role

| Table | `app` | `worker` |
|---|---|---|
| `task` | INSERT, SELECT (unchanged) | SELECT, UPDATE (unchanged) |
| `task_dependency` | INSERT, SELECT | SELECT |
| `record` | SELECT | INSERT, SELECT |
| `evidence` | SELECT | INSERT, SELECT |
| `job` | INSERT, SELECT (unchanged) | SELECT, UPDATE (unchanged) |

No role has UPDATE or DELETE on `record` or `evidence`.

Dispatch needs to create a job (`app`) and move a task (`worker`). Following ADR-0005 §2, no role was widened: the worker process holds **two engines**, its own and a second one for the `app` role that is used only to enqueue (`ENQUEUE_DB_USER`, `ENQUEUE_DB_PASSWORD`).

Consequence: at the database level the `worker` role still cannot create jobs, but the worker *process* now can, through its second identity. The boundary from ADR-0004 §2 ("the worker cannot create jobs") holds for the role, not for the process.

### 5. Dependency gate

`MarkReady` moves `proposed → ready` only when every task the task depends on is `accepted`. `accepted` is terminal, so the check cannot be invalidated between check and write.

Nothing promotes `proposed` tasks automatically: becoming ready is a decision of whoever owns the plan (the Orchestrator, later).

### 6. Dispatch

`DispatchReadyTasks` moves `revision → ready`, then for every `ready` task:

1. `EnqueueJob` with idempotency key `task:<task_id>:round:<revision_round>` and type `task_run`;
2. `UPDATE task SET state = 'running' WHERE id = … AND state = 'ready'`.

The two steps are separate transactions, in this order on purpose. A crash between them leaves "ready, job exists"; running the step again enqueues with the same key, receives the existing job and completes the update. The reverse order could leave "running, no job", which nothing would detect. The revision round is part of the key because a task sent back for revision needs a new job.

### 7. Job outcome → task

`SyncTasksWithJobs` reads the state of the task's current-round job:

| Job | Task |
|---|---|
| succeeded | in_review (the runtime writes a `ReviewRequest` record in the same transaction) |
| failed, dead | failed |
| cancelled | cancelled |
| queued, leased, running | unchanged |

It is idempotent and also handles a task still `ready` whose job already finished (the dispatch crash window).

### 8. Trigger: the worker's idle loop

No scheduler or new process was added. The worker's existing polling loop runs the workflow steps:

- after a job succeeds: write the stub Report, then sync that task;
- on every turn with **no job to claim**: `DispatchReadyTasks`, then `SyncTasksWithJobs` over all open tasks. If either did work, the loop polls again immediately instead of waiting.

A failing step is logged and does not stop the loop; the sweep on a later turn repairs what a failed hook missed. During an emergency stop the claim raises before the idle steps, so nothing is dispatched.

### 9. Records, evidence, review

`SubmitRecord` validates the payload against its kind's schema (an invalid payload is not stored at all), then:

- `Report` — stored. Its sender counts as an **author** of the task.
- `Blocked` — `running → blocked`.
- `ReviewResult` — the task must be `in_review`; then
  - no Report exists (author unknown), or the sender is an author → `rejected`, `IndependentReviewError`;
  - `approved` with no evidence → `rejected`, `MissingEvidenceError`;
  - `approved` → `accepted`;
  - `changes_requested` with fewer than two rounds used → `revision`, round + 1;
  - `changes_requested` after two rounds → `blocked`, error log, `TODO(orchestrator)` Escalation.

`accepted` therefore requires at least one evidence row **and** an approving ReviewResult from someone who is not an author (business rules `§6.1`, `§7` item 12). A Report alone never completes a task.

The record and the task transition are written in one transaction, conditional on the task still being in the expected state.

`apps/worker/stubs.py` provides `StubReporter` and `StubReviewer`; they stand in for agents and contain no agent logic.

### 10. Import-linter contracts added (3; 19 total)

`workflow_engine module layering`, `workflow_engine domain and application stay framework free`, and a contract forbidding `core.workflow_engine` from importing governance, the model router, health or `apps`.

## Known limits

- **Requirement link not enforced.** "Every Task must link to at least one Requirement" (data model `§3`) needs the Requirement schema.
- **Reviewer tier not enforced.** Only `reviewer ≠ author` is checked; "the same or a higher tier" needs agents and tiers.
- **Identities are free text.** `sender` is not verified against anything; a caller can claim any identity. Real agent identities arrive with the Agent Engine, and until then independent review is a mechanism, not a guarantee.
- **Evidence is not validated.** Any evidence row satisfies the gate; nothing checks its kind, exit code or that it came from a real system record (business rules `§7` item 13).
- **Dispatch is not atomic.** In the crash window a job can run while its task still reads `ready`; the result is not lost.
- **`blocked → ready` has no trigger.** If it gains one, a task unblocked in the same round reuses that round's finished job and goes straight back to review; unblocking will need its own key component.
- Task deadline, budget envelope and subtask depth (3) are not enforced.
- Every worker runs the full dispatch and sync sweep on every idle turn; both scan all open tasks. Fine at current scale, not measured beyond it.
