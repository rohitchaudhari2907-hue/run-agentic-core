"""LLM attempt history end to end on real PostgreSQL (``run_agentic_test``), offline providers.

The real registry, execution use case, gateway, PostgreSQL repositories and (for reads) the HTTP
history API are used; only the model provider is a scripted fake whose call counts are asserted.
Nothing here uses a live provider, credentials or the development database.
"""

import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from support.database_settings import IntegrationTestDatabaseSettings
from support.executions import T0, A, attempt, llm_outcome, make_record
from support.llm import OUTPUT_SCHEMA, SENTINEL, fail, finish, hang, ok
from support.pg_history import ensure_parents

from run_agentic.api.container import (
    Container,
    build_container,
    build_postgres_persistence,
    llm_policy_from_settings,
)
from run_agentic.application.agent_registry import AgentConfigInput, RegisterAgentCommand
from run_agentic.application.llm_gateway import LlmGateway
from run_agentic.core.config import Settings
from run_agentic.domain.agent_registry import AgentRole
from run_agentic.domain.errors import AgentTimeoutError, LlmRefusedError
from run_agentic.domain.executions import ExecutionQuery
from run_agentic.domain.executions import ExecutionRecordStatus as S
from run_agentic.domain.llm import (
    AttemptOutcome,
    FinishReason,
    ModelPrice,
    ModelRef,
    PriceTable,
    UsageReport,
    UsageStatus,
)
from run_agentic.infrastructure.llm.fake import FakeLlmProvider, FakeStep
from run_agentic.infrastructure.postgres.config import PostgresConfig
from run_agentic.infrastructure.postgres.database import PostgresDatabase
from run_agentic.loops import selector_loop_factory
from run_agentic.main import create_app

O = AttemptOutcome  # noqa: E741
PRIMARY = ModelRef("fake", "primary")
SECONDARY = ModelRef("openai", "secondary")
PRICES = PriceTable(
    "pg-prices",
    {PRIMARY: ModelPrice(1_000_000, 2_000_000), SECONDARY: ModelPrice(1_000_000, 2_000_000)},
)
INPUT = {
    "type": "object",
    "properties": {"question": {"type": "string"}},
    "required": ["question"],
    "additionalProperties": False,
}


def settings_for(pg: IntegrationTestDatabaseSettings, **extra: Any) -> Settings:
    values: dict[str, Any] = dict(
        _env_file=None,
        environment="test",
        log_format="console",
        repository_backend="postgresql",
        database_host=pg.host,
        database_port=pg.port,
        database_name=pg.name,
        database_user=pg.app_user,
        database_password=pg.app_password.get_secret_value(),
        database_connect_timeout_seconds=2,
        database_pool_timeout_seconds=3,
        readiness_timeout_seconds=1.0,
        llm_providers="fake,openai",
        llm_allowed_models="fake:*,openai:*",
        llm_fallback_enabled=True,
        llm_max_attempts=3,
        llm_min_attempt_seconds=0.1,
        llm_validation_reserve_seconds=0.1,
        llm_retry_base_delay_seconds=0,
        llm_retry_max_delay_seconds=0,
        execution_timeout_seconds=5,
    )
    values.update(extra)
    return Settings(**values)


@dataclass
class Stack:
    container: Container
    settings: Settings
    primary: FakeLlmProvider
    secondary: FakeLlmProvider
    database: PostgresDatabase  # a separate pool, used only to create fixture parents

    async def register(
        self, *, fallbacks: bool = False, version_timeout: float | None = None, key: str = "pg-llm"
    ) -> UUID:
        runtime_config: dict[str, Any] = {
            "llm_config_version": 1,
            "model": {"provider": "fake", "name": "primary"},
            "instructions": f"Answer. {SENTINEL}",
            "generation": {"max_output_tokens": 100},
            "limits": {"max_attempts": 3},
        }
        if fallbacks:
            runtime_config["fallbacks"] = [{"provider": "openai", "name": "secondary"}]
        snapshot = await self.container.registry.register(
            RegisterAgentCommand(
                key=key,
                runtime_type="llm",
                role=AgentRole.STANDALONE,
                config=AgentConfigInput(
                    display_name="PG LLM agent",
                    description="d",
                    input_schema=INPUT,
                    output_schema=OUTPUT_SCHEMA,
                    runtime_config=runtime_config,
                    timeout_seconds=version_timeout,
                ),
            )
        )
        agent_id = snapshot.agent.agent_id
        await self.container.registry.publish(
            agent_id, 1, expected_revision=snapshot.versions[0].revision
        )
        return agent_id

    async def run(self, agent_id: UUID) -> Any:
        return await self.container.executor.execute(
            agent_id, None, {"question": "hi"}, correlation_id="pg-llm-corr-0001"
        )

    async def last_execution(self) -> tuple[Any, tuple[Any, ...]]:
        page = await self.container.persistence.history.list(ExecutionQuery(limit=1))
        (record,) = page.items
        return record, await self.container.persistence.history.get_attempts(record.execution_id)


