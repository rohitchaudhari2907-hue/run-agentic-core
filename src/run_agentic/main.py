"""Application factory.

Run with: ``uvicorn run_agentic.main:create_app --factory --host 127.0.0.1 --port 8000``
"""

import logging
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager

from fastapi import FastAPI

from run_agentic import __version__
from run_agentic.api.container import PersistenceBundle, build_container
from run_agentic.api.errors import register_exception_handlers
from run_agentic.api.middleware import BodySizeLimitMiddleware, CorrelationIdMiddleware
from run_agentic.api.v1.router import api_v1_router
from run_agentic.application.llm_gateway import LlmGateway
from run_agentic.application.ports import RuntimeProvider
from run_agentic.application.python_handlers import PythonAgentHandler
from run_agentic.application.python_tools import PythonTool
from run_agentic.core.config import Settings
from run_agentic.core.logging import configure_logging
from run_agentic.domain.errors import StartupFailedError

logger = logging.getLogger(__name__)

_TAGS = [
    {"name": "Health", "description": "Service liveness and readiness."},
    {"name": "Executions", "description": "Read-only execution history."},
    {"name": "Agents", "description": "Agent execution."},
    {
        "name": "Prompt Registry",
        "description": "Register, version, publish, archive and preview prompt templates (M5). "
        "Storage is in memory (lost on restart) until PostgreSQL support arrives in a later phase.",
    },
    {
        "name": "Tool Registry",
        "description": "Register, version, publish and archive tools (M5). Tools cannot be "
        "invoked over HTTP. Storage is in memory (lost on restart) until PostgreSQL support "
        "arrives in a later phase.",
    },
    {
        "name": "Agent Management",
        "description": "Register, version, publish, archive and execute agents. "
        "State is durable with the PostgreSQL backend and lost on restart in memory mode.",
    },
]


def create_app(
    settings: Settings | None = None,
    *,
    python_handlers: Mapping[str, PythonAgentHandler] | None = None,
    python_tools: Mapping[str, PythonTool] | None = None,
    runtime_providers: Sequence[RuntimeProvider] = (),
    persistence: PersistenceBundle | None = None,
    llm_gateway: LlmGateway | None = None,
) -> FastAPI:
    """Build the FastAPI application. Pass ``settings`` explicitly in tests.

    ``python_handlers``, ``python_tools`` and ``runtime_providers`` are the only way to add custom
    Python agents, tool functions and runtime types. They are frozen at startup; there is no HTTP
    API to register them.
    ``persistence`` lets the host (and tests) supply the repository, execution history and
    readiness probe; by default they are built from ``settings.repository_backend``.
    ``llm_gateway`` lets the host (and tests) supply LLM provider adapters; by default the enabled
    providers are built from ``settings.llm_providers``.
    """
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        configure_logging(settings, app.state.container.llm_gateway.secret_values())
        logger.info(
            "application starting",
            extra={"environment": settings.environment, "version": __version__},
        )
        container = app.state.container
        try:
            verify = container.persistence.verify_startup
            if verify is not None:
                # Connectivity, runtime-role privileges and the exact schema revision, before any
                # recovery write. A failure aborts startup: no fallback, no automatic migration.
                try:
                    await verify()
                except StartupFailedError as exc:
                    logger.error("startup failed", extra={"reason": exc.reason})
                    raise
            # Startup recovery: executions left RUNNING past deadline plus grace (a crash, or a
            # failed terminal write) become INTERRUPTED. Never replayed. Operators can repeat this
            # at any time with `python -m run_agentic reconcile-executions`.
            report = await container.reconciler.run()
            if report.reconciled:
                logger.warning(
                    "startup recovery marked executions interrupted",
                    extra={"count": report.reconciled},
                )
            yield
        finally:
            await container.aclose()
        logger.info("application stopped")

    app = FastAPI(
        title="RUN Agentic Core",
        version=__version__,
        summary="Reusable, provider-independent enterprise Agentic AI framework.",
        openapi_tags=_TAGS,
        docs_url="/docs" if settings.docs_enabled else None,
        redoc_url="/redoc" if settings.docs_enabled else None,
        openapi_url="/openapi.json" if settings.docs_enabled else None,
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.container = build_container(
        settings,
        python_handlers,
        runtime_providers,
        persistence=persistence,
        llm_gateway=llm_gateway,
        python_tools=python_tools,
    )
    # Added first so it sits inside CorrelationIdMiddleware (which must be outermost).
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=settings.max_request_body_bytes)
    app.add_middleware(CorrelationIdMiddleware)
    register_exception_handlers(app)
    app.include_router(api_v1_router)
    return app
