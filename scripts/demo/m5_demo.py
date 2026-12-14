"""The M5 demonstration (specification 005): prompts, tools, pins and what survives a restart.

Run it through ``m5_demo.ps1``. Two modes:

* default: the whole demonstration over real HTTP, printing ``STEP nn PASS`` lines. It starts its
  own processes on free ports, so a host you have open is not disturbed.
* ``--serve``: writes the request bodies to a folder and starts the demo host for Swagger
  (``docs/testing/m5-manual-walkthrough.md``). Ctrl+C stops it.

Every run uses new registry keys (a six-character run tag), so nothing has to be cleared. Only the
offline ``fake`` model provider and loopback REST and MCP test servers are used. Storage is the
disposable database ``run_agentic_test`` (credentials from ``.env.test``, never printed) or
memory, where nothing survives a restart and those steps are skipped. ``.env`` is never read.
"""

import argparse
import json
import os
import socket
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests"), str(HERE)]

from support.live_server import LiveServer, free_port, http, server_environment  # noqa: E402

API = "/api/v1"
HOST_SCRIPT = HERE / "m5_tool_host.py"
GUIDE = "docs\\testing\\m5-manual-walkthrough.md"


# --- request bodies (the only source: the script sends them and --serve writes them out) ----------


def _schema(properties: dict[str, str], *, closed: bool = True) -> dict[str, Any]:
    schema: dict[str, Any] = {
        "type": "object",
        "properties": {name: {"type": kind} for name, kind in properties.items()},
        "required": list(properties),
    }
    if closed:
        schema["additionalProperties"] = False
    return schema


def _prompt_config(system: str) -> dict[str, Any]:
    return {
        "display_name": "Refund policy",
        "system": system,
        "user_template": "Question: {{question}}",
        "variables": [
            {"name": "tone", "type": "string", "required": True, "max_length": 40},
            {"name": "question", "type": "string", "required": True, "max_length": 200},
        ],
    }


def _tool(
    key: str, kind: str, takes: dict[str, str], gives: dict[str, str], **config: Any
) -> dict[str, Any]:
    base = {
        "display_name": key,
        "description": "M5 demonstration tool",
        "input_schema": _schema(takes),
        "output_schema": _schema(gives, closed=False),
    }
    return {"key": key, "kind": kind, "config": base | config}


def _agent(key: str, pins: list[str]) -> dict[str, Any]:
    config: dict[str, Any] = {
        "display_name": key,
        "input_schema": {"type": "object"},
        "output_schema": {"type": "object"},
        "runtime_config": {"handler": "tool-runner"},
    }
    if pins:
        config["tools"] = [{"key": pin, "version": 1} for pin in pins]
    return {"key": key, "runtime_type": "python", "config": config}


