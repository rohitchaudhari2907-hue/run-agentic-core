"""LLM agents through the real registry, execution use case and (memory) history, offline.

The gateway is wrapped by a spy that keeps each execution's attempt log, so the tests can assert
what the use case recorded on every exit path: schema-invalid output, deadline, cancellation and
unknown usage. Phase 2 will persist attempts; until then history holds the outcome only.
"""

import asyncio
from typing import Any
from uuid import UUID

import pytest
from support.llm import OUTPUT_SCHEMA, SENTINEL, fail, hang, ok

from run_agentic.api.container import Container, build_container, llm_policy_from_settings
from run_agentic.application.agent_registry import AgentConfigInput, RegisterAgentCommand
from run_agentic.application.llm_gateway import LlmGateway
from run_agentic.core.config import Settings
from run_agentic.domain.agent_registry import AgentRole
from run_agentic.domain.errors import (
    AgentOutputInvalidError,
    AgentTimeoutError,
    LlmProviderUnavailableError,
    LlmRefusedError,
)
from run_agentic.domain.executions import ExecutionQuery, ExecutionRecordStatus
from run_agentic.domain.llm import (
    AttemptLog,
    AttemptOutcome,
    FinishReason,
    LlmResponse,
    UsageReport,
    UsageStatus,
)
from run_agentic.infrastructure.llm.fake import FakeLlmProvider, FakeStep

O = AttemptOutcome  # noqa: E741
INPUT_SCHEMA = {
    "type": "object",
    "properties": {"question": {"type": "string"}},
    "required": ["question"],
    "additionalProperties": False,
}


