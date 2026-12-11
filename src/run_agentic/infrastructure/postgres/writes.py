"""Shared write helper: run an INSERT/UPDATE and map constraint violations to domain errors."""

from collections.abc import Mapping
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from run_agentic.domain.errors import PersistenceError, RunAgenticError
from run_agentic.infrastructure.postgres.errors import constraint_of


async def execute_write(
    session: AsyncSession,
    statement: Any,
    constraint_errors: Mapping[str, type[RunAgenticError]],
) -> Any:
    """Execute ``statement``; a unique/primary-key violation named in ``constraint_errors`` raises
    that domain error, any other integrity violation is an opaque ``PersistenceError``. Driver
    text never propagates (``from None``)."""
    try:
        return await session.execute(statement)
    except IntegrityError as exc:
        error = constraint_errors.get(constraint_of(exc) or "")
        if error is not None:
            raise error from None
        raise PersistenceError from None
