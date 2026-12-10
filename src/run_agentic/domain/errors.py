"""Structured domain exceptions. Messages must be safe to return to API clients."""


class RunAgenticError(Exception):
    """Base class for framework errors; carries a stable machine-readable ``code``."""

    code: str = "INTERNAL_ERROR"
    default_message: str = "An internal error occurred."

    def __init__(self, message: str | None = None) -> None:
        self.message = message or self.default_message
        super().__init__(self.message)


class AgentTimeoutError(RunAgenticError):
    """The agent did not finish before the execution deadline."""

    code = "AGENT_TIMEOUT"
    default_message = "Agent execution exceeded the allowed time."


class AgentExecutionError(RunAgenticError):
    """The agent runtime failed unexpectedly."""

    code = "AGENT_EXECUTION_FAILED"
    default_message = "Agent execution failed."
