# M6 manual walkthrough: orchestration, recovery and restart (Windows PowerShell and Swagger)

This is the beginner guide for the whole of M6. It takes about 40 minutes. You will publish specialists and supervisors with exact version pins, run sequential, conditional, parallel, nested and handoff workflows, find a failed execution by its correlation ID, send a request twice with an **Idempotency-Key**, interrupt a workflow, **kill the server**, start a new one, read the saved records, resume, and confirm that the finished step ran only once.

The same checks run by themselves in `scripts\demo\m6_demo.ps1` (see "The automatic version" at the end). Only the offline `fake` model, built-in `mock` specialists, one demo Python handler and your own computer are used: no live provider, no `.env`, never `run_agentic_db`.

## Which part needs which server

| Part | Server | Why |
|---|---|---|
| A. Orchestration (sections 2 to 7) | the **standard launcher**, memory backend | built-in `mock` specialists and `workflow` supervisors need nothing else |
| B. Recovery and restart (sections 8 to 12) | the **demo host** `scripts\demo\m6_restart_host.py` on the disposable database `run_agentic_test` | it adds the `nap` handler (a step that uses up time) and lets a step start with 0.5 s left, so "no time for the next step" happens every time; a restart proof needs a database that survives the process |
| What Swagger cannot reproduce reliably | the automated test host | see section 13 |

**Close each server (Ctrl+C in its window) before starting the next one, and close the demo host before you run any database test or the demo script.** The demo host and the automated tests share `run_agentic_test`.

## 1. Start the standard launcher (Terminal 1)

```powershell
New-Item -ItemType Directory -Force "$env:TEMP\run-agentic-walkthrough" | Out-Null
cd "$env:TEMP\run-agentic-walkthrough"
$env:RUN_AGENTIC_REPOSITORY_BACKEND = "memory"
$env:RUN_AGENTIC_LLM_PROVIDERS = "fake"
$env:RUN_AGENTIC_LLM_ALLOWED_MODELS = "fake:*"
py -3.12 -m uv run --project D:\RadiQ\AI-Framework\run-agentic-core --frozen --all-extras python -m run_agentic serve --host 127.0.0.1 --port 8000
```

Open <http://127.0.0.1:8000/docs> (Swagger). Leave this window running.

## 2. A helper and the specialists (Terminal 2)

`Invoke-RestMethod` throws on an error status and hides the body, so this helper returns the status, headers and body of every answer. It also gives every registry key a fresh suffix (`$tag`), so you can run the guide again without clearing anything. Paste it once:

```powershell
$tag = -join ((97..122) | Get-Random -Count 6 | ForEach-Object { [char]$_ })
function Call($Method, $Path, $Body = $null, $Headers = @{}) {
  $p = @{ Uri = "http://127.0.0.1:8000/api/v1$Path"; Method = $Method; ContentType = 'application/json'; Headers = $Headers; UseBasicParsing = $true }
  if ($null -ne $Body) { $p.Body = $(if ($Body -is [string]) { $Body } else { $Body | ConvertTo-Json -Depth 20 }) }
  try { $r = Invoke-WebRequest @p; $status = [int]$r.StatusCode; $text = $r.Content; $h = $r.Headers }
  catch { $r = $_.Exception.Response; $status = [int]$r.StatusCode; $text = $_.ErrorDetails.Message; $h = $r.Headers }
  [pscustomobject]@{ Status = $status; Headers = $h; Body = $(if ($text) { $text | ConvertFrom-Json } else { $null }) }
}
function Publish($Json) {
  $c = Call POST /agents ($Json.Replace('@@', $tag))
  if ($c.Status -ne 201) { throw "register failed: $($c.Status) $($c.Body | ConvertTo-Json -Depth 10)" }
  $id = $c.Body.agent.id
  $p = Call POST "/agents/$id/versions/1/publish" @{ expected_revision = $c.Body.version.revision }
  if ($p.Status -ne 200) { throw "publish failed: $($p.Status)" }
  $id
}
function Run($Id, $Data, $Headers = @{}) { Call POST "/agents/$Id/execute" @{ input = $Data } $Headers }
function Children($Root) { (Call GET "/executions?parent_execution_id=$Root&limit=50").Body.items | Sort-Object started_at | Select-Object agent_key, version, execution_id, status }
```

