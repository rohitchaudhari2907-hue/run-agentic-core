"""The storage rules prompts and tools share: identity row plus numbered, immutable versions.

One transaction per operation, with the locking order of the agent repository: writes lock the
**identity row first** (``FOR NO KEY UPDATE``) and then version rows in ascending number order, so
concurrent writers on one object are serialised without deadlocks and a loser re-reads the
winner's revision. Reads use one REPEATABLE READ snapshot. The precondition order matches the
in-memory adapters: not found -> archived -> lifecycle state -> revision conflict. Lifecycle and
immutability rules are the domain's own methods, not re-implemented here.
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

from sqlalchemy import ColumnElement, Table, and_, case, func, insert, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from run_agentic.domain.errors import (
    DraftAlreadyExistsError,
    RunAgenticError,
    VersionConflictError,
)
from run_agentic.domain.lifecycle import AgentLifecycleStatus, fold_for_search
from run_agentic.infrastructure.postgres.database import PostgresDatabase
from run_agentic.infrastructure.postgres.writes import execute_write

_DRAFT = AgentLifecycleStatus.DRAFT
_PUBLISHED = AgentLifecycleStatus.PUBLISHED
_ARCHIVED = AgentLifecycleStatus.ARCHIVED


class _Item(Protocol):
    @property
    def key(self) -> str: ...
    @property
    def revision(self) -> int: ...
    @property
    def last_version_number(self) -> int: ...
    @property
    def is_archived(self) -> bool: ...


class _Version(Protocol):
    @property
    def version_id(self) -> UUID: ...
    @property
    def number(self) -> int: ...
    @property
    def status(self) -> AgentLifecycleStatus: ...
    @property
    def revision(self) -> int: ...
    @property
    def updated_at(self) -> datetime: ...
    @property
    def published_at(self) -> datetime | None: ...
    @property
    def archived_at(self) -> datetime | None: ...
    def with_config(self, config: Any, now: datetime) -> Any: ...
    def transition(self, target: AgentLifecycleStatus, now: datetime) -> Any: ...


@dataclass(frozen=True, slots=True)
class RegistryMapping[Item: _Item, Version: _Version, Config]:
    """How one registry (prompts or tools) is stored."""

    items: Table
    versions: Table
    id_column: str
    item_from: Callable[[Mapping[str, Any]], Item]
    item_values: Callable[[Item], dict[str, Any]]
    version_from: Callable[[Mapping[str, Any]], Version]
    version_values: Callable[[Version], dict[str, Any]]
    config_columns: Callable[[Config], dict[str, Any]]
    new_draft: Callable[[UUID, int, Config, UUID, datetime], Version]
    """(item id, number, configuration, version id, now) -> a DRAFT version."""
    not_found: type[RunAgenticError]
    version_not_found: type[RunAgenticError]
    archived: type[RunAgenticError]
    draft_exists_message: str
    constraint_errors: Mapping[str, type[RunAgenticError]]


@dataclass(frozen=True, slots=True)
class SummaryRow[Item]:
    """One line of a listing: the identity plus what is derived from its versions."""

    item: Item
    status: AgentLifecycleStatus
    default_version: int | None
    latest_version: int
    display_name: str
    description: str


class VersionedRegistry[Item: _Item, Version: _Version, Config]:
    def __init__(
        self, database: PostgresDatabase, mapping: RegistryMapping[Item, Version, Config]
    ) -> None:
        self._db = database
        self._m = mapping
        self._item_id = mapping.items.c[mapping.id_column]
        self._parent_id = mapping.versions.c[mapping.id_column]

    async def _write(self, session: AsyncSession, statement: Any) -> Any:
        return await execute_write(session, statement, self._m.constraint_errors)

    # --- row access ------------------------------------------------------------------------

    async def _lock_item(self, session: AsyncSession, item_id: UUID) -> Item:
        """Lock and load the identity row (first lock of every write); archived is refused."""
        statement = (
            select(self._m.items).where(self._item_id == item_id).with_for_update(key_share=True)
        )
        row = (await session.execute(statement)).mappings().first()
        if row is None:
            raise self._m.not_found
        item = self._m.item_from(dict(row))
        if item.is_archived:
            raise self._m.archived
        return item

    async def _lock_version(self, session: AsyncSession, item_id: UUID, number: int) -> Version:
        statement = (
            select(self._m.versions)
            .where(self._parent_id == item_id, self._m.versions.c.number == number)
            .with_for_update(key_share=True)
        )
        row = (await session.execute(statement)).mappings().first()
        if row is None:
            raise self._m.version_not_found
        return self._m.version_from(dict(row))

    # --- reads -----------------------------------------------------------------------------

    async def load(self, item_id: UUID) -> tuple[Item, tuple[Version, ...]] | None:
        async with self._db.read_tx() as session:
            item_row = (
                (await session.execute(select(self._m.items).where(self._item_id == item_id)))
                .mappings()
                .first()
            )
            if item_row is None:
                return None
            version_rows = (
                (
                    await session.execute(
                        select(self._m.versions)
                        .where(self._parent_id == item_id)
                        .order_by(self._m.versions.c.number)
                    )
                )
                .mappings()
                .all()
            )
        return (
            self._m.item_from(dict(item_row)),
            tuple(self._m.version_from(dict(row)) for row in version_rows),
        )

    async def find(self, key: str, number: int) -> tuple[Item, Version] | None:
        if "\x00" in key:  # no stored key can contain it
            return None
        items, versions = self._m.items, self._m.versions
        join = items.join(versions, self._parent_id == self._item_id)
        async with self._db.read_tx() as session:
            item_row = (
                (
                    await session.execute(
                        select(items)
                        .select_from(join)
                        .where(items.c.key == key, versions.c.number == number)
                    )
                )
                .mappings()
                .first()
            )
            if item_row is None:
                return None
            version_row = (
                (
                    await session.execute(
                        select(versions).where(
                            self._parent_id == item_row[self._m.id_column],
                            versions.c.number == number,
                        )
                    )
                )
                .mappings()
                .one()
            )
        return self._m.item_from(dict(item_row)), self._m.version_from(dict(version_row))

    def _summary_source(self) -> Any:
        """One row per object. Displayed version: the highest PUBLISHED one, else the highest."""
        items, versions = self._m.items, self._m.versions
        aggregate = (
            select(
                self._parent_id.label("parent_id"),
                func.max(versions.c.number)
                .filter(versions.c.status == _PUBLISHED.value)
                .label("published_number"),
                func.max(versions.c.number).label("latest_number"),
            )
            .group_by(self._parent_id)
            .subquery("aggregate")
        )
        shown = versions.alias("shown")
        status = case(
            (items.c.archived_at.is_not(None), _ARCHIVED.value),
            (aggregate.c.published_number.is_not(None), _PUBLISHED.value),
            else_=_DRAFT.value,
        )
        return (
            select(
                *items.c,
                aggregate.c.published_number,
                aggregate.c.latest_number,
                shown.c.display_name.label("shown_display_name"),
                shown.c.description.label("shown_description"),
                shown.c.display_name_folded.label("shown_display_name_folded"),
                shown.c.description_folded.label("shown_description_folded"),
                status.label("derived_status"),
            )
            .select_from(
                items.join(aggregate, aggregate.c.parent_id == self._item_id).join(
                    shown,
                    and_(
                        shown.c[self._m.id_column] == self._item_id,
                        shown.c.number
                        == func.coalesce(aggregate.c.published_number, aggregate.c.latest_number),
                    ),
                )
            )
            .subquery("summary")
        )

    async def list(
        self,
        *,
        status: AgentLifecycleStatus | None,
        key: str | None,
        text: str | None,
        exact: Mapping[str, str],
        sort: str,
        limit: int,
        offset: int,
    ) -> tuple[Sequence[SummaryRow[Item]], int]:
        """``exact`` adds equality filters on identity columns (the tool kind)."""
        if any(value and "\x00" in value for value in (key, text)):
            return (), 0
        summary = self._summary_source()
        conditions: list[ColumnElement[bool]] = [summary.c[n] == v for n, v in exact.items()]
        if status is not None:
            conditions.append(summary.c.derived_status == status.value)
        if key is not None:
            conditions.append(summary.c.key == key)
        if text:
            needle = fold_for_search(text)
            conditions.append(
                or_(
                    func.strpos(summary.c.key, needle) > 0,  # literal match: % and _ are plain
                    func.strpos(summary.c.shown_display_name_folded, needle) > 0,
                    func.strpos(summary.c.shown_description_folded, needle) > 0,
                )
            )
        column, tie = summary.c[sort.lstrip("-")], summary.c[self._m.id_column]
        order = [column.desc(), tie.desc()] if sort.startswith("-") else [column.asc(), tie.asc()]
        page = select(summary).where(*conditions).order_by(*order).limit(limit).offset(offset)
        count = select(func.count()).select_from(summary).where(*conditions)
        async with self._db.read_tx() as session:  # one snapshot for the items and the total
            rows = (await session.execute(page)).mappings().all()
            total = int((await session.execute(count)).scalar_one())
        return tuple(self._summary_row(dict(row)) for row in rows), total

    def _summary_row(self, row: dict[str, Any]) -> SummaryRow[Item]:
        item = self._m.item_from(row)
        published = row["published_number"]
        return SummaryRow(
            item=item,
            status=AgentLifecycleStatus(row["derived_status"]),
            default_version=None if item.is_archived else published,
            latest_version=row["latest_number"],
            display_name=row["shown_display_name"],
            description=row["shown_description"],
        )

    # --- mutations -------------------------------------------------------------------------

    async def add(self, item: Item, first_version: Version) -> None:
        async with self._db.write_tx() as session:
            await self._write(session, insert(self._m.items).values(**self._m.item_values(item)))
            await self._write(
                session, insert(self._m.versions).values(**self._m.version_values(first_version))
            )

    async def create_draft(
        self,
        item_id: UUID,
        config: Config,
        *,
        version_id: UUID,
        expected_revision: int,
        now: datetime,
    ) -> Version:
        async with self._db.write_tx() as session:
            item = await self._lock_item(session, item_id)
            if item.revision != expected_revision:
                raise VersionConflictError
            existing = await session.execute(
                select(self._m.versions.c.version_id).where(
                    self._parent_id == item_id, self._m.versions.c.status == _DRAFT.value
                )
            )
            if existing.first() is not None:
                raise DraftAlreadyExistsError(self._m.draft_exists_message)
            number = item.last_version_number + 1  # allocated under the identity row lock
            draft = self._m.new_draft(item_id, number, config, version_id, now)
            await self._write(
                session, insert(self._m.versions).values(**self._m.version_values(draft))
            )
            await self._touch(
                session, item_id, item.revision + 1, now, {"last_version_number": number}
            )
        return draft

    async def update_draft(
        self,
        item_id: UUID,
        number: int,
        config: Config,
        *,
        expected_revision: int,
        now: datetime,
    ) -> Version:
        async with self._db.write_tx() as session:
            await self._lock_item(session, item_id)
            current = await self._lock_version(session, item_id, number)
            updated: Version = current.with_config(config, now)  # VersionImmutableError
            if current.revision != expected_revision:
                raise VersionConflictError
            await self._store(session, current, updated, self._m.config_columns(config))
        return updated

    async def transition(
        self,
        item_id: UUID,
        number: int,
        target: AgentLifecycleStatus,
        *,
        expected_revision: int,
        now: datetime,
        extra: Mapping[str, Any] | None = None,
    ) -> Version:
        """``extra`` sets further version attributes together with the transition."""
        async with self._db.write_tx() as session:
            item = await self._lock_item(session, item_id)
            current = await self._lock_version(session, item_id, number)
            updated: Version = current.transition(target, now)  # InvalidStateTransitionError
            if current.revision != expected_revision:
                raise VersionConflictError
            if extra:
                updated = replace(updated, **extra)  # type: ignore[type-var]
            await self._store(session, current, updated, extra or {})
            await self._touch(session, item_id, item.revision + 1, now, {})
        return updated

    async def archive(
        self, item_id: UUID, *, expected_revision: int, now: datetime
    ) -> tuple[Item, tuple[Version, ...]]:
        async with self._db.write_tx() as session:
            item = await self._lock_item(session, item_id)
            if item.revision != expected_revision:
                raise VersionConflictError
            rows = (
                (
                    await session.execute(
                        select(self._m.versions)
                        .where(self._parent_id == item_id)
                        .order_by(self._m.versions.c.number)  # consistent lock order
                        .with_for_update(key_share=True)
                    )
                )
                .mappings()
                .all()
            )
            archived: list[Version] = []
            for row in rows:
                version = self._m.version_from(dict(row))
                if version.status is _ARCHIVED:
                    archived.append(version)
                    continue
                changed: Version = version.transition(_ARCHIVED, now)
                await self._store(session, version, changed, {})
                archived.append(changed)
            revision = item.revision + 1
            await self._touch(session, item_id, revision, now, {"archived_at": now})
        stored = replace(item, archived_at=now, updated_at=now, revision=revision)  # type: ignore[type-var]
        return stored, tuple(archived)

    async def _touch(
        self,
        session: AsyncSession,
        item_id: UUID,
        revision: int,
        now: datetime,
        values: Mapping[str, Any],
    ) -> None:
        await self._write(
            session,
            update(self._m.items)
            .where(self._item_id == item_id)
            .values(revision=revision, updated_at=now, **values),
        )

    async def _store(
        self,
        session: AsyncSession,
        current: Version,
        updated: Version,
        values: Mapping[str, Any],
    ) -> None:
        versions = self._m.versions
        result = await self._write(
            session,
            update(versions)
            .where(
                versions.c.version_id == current.version_id,
                versions.c.revision == current.revision,
            )
            .values(
                status=updated.status.value,
                revision=updated.revision,
                updated_at=updated.updated_at,
                published_at=updated.published_at,
                archived_at=updated.archived_at,
                **values,
            ),
        )
        if result.rowcount != 1:  # unreachable while the row lock is held; fail closed
            raise VersionConflictError
