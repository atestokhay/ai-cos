# ADR-0007 — Phase 5, Group 4: Agent Engine and Tool Registry (without Runner)

- **Status:** Implemented and verified against PostgreSQL (Phase 5, Group 4 complete). Not exercised against the real model provider. Two gaps from the shared internal secret are left open deliberately (see "Known limits").
- **Decided by:** Founder
- **Date:** 2026-11-15
- **Scope:** Agent and AgentVersion schema, Tool Registry with one read-only tool, Agent Engine (context, model/tool loop, output validation), the executor that runs it in the worker, and the gateway process boundary. No Runner, no sandbox, no tool with an external effect, no memory retrieval.

## Context

The worker could only simulate jobs. Architecture `§3.3` requires that the Agent Engine never runs tools outside the gateway and that the Tool Registry never executes without a governance verdict; `§4.1` makes the gateway the only process holding provider credentials. Business rules `§9.1` define the effective tool list as requested ∩ granted.

## Decisions

### 1. Packages

```
agent_engine
workflow_engine
health | model_router | governance | task_queue | tool_registry
contracts | foundation
```

- `core/tool_registry` — tool definitions, JSON Schema argument validation, the intersection function, and the built-in tool's read adapter. It grants nothing.
- `core/agent_engine` — agent definitions, context, the loop, output validation. An import contract forbids it from importing governance, the model router, the tool registry or `apps`: it reaches models and tools only through `GatewayPort`.
- Tool **execution** and the effective-list **computation** live in the gateway (`apps/gateway/execution/tools.py`).

### 2. The gateway is a real process boundary

The Agent Engine runs in the worker and calls the gateway over HTTP (`HttpGatewayClient`, `X-Internal-Secret`). The worker holds that shared secret and no provider credential or governance database identity. The gateway now has an entry point (`apps/gateway/asgi.py`) and a compose service behind the `agents` profile, with no published port.

Gateway errors are mapped so a caller can tell a refusal from an outage: governance denial `403 governance_denied`, budget `403 budget_exceeded`, invalid arguments or provider validation `422`, provider outage or open circuit `503`. The client turns 4xx into `GatewayDeniedError` (never retried) and 5xx or a connection failure into `TransientExecutionError` (retried by the queue).

### 3. Schema (migrations 0027–0032)

