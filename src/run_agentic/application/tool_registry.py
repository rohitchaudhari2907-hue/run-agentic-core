"""Tool Registry use cases: registration, drafts, publication, archival and queries.

Same concurrency policy as the prompt registry. Draft save checks shape and schema validity;
**publication** additionally checks that the binding names something that exists in this process
(for ``python``: a function registered through ``create_app(python_tools=...)``).

Logging rule: records carry identifiers only; configurations are never logged.
"""

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID, uuid4

from run_agentic.application.ports import (
    McpToolExecutor,
    SchemaValidator,
    ToolContractUnavailable,
    ToolRepository,
)
from run_agentic.application.python_tools import PythonToolRegistry
from run_agentic.domain.errors import (
    ErrorIssue,
    InvalidAgentConfigurationError,
    InvalidToolConfigurationError,
    ToolNotFoundError,
    ToolUnavailableError,
    ToolVersionNotFoundError,
)
from run_agentic.domain.lifecycle import AgentLifecycleStatus, Page, utc_now
from run_agentic.domain.tools import (
    Tool,
    ToolConfig,
    ToolKind,
    ToolQuery,
    ToolSnapshot,
    ToolSummary,
    ToolVersion,
    binding_issues,
    summarize_tool,
)

logger = logging.getLogger(__name__)

type Clock = Callable[[], datetime]
type IdFactory = Callable[[], UUID]


@dataclass(frozen=True, slots=True)
class ToolCatalog:
    """What this deployment offers. Names only: never URLs, hosts or secrets."""

    enabled_kinds: tuple[ToolKind, ...]
    implemented_kinds: tuple[ToolKind, ...]
    python_handlers: tuple[str, ...]
    connections: tuple[str, ...] = ()


