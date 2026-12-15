"""The M6 demonstration (specification 006): orchestration, recovery and what survives a restart.

Run it through ``m6_demo.ps1``. It prints one ``STEP nn PASS`` line per check and stops at the
first failed check. Every run uses new registry keys (a six-character run tag), so nothing has
to be cleared. Only the offline ``fake`` model provider, built-in ``mock`` specialists, one demo
Python handler (``nap``) and loopback servers are used; no live provider and never ``.env`` or
``run_agentic_db``.

Parts (the label says what kind of evidence each is):

* **A. Standard launcher** (``python -m run_agentic serve``, memory backend, real HTTP): a
  supervisor with exact delegate pins runs sequential, conditional (two routes and an invalid
  choice), parallel, nested and terminal-handoff workflows, and a failed execution is found again
  by its correlation ID.
* **B. Demo host on the disposable test database** (``scripts/demo/m6_restart_host.py`` on
  ``run_agentic_test``; real HTTP, real process death): history after a restart, duplicate keyed
  requests, a workflow interrupted after a completed step and resumed in a new process. The demo
  host is needed because the ``nap`` handler and the 0.5 s minimum step slice only exist there.
* **C. Evidence from the automated suite** (run as pytest, after the hosts have stopped, because
  they share ``run_agentic_test``): REAL-PROCESS (a host killed inside an external call, an
  independent receiver counts receipts), CONTROLLED-CLOCK (retention and deadline boundaries) and
  INJECTED (a lost output, an expired run and an expired key written by the owner role).
  ``--skip-evidence`` leaves part C out.
"""

import argparse
import os
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests"), str(HERE)]

from support.live_server import LiveServer, http  # noqa: E402

API = "/api/v1"
HOST = [str(HERE / "m6_restart_host.py"), "--port", "{port}"]
EVIDENCE = (
    (
        "REAL-PROCESS: a host killed inside an external call; one receipt, resume blocked, "
        "nothing replayed after reconciliation",
        ["tests/integration/postgres/test_pg_runs_resume.py::"
         "test_a_host_killed_inside_an_external_call_is_never_resumed_or_replayed"],
    ),
    (
        "REAL-PROCESS: six simultaneous keyed requests and four simultaneous resumes across two "
        "server processes",
        ["tests/integration/postgres/test_pg_runs_resume.py::"
         "test_simultaneous_requests_with_one_key_to_two_hosts_run_the_workflow_once",
         "tests/integration/postgres/test_pg_runs_resume.py::"
         "test_simultaneous_resumes_across_two_processes_let_one_owner_continue"],
    ),
    (
        "REAL-PROCESS: a failure after a resume in a new process undoes the step the first "
        "process finished (compensation across a resume)",
        ["tests/integration/postgres/test_pg_runs_resume.py::"
         "test_a_failure_after_a_resume_in_a_new_process_undoes_the_step_the_first_process_"
         "finished"],
    ),
    (
        "CONTROLLED-CLOCK: deadline, retention and budget boundaries across resumes",
        ["tests/unit/test_resume_recovery.py"],
    ),
    (
        "INJECTED (owner-role database writes): a lost output, an expired run, an expired key",
        ["tests/integration/postgres/test_pg_runs_resume.py::"
         "test_injected_a_lost_step_output_blocks_the_run_and_the_step_is_not_run_again",
         "tests/integration/postgres/test_pg_runs_resume.py::"
         "test_injected_an_expired_run_is_cleaned_up_and_cannot_be_resumed",
         "tests/integration/postgres/test_pg_runs_resume.py::"
         "test_injected_a_key_can_be_used_again_once_it_has_expired_even_before_the_purge"],
    ),
)  # fmt: skip


def check(condition: object, what: object) -> None:
    if not condition:
        msg = f"check failed: {what}"
        raise SystemExit(msg)


class Step:
    number = 0

    def __call__(self, title: str, detail: str = "") -> None:
        self.number += 1
        print(f"STEP {self.number:02d} PASS  {title}" + (f" - {detail}" if detail else ""))


