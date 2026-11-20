"""V1 end to end against PostgreSQL: passkey enrolment, a founder command,
the Orchestrator's analysis, the payload-bound passkey approval of the plan,
department work with independent manager review, and project completion.

    sudo docker compose exec -T api pytest -q -p no:cacheprovider tests/integration/test_v1_flow.py

Only the model provider is scripted. The compose `worker` service must not be
running (it would race this test for jobs).
"""

import json
import os
from collections.abc import Iterator
from datetime import datetime, timezone

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError

from core.foundation.ids import new_uuid7
from tests.integration.v1_harness import (
    ORIGIN,
    RP_ID,
    SoftAuthenticator,
    V1System,
    analysis_reply,
    make_engine,
)

INSUFFICIENT_PRIVILEGE = "42501"


@pytest.fixture(scope="module", autouse=True)
def api_environment() -> Iterator[None]:
    saved = {k: os.environ.get(k) for k in ("APP_ENV", "WEBAUTHN_RP_ID", "WEBAUTHN_ORIGINS",
                                            "DB_USER", "DB_PASSWORD")}
    os.environ.update({"APP_ENV": "development", "WEBAUTHN_RP_ID": RP_ID,
                       "WEBAUTHN_ORIGINS": ORIGIN, "DB_USER": "app",
                       "DB_PASSWORD": os.environ["APP_DB_PASSWORD"]})
    yield
    for key, value in saved.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


@pytest.fixture(scope="module")
def engines() -> Iterator[tuple[Engine, Engine, Engine]]:
    app = make_engine("app", os.environ["APP_DB_PASSWORD"])
    worker = make_engine("worker", os.environ["WORKER_DB_PASSWORD"])
    governance = make_engine("governance", os.environ["GOVERNANCE_DB_PASSWORD"])
    with governance.begin() as conn:
        conn.execute(text("UPDATE emergency_state SET cleared_by = 'test' WHERE cleared_by IS NULL"))
        conn.execute(text("UPDATE emergency_lock SET is_active = false WHERE id = 1"))
        conn.execute(
            text("INSERT INTO policy_version (id, git_commit, activation_time) VALUES (:id, 'test', :at)"),
            {"id": str(new_uuid7()), "at": datetime.now(timezone.utc)},
        )
    with worker.begin() as conn:
        # Leave no runnable work from other test modules.
        conn.execute(text("UPDATE job SET state = 'cancelled', lease_expiry = NULL "
                          "WHERE state IN ('queued', 'leased', 'running')"))
        conn.execute(text("UPDATE task SET state = 'cancelled' "
                          "WHERE state NOT IN ('accepted', 'failed', 'cancelled')"))
        conn.execute(text("UPDATE command SET status = 'rejected' WHERE status = 'received'"))
    with app.begin() as conn:
        # One founder per database; the test enrols its own.
        conn.execute(text("UPDATE session SET revoked_at = now() WHERE revoked_at IS NULL"))
    yield app, worker, governance
    for engine in (app, worker, governance):
        engine.dispose()


@pytest.fixture(scope="module")
def system(engines) -> V1System:
    return V1System(*engines)


@pytest.fixture(scope="module")
def phone(system: V1System) -> SoftAuthenticator:
    authenticator = SoftAuthenticator()
    system.enrol(authenticator)
    return authenticator


def _project(system: V1System, name: str, spec: str) -> dict:
    response = system.post("/api/projects", {"name": name, "specification": spec})
    assert response.status_code == 201, response.text
    return response.json()


def _pending_plan_approval(system: V1System, project_id: str) -> dict:
    approvals = system.api.get("/api/approvals", params={"status": "pending"}).json()
    matching = [a for a in approvals if a["payload"] and a["payload"].get("project_id") == project_id]
    assert len(matching) == 1, approvals
    return matching[0]


def _approve(system: V1System, phone: SoftAuthenticator, approval_id: str):
    assertion = system.step_up(phone, f"/api/approvals/{approval_id}/step-up")
    return system.post(f"/api/approvals/{approval_id}/approve", assertion)


