# ADR-0008 — V1 application: Orchestrator, identity, founder API, memory and PWA

- **Status:** Implemented. Verified against PostgreSQL 16 locally (unit, integration and a full founder flow with real WebAuthn signatures from a software authenticator). Not verified: the Docker Compose stack on PostgreSQL 18 (needs `sudo`), a real model provider, a real browser and real passkey hardware.
- **Decided by:** Claude, under the founder's V1 brief ("choose the simplest safe solution; do not wait for routine approval")
- **Date:** 2026-11-20
- **Scope:** migrations 0033–0042; `core/identity`, `core/memory_engine`, `core/orchestrator`; founder and approval routes in the gateway; the founder API; the PWA (`apps/web`); worker wiring; compose changes.

## Context

After Phase 5 Group 4 the API served only health checks, nothing created work from a founder's goal, approvals could not be decided, budgets for task/project/department were not enforced, and there was no memory, identity or user interface. `docs/api-spec.md` left routes, schemas, the error format and SSE events as "design required"; this ADR records the designs chosen.

## Decisions

### 1. Packages and layers

```
orchestrator
agent_engine
workflow_engine
health | model_router | governance | task_queue | tool_registry | identity | memory_engine
contracts | foundation
```

Every new package has `domain → application → infrastructure` layering and a framework-free domain/application (import-linter: 32 contracts). The Orchestrator reaches models and approvals only through gateway ports; the API may not import gateway, governance, model-router or tool-registry code.

### 2. Founder identity (`core/identity`, migration 0039)

- WebAuthn passkeys (py_webauthn 3.0.1, BSD-3-Clause) with user verification required. Only credential id and public key are stored.
- Sessions: 256-bit token in an `HttpOnly; Secure; SameSite=Strict` cookie, only its SHA-256 stored; 8-hour lifetime. Scope `full` or `recovery` (15 minutes, may only register/revoke passkeys).
- CSRF: `X-CSRF-Token` = SHA-256 of a fixed prefix and the session token; the PWA keeps it in memory only. Every unsafe request must also carry an allowed `Origin`.
- First enrolment and break-glass recovery: `python -m apps.api.admin setup-code` on the server console prints a one-time recovery-scope token. Offline recovery codes (10, single use, hashes stored) open the same kind of session. Registering a passkey in a recovery session upgrades it to a full session.
- Step-up: the challenge is `SHA-256("aicos-step-up/v1" ‖ subject ‖ nonce)` and the row stores the subject. The verifier recomputes the subject from the action it is about to perform (`approval:<id>:<payload hash>`, `budget:<hash of scope, id, cap>`, `emergency:resume`, `passkey:add`, `passkey:revoke:<id>`, `recovery_codes:regenerate`); an assertion made for anything else is refused. Challenges are single-use and expire after 5 minutes.
- The last passkey cannot be revoked. Fewer than two passkeys is shown as a warning, not blocked.

### 3. Founder governance runs in the gateway, authenticated by the founder

The gateway is the only holder of the governance role, so approvals, budget caps, the emergency stop, the audit log and verdicts are served by new gateway routes under `/founder/*`. The API holds **no gateway credential**: it forwards the founder's own session token (`X-Founder-Session`), which the gateway checks against the session table. Approve, budget cap and resume additionally require a passkey assertion that the gateway verifies itself, so a compromised API can read but cannot approve, raise a cap or resume. Stopping needs no step-up (business-rules §9.4).

### 4. Plans are approved as L3 actions

`approve_plan` is an L3 rule in the baseline policy. The worker asks the gateway (`/internal/approval`, internal secret) to open an approval whose payload is the canonical plan (`plan_approval_payload`: project, specification hash, brief, requirements with kinds and quotes, tasks, budget envelope). The worker can read and consume approvals but never decide one. Consumption checks the payload hash again and is single-use; on consumption the budget envelope becomes the project's budget cap (one decision covers brief, plan and spending cap, business-rules §7 step 8). Plan approvals expire after three days and are reopened with the same payload.

### 5. The Orchestrator (`core/orchestrator`, runs in the worker)

