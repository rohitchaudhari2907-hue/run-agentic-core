"""Runtime discovery endpoint."""

from fastapi import APIRouter

from run_agentic.api.dependencies import AgentFactoryDep, RegistryServiceDep
from run_agentic.api.schemas_agents import RuntimeInfo, RuntimesResponse
from run_agentic.domain.json_types import thaw_json

router = APIRouter(prefix="/runtimes", tags=["Agent Management"])


@router.get(
    "",
    response_model=RuntimesResponse,
    summary="List supported runtime types and agent roles",
    description=(
        "Runtime types are registered by the host application at startup. Each entry describes "
        "the `runtime_config` accepted by agents of that type."
    ),
)
async def list_runtimes(factory: AgentFactoryDep, service: RegistryServiceDep) -> RuntimesResponse:
    return RuntimesResponse(
        items=[
            RuntimeInfo(
                type=d.runtime_type,
                description=d.description,
                runtime_config_schema=thaw_json(d.runtime_config_schema),
                details=thaw_json(d.details),
            )
            for d in factory.describe()
        ],
        supported_roles=list(service.supported_roles),
    )
