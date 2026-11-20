"""Web Push against PostgreSQL: each category fires from its real source, and
the gateway encrypts and sends to the founder's subscriptions.

The push service is a scripted transport that records requests; real
delivery to a browser is NOT verified (no HTTPS origin yet, ADR-0008 C).
"""

import json
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from core.contracts.governance import BudgetCheckRequest, BudgetScope
from core.foundation.ids import new_uuid7
from core.health.application.check_readiness import CheckReadiness
from core.health.infrastructure.sql_probe import SqlDatabaseProbe
from core.notifications.application.use_cases import HealthWatch
from tests.integration.test_v1_flow import (  # noqa: F401  (fixtures)
    _approve,
    _pending_plan_approval,
    _project,
    api_environment,
    engines,
    phone,
    system,
)
from tests.integration.v1_harness import SECRET, analysis_reply, make_engine
from tests.unit.test_notifications import Receiver

INSUFFICIENT_PRIVILEGE = "42501"


def _notifications(system, key_like: str) -> list:
    with system.app_engine.connect() as conn:
        return conn.execute(
            text("SELECT category, title, url, dedupe_key, status FROM notification "
                 "WHERE dedupe_key LIKE :k ORDER BY created_at"),
            {"k": key_like},
        ).all()


@pytest.fixture(scope="module")
def receiver(system, phone) -> Receiver:
    """A browser subscribed through the API with every category."""
    browser = Receiver()
    sub = browser.subscription(f"https://fcm.googleapis.com/fcm/send/{uuid.uuid4()}")
    response = system.post("/api/push/subscriptions", {
        "endpoint": sub.endpoint, "keys": {"p256dh": sub.p256dh, "auth": sub.auth},
        "label": "phone"})
    assert response.status_code == 201, response.text
    browser.endpoint = sub.endpoint
    return browser


def _delivered_to(system, receiver, key: str) -> dict:
    system.dispatch_notifications()
    for request in system.push_requests:
        if str(request.url) == receiver.endpoint:
            payload = receiver.decrypt(request.content)
            if payload["tag"] == key[:64]:
                return payload
    raise AssertionError(f"nothing delivered for {key}")


class TestSubscriptions:
    def test_subscribe_list_and_refuse_foreign_endpoints(self, system, receiver):
        listed = system.api.get("/api/push/subscriptions").json()
        mine = [s for s in listed if s["label"] == "phone"]
        assert mine and mine[0]["service"] == "fcm.googleapis.com"
        assert "endpoint" not in mine[0]  # a capability URL is not echoed back
        bad = system.post("/api/push/subscriptions", {
            "endpoint": "https://evil.example/push", "keys": {"p256dh": "x" * 40, "auth": "y" * 16}})
        assert bad.status_code == 422

    def test_config_serves_the_public_key(self, system, receiver):
        config = system.api.get("/api/push/config").json()
        assert config["public_key"] == system.gateway_app.state.push.public_key
        assert config["categories"] == ["approval", "blocked", "budget", "health", "completion"]

    def test_worker_cannot_read_subscriptions(self, engines):
        _, worker, _ = engines
        with pytest.raises(DBAPIError) as exc:
            with worker.connect() as conn:
                conn.execute(text("SELECT endpoint FROM push_subscription"))
        assert exc.value.orig.sqlstate == INSUFFICIENT_PRIVILEGE


