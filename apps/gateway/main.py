"""Gateway composition root. The gateway is the only process holding provider credentials."""

from sqlalchemy import Engine

from apps.gateway.adapters.deepseek import DeepSeekAdapter
from apps.gateway.errors import install_error_handlers
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

from apps.gateway.execution.founder import FounderGovernance
from core.credentials.application.vault import CredentialVault
from apps.gateway.execution.notifications import (
    ApprovalNotifier,
    BackgroundLoop,
    NotifyingBudgetAlerts,
    PushServices,
)
from apps.gateway.execution.pipeline import (
    ExecutionPipeline,
    ExecutionPipelineConfig,
    RunScopeResolver,
)
from apps.gateway.routes.approval import router as approval_router
from apps.gateway.routes.founder import router as founder_router
from apps.gateway.execution.tools import ToolDispatcher
from apps.gateway.routes.model import router as model_router
from apps.gateway.routes.tool import router as tool_router
from core.governance.application.ports import GovernancePort
from core.model_router.application.ports import ModelRegistryPort, UsageStorePort
from core.model_router.application.route_request import RouteRequest
from core.model_router.application.track_usage import TrackUsage
from core.notifications.application.use_cases import Notify
from core.notifications.infrastructure.sql_notifications import SqlNotificationOutbox

try:
    from fastapi import FastAPI
except ImportError:  # pragma: no cover
    raise


def create_app(
    internal_secret: str,
    deepseek_api_key: str | None,
    deepseek_base_url: str,
    deepseek_timeout: float,
    registry: ModelRegistryPort,
    governance: GovernancePort,
    tool_dispatcher: ToolDispatcher | None = None,
    pipeline_config: ExecutionPipelineConfig | None = None,
    usage_store: UsageStorePort | None = None,
    docs_enabled: bool = False,
    founder_factory: "Callable[[ExecutionPipeline], FounderGovernance] | None" = None,
    run_scopes: RunScopeResolver | None = None,
    push: PushServices | None = None,
    background: BackgroundLoop | None = None,
    credentials: "CredentialVault | None" = None,
) -> "FastAPI":
    @asynccontextmanager
    async def lifespan(_: "FastAPI") -> AsyncIterator[None]:
        if background is not None:
            background.start()
        yield
        if background is not None:
            background.stop()

    app = FastAPI(
        title="AI-COS Gateway",
        docs_url="/docs" if docs_enabled else None,
        redoc_url=None,
        lifespan=lifespan,
    )

    adapters = {}
    if deepseek_api_key:
        adapters["deepseek"] = DeepSeekAdapter(
            api_key=deepseek_api_key,
            base_url=deepseek_base_url,
            timeout=deepseek_timeout,
        )

    track_usage = TrackUsage(usage_store) if usage_store is not None else None

    pipeline = ExecutionPipeline(
        adapters=adapters,
        governance=governance,
        config=pipeline_config,
        track_usage=track_usage,
        run_scopes=run_scopes,
    )

    app.state.internal_secret = internal_secret
    app.state.route_request = RouteRequest(registry)
    app.state.pipeline = pipeline

    install_error_handlers(app)

    @app.get("/health/live", include_in_schema=False)
    def live() -> dict[str, str]:
        return {"status": "ok"}

    app.include_router(model_router)
    if tool_dispatcher is not None:
        # The dispatcher carries its own GovernancePort; tool routes do not
        # exist without it.
        app.state.tool_dispatcher = tool_dispatcher
        app.include_router(tool_router)
    if founder_factory is not None:
        app.state.founder = founder_factory(pipeline)
        app.include_router(founder_router)
        app.include_router(approval_router)
    app.state.push = push
    app.state.background = background
    app.state.credentials = credentials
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
            # The 80% and 100% alerts become budget-threshold notifications.
            alerts=NotifyingBudgetAlerts(
                LoggingBudgetNotifier(), Notify(SqlNotificationOutbox(app_engine))
            ),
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