In Swagger, "register" is `POST /api/v1/agents` (the JSON below, with `@@` replaced by a suffix you choose, for example `demo1`; it appears in every key and in every pin) and "publish" is `POST /api/v1/agents/{agent_id}/versions/1/publish` with `{"expected_revision": 1}`. Save `agent.id` from every register answer.

Publish the five specialists. Every one is a built-in `mock` agent that answers with its validated input as `echo`, so what you send is what you can see. The router's answer must be `alpha` or `beta`; anything else is refused by its output schema. The expected answer to each `Publish` is just the new agent ID (a GUID). Specialists must be published **before** a supervisor pins them.

```powershell
$INTAKE = Publish @'
{"key":"intake-@@","runtime_type":"mock","role":"specialist","config":{"display_name":"intake-@@","input_schema":{"type":"object","properties":{"text":{"type":"string","maxLength":40}},"required":["text"],"additionalProperties":false},"output_schema":{"type":"object","properties":{"echo":{"type":"object"}},"required":["echo"]},"runtime_config":{}}}
'@
```

```powershell
$ROUTER = Publish @'
{"key":"router-@@","runtime_type":"mock","role":"specialist","config":{"display_name":"router-@@","input_schema":{"type":"object","properties":{"route":{"type":"string","maxLength":40}},"required":["route"],"additionalProperties":false},"output_schema":{"type":"object","properties":{"echo":{"type":"object","properties":{"route":{"enum":["alpha","beta"]}},"required":["route"]}},"required":["echo"]},"runtime_config":{}}}
'@
```

```powershell
$ALPHA = Publish @'
{"key":"alpha-@@","runtime_type":"mock","role":"specialist","config":{"display_name":"alpha-@@","input_schema":{"type":"object","properties":{"metric":{"type":"string","maxLength":40}},"required":["metric"],"additionalProperties":false},"output_schema":{"type":"object","properties":{"echo":{"type":"object"}},"required":["echo"]},"runtime_config":{}}}
'@
```

```powershell
$BETA = Publish @'
{"key":"beta-@@","runtime_type":"mock","role":"specialist","config":{"display_name":"beta-@@","input_schema":{"type":"object","properties":{"metric":{"type":"string","maxLength":40},"region":{"type":"string","maxLength":40}},"required":["metric","region"],"additionalProperties":false},"output_schema":{"type":"object","properties":{"echo":{"type":"object"}},"required":["echo"]},"runtime_config":{}}}
'@
```

```powershell
$WRITER = Publish @'
{"key":"writer-@@","runtime_type":"mock","role":"specialist","config":{"display_name":"writer-@@","input_schema":{"type":"object","properties":{"metric":{"type":"string","maxLength":40}},"required":["metric"],"additionalProperties":false},"output_schema":{"type":"object","properties":{"echo":{"type":"object"}},"required":["echo"]},"runtime_config":{}}}
'@
```


## 3. Sequential: intake, then lookup

The supervisor pins `intake-@@` and `alpha-@@` at exact version 1 and runs two steps; the second step reads the first step's answer (`/steps/intake/output/echo/text`). Register and publish it, then execute it:

```powershell
$SEQ = Publish @'
{"key":"seq-@@","runtime_type":"workflow","role":"supervisor","config":{"display_name":"seq-@@","input_schema":{"type":"object","properties":{"text":{"type":"string","maxLength":40}},"required":["text"],"additionalProperties":false},"output_schema":{"type":"object","properties":{"answer":{"type":"object"}},"required":["answer"]},"runtime_config":{"steps":[{"id":"intake","delegate":"intake-@@","input":{"text":"/input/text"}},{"id":"lookup","delegate":"alpha-@@","input":{"metric":"/steps/intake/output/echo/text"}}],"output":{"answer":"/steps/lookup/output/echo"}},"delegates":[{"key":"intake-@@","version":1},{"key":"alpha-@@","version":1}]}}
'@
```

