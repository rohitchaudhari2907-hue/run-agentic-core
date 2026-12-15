"""Composition root for agent management: wires ports to adapters.

Trusted Python handlers and extra runtime providers are supplied by the *host application* when
it creates the app (``create_app(python_handlers=...)``). Both registries are frozen here, before
the first request, and nothing in the HTTP API can modify them.
"""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta

from run_agentic.application.agent_factory import AgentFactory
from run_agentic.application.agent_registry import AgentRegistryService
from run_agentic.application.delegate_pins import DelegatePinService
from run_agentic.application.delegator import DelegationPolicy
from run_agentic.application.execute_registered_agent import ExecuteRegisteredAgentUseCase
from run_agentic.application.execution_history import (
    ExecutionHistoryService,
    ReconcileStaleExecutionsUseCase,
)
from run_agentic.application.limits import PayloadLimits, SchemaLimits
from run_agentic.application.llm_config import LlmPolicy, usd_to_micros
from run_agentic.application.llm_gateway import LlmGateway
from run_agentic.application.ports import (
    AgentRepository,
    DelegationRepository,
    ExecutionHistoryRepository,
    LlmProviderClient,
    McpToolExecutor,
    PromptRepository,
    ReadinessProbe,
    RunRepository,
    RuntimeProvider,
    ToolExecutor,
    ToolInvocationRepository,
    ToolRepository,
)
from run_agentic.application.prompt_pins import PromptPinService
from run_agentic.application.prompt_registry import PromptRegistryService
from run_agentic.application.python_handlers import (
    PythonAgentHandler,
    PythonHandlerRegistry,
    build_frozen_registry,
)
from run_agentic.application.python_tools import (
    PythonTool,
    PythonToolRegistry,
    build_frozen_tool_registry,
)
from run_agentic.application.readiness import ReadinessService
from run_agentic.application.schema_cache import CompiledSchemaCache
from run_agentic.application.tool_invoker import ToolInvokerFactory, ToolPolicy
from run_agentic.application.tool_pins import ToolPinService
from run_agentic.application.tool_registry import ToolRegistryService
from run_agentic.application.validation_executor import ValidationExecutor
from run_agentic.core.config import ProviderCredentials, Settings
from run_agentic.domain.tool_connections import ToolConnection
from run_agentic.domain.tools import ToolKind
from run_agentic.infrastructure.in_memory_agent_repository import InMemoryAgentRepository
from run_agentic.infrastructure.in_memory_execution_history import InMemoryExecutionHistory
from run_agentic.infrastructure.in_memory_prompt_repository import InMemoryPromptRepository
from run_agentic.infrastructure.in_memory_tool_repository import InMemoryToolRepository
from run_agentic.infrastructure.json_schema_validator import JsonSchemaValidatorAdapter
from run_agentic.infrastructure.llm.price_table import PriceTableError, load_price_table
from run_agentic.infrastructure.memory_readiness import MemoryReadinessProbe
from run_agentic.infrastructure.runtimes.llm import LlmRuntimeProvider
from run_agentic.infrastructure.runtimes.mock_json import MockJsonRuntimeProvider
from run_agentic.infrastructure.runtimes.python_handler import PythonHandlerRuntimeProvider
from run_agentic.infrastructure.runtimes.workflow import WorkflowRuntimeProvider
from run_agentic.infrastructure.tool_connections_file import (
    ToolConnectionsError,
    load_tool_connections,
)


@dataclass(frozen=True, slots=True)
class PersistenceBundle:
    """The storage-backed collaborators selected by ``Settings.repository_backend``.

    ``build_persistence`` creates one from settings; hosts and tests may pass their own to
    ``create_app(persistence=...)``.
    """

    repository: AgentRepository
    history: ExecutionHistoryRepository
    readiness: ReadinessProbe
    verify_startup: Callable[[], Awaitable[None]] | None = None
    """Awaited once by the lifespan before serving (raises ``StartupFailedError``)."""
    aclose: Callable[[], Awaitable[None]] | None = None
    """Releases connections (PostgreSQL); safe to call more than once."""
    prompts: PromptRepository | None = None
    """M5 prompt storage. ``None`` (a host's own bundle) means there is none: the prompt
    endpoints then answer 503 instead of silently using memory."""
    tools: ToolRepository | None = None
    """M5 tool storage, with the same rule as ``prompts``."""
    tool_invocations: ToolInvocationRepository | None = None
    """M5 record-before-dispatch log. Without it no tool can be invoked."""
    delegations: DelegationRepository | None = None
    """M6 parent/child records. Without them supervisor execution is refused."""
    runs: RunRepository | None = None
    """M6 Phase 6 runs, checkpoints and request keys. Without them there is no idempotency or
    resume (a request key is then refused rather than ignored)."""