- `agent(id, role, department, manager)` — `id` is the stable identity; `department` and `manager` are plain text (no Department table yet).
- `agent_version(agent_id, instructions, playbook_references, requested_tools, tier, status, golden_task_result)` — at most one `active` version per agent (partial unique index). `golden_task_result` is a nullable placeholder.
- `job.pinned_agent_version` now has a foreign key to `agent_version` (added `NOT VALID`, then validated).
- `task.owner_agent_id` — nullable FK to `agent` (data model `§3`: owner).
- `app` gets `SELECT` on `run` (the gateway checks a tool call against the run's lease).

| Table | `app` | `worker` |
|---|---|---|
| `agent`, `agent_version` | INSERT, SELECT | SELECT |
| `run` | SELECT (new) | unchanged |

**No role can UPDATE an agent or a version.** Activating or retiring a version is an L2 change requiring independent review; that flow does not exist, so a version is inserted with its status and is immutable.

### 4. Pinning

`DispatchReadyTasks` resolves the active version of the task's owner and writes it to the job when the job is created. Because the job's idempotency key is per task and round, a repeated dispatch returns the existing job with its original pin: the version is fixed at assignment time (data model `§2`).

A task with no owner, or whose owner has no active version, is **not dispatched**; it stays `ready` and a warning is logged. Who assigns owners (TaskAssignment) belongs to the Orchestrator.

### 5. Tool Registry and policy

One tool exists: `read_task_history`, L0, read-only. It returns the Record and Evidence rows of the task the calling run belongs to. Its only argument is `limit`.

The baseline policy (`SqlPolicyStore`, still a code constant) now contains `model_call: L0` and `read_task_history: L0`. Everything else is unknown and therefore L4/deny.

### 6. Tool admission

`ToolDispatcher.execute_tool()` is the only place a handler is called. Order:

1. EmergencyState
2. Policy `admit` (tool, arguments, actor = agent id). An unknown tool is denied here; every attempt writes a verdict.
3. Approval required → denied (no approval can be presented)
4. The tool must be in the pinned version's `requested_tools` (the gateway loads the version itself)
5. Argument schema
6. Lease binding (below); the task is read from the leased job
7. Handler

Steps 1–3 are shared with model calls (`apps/gateway/execution/admission.py`). Tools cost nothing, so there is no budget step.

**Neither the model nor the caller chooses the task.**

- The model supplies only the tool's arguments, and `read_task_history` has one: `limit`. A `task_id` or `run_id` argument is rejected by the schema.
- The call's envelope (`agent_version_id`, `run_id`, `worker_id`) is filled by the worker from its own claim, never from model output.
- The gateway does not trust the envelope either. `SqlLiveRunResolver` accepts the call only if, in the database, `run_id` is the **live run of a job leased right now by `worker_id`**: run and job both `running`, both held by that worker, same fencing generation, lease not expired. These are the conditions under which that worker's own queue writes are still accepted (ADR-0004 §5). The task is then read from that job.
- `agent_version_id` must equal the version pinned on that job.

So a run id that is unknown, finished, lost, expired, not yet running, or held by another worker opens nothing, and a version that is not the pinned one cannot act on the run.

### 7. Effective tool list

`effective = requested by the agent version ∩ granted by policy ∩ registered`, computed in the gateway (`POST /internal/tool/effective`) because policy is readable only there. The Agent Engine offers exactly this list to the model.

The list is a convenience for the model, not the control. If the model calls a tool outside it, the engine still sends the call to the gateway, which denies it; the denial is returned to the model as the tool's result and the run continues.

### 8. Agent Engine

- **Context:** the task's fields and its earlier records, bounded by the version's tier context budget (newest kept). Earlier records are passed as quoted blocks labelled `trust="untrusted"` (business rules `§6.4`) with a data class. No memory retrieval.
- **Loop:** model call (by `tier`; the gateway chooses the model) → tool calls through the gateway → results back to the model, until a reply with no tool calls. At most 30 steps per run (architecture `§6.1`).
- **`run_id`:** every model call carries the run's id. The gateway attributes cost to it (`cost_ledger.run_id`) and applies the run budget scope from ADR-0005, now for real.
- **Output:** the final reply must be `{"kind": "report" | "blocked", "payload": …}`. It is validated with JSON Schema built from the Group 3 record schemas; unknown fields are rejected, so the output cannot carry a task state. Invalid output writes no record and fails the job without retry. `ReviewResult` and `Proposal` are refused.
- **Steps:** every model and tool call goes through `ExecuteStep`, so a re-claimed job replays committed steps from storage instead of calling again. If an earlier run of the job already wrote its record, the new run stops immediately.
- **Failures:** gateway outage → retried; governance or budget denial of a model call, invalid output, step limit, missing pin → not retried.

The DeepSeek adapter validates `response_schema` even on a reply that only contains tool calls, so the engine does not send a response schema; it validates the final output itself.

### 9. Worker

`JobExecutor` is now `run(claim, run_step)`, which allows a dynamic loop. `AgentExecutor` runs the pinned version; `StubExecutor` is kept for tests and for running the queue without a provider.

`WORKER_EXECUTOR` (`agent` | `stub`) has **no default**: simulating success and running a real agent must be an explicit choice. In `agent` mode the success hook only synchronises the task (the agent wrote its own record).

### 10. Import-linter contracts added (5; 24 total)

Layering and framework-freedom for `tool_registry` and `agent_engine`, and `agent_engine reaches models and tools only through the gateway port`.

## Known limits

- **Not run against the real provider.** ~~The adapter sent tool definitions as flat `{name, description, parameters}` objects.~~ Fixed 2026-11-21 (ADR-0008, overnight A): tools are sent as `{"type": "function", "function": {…}}` and the tool loop is tested against that wire format. Still not exercised against the live API.
- **Callers are not authenticated individually.** Every worker shares one internal secret, and `worker_id` is a claim, checked against the lease but not proven. A caller holding the secret who knows both the id of a currently running run and the id of the worker holding it can still read that one task while the lease lasts. Closing this needs a per-lease credential (for example a token issued at claim time and stored hashed on the job); that is a schema change and was not made here.
- **Model calls are not lease-bound: a budget-integrity gap.** `ModelCallRequest.run_id` is used for cost attribution and the run budget, and the gateway does not check it against a lease. It reads nothing, but it is not harmless: a caller near its own run cap can name another real run, have its spend written to that run, and so bypass its own run-scope cap while draining the other run's budget. Day and month totals stay correct. The foreign key only rejects a run that does not exist (ADR-0005).
- **TODO — one fix for both of the above.** They share a root cause: the gateway cannot prove which lease a caller holds. The per-lease credential must cover **model calls as well as tool calls**: the gateway should accept `run_id` on `/internal/model/*` only with the token of that run's lease, exactly as for tools.
- **No review job.** Nothing runs a reviewing agent; after `in_review` the flow is still driven from tests.
- **No activation flow** for agent versions (§3).
- Tier escalation (`§5`), data-class enforcement (`§5.1`), playbooks and golden tasks are not implemented; the fields are stored and unused.
- Context size is estimated at four characters per token; nothing counts real tokens.
- Writing the record and closing the job are not one transaction; the replay guard (§8) covers the crash between them.
- A job dispatched before this group has no pin and fails in `agent` mode.
