"""Mock agent execution endpoint."""

from fastapi import APIRouter
from fastapi.exceptions import RequestValidationError

from run_agentic.api.dependencies import ExecuteAgentUseCaseDep, MockAgentDefinitionDep, SettingsDep
from run_agentic.api.schemas import (
    ErrorResponse,
    MockExecuteRequest,
    MockExecuteResponse,
    UsageModel,
)
from run_agentic.core.context import get_correlation_id, new_correlation_id
from run_agentic.domain.agents import AgentInput, ExecutionContext

router = APIRouter(prefix="/agents/mock", tags=["Agents"])


@router.post(
    "/execute",
    response_model=MockExecuteResponse,
    summary="Execute the mock agent",
    description="Runs the deterministic mock agent. No LLM or network access is involved.",
    responses={
        422: {"model": ErrorResponse, "description": "Request validation failed."},
        500: {"model": ErrorResponse, "description": "Agent execution failed."},
        504: {"model": ErrorResponse, "description": "Agent execution timed out (AGENT_TIMEOUT)."},
    },
)
async def execute_mock_agent(
    body: MockExecuteRequest,
    settings: SettingsDep,
    use_case: ExecuteAgentUseCaseDep,
    definition: MockAgentDefinitionDep,
) -> MockExecuteResponse:
    if len(body.message) > settings.max_input_chars:
        raise RequestValidationError(
            [
                {
                    "type": "string_too_long",
                    "loc": ("body", "message"),
                    "msg": f"String should have at most {settings.max_input_chars} characters",
                }
            ]
        )

    correlation_id = get_correlation_id() or new_correlation_id()
    context = ExecutionContext.create(
        correlation_id=correlation_id, timeout_seconds=settings.execution_timeout_seconds
    )
    report = await use_case.execute(definition, AgentInput(message=body.message), context)
    usage = report.result.usage
    return MockExecuteResponse(
        execution_id=context.execution_id,
        correlation_id=context.correlation_id,
        agent_id=definition.id,
        agent_version=definition.version,
        status=report.result.status,
        output=report.result.output,
        duration_ms=round(report.duration_ms, 3),
        usage=UsageModel(
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            total_tokens=usage.total_tokens,
        ),
    )
