"""Use case: execute an agent through a runtime under the context deadline."""

import asyncio
import logging
import time
from dataclasses import dataclass

from run_agentic.application.ports import AgentRuntime
from run_agentic.domain.agents import AgentDefinition, AgentInput, AgentResult, ExecutionContext
from run_agentic.domain.errors import AgentExecutionError, AgentTimeoutError, RunAgenticError

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class AgentExecutionReport:
    """Result of one execution plus the metadata the application layer measured."""

    definition: AgentDefinition
    context: ExecutionContext
    result: AgentResult
    duration_ms: float


class ExecuteAgentUseCase:
    """Runs an agent, enforcing the deadline and normalising failures to domain errors."""

    def __init__(self, runtime: AgentRuntime) -> None:
        self._runtime = runtime

    async def execute(
        self,
        definition: AgentDefinition,
        agent_input: AgentInput,
        context: ExecutionContext,
    ) -> AgentExecutionReport:
        log_fields = {
            "execution_id": context.execution_id,
            "correlation_id": context.correlation_id,
            "agent_id": definition.id,
            "agent_version": definition.version,
        }
        logger.info("agent execution started", extra=log_fields)
        started = time.perf_counter()
        timeout = asyncio.timeout(context.remaining_seconds())
        try:
            async with timeout:
                result = await self._runtime.execute(definition, agent_input, context)
        except TimeoutError as exc:
            if timeout.expired():
                logger.warning("agent execution timed out", extra=log_fields)
                raise AgentTimeoutError from None
            raise self._wrap(exc, log_fields) from exc
        except RunAgenticError:
            raise
        except Exception as exc:
            raise self._wrap(exc, log_fields) from exc

        duration_ms = (time.perf_counter() - started) * 1000
        logger.info(
            "agent execution completed",
            extra={**log_fields, "duration_ms": round(duration_ms, 3)},
        )
        return AgentExecutionReport(definition, context, result, duration_ms)

    @staticmethod
    def _wrap(exc: Exception, log_fields: dict[str, str]) -> AgentExecutionError:
        # Log only the exception type: runtime messages may contain prompts or outputs.
        logger.error(
            "agent execution failed",
            extra={**log_fields, "error_type": type(exc).__name__},
            exc_info=logger.isEnabledFor(logging.DEBUG),
        )
        return AgentExecutionError()
