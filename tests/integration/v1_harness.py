"""Shared harness for the V1 end-to-end tests: a software passkey, a scripted
model provider, and the API, gateway and worker wired as in production but in
one process. Only the provider is simulated; the database, roles, governance,
WebAuthn verification and HTTP boundaries are real."""

import base64
import hashlib
import json
import os
import struct
import uuid
from collections.abc import Callable
from typing import Any

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from sqlalchemy import URL, Engine, create_engine
from webauthn.helpers import encode_cbor

from apps.gateway.adapters.base import BaseProviderAdapter
from apps.gateway.execution.pipeline import ExecutionPipeline
from apps.gateway.main import (
    build_founder_governance,
    build_governance,
    build_tool_dispatcher,
    create_app as create_gateway,
)
from apps.worker.executor import AgentExecutor
from apps.worker.loop import WorkerLoop
from core.agent_engine.application.run_agent import RunAgent
from core.agent_engine.infrastructure.http_gateway import HttpGatewayClient
from core.agent_engine.infrastructure.sql_agents import SqlAgentStore
from core.contracts.model_router import ModelCallResponse, UsageSummary
from core.foundation.config import WebAuthnSettings
from core.governance.infrastructure.sql_governance import SqlRunScopeResolver
from core.memory_engine.application.use_cases import RecordMemory, RetrieveContext
from core.memory_engine.infrastructure.sql_memory import SqlMemoryStore
from core.model_router.application.track_usage import TrackUsage
from core.model_router.infrastructure.sql_registry import SqlModelRegistry
from core.model_router.infrastructure.sql_usage import SqlUsageStore
from core.orchestrator.application.analysis import RunAnalysis
from core.orchestrator.application.commands import ProcessCommands
from core.orchestrator.application.plans import ResolvePlans
from core.orchestrator.application.progress import (
    CompleteProjects,
    DispatchReviews,
    PromoteReadyTasks,
    RecordAcceptedWork,
)
from core.orchestrator.infrastructure.http_approvals import HttpApprovalGateway
from core.orchestrator.infrastructure.review_jobs import QueueReviewJobs
from core.orchestrator.infrastructure.sql_orchestrator import SqlOrchestratorStore, SqlPauseReader
from core.task_queue.application.claim_job import ClaimJob
from core.task_queue.application.complete_job import CompleteJob
from core.task_queue.application.enqueue_job import EnqueueJob
from core.task_queue.application.execute_step import ExecuteStep
from core.task_queue.application.recover_expired import RecoverExpired
from core.task_queue.application.renew_lease import RenewLease
from core.task_queue.infrastructure.sql_task_queue import (
    SqlHeartbeat,
    SqlJobClaimer,
    SqlJobCompletion,
    SqlJobEnqueuer,
    SqlJobReader,
    SqlRecovery,
    SqlStepStore,
    SqlWorkerRegistry,
)
from core.workflow_engine.application.dispatch import DispatchReadyTasks
from core.workflow_engine.application.records import RecordEvidence, SubmitRecord
from core.workflow_engine.application.sync_jobs import SyncTasksWithJobs
from core.workflow_engine.infrastructure.sql_workflow import (
    SqlEvidenceStore,
    SqlRecordStore,
    SqlTaskStore,
)

SECRET = "v1-integration-internal-secret"  # secret-scan: allow (test fixture)
ORIGIN = "https://localhost"
RP_ID = "localhost"


