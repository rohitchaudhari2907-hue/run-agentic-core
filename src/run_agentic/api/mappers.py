"""Conversions between domain objects and API schemas."""

from collections.abc import Mapping

from run_agentic.api.schemas import UsageModel
from run_agentic.api.schemas_agents import (
    AgentConfigRequest,
    AgentConfigResponse,
    AgentResponse,
    CostInfo,
    DelegatePinModel,
    DelegationResponse,
    ExecutionConfigResponse,
    ModelInfo,
    PromptReferenceInfo,
    ToolCallResponse,
    ToolPinModel,
    VersionResponse,
)
from run_agentic.api.schemas_executions import (
    AttemptResponse,
    ExecutionResponse,
    ParentResponse,
)
from run_agentic.application.agent_registry import AgentConfigInput
from run_agentic.application.llm_config import micros_to_usd
from run_agentic.domain.agent_registry import (
    AgentConfig,
    AgentRef,
    AgentSummary,
    AgentVersion,
)
from run_agentic.domain.delegation import DelegationRecord
from run_agentic.domain.executions import ExecutionRecord
from run_agentic.domain.json_types import thaw_json
from run_agentic.domain.llm import AttemptRecord, ModelRunSummary
from run_agentic.domain.tools import ToolInvocationRecord, ToolRef


def to_config_input(config: AgentConfigRequest) -> AgentConfigInput:
    return AgentConfigInput(
        display_name=config.display_name,
        description=config.description,
        input_schema=config.input_schema,
        output_schema=config.output_schema,
        runtime_config=config.runtime_config,
        timeout_seconds=config.execution.timeout_seconds,
        tools=tuple(ToolRef(pin.key, pin.version) for pin in config.tools),
        delegates=tuple(AgentRef(pin.key, pin.version) for pin in config.delegates),
    )


def to_config_response(config: AgentConfig) -> AgentConfigResponse:
    return AgentConfigResponse(
        config_schema_version=config.config_schema_version,
        display_name=config.display_name,
        description=config.description,
        input_schema=thaw_json(config.input_schema),
        output_schema=thaw_json(config.output_schema),
        runtime_config=thaw_json(config.runtime_config),
        execution=ExecutionConfigResponse(timeout_seconds=config.execution.timeout_seconds),
        tools=[ToolPinModel(key=pin.key, version=pin.version) for pin in config.tools],
        delegates=[DelegatePinModel(key=pin.key, version=pin.version) for pin in config.delegates],
    )


def to_version_response(version: AgentVersion) -> VersionResponse:
    return VersionResponse(
        version_id=version.version_id,
        agent_id=version.agent_id,
        number=version.number,
        status=version.status,
        revision=version.revision,
        config=to_config_response(version.config),
        created_at=version.created_at,
        updated_at=version.updated_at,
        published_at=version.published_at,
        archived_at=version.archived_at,
    )


def to_agent_response(summary: AgentSummary) -> AgentResponse:
    agent = summary.agent
    return AgentResponse(
        id=agent.agent_id,
        key=agent.key,
        runtime_type=agent.runtime_type,
        role=agent.role,
        status=summary.status,
        display_name=summary.display_name,
        description=summary.description,
        default_version=summary.default_version,
        latest_version=summary.latest_version,
        revision=agent.revision,
        created_at=agent.created_at,
        updated_at=agent.updated_at,
        archived_at=agent.archived_at,
    )


def to_attempt_response(attempt: AttemptRecord) -> AttemptResponse:
    usage = attempt.usage
    cost = (
        CostInfo(
            estimated_usd=micros_to_usd(attempt.estimated_cost_micros),
            price_table=attempt.price_table_id,
        )
        if attempt.estimated_cost_micros is not None and attempt.price_table_id is not None
        else None
    )
    return AttemptResponse(
        number=attempt.number,
        provider=attempt.model.provider,
        model=attempt.model.model,
        response_model=attempt.response_model,
        dispatched=attempt.dispatched,
        outcome=attempt.outcome,
        started_at=attempt.started_at,
        duration_ms=attempt.duration_ms,
        usage=(
            UsageModel(
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                total_tokens=usage.input_tokens + usage.output_tokens,
            )
            if usage.input_tokens is not None and usage.output_tokens is not None
            else None
        ),
        estimated_cost=cost,
        error_code=attempt.error_code,
        provider_request_id=attempt.provider_request_id,
    )


