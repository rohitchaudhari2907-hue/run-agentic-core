"""Read-only execution history endpoints."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Path, Query

from run_agentic.api.dependencies import ExecutionHistoryServiceDep
from run_agentic.api.mappers import to_execution_response
from run_agentic.api.schemas import ErrorResponse
from run_agentic.api.schemas_executions import ExecutionListResponse, ExecutionResponse
from run_agentic.domain.executions import ExecutionQuery, ExecutionRecordStatus

router = APIRouter(prefix="/executions", tags=["Executions"])

_ERROR = {"model": ErrorResponse}


@router.get(
    "",
    response_model=ExecutionListResponse,
    summary="List execution history",
    description=(
        "Newest first (`started_at` descending, `execution_id` descending as tie-breaker). "
        "`version` requires `agent_id`. `items` and `total` come from one consistent snapshot, "
        "so a page past the end is empty but still reports the true `total`."
    ),
    responses={422: {**_ERROR, "description": "Invalid query."}},
)
async def list_executions(
    service: ExecutionHistoryServiceDep,
    agent_id: UUID | None = None,
    version: Annotated[int | None, Query(ge=1)] = None,
    status_filter: Annotated[ExecutionRecordStatus | None, Query(alias="status")] = None,
    parent_execution_id: Annotated[
        UUID | None, Query(description="Only the children of this execution.")
    ] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ExecutionListResponse:
    page = await service.list(
        ExecutionQuery(
            agent_id=agent_id,
            version=version,
            status=status_filter,
            parent_execution_id=parent_execution_id,
            limit=limit,
            offset=offset,
        )
    )
    return ExecutionListResponse(
        items=[to_execution_response(r) for r in page.items],
        total=page.total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get(
    "/{execution_id}",
    response_model=ExecutionResponse,
    summary="Get one execution record",
    description=(
        "For LLM executions the response includes the ordered `attempts`: each model call with its "
        "route, dispatch state, outcome, safe error code, reported usage and estimated cost. A "
        "call is recorded durably *before* the provider is contacted, so an `interrupted` "
        "execution can show an attempt with outcome `outcome_unknown`: it may have been sent, "
        "and it is never replayed."
    ),
    responses={404: {**_ERROR, "description": "Execution not found."}},
)
async def get_execution(
    execution_id: Annotated[UUID, Path(description="Execution identifier (UUID).")],
    service: ExecutionHistoryServiceDep,
) -> ExecutionResponse:
    record = await service.get(execution_id)
    return to_execution_response(
        record,
        await service.get_attempts(execution_id),
        await service.get_tool_calls(execution_id),
        await service.get_delegations(execution_id),
    )