class TestAuthentication:
    def test_protected_routes_need_a_session(self, system: V1System, phone) -> None:
        anonymous = V1System.__new__(V1System)
        from fastapi.testclient import TestClient
        client = TestClient(system.api_app, base_url=ORIGIN)
        assert client.get("/api/projects").status_code == 401
        assert client.get("/api/approvals").json()["error"] == "unauthenticated"
        del anonymous

    def test_mutations_need_csrf_and_origin(self, system: V1System, phone) -> None:
        no_csrf = system.api.post("/api/questions", json={"text": "hi"}, headers={"Origin": ORIGIN})
        assert no_csrf.status_code == 403
        wrong_origin = system.api.post("/api/questions", json={"text": "hi"},
                                       headers={"Origin": "https://evil.example", "X-CSRF-Token": system.csrf})
        assert wrong_origin.status_code == 403

    def test_security_headers(self, system: V1System, phone) -> None:
        response = system.api.get("/api/auth/state")
        assert "default-src 'self'" in response.headers["content-security-policy"]
        assert response.headers["x-frame-options"] == "DENY"
        assert response.headers["cache-control"] == "no-store"

    def test_session_cookie_is_hardened(self, system: V1System) -> None:
        authenticator = SoftAuthenticator()
        system.enrol(authenticator)  # a second passkey through a setup code
        cookie = [h for h in system.api.cookies.jar if h.name == "aicos_session"][0]
        assert cookie.secure and cookie.has_nonstandard_attr("HttpOnly")

    def test_login_and_second_passkey_with_step_up(self, system: V1System, phone) -> None:
        system.login(phone)
        state = system.refresh_csrf()
        assert state["scope"] == "full"
        laptop = SoftAuthenticator()
        assertion = system.step_up(phone, "/api/auth/step-up/options", {"action": "passkey_add"})
        options = system.post("/api/auth/register/options", {"step_up": assertion}).json()
        finish = system.post("/api/auth/register/finish", {
            "challenge_id": options["challenge_id"], "credential": laptop.create(options["options"]),
            "label": "laptop"})
        assert finish.status_code == 200, finish.text
        system.login(laptop)
        system.login(phone)

    def test_adding_a_passkey_without_step_up_is_refused(self, system: V1System, phone) -> None:
        response = system.post("/api/auth/register/options", {})
        assert response.status_code == 403
        assert response.json()["error"] == "step_up_required"

    def test_recovery_codes_are_single_use(self, system: V1System, phone) -> None:
        assertion = system.step_up(phone, "/api/auth/step-up/options", {"action": "recovery_codes"})
        codes = system.post("/api/auth/recovery-codes", {"step_up": assertion}).json()["codes"]
        assert len(codes) == 10
        from fastapi.testclient import TestClient
        other = TestClient(system.api_app, base_url=ORIGIN)
        assert other.post("/api/auth/recovery", json={"code": codes[0]},
                          headers={"Origin": ORIGIN}).status_code == 200
        assert other.post("/api/auth/recovery", json={"code": codes[0]},
                          headers={"Origin": ORIGIN}).status_code == 401


