"""The REST executor over a **mocked transport** (no sockets), and the operator's file and
binding rules. Real-socket behaviour is in ``tests/api/test_rest_tools_api.py``."""

import json
import sys
from pathlib import Path
from typing import Any

import httpx2
import pytest

from run_agentic.api.container import build_tool_connections
from run_agentic.application.ports import (
    ToolAnswerInvalid,
    ToolAnswerRejected,
    ToolNotDelivered,
)
from run_agentic.core.config import Settings
from run_agentic.domain.json_types import freeze_json_object
from run_agentic.domain.tool_connections import ToolConnection
from run_agentic.domain.tools import SideEffect, ToolConfig, ToolKind, binding_issues
from run_agentic.infrastructure.rest_tool_executor import HttpRestExecutor
from run_agentic.infrastructure.tool_connections_file import (
    ToolConnectionsError,
    load_tool_connections,
)

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"id": {"type": "string"}},
    "required": ["id"],
    "additionalProperties": False,
}


async def send(handler: Any, side_effect: SideEffect = SideEffect.READ) -> object:
    connection = ToolConnection("svc", ToolKind.REST, "https://example.test/api")
    executor = HttpRestExecutor({"svc": connection}, transport=httpx2.MockTransport(handler))
    config = ToolConfig(
        display_name="t",
        description="d",
        input_schema=SCHEMA,
        output_schema={"type": "object"},
        side_effect=side_effect,
        binding={"connection": "svc", "method": "DELETE", "path": "/items/{id}"},
    )
    call = executor.prepare(config, freeze_json_object({"id": "a b"}))
    try:
        return await call.send(timeout_seconds=5, max_result_bytes=50, may_send=lambda: True)
    finally:
        await executor.aclose()


def reply(status: int, content: bytes, **headers: str) -> httpx2.Response:
    # A stream, as a real transport gives: the executor reads and limits the raw bytes itself.
    return httpx2.Response(status, stream=httpx2.ByteStream(content), headers=headers)


def answering(status: int, content: bytes = b'{"ok": true}', **headers: str) -> Any:
    return lambda request: reply(status, content, **headers)


def raising(error: type[Exception]) -> Any:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise error("x", request=request)  # type: ignore[call-arg]

    return handler


async def test_the_request_stays_under_the_connection_base() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return reply(200, b'{"ok": true}')

    assert await send(handler) == {"ok": True}
    assert str(seen[0].url) == "https://example.test/api/items/a%20b"
    assert seen[0].method == "DELETE"
    assert "authorization" not in seen[0].headers


@pytest.mark.parametrize("error", [httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.PoolTimeout])
async def test_a_connection_that_was_never_made_is_not_delivered(error: type[Exception]) -> None:
    with pytest.raises(ToolNotDelivered):
        await send(raising(error))


@pytest.mark.parametrize(
    "error",
    [httpx2.ReadTimeout, httpx2.ReadError, httpx2.WriteError, httpx2.RemoteProtocolError],
)
async def test_any_other_transport_failure_proves_nothing(error: type[Exception]) -> None:
    with pytest.raises(error):  # the invoker reports whatever is not a signal as unknown
        await send(raising(error))


@pytest.mark.parametrize(
    ("status", "side_effect", "rejected"),
    [
        (400, SideEffect.WRITE, True),
        (409, SideEffect.WRITE, True),
        (408, SideEffect.WRITE, False),
        (303, SideEffect.WRITE, False),
        (502, SideEffect.WRITE, False),
        (408, SideEffect.READ, True),
        (502, SideEffect.NONE, True),
    ],
)
async def test_status_classification(status: int, side_effect: SideEffect, rejected: bool) -> None:
    with pytest.raises(ToolAnswerRejected if rejected else RuntimeError):
        await send(answering(status), side_effect)


@pytest.mark.parametrize(
    "answer",
    [
        answering(200, b""),
        answering(204, b""),
        answering(200, b"NaN"),
        answering(200, b"[" * 40),
        answering(200, b'"' + b"x" * 60 + b'"'),
        answering(200, b"\xff\xfe"),
    ],
    ids=["empty", "no-content", "nan", "unclosed", "too-big", "not-utf8"],
)
async def test_unusable_answers(answer: Any) -> None:
    with pytest.raises(ToolAnswerInvalid):
        await send(answer)


# --- the binding ---------------------------------------------------------------------------


def rest(path: str = "/items/{id}", method: str = "GET", connection: str = "svc") -> dict[str, str]:
    return {"connection": connection, "method": method, "path": path}


@pytest.mark.parametrize("path", ["/items/{id}", "/items/{id}/", "/v1.2/a_b~c/{id}"])
def test_acceptable_paths(path: str) -> None:
    assert not binding_issues(ToolKind.REST, rest(path), SCHEMA)