- Founder commands are rows in `command`; the worker claims them (`processed_at` as a claim marker, re-claimable after 5 minutes) and applies them. Task ids created by a command are derived from the command id (uuid5), so a re-processed command finds its task.
- `new_project`/`amend_project` create an **analysis task** (`task.kind = 'analysis'`) owned by the Orchestrator agent; its job type is `plan_project`. The run asks the model for a JSON analysis (requirements with verbatim quotes, clarifications, brief, tasks, estimate), validates it (schema, keys, departments, dependency cycles, every task cites a requirement), and gives up to two corrections. A quote not found verbatim makes the requirement an `assumption`.
- Blocking clarifications → the analysis task is `blocked`. The founder's answer is recorded by the API as a **new SpecVersion** (previous text verbatim plus the question and answer) and the task is released (`blocked → ready`, `task.dispatch_seq` + 1 so the next job gets a new idempotency key).
- A plan → Report with the rendered plan as deliverable and its hash as evidence → task `in_review`. The founder's approval writes the analysis task's ReviewResult (sender `founder`); a rejection writes `changes_requested` with the founder's reason (sent as a note), which starts a revision round. Two rejected rounds escalate to `blocked`.
- Applying a plan is one transaction: plan `applied`, tasks (`kind = 'work'`, ids derived from plan id and task key) with requirement links and dependencies, a TaskAssignment record Orchestrator → department Manager naming the department's Specialist as assignee, project `in_progress`.
- Tasks become ready when their dependencies are accepted; finished work goes to a **review job** (`task_review`) of the department Manager (independent, higher tier). Accepted work is proposed as task-history memory. A project with every work task accepted or cancelled completes.
- Questions are tasks of kind `question` answered by the Orchestrator; the founder accepts the answer.
- Control commands (cancel, retry, note, accept, request changes, project pause/resume/cancel, department pause/resume) go through the task state machine. **New edge:** `failed → ready` on the founder's retry (`is_terminal` still treats `failed` as terminal for the runtime).

Manager-level decomposition into subtasks is not implemented: each planned task goes to the department's specialist under its manager.

### 6. Evidence for text work

There is no Runner, so no CI or test evidence exists. A Report may carry a `deliverable` (≤ 20 000 characters); the runtime records its SHA-256 as `artifact` evidence (`source = agent_run`, `reference = run:<id>`) before the record. This is the evidence a manager's acceptance requires.

### 7. Memory (`core/memory_engine`)

PostgreSQL full-text search (`simple` configuration) over `memory_entry`. Retrieval returns approved entries in the company, the agent's department and the task's project, plus the agent's own unreviewed notes in that project; restricted entries are never retrieved. The API stores each SpecVersion as approved `project_specification` memory (superseding the previous one). Accepted work is stored as `proposed` task history; only the founder's review approves it. Company policy cannot be written through memory (it belongs in Git). Founder-written department knowledge is approved by authorship; a lesson must cite `evidence:`, `record:` or `task:`.

### 8. Budgets

`SqlRunScopeResolver` maps a run to its task, project and department, so model calls now reserve against all six scopes, and spend is summed through `cost_ledger.run_id → run → job → task`.

### 9. Events and live updates

`event` rows are written in the same transaction as task transitions, plan, project and command changes. The API streams them over SSE (`GET /api/events/stream`): one `data:` JSON message per event (`{id, type, subject, payload, created_at}`), `id:` set to the event id, resume through `Last-Event-ID`, 2-second polling of the table, session re-checked every 30 seconds. The PWA falls back to a 30-second refresh after three stream errors.

### 10. Error format

`{"error": <code>, "detail": <text>, "request_id": <id>}` with the status mapping in `core/contracts/errors.py`. Every response carries `X-Request-ID`.

### 11. Edge security in the API

Strict CSP (`default-src 'self'`, no inline script or style), `X-Frame-Options: DENY`, `no-store` on API responses, HSTS, and an in-process sliding-window rate limit per client and bucket (auth 20/min, writes 60/min, reads 600/min, streams 30/min).

