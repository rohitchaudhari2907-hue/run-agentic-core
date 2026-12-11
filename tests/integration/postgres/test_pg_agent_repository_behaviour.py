"""PostgreSQL-only behaviour of the agent repository (real database, application role).

Races use independent connection pools (independent engines, like two application instances) and
deterministic lock queues; failure tests inject faults and inspect the stored state afterwards.
"""

import asyncio
import logging
from dataclasses import replace
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import Engine, event, text
from sqlalchemy.exc import OperationalError
from support.builders import NOW, make_agent, make_config, make_version
from support.pg_concurrency import AgentLockHolder, wait_until, wait_until_blocked

from run_agentic.domain.agent_registry import (
    Agent,
    AgentLifecycleStatus,
    AgentVersion,
    ExecutionConfig,
)
from run_agentic.domain.errors import (
    AgentArchivedError,
    AgentNotExecutableError,
    CommitOutcomeUnknownError,
    InvalidAgentConfigurationError,
    PersistenceError,
    PersistenceUnavailableError,
    TransactionAbortedError,
    VersionConflictError,
    VersionImmutableError,
)
from run_agentic.infrastructure.postgres.agent_repository import PostgresAgentRepository
from run_agentic.infrastructure.postgres.config import PostgresConfig
from run_agentic.infrastructure.postgres.database import PostgresDatabase

S = AgentLifecycleStatus
LATER = NOW + timedelta(hours=1)


async def seed(
    repo: PostgresAgentRepository, key: str = "race-agent"
) -> tuple[Agent, AgentVersion]:
    agent = make_agent(key, last_version_number=1)
    version = make_version(agent, 1)
    await repo.add_agent(agent, version)
    return agent, version


async def seed_published(repo: PostgresAgentRepository, key: str = "race-agent") -> Agent:
    agent, v1 = await seed(repo, key)
    await repo.publish_version(agent.agent_id, 1, expected_revision=v1.revision, now=LATER)
    snapshot = await repo.get_snapshot(agent.agent_id)
    assert snapshot is not None
    return snapshot.agent


class Instances:
    """Independent 'application instances': separate engines, pools and application names."""

    def __init__(self, base: PostgresConfig) -> None:
        self._base = base
        self.databases: list[PostgresDatabase] = []

    def new(self, name: str, **overrides: object) -> PostgresAgentRepository:
        database = PostgresDatabase(replace(self._base, application_name=name, **overrides))  # type: ignore[arg-type]
        self.databases.append(database)
        return PostgresAgentRepository(database)

    async def close(self) -> None:
        for database in self.databases:
            await database.aclose()


@pytest.fixture
async def instances(pg_config: PostgresConfig, clean_tables: None):  # type: ignore[no-untyped-def]
    holder = Instances(pg_config)
    yield holder
    await holder.close()


@pytest.fixture
def names() -> tuple[str, str]:
    return ("race-instance-a", "race-instance-b")


async def stored(repo: PostgresAgentRepository, agent_id: UUID):  # type: ignore[no-untyped-def]
    snapshot = await repo.get_snapshot(agent_id)
    assert snapshot is not None
    return snapshot


# --- races across independent connections ------------------------------------------------------


@pytest.mark.parametrize("publish_first", [True, False])
async def test_update_versus_publish_is_decided_by_lock_order(
    instances: Instances, app_engine: Engine, names: tuple[str, str], publish_first: bool
) -> None:
    a, b = instances.new(names[0]), instances.new(names[1])
    agent, v1 = await seed(a)

    def publish() -> asyncio.Task[object]:
        return asyncio.ensure_future(
            a.publish_version(agent.agent_id, 1, expected_revision=v1.revision, now=LATER)
        )

    def update() -> asyncio.Task[object]:
        return asyncio.ensure_future(
            b.update_draft(
                agent.agent_id, 1, make_config("Late"), expected_revision=v1.revision, now=LATER
            )
        )

    with AgentLockHolder(app_engine, agent.agent_id) as holder:
        first = (publish if publish_first else update)()
        await wait_until_blocked(app_engine, names, 1)
        second = (update if publish_first else publish)()
        await wait_until_blocked(app_engine, names, 2)
        holder.release()
    results = await asyncio.gather(first, second, return_exceptions=True)

    snapshot = await stored(a, agent.agent_id)
    version = snapshot.versions[0]
    if publish_first:
        assert not isinstance(results[0], BaseException)
        assert isinstance(results[1], VersionImmutableError)  # lifecycle is checked before revision
        assert version.status is S.PUBLISHED
        assert version.config.display_name == v1.config.display_name
    else:
        assert not isinstance(results[0], BaseException)
        assert isinstance(results[1], VersionConflictError)  # the publisher holds a stale revision
        assert version.status is S.DRAFT
        assert version.config.display_name == "Late"


