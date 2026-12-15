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


class OrchestrationUnavailableError(RunAgenticError):
    """This storage backend cannot run supervisors yet: it keeps no delegations (spec 006)."""

    code = "ORCHESTRATION_UNAVAILABLE"
    default_message = "Supervisor execution is not available yet."


# --- delegation (M6) --------------------------------------------------------------------


class AgentDisabledError(RunAgenticError):
    code = "AGENT_DISABLED"
    default_message = "The agent is disabled by the operator."


class DelegateNotPermittedError(RunAgenticError):
    code = "DELEGATE_NOT_PERMITTED"
    default_message = "The supervisor may not delegate to this agent."


class DelegateNotExecutableError(RunAgenticError):
    code = "DELEGATE_NOT_EXECUTABLE"
    default_message = "The pinned delegate version cannot be executed."


class DelegateDisabledError(RunAgenticError):
    code = "DELEGATE_DISABLED"
    default_message = "The delegate is disabled by the operator."


class DelegateInputInvalidError(RunAgenticError):
    code = "DELEGATE_INPUT_INVALID"
    default_message = "The delegate input does not satisfy its input schema."


class IdempotencyKeyReusedError(RunAgenticError):
    code = "IDEMPOTENCY_KEY_REUSED"
    default_message = "The idempotency key was already used with a different request."


class ResumeError(RunAgenticError):
    """A resume that is refused; ``execution_id`` is the run's current owner when known."""

    def __init__(
        self,
        message: str | None = None,
        *,
        details: Sequence[ErrorIssue] = (),
        execution_id: str | None = None,
    ) -> None:
        super().__init__(message, details=details)
        self.execution_id = execution_id


class ResumeNotReadyError(ResumeError):
    code = "RESUME_NOT_READY"
    default_message = "The run is still running. Resume it after it has been reconciled."


class ResumeInProgressError(ResumeError):
    code = "RESUME_IN_PROGRESS"
    default_message = "Another resume of this run is already running."


class ResumeBlockedError(ResumeError):
    code = "RESUME_BLOCKED"
    default_message = "The run cannot be resumed safely."


class RunAlreadyCompletedError(ResumeError):
    code = "RUN_ALREADY_COMPLETED"
    default_message = "The run already completed."


class RunNotResumableError(ResumeError):
    code = "RUN_NOT_RESUMABLE"
    default_message = "This execution cannot be resumed."


class DelegationLimitExceededError(RunAgenticError):
    code = "DELEGATION_LIMIT_EXCEEDED"
    default_message = "The delegation limit of this run was exceeded."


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


# --- persistence and execution history (M3) --------------------------------------------
#
# Three outcomes of a failed write are kept strictly apart (specification 003, section 2):
#   * VersionConflictError       - the caller's revision is stale; nothing was applied.
#   * TransactionAbortedError    - the database aborted the transaction (deadlock, serialization
#                                  failure); it was rolled back, nothing was applied; retry is safe.
#   * CommitOutcomeUnknownError  - the connection was lost while committing; the change may or may
#                                  not have been applied. Reload before retrying.


class PersistenceError(RunAgenticError):
    """An unexpected persistence failure. Details are never exposed to clients."""

    code = "PERSISTENCE_ERROR"
    default_message = "A persistence error occurred."


class PersistenceUnavailableError(PersistenceError):
    """The data store (or its capacity) is temporarily unavailable; nothing was applied."""

    code = "PERSISTENCE_UNAVAILABLE"
    default_message = "The data store is temporarily unavailable."


class TransactionAbortedError(PersistenceError):
    code = "TRANSACTION_ABORTED"
    default_message = "The operation was aborted and rolled back; nothing was applied. Retry it."


class CommitOutcomeUnknownError(PersistenceError):
    code = "COMMIT_OUTCOME_UNKNOWN"
    default_message = (
        "The outcome of the operation is unknown; it may or may not have been applied. "
        "Reload the resource before retrying."
    )


class ExecutionHistoryCapacityError(PersistenceUnavailableError):
    """Every slot of the bounded in-memory history is held by a running execution."""

    code = "EXECUTION_HISTORY_FULL"
    default_message = "The execution history is full of running executions; try again later."


class ExecutionNotFoundError(RunAgenticError):
    code = "EXECUTION_NOT_FOUND"
    default_message = "The execution was not found."


class ExecutionIdConflictError(PersistenceError):
    code = "EXECUTION_ID_CONFLICT"
    default_message = "An execution record with this identifier already exists."


class ServiceNotReadyError(RunAgenticError):
    code = "NOT_READY"
    default_message = "The service is not ready."


