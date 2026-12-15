"""Runtime provider for trusted, explicitly registered Python handlers (``python``)."""

from run_agentic.application.ports import AgentRuntime, RuntimeDescriptor
from run_agentic.application.python_handlers import (
    HANDLER_KEY_PATTERN,
    HandlerRequest,
    HandlerResult,
    PythonAgentHandler,
    PythonHandlerRegistry,
)
from run_agentic.domain.agent_registry import Agent, AgentVersion
from run_agentic.domain.agents import AgentDefinition, AgentInput, AgentResult, ExecutionContext
from run_agentic.domain.errors import (
    AgentOutputInvalidError,
    ErrorIssue,
    HandlerNotRegisteredError,
    InvalidAgentConfigurationError,
)
from run_agentic.domain.json_types import JsonObject, JsonValueError


class PythonHandlerRuntime:
    """Runs one handler for one agent version. Holds no per-execution state."""

    def __init__(self, handler: PythonAgentHandler, agent: Agent, version: AgentVersion) -> None:
        self._handler = handler
        self._agent_id = agent.agent_id
        self._agent_key = agent.key
        self._version = version.number

    async def execute(
        self, definition: AgentDefinition, agent_input: AgentInput, context: ExecutionContext
    ) -> AgentResult:
        if agent_input.data is None:
            msg = "Python handlers require structured input."
            raise TypeError(msg)
        request = HandlerRequest(
            input=agent_input.data,
            context=context,
            agent_id=self._agent_id,
            agent_key=self._agent_key,
            version=self._version,
            tools=context.tools,
            agents=context.agents,
        )
        try:
            result = await self._handler(request)  # CancelledError propagates
        finally:  # tools and delegates are the handler's: they end with it
            if context.tools is not None:
                context.tools.close()
            if context.agents is not None:
                await context.agents.close()
        if not isinstance(result, HandlerResult):
            raise AgentOutputInvalidError
        try:
            return AgentResult(data=result.output)
        except JsonValueError:
            raise AgentOutputInvalidError from None


class PythonHandlerRuntimeProvider:
    runtime_type = "python"
    supports_tools = True

    def __init__(self, registry: PythonHandlerRegistry) -> None:
        self._registry = registry

    def describe(self) -> RuntimeDescriptor:
        return RuntimeDescriptor(
            runtime_type=self.runtime_type,
            description="Trusted Python handler registered by the host application at startup.",
            runtime_config_schema={
                "type": "object",
                "properties": {"handler": {"type": "string", "minLength": 2, "maxLength": 64}},
                "required": ["handler"],
                "additionalProperties": False,
            },
            details={"handlers": list(self._registry.keys())},
        )

    def validate_config(self, runtime_config: JsonObject) -> None:
        extra = set(runtime_config) - {"handler"}
        handler = runtime_config.get("handler")
        if extra or not isinstance(handler, str) or not HANDLER_KEY_PATTERN.fullmatch(handler):
            raise InvalidAgentConfigurationError(
                "runtime_config must be exactly {'handler': <registered handler key>}.",
                details=[ErrorIssue(("handler",), "A valid handler key is required.", "invalid")],
            )
        if handler not in self._registry:
            raise HandlerNotRegisteredError(
                details=[ErrorIssue(("handler",), "Handler is not registered.", "not_registered")]
            )

    def create_runtime(self, agent: Agent, version: AgentVersion) -> AgentRuntime:
        handler = self._registry.get(str(version.config.runtime_config["handler"]))
        return PythonHandlerRuntime(handler, agent, version)