```powershell
$r = Run $SEQ @{ text = "revenue" }
$r.Status                      # 200
$r.Body.output | ConvertTo-Json -Depth 5     # {"answer": {"metric": "revenue"}}
$root = $r.Body.execution_id   # SAVE THIS: the supervisor's execution ID
$r.Body.delegations | Select-Object step, agent_key, version, child_execution_id, outcome
Children $root                 # the same two children, from history; versions are 1
```

Every child is an ordinary execution with its own ID. `delegations[].version` is the **actual specialist version that ran**. `GET /api/v1/executions?parent_execution_id={root}` is how Swagger lists the children.

## 4. Conditional routing: two routes and an invalid choice

```powershell
$ROUTING = Publish @'
{"key":"routing-@@","runtime_type":"workflow","role":"supervisor","config":{"display_name":"routing-@@","input_schema":{"type":"object","properties":{"route":{"type":"string","maxLength":40},"metric":{"type":"string","maxLength":40},"region":{"type":"string","maxLength":40}},"required":["route","metric","region"],"additionalProperties":false},"output_schema":{"type":"object","properties":{"answer":{"type":"object"}},"required":["answer"]},"runtime_config":{"steps":[{"id":"route","delegate":"router-@@","input":{"route":"/input/route"}},{"id":"alpha","delegate":"alpha-@@","input":{"metric":"/input/metric"},"when":{"equals":["/steps/route/output/echo/route","alpha"]}},{"id":"beta","delegate":"beta-@@","input":{"metric":"/input/metric","region":"/input/region"},"when":{"equals":["/steps/route/output/echo/route","beta"]}}],"output":{"answer":{"first_of":["/steps/alpha/output/echo","/steps/beta/output/echo"]}}},"delegates":[{"key":"router-@@","version":1},{"key":"alpha-@@","version":1},{"key":"beta-@@","version":1}]}}
'@
```

```powershell
$count = { param($id) (Call GET "/executions?agent_id=$id&limit=1").Body.total }
$a = Run $ROUTING @{ route = "alpha"; metric = "m1"; region = "north" }
$a.Status; $a.Body.output | ConvertTo-Json -Depth 5      # 200, answer {"metric": "m1"}
Children $a.Body.execution_id                            # router and alpha ONLY
$b = Run $ROUTING @{ route = "beta"; metric = "m1"; region = "north" }
$b.Status; $b.Body.output | ConvertTo-Json -Depth 5      # 200, answer has metric and region
Children $b.Body.execution_id                            # router and beta ONLY
$alphaBefore = & $count $ALPHA; $betaBefore = & $count $BETA
$bad = Run $ROUTING @{ route = "gamma"; metric = "m1"; region = "north" } @{ 'X-Correlation-ID' = "walk-$tag-bad-route" }
$bad.Status                    # 500
$bad.Body.error.code           # AGENT_OUTPUT_INVALID  (the router's answer is not alpha or beta)
(& $count $ALPHA) -eq $alphaBefore; (& $count $BETA) -eq $betaBefore    # True, True: no downstream specialist started
```

## 5. Find a failed execution by its correlation ID

Every answer carries `correlation_id` (it echoes `X-Correlation-ID`; the server makes one if you send none), and so does every history record. The executions list has no correlation filter, so list the failed ones and select yours:

```powershell
$failed = (Call GET "/executions?status=failed&limit=50").Body.items | Where-Object correlation_id -eq "walk-$tag-bad-route"
$failed | Select-Object agent_key, execution_id, status, error_code, correlation_id
```

