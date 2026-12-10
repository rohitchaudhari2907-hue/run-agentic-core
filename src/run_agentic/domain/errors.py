"""Structured domain exceptions. Messages and details must be safe to return to API clients.

No error message or detail may contain submitted values, schema contents, prompts or outputs.
"""

from collections.abc import Sequence
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ErrorIssue:
    """One problem location. ``loc`` and ``msg`` are fixed vocabulary, never submitted values."""

    loc: tuple[str | int, ...]
    msg: str
    type: str


class RunAgenticError(Exception):
    """Base class for framework errors; carries a stable machine-readable ``code``."""

    code: str = "INTERNAL_ERROR"
    default_message: str = "An internal error occurred."

    def __init__(self, message: str | None = None, *, details: Sequence[ErrorIssue] = ()) -> None:
        self.message = message or self.default_message
        self.details: tuple[ErrorIssue, ...] = tuple(details)
        super().__init__(self.message)


# --- execution (M1) ---------------------------------------------------------------------


class AgentTimeoutError(RunAgenticError):
    """The agent did not finish before the execution deadline."""

    code = "AGENT_TIMEOUT"
    default_message = "Agent execution exceeded the allowed time."


class AgentExecutionError(RunAgenticError):
    """The agent runtime failed unexpectedly."""

    code = "AGENT_EXECUTION_FAILED"
    default_message = "Agent execution failed."


# --- configuration and validation (M2) --------------------------------------------------


class InvalidAgentConfigurationError(RunAgenticError):
    code = "INVALID_AGENT_CONFIGURATION"
    default_message = "The agent configuration is invalid."


class UnsupportedRuntimeError(RunAgenticError):
    code = "UNSUPPORTED_RUNTIME"
    default_message = "The runtime type is not supported."


class UnsupportedRoleError(RunAgenticError):
    code = "UNSUPPORTED_ROLE"
    default_message = "The agent role is not supported."


class HandlerNotRegisteredError(RunAgenticError):
    code = "HANDLER_NOT_REGISTERED"
    default_message = "The Python handler is not registered."


class InvalidQueryError(RunAgenticError):
    code = "INVALID_QUERY"
    default_message = "The query parameters are invalid."


class AgentInputInvalidError(RunAgenticError):
    code = "AGENT_INPUT_INVALID"
    default_message = "The agent input does not satisfy the input schema."


class AgentOutputInvalidError(RunAgenticError):
    code = "AGENT_OUTPUT_INVALID"
    default_message = "The agent produced output that does not satisfy the output schema."


class PayloadTooLargeError(RunAgenticError):
    code = "PAYLOAD_TOO_LARGE"
    default_message = "The payload exceeds the allowed limits."


# --- registry and lifecycle (M2) --------------------------------------------------------


class AgentNotFoundError(RunAgenticError):
    code = "AGENT_NOT_FOUND"
    default_message = "The agent was not found."


class AgentVersionNotFoundError(RunAgenticError):
    code = "AGENT_VERSION_NOT_FOUND"
    default_message = "The agent version was not found."


class AgentKeyConflictError(RunAgenticError):
    code = "AGENT_KEY_CONFLICT"
    default_message = "An agent with this key already exists."


class AgentIdConflictError(RunAgenticError):
    code = "AGENT_ID_CONFLICT"
    default_message = "An agent with this identifier already exists."


class VersionConflictError(RunAgenticError):
    code = "VERSION_CONFLICT"
    default_message = "The resource was modified concurrently; reload it and retry."


class DraftAlreadyExistsError(RunAgenticError):
    code = "DRAFT_ALREADY_EXISTS"
    default_message = "The agent already has a draft version."


class VersionImmutableError(RunAgenticError):
    code = "VERSION_IMMUTABLE"
    default_message = "Only draft versions can be modified."


class InvalidStateTransitionError(RunAgenticError):
    code = "INVALID_STATE_TRANSITION"
    default_message = "The lifecycle transition is not allowed."


class AgentArchivedError(RunAgenticError):
    code = "AGENT_ARCHIVED"
    default_message = "The agent is archived and cannot be modified."


class AgentNotExecutableError(RunAgenticError):
    code = "AGENT_NOT_EXECUTABLE"
    default_message = "The agent has no executable published version."


class VersionNotExecutableError(RunAgenticError):
    code = "VERSION_NOT_EXECUTABLE"
    default_message = "Only published versions can be executed."


# --- startup / programming errors -------------------------------------------------------


class RegistryFrozenError(RunAgenticError):
    code = "REGISTRY_FROZEN"
    default_message = "The registry is frozen and cannot be modified."


class DuplicateRegistrationError(RunAgenticError):
    code = "DUPLICATE_REGISTRATION"
    default_message = "A registration with this key already exists."
