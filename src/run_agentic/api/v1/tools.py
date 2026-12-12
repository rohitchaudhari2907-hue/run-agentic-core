"""Tool Registry endpoints (M5 Phase 4). There is deliberately no invoke endpoint (D9)."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Path, Query, Response, status

from run_agentic.api.dependencies import ToolCatalogDep, ToolRegistryDep
from run_agentic.api.schemas import ErrorResponse
from run_agentic.api.schemas_agents import SortOption
from run_agentic.api.schemas_tools import (
    ArchiveToolRequest,
    ArchiveToolResponse,
    CreateToolDraftRequest,
    RegisterToolRequest,
    RegisterToolResponse,
    ToolKindsResponse,
    ToolListResponse,
    ToolResponse,
    ToolVersionListResponse,
    ToolVersionResponse,
    ToolVersionRevisionRequest,
    UpdateToolDraftRequest,
)
from run_agentic.api.tool_mappers import to_tool_config, to_tool_response, to_version_response
from run_agentic.domain.lifecycle import AgentLifecycleStatus
from run_agentic.domain.tools import ToolKind, ToolQuery, summarize_tool

router = APIRouter(prefix="/tools", tags=["Tool Registry"])

ToolId = Annotated[UUID, Path(description="Stable tool identifier (UUID).")]
VersionNumber = Annotated[int, Path(ge=1, description="Per-tool version number.")]

_ERROR = {"model": ErrorResponse}
_COMMON = {
    404: {**_ERROR, "description": "Tool or version not found."},
    409: {**_ERROR, "description": "Conflict: stale revision, lifecycle or archived-tool rule."},
    413: {**_ERROR, "description": "Request body too large."},
    422: {**_ERROR, "description": "Validation failed."},
    503: {**_ERROR, "description": "The tool registry is unavailable with this storage backend."},
}


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=RegisterToolResponse,
    summary="Register a tool",
    description=(
        "Creates the tool and its first DRAFT version (number 1). The key must be unique."
    ),
    responses={409: _COMMON[409], 413: _COMMON[413], 422: _COMMON[422], 503: _COMMON[503]},
)
async def register_tool(
    body: RegisterToolRequest, service: ToolRegistryDep, response: Response
) -> RegisterToolResponse:
    snapshot = await service.register(body.key, body.kind, to_tool_config(body.config))
    response.headers["Location"] = f"/api/v1/tools/{snapshot.tool.tool_id}"
    return RegisterToolResponse(
        tool=to_tool_response(summarize_tool(snapshot)),
        version=to_version_response(snapshot.versions[0]),
    )


@router.get(
    "",
    response_model=ToolListResponse,
    summary="List and search tools",
    description=(
        "Deterministic offset pagination (sorted by the chosen field, tie-broken by id). "
        "`q` is a case-insensitive substring match on key, display name and description."
    ),
    responses={422: _COMMON[422], 503: _COMMON[503]},
)
async def list_tools(
    service: ToolRegistryDep,
    q: Annotated[str | None, Query(max_length=100)] = None,
    status_filter: Annotated[AgentLifecycleStatus | None, Query(alias="status")] = None,
    key: Annotated[str | None, Query(max_length=63)] = None,
    kind: Annotated[ToolKind | None, Query()] = None,
    sort: SortOption = "key",
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ToolListResponse:
    page = await service.list_tools(
        ToolQuery(
            text=q,
            status=status_filter,
            key=key,
            kind=kind,
            sort=sort,
            limit=limit,
            offset=offset,
        )
    )
    return ToolListResponse(
        items=[to_tool_response(item) for item in page.items],
        total=page.total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get(
    "/kinds",
    response_model=ToolKindsResponse,
    summary="List tool kinds and registered handlers",
    description="Operator policy and names only. There is no endpoint that invokes a tool.",
)
async def list_kinds(catalog: ToolCatalogDep) -> ToolKindsResponse:
    return ToolKindsResponse(
        enabled_kinds=list(catalog.enabled_kinds),
        implemented_kinds=list(catalog.implemented_kinds),
        python_handlers=list(catalog.python_handlers),
        connections=list(catalog.connections),
    )


@router.get(
    "/{tool_id}",
    response_model=ToolResponse,
    summary="Get a tool",
    responses={404: _COMMON[404], 503: _COMMON[503]},
)
async def get_tool(tool_id: ToolId, service: ToolRegistryDep) -> ToolResponse:
    return to_tool_response(await service.get_tool(tool_id))


@router.post(
    "/{tool_id}/archive",
    response_model=ArchiveToolResponse,
    summary="Archive a tool (irreversible)",
    description="Archives the tool and all its versions atomically. No new references or edits.",
    responses={
        404: _COMMON[404],
        409: _COMMON[409],
        422: _COMMON[422],
        503: _COMMON[503],
    },
)
async def archive_tool(
    tool_id: ToolId, body: ArchiveToolRequest, service: ToolRegistryDep
) -> ArchiveToolResponse:
    snapshot = await service.archive_tool(
        tool_id, expected_tool_revision=body.expected_tool_revision
    )
    return ArchiveToolResponse(
        tool=to_tool_response(summarize_tool(snapshot)),
        versions=[to_version_response(v) for v in snapshot.versions],
    )


@router.get(
    "/{tool_id}/versions",
    response_model=ToolVersionListResponse,
    summary="List versions",
    responses={404: _COMMON[404], 503: _COMMON[503]},
)
async def list_versions(tool_id: ToolId, service: ToolRegistryDep) -> ToolVersionListResponse:
    versions = await service.list_versions(tool_id)
    return ToolVersionListResponse(items=[to_version_response(v) for v in versions])


@router.post(
    "/{tool_id}/versions",
    status_code=status.HTTP_201_CREATED,
    response_model=ToolVersionResponse,
    summary="Create a draft version",
    description=(
        "Copies the base version (default: latest). At most one draft may exist per tool."
    ),
    responses={
        404: _COMMON[404],
        409: _COMMON[409],
        422: _COMMON[422],
        503: _COMMON[503],
    },
)
async def create_draft(
    tool_id: ToolId,
    body: CreateToolDraftRequest,
    service: ToolRegistryDep,
    response: Response,
) -> ToolVersionResponse:
    draft = await service.create_draft(
        tool_id,
        expected_tool_revision=body.expected_tool_revision,
        base_version=body.base_version,
    )
    response.headers["Location"] = f"/api/v1/tools/{tool_id}/versions/{draft.number}"
    return to_version_response(draft)


@router.get(
    "/{tool_id}/versions/{number}",
    response_model=ToolVersionResponse,
    summary="Get a version",
    responses={404: _COMMON[404], 503: _COMMON[503]},
)
async def get_version(
    tool_id: ToolId, number: VersionNumber, service: ToolRegistryDep
) -> ToolVersionResponse:
    return to_version_response(await service.get_version(tool_id, number))


@router.put(
    "/{tool_id}/versions/{number}",
    response_model=ToolVersionResponse,
    summary="Replace a draft's configuration",
    description=(
        "Only DRAFT versions can change. `expected_revision` must match (optimistic locking)."
    ),
    responses={
        404: _COMMON[404],
        409: _COMMON[409],
        413: _COMMON[413],
        422: _COMMON[422],
        503: _COMMON[503],
    },
)
async def update_draft(
    tool_id: ToolId,
    number: VersionNumber,
    body: UpdateToolDraftRequest,
    service: ToolRegistryDep,
) -> ToolVersionResponse:
    version = await service.update_draft(
        tool_id,
        number,
        expected_revision=body.expected_revision,
        config=to_tool_config(body.config),
    )
    return to_version_response(version)


@router.post(
    "/{tool_id}/versions/{number}/publish",
    response_model=ToolVersionResponse,
    summary="Publish a draft (immutable afterwards)",
    responses={
        404: _COMMON[404],
        409: _COMMON[409],
        422: _COMMON[422],
        503: _COMMON[503],
    },
)
async def publish_version(
    tool_id: ToolId,
    number: VersionNumber,
    body: ToolVersionRevisionRequest,
    service: ToolRegistryDep,
) -> ToolVersionResponse:
    version = await service.publish(tool_id, number, expected_revision=body.expected_revision)
    return to_version_response(version)


@router.post(
    "/{tool_id}/versions/{number}/archive",
    response_model=ToolVersionResponse,
    summary="Archive a version (irreversible)",
    responses={
        404: _COMMON[404],
        409: _COMMON[409],
        422: _COMMON[422],
        503: _COMMON[503],
    },
)
async def archive_version(
    tool_id: ToolId,
    number: VersionNumber,
    body: ToolVersionRevisionRequest,
    service: ToolRegistryDep,
) -> ToolVersionResponse:
    version = await service.archive_version(
        tool_id, number, expected_revision=body.expected_revision
    )
    return to_version_response(version)