### 12. The PWA (`apps/web`)

Static ES modules served by the API from the same origin; no build step and no third-party code. Screens: Today, Inbox, Approval detail, Projects (overview, spec with versions and diff, requirement ledger, tasks, evidence, cost, timeline), Task (records, evidence, runs with redacted step trace, actions), Command (new project with Markdown import and draft autosave, question, history), Company (departments with pause, read-only agent definitions), Budget & usage, Audit (chain integrity, log search, verdicts, policy and tools), Memory, System, Settings (passkeys, recovery codes, sessions). The emergency stop is in the top bar of every screen. A service worker caches the shell only; actions are never queued offline.

### 13. Deployment

The gateway now always runs (no `agents` profile) and starts without a provider key; model calls then fail with `503 provider_not_configured`. The worker stays opt-in (`--profile worker`) so that the integration tests do not race it, and defaults to `WORKER_EXECUTOR=agent`.

## Known limits

- **No Runner, no code execution, no GitHub, no deploys, no publishing.** Engineering tasks can produce text (plans, reviews, specifications), not tested code. Completion criteria that need CI evidence (business-rules §8) cannot be met for code.
- ~~Web Push is not implemented~~ — implemented overnight (C below); quiet hours and the daily digest still do not exist.
- **Shared internal secret** (ADR-0007) is unchanged for worker → gateway calls.
- **Rate limits are per process.** Running more than one API process needs a shared store.
- **Founder-session forwarding** means the gateway trusts any holder of a valid founder session token for read-only governance views; the API sees that cookie anyway.
- **No Release, Artifact storage, Schedule, Initiative Engine, Evaluation Engine, agent pause or agent version activation flow.** Department pause exists; per-agent pause does not.
- **Priority control command** is not supported (no priority field).
- **Attachments** on commands are not supported; Markdown import is.
- **Budget reservations** are still not persisted (ADR-0005).
- **Status questions** go to the Orchestrator model rather than being answered from records.
- **Single API process, single founder** by design.

## Overnight work, 2026-11-20/21 (unattended)

The founder authorised an unattended run: one commit per sub-task, no push, decisions recorded here.
No VPS, Tailscale, HTTPS origin or GitHub App exists yet, so nothing below was verified live; test
doubles exist only inside the test suite.

### A. DeepSeek tool format (closes the ADR-0007 limit)
- Tool definitions go out as OpenAI-compatible function tools `{"type": "function", "function": {name, description, parameters}}`; a tool with no declared parameters gets `{"type": "object", "properties": {}}` because function tools need an object schema.
- The response's `model_id` is now the selected model's id; it was the request's (empty when the tier chose the model).
- Verified: request bodies on a scripted transport, and the Agent Engine's full tool loop (assistant `tool_calls`, `tool` reply with `tool_call_id`) through the real adapter. Not verified against the live API.

### B. Configurable WebAuthn relying party
- The RP id and origins were already read from `WEBAUTHN_RP_ID` / `WEBAUTHN_ORIGINS` (no host name in code; compose only defaults to `localhost`).
- Added start-up validation: the RP id is a bare host name; each origin is `scheme://host[:port]`, belongs to the RP id (equal or a subdomain), and uses https unless the host is `localhost`. A misconfigured API or gateway now fails at start instead of at the first passkey prompt.
- `admin setup-code` also prints the address to open, since passkeys work only there.
- Tests: registration and sign-in on a `*.ts.net`, a `localhost` and a subdomain origin; a localhost passkey fails on the new RP; the same key with a different origin is refused; misconfigurations fail. The software authenticator moved to `tests/softauthn.py`. No live device test (no Tailscale yet).