# --- LLM gateway (M4) -------------------------------------------------------------------
#
# Messages are fixed text. Provider error bodies, refusal text and model output are never
# copied into an error: they may contain prompts or confidential data.


class LlmError(RunAgenticError):
    """Base class of model-call failures. ``code`` doubles as the attempt error code."""

    code = "LLM_ERROR"
    default_message = "The model call failed."


class LlmRefusedError(LlmError):
    code = "LLM_REFUSED"
    default_message = "The model refused to produce a result for this input."


class LlmContentFilteredError(LlmError):
    code = "LLM_CONTENT_FILTERED"
    default_message = "The model provider's content filter blocked the result."


class LlmOutputIncompleteError(LlmError):
    code = "LLM_OUTPUT_INCOMPLETE"
    default_message = "The model output was incomplete (for example the output limit was reached)."


class LlmProviderAuthError(LlmError):
    code = "LLM_PROVIDER_AUTH_FAILED"
    default_message = "The model provider rejected the server's credentials."


class LlmProviderNotConfiguredError(LlmError):
    code = "LLM_PROVIDER_NOT_CONFIGURED"
    default_message = "The model provider is not configured on this server."


class LlmRouteNotAllowedError(LlmError):
    code = "LLM_ROUTE_NOT_ALLOWED"
    default_message = "The configured model is not enabled or not allowed on this server."


