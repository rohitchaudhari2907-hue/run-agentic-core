"""Liveness and readiness endpoints."""

from fastapi import APIRouter

from run_agentic import __version__
from run_agentic.api.dependencies import ReadinessServiceDep, SettingsDep
from run_agentic.api.schemas import ErrorResponse, HealthResponse
from run_agentic.api.schemas_executions import ReadinessResponse
from run_agentic.domain.errors import ErrorIssue, ServiceNotReadyError

router = APIRouter(tags=["Health"])


@router.get(
    "/health",
    response_model=HealthResponse,
    summary="Liveness check",
    description=(
        "Returns 200 while the process is running. This is a liveness probe only; it does not "
        "check dependencies (see `/health/ready`)."
    ),
)
async def health(settings: SettingsDep) -> HealthResponse:
    return HealthResponse(
        service="run-agentic-core", version=__version__, environment=settings.environment
    )


@router.get(
    "/health/ready",
    response_model=ReadinessResponse,
    summary="Readiness check",
    description=(
        "Verifies that the selected repository backend is usable, within the configured readiness "
        "timeout. Returns 503 `NOT_READY` otherwise. Responses never contain connection strings, "
        "credentials, SQL or driver messages."
    ),
    responses={503: {"model": ErrorResponse, "description": "The service is not ready."}},
)
async def ready(service: ReadinessServiceDep) -> ReadinessResponse:
    report = await service.check()
    if not report.ready:
        raise ServiceNotReadyError(
            details=[
                ErrorIssue(loc=(name,), msg=status, type="dependency")
                for name, status in report.checks.items()
                if status != "ok"
            ]
        )
    return ReadinessResponse(checks=dict(report.checks))
