"""The invocation core (M5 Phase 4): one :class:`ToolInvoker` per execution (ADR-0019).

``invoke(key, arguments)`` checks, in order: the key is pinned for this agent version; the pinned
version exists and is published or archived; current operator policy (kind enabled, function
registered, no approval required, invocation count, argument size); arguments against the input
schema; time left. Only then is an in-flight record stored, and only if that succeeds is the tool
called. The result is size-capped, validated against the output schema and returned as
**untrusted** data. Nothing is ever retried.

The execution use case closes the invoker when the handler returns; a retained reference cannot
call anything afterwards, and history refuses announcements for an execution that has ended.

Arguments and results are never logged, recorded or put in an error.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from itertools import count
from typing import Final

from run_agentic.application.limits import PayloadLimits
from run_agentic.application.ports import (
    CompiledSchema,
    McpToolExecutor,
    SchemaValidator,
    ToolAnswerInvalid,
    ToolContractChanged,
    ToolExecutor,
    ToolInvocationRepository,
    ToolNotDelivered,
    ToolRepository,
    ToolTransportSignal,
)
from run_agentic.application.python_tools import PythonTool, PythonToolRegistry
from run_agentic.application.schema_cache import CompiledSchemaCache, SchemaKind
from run_agentic.application.validation_executor import ValidationExecutor
from run_agentic.domain.agents import ExecutionContext
from run_agentic.domain.errors import (
    ErrorIssue,
    PersistenceUnavailableError,
    RunAgenticError,
    ToolApprovalRequiredError,
    ToolConnectionUnavailableError,
    ToolInputInvalidError,
    ToolKindDisabledError,
    ToolLimitExceededError,
    ToolNotFoundError,
    ToolNotPermittedError,
    ToolOutcomeUnknownError,
    ToolOutputInvalidError,
    ToolRegistryUnavailableError,
    ToolRejectedError,
    ToolSchemaChangedError,
    ToolTimeoutError,
    ToolUnavailableError,
)
from run_agentic.domain.json_types import (
    JsonLimits,
    JsonValue,
    JsonValueError,
    count_nodes,
    freeze_json,
    json_size_bytes,
)
from run_agentic.domain.lifecycle import AgentLifecycleStatus, utc_now
from run_agentic.domain.tools import (
    TOOL_KEY_PATTERN,
    InvocationOutcome,
    ToolInvocationRecord,
    ToolKind,
    ToolRef,
    ToolResult,
    ToolVersion,
)

logger = logging.getLogger(__name__)

_UNRECORDABLE_KEY: Final = "invalid-key"
_CANCELLED: Final = "EXECUTION_CANCELLED"
_ENDED: Final = "The execution has ended; its tools can no longer be called."
_RECORDED_PER_ALLOWED: Final = 4


@dataclass(frozen=True, slots=True)
class ToolPolicy:
    """Current operator restrictions, applied at every call (also for older published agents)."""

    enabled_kinds: frozenset[ToolKind] = frozenset()
    max_argument_bytes: int = 65_536
    max_result_bytes: int = 262_144
    default_timeout_seconds: float = 10.0
    min_invocation_seconds: float = 1.0
    max_invocations: int = 8
    reserve_seconds: float = 0.1
    """Time kept back from the execution deadline to validate and record the result."""


class ToolInvokerFactory:
    """App-wide collaborators; :meth:`create` scopes permissions to one execution.

    ``tools`` and ``invocations`` are ``None`` when the storage backend has neither yet: pinned
    calls are then unavailable and unpinned ones are still refused.
    """

    def __init__(
        self,
        tools: ToolRepository | None,
        invocations: ToolInvocationRepository | None,
        python_tools: PythonToolRegistry,
        schema_validator: SchemaValidator,
        *,
        policy: ToolPolicy,
        payload_limits: PayloadLimits,
        cache: CompiledSchemaCache,
        validation_executor: ValidationExecutor,
        write_timeout_seconds: float = 2.0,
        clock: Callable[[], datetime] = utc_now,
        rest_executor: ToolExecutor | None = None,
        mcp_executor: McpToolExecutor | None = None,
    ) -> None:
        self.rest_executor = rest_executor
        self.mcp_executor = mcp_executor
        self.tools = tools
        self.invocations = invocations
        self.python_tools = python_tools
        self.schema_validator = schema_validator
        self.policy = policy
        self.limits = payload_limits
        self.cache = cache
        self.validation_executor = validation_executor
        self.write_timeout_seconds = write_timeout_seconds
        self.clock = clock

    @property
    def available(self) -> bool:
        return self.tools is not None and self.invocations is not None

    def create(self, context: ExecutionContext, allowed: Sequence[ToolRef]) -> "ToolInvoker":
        return ToolInvoker(self, context, allowed)


class ToolInvoker:
    """The only way an execution calls a tool. Permissions are the ``allowed`` pins."""

    def __init__(
        self, shared: ToolInvokerFactory, context: ExecutionContext, allowed: Sequence[ToolRef]
    ) -> None:
        self._shared = shared
        self._context = context
        self._allowed = {pin.key: pin.version for pin in allowed}
        if len(self._allowed) != len(allowed):
            msg = "A tool key may be pinned only once."
            raise ValueError(msg)
        self._sequence = count(1)
        self._records: dict[int, ToolInvocationRecord] = {}
        self._closed = False

    def close(self) -> None:
        """The handler returned or the execution ended: nothing not yet dispatched is sent."""
        self._closed = True

    @property
    def records(self) -> tuple[ToolInvocationRecord, ...]:
        """What this execution called or was refused, in call order."""
        return tuple(self._records[sequence] for sequence in sorted(self._records))

    async def invoke(self, key: str, arguments: Mapping[str, object]) -> ToolResult:
        if self._closed:
            raise ToolNotPermittedError(_ENDED)
        # Allocated before the first await, so concurrent calls get distinct numbers.
        sequence = next(self._sequence)
        if sequence > self._shared.policy.max_invocations * _RECORDED_PER_ALLOWED:
            raise ToolLimitExceededError  # a runaway loop must not grow history without bound
        recordable = isinstance(key, str) and TOOL_KEY_PATTERN.fullmatch(key) is not None
        record = ToolInvocationRecord(
            execution_id=self._context.execution_id,
            sequence=sequence,
            tool_key=key if recordable else _UNRECORDABLE_KEY,
            announced_at=self._shared.clock(),
        )
        try:
            record, version, call = await self._authorise(record, key, arguments)
            if self._closed:  # the handler returned while this call was being checked
                raise _Denied(record, ToolNotPermittedError(_ENDED))
            self._time_slice(version)
        except _Denied as denied:
            await self._deny(denied.record, denied.error)
            raise denied.error from None
        except ToolTimeoutError as error:
            await self._deny(record, error)
            raise
        await self._announce(record)
        if self._closed:  # the execution ended while the call was being recorded
            error = ToolNotPermittedError(_ENDED)
            await self._deny(record, error)
            raise error
        try:
            seconds = self._time_slice(version)  # the announcement took time
        except ToolTimeoutError as error:
            await self._deny(record, error)
            raise
        return await self._dispatch(record, version, call, seconds)

    # --- before dispatch ------------------------------------------------------------------

    async def _authorise(
        self, record: ToolInvocationRecord, key: str, arguments: Mapping[str, object]
    ) -> tuple[ToolInvocationRecord, ToolVersion, "_Send"]:
        policy = self._shared.policy
        pinned = self._allowed.get(key) if isinstance(key, str) else None
        if pinned is None:
            raise _Denied(record, ToolNotPermittedError())
        record = replace(record, tool_version=pinned)
        if self._shared.tools is None:
            raise _Denied(record, ToolRegistryUnavailableError())
        found = await self._shared.tools.find_version(key, pinned)
        if found is None or found[1].status is AgentLifecycleStatus.DRAFT:
            raise _Denied(record, ToolNotFoundError())
        tool, version = found
        config = version.config
        record = replace(
            record,
            tool_version_id=version.version_id,
            kind=tool.kind,
            side_effect=config.side_effect,
        )
        if tool.kind not in policy.enabled_kinds:
            raise _Denied(record, ToolKindDisabledError())
        handler: PythonTool | None = None
        rest = self._shared.rest_executor if tool.kind is ToolKind.REST else None
        mcp = self._shared.mcp_executor if tool.kind is ToolKind.MCP else None
        if tool.kind in (ToolKind.REST, ToolKind.MCP):
            remote = rest or mcp
            if remote is None or not remote.is_usable(config.binding):
                raise _Denied(record, ToolConnectionUnavailableError())
            if mcp is not None and version.contract_hash is None:
                raise _Denied(record, ToolUnavailableError())  # published without discovery
        else:
            if tool.kind is ToolKind.PYTHON:
                handler = self._shared.python_tools.get(str(config.binding.get("handler")))
            if handler is None:
                raise _Denied(record, ToolUnavailableError())
        if config.requires_approval:
            raise _Denied(record, ToolApprovalRequiredError())
        if record.sequence > policy.max_invocations:
            raise _Denied(record, ToolLimitExceededError())
        limits = self._shared.limits
        if not isinstance(arguments, Mapping):
            raise _Denied(record, ToolInputInvalidError())
        try:
            frozen = freeze_json(arguments, JsonLimits(limits.max_depth, limits.max_nodes))
        except JsonValueError as exc:
            error = ToolLimitExceededError() if exc.kind == "limit" else ToolInputInvalidError()
            raise _Denied(record, error) from None
        size = json_size_bytes(frozen)
        record = replace(record, argument_bytes=size)
        if size > policy.max_argument_bytes:
            raise _Denied(record, ToolLimitExceededError())
        compiled = self._compiled(version, SchemaKind.INPUT)
        if compiled.node_count * count_nodes(frozen) > limits.max_validation_work:
            raise _Denied(record, ToolLimitExceededError())
        issues = await self._shared.validation_executor.run(compiled.validate, frozen)
        if issues:
            details = [ErrorIssue(("arguments", *i.loc), i.msg, i.type) for i in issues]
            raise _Denied(record, ToolInputInvalidError(details=details))
        assert isinstance(frozen, Mapping)  # noqa: S101 - checked above
        if tool.kind is ToolKind.PYTHON:
            assert handler is not None  # noqa: S101 - one of the two exists
            function = handler

            async def call_function(seconds: float) -> object:
                return await function(frozen)

            return record, version, call_function
        try:
            if mcp is not None:
                assert version.contract_hash is not None  # noqa: S101 - checked above
                prepared = mcp.prepare(config, frozen, contract_hash=version.contract_hash)
            else:
                assert rest is not None  # noqa: S101 - checked above
                prepared = rest.prepare(config, frozen)
        except ToolInputInvalidError as error:
            raise _Denied(record, error) from None

        async def call_service(seconds: float) -> object:
            return await prepared.send(
                timeout_seconds=seconds,
                max_result_bytes=policy.max_result_bytes,
                may_send=lambda: not self._closed,
            )

        return record, version, call_service

    def _compiled(self, version: ToolVersion, kind: SchemaKind) -> CompiledSchema:
        schema = (
            version.config.input_schema
            if kind is SchemaKind.INPUT
            else version.config.output_schema
        )
        # Published and archived versions are immutable, so caching by version_id is safe.
        return self._shared.cache.get_or_compile(
            version.version_id,
            kind,
            lambda: self._shared.schema_validator.compile_schema(schema),
        )

    def _time_slice(self, version: ToolVersion) -> float:
        policy = self._shared.policy
        available = self._context.remaining_seconds() - policy.reserve_seconds
        if available < policy.min_invocation_seconds:
            raise ToolTimeoutError
        return min(version.config.timeout_seconds or policy.default_timeout_seconds, available)

    async def _announce(self, record: ToolInvocationRecord) -> None:
        """Fail closed: if the record cannot be stored, nothing is sent."""
        invocations = self._shared.invocations
        if invocations is None:
            raise PersistenceUnavailableError
        announced = replace(record, dispatched=True)  # from here it may have been sent
        try:
            async with asyncio.timeout(self._shared.write_timeout_seconds):
                stored = await invocations.record_call_started(announced)
        except asyncio.CancelledError:
            await self._deny(record, None)
            raise
        except Exception:
            error = PersistenceUnavailableError()
            await self._deny(record, error)
            raise error from None
        if not stored:  # the execution is no longer running (for example reconciled)
            if self._closed:
                raise ToolNotPermittedError(_ENDED)
            raise PersistenceUnavailableError
        self._records[announced.sequence] = announced

    async def _deny(self, record: ToolInvocationRecord, error: RunAgenticError | None) -> None:
        """Record that nothing was sent. Losing this write is logged, not raised."""
        denied = self._resolution(
            record,
            InvocationOutcome.NOT_DISPATCHED,
            error.code if error is not None else _CANCELLED,
            dispatched=False,
        )
        self._records[denied.sequence] = denied
        try:
            if self._shared.invocations is not None:
                async with asyncio.timeout(self._shared.write_timeout_seconds):
                    await self._shared.invocations.record_call_denied(denied)
        except Exception as exc:
            logger.warning(
                "tool invocation denial was not recorded",
                extra={**_fields(denied), "error_type": type(exc).__name__},
            )
        logger.info("tool invocation denied", extra=_fields(denied))

    # --- dispatch -------------------------------------------------------------------------

    async def _dispatch(
        self,
        record: ToolInvocationRecord,
        version: ToolVersion,
        call: "_Send",
        seconds: float,
    ) -> ToolResult:
        unsent = record
        record = replace(record, dispatched=True)
        started = time.monotonic()

        def resolved(
            outcome: InvocationOutcome, error_code: str | None, size: int | None = None
        ) -> ToolInvocationRecord:
            return self._resolution(
                record,
                outcome,
                error_code,
                dispatched=True,
                duration_ms=(time.monotonic() - started) * 1000,
                result_bytes=size,
            )

        unknown = ToolOutcomeUnknownError.code
        try:
            scope = asyncio.timeout(seconds)
            try:
                async with scope:
                    raw = await call(seconds)
            except ToolTransportSignal as signal:
                # Only an executor's evidence counts: a Python function cannot prove anything.
                if record.kind is ToolKind.PYTHON:
                    await self._resolve_after_failure(
                        resolved(InvocationOutcome.OUTCOME_UNKNOWN, unknown)
                    )
                    raise ToolOutcomeUnknownError from None
                if isinstance(signal, ToolNotDelivered):
                    failure: RunAgenticError = (
                        ToolNotPermittedError(_ENDED) if self._closed else ToolUnavailableError()
                    )
                    await self._deny(unsent, failure)
                    raise failure from None
                if isinstance(signal, ToolContractChanged):
                    changed = ToolSchemaChangedError()
                    await self._deny(unsent, changed)
                    raise changed from None
                if isinstance(signal, ToolAnswerInvalid):
                    raise _BadResult(signal.size) from None
                await self._resolve_after_failure(
                    resolved(InvocationOutcome.REJECTED, ToolRejectedError.code)
                )
                raise ToolRejectedError from None
            except Exception:
                # Includes the time slice expiring. The handler's message is never kept.
                await self._resolve_after_failure(
                    resolved(InvocationOutcome.OUTCOME_UNKNOWN, unknown)
                )
                raise ToolOutcomeUnknownError from None
            if scope.expired():  # the handler swallowed the cancellation and returned late
                await self._resolve_after_failure(
                    resolved(InvocationOutcome.OUTCOME_UNKNOWN, unknown)
                )
                raise ToolOutcomeUnknownError
            data, size = await self._checked_result(version, raw)
        except asyncio.CancelledError:
            await self._resolve_after_failure(resolved(InvocationOutcome.OUTCOME_UNKNOWN, unknown))
            raise
        except _BadResult as bad:
            await self._resolve_after_failure(
                resolved(InvocationOutcome.OUTPUT_INVALID, ToolOutputInvalidError.code, bad.size)
            )
            raise ToolOutputInvalidError from None
        done = resolved(InvocationOutcome.SUCCEEDED, None, size)
        try:
            await self._resolve(done)
        except Exception:
            # The tool ran but that cannot be proven durably: fail closed. The record stays in
            # flight and is later reconciled as outcome_unknown.
            raise PersistenceUnavailableError from None
        return ToolResult(data)

    async def _checked_result(self, version: ToolVersion, raw: object) -> tuple[JsonValue, int]:
        limits = self._shared.limits
        try:
            data = freeze_json(raw, JsonLimits(limits.max_depth, limits.max_nodes))
        except JsonValueError:
            raise _BadResult(None) from None
        size = json_size_bytes(data)
        if size > self._shared.policy.max_result_bytes:
            raise _BadResult(size)
        try:
            compiled = self._compiled(version, SchemaKind.OUTPUT)
            if compiled.node_count * count_nodes(data) > limits.max_validation_work:
                raise _BadResult(size)
            issues = await self._shared.validation_executor.run(compiled.validate, data)
        except RunAgenticError:
            raise _BadResult(size) from None
        if issues:
            raise _BadResult(size)  # details are dropped: they could describe the result
        return data, size

    # --- records --------------------------------------------------------------------------

    def _resolution(
        self,
        record: ToolInvocationRecord,
        outcome: InvocationOutcome,
        error_code: str | None,
        *,
        dispatched: bool,
        duration_ms: float | None = None,
        result_bytes: int | None = None,
    ) -> ToolInvocationRecord:
        return replace(
            record,
            outcome=outcome,
            dispatched=dispatched,
            error_code=error_code,
            resolved_at=self._shared.clock(),
            duration_ms=duration_ms,
            result_bytes=result_bytes,
        )

    async def _resolve(self, record: ToolInvocationRecord) -> None:
        assert self._shared.invocations is not None  # noqa: S101 - announced through it
        async with asyncio.timeout(self._shared.write_timeout_seconds):
            await self._shared.invocations.record_call_resolved(record)
        self._records[record.sequence] = record
        logger.info("tool invocation finished", extra=_fields(record))

    async def _resolve_after_failure(self, record: ToolInvocationRecord) -> None:
        """The call already failed: keep that error even if the record cannot be written."""
        try:
            await self._resolve(record)
        except Exception as exc:
            logger.warning(
                "tool invocation outcome was not recorded",
                extra={**_fields(record), "error_type": type(exc).__name__},
            )


def _fields(record: ToolInvocationRecord) -> dict[str, object]:
    return {
        "execution_id": record.execution_id,
        "tool_key": record.tool_key,
        "tool_version": record.tool_version,
        "tool_sequence": record.sequence,
        "tool_outcome": record.outcome.value if record.outcome else None,
        "error_code": record.error_code,
    }


type _Send = Callable[[float], Awaitable[object]]


class _Denied(Exception):
    def __init__(self, record: ToolInvocationRecord, error: RunAgenticError) -> None:
        super().__init__()
        self.record = record
        self.error = error


class _BadResult(Exception):
    def __init__(self, size: int | None) -> None:
        super().__init__()
        self.size = size