Build = Callable[..., Stack]


@pytest.fixture
async def build(
    pg_settings: IntegrationTestDatabaseSettings, pg_config: PostgresConfig, clean_tables: None
) -> AsyncIterator[Build]:
    stacks: list[Stack] = []

    def make(
        primary: list[FakeStep] | None = None, secondary: list[FakeStep] | None = None
    ) -> Stack:
        settings = settings_for(pg_settings)
        first = FakeLlmProvider(provider="fake", script=primary or [])
        second = FakeLlmProvider(provider="openai", script=secondary or [])
        gateway = LlmGateway(
            {"fake": first, "openai": second}, llm_policy_from_settings(settings), PRICES
        )
        container = build_container(
            settings, persistence=build_postgres_persistence(settings), llm_gateway=gateway
        )
        stack = Stack(container, settings, first, second, PostgresDatabase(pg_config))
        stacks.append(stack)
        return stack

    yield make
    for stack in stacks:
        await stack.container.aclose()
        await stack.database.aclose()


# --- flows ----------------------------------------------------------------------------------------


async def test_success_with_measured_zero_usage_is_zero_not_unknown(build: Build) -> None:
    stack = build([ok(usage=UsageReport(0, 0))])
    await stack.run(await stack.register())
    record, attempts = await stack.last_execution()
    assert record.status is S.COMPLETED
    assert (record.usage.input_tokens, record.usage.output_tokens) == (0, 0)
    assert record.model_run.usage == UsageReport(0, 0)
    assert record.model_run.usage_status is UsageStatus.REPORTED
    assert record.model_run.estimated_cost_micros == 0  # a measured zero costs zero
    (only,) = attempts
    assert (only.outcome, only.usage, only.estimated_cost_micros) == (
        O.SUCCEEDED,
        UsageReport(0, 0),
        0,
    )
    assert only.price_table_id == "pg-prices"


async def test_success_with_usage_unavailable_is_unknown_not_zero(build: Build) -> None:
    stack = build([ok(usage=UsageReport())])
    await stack.run(await stack.register())
    record, attempts = await stack.last_execution()
    assert record.status is S.COMPLETED
    assert record.usage is None
    assert record.model_run.usage_status is UsageStatus.UNKNOWN
    assert record.model_run.estimated_cost_micros is None
    assert record.model_run.price_table_id is None
    assert not attempts[0].usage.known
    assert attempts[0].estimated_cost_micros is None


async def test_primary_failure_then_one_successful_fallback(build: Build) -> None:
    stack = build([fail(O.QUOTA_EXHAUSTED)], [ok(usage=UsageReport(100, 10))])
    report = await stack.run(await stack.register(fallbacks=True))
    assert (stack.primary.calls, stack.secondary.calls) == (1, 1)
    assert report.model_run.fallback_used
    record, attempts = await stack.last_execution()
    assert record.status is S.COMPLETED
    assert [(a.number, a.model, a.outcome) for a in attempts] == [
        (1, PRIMARY, O.QUOTA_EXHAUSTED),
        (2, SECONDARY, O.SUCCEEDED),
    ]
    assert attempts[0].dispatched
    assert not attempts[0].usage.known
    assert record.model_run.model == SECONDARY
    assert record.model_run.attempt_count == 2
    assert record.model_run.fallback_used is True
    assert record.model_run.usage == UsageReport(100, 10)  # the first call reported nothing
    assert record.model_run.usage_status is UsageStatus.PARTIAL
    assert record.model_run.estimated_cost_micros is None  # a partial sum is never the cost