@pytest.mark.parametrize(
    "path",
    [
        "",
        "/",
        "items",
        "//evil.example/x",
        "https://evil.example/x",
        "/a/../b",
        "/a/./b",
        "/a?x=1",
        "/a#x",
        "/a%2e%2e/b",
        "/a\\b",
        "/a b",
        "/x{id}",
        "/{id}.json",
        "/{",
        "/a//b",
    ],
)
def test_paths_that_could_leave_the_connection_or_are_ambiguous(path: str) -> None:
    locations = [i.loc for i in binding_issues(ToolKind.REST, rest(path), SCHEMA)]
    assert ("binding", "path") in locations


@pytest.mark.parametrize(
    ("binding", "schema", "location"),
    [
        (rest() | {"url": "http://x"}, SCHEMA, ("binding",)),
        (rest(method="get"), SCHEMA, ("binding", "method")),
        (rest(connection="http://x"), SCHEMA, ("binding", "connection")),
        (rest("/items/{other}"), SCHEMA, ("binding", "path")),
        (rest(), SCHEMA | {"required": []}, ("binding", "path")),
        (rest(), SCHEMA | {"additionalProperties": True}, ("input_schema", "additionalProperties")),
        (
            rest(),
            SCHEMA | {"properties": {"id": {"type": "string"}, "tags": {"type": "array"}}},
            ("input_schema", "properties"),
        ),
    ],
)
def test_binding_and_argument_mapping_rules(
    binding: dict[str, str], schema: dict[str, Any], location: tuple[str, ...]
) -> None:
    assert location in [i.loc for i in binding_issues(ToolKind.REST, binding, schema)]


# --- the connections file -------------------------------------------------------------------


def load(tmp_path: Path, *entries: dict[str, Any], production: bool = False, **env: str) -> Any:
    path = tmp_path / "connections.json"
    path.write_text(json.dumps({"connections": list(entries)}), encoding="utf-8")
    return load_tool_connections(path, production=production, environ=env)


def entry(url: str = "http://127.0.0.1:8801", **extra: Any) -> dict[str, Any]:
    return {"name": "svc", "kind": "rest", "base_url": url} | extra


AUTH = {"header": "Authorization", "secret_env": "TOKEN", "prefix": "Bearer "}


def test_secrets_are_resolved_by_name_and_never_shown(tmp_path: Path) -> None:
    found = load(tmp_path, entry(auth=AUTH), TOKEN="s3cr3t-value")["svc"]
    assert (found.usable, found.auth_value) == (True, "Bearer s3cr3t-value")
    for hidden in ("s3cr3t-value", "127.0.0.1"):
        assert hidden not in repr(found)
    for env in ({}, {"TOKEN": "  "}, {"TOKEN": "a\r\nX-Injected: 1"}):
        assert load(tmp_path, entry(auth=AUTH), **env)["svc"].usable is False


@pytest.mark.parametrize(
    "bad",
    [
        entry("http://example.com"),
        entry("ftp://127.0.0.1"),
        entry("https://user:pass@example.com"),
        entry("https://example.com/a?b=1"),
        entry("https://example.com/a/../b"),
        entry("https://example.com:99999"),
        entry("https:///nohost"),
        entry(extra="x"),
        entry(kind="shell"),
        entry(name="Bad Name"),
        entry(auth={"header": "Host", "secret_env": "TOKEN"}),
        entry(auth={"header": "X-A", "value": "literal-secret"}),
        entry(auth=AUTH | {"prefix": "a\r\nb"}),
    ],
)
def test_bad_entries_stop_startup_without_quoting_the_file(
    tmp_path: Path, bad: dict[str, Any]
) -> None:
    with pytest.raises(ToolConnectionsError) as caught:
        load(tmp_path, bad)
    message = str(caught.value)
    assert message.startswith("connection 0:")
    for quoted in ("example.com", "literal-secret", "pass@"):
        assert quoted not in message


def test_production_requires_https_and_names_are_unique(tmp_path: Path) -> None:
    with pytest.raises(ToolConnectionsError, match="loopback"):
        load(tmp_path, entry(), production=True)
    assert load(tmp_path, entry("https://example.com"), production=True)
    with pytest.raises(ToolConnectionsError, match="twice"):
        load(tmp_path, entry(), entry())


def test_a_malformed_file_fails_with_the_setting_name_only(tmp_path: Path) -> None:
    path = tmp_path / "broken.json"
    path.write_text("{SECRET-CONTENT", encoding="utf-8")
    settings = Settings(_env_file=None, environment="test", tools_connections_file=path)
    with pytest.raises(ToolConnectionsError, match="TOOLS_CONNECTIONS_FILE") as caught:
        build_tool_connections(settings)
    assert "SECRET-CONTENT" not in str(caught.value)


def test_rest_connections_without_the_extra_stop_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "connections.json"
    path.write_text(json.dumps({"connections": [entry()]}), encoding="utf-8")
    # A None entry makes the import fail, as on an install without the HTTP client.
    monkeypatch.setitem(sys.modules, "run_agentic.infrastructure.rest_tool_executor", None)
    settings = Settings(_env_file=None, environment="test", tools_connections_file=path)
    with pytest.raises(ToolConnectionsError, match=r"run-agentic-core\[rest\]"):
        build_tool_connections(settings)
