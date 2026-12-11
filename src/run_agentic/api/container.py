"""Composition root for agent management: wires ports to adapters.

Trusted Python handlers and extra runtime providers are supplied by the *host application* when
it creates the app (``create_app(python_handlers=...)``). Both registries are frozen here, before
the first request, and nothing in the HTTP API can modify them.
"""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta

from run_agentic.application.agent_factory import AgentFactory
from run_agentic.application.agent_registry import AgentRegistryService
from run_agentic.application.execute_registered_agent import ExecuteRegisteredAgentUseCase
from run_agentic.application.execution_history import (
    ExecutionHistoryService,
    ReconcileStaleExecutionsUseCase,
)
from run_agentic.application.limits import PayloadLimits, SchemaLimits
from run_agentic.application.ports import (
    AgentRepository,
    ExecutionHistoryRepository,
    ReadinessProbe,
    RuntimeProvider,
)
from run_agentic.application.python_handlers import (
    PythonAgentHandler,
    PythonHandlerRegistry,
    build_frozen_registry,
)
from run_agentic.application.readiness import ReadinessService
from run_agentic.application.schema_cache import CompiledSchemaCache
from run_agentic.application.validation_executor import ValidationExecutor
from run_agentic.core.config import Settings
from run_agentic.infrastructure.in_memory_agent_repository import InMemoryAgentRepository
from run_agentic.infrastructure.in_memory_execution_history import InMemoryExecutionHistory
from run_agentic.infrastructure.json_schema_validator import JsonSchemaValidatorAdapter
from run_agentic.infrastructure.memory_readiness import MemoryReadinessProbe
from run_agentic.infrastructure.runtimes.mock_json import MockJsonRuntimeProvider
from run_agentic.infrastructure.runtimes.python_handler import PythonHandlerRuntimeProvider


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


def build_memory_persistence(settings: Settings) -> PersistenceBundle:
    repository = InMemoryAgentRepository()
    history = InMemoryExecutionHistory(
        capacity=settings.memory_execution_history_limit,
        pressure_grace=timedelta(seconds=settings.execution_recovery_grace_seconds),
    )
    return PersistenceBundle(repository, history, MemoryReadinessProbe(repository, history))


def build_postgres_persistence(settings: Settings) -> PersistenceBundle:
    """Both repositories share one ``PostgresDatabase`` (one engine, pool and session factory).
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
    from run_agentic.infrastructure.postgres.startup import (
        PostgresReadinessProbe,
        verify_database_startup,
    )

    database = PostgresDatabase(postgres_config_from_settings(settings))
    startup_timeout = settings.database_connect_timeout_seconds + (
        settings.database_statement_timeout_ms / 1000 * 2
    )

    async def verify() -> None:
        await verify_database_startup(database, timeout_seconds=startup_timeout)

    return PersistenceBundle(
        repository=PostgresAgentRepository(database),
        history=PostgresExecutionHistoryRepository(database),
        readiness=PostgresReadinessProbe(database),
        verify_startup=verify,
        aclose=database.aclose,
    )


def build_persistence(settings: Settings) -> PersistenceBundle:
    """Select the storage backend from settings. There is never a silent fallback to memory."""
    if settings.repository_backend == "postgresql":
        return build_postgres_persistence(settings)
    return build_memory_persistence(settings)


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
                if self.persistence.aclose is not None:
                    await self.persistence.aclose()


def build_container(
    settings: Settings,
    python_handlers: Mapping[str, PythonAgentHandler] | None = None,
    runtime_providers: Sequence[RuntimeProvider] = (),
    *,
    persistence: PersistenceBundle | None = None,
) -> Container:
    persistence = persistence or build_persistence(settings)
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
    factory = AgentFactory(
        [
            MockJsonRuntimeProvider(),
            PythonHandlerRuntimeProvider(handler_registry),
            *runtime_providers,
        ]
    )
    registry = AgentRegistryService(
        repository,
        factory,
        validator,
        max_timeout_seconds=settings.execution_timeout_seconds,
    )
    validation_executor = ValidationExecutor(settings.max_concurrent_validations)
    executor = ExecuteRegisteredAgentUseCase(
        repository,
        factory,
        validator,
        default_timeout_seconds=settings.execution_timeout_seconds,
        payload_limits=PayloadLimits(
            max_bytes=settings.max_payload_bytes,
            max_depth=settings.max_payload_depth,
            max_nodes=settings.max_payload_nodes,
            max_validation_work=settings.max_validation_work,
        ),
        cache=CompiledSchemaCache(settings.compiled_schema_cache_size),
        validation_executor=validation_executor,
        history=persistence.history,
        history_write_timeout_seconds=settings.execution_history_write_timeout_seconds,
    )
    return Container(
        repository=repository,
        factory=factory,
        registry=registry,
        executor=executor,
        handler_registry=handler_registry,
        validation_executor=validation_executor,
        persistence=persistence,
        history=ExecutionHistoryService(persistence.history),
        reconciler=ReconcileStaleExecutionsUseCase(
            persistence.history,
            default_grace_seconds=settings.execution_recovery_grace_seconds,
        ),
        readiness=ReadinessService(
            persistence.readiness, timeout_seconds=settings.readiness_timeout_seconds
        ),
    )
