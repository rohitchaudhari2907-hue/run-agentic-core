"""Liveness endpoint."""

from fastapi import APIRouter

from run_agentic import __version__
from run_agentic.api.dependencies import SettingsDep
from run_agentic.api.schemas import HealthResponse

router = APIRouter(tags=["Health"])


@router.get(
    "/health",
    response_model=HealthResponse,
    summary="Liveness check",
    description=(
        "Returns 200 while the process is running. This is a liveness probe only; it does not "
        "check dependencies (readiness checks arrive with the persistence milestone)."
    ),
)
async def health(settings: SettingsDep) -> HealthResponse:
    return HealthResponse(
        service="run-agentic-core", version=__version__, environment=settings.environment
    )