def build_memory_persistence(settings: Settings) -> PersistenceBundle:
    repository = InMemoryAgentRepository()
    history = InMemoryExecutionHistory(
        capacity=settings.memory_execution_history_limit,
        pressure_grace=timedelta(seconds=settings.execution_recovery_grace_seconds),
    )
    return PersistenceBundle(
        repository,
        history,
        MemoryReadinessProbe(repository, history),
        prompts=InMemoryPromptRepository(),
        tools=InMemoryToolRepository(),
        tool_invocations=history,  # calls live with their execution
        delegations=history,  # and so do delegations
        runs=history,  # and runs, checkpoints and request keys
    )


def build_postgres_persistence(settings: Settings) -> PersistenceBundle:
    """All repositories share one ``PostgresDatabase`` (one engine, pool and session factory).
    Nothing connects until the lifespan's startup check.

    The PostgreSQL modules are imported here, not at module level, so that memory mode never
    imports SQLAlchemy or a database driver (tested in ``test_packaging``)."""
    from run_agentic.api.database_config import postgres_config_from_settings
    from run_agentic.infrastructure.postgres.agent_repository import (
        PostgresAgentRepository,
    )
    from run_agentic.infrastructure.postgres.database import PostgresDatabase
    from run_agentic.infrastructure.postgres.execution_history import (
        PostgresExecutionHistoryRepository,
    )
    from run_agentic.infrastructure.postgres.prompt_repository import (
        PostgresPromptRepository,
    )
    from run_agentic.infrastructure.postgres.startup import (
        PostgresReadinessProbe,
        verify_database_startup,
    )
    from run_agentic.infrastructure.postgres.tool_repository import (
        PostgresToolRepository,
    )

    database = PostgresDatabase(postgres_config_from_settings(settings))
    startup_timeout = settings.database_connect_timeout_seconds + (
        settings.database_statement_timeout_ms / 1000 * 2
    )

    async def verify() -> None:
        await verify_database_startup(database, timeout_seconds=startup_timeout)

    history = PostgresExecutionHistoryRepository(database)
    return PersistenceBundle(
        repository=PostgresAgentRepository(database),
        history=history,
        readiness=PostgresReadinessProbe(database),
        verify_startup=verify,
        aclose=database.aclose,
        prompts=PostgresPromptRepository(database),
        tools=PostgresToolRepository(database),
        tool_invocations=history,  # calls live with their execution, as in memory
        delegations=history,  # and delegations link to theirs (revision 0004)
        runs=history,  # runs, checkpoints, request keys and reservations (revision 0006)
    )


def build_persistence(settings: Settings) -> PersistenceBundle:
    """Select the storage backend from settings. There is never a silent fallback to memory."""
    if settings.repository_backend == "postgresql":
        return build_postgres_persistence(settings)
    return build_memory_persistence(settings)


def llm_policy_from_settings(settings: Settings) -> LlmPolicy:
    cap = settings.llm_max_cost_per_execution_usd
    return LlmPolicy(
        enabled_providers=settings.enabled_llm_providers,
        allowed_models=settings.allowed_llm_models,
        fallback_enabled=settings.llm_fallback_enabled,
        max_attempts=settings.llm_max_attempts,
        max_output_tokens=settings.llm_max_output_tokens,
        max_cost_micros=usd_to_micros(cap) if cap is not None else None,
        min_attempt_seconds=settings.llm_min_attempt_seconds,
        validation_reserve_seconds=settings.llm_validation_reserve_seconds,
        retry_base_delay_seconds=settings.llm_retry_base_delay_seconds,
        retry_max_delay_seconds=settings.llm_retry_max_delay_seconds,
    )


