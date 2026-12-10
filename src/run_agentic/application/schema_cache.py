"""Bounded cache of compiled schemas for immutable, published versions only."""

from collections import OrderedDict
from collections.abc import Callable
from enum import StrEnum
from uuid import UUID

from run_agentic.application.ports import CompiledSchema


class SchemaKind(StrEnum):
    INPUT = "input"
    OUTPUT = "output"


class CompiledSchemaCache:
    """LRU cache keyed by ``(version_id, kind)``.

    Only published (immutable) versions may be cached: a draft's content changes between
    revisions, so draft schemas are always compiled fresh and never stored here. Input and output
    validators of one version are distinct entries.
    """

    def __init__(self, max_entries: int = 128) -> None:
        if max_entries < 1:
            msg = "max_entries must be at least 1."
            raise ValueError(msg)
        self._max_entries = max_entries
        self._entries: OrderedDict[tuple[UUID, SchemaKind], CompiledSchema] = OrderedDict()

    def get_or_compile(
        self, version_id: UUID, kind: SchemaKind, compile_schema: Callable[[], CompiledSchema]
    ) -> CompiledSchema:
        key = (version_id, kind)
        cached = self._entries.get(key)
        if cached is not None:
            self._entries.move_to_end(key)
            return cached
        compiled = compile_schema()
        self._entries[key] = compiled
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)
        return compiled

    def __len__(self) -> int:
        return len(self._entries)