@pytest.mark.parametrize("archive_first", [True, False])
async def test_archive_versus_draft_creation_is_decided_by_lock_order(
    instances: Instances, app_engine: Engine, names: tuple[str, str], archive_first: bool
) -> None:
    a, b = instances.new(names[0]), instances.new(names[1])
    agent = await seed_published(a)

    def archive() -> asyncio.Task[object]:
        return asyncio.ensure_future(
            a.archive_agent(agent.agent_id, expected_agent_revision=agent.revision, now=LATER)
        )

    def create() -> asyncio.Task[object]:
        return asyncio.ensure_future(
            b.create_draft(
                agent.agent_id,
                make_config("New"),
                version_id=uuid4(),
                expected_agent_revision=agent.revision,
                now=LATER,
            )
        )

    with AgentLockHolder(app_engine, agent.agent_id) as holder:
        first = (archive if archive_first else create)()
        await wait_until_blocked(app_engine, names, 1)
        second = (create if archive_first else archive)()
        await wait_until_blocked(app_engine, names, 2)
        holder.release()
    results = await asyncio.gather(first, second, return_exceptions=True)

    snapshot = await stored(a, agent.agent_id)
    assert not isinstance(results[0], BaseException)
    if archive_first:
        assert isinstance(results[1], AgentArchivedError)
        assert snapshot.agent.is_archived
        assert [v.number for v in snapshot.versions] == [1]
        assert all(v.status is S.ARCHIVED for v in snapshot.versions)
    else:
        assert isinstance(results[1], VersionConflictError)  # the revision moved under the archiver
        assert not snapshot.agent.is_archived
        assert [v.number for v in snapshot.versions] == [1, 2]
        assert snapshot.versions[1].status is S.DRAFT


async def test_resolution_is_never_blocked_by_a_writer_and_snapshots_stay_usable(
    instances: Instances, app_engine: Engine, names: tuple[str, str]
) -> None:
    writer, reader = instances.new(names[0]), instances.new(names[1])
    agent = await seed_published(writer)
    with AgentLockHolder(app_engine, agent.agent_id) as holder:
        archiving = asyncio.ensure_future(
            writer.archive_agent(agent.agent_id, expected_agent_revision=agent.revision, now=LATER)
        )
        await wait_until_blocked(app_engine, names, 1)
        # the archive is waiting on the lock: a reader neither waits nor sees uncommitted state
        before = await asyncio.wait_for(reader.resolve_executable(agent.agent_id, None), 2)
        assert before.version.status is S.PUBLISHED
        holder.release()
    await archiving

    with pytest.raises(AgentNotExecutableError):  # a new resolution follows the M2 rules
        await reader.resolve_executable(agent.agent_id, None)
    # the earlier resolution is an immutable value: still the published version it was
    assert before.version.status is S.PUBLISHED
    assert before.version.config.display_name == "V1"
    assert not before.agent.is_archived


async def test_resolution_falls_back_to_the_next_published_version_after_archival(
    instances: Instances,
) -> None:
    repo = instances.new("fallback")
    agent = await seed_published(repo)
    draft = await repo.create_draft(
        agent.agent_id, make_config("Two"), version_id=uuid4(),
        expected_agent_revision=agent.revision, now=LATER,
    )  # fmt: skip
    await repo.publish_version(agent.agent_id, 2, expected_revision=draft.revision, now=LATER)
    resolved_v2 = await repo.resolve_executable(agent.agent_id, None)
    await repo.archive_version(agent.agent_id, 2, expected_revision=2, now=LATER)
    assert resolved_v2.version.number == 2  # the earlier resolution is unchanged
    assert (await repo.resolve_executable(agent.agent_id, None)).version.number == 1


