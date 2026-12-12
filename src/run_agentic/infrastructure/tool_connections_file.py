"""Loads ``RUN_AGENTIC_TOOLS_CONNECTIONS_FILE`` once at startup (ADR-0019).

Errors name the entry number and the rule, never file content. A missing secret does not stop the
server: that connection is loaded as unusable.
"""

import json
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit

from run_agentic.domain.tool_connections import CONNECTION_NAME_PATTERN, ToolConnection
from run_agentic.domain.tools import ToolKind

_MAX_FILE_BYTES: Final = 65_536
_LOOPBACK: Final = frozenset({"127.0.0.1", "localhost", "::1"})
_HEADER_NAME: Final = re.compile(r"^[A-Za-z][A-Za-z0-9-]{0,63}$")
_ENV_NAME: Final = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_HEADER_TEXT: Final = re.compile(r"^[\x20-\x7e]*$")  # printable ASCII: no header injection
_RESERVED_HEADERS: Final = frozenset(
    {"host", "content-length", "transfer-encoding", "connection", "upgrade", "cookie"}
)
_URL_FIELD: Final = {ToolKind.REST: "base_url", ToolKind.MCP: "url"}


class ToolConnectionsError(Exception):
    """The connections file cannot be used. The message never quotes the file."""


def load_tool_connections(
    path: Path, *, production: bool, environ: Mapping[str, str] | None = None
) -> dict[str, ToolConnection]:
    environment = os.environ if environ is None else environ
    try:
        with path.open("rb") as handle:
            raw = handle.read(_MAX_FILE_BYTES + 1)
        if len(raw) > _MAX_FILE_BYTES:
            msg = "the file is too large"
            raise ToolConnectionsError(msg)
        document = json.loads(raw.decode("utf-8"))
    except OSError:
        msg = "the file cannot be read"
        raise ToolConnectionsError(msg) from None
    except (ValueError, RecursionError):
        msg = "the file is not valid UTF-8 JSON"
        raise ToolConnectionsError(msg) from None
    entries = document.get("connections") if isinstance(document, dict) else None
    if not isinstance(entries, list) or set(document) != {"connections"}:
        msg = "expected exactly a 'connections' list"
        raise ToolConnectionsError(msg)
    result: dict[str, ToolConnection] = {}
    for index, entry in enumerate(entries):
        try:
            connection = _connection(entry, production, environment)
            if connection.name in result:
                msg = "the name is used twice"
                raise ToolConnectionsError(msg)
        except ToolConnectionsError as error:
            msg = f"connection {index}: {error}"
            raise ToolConnectionsError(msg) from None
        result[connection.name] = connection
    return result


def _connection(entry: Any, production: bool, environ: Mapping[str, str]) -> ToolConnection:
    if not isinstance(entry, dict) or entry.get("kind") not in ("rest", "mcp"):
        msg = "kind must be 'rest' or 'mcp'"
        raise ToolConnectionsError(msg)
    kind = ToolKind(entry["kind"])
    url_field = _URL_FIELD[kind]
    required = {"name", "kind", url_field}
    if not required <= set(entry) <= required | {"auth"}:
        msg = f"expected name, kind, {url_field} and optionally auth"
        raise ToolConnectionsError(msg)
    name = entry["name"]
    if not isinstance(name, str) or not CONNECTION_NAME_PATTERN.fullmatch(name):
        msg = "invalid name"
        raise ToolConnectionsError(msg)
    url = _checked_url(entry[url_field], production)
    if entry.get("auth") is None:
        return ToolConnection(name, kind, url)
    header, secret_env, prefix = _checked_auth(entry["auth"])
    secret = environ.get(secret_env, "")
    usable = bool(secret.strip()) and _HEADER_TEXT.fullmatch(secret) is not None
    return ToolConnection(
        name,
        kind,
        url,
        auth_header=header,
        auth_value=prefix + secret if usable else None,
        usable=usable,
    )


def _checked_auth(auth: Any) -> tuple[str, str, str]:
    allowed = {"header", "secret_env", "prefix"}
    if not isinstance(auth, dict) or not {"header", "secret_env"} <= set(auth) <= allowed:
        msg = "auth needs header and secret_env, optionally prefix"
        raise ToolConnectionsError(msg)
    header, secret_env, prefix = auth["header"], auth["secret_env"], auth.get("prefix", "")
    if (
        not isinstance(header, str)
        or not _HEADER_NAME.fullmatch(header)
        or header.lower() in _RESERVED_HEADERS
    ):
        msg = "invalid auth header name"
        raise ToolConnectionsError(msg)
    if not isinstance(secret_env, str) or not _ENV_NAME.fullmatch(secret_env):
        msg = "secret_env must be an environment variable name"
        raise ToolConnectionsError(msg)
    if not isinstance(prefix, str) or not _HEADER_TEXT.fullmatch(prefix):
        msg = "invalid auth prefix"
        raise ToolConnectionsError(msg)
    return header, secret_env, prefix


def _checked_url(value: Any, production: bool) -> str:
    invalid = "the URL must be http(s) with a host and no credentials, query or fragment"
    if not isinstance(value, str) or not _HEADER_TEXT.fullmatch(value):
        raise ToolConnectionsError(invalid)
    try:
        parts = urlsplit(value)
        _ = parts.port  # raises for a port that is not a number in range
    except ValueError:
        raise ToolConnectionsError(invalid) from None
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or "@" in parts.netloc
        or any(character in value for character in " ?#\\%")
        or any(segment in (".", "..") for segment in parts.path.split("/"))
    ):
        raise ToolConnectionsError(invalid)
    if parts.scheme == "http" and (production or parts.hostname not in _LOOPBACK):
        msg = "http is allowed only for loopback hosts outside production"
        raise ToolConnectionsError(msg)
    return value.rstrip("/")
