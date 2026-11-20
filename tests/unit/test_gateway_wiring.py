"""Regression: the gateway cannot be built without governance, and the
environment-driven composition root wires the real governance stack."""

from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine

from apps.gateway.execution.pipeline import ExecutionPipeline
from apps.gateway.main import build_governance, create_app, create_app_from_env
from core.governance.application.check_budget import CheckBudget
from core.governance.application.governance_service import GovernanceService
from core.governance.infrastructure.sql_governance import (
    SqlAuditLog,
    SqlBudgetStore,
    SqlEmergencyStateStore,
    SqlPolicyStore,
    SqlSpendReader,
    SqlVerdictStore,
)


def _engine(user: str):
    # Engines connect lazily; nothing here opens a connection.
    return create_engine(f"postgresql+psycopg://{user}:x@localhost:1/none")


def test_create_app_requires_governance():
    with pytest.raises(TypeError, match="governance"):
        create_app(
            internal_secret="s",
            deepseek_api_key="k",
            deepseek_base_url="http://mock",
            deepseek_timeout=1.0,
            registry=MagicMock(),
        )


def test_pipeline_requires_governance():
    with pytest.raises(TypeError, match="governance"):
        ExecutionPipeline(adapters={})


def test_create_app_from_env_wires_the_real_governance_stack(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    monkeypatch.setenv("INTERNAL_SECRET", "test-secret")
    monkeypatch.setenv("WEBAUTHN_RP_ID", "localhost")
    monkeypatch.setenv("WEBAUTHN_ORIGINS", "http://localhost:8000")
    app_engine, governance_engine = _engine("app"), _engine("governance")

    app = create_app_from_env(app_engine, governance_engine)

    governance = app.state.pipeline._governance
    assert isinstance(governance, GovernanceService)
    assert isinstance(governance._emergency, SqlEmergencyStateStore)
    assert isinstance(governance._issue_verdict._policy_port, SqlPolicyStore)
    assert isinstance(governance._issue_verdict._verdict_store, SqlVerdictStore)
    budget = governance._check_budget
    assert isinstance(budget, CheckBudget)
    assert isinstance(budget._budgets, SqlBudgetStore)
    assert isinstance(budget._spend, SqlSpendReader)
    assert isinstance(budget._audit, SqlAuditLog)


def test_governance_tables_use_the_governance_engine_and_spend_uses_app():
    app_engine, governance_engine = _engine("app"), _engine("governance")
    governance = build_governance(app_engine, governance_engine)

    assert governance._emergency._engine is governance_engine
    assert governance._issue_verdict._policy_port._engine is governance_engine
    assert governance._check_budget._budgets._engine is governance_engine
    assert governance._check_budget._audit._engine is governance_engine
    # cost_ledger is readable only by the app role
    assert governance._check_budget._spend._engine is app_engine
