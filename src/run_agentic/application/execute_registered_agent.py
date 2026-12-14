"""Use case: execute a registered, published agent version.

Sequence: resolve one immutable version snapshot -> freeze and validate input -> create the
runtime through the factory -> run it through the M1 :class:`ExecuteAgentUseCase` -> validate
output. A single deadline, measured from the start of the request and tightened by the version's
own timeout, covers every stage.

Execution history (M3): when a history repository is supplied, a RUNNING record is written in its
own short transaction *before* the runtime starts (fail closed: if that write fails the runtime
never runs and the caller gets a 503) and the terminal state is written in another short
transaction afterwards. No transaction or lock is held while the agent runs. A failed *terminal*
write never changes the result the caller receives: the record stays RUNNING and stale-run
reconciliation later marks it INTERRUPTED (outcome unknown). The terminal write is shielded from
caller cancellation and bounded by its own timeout. Raw inputs and outputs are never recorded.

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
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from uuid import UUID

from run_agentic.application.agent_factory import AgentFactory
from run_agentic.application.execute_agent import AgentExecutionReport, ExecuteAgentUseCase
from run_agentic.application.limits import PayloadLimits
from run_agentic.application.ports import (
    AgentRepository,
    CompiledSchema,
    ExecutionHistoryRepository,
    SchemaValidator,
)
from run_agentic.application.schema_cache import CompiledSchemaCache, SchemaKind
from run_agentic.application.tool_invoker import ToolInvokerFactory
from run_agentic.application.validation_executor import ValidationExecutor
from run_agentic.domain.agent_registry import Agent, AgentRole, AgentVersion, utc_now
from run_agentic.domain.agents import AgentInput, ExecutionContext, TokenUsage
from run_agentic.domain.errors import (
    AgentExecutionError,
    AgentInputInvalidError,
    AgentOutputInvalidError,
    AgentTimeoutError,
    ErrorIssue,
    OrchestrationUnavailableError,
    PayloadTooLargeError,
    PersistenceUnavailableError,
    RunAgenticError,
    ToolRegistryUnavailableError,
)
from run_agentic.domain.executions import (
    ERROR_CANCELLED,
    ERROR_FAILED,
    ERROR_TIMED_OUT,
    ExecutionOutcome,
    ExecutionRecord,
    ExecutionRecordStatus,
    normalise_error_code,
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
from run_agentic.domain.llm import (
    AttemptAnnouncer,
    AttemptLog,
    AttemptOutcome,
    ModelRef,
    ModelRunSummary,
)
from run_agentic.domain.tools import ToolInvocationRecord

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
    model_run: ModelRunSummary | None = None
    """M4: route, attempts, usage and estimated cost of model calls (``None`` without any)."""
    tool_calls: tuple[ToolInvocationRecord, ...] = ()
    """M5: calls and refusals of this execution (metadata only)."""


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
        history: ExecutionHistoryRepository | None = None,
        history_write_timeout_seconds: float = 2.0,
        clock: Callable[[], datetime] = utc_now,
        tool_invokers: ToolInvokerFactory | None = None,
    ) -> None:
        self._tool_invokers = tool_invokers
        self._history = history
        self._history_write_timeout = history_write_timeout_seconds
        self._clock = clock
        self._pending: set[asyncio.Task[None]] = set()  # strong refs to in-flight terminal writes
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
        if agent.role is AgentRole.SUPERVISOR:
            # M6 Phase 1: refused before any record, runtime or side effect.
            raise OrchestrationUnavailableError

        timeout = self._default_timeout
        if version.config.execution.timeout_seconds is not None:
            timeout = min(timeout, version.config.execution.timeout_seconds)
        attempts = AttemptLog(clock=self._clock)
        context = ExecutionContext.create(
            correlation_id=correlation_id,
            timeout_seconds=max(0.0, timeout - (time.monotonic() - started)),
            metadata={"agent_key": agent.key, "agent_version": str(version.number)},
            attempts=attempts,
        )
        log_fields = {
            "execution_id": context.execution_id,
            "correlation_id": correlation_id,
            "agent_id": str(agent.agent_id),
            "agent_version": version.number,
        }
        record = await self._record_start(agent, version, context, started)
        attempts.set_announcer(self._announcer(record))
        invoker = None
        if self._tool_invokers is not None:
            invoker = self._tool_invokers.create(context, version.config.tools)
            context = replace(context, tools=invoker)
        deadline = asyncio.timeout(context.remaining_seconds())
        try:
            async with deadline:
                try:
                    report, output = await self._run(agent, version, raw_input, context)
                finally:  # before the outcome is recorded: a retained interface is dead
                    if invoker is not None:
                        invoker.close()
        except TimeoutError as exc:
            if deadline.expired():
                attempts.close_open(AttemptOutcome.TIMED_OUT, ERROR_TIMED_OUT)
                logger.warning("registered agent execution timed out", extra=log_fields)
                await self._finish(
                    record,
                    started,
                    ExecutionRecordStatus.TIMED_OUT,
                    ERROR_TIMED_OUT,
                    log_fields,
                    attempts=attempts,
                )
                raise AgentTimeoutError from None
            attempts.close_open(AttemptOutcome.OUTCOME_UNKNOWN, ERROR_FAILED)
            await self._finish(
                record,
                started,
                ExecutionRecordStatus.FAILED,
                ERROR_FAILED,
                log_fields,
                attempts=attempts,
            )
            raise AgentExecutionError from exc
        except asyncio.CancelledError:
            attempts.close_open(AttemptOutcome.CANCELLED, ERROR_CANCELLED)
            await self._finish(
                record,
                started,
                ExecutionRecordStatus.CANCELLED,
                ERROR_CANCELLED,
                log_fields,
                attempts=attempts,
            )
            raise
        except RunAgenticError as exc:
            timed_out = isinstance(exc, AgentTimeoutError)
            status = ExecutionRecordStatus.TIMED_OUT if timed_out else ExecutionRecordStatus.FAILED
            if isinstance(exc, AgentOutputInvalidError):
                # A model answer that fails RUN validation is never a successful attempt.
                attempts.reclassify_success(AttemptOutcome.INVALID_OUTPUT, exc.code)
            attempts.close_open(
                AttemptOutcome.TIMED_OUT if timed_out else AttemptOutcome.OUTCOME_UNKNOWN,
                normalise_error_code(exc.code),
            )
            await self._finish(
                record,
                started,
                status,
                normalise_error_code(exc.code),
                log_fields,
                attempts=attempts,
            )
            raise
        except Exception:
            attempts.close_open(AttemptOutcome.OUTCOME_UNKNOWN, ERROR_FAILED)
            await self._finish(
                record,
                started,
                ExecutionRecordStatus.FAILED,
                ERROR_FAILED,
                log_fields,
                attempts=attempts,
            )
            raise
        duration_ms = (time.monotonic() - started) * 1000
        model_run = attempts.summary()
        if model_run is None:
            usage = report.result.usage
            recorded_usage: TokenUsage | None = TokenUsage(usage.input_tokens, usage.output_tokens)
        elif model_run.usage.known:  # unknown model usage is recorded as unknown, never as 0
            recorded_usage = TokenUsage(
                model_run.usage.input_tokens or 0, model_run.usage.output_tokens or 0
            )
        else:
            recorded_usage = None
        await self._finish(
            record,
            started,
            ExecutionRecordStatus.COMPLETED,
            None,
            log_fields,
            usage=recorded_usage,
            attempts=attempts,
        )
        logger.info(
            "registered agent execution completed",
            extra={**log_fields, "duration_ms": round(duration_ms, 3)},
        )
        tool_calls = invoker.records if invoker is not None else ()
        return RegisteredExecutionReport(
            agent, version, report, output, duration_ms, model_run, tool_calls
        )

    # --- execution history ---------------------------------------------------------------------

    async def _record_start(
        self, agent: Agent, version: AgentVersion, context: ExecutionContext, started: float
    ) -> ExecutionRecord | None:
        """Write the RUNNING record before the runtime starts. Fails closed."""
        if self._history is None:
            return None
        now = self._clock()
        record = ExecutionRecord(
            execution_id=UUID(context.execution_id),
            correlation_id=context.correlation_id,
            agent_id=agent.agent_id,
            agent_key=agent.key,
            version_id=version.version_id,
            version_number=version.number,
            runtime_type=agent.runtime_type,
            status=ExecutionRecordStatus.RUNNING,
            started_at=now,
            deadline_at=now + timedelta(seconds=context.remaining_seconds()),
        )
        try:
            async with asyncio.timeout(self._history_write_timeout):
                await self._history.record_started(record)
        except asyncio.CancelledError:
            # The write may or may not have landed; the compare-and-swap is a no-op if it did not.
            await self._finish(
                record, started, ExecutionRecordStatus.CANCELLED, ERROR_CANCELLED, {}
            )
            raise
        except RunAgenticError:
            raise  # already sanitised (capacity, unavailable, id conflict ...)
        except Exception as exc:
            logger.error(
                "execution start could not be recorded; the agent was not started",
                extra={
                    "execution_id": context.execution_id,
                    "correlation_id": context.correlation_id,
                    "error_type": type(exc).__name__,
                },
            )
            raise PersistenceUnavailableError from None
        return record

    def _announcer(self, record: ExecutionRecord | None) -> AttemptAnnouncer | None:
        """The durable "about to dispatch" write, run inside the gateway right before each
        provider call. Fails closed: if it cannot be recorded, nothing is sent."""
        history = self._history
        if history is None or record is None:
            return None

        async def announce(number: int, model: ModelRef, started_at: datetime) -> None:
            try:
                async with asyncio.timeout(self._history_write_timeout):
                    durable = await history.record_attempt_started(
                        record.execution_id, number, model, started_at
                    )
            except RunAgenticError:
                raise
            except Exception as exc:  # a TimeoutError of the bounded write, or a driver failure
                logger.error(
                    "model attempt could not be recorded; it was not dispatched",
                    extra={
                        "execution_id": str(record.execution_id),
                        "llm_attempt": number,
                        "error_type": type(exc).__name__,
                    },
                )
                raise PersistenceUnavailableError from None
            if not durable:  # the execution is no longer running (for example reconciled)
                raise PersistenceUnavailableError

        return announce

    async def _finish(
        self,
        record: ExecutionRecord | None,
        started: float,
        status: ExecutionRecordStatus,
        error_code: str | None,
        log_fields: Mapping[str, object],
        *,
        usage: TokenUsage | None = None,
        attempts: AttemptLog | None = None,
    ) -> None:
        """Write the terminal state in its own short, shielded and bounded operation.

        Never raises (except ``CancelledError`` if the caller is cancelled again while waiting):
        the result or error the caller already has must not be replaced by a bookkeeping failure.
        """
        if self._history is None or record is None:
            return
        records = attempts.records() if attempts is not None else ()
        model_run = attempts.summary() if attempts is not None and records else None
        if (
            model_run is not None
        ):  # LLM execution: totals come from the attempts, unknown stays unknown
            usage = (
                TokenUsage(model_run.usage.input_tokens or 0, model_run.usage.output_tokens or 0)
                if model_run.usage.known
                else None
            )
        outcome = ExecutionOutcome(
            status=status,
            completed_at=self._clock(),
            duration_ms=round((time.monotonic() - started) * 1000, 3),
            usage=usage,
            error_code=error_code,
            model_run=model_run,
            attempts=records,
        )
        task = asyncio.get_running_loop().create_task(
            self._write_terminal(record, outcome, log_fields)
        )
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)
        await asyncio.shield(task)

    async def _write_terminal(
        self, record: ExecutionRecord, outcome: ExecutionOutcome, log_fields: Mapping[str, object]
    ) -> None:
        assert self._history is not None  # noqa: S101 - guarded by _finish
        fields = {
            "execution_id": str(record.execution_id),
            "correlation_id": record.correlation_id,
            "recorded_status": outcome.status.value,
        }
        try:
            async with asyncio.timeout(self._history_write_timeout):
                recorded = await self._history.record_finished(record.execution_id, outcome)
        except Exception as exc:
            # The record stays RUNNING; reconciliation will mark it INTERRUPTED (outcome unknown).
            logger.warning(
                "execution outcome could not be recorded",
                extra={**fields, "error_type": type(exc).__name__},
            )
            return
        if not recorded:
            logger.warning("execution record was not in the running state", extra=fields)

    async def drain(self, timeout_seconds: float = 5.0) -> None:
        """Wait (bounded) for in-flight terminal writes, e.g. at application shutdown."""
        pending = list(self._pending)
        if pending:
            await asyncio.wait(pending, timeout=timeout_seconds)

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
        if version.config.tools and (
            self._tool_invokers is None or not self._tool_invokers.available
        ):
            raise ToolRegistryUnavailableError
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
