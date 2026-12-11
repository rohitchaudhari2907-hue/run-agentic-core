"""One definition of "this example file contains a secret", shared by the example-file tests.

A variable counts as a secret field when its name contains ``api_key``, ``secret``, ``token`` or
``password`` and it has a value. Example files may only carry empty placeholders for those.
Connection URLs with embedded credentials are refused as well.

``NON_SECRET_NAMES`` lists the exact variables that match the name pattern but are not
credentials. Entries are full, case-sensitive names: a similarly named variable is *not* exempt.
"""

import re
from typing import Final

SECRET_FIELD: Final = re.compile(
    r"(?im)^(?P<name>\w*(?:api[_-]?key|secret|token|password)\w*)[ \t]*=[ \t]*\S+"
)
DSN_WITH_CREDENTIALS: Final = re.compile(r"postgres(ql)?(\+\w+)?://\S*:\S*@")

NON_SECRET_NAMES: Final = frozenset({"RUN_AGENTIC_LLM_MAX_OUTPUT_TOKENS"})
"""A count of output tokens (an integer limit), not a credential."""


def secret_field_names(text: str) -> list[str]:
    """Names (never values) of populated secret-like variables, minus the exact exemptions."""
    names = {m.group("name") for m in SECRET_FIELD.finditer(text)}
    return sorted(names - NON_SECRET_NAMES)


def has_credential_url(text: str) -> bool:
    return DSN_WITH_CREDENTIALS.search(text) is not None
