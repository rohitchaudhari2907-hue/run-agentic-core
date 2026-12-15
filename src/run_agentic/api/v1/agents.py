"""Agent management and dynamic execution endpoints (M2)."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Path, Query, Response, status

from run_agentic.api.dependencies import RegisteredExecutorDep, RegistryServiceDep
from run_agentic.api.mappers import (
    model_run_fields,
    prompt_reference_info,
    to_agent_response,
    to_config_input,
    to_delegations,
    to_tool_calls,
    to_version_response,
)
from run_agentic.api.schemas import ErrorResponse
from run_agentic.api.schemas_agents import (
    AgentExecuteResponse,
    AgentListResponse,
    AgentResponse,
    ArchiveAgentRequest,
    ArchiveAgentResponse,
    CreateDraftRequest,
    ExecuteAgentRequest,
    RegisterAgentRequest,
    RegisterAgentResponse,
    SortOption,
    UpdateDraftRequest,
    VersionListResponse,
    VersionResponse,
    VersionRevisionRequest,
)
from run_agentic.application.agent_registry import RegisterAgentCommand
from run_agentic.core.context import get_correlation_id, new_correlation_id
from run_agentic.domain.agent_registry import (
    AgentLifecycleStatus,
    AgentQuery,
    AgentRole,
    summarize,
)
from run_agentic.domain.json_types import thaw_json

router = APIRouter(prefix="/agents", tags=["Agent Management"])

AgentId = Annotated[UUID, Path(description="Stable agent identifier (UUID).")]
VersionNumber = Annotated[int, Path(ge=1, description="Per-agent version number.")]

_ERROR = {"model": ErrorResponse}
_COMMON = {
    404: {**_ERROR, "description": "Agent or version not found."},
    409: {**_ERROR, "description": "Conflict: stale revision, lifecycle or archived-agent rule."},
    413: {**_ERROR, "description": "Request body too large."},
    422: {**_ERROR, "description": "Validation failed."},
}


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=RegisterAgentResponse,
    summary="Register an agent",
    description="Creates the agent and its first DRAFT version (number 1). The key must be unique.",
    responses={409: _COMMON[409], 413: _COMMON[413], 422: _COMMON[422]},
)
async def register_agent(
    body: RegisterAgentRequest, service: RegistryServiceDep, response: Response
) -> RegisterAgentResponse:
    snapshot = await service.register(
        RegisterAgentCommand(
            key=body.key,
            runtime_type=body.runtime_type,
            role=body.role,
            config=to_config_input(body.config),
        )
    )
    response.headers["Location"] = f"/api/v1/agents/{snapshot.agent.agent_id}"
    return RegisterAgentResponse(
        agent=to_agent_response(summarize(snapshot)),
        version=to_version_response(snapshot.versions[0]),
    )


@router.get(
    "",
    response_model=AgentListResponse,
    summary="List and search agents",
    description=(
        "Deterministic offset pagination (sorted by the chosen field, tie-broken by id). "
        "`q` is a case-insensitive substring match on key, display name and description."
    ),
    responses={422: _COMMON[422]},
)
async def list_agents(
    service: RegistryServiceDep,
    q: Annotated[str | None, Query(max_length=100)] = None,
    status_filter: Annotated[AgentLifecycleStatus | None, Query(alias="status")] = None,
    runtime_type: Annotated[str | None, Query(max_length=32)] = None,
    role: AgentRole | None = None,
    key: Annotated[str | None, Query(max_length=63)] = None,
    sort: SortOption = "key",
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> AgentListResponse:
    page = await service.list_agents(
        AgentQuery(
            text=q,
            status=status_filter,
            runtime_type=runtime_type,
            role=role,
            key=key,
            sort=sort,
            limit=limit,
            offset=offset,
        )
    )
    return AgentListResponse(
        items=[to_agent_response(item) for item in page.items],
        total=page.total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get(
    "/{agent_id}",
    response_model=AgentResponse,
    summary="Get an agent",
    responses={404: _COMMON[404]},
)
async def get_agent(agent_id: AgentId, service: RegistryServiceDep) -> AgentResponse:
    return to_agent_response(await service.get_agent(agent_id))


@router.post(
    "/{agent_id}/archive",
    response_model=ArchiveAgentResponse,
    summary="Archive an agent (irreversible)",
    description=(
        "Archives the agent and all its versions atomically. Archived agents cannot execute."
    ),
    responses={404: _COMMON[404], 409: _COMMON[409], 422: _COMMON[422]},
)
async def archive_agent(
    agent_id: AgentId, body: ArchiveAgentRequest, service: RegistryServiceDep
) -> ArchiveAgentResponse:
    snapshot = await service.archive_agent(
        agent_id, expected_agent_revision=body.expected_agent_revision
    )
    return ArchiveAgentResponse(
        agent=to_agent_response(summarize(snapshot)),
        versions=[to_version_response(v) for v in snapshot.versions],
    )


@router.get(
    "/{agent_id}/versions",
    response_model=VersionListResponse,
    summary="List versions",
    responses={404: _COMMON[404]},
)
async def list_versions(agent_id: AgentId, service: RegistryServiceDep) -> VersionListResponse:
    versions = await service.list_versions(agent_id)
    return VersionListResponse(items=[to_version_response(v) for v in versions])


@router.post(
    "/{agent_id}/versions",
    status_code=status.HTTP_201_CREATED,
    response_model=VersionResponse,
    summary="Create a draft version",
    description="Copies the base version (default: latest). At most one draft may exist per agent.",
    responses={404: _COMMON[404], 409: _COMMON[409], 422: _COMMON[422]},
)
async def create_draft(
    agent_id: AgentId, body: CreateDraftRequest, service: RegistryServiceDep, response: Response
) -> VersionResponse:
    draft = await service.create_draft(
        agent_id,
        expected_agent_revision=body.expected_agent_revision,
        base_version=body.base_version,
    )
    response.headers["Location"] = f"/api/v1/agents/{agent_id}/versions/{draft.number}"
    return to_version_response(draft)


@router.get(
    "/{agent_id}/versions/{number}",
    response_model=VersionResponse,
    summary="Get a version",
    responses={404: _COMMON[404]},
)
async def get_version(
    agent_id: AgentId, number: VersionNumber, service: RegistryServiceDep
) -> VersionResponse:
    return to_version_response(await service.get_version(agent_id, number))


@router.put(
    "/{agent_id}/versions/{number}",
    response_model=VersionResponse,
    summary="Replace a draft's configuration",
    description=(
        "Only DRAFT versions can change. `expected_revision` must match (optimistic locking)."
    ),
    responses={404: _COMMON[404], 409: _COMMON[409], 413: _COMMON[413], 422: _COMMON[422]},
)
async def update_draft(
    agent_id: AgentId, number: VersionNumber, body: UpdateDraftRequest, service: RegistryServiceDep
) -> VersionResponse:
    version = await service.update_draft(
        agent_id,
        number,
        expected_revision=body.expected_revision,
        config=to_config_input(body.config),
    )
    return to_version_response(version)


@router.post(
    "/{agent_id}/versions/{number}/publish",
    response_model=VersionResponse,
    summary="Publish a draft (immutable afterwards)",
    responses={404: _COMMON[404], 409: _COMMON[409], 422: _COMMON[422]},
)
async def publish_version(
    agent_id: AgentId,
    number: VersionNumber,
    body: VersionRevisionRequest,
    service: RegistryServiceDep,
) -> VersionResponse:
    version = await service.publish(agent_id, number, expected_revision=body.expected_revision)
    return to_version_response(version)


@router.post(
    "/{agent_id}/versions/{number}/archive",
    response_model=VersionResponse,
    summary="Archive a version (irreversible)",
    responses={404: _COMMON[404], 409: _COMMON[409], 422: _COMMON[422]},
)
async def archive_version(
    agent_id: AgentId,
    number: VersionNumber,
    body: VersionRevisionRequest,
    service: RegistryServiceDep,
) -> VersionResponse:
    version = await service.archive_version(
        agent_id, number, expected_revision=body.expected_revision
    )
    return to_version_response(version)


@router.post(
    "/{agent_id}/execute",
    response_model=AgentExecuteResponse,
    summary="Execute a published agent version",
    description=(
        "Runs the highest published version, or `version` if given. Input is validated against the "
        "version's input schema and output against its output schema."
    ),
    responses={
        **_COMMON,
        500: {**_ERROR, "description": "Execution failed or produced invalid output."},
        504: {**_ERROR, "description": "Execution timed out (AGENT_TIMEOUT)."},
    },
)
async def execute_agent(
    agent_id: AgentId, body: ExecuteAgentRequest, executor: RegisteredExecutorDep
) -> AgentExecuteResponse:
    report = await executor.execute(
        agent_id,
        body.version,
        body.input,
        correlation_id=get_correlation_id() or new_correlation_id(),
    )
    usage = report.report.result.usage
    run = report.model_run
    usage_body: dict[str, int] | None = {
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "total_tokens": usage.total_tokens,
    }
    if run is not None:
        usage_body = (
            {
                "input_tokens": run.usage.input_tokens or 0,
                "output_tokens": run.usage.output_tokens or 0,
                "total_tokens": (run.usage.input_tokens or 0) + (run.usage.output_tokens or 0),
            }
            if run.usage.known
            else None
        )
    return AgentExecuteResponse(
        execution_id=report.report.context.execution_id,
        correlation_id=report.report.context.correlation_id,
        agent_id=report.agent.agent_id,
        agent_key=report.agent.key,
        version=report.version.number,
        version_id=report.version.version_id,
        status=report.report.result.status,
        output=thaw_json(report.output),
        duration_ms=round(report.duration_ms, 3),
        usage=usage_body,
        prompt=prompt_reference_info(
            report.agent.runtime_type, report.version.config.runtime_config
        ),
        tool_calls=to_tool_calls(report.tool_calls),
        delegations=to_delegations(report.delegations),
        **model_run_fields(run),
    )
