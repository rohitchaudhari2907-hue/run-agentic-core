"""Pure logic of the startup checks and the launcher. Fakes only: no database, no server."""

import asyncio
from typing import Any

import pytest

from run_agentic import cli
from run_agentic.infrastructure.postgres import startup
from run_agentic.loops import selector_loop_factory


class _Orig(Exception):
    def __init__(self, sqlstate: str | None, message: str = "x") -> None:
        super().__init__(message)
        self.sqlstate = sqlstate


class _Driver(Exception):
    def __init__(self, orig: Exception) -> None:
        super().__init__("wrapped")
        self.orig = orig


@pytest.mark.parametrize(
    ("revisions", "reason"),
    [
        ([], "DATABASE_SCHEMA_MISSING"),
        (["0006"], None),
        (["0005"], "DATABASE_SCHEMA_INCOMPATIBLE"),  # an M6 Phase 5 schema: migrate first
        (["0004"], "DATABASE_SCHEMA_INCOMPATIBLE"),  # an M6 Phase 4 schema: migrate first
        (["0003"], "DATABASE_SCHEMA_INCOMPATIBLE"),  # an M5 schema: migrate first, never auto
        (["0002"], "DATABASE_SCHEMA_INCOMPATIBLE"),  # an M4 schema: migrate first, never auto
        (["0001"], "DATABASE_SCHEMA_INCOMPATIBLE"),
        (["0000"], "DATABASE_SCHEMA_INCOMPATIBLE"),
        (["0007"], "DATABASE_SCHEMA_INCOMPATIBLE"),  # written by a newer release
        (["0002", "0003"], "DATABASE_SCHEMA_INCOMPATIBLE"),  # branched history
    ],
)
def test_schema_revision_must_match_exactly(revisions: list[str], reason: str | None) -> None:
    assert startup.classify_revisions(revisions) == reason


@pytest.mark.parametrize(
    ("flags", "refused"),
    [
        ((False,) * 7, False),
        ((True, False, False, False, False, False, False), True),  # superuser
        ((False, True, False, False, False, False, False), True),  # createdb
        ((False, False, True, False, False, False, False), True),  # createrole
        ((False, False, False, True, False, False, False), True),  # replication
        ((False, False, False, False, True, False, False), True),  # bypassrls
        ((False, False, False, False, False, True, False), True),  # CREATE on the database
        ((False, False, False, False, False, False, True), True),  # CREATE on public
    ],
)
def test_any_schema_or_cluster_power_is_refused(flags: tuple[bool, ...], refused: bool) -> None:
    assert startup.is_over_privileged(flags) is refused


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (_Driver(_Orig("28P01")), "DATABASE_AUTH_FAILED"),
        (_Driver(_Orig("28000")), "DATABASE_AUTH_FAILED"),
        (_Driver(_Orig(None, "FATAL: password authentication failed")), "DATABASE_AUTH_FAILED"),
        (_Driver(_Orig("08006")), "DATABASE_UNAVAILABLE"),
        (_Driver(_Orig(None, "connection refused")), "DATABASE_UNAVAILABLE"),
        (OSError("boom"), "DATABASE_UNAVAILABLE"),
    ],
)
def test_connection_failures_map_to_a_fixed_reason(error: BaseException, reason: str) -> None:
    assert startup.classify_connection_failure(error) == reason


def test_the_selector_loop_factory_returns_a_selector_loop() -> None:
    loop = selector_loop_factory()
    try:
        assert isinstance(loop, asyncio.SelectorEventLoop)
    finally:
        loop.close()


def test_serve_runs_uvicorn_with_the_app_factory_and_the_selector_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    import uvicorn

    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: calls.append((a, k)))
    assert cli.main(["serve", "--port", "8123"]) == 0
    assert calls == [
        (
            ("run_agentic.main:create_app",),
            {
                "factory": True,
                "host": "127.0.0.1",
                "port": 8123,
                "loop": "run_agentic.loops:selector_loop_factory",
            },
        )
    ]