Expect two records: the router (`AGENT_OUTPUT_INVALID`) and the supervisor that inherited its failure; both share the correlation ID, and the child belongs to the supervisor through `parent_execution_id`. In Swagger use `GET /api/v1/executions` with `status` = `failed` and look for your ID in the answer. Save the supervisor's `execution_id` if you want to read it with `GET /api/v1/executions/{execution_id}`.

## 6. Parallel and nested

```powershell
$FANOUT = Publish @'
{"key":"fanout-@@","runtime_type":"workflow","role":"supervisor","config":{"display_name":"fanout-@@","input_schema":{"type":"object","properties":{"metric":{"type":"string","maxLength":40},"region":{"type":"string","maxLength":40}},"required":["metric","region"],"additionalProperties":false},"output_schema":{"type":"object","properties":{"answer":{"type":"object"},"other":{"type":"object"}},"required":["answer","other"]},"runtime_config":{"steps":[{"parallel":[{"id":"left","delegate":"alpha-@@","input":{"metric":"/input/metric"}},{"id":"right","delegate":"beta-@@","input":{"metric":"/input/metric","region":"/input/region"}}]}],"output":{"answer":{"first_of":["/steps/left/output/echo"]},"other":"/steps/right/output/echo"}},"delegates":[{"key":"alpha-@@","version":1},{"key":"beta-@@","version":1}]}}
'@
```

```powershell
$NESTED = Publish @'
{"key":"nested-@@","runtime_type":"workflow","role":"supervisor","config":{"display_name":"nested-@@","input_schema":{"type":"object","properties":{"text":{"type":"string","maxLength":40}},"required":["text"],"additionalProperties":false},"output_schema":{"type":"object","properties":{"answer":{"type":"object"}},"required":["answer"]},"runtime_config":{"steps":[{"id":"inner","delegate":"seq-@@","input":{"text":"/input/text"}}],"output":{"answer":"/steps/inner/output/answer"}},"delegates":[{"key":"seq-@@","version":1}]}}
'@
```

```powershell
$f = Run $FANOUT @{ metric = "m2"; region = "south" }
$f.Status; $f.Body.delegations | Select-Object step, agent_key, version         # left and right, both version 1
$n = Run $NESTED @{ text = "orders" }
$n.Status; $n.Body.output | ConvertTo-Json -Depth 5                             # answer {"metric": "orders"}
$inner = (Children $n.Body.execution_id).execution_id
Children $inner                # the inner supervisor's own children: intake and alpha
```

The two branches of the parallel group share the supervisor's remaining time (it is not divided). The nested supervisor is a child that has children of its own.

## 7. Terminal handoff, and the pin that holds

```powershell
$HANDOFF = Publish @'
{"key":"handoff-@@","runtime_type":"workflow","role":"supervisor","config":{"display_name":"handoff-@@","input_schema":{"type":"object","properties":{"metric":{"type":"string","maxLength":40}},"required":["metric"],"additionalProperties":false},"output_schema":{"type":"object","properties":{"echo":{"type":"object"}},"required":["echo"]},"runtime_config":{"steps":[{"id":"gather","delegate":"alpha-@@","input":{"metric":"/input/metric"}},{"id":"final","handoff":"writer-@@","input":{"metric":"/steps/gather/output/echo/metric"}}]},"delegates":[{"key":"alpha-@@","version":1},{"key":"writer-@@","version":1}]}}
'@
```

```powershell
$h = Run $HANDOFF @{ metric = "m3" }
$h.Status; $h.Body.output | ConvertTo-Json -Depth 5      # {"echo": {"metric": "m3"}}: the writer's answer is the answer
$h.Body.delegations | Select-Object step, agent_key, version     # gather, then final (the writer)
```

Now give `alpha` a new version 2 and run the sequential supervisor again:

