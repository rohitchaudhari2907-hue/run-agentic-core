"""Agent Registry use cases: registration, drafts, publication, archival and queries.

Concurrency policy (ADR-0008): every mutation is an atomic repository operation guarded by
optimistic concurrency. Callers pass the ``revision`` they last saw; a stale value yields
``VersionConflictError``. Archived agents accept no drafts, updates or publication. Executions
that already resolved a version keep their immutable snapshot; new executions are rejected.
"""

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from uuid import UUID, uuid4

from run_agentic.application.agent_factory import AgentFactory
from run_agentic.application.delegate_pins import DelegatePinService
from run_agentic.application.ports import AgentRepository, SchemaValidator
from run_agentic.application.tool_pins import ToolPinService
from run_agentic.domain.agent_registry import (
    Agent,
    AgentConfig,
    AgentLifecycleStatus,
    AgentQuery,
    AgentRef,
    AgentRole,
    AgentSnapshot,
    AgentSummary,
    AgentVersion,
    ExecutionConfig,
    Page,
    ensure_agent_mutable,
    summarize,
    utc_now,
)
from run_agentic.domain.errors import (
    AgentNotFoundError,
    AgentVersionNotFoundError,
    ErrorIssue,
    InvalidAgentConfigurationError,
    RunAgenticError,
    UnsupportedRoleError,
)
from run_agentic.domain.orchestration import (
    WORKFLOW_RUNTIME_TYPE,
    parse_workflow,
    role_issues,
)
from run_agentic.domain.tools import ToolRef

logger = logging.getLogger(__name__)

type Clock = Callable[[], datetime]
type IdFactory = Callable[[], UUID]


@dataclass(frozen=True, slots=True)
class AgentConfigInput:
    """Untrusted configuration as received from a client; validated into an AgentConfig."""

    display_name: str
    description: str
    input_schema: Mapping[str, object]
    output_schema: Mapping[str, object]
    runtime_config: Mapping[str, object]
    timeout_seconds: float | None = None
    tools: tuple[ToolRef, ...] = ()
    delegates: tuple[AgentRef, ...] = ()


@dataclass(frozen=True, slots=True)
class RegisterAgentCommand:
    key: str
    runtime_type: str
    role: AgentRole
    config: AgentConfigInput


def _with_prefix(exc: RunAgenticError, prefix: str) -> RunAgenticError:
    """Re-create ``exc`` with ``prefix`` prepended to every detail location."""
    details = [replace(issue, loc=(prefix, *issue.loc)) for issue in exc.details]
    return type(exc)(exc.message, details=details)