def build_llm_client(provider: str, settings: Settings) -> LlmProviderClient:
    """Create the adapter of one enabled provider. Vendor SDKs are imported here, lazily, so that
    a server without that provider enabled never imports its SDK (tested in test_packaging)."""
    if provider == "fake":
        from run_agentic.infrastructure.llm.fake import FakeLlmProvider

        return FakeLlmProvider()
    if provider == "openai":
        try:  # the SDK is an optional extra: a missing one is a clear startup error, not an import
            from run_agentic.infrastructure.llm.openai_responses import OpenAiResponsesProvider
        except ImportError:
            msg = (
                "RUN_AGENTIC_LLM_PROVIDERS enables 'openai', but the 'openai' extra is not "
                "installed."
            )
            raise ValueError(msg) from None
        key = ProviderCredentials().openai_api_key  # type: ignore[call-arg]
        return OpenAiResponsesProvider(key.get_secret_value() if key else None)
    if provider == "anthropic":
        try:  # optional extra, as for OpenAI
            from run_agentic.infrastructure.llm.anthropic_messages import AnthropicMessagesProvider
        except ImportError:
            msg = (
                "RUN_AGENTIC_LLM_PROVIDERS enables 'anthropic', but the 'anthropic' extra is "
                "not installed."
            )
            raise ValueError(msg) from None
        anthropic_key = ProviderCredentials().anthropic_api_key  # type: ignore[call-arg]
        return AnthropicMessagesProvider(
            anthropic_key.get_secret_value() if anthropic_key else None
        )
    if provider == "bedrock":
        try:  # optional extra, as for the other providers
            from run_agentic.infrastructure.llm.bedrock_converse import BedrockConverseProvider
        except ImportError:
            msg = (
                "RUN_AGENTIC_LLM_PROVIDERS enables 'bedrock', but the 'bedrock' extra is not "
                "installed."
            )
            raise ValueError(msg) from None
        return BedrockConverseProvider(  # credentials: the AWS default chain, resolved lazily
            settings.llm_bedrock_region,
            read_timeout_seconds=float(settings.execution_timeout_seconds),
        )
    msg = f"The LLM provider adapter '{provider}' is not available in this build."
    raise ValueError(msg)


def build_llm_gateway(
    settings: Settings, clients: Mapping[str, LlmProviderClient] | None = None
) -> LlmGateway:
    """``clients`` lets hosts and tests supply adapters; by default they come from settings."""
    if clients is None:
        clients = {
            name: build_llm_client(name, settings) for name in settings.enabled_llm_providers
        }
    prices = None
    if settings.llm_price_table_path is not None:
        try:
            prices = load_price_table(settings.llm_price_table_path)
        except PriceTableError as error:  # name the setting; the message holds no file content
            msg = f"RUN_AGENTIC_LLM_PRICE_TABLE_PATH: {error}"
            raise PriceTableError(msg) from None
    return LlmGateway(clients, llm_policy_from_settings(settings), prices)


@dataclass(frozen=True, slots=True)
class Container:
    repository: AgentRepository
    factory: AgentFactory
    registry: AgentRegistryService
    executor: ExecuteRegisteredAgentUseCase
    handler_registry: PythonHandlerRegistry
    validation_executor: ValidationExecutor
    persistence: PersistenceBundle
    history: ExecutionHistoryService
    reconciler: ReconcileStaleExecutionsUseCase
    readiness: ReadinessService
    llm_gateway: LlmGateway | None = None
    prompt_registry: PromptRegistryService | None = None
    python_tools: PythonToolRegistry | None = None
    tool_registry: ToolRegistryService | None = None
    tool_invokers: ToolInvokerFactory | None = None
    """Creates the per-execution invoker handed to Python agent handlers."""
    tool_connections: Mapping[str, ToolKind] = field(default_factory=dict)
    """Names and kinds of the operator's connections (never their addresses)."""
    tool_executor: ToolExecutor | None = None
    mcp_executor: McpToolExecutor | None = None

    def close(self) -> None:
        """Release background resources (called when the application stops)."""
        self.validation_executor.shutdown()

    async def aclose(self) -> None:
        """Orderly shutdown, also after a partially failed startup: wait (bounded) for
        outstanding history writes, stop the validation executor, then close the database. Each
        step runs even if an earlier one fails."""
        try:
            await self.executor.drain()
        finally:
            try:
                self.close()
            finally:
                try:
                    if self.tool_executor is not None:
                        await self.tool_executor.aclose()  # REST tool HTTP client
                    if self.mcp_executor is not None:
                        await self.mcp_executor.aclose()
                    if self.llm_gateway is not None:
                        await self.llm_gateway.aclose()  # provider HTTP clients
                finally:
                    if self.persistence.aclose is not None:
                        await self.persistence.aclose()