async def test_two_instances_racing_for_draft_numbers_and_keys(
    instances: Instances, names: tuple[str, str]
) -> None:
    a, b = instances.new(names[0]), instances.new(names[1])
    agent = await seed_published(a)
    results = await asyncio.gather(
        *(
            repo.create_draft(
                agent.agent_id,
                make_config(f"C{i}"),
                version_id=uuid4(),
                expected_agent_revision=agent.revision,
                now=LATER,
            )
            for i in range(15)
            for repo in (a, b)
        ),
        return_exceptions=True,
    )
    assert sum(not isinstance(r, BaseException) for r in results) == 1
    assert all(isinstance(r, VersionConflictError) for r in results if isinstance(r, BaseException))
    assert [v.number for v in (await stored(a, agent.agent_id)).versions] == [1, 2]

    pairs = [make_agent("shared-key") for _ in range(10)]
    outcomes = await asyncio.gather(
        *(repo.add_agent(p, make_version(p, 1)) for p in pairs for repo in (a, b)),
        return_exceptions=True,
    )
    assert sum(not isinstance(r, BaseException) for r in outcomes) == 1


# --- rollback: nothing is half applied ---------------------------------------------------------


def inject(database: PostgresDatabase, statement_prefix: str, error: Exception) -> object:
    """Fail the first statement starting with ``statement_prefix``. Returns the listener."""
    fired: list[int] = []

    def listener(conn, cursor, statement, parameters, context, executemany):  # type: ignore[no-untyped-def]
        if statement.startswith(statement_prefix) and not fired:
            fired.append(1)
            raise error

    event.listen(database.engine.sync_engine, "before_cursor_execute", listener)
    return listener


async def test_failure_after_version_insert_rolls_back_allocation_and_revision(
    instances: Instances, pg_config: PostgresConfig, clean_tables: None
) -> None:
    repo = instances.new("inject-create")
    agent = await seed_published(repo)
    inject(instances.databases[-1], "UPDATE run_core.agents", RuntimeError("injected"))
    with pytest.raises(RuntimeError, match="injected"):
        await repo.create_draft(
            agent.agent_id, make_config("Doomed"), version_id=uuid4(),
            expected_agent_revision=agent.revision, now=LATER,
        )  # fmt: skip
    snapshot = await stored(repo, agent.agent_id)
    assert snapshot.agent == agent  # revision, last_version_number and updated_at unchanged
    assert [v.number for v in snapshot.versions] == [1]
    # the number was not consumed: the next allocation gets 2
    retry = await repo.create_draft(
        agent.agent_id, make_config("Fine"), version_id=uuid4(),
        expected_agent_revision=agent.revision, now=LATER,
    )  # fmt: skip
    assert retry.number == 2


@pytest.mark.parametrize("operation", ["publish", "archive_version", "archive_agent"])
async def test_failure_after_the_version_update_rolls_back_everything(
    instances: Instances, operation: str
) -> None:
    repo = instances.new("inject-transition")
    agent, v1 = await seed(repo)
    before = await stored(repo, agent.agent_id)
    inject(instances.databases[-1], "UPDATE run_core.agents", RuntimeError("injected"))
    calls = {
        "publish": lambda: repo.publish_version(
            agent.agent_id, 1, expected_revision=v1.revision, now=LATER
        ),
        "archive_version": lambda: repo.archive_version(
            agent.agent_id, 1, expected_revision=v1.revision, now=LATER
        ),
        "archive_agent": lambda: repo.archive_agent(
            agent.agent_id, expected_agent_revision=agent.revision, now=LATER
        ),
    }
    with pytest.raises(RuntimeError, match="injected"):
        await calls[operation]()
    assert await stored(repo, agent.agent_id) == before


async def test_failure_after_the_agent_insert_leaves_no_agent_behind(
    instances: Instances,
) -> None:
    repo = instances.new("inject-add")
    agent = make_agent("half-written", last_version_number=1)
    inject(instances.databases[-1], "INSERT INTO run_core.agent_versions", RuntimeError("injected"))
    with pytest.raises(RuntimeError, match="injected"):
        await repo.add_agent(agent, make_version(agent, 1))
    assert await repo.get_snapshot(agent.agent_id) is None
    await repo.add_agent(agent, make_version(agent, 1))  # the key was not consumed


# --- the agreed error distinctions --------------------------------------------------------------


class _Driver(Exception):
    def __init__(self, sqlstate: str | None) -> None:
        super().__init__("host=10.9.8.7 password=Sup3rS3cret")
        self.sqlstate = sqlstate


