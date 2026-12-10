"""Configurable validation limits shared by schema compilation and execution."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class SchemaLimits:
    """Structural limits for agent input/output JSON Schemas."""

    max_bytes: int = 32_768
    max_nodes: int = 256
    max_depth: int = 12
    max_combinator_depth: int = 3
    max_combinator_branches: int = 8


@dataclass(frozen=True, slots=True)
class PayloadLimits:
    """Limits for execution inputs and outputs.

    ``max_validation_work`` bounds ``schema nodes x payload nodes``, a *heuristic* estimate of
    validation effort. It reduces, but does not guarantee, bounded validation time: validation is
    synchronous CPU work that ``asyncio`` timeouts cannot interrupt (see ADR-0009).
    """

    max_bytes: int = 65_536
    max_depth: int = 32
    max_nodes: int = 5_000
    max_validation_work: int = 200_000
