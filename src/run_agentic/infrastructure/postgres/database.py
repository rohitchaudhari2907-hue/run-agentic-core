"""Engine, transactions and shutdown for the PostgreSQL adapters.

One transaction per repository operation. Nothing connects at construction time. A transaction
never outlives its ``async with`` block, so no connection or lock is held while an agent runs.

* ``write_tx()``: READ COMMITTED; commits on success.
* ``read_tx()``: REPEATABLE READ, READ ONLY: every statement in the block sees one snapshot, so
  items and totals read together are consistent.

Cancellation: if the awaiting task is cancelled (for example while waiting on a row lock) the
connection is **invalidated** instead of returned to the pool. Closing the socket makes the server
roll back and release locks immediately, and the pool never hands out a connection with an
interrupted statement. The cleanup is shielded so it completes even if cancelled again.
"""

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable
from contextlib import asynccontextmanager

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from run_agentic.domain.errors import RunAgenticError
from run_agentic.infrastructure.postgres.config import PostgresConfig
from run_agentic.infrastructure.postgres.engine import create_engine
from run_agentic.infrastructure.postgres.errors import log_failure, translate

logger = logging.getLogger(__name__)


class PostgresDatabase:
    def __init__(self, config: PostgresConfig) -> None:
        self._engine: AsyncEngine = create_engine(config)
        self._writes = async_sessionmaker(self._engine, expire_on_commit=False, autoflush=False)
        reads = self._engine.execution_options(
            isolation_level="REPEATABLE READ", postgresql_readonly=True
        )
        self._reads = async_sessionmaker(reads, expire_on_commit=False, autoflush=False)
        self._cleanups: set[asyncio.Future[None]] = set()

    @property
    def engine(self) -> AsyncEngine:
        return self._engine

    async def _shielded(self, work: Awaitable[None]) -> None:
        task = asyncio.ensure_future(work)
        self._cleanups.add(task)
        task.add_done_callback(self._cleanups.discard)
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("transaction cleanup failed", exc_info=False)

    @asynccontextmanager
    async def write_tx(self) -> AsyncIterator[AsyncSession]:
        async with self._transaction(self._writes, commit=True) as session:
            yield session

    @asynccontextmanager
    async def read_tx(self) -> AsyncIterator[AsyncSession]:
        async with self._transaction(self._reads, commit=False) as session:
            yield session

    @asynccontextmanager
    async def _transaction(
        self, factory: async_sessionmaker[AsyncSession], *, commit: bool
    ) -> AsyncIterator[AsyncSession]:
        session = factory()
        committing = False
        try:
            yield session
            if commit:
                committing = True
                await session.commit()
        except asyncio.CancelledError:
            await self._shielded(session.invalidate())
            raise
        except RunAgenticError:
            raise  # a domain decision: the rollback happens when the session closes
        except SQLAlchemyError as exc:
            log_failure(exc, committing=committing)
            translated = translate(exc, committing=committing)
            if translated is None:  # pragma: no cover - SQLAlchemyError always translates
                raise
            raise translated from None  # no chained driver text in tracebacks or logs
        finally:
            await self._shielded(session.close())

    async def aclose(self) -> None:
        """Dispose the pool. Safe to call more than once."""
        await self._shielded(self._engine.dispose())
