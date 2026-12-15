# M6 Phase 6 walkthrough: request keys and resume (PostgreSQL test database)

For Windows PowerShell and Swagger. About 20 minutes. You send a request with an **Idempotency-Key**, send it again and see that nothing runs twice, let a supervisor run out of time halfway, **resume** it, and confirm that the step that had already finished ran **once**. A second part kills the server and resumes from a new process. Only built-in runtimes, one demo handler and the offline `fake` model are used; no remote service is called. `run_agentic_db` is never touched, no `.env` file is read by you, and no password is typed or printed. The commands were also run by hand against the demo host, and the automatic version of parts 1 to 7 is `test_the_walkthrough_host_proves_idempotency_and_resume_with_one_handler` in `tests/integration/postgres/test_pg_runs_resume.py`.

The database must already be at revision `0006` (the test suite leaves it there; the host never migrates).

## What you can and cannot do by hand

| Case | Where |
|---|---|
| Key, duplicate, conflict, suspend, resume, run-once check, resume after killing the host | **this page** (the demo host `scripts\demo\m6_restart_host.py`) |
| Six simultaneous requests with one key to two server processes; four simultaneous resumes; the "another resume owns the run" answer | **automated test host only** (`test_pg_runs_resume.py`): a person cannot send them at the same instant to two processes |
| A host killed inside an external call, an independent receiver counting real requests, resume refused, nothing replayed | **automated test host only**: it needs a Python handler that calls a REST tool and a receiver that outlives the host |
| A lost step output, an expired run, an **expired Idempotency-Key** (retention is at least a minute) | **automated test only**: they are labelled injections by the owner database role (`test_injected_a_key_can_be_used_again_once_it_has_expired_even_before_the_purge`) |
| A failure after a resume that undoes the step the first process finished (compensation across a resume, with a real host death between the owners) | **automated test host only** (`test_a_failure_after_a_resume_in_a_new_process_undoes_the_step_the_first_process_finished`): it needs a failing step and a declared compensation |
| A stale owner writing after the run changed hands | **automated test only** (`tests/contract/run_contract.py`, independent connections) |

Run them with:

```powershell
cd D:\RadiQ\AI-Framework\run-agentic-core
py -3.12 -m uv run --frozen --all-extras pytest --require-postgres tests/integration/postgres/test_pg_runs_resume.py tests/integration/postgres/test_pg_runs_contract.py -v -p no:cacheprovider
```

## Terminal 1: start the demo host

```powershell
cd D:\RadiQ\AI-Framework\run-agentic-core
.venv\Scripts\python.exe scripts\demo\m6_restart_host.py --port 8000
```

Leave it running. It registers one demo handler, `nap` (sleeps, then returns), and lets a step start only when half a second remains, so the "no time left" case below happens every time.

## Terminal 2: a helper

`Invoke-RestMethod` throws on an error status and hides the body; this helper returns the status, headers and body for every answer. Paste it once:

```powershell
function Call($Method, $Path, $Body = $null, $Headers = @{}) {
  $p = @{ Uri = "http://127.0.0.1:8000/api/v1$Path"; Method = $Method; ContentType = 'application/json'; Headers = $Headers; UseBasicParsing = $true }
  if ($null -ne $Body) { $p.Body = ($Body | ConvertTo-Json -Depth 20) }
  try { $r = Invoke-WebRequest @p; $status = [int]$r.StatusCode; $text = $r.Content; $h = $r.Headers }
  catch { $r = $_.Exception.Response; $status = [int]$r.StatusCode; $text = $_.ErrorDetails.Message; $h = $r.Headers }
  [pscustomobject]@{ Status = $status; Headers = $h; Body = $(if ($text) { $text | ConvertFrom-Json } else { $null }) }
}
function Publish($Body) {
  $c = Call POST /agents $Body
  $id = $c.Body.agent.id
  $null = Call POST "/agents/$id/versions/1/publish" @{ expected_revision = $c.Body.version.revision }
  $id
}
```

(In Swagger, the same calls are `POST /api/v1/agents`, `POST /api/v1/agents/{agent_id}/versions/1/publish` with `{"expected_revision": 1}`, and so on; paste the JSON bodies shown by the PowerShell hashtables.)

