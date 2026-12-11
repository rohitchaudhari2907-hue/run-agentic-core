"""Ports (interfaces) that infrastructure adapters implement."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Protocol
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
from run_agentic.domain.errors import ErrorIssue
from run_agentic.domain.executions import ExecutionOutcome, ExecutionQuery, ExecutionRecord
from run_agentic.domain.json_types import JsonObject, JsonValue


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
        """RUNNING -> terminal (compare-and-swap). ``False`` if missing or already terminal."""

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


@dataclass(frozen=True, slots=True)
class ReadinessReport:
    """Result of a readiness probe: ``checks`` maps a check name to a fixed-vocabulary status
    (``ok``, ``not_applicable``, ``unavailable``, ``timeout``, ``schema_incompatible`` ...)."""

    ready: bool
    checks: Mapping[str, str]


class ReadinessProbe(Protocol):
    """Verifies that the selected repository backend is usable. Must not expose internals."""

    async def check(self) -> ReadinessReport: ...
