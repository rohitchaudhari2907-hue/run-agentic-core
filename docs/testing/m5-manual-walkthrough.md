# M5 walkthrough: prompts and tools in Swagger

For Windows PowerShell. You start a local demo host, paste prepared request bodies into Swagger and compare the answers. It takes about 30 minutes. Only the offline `fake` model and test servers on your own machine are used.

**Prerequisites:** the repository set up with all extras (`py -3.12 -m uv sync --frozen --python 3.12 --all-extras`), PostgreSQL running, and the test database configured ([database setup](../database/setup.md)). The demo uses `run_agentic_test` only and never touches `run_agentic_db`.

## The quick version

This runs everything by itself and prints one `STEP nn PASS` line per step, ending with `DEMO PASSED  15 steps`:

```powershell
cd D:\RadiQ\AI-Framework\run-agentic-core
powershell -ExecutionPolicy Bypass -File scripts\demo\m5_demo.ps1
```

## The Swagger version

### Start

Close any other demo host first (Ctrl+C in its window). Do not run the test suite while you work: it empties the database.

```powershell
cd D:\RadiQ\AI-Framework\run-agentic-core
powershell -ExecutionPolicy Bypass -File scripts\demo\m5_demo.ps1 -Serve
```

Write down the **run tag** it prints (six characters) and leave the window open. It also prints a **folder** with the numbered request bodies. Open that folder in Explorer, and open <http://127.0.0.1:8000/docs> in a browser.

Every run uses new keys, so you never need to clear data. To begin again, press Ctrl+C and start again with the same command.

### How to make one call

1. In Swagger, find the line (for example `POST /api/v1/prompts`), click it, then **Try it out**.
2. Fill in any ID the line asks for.
3. If there is a body file, open it in Notepad, copy everything, and replace the example body in Swagger with it.
4. Click **Execute** and read **Code** and **Response body** under "Server response".

Keep a second Notepad window for the IDs:

```text
run tag:
prompt id:
prompt agent id:
tool ids (5):
python agent id:     rest agent id:
mcp agent id:        nothing agent id:
execution ids:
```

A create call returns the ID in `prompt.id`, `tool.id` or `agent.id`.

### Story A: an agent keeps its pinned prompt version

`{id}` is the prompt ID unless the line says `agents`.

| # | Body file | Call | You should see |
|---|---|---|---|
| A1 | `01-prompt` | `POST /api/v1/prompts` | 201, save `prompt.id` |
| A2 | `02-publish` | `POST /api/v1/prompts/{id}/versions/1/publish` | 200 |
| A3 | `03-prompt-agent` | `POST /api/v1/agents` | 201, save `agent.id` |
| A4 | `02-publish` | `POST /api/v1/agents/{id}/versions/1/publish` | 200 |
| A5 | `04-ask` | `POST /api/v1/agents/{id}/execute` | 200. `output.instructions` and `output.user_text` are the two rendered messages; `prompt.version` is 1 |
| A6 | `05-prompt-new-draft` | `POST /api/v1/prompts/{id}/versions` | 201, draft version 2 |
| A7 | `06-prompt-v2` | `PUT /api/v1/prompts/{id}/versions/2` | 200 |
| A8 | `07-publish-v2` | `POST /api/v1/prompts/{id}/versions/2/publish` | 200 |
| A9 | `08-render` | `POST /api/v1/prompts/{id}/versions/2/render` | 200; `system` now ends with "Mention the 30 day limit." |
| A10 | `04-ask` | `POST /api/v1/agents/{id}/execute` | 200; the same messages as A5, still version 1 |

### Story B: agents run only the tools they pin

`side_effect` and the schemas are in the body files; open one to see what a tool version declares.

**Register and publish five tools.** For each file `10` to `14`: `POST /api/v1/tools`, save `tool.id`, then `POST /api/v1/tools/{id}/versions/1/publish` with `02-publish`.

| File | Tool |
|---|---|
| `10-tool-add` | Python function that adds two numbers |
| `11-tool-add-strict` | the same function, but the answer must be text (so it is refused) |
| `12-tool-order` | REST lookup on the local orders server |
| `13-tool-echo` | MCP tool on the local MCP server |
| `14-tool-echo-strict` | the same MCP tool, expecting a field it does not send |

**Register and publish four agents.** For each file `20` to `23`: `POST /api/v1/agents`, save `agent.id`, then publish with `02-publish`. Each pins exact tool versions; `23-agent-nothing` pins none.

Now call `GET /demo/counters`. Publishing an MCP tool contacted the MCP server, so `mcp_requests` has `server/discover` and `tools/list` (discovery; an older MCP server would be sent `initialize`), but **no `tools/call`**.