class TestProjectLifecycle:
    def test_command_to_completed_project(self, system: V1System, phone) -> None:
        spec = "Prepare the launch of our tea club. Keep the tone warm and short."
        created = _project(system, f"Tea club {new_uuid7()}", spec)
        project_id = created["project_id"]
        assert created["spec_version"]["number"] == 1
        assert len(created["spec_version"]["hash"]) == 64

        system.drain()
        project = system.api.get(f"/api/projects/{project_id}").json()
        assert project["status"] == "awaiting_approval"
        kinds = sorted(r["kind"] for r in project["requirements"])
        assert kinds == ["assumption", "quoted"]  # the unstated nice-to-have is flagged
        quoted = next(r for r in project["requirements"] if r["kind"] == "quoted")
        assert spec[quoted["anchor_start"]:].startswith(quoted["quote"])

        approval = _pending_plan_approval(system, project_id)
        assert approval["tool"] == "approve_plan" and approval["reversible"] is True
        detail = system.api.get(f"/api/approvals/{approval['id']}").json()
        assert detail["plan"]["status"] == "awaiting_approval"

        # A step-up made for another action does not approve this one.
        other = system.step_up(phone, "/api/auth/step-up/options", {"action": "recovery_codes"})
        refused = system.post(f"/api/approvals/{approval['id']}/approve", other)
        assert refused.status_code == 409

        approved = _approve(system, phone, approval["id"])
        assert approved.status_code == 200, approved.text
        assert approved.json()["status"] == "approved"

        system.drain()
        project = system.api.get(f"/api/projects/{project_id}").json()
        assert project["status"] == "completed", project["status"]
        work = [t for t in project["tasks"] if t["kind"] == "work"]
        assert len(work) == 2 and all(t["state"] == "accepted" for t in work)
        analysis = next(t for t in project["tasks"] if t["kind"] == "analysis")
        assert analysis["state"] == "accepted"
        assert all(r["tasks"] for r in project["requirements"])

        task = system.api.get(f"/api/tasks/{work[0]['id']}").json()
        kinds = [r["kind"] for r in task["records"]]
        assert kinds[0] == "task_assignment"
        assert "report" in kinds and "review_result" in kinds
        review = next(r for r in task["records"] if r["kind"] == "review_result")
        report = next(r for r in task["records"] if r["kind"] == "report")
        assert review["sender"] != report["sender"]  # independent review
        assert task["evidence"] and task["evidence"][0]["kind"] == "artifact"
        steps = task["jobs"][0]["runs"][0]["steps"]
        assert steps and set(steps[0]) == {"sequence", "kind", "usage", "at"}  # redacted

        approval_after = system.api.get(f"/api/approvals/{approval['id']}").json()
        assert approval_after["status"] == "consumed"
        budgets = system.api.get("/api/budgets").json()
        assert any(b["scope"] == "project" and b["scope_id"] == project_id for b in budgets)

        with system.app_engine.connect() as conn:
            attributed = conn.execute(text(
                "SELECT count(*) FROM cost_ledger c JOIN run r ON r.id = c.run_id "
                "JOIN job j ON j.id = r.job_id JOIN task t ON t.id = j.task_id "
                "WHERE t.project_id = :p"), {"p": project_id}).scalar_one()
            history = conn.execute(text(
                "SELECT count(*) FROM memory_entry WHERE kind = 'task_history' "
                "AND scope_id = :p AND status = 'proposed'"), {"p": project_id}).scalar_one()
        assert attributed >= 5  # analysis + 2 x (work + review)
        assert history == 2

        audit = system.api.get("/api/audit", params={"q": approval["id"]}).json()
        assert {e["event"] for e in audit} >= {"approval.approved"}
        assert system.api.get("/api/audit/verify").json()["intact"] is True
        events = system.api.get("/api/events", params={"after": 0, "limit": 500}).json()
        assert any(e["type"] == "plan.applied" for e in events)

    def test_blocking_clarification_then_answer(self, system: V1System, phone) -> None:
        system.adapter.analysis = lambda spec: analysis_reply(spec, blocking="Q: " not in spec)
        try:
            created = _project(system, f"Shop {new_uuid7()}", "Open a small online shop. Sell mugs.")
            project_id = created["project_id"]
            system.drain()
            project = system.api.get(f"/api/projects/{project_id}").json()
            assert project["status"] == "clarification"
            analysis = next(t for t in project["tasks"] if t["kind"] == "analysis")
            assert analysis["state"] == "blocked"
            question = project["clarifications"][0]
            inbox = system.api.get("/api/inbox").json()
            assert any(c["id"] == question["id"] for c in inbox["clarifications"])

            answered = system.post(f"/api/clarifications/{question['id']}/answer",
                                   {"answer": "Coffee lovers first."})
            assert answered.status_code == 201, answered.text
            assert answered.json()["spec_version"]["number"] == 2
            system.drain()
            project = system.api.get(f"/api/projects/{project_id}").json()
            assert project["status"] == "awaiting_approval"
            spec2 = system.api.get(f"/api/projects/{project_id}/specs/2").json()
            assert "Coffee lovers first." in spec2["text"] and "+A: Coffee lovers first." in spec2["diff"]
        finally:
            system.adapter.analysis = analysis_reply

    def test_rejected_plan_is_revised_with_the_founders_reason(self, system: V1System, phone) -> None:
        project_id = _project(system, f"Blog {new_uuid7()}", "Start a company blog. Weekly posts.")["project_id"]
        system.drain()
        approval = _pending_plan_approval(system, project_id)
        rejected = system.post(f"/api/approvals/{approval['id']}/reject", {"reason": "Too many tasks."})
        assert rejected.status_code == 200 and rejected.json()["status"] == "rejected"
        system.drain()
        project = system.api.get(f"/api/projects/{project_id}").json()
        statuses = sorted(p["status"] for p in project["plans"])
        assert statuses == ["awaiting_approval", "rejected"]
        analysis = next(t for t in project["tasks"] if t["kind"] == "analysis")
        assert analysis["revision_round"] == 1
        analysis_requests = [r for r in system.adapter.requests
                             if "Analyse the founder" in r.messages[0]["content"]]
        assert "Too many tasks." in analysis_requests[-1].messages[1]["content"]

    def test_question_is_answered_and_accepted_by_the_founder(self, system: V1System, phone) -> None:
        asked = system.post("/api/questions", {"text": "What did we ship this week?"})
        assert asked.status_code == 201
        system.drain()
        reviews = system.api.get("/api/inbox").json()["reviews"]
        assert reviews, "the answer waits for the founder"
        task_id = reviews[-1]["id"]
        accepted = system.post("/api/control", {"target_type": "task", "target_id": task_id,
                                                "action": "accept"})
        assert accepted.status_code == 201
        system.drain()
        assert system.api.get(f"/api/tasks/{task_id}").json()["state"] == "accepted"


