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

Supervisors (M6): a supervisor execution gets an :class:`AgentDelegator`. Each child runs through
this same use case; the only difference is its start write, which stores the child record and the
parent link together. A child's deadline never exceeds what its parent has left. Without a
delegation store (PostgreSQL, for now) supervisors are refused before anything is recorded.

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
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import partial
from uuid import UUID

from run_agentic.application.agent_factory import AgentFactory
from run_agentic.application.delegator import AgentDelegator, ChildStart, DelegationPolicy
from run_agentic.application.execute_agent import AgentExecutionReport, ExecuteAgentUseCase
from run_agentic.application.limits import PayloadLimits
from run_agentic.application.llm_config import usd_to_micros
from run_agentic.application.ports import (
    AgentRepository,
    CompiledSchema,
    DelegationRepository,
    ExecutionHistoryRepository,
    RunRepository,
    SchemaValidator,
)
from run_agentic.application.schema_cache import CompiledSchemaCache, SchemaKind
from run_agentic.application.tool_invoker import ToolInvokerFactory
from run_agentic.application.validation_executor import ValidationExecutor
from run_agentic.domain.agent_registry import (
    Agent,
    AgentRole,
    AgentVersion,
    ResolvedAgentVersion,
    utc_now,
)
from run_agentic.domain.agents import (
    AgentInput,
    ExecutionContext,
    RunScope,
    RunTree,
    TokenUsage,
)
from run_agentic.domain.delegation import DelegationMode, DelegationOutcome, DelegationRecord
from run_agentic.domain.errors import (
    AgentDisabledError,
    AgentExecutionError,
    AgentInputInvalidError,
    AgentOutputInvalidError,
    AgentTimeoutError,
    ErrorIssue,
    ExecutionNotFoundError,
    IdempotencyKeyReusedError,
    OrchestrationUnavailableError,
    PayloadTooLargeError,
    PersistenceUnavailableError,
    ResumeBlockedError,
    ResumeInProgressError,
    ResumeNotReadyError,
    RunAgenticError,
    RunAlreadyCompletedError,
    RunNotResumableError,
    ToolRegistryUnavailableError,
)
from run_agentic.domain.executions import (
    ERROR_CANCELLED,
    ERROR_FAILED,
    ERROR_TIMED_OUT,
    ExecutionOutcome,
    ExecutionRecord,
    ExecutionRecordStatus,
    StepCheckpoint,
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
    RunBudget,
)
from run_agentic.domain.orchestration import (
    WORKFLOW_RUNTIME_TYPE,
    WorkflowLimits,
    parse_workflow,
)
from run_agentic.domain.runs import (
    AttemptReservation,
    ClaimKind,
    NewRun,
    RequestClaim,
    RootStart,
    RootStartKind,
    RunRecord,
    RunState,
    blocked_steps,
    request_fingerprint,
    request_key_hash,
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
    delegations: tuple[DelegationRecord, ...] = ()
    """M6: what this supervisor execution delegated or was refused."""
    resumed: bool = False
    """M6 Phase 6: this execution continued a suspended run."""
    reused_steps: tuple[str, ...] = ()
    """Steps that succeeded earlier and were not run again by this resume."""


class DuplicateRequest(Exception):
    """The same scoped idempotency key and fingerprint was already accepted: nothing was started.
    ``original`` names the first execution and its current status (never an output)."""

    def __init__(self, original: RootStart) -> None:
        super().__init__()
        self.original = original


@dataclass(frozen=True, slots=True)
class _RootPlan:
    """What the first write of a root execution also stores: its run and its request key."""

    run: NewRun | None = None
    request: RequestClaim | None = None


@dataclass(slots=True)
class _ResumePlan:
    run: RunRecord
    outputs: Mapping[str, JsonObject]
    earlier: tuple[DelegationRecord, ...] = ()
    """The delegation records of the run's earlier owners, oldest first."""
    claimed: RunRecord | None = None
    """The run as the winning claim left it (set by the start write)."""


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
        delegations: DelegationRepository | None = None,
        delegation_policy: DelegationPolicy | None = None,
        runs: RunRepository | None = None,
    ) -> None:
        self._runs = runs
        self._delegations = delegations
        self._delegation_policy = delegation_policy or DelegationPolicy()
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
        idempotency_key: str | None = None,
    ) -> RegisteredExecutionReport:
        """Run one registered agent. With an ``idempotency_key`` (scoped to the agent), the same
        key and request returns :class:`DuplicateRequest` instead of running anything again, and
        the same key with another request raises ``IDEMPOTENCY_KEY_REUSED``."""
        started = time.monotonic()
        if idempotency_key is not None and self._runs is None:
            raise OrchestrationUnavailableError  # a key is never silently ignored
        resolved = await self._repository.resolve_executable(agent_id, requested_version)
        agent = resolved.agent
        policy = self._delegation_policy
        if agent.key in policy.disabled_agents:
            raise AgentDisabledError  # like an archived agent: no execution record
        tree = None
        if agent.role is AgentRole.SUPERVISOR:
            if self._delegations is None or self._history is None:
                # Refused before any record, runtime or side effect.
                raise OrchestrationUnavailableError
            tree = self._new_tree(resolved)
        plan = self._root_plan(resolved, requested_version, raw_input, tree, idempotency_key)
        return await self._execute(
            resolved,
            raw_input,
            correlation_id=correlation_id,
            started=started,
            tree=tree,
            root=plan,
        )

    def _root_plan(
        self,
        resolved: ResolvedAgentVersion,
        requested_version: int | None,
        raw_input: Mapping[str, object],
        tree: RunTree | None,
        idempotency_key: str | None,
    ) -> _RootPlan | None:
        """The request key (any agent) and the run (a ``workflow`` supervisor) to store with the
        first write. ``None`` where there is nothing to store."""
        if self._runs is None:
            return None
        policy = self._delegation_policy
        now = self._clock()
        request = None
        data: JsonObject | None = None
        if idempotency_key is not None:
            data = self._freeze(raw_input, PayloadTooLargeError, AgentInputInvalidError)
            request = RequestClaim(
                request_key_hash(idempotency_key),
                request_fingerprint(requested_version, data),
                now + timedelta(seconds=policy.idempotency_retention_seconds),
            )
        run = None
        agent = resolved.agent
        if (
            tree is not None
            and agent.role is AgentRole.SUPERVISOR
            and agent.runtime_type == WORKFLOW_RUNTIME_TYPE
        ):
            try:
                data = data or self._freeze(raw_input, PayloadTooLargeError, AgentInputInvalidError)
            except RunAgenticError:
                data = None  # the run itself reports it; there is nothing to checkpoint
            if data is not None:
                run = NewRun(
                    expires_at=now + timedelta(seconds=policy.checkpoint_retention_seconds),
                    max_depth=tree.max_depth,
                    max_delegations=tree.max_delegations,
                    max_parallel=tree.max_parallel,
                    budget_micros=None if tree.budget is None else tree.budget.limit_micros,
                    input_payload=data,
                )
        return None if request is None and run is None else _RootPlan(run, request)

    async def resume(self, execution_id: UUID, *, correlation_id: str) -> RegisteredExecutionReport:
        """Continue a suspended ``workflow`` run as a new root execution (specification 006,
        section 8). Steps that succeeded are reused, never run again; nothing that may have been
        delivered is repeated. One caller wins the claim; the others are refused."""
        started = time.monotonic()
        if self._runs is None or self._history is None or self._delegations is None:
            raise OrchestrationUnavailableError
        record = await self._history.get(execution_id)
        if record is None:
            raise ExecutionNotFoundError
        run = await self._runs.run_of(execution_id)
        if run is None:
            raise RunNotResumableError
        await self._refuse_unless_suspended(run)
        resolved = await self._repository.resolve_executable(run.agent_id, record.version_number)
        if resolved.agent.key in self._delegation_policy.disabled_agents:
            raise AgentDisabledError
        if resolved.version.version_id != run.version_id:
            raise RunNotResumableError  # the pinned version is not the one stored with the run
        checkpoints = await self._runs.load_checkpoints(run.run_id)
        if checkpoints.run_input is None:
            raise RunNotResumableError  # cleared (expired or closed): nothing to continue from
        earlier = await self._earlier_records(run)
        await self._refuse_if_an_output_is_lost(run, checkpoints.outputs, earlier)
        tree = self._new_tree(resolved)
        tree.max_depth = min(tree.max_depth, run.max_depth)
        tree.max_delegations = min(tree.max_delegations, run.max_delegations)
        tree.max_parallel = min(tree.max_parallel, run.max_parallel)
        limits = [
            v
            for v in (tree.budget and tree.budget.limit_micros, run.budget_micros)
            if v is not None
        ]
        if limits:  # the stricter of the stored budget and today's operator cap
            tree.budget = tree.budget or RunBudget(min(limits))
            tree.budget.limit_micros = min(limits)
            tree.budget.restore(await self._runs.reservations(run.run_id))
        return await self._execute(
            resolved,
            checkpoints.run_input,
            correlation_id=correlation_id,
            started=started,
            tree=tree,
            resume=_ResumePlan(run, checkpoints.outputs, earlier),
        )

    async def _earlier_records(self, run: RunRecord) -> tuple[DelegationRecord, ...]:
        """What the run's earlier owners delegated, oldest first (records only, no payloads)."""
        assert self._delegations is not None  # noqa: S101
        assert self._runs is not None  # noqa: S101
        found: list[DelegationRecord] = []
        for root in await self._runs.roots(run.run_id):
            found.extend(await self._delegations.list_delegations(root))
        return tuple(found)

    async def _refuse_if_an_output_is_lost(
        self, run: RunRecord, outputs: Mapping[str, JsonObject], earlier: Sequence[DelegationRecord]
    ) -> None:
        """A step that succeeded must have its output: re-running it could repeat its effects.

        If a recorded success has no retained output the run is closed as ``blocked`` (final) and
        the step is named. The delegation records stay as the evidence.
        """
        assert self._delegations is not None  # noqa: S101
        assert self._runs is not None  # noqa: S101
        lost: list[str] = []
        for record in earlier:
            if (
                record.mode is DelegationMode.FORWARD
                and record.step is not None
                and record.outcome is DelegationOutcome.SUCCEEDED
                and record.step not in outputs
                and record.step not in lost
            ):
                lost.append(record.step)
        if not lost:
            return
        await self._runs.block_run(run.run_id)
        raise ResumeBlockedError(
            details=tuple(
                ErrorIssue(
                    ("steps", step), "A step output could not be retained.", "output_unavailable"
                )
                for step in lost
            )
        )

    async def _refuse_unless_suspended(self, run: RunRecord) -> None:
        """The refusal that fits a run which is not waiting to be resumed."""
        match run.state:
            case RunState.SUSPENDED:
                return
            case RunState.RUNNING:
                if run.ordinal == 1:
                    raise ResumeNotReadyError
                raise ResumeInProgressError(execution_id=str(run.owner_execution_id))
            case RunState.BLOCKED:
                raise ResumeBlockedError(details=await self._blocked_details(run))
            case RunState.COMPLETED:
                raise RunAlreadyCompletedError
            case _:
                raise RunNotResumableError

    async def _blocked_details(self, run: RunRecord) -> tuple[ErrorIssue, ...]:
        assert self._delegations is not None  # noqa: S101
        assert self._runs is not None  # noqa: S101
        records = await self._delegations.list_delegations(run.owner_execution_id)
        # A blocked run's checkpoints are cleared, so what succeeded is read from the records:
        # the steps named are the ones that started without a confirmed success.
        succeeded = {r.step for r in records if r.outcome is DelegationOutcome.SUCCEEDED}
        found = tuple(
            ErrorIssue(
                ("steps", step),
                "The step started and has no confirmed success.",
                "outcome_unknown",
            )
            for step in blocked_steps(records, succeeded)
        )
        return found or (
            ErrorIssue(("steps",), "A step output could not be retained.", "output_unavailable"),
        )

    # --- delegation (M6) -----------------------------------------------------------------------

    def _new_tree(self, resolved: ResolvedAgentVersion) -> RunTree:
        """The run's limits: the operator's caps, lowered (never raised) by a workflow's own."""
        policy = self._delegation_policy
        wanted = WorkflowLimits()
        if resolved.agent.runtime_type == WORKFLOW_RUNTIME_TYPE:
            wanted = parse_workflow(resolved.version.config.runtime_config).limits
        cost = policy.max_run_cost_micros
        if wanted.max_cost_usd is not None:
            own = usd_to_micros(wanted.max_cost_usd)
            cost = own if cost is None else min(cost, own)
        return RunTree(
            max_depth=min(policy.max_depth, wanted.max_depth or policy.max_depth),
            max_delegations=min(
                policy.max_delegations, wanted.max_delegations or policy.max_delegations
            ),
            max_parallel=min(policy.max_parallel, wanted.max_parallel or policy.max_parallel),
            budget=None if cost is None else RunBudget(cost),
        )

    async def check_delegate_input(
        self, resolved: ResolvedAgentVersion, raw_input: Mapping[str, object]
    ) -> tuple[JsonObject, tuple[ErrorIssue, ...]]:
        """The child's own input check, run before the child exists."""
        try:
            data = self._freeze(raw_input, PayloadTooLargeError, AgentInputInvalidError)
        except AgentInputInvalidError:
            return {}, (ErrorIssue((), "The input is not a JSON object.", "type_error"),)
        schema = self._compiled(resolved.version, SchemaKind.INPUT)
        return data, await self._validate(schema, data, PayloadTooLargeError)

    async def run_delegate(
        self, resolved: ResolvedAgentVersion, data: JsonObject, start: ChildStart
    ) -> JsonObject:
        report = await self._execute(
            resolved,
            data,
            correlation_id=start.correlation_id,
            started=time.monotonic(),
            tree=start.tree,
            child=start,
        )
        return report.output

    async def _execute(
        self,
        resolved: ResolvedAgentVersion,
        raw_input: Mapping[str, object],
        *,
        correlation_id: str,
        started: float,
        tree: RunTree | None,
        child: ChildStart | None = None,
        root: _RootPlan | None = None,
        resume: _ResumePlan | None = None,
    ) -> RegisteredExecutionReport:
        agent, version = resolved.agent, resolved.version
        timeout = self._default_timeout
        if version.config.execution.timeout_seconds is not None:
            timeout = min(timeout, version.config.execution.timeout_seconds)
        remaining = timeout - (time.monotonic() - started)
        if child is not None:
            remaining = min(remaining, child.deadline - time.monotonic())
        attempts = AttemptLog(clock=self._clock)
        context = ExecutionContext.create(
            correlation_id=correlation_id,
            timeout_seconds=max(0.0, remaining),
            metadata={"agent_key": agent.key, "agent_version": str(version.number)},
            attempts=attempts,
            execution_id=child.execution_id if child else None,
            parent=child.link if child else None,
            call_stack=(*(child.call_stack if child else ()), agent.key),
            tree=tree,
        )
        if tree is not None and tree.budget is not None:
            attempts.set_budget(tree.budget.for_execution(context.execution_id))
        log_fields = {
            "execution_id": context.execution_id,
            "correlation_id": correlation_id,
            "agent_id": str(agent.agent_id),
            "agent_version": version.number,
        }
        record = await self._record_start(
            agent, version, context, started, child, root=root, resume=resume
        )
        if tree is not None and root is not None and root.run is not None:
            tree.run = RunScope(UUID(context.execution_id), 1)
        elif tree is not None and resume is not None and resume.claimed is not None:
            claimed = resume.claimed
            tree.run = RunScope(resume.run.run_id, claimed.fencing, resume.outputs, resume.earlier)
            tree.delegations = claimed.delegations_used
        attempts.set_announcer(self._announcer(record, tree))
        invoker = None
        if self._tool_invokers is not None:
            invoker = self._tool_invokers.create(context, version.config.tools)
            context = replace(context, tools=invoker)
        delegator = None
        if agent.role is AgentRole.SUPERVISOR:
            assert self._delegations is not None and tree is not None  # noqa: S101, PT018
            delegator = AgentDelegator(
                runner=self,
                repository=self._repository,
                delegations=self._delegations,
                policy=self._delegation_policy,
                context=context,
                pins=version.config.delegates,
                clock=self._clock,
                write_timeout_seconds=self._history_write_timeout,
            )
            context = replace(context, agents=delegator)
        on_start = None if child is None else partial(self._mark_started, child)
        deadline = asyncio.timeout(context.remaining_seconds())
        try:
            async with deadline:
                try:
                    report, output = await self._run(agent, version, raw_input, context, on_start)
                finally:  # before the outcome is recorded: a retained interface is dead
                    if invoker is not None:
                        invoker.close()
                    if delegator is not None:
                        await delegator.close()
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
        checkpoint = self._checkpoint_of(child, tree, output)
        recorded = await self._finish(
            record,
            started,
            ExecutionRecordStatus.COMPLETED,
            None,
            log_fields,
            usage=recorded_usage,
            attempts=attempts,
            checkpoint=checkpoint,
        )
        if checkpoint is not None and not recorded:
            # The step's output could not be retained atomically with its success. The child
            # stays running (reconciliation will make it outcome_unknown and block the run): the
            # workflow starts nothing further.
            raise PersistenceUnavailableError
        logger.info(
            "registered agent execution completed",
            extra={**log_fields, "duration_ms": round(duration_ms, 3)},
        )
        tool_calls = invoker.records if invoker is not None else ()
        delegated: tuple[DelegationRecord, ...] = ()
        if delegator is not None and self._delegations is not None:
            delegated = await self._delegations.list_delegations(UUID(context.execution_id))
        return RegisteredExecutionReport(
            agent,
            version,
            report,
            output,
            duration_ms,
            model_run,
            tool_calls,
            delegated,
            resumed=resume is not None,
            reused_steps=() if resume is None else tuple(resume.outputs),
        )

    @staticmethod
    def _checkpoint_of(
        child: ChildStart | None, tree: RunTree | None, output: JsonObject
    ) -> StepCheckpoint | None:
        """A top-level workflow step's validated output, retained for a resume."""
        if child is None or tree is None or tree.run is None:
            return None
        link = child.delegation
        if link.depth != 1 or link.mode is not DelegationMode.FORWARD or link.step is None:
            return None
        return StepCheckpoint(tree.run.run_id, tree.run.fencing, link.step, output)

    # --- execution history ---------------------------------------------------------------------

    async def _record_start(
        self,
        agent: Agent,
        version: AgentVersion,
        context: ExecutionContext,
        started: float,
        child: ChildStart | None = None,
        *,
        root: _RootPlan | None = None,
        resume: _ResumePlan | None = None,
    ) -> ExecutionRecord | None:
        """Write the RUNNING record before the runtime starts. Fails closed.

        A child has exactly one start write: the record and its parent link together. A root
        execution with a run or a request key stores them in that same write; a resume stores its
        record in the claim."""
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
            parent=context.parent,
        )
        try:
            async with asyncio.timeout(self._history_write_timeout):
                if resume is not None:
                    assert self._runs is not None  # noqa: S101 - resume needs one
                    claim = await self._runs.claim_resume(resume.run.run_id, record, self._clock())
                    if claim.kind is not ClaimKind.CLAIMED or claim.run is None:
                        await self._refuse_claim(claim.kind, claim.run or resume.run)
                    assert claim.run is not None  # noqa: S101
                    resume.claimed = claim.run
                elif root is not None and self._runs is not None:
                    started_root = await self._runs.start_root(
                        record, run=root.run, request=root.request
                    )
                    if started_root.kind is RootStartKind.CONFLICT:
                        raise IdempotencyKeyReusedError
                    if started_root.kind is RootStartKind.DUPLICATE:
                        raise DuplicateRequest(started_root)
                elif child is None:
                    await self._history.record_started(record)
                else:
                    assert self._delegations is not None  # noqa: S101 - a delegator needs one
                    if not await self._delegations.create_child(record, child.delegation):
                        raise PersistenceUnavailableError
                    child.created = True
        except asyncio.CancelledError:
            # The write may or may not have landed; the compare-and-swap is a no-op if it did not.
            await self._finish(
                record, started, ExecutionRecordStatus.CANCELLED, ERROR_CANCELLED, {}
            )
            raise
        except (RunAgenticError, DuplicateRequest):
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

    async def _refuse_claim(self, kind: ClaimKind, run: RunRecord) -> None:
        """The claim is the authority: its loser is told why (the state it found)."""
        match kind:
            case ClaimKind.NOT_READY:
                raise ResumeNotReadyError
            case ClaimKind.IN_PROGRESS:
                raise ResumeInProgressError(execution_id=str(run.owner_execution_id))
            case ClaimKind.BLOCKED:
                raise ResumeBlockedError(details=await self._blocked_details(run))
            case ClaimKind.COMPLETED:
                raise RunAlreadyCompletedError
            case _:
                raise RunNotResumableError

    async def _mark_started(self, child: ChildStart) -> None:
        """Commit "the handler may run" before it does. Fails closed."""
        assert self._delegations is not None  # noqa: S101 - a delegator needs one
        try:
            async with asyncio.timeout(self._history_write_timeout):
                marked = await self._delegations.mark_delegation_started(
                    child.execution_id, self._clock()
                )
        except RunAgenticError:
            raise
        except Exception as exc:
            logger.error(
                "delegation start could not be recorded; the delegate was not invoked",
                extra={
                    "execution_id": str(child.execution_id),
                    "error_type": type(exc).__name__,
                },
            )
            raise PersistenceUnavailableError from None
        if not marked:
            raise PersistenceUnavailableError
        child.invoked = True  # from here the handler may run: nothing is retried any more

    def _announcer(
        self, record: ExecutionRecord | None, tree: RunTree | None = None
    ) -> AttemptAnnouncer | None:
        """The durable "about to dispatch" write, run inside the gateway right before each
        provider call. Fails closed: if it cannot be recorded, nothing is sent."""
        history = self._history
        if history is None or record is None:
            return None

        async def announce(number: int, model: ModelRef, started_at: datetime) -> None:
            reservation = None
            if tree is not None and tree.run is not None and tree.budget is not None:
                held = tree.budget.entries.get((str(record.execution_id), number))
                if held is not None:  # the worst case the gateway reserved for this attempt
                    reservation = AttemptReservation(tree.run.run_id, held)
            try:
                async with asyncio.timeout(self._history_write_timeout):
                    durable = await history.record_attempt_started(
                        record.execution_id, number, model, started_at, reservation=reservation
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
        checkpoint: StepCheckpoint | None = None,
    ) -> bool:
        """Write the terminal state in its own short, shielded and bounded operation.

        Never raises (except ``CancelledError`` if the caller is cancelled again while waiting):
        the result or error the caller already has must not be replaced by a bookkeeping failure.
        Returns whether the write was stored; a step's output is only retained (and the workflow
        only advances) when it was.
        """
        if self._history is None or record is None:
            return True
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
            checkpoint=checkpoint,
        )
        task = asyncio.get_running_loop().create_task(
            self._write_terminal(record, outcome, log_fields)
        )
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)
        return await asyncio.shield(task)

    async def _write_terminal(
        self, record: ExecutionRecord, outcome: ExecutionOutcome, log_fields: Mapping[str, object]
    ) -> bool:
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
            return False
        if not recorded:
            logger.warning("execution record was not in the running state", extra=fields)
        return recorded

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
        on_start: Callable[[], Awaitable[None]] | None = None,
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
        if on_start is not None:
            await on_start()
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