class ToolRegistryService:
    def __init__(
        self,
        repository: ToolRepository,
        schema_validator: SchemaValidator,
        python_tools: PythonToolRegistry,
        *,
        clock: Clock = utc_now,
        id_factory: IdFactory = uuid4,
        connections: Mapping[str, ToolKind] | None = None,
        mcp: McpToolExecutor | None = None,
        discovery_timeout_seconds: float = 10.0,
    ) -> None:
        self._connections = dict(connections or {})
        self._mcp = mcp
        self._discovery_timeout = discovery_timeout_seconds
        self._repository = repository
        self._schema_validator = schema_validator
        self._python_tools = python_tools
        self._clock = clock
        self._id_factory = id_factory

    def _validate(self, kind: ToolKind, config: ToolConfig, *, publishing: bool) -> None:
        """Every problem found in one pass; schemas go through the restricted validator."""
        issues = binding_issues(kind, config.binding, config.input_schema)
        for field_name in ("input_schema", "output_schema"):
            try:
                self._schema_validator.compile_schema(getattr(config, field_name))
            except InvalidAgentConfigurationError as exc:
                issues.extend(ErrorIssue((field_name, *i.loc), i.msg, i.type) for i in exc.details)
        if publishing and not issues and kind is not ToolKind.PYTHON:
            configured = self._connections.get(str(config.binding["connection"]))
            if configured is not kind:
                issues.append(
                    ErrorIssue(
                        ("binding", "connection"),
                        f"No {kind.value.upper()} connection has this name.",
                        "not_configured",
                    )
                )
        if publishing and not issues and kind is ToolKind.PYTHON:
            handler = str(config.binding["handler"])
            if self._python_tools.get(handler) is None:
                issues.append(
                    ErrorIssue(
                        ("binding", "handler"),
                        "No Python tool is registered with this key.",
                        "not_registered",
                    )
                )
        if issues:
            raise InvalidToolConfigurationError(details=issues)

    async def _require_snapshot(self, tool_id: UUID) -> ToolSnapshot:
        snapshot = await self._repository.get_snapshot(tool_id)
        if snapshot is None:
            raise ToolNotFoundError
        return snapshot

    async def register(self, key: str, kind: ToolKind, config: ToolConfig) -> ToolSnapshot:
        """Create a tool and its first draft (version 1). A duplicate key is a conflict."""
        now = self._clock()
        tool = Tool(
            tool_id=self._id_factory(),
            key=key,
            kind=kind,
            created_at=now,
            updated_at=now,
            last_version_number=1,
        )
        self._validate(kind, config, publishing=False)
        first = ToolVersion(
            version_id=self._id_factory(),
            tool_id=tool.tool_id,
            number=1,
            status=AgentLifecycleStatus.DRAFT,
            config=config,
            created_at=now,
            updated_at=now,
        )
        await self._repository.add_tool(tool, first)
        logger.info("tool registered", extra={"tool_id": str(tool.tool_id)})
        return ToolSnapshot(tool, (first,))

    async def get_tool(self, tool_id: UUID) -> ToolSummary:
        return summarize_tool(await self._require_snapshot(tool_id))

    async def list_tools(self, query: ToolQuery) -> Page[ToolSummary]:
        return await self._repository.list_tools(query)

    async def list_versions(self, tool_id: UUID) -> tuple[ToolVersion, ...]:
        return (await self._require_snapshot(tool_id)).versions

    async def get_version(self, tool_id: UUID, number: int) -> ToolVersion:
        for version in (await self._require_snapshot(tool_id)).versions:
            if version.number == number:
                return version
        raise ToolVersionNotFoundError

    async def create_draft(
        self, tool_id: UUID, *, expected_tool_revision: int, base_version: int | None = None
    ) -> ToolVersion:
        """Create the next draft from ``base_version`` (default: the latest version)."""
        snapshot = await self._require_snapshot(tool_id)
        if base_version is None:
            base = snapshot.versions[-1]
        else:
            matches = [v for v in snapshot.versions if v.number == base_version]
            if not matches:
                raise ToolVersionNotFoundError
            base = matches[0]
        draft = await self._repository.create_draft(
            tool_id,
            base.config,
            version_id=self._id_factory(),
            expected_tool_revision=expected_tool_revision,
            now=self._clock(),
        )
        logger.info(
            "tool draft created", extra={"tool_id": str(tool_id), "tool_version": draft.number}
        )
        return draft

    async def update_draft(
        self, tool_id: UUID, number: int, *, expected_revision: int, config: ToolConfig
    ) -> ToolVersion:
        kind = (await self._require_snapshot(tool_id)).tool.kind
        self._validate(kind, config, publishing=False)
        updated = await self._repository.update_draft(
            tool_id, number, config, expected_revision=expected_revision, now=self._clock()
        )
        logger.info("tool draft updated", extra={"tool_id": str(tool_id), "tool_version": number})
        return updated

    async def _discover(self, config: ToolConfig) -> str:
        """Read what the server advertises, once. No tool is called."""
        if self._mcp is None:
            raise ToolUnavailableError
        try:
            return await self._mcp.contract_hash(
                config.binding, timeout_seconds=self._discovery_timeout
            )
        except ToolContractUnavailable as exc:
            if not exc.missing:
                raise ToolUnavailableError from None
            issue = ErrorIssue(("binding", "tool"), "The server has no such tool.", "not_found")
            raise InvalidToolConfigurationError(details=[issue]) from None

    async def publish(self, tool_id: UUID, number: int, *, expected_revision: int) -> ToolVersion:
        snapshot = await self._require_snapshot(tool_id)
        current = next((v for v in snapshot.versions if v.number == number), None)
        # Only a current draft is validated; the repository reports lifecycle and revision errors.
        contract_hash: str | None = None
        if (
            current is not None
            and current.status is AgentLifecycleStatus.DRAFT
            and current.revision == expected_revision
        ):
            self._validate(snapshot.tool.kind, current.config, publishing=True)
            if snapshot.tool.kind is ToolKind.MCP:
                contract_hash = await self._discover(current.config)
        published = await self._repository.publish_version(
            tool_id,
            number,
            expected_revision=expected_revision,
            now=self._clock(),
            contract_hash=contract_hash,
        )
        logger.info(
            "tool version published", extra={"tool_id": str(tool_id), "tool_version": number}
        )
        return published

    async def archive_version(
        self, tool_id: UUID, number: int, *, expected_revision: int
    ) -> ToolVersion:
        archived = await self._repository.archive_version(
            tool_id, number, expected_revision=expected_revision, now=self._clock()
        )
        logger.info(
            "tool version archived", extra={"tool_id": str(tool_id), "tool_version": number}
        )
        return archived

    async def archive_tool(self, tool_id: UUID, *, expected_tool_revision: int) -> ToolSnapshot:
        snapshot = await self._repository.archive_tool(
            tool_id, expected_tool_revision=expected_tool_revision, now=self._clock()
        )
        logger.info("tool archived", extra={"tool_id": str(tool_id)})
        return snapshot