```powershell
$agent = (Call GET "/agents/$ALPHA").Body
$null = Call POST "/agents/$ALPHA/versions" @{ expected_agent_revision = $agent.revision }   # 201: draft v2
$null = Call POST "/agents/$ALPHA/versions/2/publish" @{ expected_revision = 1 }              # 200
(Run $SEQ @{ text = "revenue" }).Body.delegations | Select-Object step, agent_key, version   # still version 1
```

Part A is finished. Press Ctrl+C in Terminal 1.

## 8. Start the demo host (Terminal 1) for part B

```powershell
cd D:\RadiQ\AI-Framework\run-agentic-core
.venv\Scripts\python.exe scripts\demo\m6_restart_host.py --port 8000
```

It uses `run_agentic_test` (already at revision 0006; the host never migrates). In Terminal 2 paste the helper block of section 2 again (a new `$tag`), then publish the specialists the recovery needs:

```powershell
$ROUTER = Publish @'
{"key":"router-@@","runtime_type":"mock","role":"specialist","config":{"display_name":"router-@@","input_schema":{"type":"object","properties":{"route":{"type":"string","maxLength":40}},"required":["route"],"additionalProperties":false},"output_schema":{"type":"object","properties":{"echo":{"type":"object","properties":{"route":{"enum":["alpha","beta"]}},"required":["route"]}},"required":["echo"]},"runtime_config":{}}}
'@
```

```powershell
$ALPHA = Publish @'
{"key":"alpha-@@","runtime_type":"mock","role":"specialist","config":{"display_name":"alpha-@@","input_schema":{"type":"object","properties":{"metric":{"type":"string","maxLength":40}},"required":["metric"],"additionalProperties":false},"output_schema":{"type":"object","properties":{"echo":{"type":"object"}},"required":["echo"]},"runtime_config":{}}}
'@
```

```powershell
$BETA = Publish @'
{"key":"beta-@@","runtime_type":"mock","role":"specialist","config":{"display_name":"beta-@@","input_schema":{"type":"object","properties":{"metric":{"type":"string","maxLength":40},"region":{"type":"string","maxLength":40}},"required":["metric","region"],"additionalProperties":false},"output_schema":{"type":"object","properties":{"echo":{"type":"object"}},"required":["echo"]},"runtime_config":{}}}
'@
```

```powershell
$ROUTING = Publish @'
{"key":"routing-@@","runtime_type":"workflow","role":"supervisor","config":{"display_name":"routing-@@","input_schema":{"type":"object","properties":{"route":{"type":"string","maxLength":40},"metric":{"type":"string","maxLength":40},"region":{"type":"string","maxLength":40}},"required":["route","metric","region"],"additionalProperties":false},"output_schema":{"type":"object","properties":{"answer":{"type":"object"}},"required":["answer"]},"runtime_config":{"steps":[{"id":"route","delegate":"router-@@","input":{"route":"/input/route"}},{"id":"alpha","delegate":"alpha-@@","input":{"metric":"/input/metric"},"when":{"equals":["/steps/route/output/echo/route","alpha"]}},{"id":"beta","delegate":"beta-@@","input":{"metric":"/input/metric","region":"/input/region"},"when":{"equals":["/steps/route/output/echo/route","beta"]}}],"output":{"answer":{"first_of":["/steps/alpha/output/echo","/steps/beta/output/echo"]}}},"delegates":[{"key":"router-@@","version":1},{"key":"alpha-@@","version":1},{"key":"beta-@@","version":1}]}}
'@
```

```powershell
$FIRST = Publish @'
{"key":"first-@@","runtime_type":"python","role":"specialist","config":{"display_name":"first-@@","input_schema":{"type":"object"},"output_schema":{"type":"object"},"runtime_config":{"handler":"nap"}}}
'@
```

```powershell
$SECOND = Publish @'
{"key":"second-@@","runtime_type":"mock","role":"specialist","config":{"display_name":"second-@@","input_schema":{"type":"object","properties":{"seconds":{"type":"number"}},"required":["seconds"],"additionalProperties":false},"output_schema":{"type":"object","properties":{"echo":{"type":"object"}},"required":["echo"]},"runtime_config":{}}}
'@
```

