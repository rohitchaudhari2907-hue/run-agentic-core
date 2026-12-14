"""Prompt Registry endpoints (M5 Phase 1)."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Path, Query, Response, status

from run_agentic.api.dependencies import PromptRegistryDep
from run_agentic.api.prompt_mappers import (
    to_prompt_config,
    to_prompt_response,
    to_version_response,
)
from run_agentic.api.schemas import ErrorResponse
from run_agentic.api.schemas_agents import SortOption
from run_agentic.api.schemas_prompts import (
    ArchivePromptRequest,
    ArchivePromptResponse,
    CreatePromptDraftRequest,
    PromptListResponse,
    PromptResponse,
    PromptVersionListResponse,
    PromptVersionResponse,
    PromptVersionRevisionRequest,
    RegisterPromptRequest,
    RegisterPromptResponse,
    RenderPromptRequest,
    RenderPromptResponse,
    UpdatePromptDraftRequest,
)
from run_agentic.domain.lifecycle import AgentLifecycleStatus
from run_agentic.domain.prompts import PromptQuery, summarize_prompt

router = APIRouter(prefix="/prompts", tags=["Prompt Registry"])

PromptId = Annotated[UUID, Path(description="Stable prompt identifier (UUID).")]
VersionNumber = Annotated[int, Path(ge=1, description="Per-prompt version number.")]

_ERROR = {"model": ErrorResponse}
_COMMON = {
    404: {**_ERROR, "description": "Prompt or version not found."},
    409: {**_ERROR, "description": "Conflict: stale revision, lifecycle or archived-prompt rule."},
    413: {**_ERROR, "description": "Request body too large."},
    422: {**_ERROR, "description": "Validation failed."},
    503: {**_ERROR, "description": "The prompt registry is unavailable with this storage backend."},
}


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=RegisterPromptResponse,
    summary="Register a prompt",
    description=(
        "Creates the prompt and its first DRAFT version (number 1). The key must be unique."
    ),
    responses={409: _COMMON[409], 413: _COMMON[413], 422: _COMMON[422], 503: _COMMON[503]},
)
async def register_prompt(
    body: RegisterPromptRequest, service: PromptRegistryDep, response: Response
) -> RegisterPromptResponse:
    snapshot = await service.register(body.key, to_prompt_config(body.config))
    response.headers["Location"] = f"/api/v1/prompts/{snapshot.prompt.prompt_id}"
    return RegisterPromptResponse(
        prompt=to_prompt_response(summarize_prompt(snapshot)),
        version=to_version_response(snapshot.versions[0]),
    )


@router.get(
    "",
    response_model=PromptListResponse,
    summary="List and search prompts",
    description=(
        "Deterministic offset pagination (sorted by the chosen field, tie-broken by id). "
        "`q` is a case-insensitive substring match on key, display name and description."
    ),
    responses={422: _COMMON[422], 503: _COMMON[503]},
)
async def list_prompts(
    service: PromptRegistryDep,
    q: Annotated[str | None, Query(max_length=100)] = None,
    status_filter: Annotated[AgentLifecycleStatus | None, Query(alias="status")] = None,
    key: Annotated[str | None, Query(max_length=63)] = None,
    sort: SortOption = "key",
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> PromptListResponse:
    page = await service.list_prompts(
        PromptQuery(text=q, status=status_filter, key=key, sort=sort, limit=limit, offset=offset)
    )
    return PromptListResponse(
        items=[to_prompt_response(item) for item in page.items],
        total=page.total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get(
    "/{prompt_id}",
    response_model=PromptResponse,
    summary="Get a prompt",
    responses={404: _COMMON[404], 503: _COMMON[503]},
)
async def get_prompt(prompt_id: PromptId, service: PromptRegistryDep) -> PromptResponse:
    return to_prompt_response(await service.get_prompt(prompt_id))


@router.post(
    "/{prompt_id}/archive",
    response_model=ArchivePromptResponse,
    summary="Archive a prompt (irreversible)",
    description="Archives the prompt and all its versions atomically. No new references or edits.",
    responses={
        404: _COMMON[404],
        409: _COMMON[409],
        422: _COMMON[422],
        503: _COMMON[503],
    },
)
async def archive_prompt(
    prompt_id: PromptId, body: ArchivePromptRequest, service: PromptRegistryDep
) -> ArchivePromptResponse:
    snapshot = await service.archive_prompt(
        prompt_id, expected_prompt_revision=body.expected_prompt_revision
    )
    return ArchivePromptResponse(
        prompt=to_prompt_response(summarize_prompt(snapshot)),
        versions=[to_version_response(v) for v in snapshot.versions],
    )


@router.get(
    "/{prompt_id}/versions",
    response_model=PromptVersionListResponse,
    summary="List versions",
    responses={404: _COMMON[404], 503: _COMMON[503]},
)
async def list_versions(
    prompt_id: PromptId, service: PromptRegistryDep
) -> PromptVersionListResponse:
    versions = await service.list_versions(prompt_id)
    return PromptVersionListResponse(items=[to_version_response(v) for v in versions])


@router.post(
    "/{prompt_id}/versions",
    status_code=status.HTTP_201_CREATED,
    response_model=PromptVersionResponse,
    summary="Create a draft version",
    description=(
        "Copies the base version (default: latest). At most one draft may exist per prompt."
    ),
    responses={
        404: _COMMON[404],
        409: _COMMON[409],
        422: _COMMON[422],
        503: _COMMON[503],
    },
)
async def create_draft(
    prompt_id: PromptId,
    body: CreatePromptDraftRequest,
    service: PromptRegistryDep,
    response: Response,
) -> PromptVersionResponse:
    draft = await service.create_draft(
        prompt_id,
        expected_prompt_revision=body.expected_prompt_revision,
        base_version=body.base_version,
    )
    response.headers["Location"] = f"/api/v1/prompts/{prompt_id}/versions/{draft.number}"
    return to_version_response(draft)


@router.get(
    "/{prompt_id}/versions/{number}",
    response_model=PromptVersionResponse,
    summary="Get a version",
    responses={404: _COMMON[404], 503: _COMMON[503]},
)
async def get_version(
    prompt_id: PromptId, number: VersionNumber, service: PromptRegistryDep
) -> PromptVersionResponse:
    return to_version_response(await service.get_version(prompt_id, number))


@router.put(
    "/{prompt_id}/versions/{number}",
    response_model=PromptVersionResponse,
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
    prompt_id: PromptId,
    number: VersionNumber,
    body: UpdatePromptDraftRequest,
    service: PromptRegistryDep,
) -> PromptVersionResponse:
    version = await service.update_draft(
        prompt_id,
        number,
        expected_revision=body.expected_revision,
        config=to_prompt_config(body.config),
    )
    return to_version_response(version)


@router.post(
    "/{prompt_id}/versions/{number}/publish",
    response_model=PromptVersionResponse,
    summary="Publish a draft (immutable afterwards)",
    responses={
        404: _COMMON[404],
        409: _COMMON[409],
        422: _COMMON[422],
        503: _COMMON[503],
    },
)
async def publish_version(
    prompt_id: PromptId,
    number: VersionNumber,
    body: PromptVersionRevisionRequest,
    service: PromptRegistryDep,
) -> PromptVersionResponse:
    version = await service.publish(prompt_id, number, expected_revision=body.expected_revision)
    return to_version_response(version)


@router.post(
    "/{prompt_id}/versions/{number}/archive",
    response_model=PromptVersionResponse,
    summary="Archive a version (irreversible)",
    responses={
        404: _COMMON[404],
        409: _COMMON[409],
        422: _COMMON[422],
        503: _COMMON[503],
    },
)
async def archive_version(
    prompt_id: PromptId,
    number: VersionNumber,
    body: PromptVersionRevisionRequest,
    service: PromptRegistryDep,
) -> PromptVersionResponse:
    version = await service.archive_version(
        prompt_id, number, expected_revision=body.expected_revision
    )
    return to_version_response(version)


@router.post(
    "/{prompt_id}/versions/{number}/render",
    response_model=RenderPromptResponse,
    summary="Render a version with sample variables (dry run)",
    description=(
        "Deterministic preview of any version, draft included. No model or provider is called "
        "and nothing is stored. Errors name declared variables only and never echo submitted "
        "values."
    ),
    responses={
        404: _COMMON[404],
        422: _COMMON[422],
        503: _COMMON[503],
    },
)
async def render_version(
    prompt_id: PromptId,
    number: VersionNumber,
    body: RenderPromptRequest,
    service: PromptRegistryDep,
) -> RenderPromptResponse:
    rendered = await service.render(prompt_id, number, body.variables)
    return RenderPromptResponse(
        prompt_id=prompt_id,
        version=number,
        system=rendered.system,
        user_text=rendered.user_text,
        system_chars=len(rendered.system),
        user_chars=None if rendered.user_text is None else len(rendered.user_text),
        variables_used=list(rendered.variables_used),
        max_rendered_chars=service.max_rendered_chars,
    )