## 1. Register three agents

The keys are fixed, so empty the test tables first (running the test suite does that) if you repeat the proof.

```powershell
$schema = @{ type = 'object' }
$slow = Publish @{ key = 'slow-step'; runtime_type = 'python'; role = 'specialist'; config = @{
  display_name = 'Slow step (synthetic)'; input_schema = $schema; output_schema = $schema
  runtime_config = @{ handler = 'nap' }; execution = @{ timeout_seconds = 5 } } }
$quick = Publish @{ key = 'quick-step'; runtime_type = 'mock'; role = 'specialist'; config = @{
  display_name = 'Quick step (synthetic)'; input_schema = $schema; output_schema = $schema } }
$boss = Publish @{ key = 'two-step-boss'; runtime_type = 'workflow'; role = 'supervisor'; config = @{
  display_name = 'Two steps (synthetic)'; input_schema = $schema; output_schema = $schema
  delegates = @(@{ key = 'slow-step'; version = 1 }, @{ key = 'quick-step'; version = 1 })
  runtime_config = @{
    steps = @(
      @{ id = 'first';  delegate = 'slow-step';  input = @{ seconds = '/input/seconds' } },
      @{ id = 'second'; delegate = 'quick-step'; input = @{ after = '/steps/first/output' } })
    output = @{ answer = '/steps/second/output' } }
  execution = @{ timeout_seconds = 1.5 } } }
```

## 2. Send a request with an Idempotency-Key

In **Swagger**, open `POST /api/v1/agents/{agent_id}/execute`, click *Try it out*, paste the supervisor's id as `agent_id`, and type the key into the **`Idempotency-Key`** box (a header field above the request body). In **PowerShell**, it is a header:

```powershell
$key = @{ 'Idempotency-Key' = 'walkthrough-key-0001' }
$first = Call POST "/agents/$boss/execute" @{ input = @{ seconds = 1.0 } } $key
$first.Status          # 504: the first step used 1.0 of the 1.5 seconds, so the second could not start
$first.Body.error.code # AGENT_TIMEOUT
```

An error is expected: this is the run that gets resumed. The error body has no execution ID, so find it, **save it as `$parent`** (always the **original** execution, never a child) and read its run:

```powershell
$parent = (Call GET "/executions?agent_id=$boss").Body.items[0].execution_id
$run = (Call GET "/executions/$parent").Body
$run.status      # timed_out
$run.run.state   # suspended   <- waiting to be resumed
$run.run.run_id  # equals $parent
```

## 3. Send the same request again

```powershell
$again = Call POST "/agents/$boss/execute" @{ input = @{ seconds = 1.0 } } $key
$again.Status                              # 200
$again.Headers['Idempotency-Replayed']     # true
$again.Body                                # execution_id = $parent, status = timed_out, duplicate = True
(Call GET "/executions?agent_id=$boss").Body.total   # 1: nothing new was started
```

No output is returned: RUN stores none. The key is stored only as a hash.

## 4. Same key, a different request

```powershell
$clash = Call POST "/agents/$boss/execute" @{ input = @{ seconds = 2.0 } } $key
$clash.Status             # 409
$clash.Body.error.code    # IDEMPOTENCY_KEY_REUSED  (the original execution is not disclosed)
```

## 5. Resume

In **Swagger**: `POST /api/v1/executions/{execution_id}/resume`, `execution_id` = `$parent`, no body.

```powershell
$resumed = Call POST "/executions/$parent/resume"
$resumed.Status                          # 200
$resumed.Body.run.state                  # completed
$resumed.Body.run.reused_steps           # first   <- not run again
$resumed.Body.run.ordinal                # 2       <- this is the second root execution of the run
$resumed.Body.run.run_id                 # equals $parent
$resumed.Body.execution_id               # a NEW execution id (the resuming one)
$resumed.Body.delegations | Select-Object step, outcome   # only "second": the only step this execution ran
```

## 6. Confirm the finished step ran once

```powershell
(Call GET "/executions?agent_id=$slow").Body.total    # 1: slow-step has exactly one execution, ever
(Call GET "/executions?agent_id=$quick").Body.total   # 1: quick-step ran once (during the resume)
(Call GET "/executions/$parent").Body.delegations | Select-Object step, outcome   # first: succeeded, second: not_dispatched (the original run never started it)
(Call GET "/executions/$($resumed.Body.execution_id)").Body.run.state              # completed, from either id
```