class SpyGateway(LlmGateway):
    """Keeps the per-execution attempt logs the use case hands to the gateway."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.logs: list[AttemptLog] = []

    async def generate(self, config: Any, output_schema: Any, data: Any, context: Any, log: Any):
        self.logs.append(log)
        return await super().generate(config, output_schema, data, context, log)


def settings() -> Settings:
    return Settings(
        _env_file=None,
        environment="test",
        log_format="console",
        llm_providers="fake",
        llm_allowed_models="fake:*",
        llm_min_attempt_seconds=0.1,
        llm_validation_reserve_seconds=0.1,
        llm_retry_base_delay_seconds=0,
        llm_retry_max_delay_seconds=0,
        execution_timeout_seconds=5,
    )


async def build(
    script: list[FakeStep],
    *,
    output_schema: dict[str, Any] | None = None,
    version_timeout: float | None = None,
) -> tuple[Container, SpyGateway, UUID]:
    config = settings()
    provider = FakeLlmProvider(script=script)
    gateway = SpyGateway({"fake": provider}, llm_policy_from_settings(config))
    container = build_container(config, llm_gateway=gateway)
    snapshot = await container.registry.register(
        RegisterAgentCommand(
            key="llm-agent",
            runtime_type="llm",
            role=AgentRole.STANDALONE,
            config=AgentConfigInput(
                display_name="LLM agent",
                description="d",
                input_schema=INPUT_SCHEMA,
                output_schema=output_schema or OUTPUT_SCHEMA,
                runtime_config={
                    "llm_config_version": 1,
                    "model": {"provider": "fake", "name": "primary"},
                    "instructions": f"Answer. {SENTINEL}",
                    "generation": {"max_output_tokens": 100},
                },
                timeout_seconds=version_timeout,
            ),
        )
    )
    agent_id = snapshot.agent.agent_id
    await container.registry.publish(agent_id, 1, expected_revision=snapshot.versions[0].revision)
    return container, gateway, agent_id


async def execute(container: Container, agent_id: UUID) -> Any:
    return await container.executor.execute(
        agent_id, None, {"question": "hi"}, correlation_id="test-corr-0001"
    )


async def only_record(container: Container) -> Any:
    page = await container.persistence.history.list(ExecutionQuery())
    (record,) = page.items
    return record


async def test_success_reports_the_model_run_and_records_usage() -> None:
    container, gateway, agent_id = await build([ok()])
    report = await execute(container, agent_id)
    run = report.model_run
    assert dict(report.output) == {"answer": "42"}
    assert (run.model.provider, run.model.model) == ("fake", "primary")
    assert run.attempt_count == 1
    assert run.usage == UsageReport(100, 10)
    assert run.usage_status is UsageStatus.REPORTED
    assert run.estimated_cost_micros is None  # no price table configured
    record = await only_record(container)
    assert record.status is ExecutionRecordStatus.COMPLETED
    assert (record.usage.input_tokens, record.usage.output_tokens) == (100, 10)
    assert gateway.logs[0].records()[0].outcome is O.SUCCEEDED


async def test_success_with_unreported_usage_is_recorded_as_unknown_not_zero() -> None:
    container, _, agent_id = await build([ok(usage=UsageReport())])
    report = await execute(container, agent_id)
    assert report.model_run.usage_status is UsageStatus.UNKNOWN
    assert not report.model_run.usage.known
    record = await only_record(container)
    assert record.status is ExecutionRecordStatus.COMPLETED
    assert record.usage is None  # unknown, never 0/0


async def test_measured_zero_usage_is_recorded_as_zero() -> None:
    container, _, agent_id = await build([ok(usage=UsageReport(0, 0))])
    await execute(container, agent_id)
    record = await only_record(container)
    assert record.usage is not None
    assert (record.usage.input_tokens, record.usage.output_tokens) == (0, 0)


async def test_valid_json_that_fails_the_output_schema_is_never_a_success() -> None:
    container, gateway, agent_id = await build([ok('{"unexpected": 1}')])
    with pytest.raises(AgentOutputInvalidError):
        await execute(container, agent_id)
    (attempt,) = gateway.logs[0].records()
    # The provider answered, but RUN rejected the answer: the attempt is not a success.
    assert attempt.outcome is O.INVALID_OUTPUT
    assert attempt.error_code == "AGENT_OUTPUT_INVALID"
    assert attempt.usage == UsageReport(100, 10)  # the tokens were spent and stay known
    record = await only_record(container)
    assert record.status is ExecutionRecordStatus.FAILED
    assert record.error_code == "AGENT_OUTPUT_INVALID"
    assert (record.usage.input_tokens, record.usage.output_tokens) == (100, 10)  # kept


@pytest.mark.parametrize(
    ("step", "error", "outcome"),
    [
        (
            FakeStep(response=LlmResponse(FinishReason.REFUSED, None, UsageReport(5, 1))),
            LlmRefusedError,
            O.REFUSED,
        ),
        (fail(O.UNAVAILABLE), LlmProviderUnavailableError, O.UNAVAILABLE),
    ],
)
async def test_provider_failures_are_failed_executions_with_stable_codes(
    step: FakeStep, error: type[Exception], outcome: AttemptOutcome
) -> None:
    container, gateway, agent_id = await build([step, step])
    with pytest.raises(error):
        await execute(container, agent_id)
    record = await only_record(container)
    assert record.status is ExecutionRecordStatus.FAILED
    assert record.error_code == error.code  # type: ignore[attr-defined]
    assert gateway.logs[0].records()[0].outcome is outcome


async def test_deadline_expiry_closes_the_attempt_as_timed_out_with_unknown_usage() -> None:
    container, gateway, agent_id = await build([hang(), ok()], version_timeout=1.0)
    with pytest.raises(AgentTimeoutError):
        await execute(container, agent_id)
    (attempt,) = gateway.logs[0].records()
    assert attempt.outcome is O.TIMED_OUT
    assert attempt.dispatched
    assert not attempt.usage.known
    record = await only_record(container)
    assert record.status is ExecutionRecordStatus.TIMED_OUT
    assert record.error_code == "AGENT_TIMEOUT"
    assert record.usage is None


async def test_cancellation_propagates_and_closes_the_attempt_as_cancelled() -> None:
    container, gateway, agent_id = await build([hang(), ok()])
    task = asyncio.create_task(execute(container, agent_id))
    for _ in range(100):  # wait until the attempt is in flight
        await asyncio.sleep(0.01)
        if gateway.logs and gateway.logs[0].count:
            break
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    (attempt,) = gateway.logs[0].records()
    assert attempt.outcome is O.CANCELLED
    assert not attempt.usage.known
    record = await only_record(container)
    assert record.status is ExecutionRecordStatus.CANCELLED
    assert record.error_code == "EXECUTION_CANCELLED"


async def test_history_never_contains_instructions_or_input() -> None:
    container, _, agent_id = await build([ok()])
    await execute(container, agent_id)
    assert SENTINEL not in repr(await only_record(container))