class TestSources:
    def test_approval_fires_when_the_request_is_created(self, system, receiver):
        response = system.gateway_http.post(
            "/internal/approval", headers={"X-Internal-Secret": SECRET},
            json={"tool": "approve_plan", "payload": {"plan_id": str(uuid.uuid4())},
                  "requested_by": "orchestrator", "expiry_minutes": 5})
        assert response.status_code == 200, response.text
        approval_id = response.json()["approval_id"]
        rows = _notifications(system, f"approval:{approval_id}")
        assert [(r.category, r.url) for r in rows] == [("approval", f"#/approval/{approval_id}")]
        payload = _delivered_to(system, receiver, f"approval:{approval_id}")
        assert payload["category"] == "approval"
        request = next(r for r in system.push_requests if str(r.url) == receiver.endpoint)
        assert request.headers["content-encoding"] == "aes128gcm"
        assert request.headers["authorization"].startswith("vapid t=")

    def test_blocked_fires_when_the_blocked_record_is_written(self, system, receiver):
        system.adapter.analysis = lambda spec: analysis_reply(spec, blocking=True)
        try:
            project_id = _project(system, f"Push blocked {new_uuid7()}", "Plan a newsletter. Monthly.")["project_id"]
            system.drain()
        finally:
            system.adapter.analysis = analysis_reply
        task = next(t for t in system.api.get(f"/api/projects/{project_id}").json()["tasks"]
                    if t["kind"] == "analysis")
        assert task["state"] == "blocked"
        rows = _notifications(system, f"blocked:{task['id']}:%")
        assert [r.category for r in rows] == ["blocked"]
        assert _delivered_to(system, receiver, rows[0].dedupe_key)["url"] == f"#/task/{task['id']}"

    def test_budget_fires_at_the_80_percent_threshold(self, system, receiver):
        scope_id = f"test-{uuid.uuid4()}"
        with system.governance_engine.begin() as conn:
            conn.execute(text("INSERT INTO budget (id, scope, scope_id, cap, set_by) "
                              "VALUES (:id, 'department', :s, 100, 'test')"),
                         {"id": str(new_uuid7()), "s": scope_id})
        governance = system.gateway_app.state.pipeline._governance
        verdict = governance.check_budget(BudgetCheckRequest(
            worst_case_cost=Decimal("85"), scope_ids={BudgetScope.DEPARTMENT: scope_id}))
        assert verdict.allowed
        with system.governance_engine.connect() as conn:
            audit = conn.execute(text("SELECT event FROM audit_log WHERE subject LIKE :s"),
                                 {"s": f"%{scope_id}%"}).scalars().all()
        assert "budget.threshold_80" in audit  # the Group 2 audit event, then the push
        rows = _notifications(system, f"budget:%{scope_id}%")
        assert [r.category for r in rows] == ["budget"]
        assert "80%" in _delivered_to(system, receiver, rows[0].dedupe_key)["body"]

    def test_health_alert_from_the_readiness_check(self, system, receiver):
        up = CheckReadiness(SqlDatabaseProbe(system.app_engine))
        unreachable = make_engine("app", "wrong-password")
        down = CheckReadiness(SqlDatabaseProbe(unreachable))
        sequence = iter([up, down, up])
        push = system.gateway_app.state.push
        watch = HealthWatch(lambda: next(sequence)(), push.subscriptions, push.sender)
        before = len(system.push_requests)
        assert [watch.execute(), watch.execute(), watch.execute()] == [0, 1, 1]
        mine = [receiver.decrypt(r.content) for r in system.push_requests[before:]
                if str(r.url) == receiver.endpoint]
        assert [p["title"] for p in mine] == ["AI-COS health alert", "AI-COS recovered"]
        unreachable.dispose()

    def test_completion_fires_when_a_task_is_accepted(self, system, phone, receiver):
        project_id = _project(system, f"Push done {new_uuid7()}", "Write a launch note. Keep it short.")["project_id"]
        system.drain()
        assert _approve(system, phone, _pending_plan_approval(system, project_id)["id"]).status_code == 200
        system.drain()
        accepted = [t for t in system.api.get(f"/api/projects/{project_id}").json()["tasks"]
                    if t["state"] == "accepted"]
        assert len(accepted) == 3  # analysis + two work tasks
        for task in accepted:
            rows = _notifications(system, f"accepted:{task['id']}")
            assert [r.category for r in rows] == ["completion"]
        assert _delivered_to(system, receiver, f"accepted:{accepted[-1]['id']}")["category"] == "completion"


def test_gone_subscription_is_revoked(system, receiver):
    system.push_status = 410
    try:
        response = system.post("/api/push/test")
        assert response.status_code == 200 and response.json()["configured"] is True
    finally:
        system.push_status = 201
    listed = system.api.get("/api/push/subscriptions").json()
    assert not any(s["label"] == "phone" for s in listed)


def test_categories_can_be_narrowed(system, phone):
    browser = Receiver()
    sub = browser.subscription(f"https://web.push.apple.com/{uuid.uuid4()}")
    created = system.post("/api/push/subscriptions", {
        "endpoint": sub.endpoint, "keys": {"p256dh": sub.p256dh, "auth": sub.auth},
        "label": "ipad", "categories": ["approval"]}).json()
    updated = system.post(f"/api/push/subscriptions/{created['id']}", {"categories": ["health", "approval"]})
    assert updated.json()["categories"] == ["approval", "health"]
    assert json.dumps(updated.json())


def test_connected_accounts_are_described_without_secrets(system, phone, tmp_path):
    import os
    from apps.gateway.execution.credentials import build_vault
    from core.governance.infrastructure.sql_governance import SqlAuditLog

    path = tmp_path / "credentials.json"
    path.write_text(json.dumps({"credentials": [{
        "kind": "hosting_api", "account": "acme-host", "owner": "company", "scopes": ["site:landing"],
        "secrets": {"api_token": "tok-should-never-leave"}}]}))
    os.chmod(path, 0o600)
    system.gateway_app.state.credentials = build_vault(str(path), SqlAuditLog(system.governance_engine))
    try:
        response = system.api.get("/api/credentials")
        assert response.status_code == 200
        assert response.json() == [{"kind": "hosting_api", "account": "acme-host", "owner": "company",
                                     "product": None, "scopes": ["site:landing"],
                                     "fields": ["api_token"], "public": {}}]
        assert "tok-should-never-leave" not in response.text
    finally:
        system.gateway_app.state.credentials = None