async def test_a_failed_attempt_with_known_usage_is_counted_exactly_once(build: Build) -> None:
    retried = build([fail(O.UNAVAILABLE, usage=UsageReport(100, 10)), ok(usage=UsageReport(7, 3))])
    await retried.run(await retried.register())
    record, attempts = await retried.last_execution()
    assert [(a.outcome, a.usage) for a in attempts] == [
        (O.UNAVAILABLE, UsageReport(100, 10)),
        (O.SUCCEEDED, UsageReport(7, 3)),
    ]
    assert record.model_run.usage == UsageReport(107, 13)  # each call once
    assert record.model_run.estimated_cost_micros == 120 + 13  # 100+20, then 7+6
    assert (record.usage.input_tokens, record.usage.output_tokens) == (107, 13)

    # A refusal that consumed tokens is a failed run that still reports them, once.
    refused_stack = build([finish(FinishReason.REFUSED)])
    with pytest.raises(LlmRefusedError):
        await refused_stack.run(await refused_stack.register(key="pg-refused"))
    refused, refused_attempts = await refused_stack.last_execution()
    assert refused.status is S.FAILED
    assert refused.error_code == "LLM_REFUSED"
    assert (refused.usage.input_tokens, refused.usage.output_tokens) == (50, 5)
    assert len(refused_attempts) == 1

    # Repeating the finalisation (a retried or racing writer) changes nothing and charges nothing.
    history = refused_stack.container.persistence.history
    again = llm_outcome(
        S.FAILED,
        [attempt(1, A.REFUSED, usage=UsageReport(999, 999), cost=1998)],
        error_code="LLM_REFUSED",
    )
    assert await history.record_finished(refused.execution_id, again) is False
    assert await history.get_attempts(refused.execution_id) == refused_attempts
    assert (await history.get(refused.execution_id)).usage == refused.usage


async def test_timeout_after_dispatch_with_fallback_enabled_is_one_unknown_attempt(
    build: Build,
) -> None:
    stack = build([hang(), ok()], [ok()])
    agent_id = await stack.register(fallbacks=True, version_timeout=1.5)
    with pytest.raises(AgentTimeoutError):
        await stack.run(agent_id)
    assert (stack.primary.calls, stack.secondary.calls) == (1, 0)  # no second billable call
    record, attempts = await stack.last_execution()
    assert record.status is S.TIMED_OUT
    assert record.error_code == "AGENT_TIMEOUT"
    assert record.usage is None
    (only,) = attempts
    assert (only.number, only.model, only.outcome) == (1, PRIMARY, O.TIMED_OUT)
    assert only.dispatched
    assert not only.usage.known
    assert record.model_run.usage_status is UsageStatus.UNKNOWN
    assert record.model_run.attempt_count == 1


async def test_cancellation_keeps_one_durable_attempt_and_replays_nothing(build: Build) -> None:
    stack = build([hang(), ok()], [ok()])
    agent_id = await stack.register(fallbacks=True)
    task = asyncio.create_task(stack.run(agent_id))
    history = stack.container.persistence.history
    for _ in range(200):  # wait until the announcement is durable (i.e. before the call)
        await asyncio.sleep(0.05)
        page = await history.list(ExecutionQuery(limit=1))
        if page.items and await history.get_attempts(page.items[0].execution_id):
            break
    (running,) = (await history.list(ExecutionQuery(limit=1))).items
    (in_flight,) = await history.get_attempts(running.execution_id)
    assert in_flight.outcome is O.IN_FLIGHT  # durable while the provider call is outstanding
    assert running.status is S.RUNNING
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    record, attempts = await stack.last_execution()
    assert record.status is S.CANCELLED
    assert record.error_code == "EXECUTION_CANCELLED"
    (only,) = attempts
    assert (only.outcome, only.dispatched) == (O.CANCELLED, True)
    assert not only.usage.known
    assert record.usage is None
    assert (stack.primary.calls, stack.secondary.calls) == (1, 0)