A step that had run again would have a second execution under its agent.

## 7. A completed run cannot be resumed again

```powershell
$late = Call POST "/executions/$parent/resume"
$late.Status; $late.Body.error.code     # 409 RUN_ALREADY_COMPLETED
(Call GET "/executions?agent_id=$slow").Body.total    # still 1
```

## 8. Resume from a new process (a real crash)

Make a second run (new key), but do not resume it yet:

```powershell
$k2 = @{ 'Idempotency-Key' = 'walkthrough-key-0002' }
$null = Call POST "/agents/$boss/execute" @{ input = @{ seconds = 1.0 } } $k2
$parent2 = (Call GET "/executions?agent_id=$boss").Body.items | Where-Object { $_.execution_id -ne $parent } | Select-Object -First 1 -ExpandProperty execution_id
(Call GET "/executions/$parent2").Body.run.state      # suspended
```

Kill the server **with no shutdown hook** (this is what a crash is) and start it again in Terminal 1:

```powershell
Stop-Process -Id (Get-Content $env:TEMP\m6-restart-host.pid) -Force
.venv\Scripts\python.exe scripts\demo\m6_restart_host.py --port 8000
```

Back in Terminal 2:

```powershell
(Call GET "/executions/$parent2").Body.run.state      # suspended: read by the new process
$r2 = Call POST "/executions/$parent2/resume"
$r2.Status; $r2.Body.run.reused_steps                 # 200, first
(Call GET "/executions?agent_id=$slow").Body.total    # 2: one per run, the finished step was not repeated
(Call GET "/executions?agent_id=$boss&limit=10").Body.total   # 4: two originals and two resumes
$key2 = Call POST "/agents/$boss/execute" @{ input = @{ seconds = 1.0 } } $k2
$key2.Headers['Idempotency-Replayed']                 # true: the key survived the restart
```

## What a resume never does

- It does not repeat a step that started without a confirmed success. If the server dies **inside** a step, that run becomes `blocked` after recovery and `POST .../resume` answers 409 `RESUME_BLOCKED`, naming the step. RUN cannot know whether the call was delivered. Only the automated test host can show this with a real external receiver (`test_a_host_killed_inside_an_external_call_is_never_resumed_or_replayed`): one receipt, ever.
- An Idempotency-Key on the first request is not sent to any tool, so it does not make a tool call safe to repeat.
- It does not change the pinned versions, extend the original expiry, raise a limit, or bypass `RUN_AGENTIC_DISABLED_AGENTS`.

## Time, keys and undo, in one place

- **Time.** Every execution, the original and each resume, gets its own fresh deadline (here 1.5 seconds). The hours a run sat suspended do not count against it. What does run out is the run's retention (default 24 hours from the first request): it decides only whether a resume may **start**. A resume that started before the retention ended may keep working after it, limited by its own 1.5-second deadline; if it is cut short, the run cannot be resumed again. A resume never extends the retention, and after it the resume answers `RUN_NOT_RESUMABLE`. There is no total run-time limit: eligibility (retention), the per-execution timeout and the absence of a cumulative allowance are three separate things. The number of steps started and the cost budget belong to the whole run and are never reset.
- **Keys.** Reusing an Idempotency-Key inside its window returns the original execution (`duplicate: true`). After the window (default 24 hours) the key is free again, even though its stored hash row has not been purged: the next request with it starts a **new** execution, whatever its body, and the old one stays in your history. Do not rely on a key to prevent a repeat beyond its window.
- **Undo.** If the supervisor declares `on_error: compensate` and a step fails definitively after a resume, the steps the first execution completed are undone once, newest first, from their original records. In `GET /executions/{id}` the undo entries show `compensates_execution_id` (the first execution) and `compensates` (the step's sequence there). A compensation that may already have been delivered is never repeated.

## Clean up

Ctrl+C in Terminal 1 (or `Stop-Process -Id (Get-Content $env:TEMP\m6-restart-host.pid) -Force`). Running the automated suite empties `run_agentic_test` again.
