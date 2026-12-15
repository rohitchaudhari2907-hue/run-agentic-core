"""Ports (interfaces) that infrastructure adapters implement."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Protocol, runtime_checkable
from uuid import UUID

from run_agentic.domain.agent_registry import (
    Agent,
    AgentConfig,
    AgentQuery,
    AgentSnapshot,
    AgentSummary,
    AgentVersion,
    Page,
    ResolvedAgentVersion,
)
from run_agentic.domain.agents import AgentDefinition, AgentInput, AgentResult, ExecutionContext
from run_agentic.domain.delegation import DelegationRecord
from run_agentic.domain.errors import ErrorIssue
from run_agentic.domain.executions import ExecutionOutcome, ExecutionQuery, ExecutionRecord
from run_agentic.domain.json_types import JsonObject, JsonValue
from run_agentic.domain.llm import (
    AttemptRecord,
    LlmRequest,
    LlmResponse,
    ModelRef,
    ProviderCapabilities,
)
from run_agentic.domain.prompts import (
    Prompt,
    PromptConfig,
    PromptQuery,
    PromptSnapshot,
    PromptSummary,
    PromptVersion,
)
from run_agentic.domain.runs import (
    AttemptReservation,
    NewRun,
    RequestClaim,
    ResumeClaim,
    RootStart,
    RunCheckpoints,
    RunRecord,
)
from run_agentic.domain.tools import (
    Tool,
    ToolConfig,
    ToolInvocationRecord,
    ToolQuery,
    ToolSnapshot,
    ToolSummary,
    ToolVersion,
)


class AgentRuntime(Protocol):
    """Provider-independent, asynchronous agent execution contract.

    Implementations must be safe for concurrent use, must not keep per-execution state on
    ``self``, and must let ``asyncio.CancelledError`` propagate.
    """

    async def execute(
        self,
        definition: AgentDefinition,
        agent_input: AgentInput,
        context: ExecutionContext,
    ) -> AgentResult: ...


# --- M2: agent management ports -----------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RuntimeDescriptor:
    """Discovery metadata for a registered runtime type (plain JSON-compatible values)."""

    runtime_type: str
    description: str
    runtime_config_schema: JsonObject
    details: JsonObject = field(default_factory=dict)


class RuntimeProvider(Protocol):
    """Validates runtime-specific configuration and creates runtimes for an agent version.

    ``create_runtime`` returns a stateless runtime bound to the immutable version snapshot, so
    the :class:`AgentRuntime` protocol stays unchanged. Providers are registered once, at
    application startup.
    """

    runtime_type: str

    def describe(self) -> RuntimeDescriptor: ...

    def validate_config(self, runtime_config: JsonObject) -> None:
        """Raise ``InvalidAgentConfigurationError`` (or a more specific error) if invalid."""

    def create_runtime(self, agent: Agent, version: AgentVersion) -> AgentRuntime: ...


@runtime_checkable
class PublishValidatingRuntimeProvider(Protocol):
    """Optional extension of :class:`RuntimeProvider` (M4): extra checks run only at publish.

    Draft saves call ``validate_config`` only, so drafts can be authored before a route is
    enabled. Publication additionally calls ``validate_for_publish`` with the complete
    configuration (for example to check the operator allowlist and the output schema). Providers
    that do not implement it are unaffected, so host-supplied providers stay compatible.
    """

    def validate_for_publish(self, config: AgentConfig) -> None:
        """Raise ``InvalidAgentConfigurationError`` (locations relative to ``runtime_config``)."""


@runtime_checkable
class AsyncPublishValidatingRuntimeProvider(Protocol):
    """Optional extension (M5): publish-time checks that need I/O, for example resolving the
    prompt version an agent pins. Runs after :class:`PublishValidatingRuntimeProvider`."""

    async def avalidate_for_publish(self, config: AgentConfig) -> None:
        """Raise ``InvalidAgentConfigurationError`` (locations relative to ``runtime_config``)."""


class CompiledSchema(Protocol):
    """A validated, ready-to-use JSON Schema."""

    node_count: int

    def validate(self, instance: JsonValue) -> tuple[ErrorIssue, ...]:
        """Return sanitized issues (never submitted values or schema contents); empty if valid."""


class SchemaValidator(Protocol):
    """Compiles restricted JSON Schema definitions. Implementations must not resolve references
    or retrieve anything from outside the document."""

    def compile_schema(self, schema: JsonObject) -> CompiledSchema:
        """Validate the definition and return a compiled schema.

        Raises ``InvalidAgentConfigurationError`` with sanitized details if the schema uses an
        unsupported keyword or exceeds a configured limit.
        """


class AgentRepository(Protocol):
    """Persistence port for agents and their versions.

    Every method is atomic: it either applies completely or leaves the store unchanged, and it
    checks the preconditions listed below inside the same unit of work (a database transaction
    in M3). Check order in mutators: not found -> agent archived -> lifecycle state -> revision
    conflict. Implementations must store and return immutable objects (or copies); callers
    never mutate returned values.

    Errors: ``AgentNotFoundError``, ``AgentVersionNotFoundError``, ``AgentArchivedError``,
    ``VersionImmutableError``, ``InvalidStateTransitionError``, ``VersionConflictError``,
    ``DraftAlreadyExistsError``, ``AgentKeyConflictError``, ``AgentIdConflictError``.
    """

    async def add_agent(self, agent: Agent, first_version: AgentVersion) -> None:
        """Atomically store a new agent and its first (draft) version. Keys and IDs are unique."""

    async def get_snapshot(self, agent_id: UUID) -> AgentSnapshot | None:
        """Agent plus all versions, read consistently."""

    async def list_agents(self, query: AgentQuery) -> Page[AgentSummary]:
        """Deterministically ordered page of summaries computed from consistent snapshots."""

    async def create_draft(
        self,
        agent_id: UUID,
        config: AgentConfig,
        *,
        version_id: UUID,
        expected_agent_revision: int,
        now: datetime,
    ) -> AgentVersion:
        """Allocate the next version number and store a new draft.

        Fails if the agent is archived, ``expected_agent_revision`` is stale, or a draft
        already exists. Allocation, the one-draft rule and the agent update are one atomic step.
        """

    async def update_draft(
        self,
        agent_id: UUID,
        number: int,
        config: AgentConfig,
        *,
        expected_revision: int,
        now: datetime,
    ) -> AgentVersion:
        """Replace the configuration of a draft (compare-and-swap on the version revision)."""

    async def publish_version(
        self, agent_id: UUID, number: int, *, expected_revision: int, now: datetime
    ) -> AgentVersion:
        """DRAFT -> PUBLISHED (compare-and-swap); also bumps the agent revision."""

    async def archive_version(
        self, agent_id: UUID, number: int, *, expected_revision: int, now: datetime
    ) -> AgentVersion:
        """DRAFT or PUBLISHED -> ARCHIVED (compare-and-swap); also bumps the agent revision."""

    async def archive_agent(
        self, agent_id: UUID, *, expected_agent_revision: int, now: datetime
    ) -> AgentSnapshot:
        """Archive the agent and all its non-archived versions atomically."""

    async def find_version(self, key: str, number: int) -> ResolvedAgentVersion | None:
        """The exact version of the agent with ``key``, in any lifecycle state, or ``None``."""
        ...

    async def resolve_executable(self, agent_id: UUID, number: int | None) -> ResolvedAgentVersion:
        """Select the version to execute from one consistent snapshot.

        Raises ``AgentNotFoundError``, ``AgentVersionNotFoundError``, ``AgentNotExecutableError``
        or ``VersionNotExecutableError`` (see ``select_executable_version``).
        """


# --- M3: execution history and readiness ports ---------------------------------------------


class ExecutionHistoryRepository(Protocol):
    """Persistence port for execution records (history, not checkpointing).

    Writes are short, independent operations: the caller never holds a transaction or lock while
    an agent runs. ``record_started`` and ``record_finished`` are separate calls; the terminal
    write is a compare-and-swap on ``status = running``.

    Errors: adapters raise ``PersistenceError`` subclasses (``PersistenceUnavailableError``,
    ``TransactionAbortedError``, ``CommitOutcomeUnknownError``, ``ExecutionHistoryCapacityError``)
    and ``ExecutionIdConflictError``; they never leak driver details.
    """

    async def record_started(self, record: ExecutionRecord) -> None:
        """Store a new RUNNING record. Fails if the ID exists or capacity is exhausted."""

    async def record_finished(self, execution_id: UUID, outcome: ExecutionOutcome) -> bool:
        """RUNNING -> terminal (compare-and-swap). ``False`` if missing or already terminal.

        ``outcome.attempts`` are stored in the **same atomic step** as the terminal state, resolving
        any attempt announced earlier. Only the winner of the compare-and-swap writes attempts, so
        repeated or racing finalisation can never duplicate an attempt or its usage.
        """

    async def record_attempt_started(
        self,
        execution_id: UUID,
        number: int,
        model: ModelRef,
        started_at: datetime,
        *,
        reservation: AttemptReservation | None = None,
    ) -> bool:
        """Durably announce, **before the provider is called**, that attempt ``number`` is about
        to be dispatched (state ``in_flight``). Own short transaction; idempotent per attempt.

        Returns ``False`` if the execution is unknown or no longer RUNNING (for example it was
        reconciled): the caller must then not dispatch. After this returns ``True`` and the
        process dies, history still shows that a call *may* have been sent: it is resolved as
        ``outcome_unknown`` by reconciliation, never as "not dispatched" and never replayed.

        A ``reservation`` (a resumable run's tree budget) is stored in the same atomic step, with
        the run locked. ``False`` also if it would exceed the run's budget: nothing is sent.
        """

    async def get_attempts(self, execution_id: UUID) -> tuple[AttemptRecord, ...]:
        """Attempts of one execution in attempt order (empty for non-LLM or unknown executions)."""

    async def get(self, execution_id: UUID) -> ExecutionRecord | None: ...

    async def list(self, query: ExecutionQuery) -> Page[ExecutionRecord]:
        """Newest first. Items and ``total`` come from one consistent snapshot, so an empty page
        beyond the end still reports the true total."""

    async def count_stale(self, grace: timedelta) -> int:
        """RUNNING records whose deadline plus ``grace`` has passed (read-only)."""

    async def reconcile_stale(self, grace: timedelta) -> int:
        """Mark stale RUNNING records INTERRUPTED (outcome unknown) and return how many.

        One conditional, idempotent, repeatable operation that is safe to run from several
        processes at once. It never re-runs an agent and never fabricates a result.
        """


class DelegationRepository(Protocol):
    """Parent/child records of supervisor runs (M6). Only the in-memory adapter exists so far;
    without one, supervisor execution is refused.

    A child's ``record_finished`` (:class:`ExecutionHistoryRepository`) also resolves its
    delegation, in the same atomic step.
    """

    async def create_child(self, child: ExecutionRecord, delegation: DelegationRecord) -> bool:
        """Store the RUNNING child record and its parent link as **one** atomic step.

        This is the child's only start write. ``False`` if the parent is no longer running.
        """
        ...

    async def mark_delegation_started(self, child_execution_id: UUID, started_at: datetime) -> bool:
        """Committed before the delegate's handler is invoked. ``False``: do not invoke it."""
        ...

    async def record_refusal(self, delegation: DelegationRecord) -> bool:
        """A delegation refused before any child existed. ``False`` if the parent ended."""
        ...

    async def list_delegations(self, parent_execution_id: UUID) -> tuple[DelegationRecord, ...]:
        """In call order."""
        ...


class RunRepository(Protocol):
    """Durable workflow runs, checkpoints, request keys and budget reservations (M6 Phase 6).

    Implemented by the history adapters, because the writes that matter are atomic with history:
    the first root execution record, its run and its request key are one step; a child's terminal
    state, its delegation and its step checkpoint are one step (``ExecutionOutcome.checkpoint``);
    the end of a root execution and the state of its run are one step. Payloads (the run input and
    step outputs) are only ever read back by :meth:`load_checkpoints`.
    """

    async def start_root(
        self,
        record: ExecutionRecord,
        *,
        run: NewRun | None = None,
        request: RequestClaim | None = None,
    ) -> RootStart:
        """Store a new RUNNING root record, atomically with its run and its request key.

        With a ``request``: the same scoped key and fingerprint, whatever the original's status,
        returns ``DUPLICATE`` with the original execution (nothing is stored); the same key with
        another fingerprint returns ``CONFLICT``; an expired key (whose original is no longer
        running) is taken over. Exactly one of any number of simultaneous first requests is
        ``NEW``.
        """
        ...

    async def get_run(self, run_id: UUID) -> RunRecord | None: ...

    async def run_of(self, execution_id: UUID) -> RunRecord | None:
        """The run a root execution (original or resume) belongs to, if any."""
        ...

    async def claim_resume(
        self, run_id: UUID, record: ExecutionRecord, now: datetime
    ) -> ResumeClaim:
        """One compare-and-swap: ``suspended`` -> ``running``, fencing + 1, the new owner record
        stored. Exactly one caller wins; the others are told why not."""
        ...

    async def load_checkpoints(self, run_id: UUID) -> RunCheckpoints: ...

    async def reservations(self, run_id: UUID) -> Mapping[tuple[str, int], int]:
        """The durable budget reservations of a run, by ``(execution_id, attempt_number)``."""
        ...

    async def expire_runs(self) -> int:
        """Cleanup: runs past their expiry that are not running become ``expired`` and their
        checkpoint payloads are set to ``NULL``. Returns how many runs changed."""
        ...

    async def roots(self, run_id: UUID) -> tuple[UUID, ...]:
        """The run's root executions (the original, then each resume), oldest first."""
        ...

    async def block_run(self, run_id: UUID) -> bool:
        """``suspended`` -> ``blocked`` (final) with the checkpoint payloads cleared, for a run
        whose required step output cannot be recovered. ``False`` if it was not suspended."""
        ...


@dataclass(frozen=True, slots=True)
class ReadinessReport:
    """Result of a readiness probe: ``checks`` maps a check name to a fixed-vocabulary status
    (``ok``, ``not_applicable``, ``unavailable``, ``timeout``, ``schema_incompatible`` ...)."""

    ready: bool
    checks: Mapping[str, str]


class ReadinessProbe(Protocol):
    """Verifies that the selected repository backend is usable. Must not expose internals."""

    async def check(self) -> ReadinessReport: ...


# --- M4: LLM gateway ports ------------------------------------------------------------------


class LlmProviderClient(Protocol):
    """One model provider (OpenAI, Anthropic, Bedrock, the offline fake ...).

    ``invoke`` performs **exactly one** provider request: SDK-level retries must be disabled,
    because the gateway owns retries (ADR-0017). Failures are raised as classified
    :class:`~run_agentic.domain.llm.LlmProviderError`; ``CancelledError`` must propagate.
    Implementations never log request or response content and never expose credentials.
    """

    provider: str
    capabilities: ProviderCapabilities

    def is_configured(self) -> bool:
        """True if credentials are available. Must not reveal them or perform network I/O."""

    def check_output_schema(self, schema: JsonObject, *, strict: bool) -> tuple[ErrorIssue, ...]:
        """Sanitised problems that stop this provider from enforcing ``schema``; empty if ok."""

    async def invoke(self, request: LlmRequest) -> LlmResponse: ...


# --- M5: prompt registry port ---------------------------------------------------------------


class PromptRepository(Protocol):
    """Persistence port for prompts and their versions (same rules as :class:`AgentRepository`).

    Every method is atomic and checks its preconditions in the same unit of work. Check order in
    mutators: not found -> prompt archived -> lifecycle state -> revision conflict. Implementations
    store and return immutable objects. State belongs to the repository instance: there is no
    module-level or process-global registry.

    Errors: ``PromptNotFoundError``, ``PromptVersionNotFoundError``, ``PromptArchivedError``,
    ``VersionImmutableError``, ``InvalidStateTransitionError``, ``VersionConflictError``,
    ``DraftAlreadyExistsError``, ``PromptKeyConflictError``, ``PromptIdConflictError``.
    """

    async def add_prompt(self, prompt: Prompt, first_version: PromptVersion) -> None:
        """Atomically store a new prompt and its first (draft) version. Keys and IDs are unique."""

    async def get_snapshot(self, prompt_id: UUID) -> PromptSnapshot | None:
        """Prompt plus all versions, read consistently."""

    async def list_prompts(self, query: PromptQuery) -> Page[PromptSummary]:
        """Deterministically ordered page of summaries computed from consistent snapshots."""

    async def find_version(self, key: str, number: int) -> tuple[Prompt, PromptVersion] | None:
        """The prompt with this key and its version ``number`` from one consistent read, or
        ``None`` if either does not exist. Any status is returned; the caller decides eligibility.
        """

    async def create_draft(
        self,
        prompt_id: UUID,
        config: PromptConfig,
        *,
        version_id: UUID,
        expected_prompt_revision: int,
        now: datetime,
    ) -> PromptVersion:
        """Allocate the next version number and store a new draft (one draft at a time)."""

    async def update_draft(
        self,
        prompt_id: UUID,
        number: int,
        config: PromptConfig,
        *,
        expected_revision: int,
        now: datetime,
    ) -> PromptVersion:
        """Replace the configuration of a draft (compare-and-swap on the version revision)."""

    async def publish_version(
        self, prompt_id: UUID, number: int, *, expected_revision: int, now: datetime
    ) -> PromptVersion:
        """DRAFT -> PUBLISHED (compare-and-swap); also bumps the prompt revision."""

    async def archive_version(
        self, prompt_id: UUID, number: int, *, expected_revision: int, now: datetime
    ) -> PromptVersion:
        """DRAFT or PUBLISHED -> ARCHIVED (compare-and-swap); also bumps the prompt revision."""

    async def archive_prompt(
        self, prompt_id: UUID, *, expected_prompt_revision: int, now: datetime
    ) -> PromptSnapshot:
        """Archive the prompt and all its non-archived versions atomically."""


class ToolRepository(Protocol):
    """Persistence port for tools and their versions (same rules as :class:`PromptRepository`).

    Every method is atomic and checks its preconditions in the same unit of work. Check order in
    mutators: not found -> tool archived -> lifecycle state -> revision conflict. Implementations
    store and return immutable objects. State belongs to the repository instance.

    Errors: ``ToolNotFoundError``, ``ToolVersionNotFoundError``, ``ToolArchivedError``,
    ``VersionImmutableError``, ``InvalidStateTransitionError``, ``VersionConflictError``,
    ``DraftAlreadyExistsError``, ``ToolKeyConflictError``, ``ToolIdConflictError``.
    """

    async def add_tool(self, tool: Tool, first_version: ToolVersion) -> None:
        """Atomically store a new tool and its first (draft) version. Keys and IDs are unique."""

    async def get_snapshot(self, tool_id: UUID) -> ToolSnapshot | None:
        """Tool plus all versions, read consistently."""

    async def list_tools(self, query: ToolQuery) -> Page[ToolSummary]:
        """Deterministically ordered page of summaries computed from consistent snapshots."""

    async def find_version(self, key: str, number: int) -> tuple[Tool, ToolVersion] | None:
        """The tool with this key and its version ``number`` from one consistent read, or
        ``None`` if either does not exist. Any status is returned; the caller decides eligibility.
        """

    async def create_draft(
        self,
        tool_id: UUID,
        config: ToolConfig,
        *,
        version_id: UUID,
        expected_tool_revision: int,
        now: datetime,
    ) -> ToolVersion:
        """Allocate the next version number and store a new draft (one draft at a time)."""

    async def update_draft(
        self,
        tool_id: UUID,
        number: int,
        config: ToolConfig,
        *,
        expected_revision: int,
        now: datetime,
    ) -> ToolVersion:
        """Replace the configuration of a draft (compare-and-swap on the version revision)."""

    async def publish_version(
        self,
        tool_id: UUID,
        number: int,
        *,
        expected_revision: int,
        now: datetime,
        contract_hash: str | None = None,
    ) -> ToolVersion:
        """DRAFT -> PUBLISHED (compare-and-swap); also bumps the tool revision.

        ``contract_hash`` is stored with the published version and never changes."""

    async def archive_version(
        self, tool_id: UUID, number: int, *, expected_revision: int, now: datetime
    ) -> ToolVersion:
        """DRAFT or PUBLISHED -> ARCHIVED (compare-and-swap); also bumps the tool revision."""

    async def archive_tool(
        self, tool_id: UUID, *, expected_tool_revision: int, now: datetime
    ) -> ToolSnapshot:
        """Archive the tool and all its non-archived versions atomically."""


class ToolInvocationRepository(Protocol):
    """Record-before-dispatch log of tool calls (ADR-0019). Metadata only, never payloads.

    Records are identified by ``(execution_id, sequence)`` and are resolved exactly once;
    ``ToolInvocationConflictError`` refuses a second announcement or resolution. Records belong to
    an execution in history: none is added once that execution has stopped running, finalising or
    reconciling it closes unresolved calls as ``outcome_unknown``, and they are never replayed.
    """

    async def record_call_started(self, record: ToolInvocationRecord) -> bool:
        """Durably store an in-flight record. ``False`` if the execution is not running: nothing
        may then be dispatched."""

    async def record_call_resolved(self, record: ToolInvocationRecord) -> None:
        """Move an in-flight record to its final outcome."""

    async def record_call_denied(self, record: ToolInvocationRecord) -> bool:
        """Store a ``not_dispatched`` outcome: a new record, or the resolution of an in-flight
        one when the caller knows nothing was sent. ``False`` if the execution is not running."""

    async def list_calls(self, execution_id: str) -> tuple[ToolInvocationRecord, ...]:
        """The records of one execution, ordered by sequence."""


# --- M5: tool executors ---------------------------------------------------------------------


class ToolTransportSignal(Exception):
    """What an executor can prove about a failed call. Any other exception is unknown."""


class ToolNotDelivered(ToolTransportSignal):
    """Positive evidence that nothing was sent."""


class ToolAnswerRejected(ToolTransportSignal):
    """The service answered with a definitive refusal."""


class ToolAnswerInvalid(ToolTransportSignal):
    """The service answered, but the answer is unusable. ``size`` is the bytes seen, if any."""

    def __init__(self, size: int | None) -> None:
        super().__init__()
        self.size = size


class ToolContractChanged(ToolTransportSignal):
    """The server no longer advertises the pinned contract; the tool was not called."""


class ToolContractUnavailable(Exception):
    """A published contract could not be read. ``missing``: the server has no such tool."""

    def __init__(self, *, missing: bool) -> None:
        super().__init__()
        self.missing = missing


class PreparedToolCall(Protocol):
    async def send(
        self, *, timeout_seconds: float, max_result_bytes: int, may_send: Callable[[], bool]
    ) -> object:
        """Send once. ``may_send`` is asked again immediately before anything is written."""


class ToolExecutor(Protocol):
    """Calls tools of one remote kind through operator-configured connections."""

    def is_usable(self, binding: JsonObject) -> bool: ...

    def prepare(self, config: ToolConfig, arguments: JsonObject) -> PreparedToolCall:
        """Map arguments to a call without sending. Raises ``ToolInputInvalidError``."""

    async def aclose(self) -> None: ...


class McpToolExecutor(Protocol):
    """Calls MCP tools and reads what a server advertises for them."""

    def is_usable(self, binding: JsonObject) -> bool: ...

    async def contract_hash(self, binding: JsonObject, *, timeout_seconds: float) -> str:
        """Hash the advertised contract without calling the tool.

        Raises ``ToolContractUnavailable``.
        """

    def prepare(
        self, config: ToolConfig, arguments: JsonObject, *, contract_hash: str
    ) -> PreparedToolCall: ...

    async def aclose(self) -> None: ...