# --- request bodies (the only source: the script sends them) --------------------------------------


def _object(properties: dict[str, Any], required: list[str], *, closed: bool = True) -> Any:
    schema: dict[str, Any] = {"type": "object", "properties": properties, "required": required}
    if closed:
        schema["additionalProperties"] = False
    return schema


TEXT = {"type": "string", "maxLength": 40}
ECHO_OUT = _object({"echo": {"type": "object"}}, ["echo"], closed=False)
ANSWER_OUT = _object({"answer": {"type": "object"}}, ["answer"], closed=False)


def specialist(
    key: str, inputs: dict[str, Any], output: dict[str, Any] = ECHO_OUT
) -> dict[str, Any]:
    """A built-in ``mock`` specialist: it answers with its validated input as ``echo``."""
    return {
        "key": key,
        "runtime_type": "mock",
        "role": "specialist",
        "config": {
            "display_name": key,
            "input_schema": _object({n: TEXT for n in inputs}, list(inputs)),
            "output_schema": output,
            "runtime_config": {},
        },
    }


def supervisor(
    key: str,
    inputs: dict[str, Any],
    pins: list[str],
    config: dict[str, Any],
    output: dict[str, Any] = ANSWER_OUT,
    timeout: float | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "display_name": key,
        "input_schema": _object({n: TEXT for n in inputs}, list(inputs)),
        "output_schema": output,
        "runtime_config": config,
        "delegates": [{"key": pin, "version": 1} for pin in pins],
    }
    if timeout is not None:
        body["execution"] = {"timeout_seconds": timeout}
    return {"key": key, "runtime_type": "workflow", "role": "supervisor", "config": body}