### C. Web Push on the real event sources
- **Library:** `http-ece 1.2.1` (MIT) for RFC 8291 encryption; VAPID (RFC 8292) is an ES256 JWT signed with `cryptography` (already present); delivery uses `httpx`. **Rejected:** `pywebpush 2.5.0` and `py-vapid 1.9.6` are MPL-2.0, which `scripts/check_licenses.py` treats as copyleft needing a founder decision, and `pywebpush` would add `aiohttp` and `requests`.
- **Where the key lives:** `VAPID_PRIVATE_KEY` only in the gateway's environment (architecture §4.3). Without it push is off and everything else runs. `python -m apps.gateway.admin vapid-keys` generates one; the public key is derived and served by the gateway.
- **Hooks (no invented sources):**
  - approval — `RequestApproval` gained an optional `ApprovalNotifierPort`; it fires after the request is stored.
  - blocked — `SubmitRecord` gained an optional `TaskNotifierPort`; it fires after a Blocked record moves the task to `blocked`, and when a ReviewResult escalates to `blocked` after two revision rounds.
  - budget — the gateway's `BudgetAlertPort` adapter: `CheckBudget` calls it right after writing the `budget.threshold_80`/`_100` audit event, once per scope and period.
  - health — `HealthWatch` runs the Phase 1 `CheckReadiness`/`SqlDatabaseProbe` every 5 s in the gateway and alerts on a change (down and recovered).
  - completion — the same `TaskNotifierPort`, when a ReviewResult moves a task to `accepted`.
- **Outbox:** approval, blocked, budget and completion are written to `notification` (migration 0043, `dedupe_key` unique) at the moment they happen and delivered by a 5-second gateway loop. A write failure is logged and never blocks the action. Health alerts bypass the table and use the last known subscriptions held in memory, because they must go out when the database is down.
- **Subscriptions:** `push_subscription`, managed through the API, per-device categories. Endpoints must be a browser push service (FCM, Mozilla, Apple, Windows) — the gateway never calls a host the founder's browser did not get from its vendor. 404/410 revoke; five consecutive failures revoke; 429/5xx retry up to five times; notifications expire after 24 hours.
- **PWA:** service worker `push` and `notificationclick` (opens the in-app route); Settings → Notifications asks permission only from a button, shows the iPhone "Add to Home Screen" requirement and stays disabled on iOS outside the installed app or on http.
- **Verified:** encryption decrypted with the receiver's key, VAPID signature verified, status handling, each of the five sources firing against PostgreSQL, delivery to a scripted push service. **Not verified:** delivery through a real push service to a real browser (no HTTPS origin yet) — TODO once Tailscale is set up.

### D. Scoped credentials for company and product accounts
- **Package `core/credentials`** with an import contract: the API, worker, Orchestrator, Agent Engine, Workflow Engine and task queue may not import it. Only the gateway composes it.
- **Model:** a credential has a `kind` (`github_app`, `email_sender`, `hosting_api`; each kind declares its required fields, so new kinds are one table entry), an `account` name, an `owner` that is `company` or `product` (personal is refused — §4.3 and business-rules §9.2), and `scopes` such as `repo:acme/site`, `domain:shop.example`, `site:landing` (`*` allows all).
- **Use, not access:** `CredentialVault.use(kind, account, scope, purpose, operation)` runs one operation with the secrets for one permitted scope; nothing returns a credential. Secrets are wrapped so `repr`/`str`/logs show `***`. Each use is written to the hash-chained audit log (`credential.used`) before it runs.
- **Storage:** one JSON file (`AICOS_CREDENTIALS_FILE`, default `/run/aicos/credentials.json`), `*_file` fields read from files beside it (multi-line keys), all required to be `chmod 600`; the directory is mounted read-only into the gateway only (`./secrets`, git-ignored). A missing file means no account is connected. An environment-variable store was not chosen: multi-line keys and per-credential scopes fit a file better, and compose would otherwise expose every secret to `docker inspect` on the gateway.
- **Founder view:** `GET /founder/credentials` → `GET /api/credentials` → System screen; kinds, owners, scopes and field names only.
- **Verified:** validation, scope enforcement, redaction, file permission and path checks, audit, and that the API endpoint never returns a value. No real credential exists yet.