def to_tool_calls(calls: tuple[ToolInvocationRecord, ...]) -> list[ToolCallResponse] | None:
    return [
        ToolCallResponse(
            sequence=call.sequence,
            tool_key=call.tool_key,
            tool_version=call.tool_version,
            kind=call.kind,
            outcome=call.outcome,
            dispatched=call.dispatched,
            error_code=call.error_code,
            duration_ms=None if call.duration_ms is None else round(call.duration_ms, 3),
            argument_bytes=call.argument_bytes,
            result_bytes=call.result_bytes,
        )
        for call in calls
    ] or None


def to_execution_response(
    record: ExecutionRecord,
    attempts: tuple[AttemptRecord, ...] | None = None,
    tool_calls: tuple[ToolInvocationRecord, ...] = (),
    delegations: tuple[DelegationRecord, ...] = (),
) -> ExecutionResponse:
    usage = record.usage
    return ExecutionResponse(
        execution_id=record.execution_id,
        correlation_id=record.correlation_id,
        agent_id=record.agent_id,
        agent_key=record.agent_key,
        version=record.version_number,
        version_id=record.version_id,
        runtime_type=record.runtime_type,
        status=record.status,
        started_at=record.started_at,
        completed_at=record.completed_at,
        duration_ms=record.duration_ms,
        usage=(
            UsageModel(
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                total_tokens=usage.total_tokens,
            )
            if usage
            else None
        ),
        error_code=record.error_code,
        attempts=None if not attempts else [to_attempt_response(a) for a in attempts],
        tool_calls=to_tool_calls(tool_calls),
        parent=(
            None
            if record.parent is None
            else ParentResponse(
                execution_id=record.parent.execution_id,
                sequence=record.parent.sequence,
                depth=record.parent.depth,
            )
        ),
        delegations=to_delegations(delegations),
        **model_run_fields(record.model_run),
    )


def to_delegations(records: tuple[DelegationRecord, ...]) -> list[DelegationResponse] | None:
    if not records:
        return None
    return [
        DelegationResponse(
            sequence=r.sequence,
            step=r.step,
            agent_key=r.agent_key,
            version=r.version,
            child_execution_id=r.child_execution_id,
            dispatched=r.dispatched,
            outcome=r.outcome,
            error_code=r.error_code,
            created_at=r.created_at,
            completed_at=r.completed_at,
            mode=r.mode,
            attempt=r.attempt,
            retry_of=r.retry_of,
            compensates=r.compensates,
        )
        for r in records
    ]


def prompt_reference_info(
    runtime_type: str, runtime_config: Mapping[str, object]
) -> PromptReferenceInfo | None:
    """Key and version of the pinned prompt (``llm`` agents only); never text or constants."""
    if runtime_type != "llm":
        return None
    ref = runtime_config.get("prompt")
    if not isinstance(ref, Mapping):
        return None
    key, version = ref.get("key"), ref.get("version")
    if isinstance(key, str) and isinstance(version, int) and not isinstance(version, bool):
        return PromptReferenceInfo(key=key, version=version)
    return None


def model_run_fields(run: ModelRunSummary | None) -> dict[str, object]:
    """The LLM-specific response fields (empty for mock and python agents)."""
    if run is None:
        return {}
    cost = (
        CostInfo(
            estimated_usd=micros_to_usd(run.estimated_cost_micros),
            price_table=run.price_table_id,
        )
        if run.estimated_cost_micros is not None and run.price_table_id is not None
        else None
    )
    return {
        "usage_status": run.usage_status.value,
        "model": ModelInfo(
            provider=run.model.provider,
            name=run.model.model,
            response_model=run.response_model,
            fallback_used=run.fallback_used,
        ),
        "attempt_count": run.attempt_count,
        "cost": cost,
    }