class LlmRateLimitedError(LlmError):
    code = "LLM_RATE_LIMITED"
    default_message = "The model provider is rate limiting requests; try again later."

    def __init__(
        self,
        message: str | None = None,
        *,
        details: Sequence[ErrorIssue] = (),
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(message, details=details)
        self.retry_after_seconds = retry_after_seconds


class LlmQuotaExhaustedError(LlmError):
    code = "LLM_QUOTA_EXHAUSTED"
    default_message = "The model provider quota is exhausted."


class LlmProviderUnavailableError(LlmError):
    code = "LLM_PROVIDER_UNAVAILABLE"
    default_message = "The model provider is temporarily unavailable."


class LlmRequestRejectedError(LlmError):
    code = "LLM_REQUEST_REJECTED"
    default_message = "The model provider rejected the request."


class LlmInputTooLargeError(LlmError):
    code = "LLM_INPUT_TOO_LARGE"
    default_message = "The input is too large for the configured model."


class LlmOutcomeUnknownError(LlmError):
    code = "LLM_OUTCOME_UNKNOWN"
    default_message = (
        "The connection to the model provider was lost after the request was sent; "
        "the outcome is unknown."
    )


class LlmBudgetExceededError(LlmError):
    code = "LLM_BUDGET_EXCEEDED"
    default_message = "The execution would exceed its cost budget; nothing was sent."


# --- prompt registry (M5) ---------------------------------------------------------------
#
# Details name declared variables and fixed vocabulary only: never template text, submitted
# values or rendered output.


class PromptNotFoundError(RunAgenticError):
    code = "PROMPT_NOT_FOUND"
    default_message = "The prompt was not found."


class PromptVersionNotFoundError(RunAgenticError):
    code = "PROMPT_VERSION_NOT_FOUND"
    default_message = "The prompt version was not found."


class PromptKeyConflictError(RunAgenticError):
    code = "PROMPT_KEY_CONFLICT"
    default_message = "A prompt with this key already exists."


class PromptIdConflictError(RunAgenticError):
    code = "PROMPT_ID_CONFLICT"
    default_message = "A prompt with this identifier already exists."


class PromptArchivedError(RunAgenticError):
    code = "PROMPT_ARCHIVED"
    default_message = "The prompt is archived and cannot be modified."


class InvalidPromptConfigurationError(RunAgenticError):
    code = "INVALID_PROMPT_CONFIGURATION"
    default_message = "The prompt configuration is invalid."


class PromptVariableInvalidError(RunAgenticError):
    code = "PROMPT_VARIABLE_INVALID"
    default_message = "The supplied variables do not satisfy the prompt's declared variables."


class PromptRenderTooLargeError(RunAgenticError):
    code = "PROMPT_RENDER_TOO_LARGE"
    default_message = "The rendered prompt exceeds the allowed size."


class PromptPinUnresolvableError(RunAgenticError):
    """A published agent version pins a prompt version that cannot be used (integrity failure)."""

    code = "PROMPT_PIN_UNRESOLVABLE"
    default_message = "The prompt pinned by this agent version could not be resolved."


class PromptRegistryUnavailableError(PersistenceUnavailableError):
    """The application was built without prompt storage (a host's own persistence bundle)."""

    code = "PROMPT_REGISTRY_UNAVAILABLE"
    default_message = "The prompt registry is not available with the selected storage backend yet."


# --- tool registry and invocation (M5) --------------------------------------------------


class ToolNotFoundError(RunAgenticError):
    code = "TOOL_NOT_FOUND"
    default_message = "The tool does not exist."


class ToolVersionNotFoundError(RunAgenticError):
    code = "TOOL_VERSION_NOT_FOUND"
    default_message = "The tool has no such version."


class ToolKeyConflictError(RunAgenticError):
    code = "TOOL_KEY_CONFLICT"
    default_message = "A tool with this key already exists."


class ToolIdConflictError(RunAgenticError):
    code = "TOOL_ID_CONFLICT"
    default_message = "A tool with this identifier already exists."


class ToolArchivedError(RunAgenticError):
    code = "TOOL_ARCHIVED"
    default_message = "The tool is archived and cannot be modified."


class InvalidToolConfigurationError(RunAgenticError):
    code = "INVALID_TOOL_CONFIGURATION"
    default_message = "The tool configuration is invalid."


class ToolRegistryUnavailableError(PersistenceUnavailableError):
    """The application was built without tool storage (a host's own persistence bundle)."""

    code = "TOOL_REGISTRY_UNAVAILABLE"
    default_message = "The tool registry is not available with the selected storage backend yet."


class ToolNotPermittedError(RunAgenticError):
    code = "TOOL_NOT_PERMITTED"
    default_message = "This agent version is not permitted to call that tool."


class ToolKindDisabledError(RunAgenticError):
    code = "TOOL_KIND_DISABLED"
    default_message = "Tools of this kind are disabled by the operator."


class ToolApprovalRequiredError(RunAgenticError):
    code = "TOOL_APPROVAL_REQUIRED"
    default_message = "This tool requires approval, which is not available."


class ToolInputInvalidError(RunAgenticError):
    code = "TOOL_INPUT_INVALID"
    default_message = "The tool arguments do not match the tool's input schema."


class ToolOutputInvalidError(RunAgenticError):
    code = "TOOL_OUTPUT_INVALID"
    default_message = "The tool returned a result that does not match its output schema."


class ToolLimitExceededError(RunAgenticError):
    code = "TOOL_LIMIT_EXCEEDED"
    default_message = "A tool invocation limit was exceeded."


class ToolTimeoutError(RunAgenticError):
    code = "TOOL_TIMEOUT"
    default_message = "There is not enough time left to call the tool."


class ToolUnavailableError(RunAgenticError):
    code = "TOOL_UNAVAILABLE"
    default_message = "The tool is not available in this deployment."


class ToolOutcomeUnknownError(RunAgenticError):
    """The call reached the tool and has no definitive result. It is never retried."""

    code = "TOOL_OUTCOME_UNKNOWN"
    default_message = "The tool call may or may not have completed."


class ToolConnectionUnavailableError(RunAgenticError):
    code = "TOOL_CONNECTION_UNAVAILABLE"
    default_message = "The tool's connection is not available on this server."


class ToolSchemaChangedError(RunAgenticError):
    code = "TOOL_SCHEMA_CHANGED"
    default_message = "The tool's advertised contract changed since it was published."


class ToolRejectedError(RunAgenticError):
    code = "TOOL_REJECTED"
    default_message = "The tool's service refused the call."


class ToolInvocationConflictError(PersistenceError):
    """An invocation record was written twice (a programming or integrity error)."""

    code = "TOOL_INVOCATION_CONFLICT"
    default_message = "The tool invocation record cannot be changed."


# --- startup / programming errors -------------------------------------------------------


class RegistryFrozenError(RunAgenticError):
    code = "REGISTRY_FROZEN"
    default_message = "The registry is frozen and cannot be modified."


class DuplicateRegistrationError(RunAgenticError):
    code = "DUPLICATE_REGISTRATION"
    default_message = "A registration with this key already exists."


class StartupFailedError(RunAgenticError):
    """The service refused to start. ``reason`` is a fixed vocabulary code (never a driver
    message, host, user or credential): ``DATABASE_UNAVAILABLE``, ``DATABASE_AUTH_FAILED``,
    ``DATABASE_SCHEMA_MISSING``, ``DATABASE_SCHEMA_INCOMPATIBLE`` or
    ``DATABASE_ROLE_TOO_PRIVILEGED``. There is no fallback to memory and no automatic migration."""

    code = "STARTUP_FAILED"
    default_message = "The service could not start."

    def __init__(self, reason: str) -> None:
        super().__init__(f"The service could not start: {reason}.")
        self.reason = reason