### E. Runner request protocol (gateway side)
- **Keys:** Ed25519 (`cryptography`). `python -m apps.gateway.admin runner-keys` prints `RUNNER_SIGNING_KEY` (gateway only) and `RUNNER_VERIFY_KEY` (Runner host only), matching the §4.3 table. Ed25519 over HMAC because the Runner is assumed compromised (§4.2): with a shared secret it could forge requests to other runners; with a public key it can only verify.
- **Signed string:** `aicos-runner/v1 \n METHOD \n path \n unix-timestamp \n nonce \n sha256(body)`, sent as `X-AICOS-Key-Id/-Timestamp/-Nonce/-Signature`. The key id allows rotation (several public keys at once).
- **Verifier:** known key, valid signature (checked first, so unsigned traffic cannot fill the nonce cache), timestamp within ±60 s, nonce unseen in the window; a full nonce cache refuses rather than forgets.
- **Responses are not signed:** the Runner holds no private key. Its results are untrusted data; the gateway validates them against `core/contracts/runner.py` (request id echo, size limits, no unknown fields).
- **Client:** `apps/gateway/execution/runner_client.py`. **Not wired** into the gateway's routes, the worker or compose; production use is forbidden until the Runner is on its own host. The mock Runner (`tests/support/mock_runner.py`) uses the real verifier and exists only in the test suite.
- **Verified:** accepted signed request; refused unknown key, tampered body, other path, replay, ±61 s skew, missing headers, mismatched response; unreachable Runner is transient.

### F. `apps/runner` sandbox mechanics (local, test-only)
- **PRODUCTION USE IS FORBIDDEN UNTIL THE RUNNER IS DEPLOYED ON ITS OWN HOST (§4.2).** The service refuses to start unless `AICOS_RUNNER_ISOLATED_HOST=1`, no control-plane secret or database variable is in its environment, and Docker is rootless (a rootful socket needs an explicit `AICOS_RUNNER_ROOTFUL_DOCKER=1`). These checks catch mistakes; they cannot prove isolation — that is the deployment (separate machine, no route to PostgreSQL, no egress).
- **Sandbox (`docker run`):** `--rm`, `--network none`, `--read-only`, `--user 65534:65534`, `--cap-drop ALL`, `--security-opt no-new-privileges`, `--pids-limit`, `--memory` = `--memory-swap`, `--cpus`, `nofile` ulimit, `/tmp` as a size-limited `noexec` tmpfs, a per-run workspace bind-mounted at `/workspace`; never the Docker socket, never `--privileged`. Wall-clock timeout kills the container by name. Images must be on the Runner's allow-list (`RUNNER_IMAGES`).
- **Workspace:** created per run on the Runner host and deleted afterwards. Input paths must be plain relative paths (checked on the raw string). Collected files: regular files inside the workspace only — symlinks and anything resolving outside are skipped; sizes and stdout/stderr are bounded. Disk use of the bind mount is bounded only by the host (a tmpfs workspace cannot be filled before start); noted for the deployment.
- **Service (`apps/runner/server.py`):** one endpoint `POST /v1/runs`, signed requests only (E), no docs. Not in compose; nothing calls it.
- **Import contract:** `apps.runner` may not import SQLAlchemy, Psycopg, httpx, `core.foundation` or any control-plane package.
- **Verified:** the exact docker arguments, image allow-list, path rules, timeout kill, symlink refusal, cleanup, the start guard, signed/unsigned requests. **Not verified:** real containers — Docker was not reachable without `sudo`. Four live tests (non-root uid, no network, read-only root, wall-clock limit) run with `AICOS_TEST_DOCKER=1`.

### G. Code tools (test-only)
- `write_file`, `read_file`, `run_tests` (`core/tool_registry/domain/code_tools.py`), all L0 (business-rules §9.2: sandbox-local work). **Not registered:** `BUILTIN_TOOLS` and the baseline policy are unchanged; neither the gateway nor the worker imports them (a test asserts this).
- `run_tests` takes a **profile name**, never a command: the gateway maps it to a fixed image and argument list. Paths are plain relative paths (schema pattern: no absolute, `..`, `.` or empty segments). The result returned to the model is bounded and labelled as data.
- **Workspace:** a `TaskWorkspacePort`; only an in-memory implementation exists, in the test suite. Durable storage belongs to the project workspace volume on the Runner host (§4.2) and is not built.
- **Test evidence write path:** decided below ("Decision: sandbox and CI results as evidence"); not built until the Runner host exists.
- **Verified end to end in tests:** an Agent Engine run writes two files and calls `run_tests` through the real `ToolDispatcher` (governance verdicts, requested-tools check, schemas) and the signed `RunnerClient` to the mock Runner, then reports; policy denial and unrequested tools are refused and recorded; bad paths, extra arguments and unknown profiles never reach the Runner.