@pytest.mark.parametrize(
    ("sqlstate", "expected"),
    [
        ("40001", TransactionAbortedError),
        ("40P01", TransactionAbortedError),
        ("55P03", PersistenceUnavailableError),
        ("42501", PersistenceError),
    ],
)
async def test_injected_database_errors_surface_as_the_agreed_domain_errors(
    instances: Instances, caplog: pytest.LogCaptureFixture, sqlstate: str, expected: type[Exception]
) -> None:
    repo = instances.new("inject-state")
    agent, v1 = await seed(repo)
    boom = OperationalError("UPDATE secret SET x = :p", {"p": "Sup3rS3cret"}, _Driver(sqlstate))
    inject(instances.databases[-1], "UPDATE run_core.agent_versions", boom)
    with caplog.at_level(logging.DEBUG), pytest.raises(expected) as excinfo:
        await repo.publish_version(agent.agent_id, 1, expected_revision=v1.revision, now=LATER)
    assert type(excinfo.value) is expected
    assert excinfo.value.__cause__ is None
    surfaced = f"{excinfo.value!s} {excinfo.value!r} {caplog.text}"
    assert "Sup3rS3cret" not in surfaced
    assert "10.9.8.7" not in surfaced
    assert "UPDATE secret" not in surfaced
    assert (await stored(repo, agent.agent_id)).versions[0].status is S.DRAFT  # nothing applied


async def test_stale_client_revision_is_a_version_conflict_not_an_abort(
    instances: Instances,
) -> None:
    repo = instances.new("stale")
    agent, v1 = await seed(repo)
    with pytest.raises(VersionConflictError) as excinfo:
        await repo.publish_version(agent.agent_id, 1, expected_revision=v1.revision + 1, now=LATER)
    assert type(excinfo.value) is VersionConflictError


async def test_a_real_deadlock_is_reported_as_an_aborted_transaction(
    instances: Instances, pg_config: PostgresConfig, clean_tables: None
) -> None:
    """Two transactions lock two agents in opposite order: PostgreSQL aborts one (40P01)."""
    patient = replace(pg_config, lock_timeout_ms=8000, statement_timeout_ms=10_000,
                      idle_in_transaction_timeout_ms=20_000, application_name="deadlock")  # fmt: skip
    first_db, second_db = PostgresDatabase(patient), PostgresDatabase(patient)
    repo = PostgresAgentRepository(first_db)
    a1, _ = await seed(repo, "dead-a")
    a2, _ = await seed(repo, "dead-b")
    barrier = asyncio.Barrier(2)
    lock = "SELECT 1 FROM run_core.agents WHERE agent_id = :id FOR UPDATE"

    async def crosswise(db: PostgresDatabase, mine: UUID, theirs: UUID) -> str:
        async with db.write_tx() as session:
            await session.execute(text(lock), {"id": mine})
            await barrier.wait()
            await session.execute(text(lock), {"id": theirs})
        return "committed"

    try:
        results = await asyncio.gather(
            crosswise(first_db, a1.agent_id, a2.agent_id),
            crosswise(second_db, a2.agent_id, a1.agent_id),
            return_exceptions=True,
        )
    finally:
        await first_db.aclose()
        await second_db.aclose()
    assert sorted(type(r).__name__ for r in results) == ["TransactionAbortedError", "str"]


async def test_connection_lost_during_commit_has_an_unknown_outcome(
    instances: Instances, app_engine: Engine, clean_tables: None
) -> None:
    repo = instances.new("unknown-outcome")
    database = instances.databases[-1]
    agent_id = uuid4()

    async def write_then_lose_the_connection() -> None:
        async with database.write_tx() as session:
            await session.execute(
                text(
                    "INSERT INTO run_core.agents (agent_id, key, runtime_type, role, revision, "
                    "last_version_number, created_at, updated_at) VALUES (:i, 'maybe-saved', "
                    "'mock', 'standalone', 1, 1, now(), now())"
                ),
                {"i": agent_id},
            )
            pid = (await session.execute(text("SELECT pg_backend_pid()"))).scalar_one()
            with app_engine.connect() as other:  # the server connection dies before COMMIT
                other.execute(text("SELECT pg_terminate_backend(:p)"), {"p": pid})

    with pytest.raises(CommitOutcomeUnknownError) as excinfo:
        await write_then_lose_the_connection()
    assert type(excinfo.value) is CommitOutcomeUnknownError
    assert excinfo.value.__cause__ is None
    assert await repo.get_snapshot(agent_id) is None  # here the server had rolled it back