def _call(tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {"input": {"tool": tool, "arguments": arguments}}


def bodies(tag: str) -> dict[str, dict[str, Any]]:
    """Every request body of the demonstration, in walkthrough order, keyed by file name."""
    add, add_strict = f"add-{tag}", f"add-strict-{tag}"
    order, echo, echo_strict = f"order-{tag}", f"echo-{tag}", f"echo-strict-{tag}"
    numbers = {"a": "number", "b": "number"}
    python = {"side_effect": "none", "binding": {"handler": "add-numbers"}}
    mcp = {"side_effect": "none", "binding": {"connection": "mcp-test", "tool": "echo"}}
    rest = {
        "side_effect": "read",
        "timeout_seconds": 2,
        "binding": {"connection": "orders-test", "method": "GET", "path": "/orders/{order_id}"},
    }
    llm = {
        "llm_config_version": 1,
        "model": {"provider": "fake", "name": "echo-prompt"},
        "generation": {"max_output_tokens": 200},
        "prompt": {"key": f"refund-{tag}", "version": 1, "variables": {"tone": "calm"}},
    }
    question = _schema({"question": "string"}, closed=False)
    system = "You are a {{tone}} refund assistant."
    return {
        "01-prompt": {"key": f"refund-{tag}", "config": _prompt_config(system)},
        "02-publish": {"expected_revision": 1},
        "03-prompt-agent": {
            "key": f"refund-agent-{tag}",
            "runtime_type": "llm",
            "config": {
                "display_name": "Refund agent",
                "input_schema": question,
                "output_schema": {"type": "object"},
                "runtime_config": llm,
            },
        },
        "04-ask": {"input": {"question": "Can I return my order?"}},
        "05-prompt-new-draft": {"expected_prompt_revision": 2, "base_version": 1},
        "06-prompt-v2": {
            "expected_revision": 1,
            "config": _prompt_config(system + " Mention the 30 day limit."),
        },
        "07-publish-v2": {"expected_revision": 2},
        "08-render": {"variables": {"tone": "calm", "question": "Can I return my order?"}},
        "10-tool-add": _tool(add, "python", numbers, {"sum": "number"}, **python),
        # Same function, but this version demands a string: its real answer is refused.
        "11-tool-add-strict": _tool(add_strict, "python", numbers, {"sum": "string"}, **python),
        "12-tool-order": _tool(order, "rest", {"order_id": "string"}, {"status": "string"}, **rest),
        "13-tool-echo": _tool(echo, "mcp", {"message": "string"}, {"message": "string"}, **mcp),
        "14-tool-echo-strict": _tool(
            echo_strict, "mcp", {"message": "string"}, {"shouted": "string"}, **mcp
        ),
        "20-agent-python": _agent(f"python-agent-{tag}", [add, add_strict]),
        "21-agent-rest": _agent(f"rest-agent-{tag}", [order]),
        "22-agent-mcp": _agent(f"mcp-agent-{tag}", [echo, echo_strict]),
        "23-agent-nothing": _agent(f"nothing-agent-{tag}", []),
        "30-python-ok": _call(add, {"a": 2, "b": 3}),
        "31-rest-ok": _call(order, {"order_id": "1001"}),
        "32-mcp-ok": _call(echo, {"message": "hello"}),
        "40-python-bad-arguments": _call(add, {"a": "two", "b": 3}),
        "41-rest-bad-arguments": _call(order, {"order_id": 1001}),
        "42-mcp-bad-arguments": _call(echo, {"message": 5}),
        "50-python-bad-output": _call(add_strict, {"a": 2, "b": 3}),
        "51-rest-bad-output": _call(order, {"order_id": "bad"}),
        "52-mcp-bad-output": _call(echo_strict, {"message": "hello"}),
        "60-denied-python": _call(add, {"a": 1, "b": 1}),
        "61-denied-rest": _call(order, {"order_id": "1001"}),
        "62-denied-mcp": _call(echo, {"message": "hello"}),
        "70-rest-no-answer": _call(order, {"order_id": "slow"}),
        "80-python-again": _call(add, {"a": 4, "b": 5}),
    }


def write_bodies(tag: str) -> Path:
    folder = Path(tempfile.gettempdir()) / f"run-agentic-m5-{tag}"
    folder.mkdir(exist_ok=True)
    for name, body in bodies(tag).items():
        (folder / f"{name}.json").write_text(json.dumps(body, indent=2), encoding="utf-8")
    return folder


# --- the automated demonstration ------------------------------------------------------------------


def check(condition: object, what: object) -> None:
    if not condition:
        msg = f"check failed: {what}"
        raise SystemExit(msg)


class Step:
    number = 0

    def __call__(self, title: str, detail: str = "") -> None:
        self.number += 1
        print(f"STEP {self.number:02d} PASS  {title}" + (f" - {detail}" if detail else ""))


def calls(record: dict[str, Any]) -> list[tuple[Any, ...]]:
    return [
        (c["tool_key"], c["tool_version"], c["outcome"], c["dispatched"], c["error_code"])
        for c in record["tool_calls"] or []
    ]


class Demo:
    def __init__(self, tag: str, backend: str, work: Path) -> None:
        self.tag, self.backend, self.work = tag, backend, work
        self.body = bodies(tag)
        self.step = Step()
        self.base = ""
        self.server: LiveServer | None = None
        self.paths: dict[str, str] = {}
        """What to read again after a restart: label -> URL path (contains the saved IDs)."""
        self.agents: dict[str, str] = {}
        self._seen: set[str] = set()
        self.environment = {k: v for k, v in os.environ.items() if not k.startswith("RUN_AGENTIC_")}
        self.host = [
            str(HOST_SCRIPT), "--port", "{port}", "--backend", backend,
            "--orders-port", str(free_port()), "--mcp-port", str(free_port()),
        ]  # fmt: skip

    # --- processes -------------------------------------------------------------------------

    def start(self, name: str, program: list[str] | None, env: dict[str, str]) -> None:
        self.server = LiveServer(env, self.work, name, program).start()
        self.base = self.server.base
        self.server.wait_until_ready()

    def stop(self) -> None:
        if self.server is not None:
            self.server.stop()
            self.server = None

    # --- HTTP ------------------------------------------------------------------------------

    def get(self, path: str) -> Any:
        status, answer, _ = http("GET", self.base + path)
        check(status == 200, (path, status, answer))
        return answer

    def send(self, method: str, path: str, body: dict[str, Any], expected: int = 200) -> Any:
        status, answer, _ = http(method, self.base + path, body)
        check(status == expected, (method, path, status, answer))
        return answer

    def publish(self, kind: str, name: str) -> str:
        created = self.send("POST", f"{API}/{kind}", self.body[name], 201)
        item_id = str(created[kind.removesuffix("s")]["id"])
        path = f"{API}/{kind}/{item_id}/versions/1"
        self.send("POST", f"{path}/publish", self.body["02-publish"])
        self.paths[f"{name} {kind.removesuffix('s')} v1"] = path
        return item_id

    def execute(self, agent: str, name: str, expected: int = 200) -> tuple[Any, dict[str, Any]]:
        """Run an agent and return the answer and the stored execution record."""
        agent_id = self.agents[agent]
        answer = self.send("POST", f"{API}/agents/{agent_id}/execute", self.body[name], expected)
        listed = self.get(f"{API}/executions?agent_id={agent_id}&limit=100")["items"]
        (new,) = [i["execution_id"] for i in listed if i["execution_id"] not in self._seen]
        self._seen.add(new)
        path = f"{API}/executions/{new}"
        self.paths[f"run {len(self._seen):02d}: {name} ({agent})"] = path
        return answer, self.get(path)

    def counters(self) -> dict[str, int]:
        raw = self.get("/demo/counters")
        mcp = raw["mcp_requests"]
        called = mcp.get("tools/call", 0)
        return {
            "python": raw["add_numbers_calls"],
            "rest": raw["orders_requests"],
            "mcp tools/call": called,
            "mcp other": sum(mcp.values()) - called,
        }

    def expect_tool_run(
        self,
        agent: str,
        name: str,
        status: int,
        outcome: str,
        error: str | None,
        sent: dict[str, int],
    ) -> Any:
        """One run, its single call record, and exactly ``sent`` new requests at the tools."""
        before = self.counters()
        answer, record = self.execute(agent, name, status)
        after = self.counters()
        moved = {k: after[k] - before[k] for k in sent}
        check(moved == sent, (name, "tool counters", moved))
        if error is not None:
            check(answer["error"]["code"] == error, (name, answer))
        key = self.body[name]["input"]["tool"]
        version = None if error == "TOOL_NOT_PERMITTED" else 1
        dispatched = outcome != "not_dispatched"
        check(calls(record) == [(key, version, outcome, dispatched, error)], (name, record))
        return answer

    # --- the stories -----------------------------------------------------------------------

    def story_a(self) -> None:
        prompt_id = self.publish("prompts", "01-prompt")
        self.step("Story A: prompt v1 published", f"system and user templates, id {prompt_id}")

        self.agents["prompt"] = self.publish("agents", "03-prompt-agent")
        first, _ = self.execute("prompt", "04-ask")
        check(first["prompt"] == {"key": f"refund-{self.tag}", "version": 1}, first)
        rendered = first["output"]
        check(rendered["instructions"] == "You are a calm refund assistant.", rendered)
        check(rendered["user_text"] == "Question: Can I return my order?", rendered)
        self.step("agent pinned to v1 executed", "rendered messages sent to the fake model:")
        print(f"          system: {rendered['instructions']}")
        print(f"          user:   {rendered['user_text']}")

        prompt = f"{API}/prompts/{prompt_id}"
        self.send("POST", f"{prompt}/versions", self.body["05-prompt-new-draft"], 201)
        self.send("PUT", f"{prompt}/versions/2", self.body["06-prompt-v2"])
        self.send("POST", f"{prompt}/versions/2/publish", self.body["07-publish-v2"])
        self.paths["prompt"] = prompt
        self.paths["prompt v2"] = f"{prompt}/versions/2"
        v2 = self.send("POST", f"{prompt}/versions/2/render", self.body["08-render"])
        check(v2["system"] != rendered["instructions"], v2)
        self.step("prompt v2 published", f"v2 renders: {v2['system']}")

        again, _ = self.execute("prompt", "04-ask")
        check(again["prompt"]["version"] == 1 and again["output"] == rendered, again)
        self.step("the same agent still renders v1", "identical messages after v2")

    def story_b(self) -> None:
        before = self.counters()
        for name in (
            "10-tool-add", "11-tool-add-strict", "12-tool-order",
            "13-tool-echo", "14-tool-echo-strict",
        ):  # fmt: skip
            self.publish("tools", name)
        after = self.counters()
        check(after["mcp tools/call"] == 0, ("publication must not call", after))
        check(after["mcp other"] > before["mcp other"], ("publication discovers", after))
        self.step(
            "Story B: Python, REST and MCP tools published",
            f"MCP so far: {after['mcp other']} discovery requests, 0 tools/call",
        )
        for agent, name in (
            ("python", "20-agent-python"),
            ("rest", "21-agent-rest"),
            ("mcp", "22-agent-mcp"),
            ("nothing", "23-agent-nothing"),
        ):
            self.agents[agent] = self.publish("agents", name)
        self.step("four agents published with exact pins", "one of them pins nothing")

        counter = {"python": "python", "rest": "rest", "mcp": "mcp tools/call"}
        for kind, key in counter.items():
            self.expect_tool_run(
                kind, f"3{list(counter).index(kind)}-{kind}-ok", 200, "succeeded", None, {key: 1}
            )
        self.step("permitted calls succeed", "each tool received exactly one call")

        silent = {"python": 0, "rest": 0, "mcp tools/call": 0, "mcp other": 0}
        for kind, name in zip(
            counter,
            ("40-python-bad-arguments", "41-rest-bad-arguments", "42-mcp-bad-arguments"),
            strict=True,
        ):
            self.expect_tool_run(kind, name, 422, "not_dispatched", "TOOL_INPUT_INVALID", silent)
        self.step("invalid arguments are refused before dispatch", "nothing was sent")

        for kind, name in zip(
            counter,
            ("50-python-bad-output", "51-rest-bad-output", "52-mcp-bad-output"),
            strict=True,
        ):
            self.expect_tool_run(
                kind, name, 502, "output_invalid", "TOOL_OUTPUT_INVALID", {counter[kind]: 1}
            )
        self.step("invalid tool output is refused", "the call ran once and was not repeated")

        for name in ("60-denied-python", "61-denied-rest", "62-denied-mcp"):
            self.expect_tool_run(
                "nothing", name, 403, "not_dispatched", "TOOL_NOT_PERMITTED", silent
            )
        total = self.counters()
        check(total["mcp tools/call"] == 2, total)  # the permitted call and the refused output
        self.step(
            "unpinned calls are denied",
            f"zero additional calls; MCP totals: {total['mcp tools/call']} tools/call, "
            f"{total['mcp other']} discovery and initialization requests",
        )

        self.expect_tool_run(
            "rest", "70-rest-no-answer", 502, "outcome_unknown", "TOOL_OUTCOME_UNKNOWN",
            {"rest": 1},
        )  # fmt: skip
        self.step(
            "a call with no answer is outcome_unknown, not retried",
            "history records possible dispatch; this test server's counter shows it was received",
        )

    def restart(self) -> None:
        from support.database_settings import IntegrationTestDatabaseSettings

        before = {label: self.get(path) for label, path in self.paths.items()}
        saved = self.work / "saved-ids.json"
        saved.write_text(json.dumps(self.paths, indent=2), encoding="utf-8")
        self.stop()
        self.step("records saved and demo host stopped", f"{len(before)} paths in {saved}")

        launcher = server_environment(
            IntegrationTestDatabaseSettings(),  # type: ignore[call-arg]
            llm_providers="fake",
            llm_allowed_models="fake:*",
        )
        self.start("launcher", None, launcher)  # python -m run_agentic serve
        check({k: self.get(p) for k, p in self.paths.items()} == before, "records changed")
        self.step(
            "STANDARD LAUNCHER (python -m run_agentic serve) reads every record unchanged",
            "before anything new ran: pins, successes, denials and the unknown outcome",
        )
        again, _ = self.execute("prompt", "04-ask")
        check(again["prompt"]["version"] == 1, again)
        check(again["output"]["instructions"] == "You are a calm refund assistant.", again)
        self.step("standard launcher runs the pinned LLM agent again", "still prompt v1")
        self.stop()

        self.start("demo-host-again", self.host, self.environment)
        check(self.counters()["python"] == 0 and self.counters()["rest"] == 0, self.counters())
        check(self.counters()["mcp tools/call"] == 0, self.counters())
        self.expect_tool_run("python", "80-python-again", 200, "succeeded", None, {"python": 1})
        self.step(
            "DEMO HOST (tool handlers) runs the pinned tool agent again",
            "its new counters started at zero: nothing was replayed",
        )

    def run(self) -> None:
        try:
            self.start("demo-host", self.host, self.environment)
            self.story_a()
            self.story_b()
            if self.backend == "memory":
                print("SKIPPED  restart steps: memory storage is lost when the host stops")
            else:
                self.restart()
        finally:
            self.stop()  # only processes this script started
        print(f"DEMO PASSED  {self.step.number} steps, run tag {self.tag}, logs in {self.work}")


# --- entry ----------------------------------------------------------------------------------------


def prepare_database() -> None:
    """Verify the disposable test database, then migrate it to the current revision."""
    import m3_demo_tools

    m3_demo_tools.identity()
    m3_demo_tools.migrate()


def serve(tag: str, backend: str, port: int, orders_port: int, mcp_port: int) -> int:
    import m5_tool_host

    for needed in (port, orders_port, mcp_port):
        with socket.socket() as probe:
            probe.settimeout(1)
            if probe.connect_ex(("127.0.0.1", needed)) == 0:
                print(f"Port {needed} is in use. Press Ctrl+C in the window of the other host.")
                return 1
    folder = write_bodies(tag)
    print(f"Run tag: {tag}")
    print(f"Request bodies: {folder}")
    print(f"Guide: {GUIDE}")
    again = f"scripts\\demo\\m5_demo.ps1 -Serve -RunTag {tag}"
    print(f"Ctrl+C stops the host. Restart this same session with: {again}")
    try:
        return m5_tool_host.main(
            ["--port", str(port), "--backend", backend,
             "--orders-port", str(orders_port), "--mcp-port", str(mcp_port)]
        )  # fmt: skip
    except KeyboardInterrupt:
        return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serve", action="store_true", help="start the host for Swagger")
    parser.add_argument(
        "--backend", choices=["postgresql-test", "memory"], default="postgresql-test"
    )
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--run-tag", default=None, help="reuse the bodies of an earlier session")
    parser.add_argument("--orders-port", type=int, default=8801, help="--serve only")
    parser.add_argument("--mcp-port", type=int, default=8802, help="--serve only")
    args = parser.parse_args()
    tag = args.run_tag or uuid.uuid4().hex[:6]
    if args.backend == "postgresql-test":
        prepare_database()
    if args.serve:
        return serve(tag, args.backend, args.port, args.orders_port, args.mcp_port)
    Demo(tag, args.backend, write_bodies(tag)).run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