### H. GitHub delivery (no App registered; fully mocked)
- **Package `core/delivery`:** rules in the domain, GitHub behind `SourceControlPort`, review facts behind `ReviewFactsPort`, approvals behind `ApprovalConsumerPort`.
- **L1 — branch, commit, pull request (`ProposeChange`):** agents write only to `aicos/<task>-<slug>` branches, never the default branch; one commit through the Git Data API (blobs in a tree on the parent, ref moved with `force: false`); re-running reuses the branch and the open pull request. Paths cannot leave the repository or touch `.git/`.
- **L2 — merge (`MergeReviewedChange`):** requires the Workflow Engine's records — the task `accepted` with an applied `approved` ReviewResult whose sender is not a Report author (`SqlReviewFacts`) — and CI check runs on the pull request's exact head commit, all successful/neutral/skipped. The merge call carries that head SHA, so a push after the review makes GitHub refuse it (409).
- **L3 — production deploy (`DeployApprovedCommit`):** the founder approves the canonical payload `{action: deploy_production, repository, commit (full SHA), version, environment: production}`; the deploy consumes that approval (single use, payload hash, expiry — the Phase 3 `ConsumeApproval`) and creates a GitHub Deployment whose `ref` is that exact SHA. Staging is L2 and is not built here.
- **GitHub App client (`GitHubAppClient`):** App JWT (RS256, ≤10 min, `iss` = App id) → installation token requested for the single repository, cached until 5 minutes before expiry; credentials come from `CredentialVault.use` with scope `repo:owner/name`, so each token mint is audited.
- **Not wired:** neither the gateway nor any agent tool calls it; `deploy_production` and the GitHub actions are not in the baseline policy. Wiring needs the founder's GitHub App and policy entries (`open_pull_request` L1, `merge_pull_request` L2, `deploy_production` L3).
- **Verified against a mock GitHub that checks the JWT signature and the token:** L1 flow and idempotency, default-branch protection, repository scoping of the credential, every L2 refusal (same author, no review, red/pending/missing CI, head moved), L3 exact-commit deploy, single use, other commit/version refused, pending and expired approvals refused. `SqlReviewFacts` is tested against PostgreSQL. No live GitHub call was made.

### Also fixed overnight
- `RecordAcceptedWork` could be starved by accepted tasks without a project (commit `9dde6ac`); found by re-running the suite after a migration downgrade/upgrade cycle.

### Overnight status

| Sub-task | Status | Commit |
|---|---|---|
| (baseline) V1 application, already verified by the founder in Docker | committed | `df974a4` |
| A. DeepSeek tool format | done; live API not exercised | `43f2802` |
| B. WebAuthn RP configuration | done; no live device (no Tailscale) | `c877e1a` |
| C. Web Push, five categories | done; real browser delivery not verified (no HTTPS origin) | `8d7da19` |
| D. Scoped credentials | done; no real credential | `9f21484` |
| E. Runner protocol (gateway side) | done; mock Runner in tests only | `9cb74e3` |
| F. `apps/runner` sandbox | done; real containers not run (no Docker without sudo); production forbidden until own host | `2aa4831` |
| G. Code tools | done; wired only in tests | `d48a41f` |
| H. GitHub delivery | done; mocked, not wired | `1b29f19` |
| fix: task history starvation | done | `9dde6ac` |

Nothing was blocked on an irreversible or ambiguous decision. Push was not done.

### Morning (Sabah için)