async def test_lock_and_statement_timeouts_are_unavailable_not_internal(
    instances: Instances, app_engine: Engine, names: tuple[str, str]
) -> None:
    repo = instances.new(names[0], lock_timeout_ms=300, statement_timeout_ms=2000,
                         idle_in_transaction_timeout_ms=5000)  # fmt: skip
    agent, v1 = await seed(repo)
    with AgentLockHolder(app_engine, agent.agent_id), pytest.raises(PersistenceUnavailableError):
        await repo.publish_version(agent.agent_id, 1, expected_revision=v1.revision, now=LATER)
    assert (await stored(repo, agent.agent_id)).versions[0].status is S.DRAFT
    quick = instances.new("slow-statement", statement_timeout_ms=200, lock_timeout_ms=100,
                          idle_in_transaction_timeout_ms=5000)  # fmt: skip
    with pytest.raises(PersistenceUnavailableError):
        async with instances.databases[-1].read_tx() as session:
            await session.execute(text("SELECT pg_sleep(3)"))
    assert quick is not None


async def test_unreachable_or_unauthenticated_database_leaks_nothing(
    pg_config: PostgresConfig, caplog: pytest.LogCaptureFixture
) -> None:
    wrong_password = PostgresDatabase(replace(pg_config, password=pg_config.password + "x"))
    closed_port = PostgresDatabase(replace(pg_config, port=1, connect_timeout_seconds=1))
    try:
        for database in (wrong_password, closed_port):
            with caplog.at_level(logging.DEBUG), pytest.raises(PersistenceUnavailableError) as e:
                await PostgresAgentRepository(database).get_snapshot(uuid4())
            surfaced = f"{e.value!s} {e.value!r} {e.value.details} {e.value.__cause__}"
            for secret in (pg_config.password, pg_config.host, pg_config.user, pg_config.database):
                assert secret not in surfaced
                assert secret not in caplog.text
            assert "psycopg" not in surfaced.lower()
    finally:
        await wrong_password.aclose()
        await closed_port.aclose()


# --- cancellation and the pool ------------------------------------------------------------------


async def test_cancellation_during_lock_contention_releases_the_connection(
    instances: Instances, app_engine: Engine
) -> None:
    repo = instances.new("cancel-me")
    database = instances.databases[-1]
    agent, v1 = await seed(repo)
    pool = database.engine.sync_engine.pool
    with AgentLockHolder(app_engine, agent.agent_id) as holder:
        task = asyncio.ensure_future(
            repo.publish_version(agent.agent_id, 1, expected_revision=v1.revision, now=LATER)
        )
        await wait_until_blocked(app_engine, ["cancel-me"], 1)
        assert pool.checkedout() == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await wait_until(lambda: pool.checkedout() == 0)  # connection released, not leaked
        await wait_until(  # and the server session is gone, so nothing waits on the lock any more
            lambda: _sessions(app_engine, "cancel-me") == 0
        )
        holder.release()
    # the pool is usable and the cancelled write left no trace
    assert (await stored(repo, agent.agent_id)).versions[0].status is S.DRAFT
    results = await asyncio.gather(*(repo.get_snapshot(agent.agent_id) for _ in range(12)))
    assert all(r is not None for r in results)
    published = await repo.publish_version(
        agent.agent_id, 1, expected_revision=v1.revision, now=LATER
    )
    assert published.status is S.PUBLISHED
    assert pool.checkedout() == 0


def _sessions(engine: Engine, name: str) -> int:
    with engine.connect() as connection:
        return int(
            connection.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity WHERE application_name = :n "
                    "AND pid <> pg_backend_pid()"
                ),
                {"n": name},
            ).scalar_one()
        )


async def test_cancelling_many_blocked_operations_leaves_the_pool_healthy(
    instances: Instances, app_engine: Engine
) -> None:
    repo = instances.new("cancel-many", pool_size=3, max_overflow=2)
    database = instances.databases[-1]
    agent, _ = await seed(repo)
    with AgentLockHolder(app_engine, agent.agent_id) as holder:
        tasks = [asyncio.ensure_future(repo.get_snapshot(agent.agent_id)) for _ in range(3)]
        writers = [
            asyncio.ensure_future(
                repo.create_draft(
                    agent.agent_id,
                    make_config(),
                    version_id=uuid4(),
                    expected_agent_revision=agent.revision,
                    now=LATER,
                )
            )
            for _ in range(4)
        ]
        await wait_until_blocked(app_engine, ["cancel-many"], 2)
        for task in writers:
            task.cancel()
        await asyncio.gather(*writers, return_exceptions=True)
        holder.release()
    await asyncio.gather(*tasks)
    pool = database.engine.sync_engine.pool
    await wait_until(lambda: pool.checkedout() == 0)
    assert (await repo.get_snapshot(agent.agent_id)) is not None


