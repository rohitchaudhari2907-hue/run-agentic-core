"""Use case: execute a registered, published agent version.

Sequence: resolve one immutable version snapshot -> freeze and validate input -> create the
runtime through the factory -> run it through the M1 :class:`ExecuteAgentUseCase` -> validate
output. A single deadline, measured from the start of the request and tightened by the version's
own timeout, covers every stage.

Limitations (ADR-0009): ``asyncio`` timeouts cancel at ``await`` points only. Schema validation is
synchronous CPU work and trusted Python handlers run in-process, so neither can be forcibly
interrupted. Validation of large workloads is offloaded to a bounded worker pool
(:class:`ValidationExecutor`) so the event loop (and the deadline) stay responsive; the thread
itself runs to completion and keeps its pool slot until it does. Complexity limits and the
validation work budget bound this exposure; they do not eliminate it.
"""

import asyncio
import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass
from uuid import UUID

from run_agentic.application.agent_factory import AgentFactory
from run_agentic.application.execute_agent import AgentExecutionReport, ExecuteAgentUseCase
from run_agentic.application.limits import PayloadLimits
from run_agentic.application.ports import AgentRepository, CompiledSchema, SchemaValidator
from run_agentic.application.schema_cache import CompiledSchemaCache, SchemaKind
from run_agentic.application.validation_executor import ValidationExecutor
from run_agentic.domain.agent_registry import Agent, AgentVersion
from run_agentic.domain.agents import AgentInput, ExecutionContext
from run_agentic.domain.errors import (
    AgentExecutionError,
    AgentInputInvalidError,
    AgentOutputInvalidError,
    AgentTimeoutError,
    ErrorIssue,
    PayloadTooLargeError,
)
from run_agentic.domain.json_types import (
    JsonLimits,
    JsonObject,
    JsonValue,
    JsonValueError,
    count_nodes,
    freeze_json_object,
    json_size_bytes,
)

logger = logging.getLogger(__name__)

_THREAD_OFFLOAD_WORK = 20_000  # schema nodes x payload nodes above which validation leaves the loop


@dataclass(frozen=True, slots=True)
class RegisteredExecutionReport:
    """Outcome of a registered-agent execution, including the exact version that ran."""

    agent: Agent
    version: AgentVersion
    report: AgentExecutionReport
    output: JsonObject
    duration_ms: float


class ExecuteRegisteredAgentUseCase:
    def __init__(
        self,
        repository: AgentRepository,
        factory: AgentFactory,
        schema_validator: SchemaValidator,
        *,
        default_timeout_seconds: float,
        payload_limits: PayloadLimits | None = None,
        cache: CompiledSchemaCache | None = None,
        validation_executor: ValidationExecutor | None = None,
    ) -> None:
        self._repository = repository
        self._factory = factory
        self._schema_validator = schema_validator
        self._default_timeout = default_timeout_seconds
        self._limits = payload_limits or PayloadLimits()
        self._cache = cache or CompiledSchemaCache()
        self._validation_executor = validation_executor or ValidationExecutor()

    async def execute(
        self,
        agent_id: UUID,
        requested_version: int | None,
        raw_input: Mapping[str, object],
        *,
        correlation_id: str,
    ) -> RegisteredExecutionReport:
        started = time.monotonic()
        resolved = await self._repository.resolve_executable(agent_id, requested_version)
        agent, version = resolved.agent, resolved.version

        timeout = self._default_timeout
        if version.config.execution.timeout_seconds is not None:
            timeout = min(timeout, version.config.execution.timeout_seconds)
        context = ExecutionContext.create(
            correlation_id=correlation_id,
            timeout_seconds=max(0.0, timeout - (time.monotonic() - started)),
            metadata={"agent_key": agent.key, "agent_version": str(version.number)},
        )
        log_fields = {
            "execution_id": context.execution_id,
            "correlation_id": correlation_id,
            "agent_id": str(agent.agent_id),
            "agent_version": version.number,
        }
        deadline = asyncio.timeout(context.remaining_seconds())
        try:
            async with deadline:
                report, output = await self._run(agent, version, raw_input, context)
        except TimeoutError as exc:
            if deadline.expired():
                logger.warning("registered agent execution timed out", extra=log_fields)
                raise AgentTimeoutError from None
            raise AgentExecutionError from exc
        duration_ms = (time.monotonic() - started) * 1000
        logger.info(
            "registered agent execution completed",
            extra={**log_fields, "duration_ms": round(duration_ms, 3)},
        )
        return RegisteredExecutionReport(agent, version, report, output, duration_ms)

    async def _run(
        self,
        agent: Agent,
        version: AgentVersion,
        raw_input: Mapping[str, object],
        context: ExecutionContext,
    ) -> tuple[AgentExecutionReport, JsonObject]:
        data = self._freeze(raw_input, PayloadTooLargeError, AgentInputInvalidError)
        input_schema = self._compiled(version, SchemaKind.INPUT)
        issues = await self._validate(input_schema, data, PayloadTooLargeError)
        if issues:
            raise AgentInputInvalidError(details=issues)

        # asyncio timeouts fire at await points only; never start the runtime past the deadline.
        self._ensure_time_left(context)
        runtime = self._factory.create_runtime(agent, version)
        report = await ExecuteAgentUseCase(runtime).execute(
            version.definition(), AgentInput(data=data), context
        )

        self._ensure_time_left(context)
        if report.result.data is None:
            raise AgentOutputInvalidError
        output = self._freeze(report.result.data, AgentOutputInvalidError, AgentOutputInvalidError)
        output_schema = self._compiled(version, SchemaKind.OUTPUT)
        output_issues = await self._validate(output_schema, output, AgentOutputInvalidError)
        if output_issues:
            # Details are deliberately dropped: output is a server-side failure, never echoed.
            raise AgentOutputInvalidError
        return report, output

    @staticmethod
    def _ensure_time_left(context: ExecutionContext) -> None:
        if context.remaining_seconds() <= 0:
            raise AgentTimeoutError

    def _compiled(self, version: AgentVersion, kind: SchemaKind) -> CompiledSchema:
        schema = (
            version.config.input_schema
            if kind is SchemaKind.INPUT
            else version.config.output_schema
        )
        # Only published versions reach execution, so caching by version_id is safe (immutable).
        return self._cache.get_or_compile(
            version.version_id, kind, lambda: self._schema_validator.compile_schema(schema)
        )

    def _freeze(
        self,
        value: Mapping[str, object],
        limit_error: type[Exception],
        invalid_error: type[Exception],
    ) -> JsonObject:
        try:
            frozen = freeze_json_object(
                value, JsonLimits(self._limits.max_depth, self._limits.max_nodes)
            )
        except JsonValueError as exc:
            raise (limit_error if exc.kind == "limit" else invalid_error)() from None
        if json_size_bytes(frozen) > self._limits.max_bytes:
            raise limit_error
        return frozen

    async def _validate(
        self, compiled: CompiledSchema, instance: JsonValue, budget_error: type[Exception]
    ) -> tuple[ErrorIssue, ...]:
        work = compiled.node_count * count_nodes(instance)
        if work > self._limits.max_validation_work:
            raise budget_error
        if work > _THREAD_OFFLOAD_WORK:
            return await self._validation_executor.run(compiled.validate, instance)
        return compiled.validate(instance)