def build_tool_connections(
    settings: Settings,
) -> tuple[dict[str, ToolConnection], ToolExecutor | None, McpToolExecutor | None]:
    """The operator's connections file and a client for each kind of service it names."""
    if settings.tools_connections_file is None:
        return {}, None, None
    try:
        connections = load_tool_connections(
            settings.tools_connections_file, production=settings.environment == "production"
        )
    except ToolConnectionsError as error:  # names the setting; holds no file content
        msg = f"RUN_AGENTIC_TOOLS_CONNECTIONS_FILE: {error}"
        raise ToolConnectionsError(msg) from None
    kinds = {c.kind for c in connections.values()}
    rest: ToolExecutor | None = None
    mcp: McpToolExecutor | None = None
    if ToolKind.REST in kinds:
        try:  # imported only here: the base install has no HTTP client
            from run_agentic.infrastructure.rest_tool_executor import HttpRestExecutor
        except ImportError:
            msg = "REST connections need the 'rest' extra: install run-agentic-core[rest]."
            raise ToolConnectionsError(msg) from None
        rest = HttpRestExecutor(connections)
    if ToolKind.MCP in kinds:
        try:  # likewise the MCP SDK
            from run_agentic.infrastructure.mcp_tool_executor import McpExecutor
        except ImportError:
            msg = "MCP connections need the 'mcp' extra: install run-agentic-core[mcp]."
            raise ToolConnectionsError(msg) from None
        mcp = McpExecutor(connections)
    return connections, rest, mcp


def tool_policy_from_settings(settings: Settings) -> ToolPolicy:
    return ToolPolicy(
        enabled_kinds=frozenset(ToolKind(kind) for kind in settings.enabled_tool_kinds),
        max_argument_bytes=settings.tools_max_argument_bytes,
        max_result_bytes=settings.tools_max_result_bytes,
        default_timeout_seconds=settings.tools_default_timeout_seconds,
        min_invocation_seconds=settings.tools_min_invocation_seconds,
        max_invocations=settings.tools_max_invocations_per_execution,
    )


def delegation_policy_from_settings(settings: Settings) -> DelegationPolicy:
    cap = settings.orchestration_max_cost_per_run_usd
    return DelegationPolicy(
        max_depth=settings.orchestration_max_depth,
        max_delegations=settings.orchestration_max_delegations,
        max_parallel=settings.orchestration_max_parallel_branches,
        max_attempts=settings.orchestration_max_step_attempts,
        checkpoint_retention_seconds=settings.orchestration_checkpoint_retention_seconds,
        idempotency_retention_seconds=settings.idempotency_retention_seconds,
        max_run_cost_micros=usd_to_micros(cap) if cap is not None else None,
        disabled_agents=settings.disabled_agent_keys,
    )