def build_founder_governance(
    app_engine: Engine, governance_engine: Engine, governance: GovernancePort, webauthn_settings
) -> Callable[[ExecutionPipeline], FounderGovernance]:
    """Founder governance on the governance identity; sessions and passkeys are
    read with the app role."""
    from core.governance.application.founder_actions import (
        DecideApproval,
        EmergencyControl,
        SetBudgetCap,
    )
    from core.governance.infrastructure.sql_governance import (
        SqlApprovalStore,
        SqlAuditLog,
        SqlBudgetStore,
        SqlEmergencyStateStore,
        SqlGovernanceReader,
        SqlPolicyStore,
        SqlSpendReader,
    )
    from core.identity.application.use_cases import Ceremonies, Sessions
    from core.identity.infrastructure.sql_identity import SqlIdentityStore
    from core.identity.infrastructure.webauthn_adapter import PyWebAuthnAdapter

    approvals = SqlApprovalStore(governance_engine)
    audit = SqlAuditLog(governance_engine)
    budgets = SqlBudgetStore(governance_engine)
    emergency = SqlEmergencyStateStore(governance_engine)
    identity = SqlIdentityStore(app_engine)
    webauthn = PyWebAuthnAdapter(
        webauthn_settings.webauthn_rp_id,
        webauthn_settings.webauthn_rp_name,
        webauthn_settings.origins,
    )

    def factory(pipeline: ExecutionPipeline) -> FounderGovernance:
        return FounderGovernance(
            governance=governance,
            approvals=approvals,
            budgets=budgets,
            spend=SqlSpendReader(app_engine),
            emergency=emergency,
            policy=SqlPolicyStore(governance_engine),
            reader=SqlGovernanceReader(governance_engine),
            sessions=Sessions(identity),
            ceremonies=Ceremonies(identity, webauthn),
            decide=DecideApproval(approvals, audit),
            approval_notifier=ApprovalNotifier(Notify(SqlNotificationOutbox(app_engine))),
            set_budget=SetBudgetCap(budgets, audit),
            emergency_control=EmergencyControl(emergency, audit),
            providers=pipeline,
        )

    return factory


def create_app_from_env(app_engine: Engine, governance_engine: Engine) -> "FastAPI":
    """Build the gateway app wired to live database engines.

    Governance is always wired; there is no ungoverned gateway. Called by the
    gateway process entry-point; not used in unit tests.
    """
    from apps.gateway.config import GatewaySettings
    from core.model_router.infrastructure.sql_registry import SqlModelRegistry
    from core.model_router.infrastructure.sql_usage import SqlUsageStore

    from apps.gateway.execution.credentials import build_vault
    from core.foundation.config import WebAuthnSettings
    from core.governance.infrastructure.sql_governance import SqlAuditLog
    from core.governance.infrastructure.sql_governance import SqlRunScopeResolver

    gw = GatewaySettings()
    webauthn = WebAuthnSettings()
    governance = build_governance(app_engine, governance_engine)
    push = build_push(app_engine, gw, webauthn)

    return create_app(
        internal_secret=gw.internal_secret.get_secret_value(),
        deepseek_api_key=(
            gw.deepseek_api_key.get_secret_value() if gw.deepseek_api_key else None
        ),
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
        founder_factory=build_founder_governance(
            app_engine, governance_engine, governance, webauthn
        ),
        run_scopes=SqlRunScopeResolver(app_engine),
        push=push,
        background=build_background(app_engine, push),
        credentials=build_vault(gw.credentials_file, SqlAuditLog(governance_engine)),
    )


def build_push(app_engine: Engine, gw, webauthn) -> PushServices:
    """Push delivery when VAPID keys are configured; otherwise subscriptions
    are kept and notifications expire unsent."""
    import httpx

    from core.notifications.infrastructure.sql_notifications import SqlSubscriptionStore
    from core.notifications.infrastructure.web_push import WebPushSender

    subscriptions = SqlSubscriptionStore(app_engine)
    if gw.vapid_private_key is None or not gw.vapid_private_key.get_secret_value():
        return PushServices(subscriptions=subscriptions, sender=None, public_key=None)
    sender = WebPushSender(
        httpx.Client(timeout=10.0),
        gw.vapid_private_key.get_secret_value(),
        gw.vapid_subject or webauthn.origins[0],
    )
    return PushServices(subscriptions=subscriptions, sender=sender, public_key=sender.public_key)


def build_background(app_engine: Engine, push: PushServices) -> BackgroundLoop:
    """Outbox delivery and health alerts (Phase 1 readiness check)."""
    from core.health.application.check_readiness import CheckReadiness
    from core.health.infrastructure.sql_probe import SqlDatabaseProbe
    from core.notifications.application.use_cases import DispatchNotifications, HealthWatch

    outbox = SqlNotificationOutbox(app_engine)
    return BackgroundLoop([
        DispatchNotifications(outbox, push.subscriptions, push.sender).execute,
        HealthWatch(CheckReadiness(SqlDatabaseProbe(app_engine)), push.subscriptions,
                    push.sender).execute,
    ])