def bodies(tag: str) -> dict[str, dict[str, Any]]:
    """Every agent of the demonstration, by role name; keys carry the run tag."""
    k = {n: f"{n}-{tag}" for n in (
        "intake", "router", "alpha", "beta", "writer", "seq", "routing", "fanout", "nested",
        "handoff", "first", "second", "resumable",
    )}  # fmt: skip
    router = specialist(k["router"], {"route": 0})
    router["config"]["output_schema"] = _object(
        {"echo": _object({"route": {"enum": ["alpha", "beta"]}}, ["route"], closed=False)},
        ["echo"],
        closed=False,
    )
    handoff_out = ECHO_OUT
    second = specialist(k["second"], {"seconds": 0})
    second["config"]["input_schema"]["properties"]["seconds"] = {"type": "number"}
    return {
        "intake": specialist(k["intake"], {"text": 0}),
        "router": router,
        "alpha": specialist(k["alpha"], {"metric": 0}),
        "beta": specialist(k["beta"], {"metric": 0, "region": 0}),
        "writer": specialist(k["writer"], {"metric": 0}, handoff_out),
        # sequential: intake, then alpha reads intake's answer
        "seq": supervisor(
            k["seq"], {"text": 0}, [k["intake"], k["alpha"]],
            {"steps": [
                {"id": "intake", "delegate": k["intake"], "input": {"text": "/input/text"}},
                {"id": "lookup", "delegate": k["alpha"],
                 "input": {"metric": "/steps/intake/output/echo/text"}},
             ],
             "output": {"answer": "/steps/lookup/output/echo"}},
        ),
        # conditional: the router's answer picks exactly one branch
        "routing": supervisor(
            k["routing"], {"route": 0, "metric": 0, "region": 0},
            [k["router"], k["alpha"], k["beta"]],
            {"steps": [
                {"id": "route", "delegate": k["router"], "input": {"route": "/input/route"}},
                {"id": "alpha", "delegate": k["alpha"], "input": {"metric": "/input/metric"},
                 "when": {"equals": ["/steps/route/output/echo/route", "alpha"]}},
                {"id": "beta", "delegate": k["beta"],
                 "input": {"metric": "/input/metric", "region": "/input/region"},
                 "when": {"equals": ["/steps/route/output/echo/route", "beta"]}},
             ],
             "output": {"answer": {"first_of": ["/steps/alpha/output/echo",
                                                "/steps/beta/output/echo"]}}},
        ),
        # parallel: two independent specialists share the supervisor's remaining time
        "fanout": supervisor(
            k["fanout"], {"metric": 0, "region": 0}, [k["alpha"], k["beta"]],
            {"steps": [{"parallel": [
                {"id": "left", "delegate": k["alpha"], "input": {"metric": "/input/metric"}},
                {"id": "right", "delegate": k["beta"],
                 "input": {"metric": "/input/metric", "region": "/input/region"}},
             ]}],
             "output": {"answer": {"first_of": ["/steps/left/output/echo"]},
                        "other": "/steps/right/output/echo"}},
            output=_object({"answer": {"type": "object"}, "other": {"type": "object"}},
                           ["answer", "other"], closed=False),
        ),
        # nested: a supervisor that delegates to another supervisor
        "nested": supervisor(
            k["nested"], {"text": 0}, [k["seq"]],
            {"steps": [{"id": "inner", "delegate": k["seq"], "input": {"text": "/input/text"}}],
             "output": {"answer": "/steps/inner/output/answer"}},
        ),
        # terminal handoff: the writer's answer is the supervisor's answer
        "handoff": supervisor(
            k["handoff"], {"metric": 0}, [k["alpha"], k["writer"]],
            {"steps": [
                {"id": "gather", "delegate": k["alpha"], "input": {"metric": "/input/metric"}},
                {"id": "final", "handoff": k["writer"],
                 "input": {"metric": "/steps/gather/output/echo/metric"}},
             ]},
            output=handoff_out,
        ),
        # recovery (demo host): a slow first step, then a second one
        "first": {
            "key": k["first"], "runtime_type": "python", "role": "specialist",
            "config": {"display_name": k["first"], "input_schema": {"type": "object"},
                       "output_schema": {"type": "object"},
                       "runtime_config": {"handler": "nap"}},
        },
        "second": second,
        "resumable": {
            "key": k["resumable"], "runtime_type": "workflow", "role": "supervisor",
            "config": {
                "display_name": k["resumable"],
                "input_schema": {"type": "object"}, "output_schema": {"type": "object"},
                "delegates": [{"key": k["first"], "version": 1},
                              {"key": k["second"], "version": 1}],
                "execution": {"timeout_seconds": 1.5},
                "runtime_config": {
                    "steps": [
                        {"id": "first", "delegate": k["first"],
                         "input": {"seconds": "/input/nap"}},
                        {"id": "second", "delegate": k["second"],
                         "input": {"seconds": "/input/nap"}},
                    ],
                    "output": {"answer": "/steps/second/output/echo"},
                },
            },
        },
    }  # fmt: skip


# --- the demonstration ----------------------------------------------------------------------------


