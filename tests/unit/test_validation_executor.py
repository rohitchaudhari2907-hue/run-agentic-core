import asyncio
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from support.wiring import TEXT_SCHEMA

from run_agentic.application.validation_executor import ValidationExecutor
from run_agentic.domain.errors import AgentExecutionError
from run_agentic.domain.json_types import freeze_json, freeze_json_object
from run_agentic.infrastructure.json_schema_validator import JsonSchemaValidatorAdapter


async def _until(predicate, limit: float = 2.0) -> None:
    deadline = time.monotonic() + limit
    while not predicate():
        assert time.monotonic() < deadline, "condition not reached"
        await asyncio.sleep(0.005)


async def test_runs_function_off_the_event_loop_and_returns_result() -> None:
    executor = ValidationExecutor(2)
    main_thread = threading.get_ident()
    assert await executor.run(lambda a, b: (a + b, threading.get_ident()), 1, 2) != (
        3,
        main_thread,
    )
    await _until(lambda: executor.in_flight == 0)
    executor.shutdown()


def test_invalid_worker_count_rejected() -> None:
    with pytest.raises(ValueError, match="at least 1"):
        ValidationExecutor(0)


async def test_concurrency_is_bounded() -> None:
    executor = ValidationExecutor(2)
    lock = threading.Lock()
    running = peak = 0

    def job() -> None:
        nonlocal running, peak
        with lock:
            running += 1
            peak = max(peak, running)
        time.sleep(0.05)
        with lock:
            running -= 1

    await asyncio.gather(*(executor.run(job) for _ in range(8)))
    assert peak == 2
    await _until(lambda: executor.in_flight == 0)
    executor.shutdown()


async def test_slot_is_held_until_thread_finishes_even_if_caller_gives_up() -> None:
    executor = ValidationExecutor(1)
    started, release = threading.Event(), threading.Event()

    def blocked() -> str:
        started.set()
        release.wait(5)
        return "done"

    first = asyncio.create_task(executor.run(blocked))
    await _until(started.is_set)
    first.cancel()  # the caller (timeout/cancellation) goes away, the thread keeps running
    with pytest.raises(asyncio.CancelledError):
        await first
    assert executor.in_flight == 1  # capacity NOT released prematurely

    ran: list[int] = []
    second = asyncio.create_task(executor.run(lambda: ran.append(1)))
    await asyncio.sleep(0.1)
    assert not ran  # no free slot: the second job waits instead of piling up threads
    release.set()
    await asyncio.wait_for(second, 2)
    assert ran == [1]
    await _until(lambda: executor.in_flight == 0)
    executor.shutdown()


async def test_waiting_for_a_slot_is_cancellable_and_does_not_leak() -> None:
    executor = ValidationExecutor(1)
    release = threading.Event()
    holder = asyncio.create_task(executor.run(release.wait, 5))
    await _until(lambda: executor.in_flight == 1)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(executor.run(lambda: None), 0.05)
    assert executor.in_flight == 1  # the abandoned waiter never took a slot
    release.set()
    await holder
    await _until(lambda: executor.in_flight == 0)
    assert await executor.run(lambda: "ok") == "ok"
    executor.shutdown()


async def test_worker_failures_are_propagated_and_logged_without_values(
    caplog: pytest.LogCaptureFixture,
) -> None:
    executor = ValidationExecutor(1)

    def explode() -> None:
        raise ValueError("SECRET-VALUE")

    with caplog.at_level(logging.INFO), pytest.raises(ValueError, match="SECRET"):
        await executor.run(explode)
    await _until(lambda: executor.in_flight == 0)
    assert [r.error_type for r in caplog.records if hasattr(r, "error_type")] == ["ValueError"]
    assert "SECRET-VALUE" not in caplog.text
    executor.shutdown()


async def test_failure_after_caller_cancelled_is_still_observed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    executor = ValidationExecutor(1)
    started, release = threading.Event(), threading.Event()

    def late_failure() -> None:
        started.set()
        release.wait(5)
        raise RuntimeError("SECRET-LATE")

    with caplog.at_level(logging.INFO):
        task = asyncio.create_task(executor.run(late_failure))
        await _until(started.is_set)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
        await _until(lambda: executor.in_flight == 0)
    assert "validation worker failed" in caplog.text
    assert [r.error_type for r in caplog.records if hasattr(r, "error_type")] == ["RuntimeError"]
    assert "SECRET-LATE" not in caplog.text
    executor.shutdown()


async def test_shutdown_rejects_new_work_and_reports_outstanding(
    caplog: pytest.LogCaptureFixture,
) -> None:
    executor = ValidationExecutor(1)
    release = threading.Event()
    running = asyncio.create_task(executor.run(release.wait, 5))
    await _until(lambda: executor.in_flight == 1)
    with caplog.at_level(logging.WARNING):
        executor.shutdown()
    assert "shutting down" in caplog.text
    with pytest.raises(AgentExecutionError):
        await executor.run(lambda: None)
    release.set()
    await running  # a job that already started is allowed to finish


def test_compiled_schema_is_safe_to_share_between_threads() -> None:
    compiled = JsonSchemaValidatorAdapter().compile_schema(freeze_json_object(TEXT_SCHEMA))
    good, bad = freeze_json({"text": "ok"}), freeze_json({"text": 1, "x": 2})
    expected_bad = compiled.validate(bad)

    def work(_: int) -> bool:
        return all(
            compiled.validate(good) == () and compiled.validate(bad) == expected_bad
            for _ in range(200)
        )

    with ThreadPoolExecutor(8) as pool:
        assert all(pool.map(work, range(8)))