class TestGovernance:
    def test_budget_cap_needs_a_bound_step_up(self, system: V1System, phone) -> None:
        # A scope of its own: a real month cap would stop other tests' runs.
        change = {"scope": "department", "scope_id": f"test-{new_uuid7()}", "cap": "100"}
        assertion = system.step_up(phone, "/api/budgets/step-up", change)
        tampered = system.put("/api/budgets", change | {"cap": "100000"} | assertion)
        assert tampered.status_code == 409  # the assertion was for a cap of 100
        assertion = system.step_up(phone, "/api/budgets/step-up", change)
        ok = system.put("/api/budgets", change | assertion)
        assert ok.status_code == 200, ok.text
        assert any(b["scope_id"] == change["scope_id"] and b["cap"] == "100.00000000"
                   for b in ok.json())

    def test_emergency_stop_halts_model_calls_and_resume_needs_a_passkey(self, system, phone) -> None:
        stopped = system.post("/api/emergency/stop", {"reason": "test"})
        assert stopped.status_code == 200 and stopped.json()["active"] is True
        try:
            asked = system.post("/api/questions", {"text": "Are you there?"})
            assert asked.status_code == 201
            command_id = asked.json()["command_id"]
            system.drain()
            with system.worker_engine.connect() as conn:
                status = conn.execute(text("SELECT status FROM command WHERE id = :id"),
                                      {"id": command_id}).scalar_one()
            assert status == "received"  # the worker takes nothing on during a stop
            assert system.post("/api/emergency/resume", {"challenge_id": str(new_uuid7()),
                                                         "credential": {}}).status_code == 409
        finally:
            assertion = system.step_up(phone, "/api/emergency/resume/step-up")
            resumed = system.post("/api/emergency/resume", assertion)
            assert resumed.status_code == 200 and resumed.json()["active"] is False
        system.drain()
        with system.worker_engine.connect() as conn:
            status = conn.execute(text("SELECT status FROM command WHERE id = :id"),
                                  {"id": command_id}).scalar_one()
        assert status == "processed"

    def test_policy_and_tools_are_read_only_views(self, system: V1System, phone) -> None:
        policy = system.api.get("/api/policy").json()
        assert policy["tools"]["approve_plan"] == "l3"
        assert any("read_task_history" in a["requested_tools"] for a in policy["agents"])

    def test_department_pause_holds_work(self, system: V1System, phone) -> None:
        paused = system.post("/api/control", {"target_type": "department", "target_id": "business",
                                              "action": "pause"})
        assert paused.status_code == 201
        system.drain()
        company = system.api.get("/api/company").json()
        assert next(d for d in company["departments"] if d["key"] == "business")["paused"] is True
        system.post("/api/control", {"target_type": "department", "target_id": "business",
                                     "action": "resume"})
        system.drain()