class AgentRegistryService:
    def __init__(
        self,
        repository: AgentRepository,
        factory: AgentFactory,
        schema_validator: SchemaValidator,
        *,
        max_timeout_seconds: float,
        supported_roles: frozenset[AgentRole] = frozenset(AgentRole),
        clock: Clock = utc_now,
        id_factory: IdFactory = uuid4,
        tool_pins: ToolPinService | None = None,
        delegate_pins: DelegatePinService | None = None,
    ) -> None:
        self._tool_pins = tool_pins or ToolPinService(None)
        self._delegate_pins = delegate_pins or DelegatePinService(repository, max_depth=3)
        self._repository = repository
        self._factory = factory
        self._schema_validator = schema_validator
        self._max_timeout_seconds = max_timeout_seconds
        self._supported_roles = supported_roles
        self._clock = clock
        self._id_factory = id_factory

    @property
    def supported_roles(self) -> tuple[AgentRole, ...]:
        return tuple(sorted(self._supported_roles))

    # --- validation ----------------------------------------------------------------------

    def _validate_config(self, runtime_type: str, role: AgentRole, config: AgentConfig) -> None:
        try:
            self._factory.validate_runtime_config(runtime_type, config.runtime_config)
        except RunAgenticError as exc:
            raise _with_prefix(exc, "runtime_config") from None
        issues = role_issues(role, runtime_type, config)
        if issues:
            raise InvalidAgentConfigurationError(details=issues)
        if config.tools and not self._factory.supports_tools(runtime_type):
            raise InvalidAgentConfigurationError(
                details=[ErrorIssue(("tools",), "This runtime cannot call tools.", "unsupported")]
            )
        for field_name in ("input_schema", "output_schema"):
            try:
                self._schema_validator.compile_schema(getattr(config, field_name))
            except InvalidAgentConfigurationError as exc:
                raise _with_prefix(exc, field_name) from None
        timeout = config.execution.timeout_seconds
        if timeout is not None and timeout > self._max_timeout_seconds:
            raise InvalidAgentConfigurationError(
                details=[
                    ErrorIssue(
                        ("execution", "timeout_seconds"),
                        "Exceeds the maximum allowed execution timeout.",
                        "limit",
                    )
                ]
            )

    def _build_config(
        self, runtime_type: str, role: AgentRole, raw: AgentConfigInput
    ) -> AgentConfig:
        config = AgentConfig(
            display_name=raw.display_name,
            description=raw.description,
            input_schema=raw.input_schema,  # type: ignore[arg-type]  # frozen/validated in domain
            output_schema=raw.output_schema,  # type: ignore[arg-type]
            runtime_config=raw.runtime_config,  # type: ignore[arg-type]
            execution=ExecutionConfig(timeout_seconds=raw.timeout_seconds),
            tools=raw.tools,
            delegates=raw.delegates,
        )
        self._validate_config(runtime_type, role, config)
        return config

    async def _require_snapshot(self, agent_id: UUID) -> AgentSnapshot:
        snapshot = await self._repository.get_snapshot(agent_id)
        if snapshot is None:
            raise AgentNotFoundError
        return snapshot

    # --- use cases -----------------------------------------------------------------------

    async def register(self, command: RegisterAgentCommand) -> AgentSnapshot:
        """Create an agent and its first draft (version 1). Duplicate keys raise a conflict."""
        if command.role not in self._supported_roles:
            raise UnsupportedRoleError(
                details=[ErrorIssue(("role",), "Role is not supported yet.", "unsupported")]
            )
        now = self._clock()
        agent = Agent(
            agent_id=self._id_factory(),
            key=command.key,
            runtime_type=command.runtime_type,
            role=command.role,
            created_at=now,
            updated_at=now,
            last_version_number=1,
        )
        config = self._build_config(command.runtime_type, command.role, command.config)
        first = AgentVersion(
            version_id=self._id_factory(),
            agent_id=agent.agent_id,
            number=1,
            status=AgentLifecycleStatus.DRAFT,
            config=config,
            created_at=now,
            updated_at=now,
        )
        await self._repository.add_agent(agent, first)
        logger.info("agent registered", extra={"agent_id": str(agent.agent_id)})
        return AgentSnapshot(agent, (first,))

    async def get_agent(self, agent_id: UUID) -> AgentSummary:
        return summarize(await self._require_snapshot(agent_id))

    async def list_agents(self, query: AgentQuery) -> Page[AgentSummary]:
        return await self._repository.list_agents(query)

    async def list_versions(self, agent_id: UUID) -> tuple[AgentVersion, ...]:
        return (await self._require_snapshot(agent_id)).versions

    async def get_version(self, agent_id: UUID, number: int) -> AgentVersion:
        for version in (await self._require_snapshot(agent_id)).versions:
            if version.number == number:
                return version
        raise AgentVersionNotFoundError

    async def create_draft(
        self, agent_id: UUID, *, expected_agent_revision: int, base_version: int | None = None
    ) -> AgentVersion:
        """Create the next draft from ``base_version`` (default: the latest version)."""
        snapshot = await self._require_snapshot(agent_id)
        ensure_agent_mutable(snapshot.agent)
        if base_version is None:
            base = snapshot.versions[-1]
        else:
            matches = [v for v in snapshot.versions if v.number == base_version]
            if not matches:
                raise AgentVersionNotFoundError
            base = matches[0]
        draft = await self._repository.create_draft(
            agent_id,
            base.config,
            version_id=self._id_factory(),
            expected_agent_revision=expected_agent_revision,
            now=self._clock(),
        )
        logger.info(
            "agent draft created", extra={"agent_id": str(agent_id), "agent_version": draft.number}
        )
        return draft

    async def update_draft(
        self, agent_id: UUID, number: int, *, expected_revision: int, config: AgentConfigInput
    ) -> AgentVersion:
        snapshot = await self._require_snapshot(agent_id)
        ensure_agent_mutable(snapshot.agent)
        new_config = self._build_config(snapshot.agent.runtime_type, snapshot.agent.role, config)
        updated = await self._repository.update_draft(
            agent_id, number, new_config, expected_revision=expected_revision, now=self._clock()
        )
        logger.info(
            "agent draft updated", extra={"agent_id": str(agent_id), "agent_version": number}
        )
        return updated

    async def publish(self, agent_id: UUID, number: int, *, expected_revision: int) -> AgentVersion:
        """Publish a draft after re-validating its full configuration."""
        snapshot = await self._require_snapshot(agent_id)
        ensure_agent_mutable(snapshot.agent)
        current = next((v for v in snapshot.versions if v.number == number), None)
        if current is None:
            raise AgentVersionNotFoundError
        if current.status is AgentLifecycleStatus.DRAFT:
            # The repository's compare-and-swap ensures the validated config is the one published.
            self._validate_config(snapshot.agent.runtime_type, snapshot.agent.role, current.config)
            try:
                self._factory.validate_for_publish(snapshot.agent.runtime_type, current.config)
                await self._factory.avalidate_for_publish(
                    snapshot.agent.runtime_type, current.config
                )
            except RunAgenticError as exc:
                raise _with_prefix(exc, "runtime_config") from None
            if current.config.tools:
                issues = await self._tool_pins.new_pin_issues(current.config.tools)
                if issues:
                    raise InvalidAgentConfigurationError(details=issues)
            if current.config.delegates:
                issues = await self._delegate_pins.new_pin_issues(
                    snapshot.agent.key, current.config.delegates
                )
                if issues:
                    raise InvalidAgentConfigurationError(details=issues)
                issues = await self._handoff_issues(snapshot.agent.runtime_type, current.config)
                if issues:
                    raise InvalidAgentConfigurationError(details=issues)
        published = await self._repository.publish_version(
            agent_id, number, expected_revision=expected_revision, now=self._clock()
        )
        logger.info(
            "agent version published", extra={"agent_id": str(agent_id), "agent_version": number}
        )
        return published

    async def _handoff_issues(self, runtime_type: str, config: AgentConfig) -> list[ErrorIssue]:
        if runtime_type != WORKFLOW_RUNTIME_TYPE:
            return []
        workflow = parse_workflow(config.runtime_config)
        handoff = workflow.handoff
        if handoff is None:
            return []
        issues = await self._delegate_pins.handoff_issues(
            len(workflow.items) - 1, handoff.delegate, config.delegates, config.output_schema
        )
        return [
            ErrorIssue(("runtime_config", *issue.loc), issue.msg, issue.type) for issue in issues
        ]

    async def archive_version(
        self, agent_id: UUID, number: int, *, expected_revision: int
    ) -> AgentVersion:
        archived = await self._repository.archive_version(
            agent_id, number, expected_revision=expected_revision, now=self._clock()
        )
        logger.info(
            "agent version archived", extra={"agent_id": str(agent_id), "agent_version": number}
        )
        return archived

    async def archive_agent(self, agent_id: UUID, *, expected_agent_revision: int) -> AgentSnapshot:
        snapshot = await self._repository.archive_agent(
            agent_id, expected_agent_revision=expected_agent_revision, now=self._clock()
        )
        logger.info("agent archived", extra={"agent_id": str(agent_id)})
        return snapshot