```powershell
$RESUMABLE = Publish @'
{"key":"resumable-@@","runtime_type":"workflow","role":"supervisor","config":{"display_name":"resumable-@@","input_schema":{"type":"object"},"output_schema":{"type":"object"},"delegates":[{"key":"first-@@","version":1},{"key":"second-@@","version":1}],"execution":{"timeout_seconds":1.5},"runtime_config":{"steps":[{"id":"first","delegate":"first-@@","input":{"seconds":"/input/nap"}},{"id":"second","delegate":"second-@@","input":{"seconds":"/input/nap"}}],"output":{"answer":"/steps/second/output/echo"}}}}
'@
```


`first` runs the demo handler `nap` (it sleeps for `seconds`), and `resumable` is a **declarative workflow** that runs `first` then `second` and has only 1.5 seconds. Only declarative (`workflow`) supervisors can be resumed; a Python supervisor can delegate but never resumes.

## 9. A supervisor run in the database, and a duplicate request

```powershell
$r = Run $ROUTING @{ route = "beta"; metric = "m1"; region = "east" }
$r.Status                                  # 200
$root = $r.Body.execution_id               # SAVE: the supervisor run you will look for after the restart
$savedChildren = Children $root            # SAVE: two children (router and beta) with their IDs and versions
$savedChildren | Format-Table

$key = @{ 'Idempotency-Key' = "walk-$tag-0001" }     # 8 to 128 characters of A-Z a-z 0-9 . _ -
$one = Run $RESUMABLE @{ nap = 0 } $key
$two = Run $RESUMABLE @{ nap = 0 } $key
$one.Status; $two.Status                   # 200, 200
$two.Body | ConvertTo-Json                 # execution_id, status, run, duplicate = true
$two.Headers['Idempotency-Replayed']       # true
$two.Body.execution_id -eq $one.Body.execution_id      # True: the same root execution ID
$keyed = $one.Body.execution_id            # SAVE
(Call GET "/executions?agent_id=$FIRST&limit=1").Body.total   # 1: the step ran once
(Run $RESUMABLE @{ nap = 5 } $key).Status            # 409 IDEMPOTENCY_KEY_REUSED: same key, other request
```

In Swagger, **Idempotency-Key** is the header field of `POST /api/v1/agents/{agent_id}/execute` (a text box under the path parameter). A duplicate answers 200 with `"duplicate": true` and the response header `Idempotency-Replayed: true`; it carries no output, because history stores none, so read `GET /api/v1/executions/{execution_id}` for the status. A key on the request is **not** sent to any tool and does not make a tool call safe to repeat.

## 10. Interrupt a workflow after a completed step

`nap = 1.0` makes `first` take one second of the 1.5 the supervisor has, so `second` cannot start:

```powershell
$cut = Run $RESUMABLE @{ nap = 1.0 }
$cut.Status                                # 504
$cut.Body.error.code                       # AGENT_TIMEOUT
$run = (Call GET "/executions?agent_id=$RESUMABLE&status=timed_out").Body.items[0].execution_id
$run                                       # SAVE: the run ID (the first execution of the run)
(Call GET "/executions/$run").Body.run | ConvertTo-Json      # state "suspended", ordinal 1
(Call GET "/executions?agent_id=$FIRST&limit=1").Body.total  # 2: one from section 9, one from this run
```

## 11. Kill the server and prove the records survive

In **Terminal 1** press Ctrl+C (or `Stop-Process -Id (Get-Content $env:TEMP\m6-restart-host.pid) -Force` from Terminal 2 for a crash with no shutdown). Start the host again exactly as in section 8, and wait for "open http://127.0.0.1:8000/docs".

**Before you submit anything new**, read back what you saved. Keep the same Terminal 2 session (your `$root`, `$savedChildren`, `$keyed` and `$run` variables live there), or paste the IDs into the URLs:

