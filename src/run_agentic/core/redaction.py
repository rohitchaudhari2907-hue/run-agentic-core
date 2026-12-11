"""Secret redaction for log output (defence in depth: secrets must not be logged at all).

A secret can reach a log line through an exception message, a driver error or a URL, in forms
that differ from the raw value: JSON-escaped, URL-quoted or ``repr``-escaped. :class:`Redactor`
masks every one of those forms.
"""

import json
from collections.abc import Iterable
from urllib.parse import quote, quote_plus

REDACTED = "[REDACTED]"


def _encodings(secret: str) -> set[str]:
    return {
        secret,
        json.dumps(secret)[1:-1],
        json.dumps(secret, ensure_ascii=False)[1:-1],
        quote(secret, safe=""),
        quote_plus(secret),
        repr(secret)[1:-1],
    }


class Redactor:
    """Replaces known secret values (and their common encodings) in text."""

    def __init__(self, secrets: Iterable[str]) -> None:
        forms: set[str] = set()
        for secret in secrets:
            if secret:  # an empty secret would match everywhere
                forms |= _encodings(secret)
        # Longest first, so a secret that contains another one is masked as a whole.
        self._forms: tuple[str, ...] = tuple(sorted((f for f in forms if f), key=len, reverse=True))

    def __bool__(self) -> bool:
        return bool(self._forms)

    def apply(self, text: str) -> str:
        for form in self._forms:
            text = text.replace(form, REDACTED)
        return text
