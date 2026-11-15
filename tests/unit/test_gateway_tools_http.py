"""Gateway tool routes, error mapping and the HTTP gateway client, in one process."""

import uuid
from decimal import Decimal
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi.testclient import TestClient

from apps.gateway.adapters.base import (
    BudgetExceededError,
    GovernanceDeniedError,
    ProviderServerError,
    ProviderValidationError,
)
from apps.gateway.execution.tools import ToolDispatcher
from apps.gateway.main import create_app
from apps.worker.config import WorkerSettings
from core.agent_engine.domain.entities import AgentTier, AgentVersion, AgentVersionStatus
from core.agent_engine.domain.exceptions import GatewayDeniedError
from core.agent_engine.infrastructure.http_gateway import HttpGatewayClient
from core.contracts.governance import PermissionLevel
from core.contracts.model_router import ModelCallRequest, ModelCallResponse, UsageSummary
from core.model_router.domain.models import ModelCapability, ModelSpec, ProviderTier
from core.task_queue.domain.exceptions import TransientExecutionError
from core.tool_registry.domain.builtin import BUILTIN_TOOLS, READ_TASK_HISTORY
from core.tool_registry.domain.tools import RunBinding
from tests.fakes import AllowAllGovernance

SECRET = "internal-secret"  # secret-scan: allow (test fixture)
VERSION_ID, RUN_ID, TASK_ID, WORKER_ID = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()


class Governance(AllowAllGovernance):
    def granted_tools(self):
        return {"model_call": PermissionLevel.L0, READ_TASK_HISTORY: PermissionLevel.L0}


def _spec(tier=ProviderTier.FAST, caps=(ModelCapability.TEXT, ModelCapability.TOOL_CALLING)):
    return ModelSpec(
        model_id="fast-model", provider="deepseek", provider_model_id="pm", tier=tier,
        capabilities=frozenset(caps), context_window=65_536, max_output_tokens=8_192,
        input_price_per_mtok=Decimal("1"), output_price_per_mtok=Decimal("2"),
        cache_read_price_per_mtok=Decimal("0.1"), enabled=True,
    )


def _app(pipeline=None, requested=(READ_TASK_HISTORY,)):
    versions = MagicMock()
    versions.get_version.return_value = AgentVersion(
        id=VERSION_ID, agent_id=uuid.uuid4(), instructions="x",
        requested_tools=frozenset(requested), tier=AgentTier.FAST,
        status=AgentVersionStatus.ACTIVE,
    )
    live_runs = MagicMock()
    live_runs.resolve.return_value = RunBinding(task_id=TASK_ID, pinned_agent_version=VERSION_ID)
    handler = MagicMock(return_value={"task_id": str(TASK_ID), "records": [], "evidence": []})
    registry = MagicMock()
    registry.list_by_tier.return_value = [_spec()]
    app = create_app(
        internal_secret=SECRET, deepseek_api_key="k", deepseek_base_url="http://mock",
        deepseek_timeout=1.0, registry=registry, governance=Governance(),
        tool_dispatcher=ToolDispatcher(
            governance=Governance(), registry=BUILTIN_TOOLS,
            handlers={READ_TASK_HISTORY: handler}, agent_versions=versions, live_runs=live_runs,
        ),
    )
    if pipeline is not None:
        app.state.pipeline = pipeline
    return app, registry


def _gateway(app) -> HttpGatewayClient:
    # starlette's TestClient is an httpx.Client: the real client code runs
    # against the real routes, without a socket.
    return HttpGatewayClient(TestClient(app, raise_server_exceptions=False), SECRET)


def _pipeline(result=None, error=None):
    pipeline = MagicMock()
    if error is not None:
        pipeline.execute.side_effect = error
    else:
        pipeline.execute.return_value = result
    return pipeline


class TestToolRoutes:
    def test_require_the_internal_secret(self):
        app, _ = _app()
        client = TestClient(app)
        body = {"agent_version_id": str(VERSION_ID)}
        assert client.post("/internal/tool/effective", json=body).status_code == 401
        call = {**body, "run_id": str(RUN_ID), "worker_id": str(WORKER_ID), "tool": READ_TASK_HISTORY}
        bad = {"X-Internal-Secret": "wrong"}
        assert client.post("/internal/tool/execute", json=call, headers=bad).status_code == 401

    def test_tool_routes_do_not_exist_without_a_dispatcher(self):
        app = create_app(
            internal_secret=SECRET, deepseek_api_key="k", deepseek_base_url="http://mock",
            deepseek_timeout=1.0, registry=MagicMock(), governance=AllowAllGovernance(),
        )
        response = TestClient(app).post(
            "/internal/tool/execute", json={}, headers={"X-Internal-Secret": SECRET}
        )
        assert response.status_code == 404

    def test_effective_tools_over_http(self):
        app, _ = _app(requested=(READ_TASK_HISTORY, "deploy_production"))
        tools = _gateway(app).effective_tools(VERSION_ID)
        assert [t.name for t in tools] == [READ_TASK_HISTORY]
        assert tools[0].parameters["additionalProperties"] is False

    def test_execute_tool_over_http(self):
        app, _ = _app()
        result = _gateway(app).call_tool(VERSION_ID, RUN_ID, WORKER_ID, READ_TASK_HISTORY, {"limit": 3})
        assert result["task_id"] == str(TASK_ID)

    def test_call_without_a_worker_id_is_rejected(self):
        app, _ = _app()
        body = {"agent_version_id": str(VERSION_ID), "run_id": str(RUN_ID), "tool": READ_TASK_HISTORY}
        response = TestClient(app).post(
            "/internal/tool/execute", json=body, headers={"X-Internal-Secret": SECRET}
        )
        assert response.status_code == 422

    def test_unrequested_tool_is_a_denial_not_an_outage(self):
        app, _ = _app(requested=())
        with pytest.raises(GatewayDeniedError) as exc_info:
            _gateway(app).call_tool(VERSION_ID, RUN_ID, WORKER_ID, READ_TASK_HISTORY, {})
        assert exc_info.value.code == "governance_denied"

    def test_invalid_arguments_are_a_denial(self):
        app, _ = _app()
        with pytest.raises(GatewayDeniedError) as exc_info:
            _gateway(app).call_tool(VERSION_ID, RUN_ID, WORKER_ID, READ_TASK_HISTORY, {"limit": 999})
        assert exc_info.value.code == "invalid_arguments"


