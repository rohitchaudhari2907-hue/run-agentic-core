"""M6 spike: LangGraph versus a native ledger on one interrupted two-step workflow (ADR-0020).

Throwaway evidence code, not part of the framework. LangGraph is deliberately **not** a project
dependency: run this from a separate virtual environment, never from the project's ``.venv``::

    py -3.12 -m venv <scratch>\\lgvenv
    <scratch>\\lgvenv\\Scripts\\python -m pip install langgraph==1.3.3
    <scratch>\\lgvenv\\Scripts\\python -m pip install langgraph-checkpoint-sqlite==3.2.0
    <scratch>\\lgvenv\\Scripts\\python scripts\\spikes\\m6_langgraph_spike.py <empty scratch folder>

The workflow is ``lookup`` (a read) then ``record`` (a write). The "external target" is a file that
gets one line per call, so duplicate side effects can be counted. Crashes are real process kills
(``os._exit``). Checkpoints and the ledger are throwaway SQLite files in the given folder. No
model, provider, credential or project database is used, and non-loopback connections are refused.

The ``native`` engine is a small **prototype of the protocol proposed in specification 006**, not
existing RUN code. It shows what RUN would have to own, not that RUN already does.
"""

import contextlib
import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypedDict

SENTINEL = "SENTINEL-payload-7f3a"
CRASH_EXIT = 9
_real_connect = socket.socket.connect


def _refuse_remote(sock: socket.socket, address: Any) -> None:
    if isinstance(address, tuple) and address[0] not in ("127.0.0.1", "::1"):
        raise OSError(f"network disabled in this spike: {address[0]}")
    return _real_connect(sock, address)


socket.socket.connect = _refuse_remote  # type: ignore[method-assign]
os.environ.update(LANGSMITH_TRACING="false", LANGCHAIN_TRACING_V2="false")


class State(TypedDict, total=False):
    metric: str
    looked: str
    recorded: str


def call_target(folder: Path, step: str) -> None:
    with (folder / "target.log").open("a", encoding="utf-8") as handle:
        handle.write(f"{step}\n")


def calls(folder: Path) -> dict[str, int]:
    log = folder / "target.log"
    lines = log.read_text(encoding="utf-8").split() if log.exists() else []
    return {step: lines.count(step) for step in ("lookup", "record")}


def crash_if(point: str, crash: str) -> None:
    if point == crash:
        os._exit(CRASH_EXIT)


def lookup_handler(folder: Path) -> str:
    call_target(folder, "lookup")
    return "value-42"


def record_handler(folder: Path, crash: str) -> str:
    crash_if("before_write", crash)
    time.sleep(1.0)  # widens the window in which two resumers overlap
    call_target(folder, "record")
    crash_if("after_write", crash)
    return "stored"


# --- native ledger prototype ----------------------------------------------------------------------


