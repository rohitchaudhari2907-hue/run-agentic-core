"""Where and as whom Alembic migrates (standard library only).

Built by the composition side (``MigrationSettings`` for operators, the test settings for the
disposable test database) and handed to ``migrations/env.py`` through
``alembic.config.Config.attributes``. The password is excluded from ``repr``/equality and is never
put in a URL.
"""

from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class MigrationTarget:
    host: str
    port: int
    database: str
    user: str
    password: str = field(repr=False, compare=False)
    owner_role: str = "run_agentic_owner"
    app_role: str = "run_agentic_app"
    sslmode: str = "prefer"
    sslrootcert: str | None = None
    lock_timeout_ms: int = 5000
    statement_timeout_ms: int = 60_000

    def __post_init__(self) -> None:
        problems = [
            name
            for name, ok in (
                ("host", bool(self.host)),
                ("port", 1 <= self.port <= 65535),
                ("database", bool(self.database)),
                ("user", bool(self.user)),
                ("password", bool(self.password)),
                ("owner_role", bool(self.owner_role)),
                ("app_role", bool(self.app_role)),
                ("roles_distinct", len({self.user, self.owner_role, self.app_role}) == 3),
            )
            if not ok
        ]
        if problems:
            msg = f"Invalid migration target: {', '.join(problems)}."
            raise ValueError(msg)
