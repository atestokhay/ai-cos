"""Gateway composition root. The gateway is the only process holding provider credentials."""

from sqlalchemy import Engine

from apps.gateway.adapters.deepseek import DeepSeekAdapter
from apps.gateway.errors import install_error_handlers
from apps.gateway.execution.pipeline import ExecutionPipeline, ExecutionPipelineConfig
from apps.gateway.execution.tools import ToolDispatcher
from apps.gateway.routes.model import router as model_router
from apps.gateway.routes.tool import router as tool_router
from core.governance.application.ports import GovernancePort
from core.model_router.application.ports import ModelRegistryPort, UsageStorePort
from core.model_router.application.route_request import RouteRequest
from core.model_router.application.track_usage import TrackUsage

try:
    from fastapi import FastAPI
except ImportError:  # pragma: no cover
    raise


def create_app(
    internal_secret: str,
    deepseek_api_key: str,
    deepseek_base_url: str,
    deepseek_timeout: float,
    registry: ModelRegistryPort,
    governance: GovernancePort,
    tool_dispatcher: ToolDispatcher | None = None,
    pipeline_config: ExecutionPipelineConfig | None = None,
    usage_store: UsageStorePort | None = None,
    docs_enabled: bool = False,
) -> "FastAPI":
    app = FastAPI(
        title="AI-COS Gateway",
        docs_url="/docs" if docs_enabled else None,
        redoc_url=None,
    )

    adapter = DeepSeekAdapter(
        api_key=deepseek_api_key,
        base_url=deepseek_base_url,
        timeout=deepseek_timeout,
    )

    track_usage = TrackUsage(usage_store) if usage_store is not None else None

    pipeline = ExecutionPipeline(
        adapters={"deepseek": adapter},
        governance=governance,
        config=pipeline_config,
        track_usage=track_usage,
    )

    app.state.internal_secret = internal_secret
    app.state.route_request = RouteRequest(registry)
    app.state.pipeline = pipeline

    install_error_handlers(app)
    app.include_router(model_router)
    if tool_dispatcher is not None:
        # The dispatcher carries its own GovernancePort; tool routes do not
        # exist without it.
        app.state.tool_dispatcher = tool_dispatcher
        app.include_router(tool_router)
    return app


def build_governance(app_engine: Engine, governance_engine: Engine) -> GovernancePort:
    """Wire the real governance stack.

    governance_engine connects as the `governance` role (policy, verdict,
    emergency state, budget, audit log). app_engine connects as `app` and is
    used only to sum cost_ledger, which the governance role cannot read.
    """
    from core.governance.application.check_budget import CheckBudget
    from core.governance.application.governance_service import GovernanceService
    from core.governance.application.issue_verdict import IssueVerdict
    from core.governance.infrastructure.sql_governance import (
        LoggingBudgetNotifier,
        SqlAuditLog,
        SqlBudgetStore,
        SqlEmergencyStateStore,
        SqlPolicyStore,
        SqlSpendReader,
        SqlVerdictStore,
    )

    return GovernanceService(
        issue_verdict=IssueVerdict(
            SqlPolicyStore(governance_engine), SqlVerdictStore(governance_engine)
        ),
        emergency=SqlEmergencyStateStore(governance_engine),
        check_budget=CheckBudget(
            budgets=SqlBudgetStore(governance_engine),
            spend=SqlSpendReader(app_engine),
            audit=SqlAuditLog(governance_engine),
            alerts=LoggingBudgetNotifier(),
        ),
    )


def build_tool_dispatcher(app_engine: Engine, governance: GovernancePort) -> ToolDispatcher:
    """Wire the tool registry. Tools read with the `app` role; admission uses
    the same GovernancePort as model calls."""
    from core.agent_engine.infrastructure.sql_agents import SqlAgentStore
    from core.tool_registry.application.handlers import ReadTaskHistory
    from core.tool_registry.domain.builtin import BUILTIN_TOOLS, READ_TASK_HISTORY
    from core.tool_registry.infrastructure.sql_task_history import (
        SqlLiveRunResolver,
        SqlTaskHistoryReader,
    )

    return ToolDispatcher(
        governance=governance,
        registry=BUILTIN_TOOLS,
        handlers={READ_TASK_HISTORY: ReadTaskHistory(SqlTaskHistoryReader(app_engine))},
        agent_versions=SqlAgentStore(app_engine),
        live_runs=SqlLiveRunResolver(app_engine),
    )


def create_app_from_env(app_engine: Engine, governance_engine: Engine) -> "FastAPI":
    """Build the gateway app wired to live database engines.

    Governance is always wired; there is no ungoverned gateway. Called by the
    gateway process entry-point; not used in unit tests.
    """
    from apps.gateway.config import GatewaySettings
    from core.model_router.infrastructure.sql_registry import SqlModelRegistry
    from core.model_router.infrastructure.sql_usage import SqlUsageStore

    gw = GatewaySettings()
    governance = build_governance(app_engine, governance_engine)

    return create_app(
        internal_secret=gw.internal_secret.get_secret_value(),
        deepseek_api_key=gw.deepseek_api_key.get_secret_value(),
        deepseek_base_url=gw.deepseek_base_url,
        deepseek_timeout=gw.deepseek_timeout_seconds,
        registry=SqlModelRegistry(app_engine),
        governance=governance,
        tool_dispatcher=build_tool_dispatcher(app_engine, governance),
        usage_store=SqlUsageStore(app_engine),
        pipeline_config=ExecutionPipelineConfig(
            circuit_breaker_failure_threshold=gw.circuit_breaker_failure_threshold,
            circuit_breaker_cooldown_seconds=gw.circuit_breaker_cooldown_seconds,
            price_table_version=gw.price_table_version,
        ),
        docs_enabled=False,
    )