class Ledger:
    def __init__(self, folder: Path) -> None:
        self.db = sqlite3.connect(folder / "ledger.sqlite", timeout=10, isolation_level=None)
        self.db.executescript(
            "CREATE TABLE IF NOT EXISTS run(run_id TEXT PRIMARY KEY, state TEXT, fence INTEGER);"
            "CREATE TABLE IF NOT EXISTS step(run_id TEXT, step TEXT, child_id TEXT, state TEXT,"
            " output TEXT, PRIMARY KEY(run_id, step));"
        )

    def start(self, run_id: str) -> None:
        self.db.execute("INSERT INTO run VALUES(?, 'running', 1)", (run_id,))

    def interrupt(self, run_id: str) -> None:
        """Stands in for reconciliation (deadline plus grace in the real design)."""
        self.db.execute("UPDATE run SET state='interrupted' WHERE run_id=?", (run_id,))

    def claim(self, run_id: str) -> int | str:
        """One atomic claim. Returns the new fencing number, or why the run cannot resume."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            state, fence = self.db.execute(
                "SELECT state, fence FROM run WHERE run_id=?", (run_id,)
            ).fetchone()
            unsure = self.db.execute(
                "SELECT step FROM step WHERE run_id=? AND state='started'", (run_id,)
            ).fetchone()
            if state != "interrupted":
                return f"refused: run is {state}"
            if unsure:
                return f"blocked: step '{unsure[0]}' started and has no known outcome"
            self.db.execute(
                "UPDATE run SET state='running', fence=? WHERE run_id=?", (fence + 1, run_id)
            )
            return fence + 1
        finally:
            self.db.execute("COMMIT")

    def step(self, run_id: str, step: str, handler: Callable[[], str], crash: str = "") -> str:
        row = self.db.execute(
            "SELECT state, output FROM step WHERE run_id=? AND step=?", (run_id, step)
        ).fetchone()
        if row and row[0] == "done":
            return str(row[1])
        if row and row[0] == "started":
            raise RuntimeError(f"blocked: step '{step}' started and has no known outcome")
        child = str(uuid.uuid4())
        self.db.execute(
            "INSERT OR REPLACE INTO step VALUES(?,?,?,'created',NULL)", (run_id, step, child)
        )
        if step == "record":
            crash_if("between", crash)  # child exists, handler never started
        self.db.execute(  # committed before the handler is invoked
            "UPDATE step SET state='started' WHERE run_id=? AND step=?", (run_id, step)
        )
        output = handler()
        self.db.execute(  # outcome and reusable output become durable together
            "UPDATE step SET state='done', output=? WHERE run_id=? AND step=?",
            (output, run_id, step),
        )
        return output

    def finish(self, run_id: str) -> None:
        self.db.execute("UPDATE run SET state='completed' WHERE run_id=?", (run_id,))
        self.db.execute("UPDATE step SET output=NULL WHERE run_id=?", (run_id,))


def native_run(folder: Path, run_id: str, crash: str) -> dict[str, object]:
    ledger = Ledger(folder)
    ledger.step(run_id, "lookup", lambda: lookup_handler(folder))
    ledger.step(run_id, "record", lambda: record_handler(folder, crash), crash)
    ledger.finish(run_id)
    return {"completed": True}


# --- LangGraph ------------------------------------------------------------------------------------


def build_graph(folder: Path, saver: Any, *, crash: str = "", with_ledger: str = "") -> Any:
    from langgraph.graph import END, START, StateGraph

    ledger = Ledger(folder) if with_ledger else None

    def guarded(step: str, handler: Callable[[], str]) -> str:
        return ledger.step(with_ledger, step, handler) if ledger else handler()

    def lookup(state: State) -> State:
        return {"looked": guarded("lookup", lambda: lookup_handler(folder))}

    def record(state: State) -> State:
        return {"recorded": guarded("record", lambda: record_handler(folder, crash))}

    graph = StateGraph(State)
    graph.add_node("lookup", lookup)
    graph.add_node("record", record)
    graph.add_edge(START, "lookup")
    graph.add_edge("lookup", "record")
    graph.add_edge("record", END)
    return graph.compile(checkpointer=saver)


def open_saver(folder: Path) -> Any:
    from langgraph.checkpoint.sqlite import SqliteSaver

    connection = sqlite3.connect(folder / "checkpoints.sqlite", timeout=10, check_same_thread=False)
    saver = SqliteSaver(connection)
    saver.setup()
    return saver


THREAD: Any = {"configurable": {"thread_id": "run-1"}}


def child(engine: str, mode: str, folder: Path, crash: str) -> dict[str, object]:
    """One process: ``start`` a run or ``resume`` it."""
    if engine == "native":
        ledger = Ledger(folder)
        if mode == "start":
            ledger.start("run-1")
        else:
            claim = ledger.claim("run-1")
            if isinstance(claim, str):
                return {"completed": False, "answer": claim}
        return native_run(folder, "run-1", crash)

    with_ledger = "run-1" if engine == "langgraph+ledger" else ""
    if with_ledger and mode == "start":
        Ledger(folder).start(with_ledger)
    graph = build_graph(folder, open_saver(folder), crash=crash, with_ledger=with_ledger)
    payload = {"metric": SENTINEL} if mode == "start" else None
    try:
        graph.invoke(payload, THREAD, durability="sync")
    except RuntimeError as exc:
        return {"completed": False, "answer": str(exc)}
    return {"completed": True}


# --- scenarios ------------------------------------------------------------------------------------


def spawn(engine: str, mode: str, folder: Path, crash: str = "-") -> subprocess.Popen[str]:
    return subprocess.Popen(  # noqa: S603 - this script, fixed arguments
        [sys.executable, __file__, "--child", engine, mode, str(folder), crash],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def finish(process: subprocess.Popen[str]) -> dict[str, object]:
    out, err = process.communicate(timeout=60)
    if process.returncode == CRASH_EXIT:
        return {"process": "killed"}
    if process.returncode != 0:
        return {"process": "error", "detail": err.strip().splitlines()[-1]}
    return dict(json.loads(out.strip().splitlines()[-1]))


def scenario(root: Path, engine: str, crash: str, resumers: int = 1) -> dict[str, object]:
    folder = root / f"{engine}-{crash}-{resumers}".replace("+", "_")
    folder.mkdir(parents=True)
    first = finish(spawn(engine, "start", folder, crash))
    before = calls(folder)
    if engine == "native":
        Ledger(folder).interrupt("run-1")
    answers = [finish(p) for p in [spawn(engine, "resume", folder) for _ in range(resumers)]]
    return {
        "first_process": first,
        "calls_before_resume": before,
        "resumers": answers,
        "calls_after_resume": calls(folder),
    }


def retry_probe(root: Path) -> dict[str, object]:
    """A node writes and then raises a retryable error, with a node RetryPolicy."""
    from langgraph.graph import END, START, StateGraph
    from langgraph.types import RetryPolicy

    results: dict[str, object] = {}
    for label, policy in (
        ("no_retry_policy", None),
        ("max_attempts_3", RetryPolicy(max_attempts=3, initial_interval=0.01, jitter=False)),
    ):
        folder = root / f"retry-{label}"
        folder.mkdir()

        def record(state: State, folder: Path = folder) -> State:
            call_target(folder, "record")
            raise ConnectionError("lost after the write")

        graph = StateGraph(State)
        graph.add_node("record", record, retry_policy=policy)
        graph.add_edge(START, "record")
        graph.add_edge("record", END)
        with contextlib.suppress(ConnectionError):
            graph.compile().invoke({"metric": "m"})
        results[label] = {"writes": calls(folder)["record"]}
    return results


def parallel_probe(root: Path) -> dict[str, object]:
    """Two parallel branches, one fails once; does resume repeat the successful one?"""
    from langgraph.graph import END, START, StateGraph

    folder = root / "parallel"
    folder.mkdir()
    failed = folder / "failed-once"

    def good(state: State) -> State:
        call_target(folder, "lookup")
        return {"looked": "ok"}

    def flaky(state: State) -> State:
        call_target(folder, "record")
        if not failed.exists():
            failed.touch()
            raise ValueError("first time")
        return {"recorded": "ok"}

    graph = StateGraph(State)
    for name, node in (("good", good), ("flaky", flaky)):
        graph.add_node(name, node)
        graph.add_edge(START, name)
        graph.add_edge(name, END)
    saver = open_saver(folder)
    compiled = graph.compile(checkpointer=saver)
    with contextlib.suppress(ValueError):
        compiled.invoke({"metric": "m"}, THREAD, durability="sync")
    compiled.invoke(None, THREAD, durability="sync")
    saver.conn.close()
    result = calls(folder)
    return {"successful_branch_calls": result["lookup"], "failed_branch_calls": result["record"]}


def inspect_checkpoints(root: Path) -> dict[str, object]:
    """What one completed run stored, which IDs it created, and what deletion removes."""
    folder = root / "inspect"
    folder.mkdir()
    saver = open_saver(folder)
    graph = build_graph(folder, saver)
    graph.invoke({"metric": SENTINEL}, THREAD, durability="sync")
    history = list(graph.get_state_history(THREAD))
    stored = saver.conn.execute("SELECT count(*), sum(length(checkpoint)) FROM checkpoints")
    rows, size = stored.fetchone()
    blobs = b"".join(r[0] for r in saver.conn.execute("SELECT checkpoint FROM checkpoints"))
    metadata_keys = sorted({key for snapshot in history for key in (snapshot.metadata or {})})
    result: dict[str, object] = {
        "caller_supplies": "thread_id",
        "checkpoint_ids_generated": len(history),
        "metadata_keys": metadata_keys,
        "rows_after_completion": rows,
        "bytes_after_completion": size,
        "input_readable_in_checkpoint": SENTINEL.encode() in blobs,
    }
    saver.delete_thread("run-1")
    result["rows_after_delete_thread"] = saver.conn.execute(
        "SELECT count(*) FROM checkpoints"
    ).fetchone()[0]
    saver.conn.close()
    return result


def main(root: Path) -> None:
    if root.exists() and any(root.iterdir()):
        sys.exit(f"{root} must be empty")
    root.mkdir(parents=True, exist_ok=True)
    report = {
        "crash_after_write": {
            engine: scenario(root, engine, "after_write")
            for engine in ("langgraph", "native", "langgraph+ledger")
        },
        "crash_before_write": {
            engine: scenario(root, engine, "before_write") for engine in ("langgraph", "native")
        },
        "native_crash_before_handler_started": scenario(root, "native", "between"),
        "two_concurrent_resumers": {
            "langgraph": scenario(root, "langgraph", "before_write", resumers=2),
            "native": scenario(root, "native", "between", resumers=2),
        },
        "langgraph_retry_after_write": retry_probe(root),
        "langgraph_parallel_resume": parallel_probe(root),
        "langgraph_checkpoints": inspect_checkpoints(root),
    }
    print(json.dumps(report, indent=1))


if __name__ == "__main__":
    if sys.argv[1] == "--child":
        _, _, engine_, mode_, folder_, crash_ = sys.argv
        print(json.dumps(child(engine_, mode_, Path(folder_), crash_)))
    else:
        main(Path(sys.argv[1]).resolve())
