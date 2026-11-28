# ADR-0005 — Phase 3 Gap Closure: Budget Enforcement, Mandatory Governance, Audit Serialisation

- **Status:** Implemented and verified. One correctness gap is left open deliberately: budget reservation is not atomic (see "Known gap").
- **Decided by:** Founder
- **Date:** 2026-11-15
- **Scope:** Closes two items deferred by ADR-0003 (budget enforcement, ungoverned gateway wiring) and hardens the audit chain. No schema change.

## Context

ADR-0003 left budget enforcement unwired and `create_app_from_env()` built a gateway with no governance at all. No concrete `GovernancePort` existed. `SqlAuditLog.append()` read the last row and inserted the next one without serialising writers, so two concurrent appends could chain to the same row.

## Decisions

### 1. Governance is mandatory in the gateway

`ExecutionPipeline` and `create_app()` take `governance` as a required argument; there is no default and `None` is rejected. `create_app_from_env(app_engine, governance_engine)` wires `GovernanceService` (`core/governance/application/governance_service.py`), the concrete `GovernancePort`: `IssueVerdict` + `EmergencyStatePort` + `CheckBudget`.

`SqlApprovalStore` is not part of it. A model call is L0 and the request has no field for an approval reference; if a verdict ever requires approval for a model call, the pipeline denies it (silence is not approval).

### 2. Two database engines

The gateway holds an `app` engine (model registry, `cost_ledger`) and a `governance` engine (policy, verdict, emergency state, budget, audit log). Spend is summed over `cost_ledger` with the `app` engine. No grant was added; ADR-0003 §5 role separation is unchanged.

### 3. Baseline policy

`SqlPolicyStore.load_policy()` was deny-all, which would deny every model call once governance became mandatory. It now returns one built-in rule, `model_call → L0`. Every other tool is unknown and therefore L4/deny. This rule is a code constant, not founder-managed policy, and is replaced when Git-backed policy storage is implemented.

An empty `policy_version` table makes admission fail (closed). Seeding it belongs to the Git-backed policy work.

### 4. Admission order

EmergencyState → Policy → Approval → Budget → Provider. Budget runs once, outside the retry loop. `BudgetExceededError` subclasses `GovernanceDeniedError`: a distinct type that every existing denial handler treats the same, never retried.

### 5. Worst-case cost

`core/model_router/domain/pricing.py`:

```
worst case = input_tokens × input price + output_tokens × output price
input_tokens  = min(tier context budget, model context_window)
output_tokens = min(request.max_tokens, model max_output_tokens), or the model's max_output_tokens when max_tokens is absent
```

**The §6.1 context budgets are not output caps.** Architecture `§6.1` lists "Context budget: Fast 4K, Reason 12K, Deep 30K tokens". Those are *context* (input) budgets. They are used here only for the input side (as 4,000 / 12,000 / 30,000). The output side uses the model's own `max_output_tokens` (8,192 and 32,768 for the seeded models), because a model can produce more output than its tier's context budget; using the context budget as an output ceiling would under-reserve and break "the worst-case cost is reserved before every model call" (business rules `§10`). The code is deliberately more conservative than a literal reading of `§6.1`.

The input side is an assumption: the gateway does not yet enforce the context budget, so a larger prompt costs more than was reserved. Input is priced without the cache discount.

### 6. Budget check

`CheckBudget` assesses each scope the call belongs to: usage = recorded spend + reserved worst case.

| Usage | Effect |
|---|---|
| ≥ 50% | `budget.threshold_50` audit event |
| ≥ 80% | `budget.threshold_80` audit event; `BudgetAlertPort.notify_founder()` |
| > 100% | `budget.exceeded` audit event; call blocked before the provider |

Exactly 100% is allowed. Each event is written once per scope and period (`append_once`); the audit subject is `budget:<scope>:<scope_id>[:<period>]`.

`notify_founder()` is implemented by `LoggingBudgetNotifier`, which only logs. No notification channel exists yet (TODO).

### 7. Scopes

| Scope | scope_id | Spend source | State |
|---|---|---|---|
| day | `global` | `cost_ledger.recorded_at` in the current UTC day | enforced |
| month | `global` | `cost_ledger.recorded_at` in the current UTC month | enforced |
| run | run id | `cost_ledger.run_id` | enforced when the request carries `run_id` |
| task, project, department | — | none | **not enforced** |

- day and month caps are recurring: one `budget` row with `scope_id = 'global'` applies to every period. Period boundaries are UTC.
- `ModelCallRequest.run_id` is optional. Without it the run scope is skipped and logged. Nothing passes it yet: the worker makes no model calls until the Agent Engine exists.
- `cost_ledger.run_id` is now written. A `run_id` that does not exist violates the FK; the charge is then recorded with `run_id = NULL` and an error is logged, so no charge is lost from day and month totals.
- task, project, department: the code path handles all six scopes, but `cost_ledger` carries only `run_id` and the request carries no ids for these scopes. `SqlSpendReader` returns "not attributable"; a cap on such a scope is skipped, with a `budget.scope_not_enforced` audit row and a WARNING. `task.project_id` and `task.department` exist since ADR-0004, so derivation through run → job → task is possible later; it needs the Project and Department schema and a grant on `run` (`TODO(orchestrator)`).

### 8. Streaming usage is recorded

`ExecutionPipeline.stream()` did not write to `cost_ledger`, so streamed calls were invisible to budgets. It now records one row per stream from the `UsageMetadata` event, or an error row.

### 9. Audit log writers are serialised

`SqlAuditLog.append()` takes `pg_advisory_xact_lock(key)` first; the key is the first 8 bytes of SHA-256(`"audit_log"`) as a signed 64-bit integer. `recorded_at` is `clock_timestamp()` taken after the lock is held, and the chain is read in `(recorded_at, id)` order, so row order follows lock order across processes and hosts rather than depending on each writer's clock.

## Known gap: budget reservation is not atomic (needs a reservation table)

**TODO — open correctness gap, left deliberately.** Business rules `§10` require the worst-case cost to be *reserved* before every model call. Today nothing is reserved durably: the check reads recorded spend, adds this call's worst case and compares with the cap. That is a check-then-act race. N concurrent calls can each read the same spend, each pass, and together exceed the cap by up to the sum of their worst cases. Global model concurrency (8, architecture `§6.1`) bounds N but is itself not enforced by the gateway yet.

The 100% stop is therefore a guarantee for sequential calls only. Closing the gap needs a reservation table: insert a hold in the same transaction that checks `spend + open holds` under a per-scope lock, and release or settle it when the ledger row is written. That is a schema change and was not made in this group.

## Other known limits

- **task, project and department caps are not enforced** (§7). When such a cap is found, one `budget.scope_not_enforced` row is written to the audit log (once per cap) and a WARNING is logged, so a founder who sets one has a durable record that it has no effect. Nothing rejects the cap when it is created: no code path creates budgets yet.
- The input side of the worst case is an assumption (§5).
- The provider's prepaid balance as a second hard limit (architecture `§10`) is not implemented.
- No runtime role can write `budget`; how the founder sets caps is not defined yet. Integration tests supply caps in memory.
- The gateway still has no process entry point or compose service; `create_app_from_env()` is called by nothing.
