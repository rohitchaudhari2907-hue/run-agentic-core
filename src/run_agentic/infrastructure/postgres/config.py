"""Connection configuration for the PostgreSQL adapters (standard library only).

``PostgresConfig`` is the infrastructure-side value object built from application settings at the
composition root. The password is a plain attribute (the driver needs it) but is excluded from
``repr``/``str``/equality/hashing, so logging or formatting a config can never reveal it. It is
never placed in a URL: the engine passes it to the driver as a separate connect argument.
"""

from dataclasses import dataclass, field
from typing import Final

_SSL_MODES: Final = frozenset({"disable", "allow", "prefer", "require", "verify-ca", "verify-full"})


@dataclass(frozen=True, slots=True)
class PostgresConfig:
    host: str
    port: int
    database: str
    user: str
    password: str = field(repr=False, compare=False)
    sslmode: str = "prefer"
    sslrootcert: str | None = None
    pool_size: int = 5
    max_overflow: int = 5
    pool_timeout_seconds: float = 10.0
    connect_timeout_seconds: int = 5
    pool_recycle_seconds: int = 1800
    pool_pre_ping: bool = True
    statement_timeout_ms: int = 5000
    lock_timeout_ms: int = 2000
    idle_in_transaction_timeout_ms: int = 10_000
    application_name: str = "run-agentic-core"

    def __post_init__(self) -> None:
        # Messages name the offending field only; they never contain values.
        problems = [
            name
            for name, ok in (
                ("host", bool(self.host)),
                ("port", 1 <= self.port <= 65535),
                ("database", bool(self.database)),
                ("user", bool(self.user)),
                ("application_name", bool(self.application_name)),
                ("password", bool(self.password)),
                ("sslmode", self.sslmode in _SSL_MODES),
                ("pool_size", self.pool_size >= 1),
                ("max_overflow", self.max_overflow >= 0),
                ("pool_timeout_seconds", self.pool_timeout_seconds > 0),
                ("connect_timeout_seconds", self.connect_timeout_seconds >= 1),
                ("pool_recycle_seconds", self.pool_recycle_seconds >= 1),
                ("statement_timeout_ms", self.statement_timeout_ms >= 1),
                ("lock_timeout_ms", 1 <= self.lock_timeout_ms < self.statement_timeout_ms),
                (
                    "idle_in_transaction_timeout_ms",
                    self.idle_in_transaction_timeout_ms >= self.statement_timeout_ms,
                ),
            )
            if not ok
        ]
        if problems:
            msg = f"Invalid PostgreSQL configuration: {', '.join(problems)}."
            raise ValueError(msg)
