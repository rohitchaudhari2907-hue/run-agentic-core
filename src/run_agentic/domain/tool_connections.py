"""Operator-owned outbound connections for tools (ADR-0019).

A connection is named by a tool version and defined only by the operator. Its address and
credential are kept out of ``repr`` so they cannot reach a log or an error by accident.
"""

import re
from dataclasses import dataclass, field
from typing import Final

from run_agentic.domain.tools import ToolKind

CONNECTION_NAME_PATTERN: Final = re.compile(r"^[a-z][a-z0-9-]{1,62}$")


@dataclass(frozen=True, slots=True)
class ToolConnection:
    name: str
    kind: ToolKind
    base_url: str = field(repr=False)
    auth_header: str | None = field(default=None, repr=False)
    auth_value: str | None = field(default=None, repr=False)
    usable: bool = True
    """``False`` when the connection needs a secret that the environment does not provide."""