async def test_pool_exhaustion_is_unavailable_and_recovers(instances: Instances) -> None:
    repo = instances.new("tiny-pool", pool_size=1, max_overflow=0, pool_timeout_seconds=0.3)
    database = instances.databases[-1]
    agent, _ = await seed(repo)
    async with database.read_tx() as session:
        await session.execute(text("SELECT 1"))  # holds the only connection
        with pytest.raises(PersistenceUnavailableError):
            await repo.get_snapshot(agent.agent_id)
    assert (await repo.get_snapshot(agent.agent_id)) is not None  # recovered once it was returned


async def test_a_server_side_disconnect_is_survived_by_pre_ping(
    instances: Instances, app_engine: Engine
) -> None:
    repo = instances.new("pre-ping", pool_size=1, max_overflow=0)
    agent, _ = await seed(repo)
    assert await repo.get_snapshot(agent.agent_id) is not None  # the pool now has a connection
    with app_engine.connect() as other:
        other.execute(
            text(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE application_name = 'pre-ping' AND pid <> pg_backend_pid()"
            )
        )
    assert await repo.get_snapshot(agent.agent_id) is not None  # replaced transparently


# --- storage fidelity ---------------------------------------------------------------------------


async def test_json_configuration_round_trips_equal(instances: Instances) -> None:
    repo = instances.new("json")
    agent = make_agent("json-agent", last_version_number=1)
    tricky = {
        "unicode ключ ✓": {"nested": [1, 2.5, -0.0, 1e20, 0.1, 12345678901234567890, True, None]},
        "quotes": 'a "b" \\ c \n tab\t \u2028',
        "empty": {"o": {}, "a": []},
        "deep": [[[[{"x": [1, [2, [3]]]}]]]],
        "keys": {"z": 1, "a": 2, "aa": 3, "b": 4},
    }
    config = make_config(
        "JSON ✓",
        description="ünï",
        runtime_config=tricky,
        execution=ExecutionConfig(timeout_seconds=2.5),
    )
    version = replace(make_version(agent, 1), config=config)
    await repo.add_agent(agent, version)
    snapshot = await stored(repo, agent.agent_id)
    assert snapshot.versions == (version,)
    assert snapshot.versions[0].config.execution.timeout_seconds == 2.5
    updated = await repo.update_draft(
        agent.agent_id, 1, make_config("Again", runtime_config=tricky),
        expected_revision=version.revision, now=LATER,
    )  # fmt: skip
    assert (await stored(repo, agent.agent_id)).versions[0] == updated


async def test_values_postgres_cannot_store_are_rejected_before_any_query() -> None:
    with pytest.raises(InvalidAgentConfigurationError):
        make_config("nul\x00name")
    with pytest.raises(InvalidAgentConfigurationError):
        make_config(runtime_config={"k": "v\x00"})


async def test_a_configuration_from_a_newer_release_is_refused(
    instances: Instances,
    owner_connection,
    clean_tables: None,  # type: ignore[no-untyped-def]
) -> None:
    repo = instances.new("newer-schema")
    agent, _ = await seed(repo)
    owner_connection.execute(
        text("UPDATE run_core.agent_versions SET config_schema_version = 99 WHERE agent_id = :a"),
        {"a": agent.agent_id},
    )
    owner_connection.commit()
    with pytest.raises(PersistenceError):
        await repo.get_snapshot(agent.agent_id)
    owner_connection.execute(
        text("UPDATE run_core.agent_versions SET config_schema_version = 1, "
             "config = jsonb_set(config, '{execution}', '\"broken\"') WHERE agent_id = :a"),
        {"a": agent.agent_id},
    )  # fmt: skip
    owner_connection.commit()
    with pytest.raises(PersistenceError):  # unreadable stored data never becomes a domain object
        await repo.get_snapshot(agent.agent_id)


async def test_folded_text_is_rederived_on_every_write(
    instances: Instances,
    owner_connection,
    clean_tables: None,  # type: ignore[no-untyped-def]
) -> None:
    repo = instances.new("folded")
    agent, v1 = await seed(repo)
    await repo.update_draft(
        agent.agent_id, 1, make_config("Straße", description="ÉCOLE"),
        expected_revision=v1.revision, now=LATER,
    )  # fmt: skip
    row = owner_connection.execute(
        text("SELECT display_name_folded, description_folded FROM run_core.agent_versions "
             "WHERE agent_id = :a"),
        {"a": agent.agent_id},
    ).one()  # fmt: skip
    assert tuple(row) == ("strasse", "école")
