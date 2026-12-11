"""Spike app: does async PostgreSQL work on the event loop each server path creates?

Throwaway tooling for M3 decision D1 (see docs/specifications/003-postgresql-persistence.md).
It exposes ``GET /probe``, which opens one connection with psycopg directly and one through
SQLAlchemy's async engine and reports which event loop it ran on. Connection details come from
``SPIKE_*`` environment variables set by ``windows_event_loop_spike.py``; nothing secret is ever
returned or printed - only the loop class name and an outcome label.
"""

import asyncio
import os

import psycopg
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import create_async_engine

app = FastAPI()


def selector_loop_factory() -> asyncio.AbstractEventLoop:
    """Candidate mitigation, used as ``uvicorn --loop <this module>:selector_loop_factory``."""
    return asyncio.SelectorEventLoop()


def _connection() -> dict[str, object]:
    params: dict[str, object] = {
        "host": os.environ["SPIKE_HOST"],
        "port": int(os.environ["SPIKE_PORT"]),
        "dbname": os.environ["SPIKE_DBNAME"],
        "user": os.environ["SPIKE_USER"],
        "connect_timeout": 3,
    }
    if os.environ.get("SPIKE_PASSWORD"):
        params["password"] = os.environ["SPIKE_PASSWORD"]
    return params


async def _psycopg_probe() -> str:
    async with await psycopg.AsyncConnection.connect(**_connection()) as conn:  # type: ignore[arg-type]
        cursor = await conn.execute("select current_user")
        row = await cursor.fetchone()
        assert row is not None  # noqa: S101
        return str(row[0])


async def _sqlalchemy_probe() -> str:
    params = _connection()
    url = URL.create(
        "postgresql+psycopg",
        username=str(params["user"]),
        host=str(params["host"]),
        port=int(str(params["port"])),
        database=str(params["dbname"]),
    )
    connect_args = {"connect_timeout": 3}
    if "password" in params:
        connect_args["password"] = str(params["password"])  # never placed in the URL
    engine = create_async_engine(url, connect_args=connect_args)
    try:
        async with engine.connect() as conn:
            return str((await conn.execute(text("select current_user"))).scalar_one())
    finally:
        await engine.dispose()


async def probe() -> dict[str, str]:
    result = {"loop": type(asyncio.get_running_loop()).__name__}
    for name, check in (("psycopg", _psycopg_probe), ("sqlalchemy", _sqlalchemy_probe)):
        try:
            await check()
            result[name] = "ok"
        except Exception as exc:
            incompatible = "ProactorEventLoop" in str(exc)
            result[name] = "incompatible-loop" if incompatible else f"error:{type(exc).__name__}"
    return result


@app.get("/probe")
async def probe_endpoint() -> dict[str, str]:
    return await probe()
