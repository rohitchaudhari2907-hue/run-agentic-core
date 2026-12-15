"""Operator command line.

    python -m run_agentic reconcile-executions [--dry-run] [--grace-seconds N]

``reconcile-executions`` marks executions that stayed RUNNING past their deadline plus the grace
period as INTERRUPTED. INTERRUPTED means **the outcome is unknown**; the agent is never replayed.
The command is repeatable and safe to run while the application is serving (and from several
places at once). It prints counts only - never inputs, outputs, hosts or credentials.

Memory mode keeps history inside the serving process, so a separate process has nothing to
reconcile there; PostgreSQL mode shares the history between processes. The command is independent
of the automatic reconciliation at application startup.

    python -m run_agentic serve [--host 127.0.0.1] [--port 8000]

``serve`` runs the application with uvicorn on a selector event loop (required by psycopg on
Windows, decision D1). Settings come from the environment and ``.env``.
"""

import argparse
import asyncio
import sys
from collections.abc import Coroutine, Sequence
from typing import Any

from run_agentic.api.container import PersistenceBundle, build_persistence
from run_agentic.application.execution_history import (
    ReconcileStaleExecutionsUseCase,
    ReconciliationReport,
)
from run_agentic.core.config import Settings
from run_agentic.domain.errors import RunAgenticError


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m run_agentic")
    commands = parser.add_subparsers(dest="command", required=True)
    reconcile = commands.add_parser(
        "reconcile-executions",
        help="Mark stale RUNNING executions INTERRUPTED (outcome unknown; never replayed).",
    )
    reconcile.add_argument(
        "--dry-run", action="store_true", help="Only count stale executions; change nothing."
    )
    reconcile.add_argument(
        "--grace-seconds",
        type=float,
        default=None,
        help="Seconds past the deadline before a record counts as stale "
        "(default: RUN_AGENTIC_EXECUTION_RECOVERY_GRACE_SECONDS).",
    )
    serve = commands.add_parser("serve", help="Run the HTTP API (selector event loop).")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    return parser


async def _reconcile(
    bundle: PersistenceBundle,
    use_case: ReconcileStaleExecutionsUseCase,
    *,
    dry_run: bool,
    grace_seconds: float | None,
) -> ReconciliationReport:
    try:
        return await use_case.run(dry_run=dry_run, grace_seconds=grace_seconds)
    finally:
        if bundle.aclose is not None:
            await bundle.aclose()


def _serve(host: str, port: int) -> int:
    import uvicorn

    uvicorn.run(
        "run_agentic.main:create_app",
        factory=True,
        host=host,
        port=port,
        loop="run_agentic.loops:selector_loop_factory",
    )
    return 0


def _run[T](coroutine: Coroutine[Any, Any, T]) -> T:
    # psycopg's async mode needs a selector loop on Windows (specification 003, section 3).
    factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    return asyncio.run(coroutine, loop_factory=factory)


def main(
    argv: Sequence[str] | None = None,
    *,
    settings: Settings | None = None,
    persistence: PersistenceBundle | None = None,
) -> int:
    args = _parser().parse_args(argv)
    if args.command == "serve":
        return _serve(args.host, args.port)
    try:
        settings = settings or Settings()
        bundle = persistence or build_persistence(settings)
        use_case = ReconcileStaleExecutionsUseCase(
            bundle.history,
            default_grace_seconds=settings.execution_recovery_grace_seconds,
            runs=bundle.runs,
        )
        report = _run(
            _reconcile(bundle, use_case, dry_run=args.dry_run, grace_seconds=args.grace_seconds)
        )
    except RunAgenticError as exc:
        print(f"error: {exc.code}: {exc.message}", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if report.dry_run:
        print(
            f"dry run: {report.stale} stale execution(s) older than {report.grace_seconds:g}s "
            "past their deadline would be marked interrupted."
        )
    else:
        print(
            f"marked {report.reconciled} stale execution(s) interrupted "
            f"(grace {report.grace_seconds:g}s). Outcome of those runs is unknown; none was re-run."
        )
        if report.expired_runs:
            print(
                f"expired {report.expired_runs} resumable run(s); their checkpoints were cleared."
            )
    return 0
