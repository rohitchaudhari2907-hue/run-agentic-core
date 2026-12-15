"""Read-only execution history endpoints."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Path, Query

from run_agentic.api.dependencies import ExecutionHistoryServiceDep, RegisteredExecutorDep
from run_agentic.api.mappers import to_execute_response, to_execution_response
from run_agentic.api.schemas import ErrorResponse
from run_agentic.api.schemas_agents import AgentExecuteResponse
from run_agentic.api.schemas_executions import ExecutionListResponse, ExecutionResponse
from run_agentic.core.context import get_correlation_id, new_correlation_id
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
        await service.get_run(execution_id),
    )


@router.post(
    "/{execution_id}/resume",
    response_model=AgentExecuteResponse,
    summary="Resume a suspended workflow run",
    description=(
        "Continues a `workflow` run whose original execution (or an earlier resume) ended by a "
        "crash, cancellation or timeout and was then reconciled, as a **new** execution. Steps "
        "that succeeded are reused from the run's checkpoints and are not run again; nothing "
        "that may already have been delivered is ever replayed. `execution_id` may be any "
        "execution of the run. Exactly one concurrent caller wins; the others get 409 "
        "`RESUME_IN_PROGRESS` with the winner's ID in the `X-Execution-ID` header. 409 "
        "`RESUME_NOT_READY` means the run is still `running` (resume only after it was "
        "reconciled); `RESUME_BLOCKED` is final (a started step has no confirmed success; "
        "`details` names it); `RUN_ALREADY_COMPLETED`, or `RUN_NOT_RESUMABLE` (a failed or "
        "expired run, or one that is not a workflow run)."
    ),
    responses={
        404: {**_ERROR, "description": "Execution not found."},
        409: {**_ERROR, "description": "The run cannot be resumed (see the error code)."},
        500: {**_ERROR, "description": "The resumed execution failed."},
        504: {**_ERROR, "description": "The resumed execution timed out."},
    },
)
async def resume_execution(
    execution_id: Annotated[UUID, Path(description="Any execution of the run (UUID).")],
    executor: RegisteredExecutorDep,
    service: ExecutionHistoryServiceDep,
) -> AgentExecuteResponse:
    report = await executor.resume(
        execution_id, correlation_id=get_correlation_id() or new_correlation_id()
    )
    return to_execute_response(
        report, await service.get_run(UUID(report.report.context.execution_id))
    )