async def test_stale_reconciliation_resolves_announced_attempts_without_any_provider_call(
    build: Build,
) -> None:
    stack = build([ok()], [ok()])
    crashed = make_record(started_at=T0 - timedelta(hours=1), deadline_seconds=30)
    await ensure_parents(stack.database, crashed)
    history = stack.container.persistence.history
    await history.record_started(crashed)
    assert await history.record_attempt_started(crashed.execution_id, 1, PRIMARY, T0)
    assert await history.record_attempt_started(crashed.execution_id, 2, SECONDARY, T0)

    report = await stack.container.reconciler.run(grace_seconds=1)
    assert (report.stale, report.reconciled) == (1, 1)
    assert (await stack.container.reconciler.run(grace_seconds=1)).reconciled == 0  # repeatable
    assert (stack.primary.calls, stack.secondary.calls) == (0, 0)  # nothing was replayed

    record = await history.get(crashed.execution_id)
    assert record.status is S.INTERRUPTED
    assert record.usage is None
    assert record.model_run.usage_status is UsageStatus.UNKNOWN
    attempts = await history.get_attempts(crashed.execution_id)
    assert [(a.number, a.model, a.outcome, a.dispatched) for a in attempts] == [
        (1, PRIMARY, O.OUTCOME_UNKNOWN, True),  # possibly sent: never "not dispatched"
        (2, SECONDARY, O.OUTCOME_UNKNOWN, True),
    ]
    assert all(a.error_code == "EXECUTION_INTERRUPTED" and a.duration_ms is None for a in attempts)


async def test_an_announcement_that_cannot_be_stored_sends_nothing(build: Build) -> None:
    stack = build([ok()])
    agent_id = await stack.register()
    original = stack.container.persistence.history.record_attempt_started

    async def refuse(*args: Any, **kwargs: Any) -> bool:
        await original(*args, **kwargs)
        return False  # e.g. the execution was reconciled meanwhile

    stack.container.persistence.history.record_attempt_started = refuse  # type: ignore[method-assign]
    with pytest.raises(Exception) as info:  # noqa: PT011 - PersistenceUnavailableError
        await stack.run(agent_id)
    assert info.value.code == "PERSISTENCE_UNAVAILABLE"  # type: ignore[attr-defined]
    assert stack.primary.calls == 0  # fail closed: the provider was never called
    record, attempts = await stack.last_execution()
    assert record.status is S.FAILED
    (only,) = attempts
    assert (only.outcome, only.dispatched) == (O.NOT_DISPATCHED, False)  # positive evidence


# --- the same history through the HTTP API, read by a fresh application ---------------------------


async def test_the_history_api_of_a_fresh_application_shows_order_and_totals(
    build: Build, pg_settings: IntegrationTestDatabaseSettings
) -> None:
    stack = build([fail(O.QUOTA_EXHAUSTED)], [ok(usage=UsageReport(100, 10))])
    await stack.run(await stack.register(fallbacks=True))
    record, _ = await stack.last_execution()

    # A fresh application only reads history, so it needs no provider beyond the offline one.
    fresh = create_app(settings_for(pg_settings, llm_providers="fake", llm_allowed_models="fake:*"))
    with TestClient(
        fresh,
        raise_server_exceptions=False,
        backend_options={"loop_factory": selector_loop_factory},
    ) as client:
        body = client.get(f"/api/v1/executions/{record.execution_id}").json()
        listed = client.get("/api/v1/executions").json()["items"][0]
    assert body["status"] == "completed"
    assert [(a["number"], a["provider"], a["model"], a["outcome"]) for a in body["attempts"]] == [
        (1, "fake", "primary", "quota_exhausted"),
        (2, "openai", "secondary", "succeeded"),
    ]
    assert body["attempts"][0]["usage"] is None  # unknown, not zero
    assert body["attempts"][0]["dispatched"] is True
    assert body["attempts"][1]["usage"] == {
        "input_tokens": 100,
        "output_tokens": 10,
        "total_tokens": 110,
    }
    assert body["attempt_count"] == 2
    assert body["usage"] == {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110}
    assert body["usage_status"] == "partial"
    assert body["model"]["provider"] == "openai"
    assert body["model"]["fallback_used"] is True
    assert body["cost"] is None
    assert "attempts" not in {k for k, v in listed.items() if v is not None}  # lists stay light
    assert listed["attempt_count"] == 2
    assert SENTINEL not in str(body)