def build_container(
    settings: Settings,
    python_handlers: Mapping[str, PythonAgentHandler] | None = None,
    runtime_providers: Sequence[RuntimeProvider] = (),
    *,
    persistence: PersistenceBundle | None = None,
    llm_gateway: LlmGateway | None = None,
    python_tools: Mapping[str, PythonTool] | None = None,
) -> Container:
    persistence = persistence or build_persistence(settings)
    gateway = llm_gateway or build_llm_gateway(settings)
    repository = persistence.repository
    validator = JsonSchemaValidatorAdapter(
        SchemaLimits(
            max_bytes=settings.max_schema_bytes,
            max_nodes=settings.max_schema_nodes,
            max_depth=settings.max_schema_depth,
            max_combinator_depth=settings.max_schema_combinator_depth,
            max_combinator_branches=settings.max_schema_combinator_branches,
        )
    )
    handler_registry = build_frozen_registry((python_handlers or {}).items())
    tool_functions = build_frozen_tool_registry(python_tools)
    connections, rest_executor, mcp_executor = build_tool_connections(settings)
    connection_kinds = {name: c.kind for name, c in connections.items()}
    factory = AgentFactory(
        [
            MockJsonRuntimeProvider(),
            PythonHandlerRuntimeProvider(handler_registry),
            WorkflowRuntimeProvider(),
            LlmRuntimeProvider(
                gateway,
                PromptPinService(
                    persistence.prompts, max_rendered_chars=settings.prompts_max_rendered_chars
                ),
            ),
            *runtime_providers,
        ]
    )
    registry = AgentRegistryService(
        repository,
        factory,
        validator,
        max_timeout_seconds=settings.execution_timeout_seconds,
        tool_pins=ToolPinService(persistence.tools),
        delegate_pins=DelegatePinService(repository, max_depth=settings.orchestration_max_depth),
    )
    validation_executor = ValidationExecutor(settings.max_concurrent_validations)
    payload_limits = PayloadLimits(
        max_bytes=settings.max_payload_bytes,
        max_depth=settings.max_payload_depth,
        max_nodes=settings.max_payload_nodes,
        max_validation_work=settings.max_validation_work,
    )
    schema_cache = CompiledSchemaCache(settings.compiled_schema_cache_size)
    tool_invokers = ToolInvokerFactory(
        persistence.tools,
        persistence.tool_invocations,
        tool_functions,
        validator,
        policy=tool_policy_from_settings(settings),
        payload_limits=payload_limits,
        cache=schema_cache,
        validation_executor=validation_executor,
        write_timeout_seconds=settings.execution_history_write_timeout_seconds,
        rest_executor=rest_executor,
        mcp_executor=mcp_executor,
    )
    executor = ExecuteRegisteredAgentUseCase(
        repository,
        factory,
        validator,
        default_timeout_seconds=settings.execution_timeout_seconds,
        payload_limits=payload_limits,
        cache=schema_cache,
        validation_executor=validation_executor,
        history=persistence.history,
        history_write_timeout_seconds=settings.execution_history_write_timeout_seconds,
        tool_invokers=tool_invokers,
        delegations=persistence.delegations,
        delegation_policy=delegation_policy_from_settings(settings),
        runs=persistence.runs,
    )
    return Container(
        repository=repository,
        factory=factory,
        registry=registry,
        executor=executor,
        handler_registry=handler_registry,
        validation_executor=validation_executor,
        persistence=persistence,
        history=ExecutionHistoryService(
            persistence.history,
            persistence.tool_invocations,
            persistence.delegations,
            persistence.runs,
        ),
        reconciler=ReconcileStaleExecutionsUseCase(
            persistence.history,
            runs=persistence.runs,
            default_grace_seconds=settings.execution_recovery_grace_seconds,
        ),
        readiness=ReadinessService(
            persistence.readiness, timeout_seconds=settings.readiness_timeout_seconds
        ),
        llm_gateway=gateway,
        prompt_registry=(
            PromptRegistryService(
                persistence.prompts, max_rendered_chars=settings.prompts_max_rendered_chars
            )
            if persistence.prompts is not None
            else None
        ),
        python_tools=tool_functions,
        tool_registry=(
            ToolRegistryService(
                persistence.tools,
                validator,
                tool_functions,
                connections=connection_kinds,
                mcp=mcp_executor,
                discovery_timeout_seconds=settings.tools_default_timeout_seconds,
            )
            if persistence.tools is not None
            else None
        ),
        tool_invokers=tool_invokers,
        tool_connections=connection_kinds,
        tool_executor=rest_executor,
        mcp_executor=mcp_executor,
    )
