"""Application factory.

Run with: ``uvicorn run_agentic.main:create_app --factory --host 127.0.0.1 --port 8000``
"""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from run_agentic import __version__
from run_agentic.api.errors import register_exception_handlers
from run_agentic.api.middleware import CorrelationIdMiddleware
from run_agentic.api.v1.router import api_v1_router
from run_agentic.core.config import Settings
from run_agentic.core.logging import configure_logging

logger = logging.getLogger(__name__)

_TAGS = [
    {"name": "Health", "description": "Service liveness."},
    {"name": "Agents", "description": "Agent execution."},
]


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the FastAPI application. Pass ``settings`` explicitly in tests."""
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        configure_logging(settings)
        logger.info(
            "application starting",
            extra={"environment": settings.environment, "version": __version__},
        )
        yield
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
    app.add_middleware(CorrelationIdMiddleware)
    register_exception_handlers(app)
    app.include_router(api_v1_router)
    return app