**Run them** with `POST /api/v1/agents/{id}/execute`. Check `GET /demo/counters` before and after: the last column says which counter moves.

| # | Body file | Agent | Code | Error code | Counter that goes up by 1 |
|---|---|---|---|---|---|
| B1 | `30-python-ok` | python | 200 | | `add_numbers_calls` |
| B2 | `31-rest-ok` | rest | 200 | | `orders_requests` |
| B3 | `32-mcp-ok` | mcp | 200 | | `tools/call` |
| B4 | `40-python-bad-arguments` | python | 422 | `TOOL_INPUT_INVALID` | none |
| B5 | `41-rest-bad-arguments` | rest | 422 | `TOOL_INPUT_INVALID` | none |
| B6 | `42-mcp-bad-arguments` | mcp | 422 | `TOOL_INPUT_INVALID` | none |
| B7 | `50-python-bad-output` | python | 502 | `TOOL_OUTPUT_INVALID` | `add_numbers_calls` |
| B8 | `51-rest-bad-output` | rest | 502 | `TOOL_OUTPUT_INVALID` | `orders_requests` |
| B9 | `52-mcp-bad-output` | mcp | 502 | `TOOL_OUTPUT_INVALID` | `tools/call` |
| B10 | `60-denied-python` | nothing | 403 | `TOOL_NOT_PERMITTED` | none |
| B11 | `61-denied-rest` | nothing | 403 | `TOOL_NOT_PERMITTED` | none |
| B12 | `62-denied-mcp` | nothing | 403 | `TOOL_NOT_PERMITTED` | none, not even MCP discovery |
| B13 | `70-rest-no-answer` | rest | 502 | `TOOL_OUTCOME_UNKNOWN` | `orders_requests`, after about 2 seconds |

The error answers are the point of those rows. A failed run's answer has no execution ID: find it with `GET /api/v1/executions?agent_id=<agent id>` and save it.

### Restart and read back

1. Press **Ctrl+C** in the PowerShell window.
2. Start again with the **same run tag**:

   ```powershell
   powershell -ExecutionPolicy Bypass -File scripts\demo\m5_demo.ps1 -Serve -RunTag <your run tag>
   ```

3. **Before executing anything**, read what you saved:

| Call | You should see |
|---|---|
| `GET /api/v1/prompts/{id}` | two versions, both published |
| `GET /api/v1/tools/{id}` | the tool, unchanged |
| `GET /api/v1/agents/{id}/versions/1` | the same pins: `tools`, or `runtime_config.prompt` with version 1 |
| `GET /api/v1/executions/{execution_id}` | the same record as before, including `tool_calls` |
| `GET /demo/counters` | all zero: restarting and reading sent nothing |

In `tool_calls`:

| Run | `outcome` | `dispatched` | `tool_version` |
|---|---|---|---|
| B1-B3 | `succeeded` | true | 1 |
| B4-B6 | `not_dispatched` | false | 1 |
| B7-B9 | `output_invalid` | true | 1 |
| B10-B12 | `not_dispatched` | false | null (nothing was pinned) |
| B13 | `outcome_unknown` | true | 1 |

`dispatched: true` means RUN **recorded that it was about to send** the call, before sending it. It is not proof the other side received it. In B13 the test server's counter showed receipt; against a real service you would have to check there. RUN never sends it again.

4. Run the pinned agent once more: `80-python-again` on the python agent. You should get `{"result": {"sum": 9}}` and `add_numbers_calls: 1`.

## Which program does what

| Flow | `python -m run_agentic serve` (standard launcher) | Demo host (`m5_demo.ps1`) |
|---|---|---|
| Register, publish, render, read prompts, tools, agents, executions | yes | yes |
| Execute an `llm` agent with a pinned prompt | yes, with the provider enabled | yes |
| Execute the tool agents | **no**: it registers no Python handler or function | yes |
| Recovery of calls left open by a dead process | yes, at startup | yes, at startup |

The automatic demonstration restarts into the standard launcher to read every record and rerun the prompt agent (steps 13-14), then into the demo host to rerun a tool agent. Killing a host in the middle of a call is covered by an automated test, not by this walkthrough: `tests/integration/postgres/test_pg_m5_restart.py`.

## If something is different

| You see | Meaning |
|---|---|
| `Port 8000 (or 8801, 8802) is in use` | another demo host is still open; press Ctrl+C in its window |
| 409 on a create | you already created it in this run; `GET` the list and copy its ID |
| 409 `VERSION_CONFLICT` or `VERSION_IMMUTABLE` | that step was already done; go to the next one |
| 422 on an agent publish | a tool or prompt it pins is not published yet |
| 404 on execute | wrong ID, or the database was emptied by a test run; start a new run |
