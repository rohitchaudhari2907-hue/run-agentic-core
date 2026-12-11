"""Bounded worker pool for CPU-bound schema validation.

Why: validation is synchronous CPU work. Large workloads run off the event loop so the loop and
the execution deadline stay responsive, but a thread cannot be interrupted once it is running.
This executor therefore bounds the damage a flood of expensive validations can do:

* At most ``max_workers`` validations run at once, and a *slot* is taken before a job is
  submitted, so the pool queue can never hold more than ``max_workers`` jobs.
* A slot is released only when the worker thread has actually **finished** (or the not-yet-started
  job was cancelled) - never when the awaiting request times out or is cancelled. Timed-out
  validations therefore keep occupying capacity until they end, and cannot accumulate beyond the
  limit. Waiting for a slot is cancellable, so it is covered by the execution deadline.
* Worker failures are always observed (type logged, never values), even when nobody awaits them.
* ``shutdown`` stops accepting work and cancels queued (not running) jobs.

Remaining limitation: a running validation cannot be killed; stronger isolation (separate
processes with hard limits) is tracked in the production-readiness gate.
"""

import asyncio
import contextlib
import logging
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor

from run_agentic.domain.errors import AgentExecutionError

logger = logging.getLogger(__name__)


class ValidationExecutor:
    def __init__(self, max_workers: int = 4) -> None:
        if max_workers < 1:
            msg = "max_workers must be at least 1."
            raise ValueError(msg)
        self._max_workers = max_workers
        self._pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="validation")
        self._slots = asyncio.Semaphore(max_workers)
        self._in_flight = 0
        self._closed = False

    @property
    def max_workers(self) -> int:
        return self._max_workers

    @property
    def in_flight(self) -> int:
        """Jobs holding a slot (queued or running), including ones whose caller gave up."""
        return self._in_flight

    async def run[T](self, func: Callable[..., T], *args: object) -> T:
        """Run ``func(*args)`` in a worker thread and await its result."""
        if self._closed:
            raise AgentExecutionError
        await self._slots.acquire()  # cancellable: bounded by the caller's deadline
        loop = asyncio.get_running_loop()
        try:
            future: Future[T] = self._pool.submit(func, *args)
        except BaseException:
            self._slots.release()
            raise
        self._in_flight += 1
        future.add_done_callback(lambda done: self._on_done(loop, done))
        return await asyncio.wrap_future(future, loop=loop)

    def _on_done(self, loop: asyncio.AbstractEventLoop, done: Future[object]) -> None:
        # Runs in the worker thread (or whichever thread cancelled a queued job).
        if not done.cancelled():
            error = done.exception()
            if error is not None:
                logger.error("validation worker failed", extra={"error_type": type(error).__name__})
        # RuntimeError means the event loop is already closed (process shutting down).
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(self._release)

    def _release(self) -> None:
        self._in_flight -= 1
        self._slots.release()

    @property
    def closed(self) -> bool:
        return self._closed

    def shutdown(self) -> None:
        """Stop accepting work and cancel queued jobs. Running jobs finish on their own."""
        self._closed = True
        if self._in_flight:
            logger.warning(
                "validation executor shutting down", extra={"outstanding": self._in_flight}
            )
        self._pool.shutdown(wait=False, cancel_futures=True)