class Demo:
    def __init__(self, tag: str) -> None:
        self.tag = tag
        self.body = bodies(tag)
        self.step = Step()
        self.work = Path(tempfile.mkdtemp(prefix="m6-demo-"))
        self.base = ""
        self.server: LiveServer | None = None
        self.id: dict[str, str] = {}

    # --- HTTP ---

    def call(
        self, method: str, path: str, body: Any = None, headers: dict[str, str] | None = None
    ) -> tuple[int, Any, dict[str, str]]:
        return http(method, self.base + path, body, headers)

    def get(self, path: str) -> Any:
        status, answer, _ = self.call("GET", path)
        check(status == 200, (path, status, answer))
        return answer

    def publish(self, name: str) -> None:
        status, created, _ = self.call("POST", f"{API}/agents", self.body[name])
        check(status == 201, (name, status, created))
        agent_id = created["agent"]["id"]
        status, done, _ = self.call(
            "POST", f"{API}/agents/{agent_id}/versions/1/publish", {"expected_revision": 1}
        )
        check(status == 200, (name, status, done))
        self.id[name] = agent_id

    def run(
        self, name: str, data: dict[str, Any], expect: int = 200, headers: Any = None
    ) -> tuple[Any, dict[str, str]]:
        status, answer, got = self.call(
            "POST", f"{API}/agents/{self.id[name]}/execute", {"input": data}, headers
        )
        check(status == expect, (name, status, answer))
        return answer, got

    def executions_of(self, name: str) -> int:
        return int(self.get(f"{API}/executions?agent_id={self.id[name]}&limit=1")["total"])

    def children(self, root: str) -> list[dict[str, Any]]:
        items = self.get(f"{API}/executions?parent_execution_id={root}&limit=50")["items"]
        return sorted(items, key=lambda i: (i["started_at"], i["execution_id"]))

    def tree(self, root: str) -> list[tuple[str, int, str, str]]:
        """What a reader sees of a run: the specialist, its version, its child ID and status."""
        return [
            (c["agent_key"], c["version"], c["execution_id"], c["status"])
            for c in self.children(root)
        ]

    def show(self, label: str, root: str, answer: Any) -> None:
        shape = ", ".join(f"{k} v{v}" for k, v, _, _ in self.tree(root))
        self.step(label, f"root {root[:8]}; children: {shape or 'none'}")
        check(all(d["version"] == 1 for d in answer.get("delegations") or []), answer)

    # --- processes ---

    def start(self, name: str, env: dict[str, str], program: list[str] | None = None) -> None:
        self.server = LiveServer(env, self.work, name, program).start()
        self.base = self.server.base
        self.server.wait_until_ready()

    def kill(self) -> None:
        if self.server is not None:
            self.server.kill()
            self.server = None

    def clean_env(self, **settings: str) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("RUN_AGENTIC_")}
        env["PYTHONUNBUFFERED"] = "1"
        env.update({f"RUN_AGENTIC_{k.upper()}": v for k, v in settings.items()})
        return env

    # --- part A: the standard launcher -----------------------------------------------------

    def part_a(self) -> None:
        print("\nPART A - standard launcher, memory backend (python -m run_agentic serve)")
        self.start(
            "launcher",
            self.clean_env(repository_backend="memory", llm_providers="fake",
                           llm_allowed_models="fake:*"),
        )  # fmt: skip
        try:
            for name in ("intake", "router", "alpha", "beta", "writer"):
                self.publish(name)
            for name in ("seq", "routing", "fanout", "nested", "handoff"):
                self.publish(name)
            self.step("published 5 specialists and 5 supervisors with exact pins")

            answer, _ = self.run("seq", {"text": "revenue"})
            check(answer["output"] == {"answer": {"metric": "revenue"}}, answer["output"])
            check([d["step"] for d in answer["delegations"]] == ["intake", "lookup"], answer)
            self.show("sequential: intake, then lookup reads intake's answer",
                      answer["execution_id"], answer)  # fmt: skip

            beta_before = self.executions_of("beta")
            a, _ = self.run("routing", {"route": "alpha", "metric": "m1", "region": "north"})
            check(a["output"]["answer"] == {"metric": "m1"}, a["output"])
            self.show("conditional: route alpha runs only the alpha branch", a["execution_id"], a)
            check(self.executions_of("beta") == beta_before, "beta must not start for alpha")
            b, _ = self.run("routing", {"route": "beta", "metric": "m1", "region": "north"})
            check(b["output"]["answer"] == {"metric": "m1", "region": "north"}, b["output"])
            self.show("conditional: route beta runs only the beta branch", b["execution_id"], b)

            alpha_now, beta_now = self.executions_of("alpha"), self.executions_of("beta")
            bad, _ = self.run(
                "routing",
                {"route": "gamma", "metric": "m1", "region": "north"},
                expect=500,
                headers={"X-Correlation-ID": f"demo-{self.tag}-bad-route"},
            )
            check(bad["error"]["code"] == "AGENT_OUTPUT_INVALID", bad)
            check(
                (self.executions_of("alpha"), self.executions_of("beta")) == (alpha_now, beta_now),
                "an invalid choice must start no downstream specialist",
            )
            self.step("conditional: route gamma is refused by the router's schema",
                      "no alpha or beta execution was created")  # fmt: skip
            failed = [
                i for i in self.get(f"{API}/executions?status=failed&limit=50")["items"]
                if i["correlation_id"] == f"demo-{self.tag}-bad-route"
            ]  # fmt: skip
            check(len(failed) >= 1, "the failed execution is found by its correlation ID")
            names = ", ".join(sorted(f"{i['agent_key']} ({i['error_code']})" for i in failed))
            self.step("found the failed executions by correlation ID", names)

            f, _ = self.run("fanout", {"metric": "m2", "region": "south"})
            check(f["output"]["other"] == {"metric": "m2", "region": "south"}, f["output"])
            check(len(f["delegations"]) == 2, f["delegations"])
            self.show("parallel: two branches under one supervisor", f["execution_id"], f)

            n, _ = self.run("nested", {"text": "orders"})
            check(n["output"] == {"answer": {"metric": "orders"}}, n["output"])
            inner = [c for c in self.children(n["execution_id"])]
            check(len(inner) == 1, inner)
            grandchildren = self.children(inner[0]["execution_id"])
            check([c["agent_key"] for c in grandchildren][:1] != [], grandchildren)
            self.step("nested: supervisor to supervisor to specialists",
                      f"inner {inner[0]['execution_id'][:8]} has {len(grandchildren)} children")  # fmt: skip

            h, _ = self.run("handoff", {"metric": "m3"})
            check(h["output"] == {"echo": {"metric": "m3"}}, h["output"])
            check([d["step"] for d in h["delegations"]] == ["gather", "final"], h["delegations"])
            self.show("terminal handoff: the writer's answer is the answer", h["execution_id"], h)

            pin = self.get(f"{API}/agents/{self.id['alpha']}")
            status, _, _ = self.call(
                "POST",
                f"{API}/agents/{self.id['alpha']}/versions",
                {"expected_agent_revision": pin["revision"]},
            )
            check(status == 201, "a draft version 2 of alpha exists")
            self.call("POST", f"{API}/agents/{self.id['alpha']}/versions/2/publish",
                      {"expected_revision": 1})  # fmt: skip
            again, _ = self.run("seq", {"text": "revenue"})
            used = {d["agent_key"]: d["version"] for d in again["delegations"]}
            check(used[self.body["alpha"]["key"]] == 1, used)
            self.step("pins hold: alpha now has version 2, the supervisor still ran version 1")
        finally:
            self.kill()

    # --- part B: recovery on the disposable test database ----------------------------------

    def part_b(self) -> None:
        print("\nPART B - demo host on run_agentic_test (real HTTP, real process death)")
        import m3_demo_tools

        m3_demo_tools.identity()
        m3_demo_tools.migrate()
        env = self.clean_env()  # the demo host reads the test credentials itself
        self.start("host-1", env, HOST)
        try:
            for name in ("intake", "router", "alpha", "beta", "routing", "first", "second"):
                self.publish(name)
            self.publish("resumable")
            self.step("published on PostgreSQL (run_agentic_test)")

            route, _ = self.run("routing", {"route": "beta", "metric": "m1", "region": "east"})
            root = route["execution_id"]
            saved = self.tree(root)
            check(len(saved) == 2, saved)
            self.step("recorded a supervisor run", f"root {root[:8]}; children {len(saved)}")

            key = f"demo-{self.tag}-key"
            headers = {"Idempotency-Key": key}
            first, _ = self.run("resumable", {"nap": 0}, headers=headers)
            same, got = self.run("resumable", {"nap": 0}, headers=headers)
            check(same["execution_id"] == first["execution_id"], (first, same))
            check(same["duplicate"] is True and got["idempotency-replayed"] == "true", got)
            check(self.executions_of("first") == 1, "the step ran once")
            self.step("duplicate keyed request returns the same root execution",
                      f"{first['execution_id'][:8]}; steps run: 1")  # fmt: skip
            other_key, _, _ = self.call(
                "POST", f"{API}/agents/{self.id['resumable']}/execute",
                {"input": {"nap": 5}}, headers,
            )  # fmt: skip
            check(other_key == 409, "same key, different request conflicts")
            self.step("the same key with another request is refused (409)")

            before = self.executions_of("first")
            interrupted, _ = self.run("resumable", {"nap": 1.0}, expect=504)
            check(interrupted["error"]["code"] == "AGENT_TIMEOUT", interrupted)
            timed_out = self.get(
                f"{API}/executions?agent_id={self.id['resumable']}&status=timed_out"
            )["items"]
            check(len(timed_out) == 1, timed_out)
            parent = timed_out[0]["execution_id"]
            check(self.get(f"{API}/executions/{parent}")["run"]["state"] == "suspended", parent)
            check(self.executions_of("first") == before + 1, "the first step ran")
            self.step("interrupted after a completed step: the run is suspended",
                      f"run {parent[:8]}")  # fmt: skip
        finally:
            self.kill()  # a real process death: no shutdown hook runs

        print("  (host 1 was killed; starting a new process)")
        self.start("host-2", env, HOST)
        try:
            check(self.tree(root) == saved, "the saved tree changed after the restart")
            self.step("after the restart the saved records are read again, before anything new",
                      f"root {root[:8]} still has the same {len(saved)} children and versions")  # fmt: skip
            check(
                self.get(f"{API}/executions/{first['execution_id']}")["status"] == "completed",
                "keyed execution",
            )
            late, got = self.run("resumable", {"nap": 0}, headers=headers)
            check(late["execution_id"] == first["execution_id"], late)
            self.step("the key is still recognised by the new process")

            steps_before = self.executions_of("first")
            status, resumed, _ = self.call("POST", f"{API}/executions/{parent}/resume")
            check(status == 200, (status, resumed))
            check(resumed["run"]["reused_steps"] == ["first"], resumed["run"])
            check(resumed["run"]["state"] == "completed", resumed["run"])
            check(self.executions_of("first") == steps_before, "the first step ran once")
            first_key = self.body["first"]["key"]
            ran = {
                label: [c for c in self.children(root_id) if c["agent_key"] == first_key]
                for label, root_id in (("original", parent), ("resume", resumed["execution_id"]))
            }
            check((len(ran["original"]), len(ran["resume"])) == (1, 0), ran)
            self.step("resumed in the new process; the completed step was reused, not run again",
                      f"new execution {resumed['execution_id'][:8]}; step executions: "
                      "1 under the original, 0 under the resume")  # fmt: skip
            status, again, _ = self.call("POST", f"{API}/executions/{parent}/resume")
            check(status == 409 and again["error"]["code"] == "RUN_ALREADY_COMPLETED", again)
            self.step("a completed run cannot be resumed again (409 RUN_ALREADY_COMPLETED)")
        finally:
            self.kill()

    # --- part C: evidence from the automated suite -----------------------------------------

    def part_c(self) -> None:
        print("\nPART C - evidence from the automated suite (sharing run_agentic_test)")
        python = ROOT / ".venv" / "Scripts" / "python.exe"
        for label, nodes in EVIDENCE:
            result = subprocess.run(  # noqa: S603 - fixed arguments, repository tests only
                [str(python), "-m", "pytest", "--require-postgres", "-q", "-p", "no:cacheprovider",
                 "--no-cov", *nodes],
                cwd=ROOT, capture_output=True, text=True, check=False,
            )  # fmt: skip
            tail = (result.stdout.strip().splitlines() or ["no output"])[-1]
            check(result.returncode == 0, (label, tail))
            self.step(label, tail)

    def finish(self) -> None:
        import m3_demo_tools

        print("\nDatabase revision after the demonstration:")
        m3_demo_tools.revision()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-tag", default=None, help="six lowercase letters or digits")
    parser.add_argument("--skip-evidence", action="store_true", help="leave out part C")
    parser.add_argument("--skip-database", action="store_true", help="part A only")
    args = parser.parse_args()
    demo = Demo(args.run_tag or uuid.uuid4().hex[:6])
    print(f"Run tag: {demo.tag} (unique registry keys for this run)")
    demo.part_a()
    if not args.skip_database:
        demo.part_b()
        if not args.skip_evidence:
            demo.part_c()
        demo.finish()
    print("\nM6 demonstration finished: every check passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