def make_engine(username: str, password: str) -> Engine:
    url = URL.create(
        "postgresql+psycopg", username=username, password=password,
        host=os.environ.get("DB_HOST", "db"), port=int(os.environ.get("DB_PORT", "5432")),
        database=os.environ.get("DB_NAME", "aicos"),
    )
    return create_engine(url, pool_size=5, pool_timeout=10, pool_pre_ping=True)


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64url(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


class SoftAuthenticator:
    """A platform authenticator in software: P-256 key, user verification on."""

    def __init__(self, rp_id: str = RP_ID, origin: str = ORIGIN) -> None:
        self.rp_id, self.origin = rp_id, origin
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.credential_id = os.urandom(16)
        self.counter = 0

    def _client_data(self, kind: str, challenge: str) -> bytes:
        return json.dumps({"type": kind, "challenge": challenge, "origin": self.origin,
                           "crossOrigin": False}).encode()

    def create(self, options: dict[str, Any]) -> dict[str, Any]:
        numbers = self.key.public_key().public_numbers()
        cose = encode_cbor({1: 2, 3: -7, -1: 1, -2: numbers.x.to_bytes(32, "big"),
                            -3: numbers.y.to_bytes(32, "big")})
        auth_data = (
            hashlib.sha256(self.rp_id.encode()).digest() + bytes([0x45]) + struct.pack(">I", 0)
            + bytes(16) + struct.pack(">H", len(self.credential_id)) + self.credential_id + cose
        )
        attestation = encode_cbor({"fmt": "none", "attStmt": {}, "authData": auth_data})
        return {
            "id": b64url(self.credential_id), "rawId": b64url(self.credential_id),
            "type": "public-key", "clientExtensionResults": {},
            "response": {
                "clientDataJSON": b64url(self._client_data("webauthn.create", options["challenge"])),
                "attestationObject": b64url(attestation),
            },
        }

    def get(self, options: dict[str, Any]) -> dict[str, Any]:
        self.counter += 1
        auth_data = (hashlib.sha256(self.rp_id.encode()).digest() + bytes([0x05])
                     + struct.pack(">I", self.counter))
        client_data = self._client_data("webauthn.get", options["challenge"])
        signature = self.key.sign(auth_data + hashlib.sha256(client_data).digest(),
                                  ec.ECDSA(hashes.SHA256()))
        return {
            "id": b64url(self.credential_id), "rawId": b64url(self.credential_id),
            "type": "public-key", "clientExtensionResults": {},
            "response": {
                "clientDataJSON": b64url(client_data), "authenticatorData": b64url(auth_data),
                "signature": b64url(signature), "userHandle": None,
            },
        }


# -- scripted provider ----------------------------------------------------------

def analysis_reply(spec_text: str, *, blocking: bool = False) -> str:
    first_sentence = spec_text.split(".")[0] + "."
    return json.dumps({
        "requirements": [
            {"key": "R1", "text": "The core deliverable", "quote": first_sentence},
            {"key": "R2", "text": "An unstated nice-to-have", "quote": "words the founder never wrote"},
        ],
        "clarifications": [{"question": "Which audience comes first?", "blocking": blocking}],
        "brief": {"goal": "Deliver the specification", "in_scope": ["copy", "review"],
                  "out_of_scope": ["paid ads"], "constraints": []},
        "tasks": [] if blocking else [
            {"key": "T1", "title": "Draft the positioning", "department": "business",
             "acceptance_criteria": "A one-page positioning statement", "requirements": ["R1"],
             "depends_on": []},
            {"key": "T2", "title": "Write the launch copy", "department": "marketing",
             "acceptance_criteria": "Three headline options", "requirements": ["R1", "R2"],
             "depends_on": ["T1"]},
        ],
        "estimates": {"budget_usd": 2.5, "notes": "two small tasks"},
    })


class RoleScriptedAdapter(BaseProviderAdapter):
    """Answers by role, read from the system prompt. `analysis` is a function
    of the specification text so a test can steer the Orchestrator."""

    def __init__(self) -> None:
        self.analysis: Callable[[str], str] = analysis_reply
        self.review_decision = "approved"
        self.requests: list = []

    def execute(self, request, spec) -> ModelCallResponse:
        self.requests.append(request)
        system = request.messages[0]["content"]
        user = request.messages[1]["content"] if len(request.messages) > 1 else ""
        if "Analyse the founder's specification" in system:
            spec_text = user.split(">\n", 1)[1].split("\n</specification>", 1)[0]
            content = self.analysis(spec_text)
        elif "You are reviewing work" in system:
            content = json.dumps({"kind": "review_result", "payload": {
                "decision": self.review_decision, "comments": "checked against the criteria"}})
        else:
            content = json.dumps({"kind": "report", "payload": {
                "summary": "done", "deliverable": "# Result\nThe work product."}})
        return ModelCallResponse(
            model_id=spec.model_id, provider=spec.provider,
            provider_model_id=spec.provider_model_id, content=content, tool_calls=[],
            usage=UsageSummary(input_tokens=200, output_tokens=100, cache_read_tokens=50,
                               cache_write_tokens=0),
            finish_reason="stop",
        )

    def stream(self, request, spec):
        raise NotImplementedError


class V1System:
    def __init__(self, app_engine: Engine, worker_engine: Engine, governance_engine: Engine) -> None:
        self.app_engine, self.worker_engine = app_engine, worker_engine
        self.governance_engine = governance_engine
        self.adapter = RoleScriptedAdapter()
        webauthn = WebAuthnSettings(webauthn_rp_id=RP_ID, webauthn_origins=ORIGIN)

        # gateway
        governance = build_governance(app_engine, governance_engine)
        self.gateway_app = create_gateway(
            internal_secret=SECRET, deepseek_api_key=None, deepseek_base_url="http://unused",
            deepseek_timeout=1.0, registry=SqlModelRegistry(app_engine), governance=governance,
            tool_dispatcher=build_tool_dispatcher(app_engine, governance),
            founder_factory=build_founder_governance(app_engine, governance_engine, governance, webauthn),
            run_scopes=SqlRunScopeResolver(app_engine),
        )
        self.gateway_app.state.pipeline = ExecutionPipeline(
            adapters={"deepseek": self.adapter}, governance=governance,
            track_usage=TrackUsage(SqlUsageStore(app_engine)),
            run_scopes=SqlRunScopeResolver(app_engine),
        )
        self.gateway_http = TestClient(self.gateway_app, raise_server_exceptions=False)

        # API (its own process in production; here the same one)
        from apps.api.gateway import GatewayClient
        from apps.api.main import create_app as create_api

        self.api_app = create_api()
        self.api_app.state.gateway = GatewayClient(self.gateway_http)
        # One test client makes far more sign-ins than a person would.
        from apps.api.security import RATE_RULES, RateRule
        self.api_app.state.rate_limiter.configure({k: RateRule(10_000, 60) for k in RATE_RULES})
        self.api = TestClient(self.api_app, base_url=ORIGIN, raise_server_exceptions=False)
        self.csrf = ""

        # worker
        tasks, records = SqlTaskStore(worker_engine), SqlRecordStore(worker_engine)
        self.tasks, self.records = tasks, records
        agents = SqlAgentStore(worker_engine)
        evidence = SqlEvidenceStore(worker_engine)
        submit = SubmitRecord(tasks, records, evidence)
        record_evidence = RecordEvidence(tasks, evidence)
        gateway = HttpGatewayClient(self.gateway_http, SECRET)
        memory = RetrieveContext(SqlMemoryStore(worker_engine))
        self.orchestrator = orchestrator = SqlOrchestratorStore(worker_engine)
        enqueue = EnqueueJob(SqlJobEnqueuer(app_engine))
        dispatch = DispatchReadyTasks(tasks, enqueue, agents, SqlPauseReader(worker_engine))
        sync = SyncTasksWithJobs(tasks, SqlJobReader(worker_engine), records)
        self.worker = SqlWorkerRegistry(worker_engine).register("v1-test", os.getpid())
        executor = AgentExecutor(
            RunAgent(agents, tasks, records, gateway, submit, memory=memory,
                     record_evidence=record_evidence),
            self.worker.id,
            RunAnalysis(agents=agents, tasks=tasks, records=records, projects=orchestrator,
                        gateway=gateway, submit_record=submit, record_evidence=record_evidence,
                        events=orchestrator, memory=memory),
        )
        self.loop = WorkerLoop(
            worker_id=self.worker.id,
            claim_job=ClaimJob(SqlJobClaimer(worker_engine, 60)),
            renew_lease=RenewLease(SqlHeartbeat(worker_engine, 60)),
            execute_step=ExecuteStep(SqlStepStore(worker_engine)),
            complete_job=CompleteJob(SqlJobCompletion(worker_engine)),
            recover_expired=RecoverExpired(SqlRecovery(worker_engine)),
            executor=executor, heartbeat_seconds=30, poll_seconds=0.01,
            on_job_succeeded=lambda claim: sync.execute_for(claim.task_id),
            idle_steps=[
                ProcessCommands(commands=orchestrator, projects=orchestrator, tasks=tasks,
                                submit_record=submit, events=orchestrator).execute,
                ResolvePlans(projects=orchestrator,
                             approvals=HttpApprovalGateway(self.gateway_http, SECRET),
                             submit_record=submit, events=orchestrator).execute,
                PromoteReadyTasks(orchestrator, tasks).execute,
                dispatch.execute,
                DispatchReviews(orchestrator, agents, QueueReviewJobs(enqueue)).execute,
                sync.execute,
                CompleteProjects(orchestrator, orchestrator).execute,
                RecordAcceptedWork(orchestrator, RecordMemory(SqlMemoryStore(worker_engine))).execute,
            ],
        )

    # -- worker -----------------------------------------------------------------
    def drain(self, max_iterations: int = 80) -> int:
        """Run the worker until two consecutive idle iterations."""
        idle = 0
        from core.task_queue.domain.exceptions import EmergencyActiveError

        for i in range(max_iterations):
            try:
                worked = self.loop.run_once()
            except EmergencyActiveError:  # as run_forever: no lease during a stop
                worked = False
            if worked:
                idle = 0
            else:
                idle += 1
                if idle >= 2:
                    return i
        raise AssertionError("the worker did not settle")

    # -- API helpers --------------------------------------------------------------
    def refresh_csrf(self) -> dict:
        state = self.api.get("/api/auth/state").json()
        self.csrf = state.get("csrf_token", "")
        return state

    def post(self, path: str, body: dict | None = None, **kwargs):
        return self.api.post(path, json=body or {}, headers={"Origin": ORIGIN, "X-CSRF-Token": self.csrf},
                             **kwargs)

    def put(self, path: str, body: dict):
        return self.api.put(path, json=body, headers={"Origin": ORIGIN, "X-CSRF-Token": self.csrf})

    def enrol(self, authenticator: SoftAuthenticator) -> None:
        from core.identity.application.use_cases import Recovery, Sessions
        from core.identity.infrastructure.sql_identity import SqlIdentityStore

        store = SqlIdentityStore(self.app_engine)
        code = Recovery(store, Sessions(store)).issue_setup_token("Test Founder")
        assert self.post("/api/auth/setup", {"code": code}).status_code == 200
        self.refresh_csrf()
        options = self.post("/api/auth/register/options", {}).json()
        finish = self.post("/api/auth/register/finish", {
            "challenge_id": options["challenge_id"],
            "credential": authenticator.create(options["options"]), "label": "phone"})
        assert finish.status_code == 200, finish.text
        self.refresh_csrf()

    def login(self, authenticator: SoftAuthenticator) -> None:
        options = self.post("/api/auth/login/options").json()
        response = self.post("/api/auth/login/finish", {
            "challenge_id": options["challenge_id"],
            "credential": authenticator.get(options["options"])})
        assert response.status_code == 200, response.text
        self.refresh_csrf()

    def step_up(self, authenticator: SoftAuthenticator, path: str, body: dict | None = None) -> dict:
        response = self.post(path, body)
        assert response.status_code == 200, response.text
        options = response.json()
        return {"challenge_id": options["challenge_id"],
                "credential": authenticator.get(options["options"])}


def new_id() -> str:
    return str(uuid.uuid4())
