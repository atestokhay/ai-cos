# AI-COS

[![Python 3.12](https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![Docker Compose](https://img.shields.io/badge/docker-compose-2496ED?logo=docker&logoColor=white)](compose.yaml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

**AI-COS is a self-hosted AI company operating system for a solo founder.** You describe a goal; the Orchestrator turns it into requirements, questions and a plan; you approve the plan with a passkey; department agents do the work and their managers review it — every model and tool call passing through a governed gateway, every cost recorded and capped, every important action approved by you.

> **Status: V1 application implemented; not production-hardened.** The control plane (API + PWA, gateway, worker, PostgreSQL) runs end to end. There is **no Runner in production**: agents produce text work (plans, analyses, copy, reviews), never executed or deployed code. Web Push is implemented but not yet verified on a real device. See [Known limits](#known-limits-and-external-setup) and [ADR-0008](docs/adr/0008-v1-application.md).

## Run AI-COS

You need Docker Engine with the Compose plugin. The daemon does not start automatically; start it with `sudo systemctl start docker.service`. If your user is not in the `docker` group, prefix `docker` commands with `sudo`.

**1. Clone the repository**

```bash
git clone https://github.com/atestokhay/ai-cos.git
cd ai-cos
```

**2. Create `.env`**

```bash
cp .env.example .env && chmod 600 .env
for v in POSTGRES_PASSWORD MIGRATOR_DB_PASSWORD APP_DB_PASSWORD GOVERNANCE_DB_PASSWORD WORKER_DB_PASSWORD INTERNAL_SECRET; do
  sed -i "s/^$v=.*/$v=$(openssl rand -hex 32)/" .env
done
```

Then set `DEEPSEEK_API_KEY` (read only by the gateway). Without it everything runs except agent work: model calls fail with `provider_not_configured`. Assess the provider's data location, retention and training terms before sending it any project data (architecture §5.1).

**3. Start the stack**

```bash
sudo docker compose --profile worker up -d --build --wait
curl http://127.0.0.1:8000/health/ready    # {"status":"ok"}
```

This starts PostgreSQL, the migrations, the gateway (no published port), the API with the PWA on `127.0.0.1:8000`, and the worker. Stop with `sudo docker compose --profile worker down`. **`down -v` permanently deletes the database.**

**4. Enrol your passkeys**

```bash
sudo docker compose exec api python -m apps.api.admin setup-code "Your Name"
```

Open <http://localhost:8000> in Chrome, Edge or Firefox, enter the code, and create a passkey. Then in **Settings** add a second passkey (another device or a security key) and generate offline recovery codes. The setup code is also the break-glass recovery if every passkey and recovery code is lost; it needs shell access to the server.

**Using a phone.** Passkeys are bound to one site and need HTTPS (only `localhost` is exempt). The simplest private route is Tailscale: install it on the server and the phone, enable MagicDNS and HTTPS certificates in the Tailscale admin console, run `sudo tailscale serve --bg 8000`, then set `WEBAUTHN_RP_ID=<machine>.<tailnet>.ts.net` and `WEBAUTHN_ORIGINS=https://<machine>.<tailnet>.ts.net` in `.env` and restart. A domain with a TLS reverse proxy works the same way. Passkeys registered on another address do not work on the new one: issue a new setup code, register again on the new address, then revoke the old passkeys in Settings. The API and the gateway refuse to start if the origin does not belong to the RP id or uses http off `localhost`. Install the PWA from the browser menu.

**Notifications.** Push needs the HTTPS address above. Generate a VAPID key with `sudo docker compose exec gateway python -m apps.gateway.admin vapid-keys`, put the printed `VAPID_PRIVATE_KEY` line in `.env`, restart, then use **Settings → Notifications → Enable on this device** on each device. On iPhone and iPad, first add AI-COS to the Home Screen (Share → Add to Home Screen) and enable notifications from the installed app (iOS 16.4+). Categories: approvals, blocked escalations, budget thresholds, health alerts, completions.

**Connected accounts.** Company and product account credentials (a GitHub App, an e-mail sending service, a hosting API) live only in the gateway: put a `credentials.json` (format in `core/credentials/infrastructure/file_source.py`) and any key files in `./secrets/`, `chmod 600` them and `sudo chown 10001` them (the gateway's user), then restart the gateway. Each credential names its owner (`company` or a `product`) and the scopes it may be used for; personal accounts are refused. Every use is written to the audit log. **System → Connected accounts** lists them without values.

## Using it

1. **Command → New project**: name and specification (typed or imported from Markdown). The text is stored verbatim as SpecVersion 1 with its SHA-256.
2. The Orchestrator analyses it. Ambiguities arrive in the **Inbox** as questions; each answer becomes a new SpecVersion.
3. The plan arrives in the **Inbox** as an approval: requirements (quoted from your text, or flagged as assumptions), tasks per department, dependencies and a spending cap. **Approve with passkey** binds your signature to that exact payload; **Reject** with a reason makes the Orchestrator revise it (two rounds, then it escalates).
4. Tasks go to the department specialists; each finished task is reviewed by its department manager against the acceptance criteria and the recorded deliverable. Follow it on **Projects** and the task trace; cancel, retry, add notes, accept or request changes.
5. **Budget & usage** shows spend per scope and lets you set caps (passkey). **Audit** shows the hash-chained audit log, verdicts and the permitted tools. **Emergency stop** is in the top bar of every screen.

## Why it is built this way

**The gateway is the only privileged process.** It alone holds the provider key and the `governance` database role. The worker reaches it with an internal secret for model calls, tools and opening/consuming approvals; the API holds no gateway credential at all and forwards the founder's own session, while approvals, budget caps and resume need a passkey assertion the gateway verifies itself.

**PostgreSQL least privilege.** Four roles: `migrator` (DDL), `app` (API: identity, commands, projects, read models), `worker` (queue, records, Orchestrator writes), `governance` (gateway only: policy, verdicts, approvals, budgets, emergency state, audit log). Specifications, records, evidence and agent definitions are insert-only for every runtime role. Integration tests assert the refusals (SQLSTATE `42501`).

**Layer boundaries enforced by tests.** 32 import-linter contracts: `core` never imports `apps`; every core package is layered `domain → application → infrastructure`, with framework-free domain and application layers; the Agent Engine and Orchestrator reach models, tools and approvals only through gateway ports; the API cannot import gateway, governance or model-router code.

**Governance is code, not an LLM.** Deny by default: an unknown tool is L4. Approvals are single-use, expiring and bound to the SHA-256 of a canonical payload; the risk summary is generated by code. Model output is data: it becomes a record only if it validates.

## Architecture

```mermaid
flowchart LR
    PWA[PWA<br/>apps/web] -- cookie session, CSRF --> API[API<br/>apps/api]
    API -- founder session +<br/>passkey assertions --> GW[Gateway<br/>apps/gateway]
    API --> DB[(PostgreSQL)]
    W[Worker<br/>Orchestrator + Agent Engine] -- internal secret --> GW
    W --> DB
    GW -- governance role --> DB
    GW -- provider key --> P[(Model provider)]
```

| Path | Responsibility |
|---|---|
| `apps/web` | PWA: Today, Inbox, approvals, projects, task trace, command, company, budget, audit, memory, settings |
| `apps/api` | Passkey auth and sessions, commands, read models, SSE, governance proxy; security headers, CSRF, rate limits |
| `apps/gateway` | Governance admission, model routing, tools, founder governance routes, approval requests from the worker |
| `apps/worker` | Job claim with lease and heartbeat; runs the Orchestrator's steps, analyses, agent and review runs |
| `core/orchestrator` | Commands, specification analysis, plan approval and application, review dispatch, completion |
| `core/agent_engine` | Agent definitions, bounded context with memory, model/tool loop, output validation |
| `core/workflow_engine` | Task state machine, records, evidence, dependency gate, dispatch, job sync |
| `core/task_queue` | PostgreSQL job queue: lease, fencing, steps, retries, emergency stop |
| `core/governance` | Policy, verdicts, approvals, budgets, emergency state, hash-chained audit log |
| `core/identity` | Passkeys, sessions, step-up challenges, recovery codes |
| `core/memory_engine` | Sourced memory with full-text retrieval and review |
| `core/model_router`, `core/tool_registry` | Tier routing and cost; typed tool definitions |
| `core/contracts`, `core/foundation` | Cross-boundary DTOs (including the API error format); settings, engines, ids |

**Approval lifecycle**

```mermaid
stateDiagram-v2
    [*] --> pending : RequestApproval\n(payload_hash, risk_summary)

    pending --> approved : founder approves
    pending --> rejected : founder rejects
    pending --> expired : ExpireApprovals sweep\nbefore approval

    approved --> consumed : ConsumeApproval\n· status = approved\n· not expired\n· payload_hash matches\n· consumed_time IS NULL\n· atomic UPDATE rowcount = 1
    approved --> rejected : RejectApproval
    approved --> expired : ExpireApprovals sweep\nbefore consumption

    consumed --> [*]
    rejected --> [*]
    expired --> [*]
```

**Stack:** Python 3.12, FastAPI, SQLAlchemy Core, Psycopg 3, Alembic, PostgreSQL 18, py_webauthn, Docker Compose; the PWA is dependency-free ES modules. See [ADR-0001](docs/adr/0001-phase1-foundation.md) and [ADR-0008](docs/adr/0008-v1-application.md).

## Known limits and external setup

AI-COS is an engineering prototype and must not be treated as production-ready.

- **Runner and GitHub are built but not live.** The signed Runner protocol, the sandbox and the GitHub delivery rules (L1 PR, L2 merge after independent review and green CI, L3 deploy of the exact approved commit) exist and are tested against mocks only; nothing in the running system calls them until the Runner has its own host and a GitHub App is registered. No code is executed in production; engineering work yields text.
- **Model provider:** DeepSeek is the only adapter; it has not been exercised against the live API in this repository. Tool definitions may need the OpenAI-compatible `{"type": "function"}` wrapper (ADR-0007).
- **Web Push is implemented but not verified with a real browser** (it needs an HTTPS origin). Quiet hours and the daily digest are not implemented.
- **HTTPS and a domain** are needed for passkeys on a phone (reverse proxy, see above).
- **Backups** are not automated: use `pg_dump` as the `postgres` user and test a restore.
- Rate limits are per API process; run one API process. Budget reservations are not persisted (concurrent calls can overshoot a cap slightly).
- Policy comes from a built-in baseline (`model_call`, `read_task_history` at L0, `approve_plan` at L3); Git-backed policy is not implemented.
- Not built: Initiative and Evaluation engines, releases, artifact storage, schedules, per-agent pause, agent-version activation, command attachments, priority control.
- There is no CI; test results come from local runs.

## Tests

```bash
python3 -m venv .tools/uv && .tools/uv/bin/pip install uv==0.13.6
.tools/uv/bin/uv sync --frozen

.venv/bin/pytest                             # unit tests
.venv/bin/lint-imports --no-cache            # import-boundary contracts
.venv/bin/python scripts/check_licenses.py  # dependency licenses
scripts/check_secrets.sh                    # pattern-based secret check
```

Integration tests run against PostgreSQL with the real roles (stop the worker first, it would race them):

```bash
sudo docker compose up -d --build --wait
sudo docker compose exec -T api pytest -q -p no:cacheprovider tests/integration
```

`tests/integration/test_v1_flow.py` drives the whole founder flow through the real API, gateway and worker code in one process: passkey enrolment with a software authenticator producing real WebAuthn signatures, a new project, analysis, a payload-bound plan approval, specialist work, manager review and completion, plus clarification, rejection, budget, emergency-stop and privilege cases. Only the model provider is scripted.

`scripts/verify-phase1.sh` is the isolated infrastructure acceptance test (needs `sudo`; exit `0` pass, `1` fail, `2` unverified).

## Migrations

Migrations run in the `migrate` service as the `migrator` role; no application process can run them.

```bash
sudo docker compose run --rm migrate alembic current
sudo docker compose run --rm migrate alembic upgrade head
sudo docker compose run --rm migrate alembic downgrade -1
```

The chain runs `0001` → `0042`; every migration has a downgrade.

<details>
<summary>Running the Docker daemon manually with systemd</summary>

To keep the daemon from starting at boot:

```bash
sudo systemctl disable --now docker.service docker.socket containerd.service
systemctl is-enabled docker.service docker.socket containerd.service  # each should print "disabled"

sudo systemctl start docker.service                                   # start
sudo systemctl stop docker.service docker.socket containerd.service   # stop completely
systemctl is-active docker.service docker.socket containerd.service   # status
```

- `docker.service` depends on `docker.socket` and `containerd.service`, so starting it brings up both.
- If only `docker.service` is stopped, `docker.socket` stays active and the next `sudo docker` command restarts the daemon.
- The socket is `root:docker 0660`, so a user outside the `docker` group cannot trigger this without `sudo`.
- The package preset for these units is `enabled`, so re-check `is-enabled` after package upgrades.

</details>

## Documentation

| Document | Contents |
|---|---|
| [docs/architecture-and-requirements.md](docs/architecture-and-requirements.md) | Target architecture, trust boundaries and requirements, with implementation status |
| [docs/data-model.md](docs/data-model.md) | Conceptual data model |
| [docs/business-rules.md](docs/business-rules.md) | Workflows, permissions, governance and approval rules |
| [docs/api-spec.md](docs/api-spec.md) | API requirements and the implemented V1 interface |
| [docs/adr/](docs/adr) | Decisions per phase; [ADR-0008](docs/adr/0008-v1-application.md) covers the V1 application |
| [CLAUDE.md](CLAUDE.md) | Working rules for Claude Code, which is used in this project's development |

## License

This project's own code and documentation are under the [MIT License](LICENSE). Third-party dependencies keep their own licenses and are not relicensed by it; `scripts/check_licenses.py` reports them, and [ADR-0001](docs/adr/0001-phase1-foundation.md) records the non-permissive ones.