class TestPrivileges:
    @pytest.mark.parametrize("table", ["approval", "budget", "audit_log", "verdict", "emergency_state"])
    def test_api_role_cannot_read_governance_tables(self, engines, table: str) -> None:
        app, _, _ = engines
        with pytest.raises(DBAPIError) as exc:
            with app.connect() as conn:
                conn.execute(text(f"SELECT 1 FROM {table} LIMIT 1"))
        assert exc.value.orig.sqlstate == INSUFFICIENT_PRIVILEGE

    @pytest.mark.parametrize("statement", [
        "UPDATE memory_entry SET status = 'approved'",
        "UPDATE spec_version SET text = 'x'",
        "INSERT INTO passkey (id, credential_id, public_key, label) VALUES (gen_random_uuid(), 'a', 'b', 'c')",
        "SELECT 1 FROM session",
        "UPDATE agent_version SET status = 'retired'",
    ])
    def test_worker_role_limits(self, engines, statement: str) -> None:
        _, worker, _ = engines
        with pytest.raises(DBAPIError) as exc:
            with worker.begin() as conn:
                conn.execute(text(statement))
        assert exc.value.orig.sqlstate == INSUFFICIENT_PRIVILEGE

    def test_nobody_can_change_a_specification(self, engines) -> None:
        app, _, _ = engines
        with pytest.raises(DBAPIError) as exc:
            with app.begin() as conn:
                conn.execute(text("UPDATE spec_version SET text = 'changed'"))
        assert exc.value.orig.sqlstate == INSUFFICIENT_PRIVILEGE


def test_events_stream_requires_a_session(system: V1System) -> None:
    from fastapi.testclient import TestClient
    client = TestClient(system.api_app, base_url=ORIGIN)
    assert client.get("/api/events/stream").status_code == 401


def test_payload_hash_binding_is_visible(system: V1System, phone) -> None:
    approvals = [a for a in system.api.get("/api/approvals").json() if a["tool"] == "approve_plan"]
    assert approvals
    for approval in approvals:
        canonical = json.dumps(approval["payload"], sort_keys=True, separators=(",", ":"))
        import hashlib
        assert hashlib.sha256(canonical.encode()).hexdigest() == approval["payload_hash"]


def test_auth_endpoints_are_rate_limited(system: V1System) -> None:
    from apps.api.security import RATE_RULES
    limiter = system.api_app.state.rate_limiter
    limiter.configure(RATE_RULES)
    try:
        statuses = [system.post("/api/auth/login/options").status_code for _ in range(25)]
        assert 429 in statuses
    finally:
        from apps.api.security import RateRule
        limiter.configure({k: RateRule(10_000, 60) for k in RATE_RULES})


def test_the_pwa_shell_is_served_under_the_strict_policy(system: V1System) -> None:
    from fastapi.testclient import TestClient
    client = TestClient(system.api_app, base_url=ORIGIN)
    page = client.get("/")
    assert page.status_code == 200 and '<script type="module" src="/app.js">' in page.text
    assert "script-src 'self'" in page.headers["content-security-policy"]
    for asset in ("/app.js", "/views.js", "/sw.js", "/manifest.webmanifest", "/styles.css"):
        assert client.get(asset).status_code == 200, asset


def test_task_history_is_not_starved_by_tasks_without_a_project(system, engines):
    """Regression: accepted work without a project (e.g. older rows) was
    returned first on every sweep and blocked newer tasks' history."""
    _, worker, _ = engines
    from core.foundation.ids import new_uuid7 as _id
    with worker.begin() as conn:
        for _ in range(25):
            conn.execute(text("INSERT INTO task (id, department, state, kind, title) "
                              "VALUES (:id, 'business', 'accepted', 'work', 'orphan')"), {"id": str(_id())})
    rows = system.orchestrator.accepted_work_without_history(20)
    assert all(r["project_id"] is not None for r in rows)