class TestErrorMapping:
    @pytest.mark.parametrize(
        ("error", "code"),
        [
            (GovernanceDeniedError("denied by policy"), "governance_denied"),
            (BudgetExceededError("run budget exceeded"), "budget_exceeded"),
            (ProviderValidationError("bad schema"), "provider_validation"),
        ],
    )
    def test_refusals_are_4xx_with_a_code(self, error, code):
        app, _ = _app(pipeline=_pipeline(error=error))
        with pytest.raises(GatewayDeniedError) as exc_info:
            _gateway(app).call_model(ModelCallRequest(tier="fast", messages=[]))
        assert exc_info.value.code == code

    def test_provider_outage_is_transient(self):
        app, _ = _app(pipeline=_pipeline(error=ProviderServerError("503")))
        with pytest.raises(TransientExecutionError):
            _gateway(app).call_model(ModelCallRequest(tier="fast", messages=[]))

    def test_unexpected_gateway_error_is_transient(self):
        app, _ = _app(pipeline=_pipeline(error=RuntimeError("boom")))
        with pytest.raises(TransientExecutionError):
            _gateway(app).call_model(ModelCallRequest(tier="fast", messages=[]))

    def test_unreachable_gateway_is_transient(self):
        def refuse(request):
            raise httpx.ConnectError("connection refused")

        client = httpx.Client(transport=httpx.MockTransport(refuse), base_url="http://gateway")
        with pytest.raises(TransientExecutionError):
            HttpGatewayClient(client, SECRET).effective_tools(VERSION_ID)

    def test_wrong_secret_is_a_denial(self):
        app, _ = _app()
        client = HttpGatewayClient(TestClient(app), "wrong")
        with pytest.raises(GatewayDeniedError):
            client.effective_tools(VERSION_ID)


class TestTierRouting:
    def _response(self):
        return ModelCallResponse(
            model_id="", provider="deepseek", provider_model_id="pm", content="{}",
            usage=UsageSummary(input_tokens=1, output_tokens=1, cache_read_tokens=0, cache_write_tokens=0),
            finish_reason="stop",
        )

    def test_model_is_chosen_from_the_tier_and_run_id_reaches_the_pipeline(self):
        pipeline = _pipeline(result=self._response())
        app, registry = _app(pipeline=pipeline)
        _gateway(app).call_model(ModelCallRequest(tier="fast", messages=[], run_id=RUN_ID))
        registry.list_by_tier.assert_called_once_with(ProviderTier.FAST)
        request, spec = pipeline.execute.call_args[0]
        assert (request.run_id, spec.model_id) == (RUN_ID, "fast-model")

    def test_tools_need_a_model_that_can_call_tools(self):
        app, registry = _app(pipeline=_pipeline(result=self._response()))
        registry.list_by_tier.return_value = [_spec(caps=(ModelCapability.TEXT,))]
        tools = [{"name": "t", "description": "", "parameters": {}}]
        with pytest.raises(GatewayDeniedError):
            _gateway(app).call_model(ModelCallRequest(tier="fast", messages=[], tools=tools))

    def test_unknown_tier_is_refused(self):
        app, _ = _app(pipeline=_pipeline(result=self._response()))
        with pytest.raises(GatewayDeniedError):
            _gateway(app).call_model(ModelCallRequest(tier="huge", messages=[]))


class TestWorkerSettings:
    BASE = {"enqueue_db_password": "x"}

    def test_executor_must_be_chosen_explicitly(self, clean_env):
        with pytest.raises(ValueError):
            WorkerSettings(**self.BASE)

    def test_stub_needs_no_gateway(self, clean_env):
        assert WorkerSettings(**self.BASE, worker_executor="stub").gateway_url is None

    def test_agent_executor_requires_gateway_url_and_secret(self, clean_env):
        with pytest.raises(ValueError, match="GATEWAY_URL"):
            WorkerSettings(**self.BASE, worker_executor="agent")
        settings = WorkerSettings(
            **self.BASE, worker_executor="agent", gateway_url="http://gateway:8100",
            internal_secret="s",
        )
        assert settings.internal_secret.get_secret_value() == "s"
