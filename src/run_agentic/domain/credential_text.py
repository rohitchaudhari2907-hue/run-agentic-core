"""Detection of credential-like text (defence in depth, standard library only).

Credentials belong in the server environment, never in agent, prompt or tool configuration or in
PostgreSQL. Configuration text that looks like one is refused. This is a heuristic, not a secret
scanner: it catches the common vendor formats.
"""

import re
from typing import Final

_CREDENTIAL_PATTERNS: Final = (
    re.compile(r"sk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bASIA[0-9A-Z]{16}\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/-]{20,}"),
)


def looks_like_credential(text: str) -> bool:
    return any(pattern.search(text) for pattern in _CREDENTIAL_PATTERNS)
