"""Readiness use case: bounded, sanitised dependency check."""

import asyncio
import logging

from run_agentic.application.ports import ReadinessProbe, ReadinessReport

logger = logging.getLogger(__name__)


class ReadinessService:
    """Runs the probe under a timeout. Any failure becomes a fixed-vocabulary status; driver
    messages, hosts, SQL and credentials never reach the response."""

    def __init__(self, probe: ReadinessProbe, *, timeout_seconds: float) -> None:
        self._probe = probe
        self._timeout = timeout_seconds

    async def check(self) -> ReadinessReport:
        try:
            async with asyncio.timeout(self._timeout):
                return await self._probe.check()
        except TimeoutError:
            logger.warning("readiness check timed out")
            return ReadinessReport(ready=False, checks={"readiness": "timeout"})
        except Exception as exc:  # defensive: a probe must never break the endpoint
            logger.warning("readiness check failed", extra={"error_type": type(exc).__name__})
            return ReadinessReport(ready=False, checks={"readiness": "unavailable"})