```powershell
Compare-Object $savedChildren (Children $root) -Property agent_key, version, execution_id, status   # no output: identical
(Call GET "/executions/$keyed").Body.status        # completed
(Call GET "/executions/$run").Body.run.state       # suspended: still waiting, as before the kill
(Run $RESUMABLE @{ nap = 0 } $key).Body.execution_id -eq $keyed      # True, and header Idempotency-Replayed: true
```

The new process knows the saved supervisor run, its children and their versions, the finished keyed execution, the suspended run and the key. Memory mode cannot do this: its history is lost on restart.

## 12. Resume in the new process and confirm the step ran once

```powershell
$before = (Call GET "/executions?agent_id=$FIRST&limit=1").Body.total      # 2
$res = Call POST "/executions/$run/resume"
$res.Status                                       # 200
$res.Body.run | ConvertTo-Json                    # state "completed", ordinal 2, reused_steps ["first"]
$res.Body.execution_id                            # the NEW execution (the resume); $run is still the run ID
(Call GET "/executions?agent_id=$FIRST&limit=1").Body.total -eq $before    # True: the finished step did not run again
@(Children $run | Where-Object agent_key -eq "first-$tag").Count          # 1 under the original
@(Children $res.Body.execution_id | Where-Object agent_key -eq "first-$tag").Count   # 0 under the resume
(Call POST "/executions/$run/resume").Body.error.code    # RUN_ALREADY_COMPLETED (409)
```

`POST /api/v1/executions/{id}/resume` takes no body; `{id}` is **any** execution of the run. Other answers you may meet: `404` unknown execution; `409 RESUME_NOT_READY` (the owner is still `running`, resumable after reconciliation), `RESUME_IN_PROGRESS` (another resume owns the run; the `X-Execution-ID` header names it), `RESUME_BLOCKED` (a step started without a confirmed success, or its output is gone: final), `RUN_NOT_RESUMABLE` (failed, expired, cleared, or not a workflow). Each resume has its **own fresh deadline** (here 1.5 seconds); suspended time does not count against it; the run's **retention** (default 24 hours from the first request) only decides whether a resume may *start*; and there is no total run-time limit.

Press Ctrl+C in Terminal 1 when you are done. **Do not leave the demo host running when you run database tests or the demo script.**

## 13. What needs the automated test host

| Case | Why Swagger cannot do it reliably | Test (kind of evidence) |
|---|---|---|
| Six simultaneous keyed requests and four simultaneous resumes across two server processes | a person cannot send them at the same instant | `test_simultaneous_requests_with_one_key_to_two_hosts_run_the_workflow_once`, `test_simultaneous_resumes_across_two_processes_let_one_owner_continue` (real processes) |
| A host killed **inside an external call**; an independent receiver keeps counting | needs a Python handler that calls a REST tool and a receiver that outlives the host | `test_a_host_killed_inside_an_external_call_is_never_resumed_or_replayed` (real process): one receipt, resume blocked, no further receipt after reconciliation |
| A failure after a resume undoes the step the first process finished | needs a failing step and a declared compensation | `test_a_failure_after_a_resume_in_a_new_process_undoes_the_step_the_first_process_finished` (real process) |
| Deadline, retention and budget boundaries | needs a controlled clock | `tests/unit/test_resume_recovery.py` (controlled clock) |
| A lost step output, an expired run, an expired key | retention is at least a minute; the owner database role writes the state | `test_injected_*` in `test_pg_runs_resume.py` (injected) |

Run the demo (which includes them) with `powershell -ExecutionPolicy Bypass -File scripts\demo\m6_demo.ps1`.

## The automatic version

`scripts\demo\m6_demo.ps1` runs sections 1 to 12 against real HTTP with new keys every time and prints one `STEP nn PASS` line per check, then runs the evidence tests of section 13 and prints the database revision. `-SkipEvidence` leaves out the tests; `-MemoryOnly` runs part A alone. It starts and stops its own servers on free ports, so close yours first.