**Founder's three actions** (nothing tonight could do or simulate them):
1. **Buy the Runner VPS** (separate host, §4.2). Then: rootless Docker, `AICOS_RUNNER_ISOLATED_HOST=1`, `RUNNER_VERIFY_KEY` from `docker compose exec gateway python -m apps.gateway.admin runner-keys` (the private half goes into the gateway's `.env`), `RUNNER_IMAGES`, no route to PostgreSQL, egress closed. Run the live sandbox tests there with `AICOS_TEST_DOCKER=1`.
2. **Install Tailscale** on the server and the phone; enable MagicDNS and HTTPS; `sudo tailscale serve --bg 8000`; set `WEBAUTHN_RP_ID`/`WEBAUTHN_ORIGINS` to the `*.ts.net` address; re-enrol passkeys with a setup code; generate `VAPID_PRIVATE_KEY`; enable notifications on each device (iPhone: from the Home Screen app).
3. **Register the GitHub App** on github.com (repository contents, pull requests, checks read, deployments; installed on the chosen repositories only), put its id, installation id and private key into `./secrets/credentials.json` (`chmod 600`, `chown 10001`).

**Before relying on tonight's work** (needs `sudo`):
- `sudo docker compose --profile worker up -d --build --wait` (dependencies changed: `http-ece`; the gateway now mounts `./secrets`).
- Stop the worker, then `sudo docker compose exec -T api pytest -q -p no:cacheprovider tests/integration` and `scripts/verify-phase1.sh` on PostgreSQL 18.

**Decisions waiting for the founder** (none blocked a commit):
- Policy entries to wire Runner and GitHub once live: `write_file`/`read_file`/`run_tests` L0, `open_pull_request` L1, `merge_pull_request` L2, `deploy_production` L3 — a governance change, the founder's call (business-rules §9.4).
- ~~Where sandbox test results become `test` evidence~~ — decided 2026-11-28, see below.
- ~~Merge and push~~ — done 2026-11-28 after the founder's PG18 run passed.

## Decision: sandbox and CI results as evidence (2026-11-28)

The founder delegated this choice. Business-rules §7 (step 13) requires test and CI results to come from system records, not agent summaries; data-model §Evidence says Evidence is immutable and "written by the evidence collector, with its source recorded".

**Decision:** the gateway is the evidence collector for results it observes itself — Runner runs (`run_tests`) and GitHub check runs (L2 merge). It writes them through a dedicated database role, `evidence_writer`, with `INSERT` on `evidence` only (no `SELECT`, `UPDATE` or `DELETE`, nothing else), on its own engine — the same separation the gateway already uses for the `governance` role.

- **Fields come from the gateway, never from the model:** `kind = test` (or `ci_run`), `source = runner:<runner key id>` (or `github:<owner/name>`), `reference = run:<request id>` (or the check-suite URL at the head SHA), `exit_code` from the validated Runner response, `hash` = SHA-256 of the bounded stdout/stderr plus collected-file hashes. The tool result the model sees is a copy; the evidence row is written before it is returned.
- **Written before the result reaches the agent**, so a run the model later misreports still has its true record.
- **Runner output stays untrusted data:** the row records what the Runner returned (§4.2 assumes the Runner may be compromised); it proves "the Runner reported exit 0 for this request", which is what a reviewer weighs. Signing Runner responses is not added, since the Runner holds no private key by design (E).

**Rejected:**
- *Grant `INSERT` on `evidence` to the gateway's `app` role* — widens the role every request path uses; a bug anywhere in the gateway could write evidence.
- *Return the result to the worker and let it write evidence* (it already has `INSERT`) — the result would pass through the agent run's process and code path before becoming a record; the worker would be recording what it was told, not what it observed.

**Build when the Runner host exists:** migration creating `evidence_writer` (login role, password in the gateway's environment only), `SqlEvidenceWriter` adapter in the gateway, write in the `run_tests` path and the L2 CI check, and tests that the role cannot read or change evidence and that a model-supplied argument never reaches a field. Until then nothing writes `test` evidence and code tasks cannot meet §8 completion.
