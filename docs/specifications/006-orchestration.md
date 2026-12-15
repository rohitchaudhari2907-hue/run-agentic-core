# Specification 006 - Orchestration (M6)

Status: **Phases 1 to 7 implemented and verified (sections 15 and 17): supervisors run sequential, conditional and parallel delegation, nested supervisors and a terminal handoff in memory mode and on PostgreSQL, with delegation retries, declared compensation, request idempotency and checkpoint-and-resume of declarative workflows; version 0.6.0 is prepared locally (not tagged).** Branch `feature/m6-orchestration`, created from the released tag `v0.5.0` (`034bc04`). Decisions: ADR-0020 (orchestration engine), ADR-0021 (delegation contract), ADR-0022 (recovery, retries, idempotency and checkpoints).

## 1. Goal and roadmap acceptance

> Workflows combining sequential, parallel and conditional steps, handoffs and nested workflows run under shared context with timeouts and retries; interrupted runs resume from checkpoints; idempotency keys prevent duplicate side effects. LangGraph is evaluated at the start of this milestone (ADR) and adopted only if justified. (docs/ROADMAP.md, M6)

The M1-M5 guarantees stay: one deadline per execution, history that fails closed, nothing that may have been delivered is silently replayed, no inputs, outputs or prompts in history or logs, no external tracing. M6 adds one bounded exception to the payload rule: the checkpoint store (section 9).

**Out of scope:** a model-driven multi-turn tool loop and model-selected delegation (tracked in the roadmap as a later item), the OpenAI Agents SDK, approvals, authentication and tenants (M8), trace views and metrics (M9), deployments and workflow versioning beyond immutable agent versions (M10), Studio and the agents repository.

## 2. User story (synthetic)

A developer publishes a specialist `datapoint-lookup` and a supervisor `qsuite-supervisor` that pins it at version 1. They execute the supervisor through the existing execute endpoint. The response and the history show which specialist version ran, under which child execution ID, and what was refused. The first phase in which this runs in Swagger is Phase 2 (memory mode).

## 3. Contracts

### 3.1 Roles, runtimes and pins

| Role | Runtime types | `delegates` | Can be delegated to | Can be executed directly |
|---|---|---|---|---|
| `standalone` | any non-`workflow` | none | no | yes |
| `specialist` | any non-`workflow` | none in M6 | yes | yes |
| `supervisor` | `workflow` or `python` | at least one | yes (nesting) | yes |

`AgentConfig.delegates` is a list of exact `{key, version}` pins, at most one per key, with no `latest`. `config_schema_version` is 3 only when it is non-empty, so configurations that do not delegate are stored exactly as in v0.5.0.

A draft checks shape and the table above (a supervisor draft needs at least one pin), not whether pins resolve. **Publication** requires: every pin resolves to a published version of a non-archived `specialist` or `supervisor`; the agent's own key appears nowhere in the pin graph; the number of delegation levels is within `RUN_AGENTIC_ORCHESTRATION_MAX_DEPTH`; every workflow step names a pinned key; every pointer refers to the input or to an earlier step. Eligibility (published, not archived, role) is checked for the **direct** pins only.

Publication and delegation are two different checks:

| When | Checked | Not checked |
|---|---|---|
| **Publication** | eligibility of the direct pins; self-reference and depth over the whole pin graph | whether a pin further down has been archived since its own supervisor was published |
| **Every delegation** (section 3.3) | the one target about to run, again: the pinned version exists and is published, neither it nor its agent is archived, its key is not disabled | anything below that target, which is checked when that target delegates |

A successful publication is therefore no promise that a later delegation is allowed.

Cycles between versions cannot form, because a pin targets an already published, immutable version. At run time the same agent **key** is also refused twice on the call stack.

### 3.2 Who chooses and who executes

Delegation is **deterministic**: a published workflow, or trusted Python code, chooses the delegate. A model may influence the choice only through structured output: an `llm` specialist returns a value of an enum in its output schema, the output is validated, and a `when` condition reads it. A model never names an agent. The offline fake provider gains a model name `choose` that returns the first enum value.

`AgentDelegator` (new, application layer) executes every delegation by running the delegate through the existing `ExecuteRegisteredAgentUseCase`.

| Concern | Single owner |
|---|---|
| Choosing the delegate | workflow configuration or trusted supervisor code |
| Executing and recording the delegation | `AgentDelegator` |
| Model routing, fallback, attempt retries | `LlmGateway`, unchanged (ADR-0016, ADR-0017) |
| Delegation retries | `AgentDelegator`, section 7 |
| Tool retries | none (M5) |
| Deadline | the root use case creates it; children receive a slice (section 10) |
| Usage and cost | the `AttemptLog` of the execution that dispatched the call; a parent's columns hold its own attempts only and tree totals are derived when read |

### 3.3 Executability and operator disablement

Checked immediately before each delegation, before any child record exists:

- an archived agent or delegate version is refused (`DELEGATE_NOT_EXECUTABLE`). This differs on purpose from prompt and tool pins, which keep working when archived (ADR-0018); ADR-0007 governs agents;
- a key listed in `RUN_AGENTIC_DISABLED_AGENTS` (read at startup) is refused (`DELEGATE_DISABLED`).

**Operator disablement covers every execution of that key, at every version:** direct root execution (`AGENT_DISABLED`, no execution record, like an archived agent), delegation, handoff, and the resume of a run whose supervisor or remaining delegate is disabled. It does not block registration or publication, and it does not concern the unregistered `/agents/mock/execute` endpoint.

### 3.4 Identity and context

Each child has its own `execution_id`, generated by the delegator. Children **inherit the correlation ID**, which groups logs only: it can be supplied by a client and reused. The durable parent/child link is the delegation record. The **run ID** is the execution ID of the first root execution and stays the same across resumes.

`ExecutionContext` gains optional `parent`, `agents` (the delegation capability, closed after use like `tools`) and `tree` (limits, budget, call stack). All default to `None`, so existing runtimes and handlers are unchanged. `HandlerRequest` gains an optional `agents`.

Child input is validated against the child's schema before the child is created; child output is validated by the child, and the supervisor's output by the supervisor. Child output is **untrusted data**: it never enters system instructions, configuration, or an agent or tool name. A child receives only the fields the step maps to it.

## 4. Workflow runtime

`runtime_config` of a `workflow` supervisor:

```json
{"steps": [
   {"id": "route", "delegate": "intent-router", "input": {"question": "/input/question"}},
   {"id": "lookup", "delegate": "datapoint-lookup", "input": {"metric": "/input/metric"},
    "when": {"equals": ["/steps/route/output/route", "datapoint"]}},
   {"parallel": [
      {"id": "left", "delegate": "a", "input": {}},
      {"id": "right", "delegate": "b", "input": {}}]},
   {"id": "final", "handoff": "writer", "input": {"facts": "/steps/left/output"}}],
 "output": {"answer": {"first_of": ["/steps/lookup/output", "/steps/left/output"]}}}
```

- **Steps** run in order. Step IDs are unique in the workflow. Conditions are `equals`, `not_equals` and `exists`; there is no expression language. A skipped step creates no delegation and has no output.
- **Handoff** is a terminal delegation: its output becomes the supervisor's output, must satisfy the supervisor's output schema, and `output` is not used on that path.
- **Nesting:** a delegate may itself be a supervisor.
- **State** is the read-only document `{input, steps}`. There is no shared mutable state.
- **What is accepted today (Phases 1 to 3):** `steps` (1 to 16 in all, branches included), each a delegation `{id, delegate, input, when?}`, a group `{parallel: [2 to 16 delegations]}` or a terminal `{id, handoff, input}`; `output`, a mapping of field name to a pointer or to `{first_of: [1 to 8 pointers]}`; and `limits?`. Since Phase 5 a delegation step also accepts `max_attempts` (1 to 3, section 7) and `compensate: {delegate, input}` (section 4.2), and the workflow accepts `on_error` (`fail`, the default, or `compensate`).
- **Conditions (Phase 3):** `when` is exactly one of `{equals: [pointer, literal]}`, `{not_equals: [pointer, literal]}` or `{exists: pointer}`. A literal is a string (at most 128 characters), a number, a boolean or null, and a number never equals a boolean. A pointer that leads nowhere makes `equals` and `exists` false and `not_equals` true. Conditions read the input and earlier steps only.
- **`first_of`:** the value of the first listed pointer that exists. A skipped step has no output, so this is how an output joins alternative branches. When none exists the supervisor's output is invalid (`AGENT_OUTPUT_INVALID`).
- **Handoff placement (checked when the draft is stored and at publication):** the last top-level step; not conditional; not inside a group; its delegate is pinned and an eligible pin (published, not archived, specialist or supervisor, as every pin); and the workflow has no `output`. Its delegate's output schema must equal the supervisor's (`handoff_schema`), because showing that one JSON Schema implies another is not decidable in general; the output is validated again against the supervisor's schema when it runs, and against the delegate's own schema.
- **Limits (Phase 3):** `limits: {max_depth, max_delegations, max_parallel (whole numbers 1 to 64), max_cost_usd (positive)}`. They can only lower the operator's caps; a larger value has no effect. The limits of the **root** supervisor of a run apply to its whole tree; the limits of a nested supervisor apply when that agent is executed as a root. Python supervisors have no `limits` field.
- **Missing values:** a step input whose pointer leads nowhere refuses the delegation (`DELEGATE_INPUT_INVALID`, type `missing`); RUN never dispatches an input other than the declared one. A missing `output` source is `AGENT_OUTPUT_INVALID`.
- **Errors:** a child's error is the supervisor's error, with the same code and status. A child that exceeds its time slice therefore ends the supervisor as `timed_out`.

### 4.1 Parallel steps and merge rules

A `parallel` group holds delegations. Their inputs may read only `/input` and steps completed **before** the group; a pointer to a sibling is refused at publication (`unknown_step`). Each branch writes only `/steps/<its id>/output`. Step IDs are unique across the whole workflow, groups included (`duplicate` at the draft), so two branches can never write the same place: **a conflicting mapping cannot be published**, and the merge is a union, in declaration order regardless of finishing order. At most the run's parallel limit of branches run at once, and the limit counts working delegates across the whole tree (section 10). A branch whose condition is false is skipped.

When a branch fails, **no new branch is launched**. Started branches are not cancelled for that reason, because cancelling one would create an unknown outcome; they are **bounded by the execution's shared deadline**. As built, each child's own time slice ends 0.25 s before that deadline, so a branch still running then ends as `timed_out` (child, delegation and attempt), not `cancelled`; `cancelled` is recorded only when the run itself is cancelled (the server task is cancelled), which cancels every started branch. The group then fails with the first failure in declaration order, and the run is `failed`. A handler that blocks the event loop cannot be interrupted (ADR-0010).

### 4.2 Compensation

A step may declare `compensate: {delegate, input}`. After a definitive workflow failure, compensations of **successful** steps run in reverse order, as ordinary delegations, once, without automatic retry. Steps with an unknown outcome are never compensated automatically. No compensation runs after cancellation, timeout or a crash; history reports what succeeded.

**As built (Phase 5).**

- *Declaring.* `on_error: "compensate"` and at least one `compensate` must appear together (`compensation` at `on_error` otherwise). The compensation delegate must be pinned. Its input may read `/input`, earlier steps and the compensated step's own output (`/steps/<id>/output/...`); it is validated at publication like any step. A handoff cannot declare `compensate`.
- *Which failures it handles.* A definitive failure of a step or branch: a handler or model error, an invalid output, a refusal, a definite tool failure. It does **not** run after `AGENT_TIMEOUT` (the run has no time left), after cancellation, or after a crash (reconciliation never replays anything).
- *Which steps.* The run reads its own stored delegation records and takes the final attempt of each forward step. **If any forward record is `timed_out`, `cancelled`, `outcome_unknown` or still open, no compensation runs at all**: an unknown forward outcome is treated conservatively, because the unknown work might still be in flight. Otherwise exactly the steps whose final attempt `succeeded` are compensated.
- *Order.* Reverse declaration order. The branches of a parallel group are taken in declaration order and then reversed with the rest, one at a time (compensation is sequential; the order is therefore deterministic whatever order branches finished in). A successful branch of a failed group is compensated; the failed branch is not.
- *Records.* Every compensation is a delegation record with `mode: compensation`, `compensates: <sequence of the forward record>` and the compensated step's `step`; it gets its own child execution and counts against the delegation limit. A compensation whose input cannot be built is recorded as a refusal (`mode: compensation`, no child). A compensation is never retried, whatever the step's `max_attempts`.
- *Failure of a compensation.* A failed or timed-out compensation is recorded, the remaining compensations still run, and the **original failure is always the error returned**. A compensation shares the run's deadline: when it is exhausted the compensation is recorded as `timed_out` and the original failure is kept.
- *Reconciliation.* After a crash a compensation that had started reads `outcome_unknown` like any started delegation; neither it nor anything else is replayed, and repeating reconciliation changes nothing.

**As built (Phase 6): compensation after a resume.** A run's compensation covers the whole logical run, not only the execution that failed.

- *Which steps.* The resuming execution reads the stored delegation records of the run's earlier owners (records only, never checkpoints or payloads). A step that an earlier owner completed and this execution reused is undone from **that original forward record**: the compensation record names it with `compensates` (its sequence) and `compensates_execution_id` (the earlier owner's execution; `null` when the forward record is under the same execution). The step is never run again; its stored output feeds the compensation input like any earlier step.
- *Same rules.* Only a definitive failure of the resumed execution compensates; a timeout, a cancellation or a crash never does. Order is reverse declaration order across both owners. If **any** forward step of any owner has no definitive outcome (`timed_out`, `cancelled`, `outcome_unknown`, still open) nothing is compensated. The original failure is always the error returned.
- *Once.* A forward delegation that already has a compensation record, whatever its outcome, is never compensated again: a completed one is done, an `outcome_unknown` one may have been delivered. A run whose compensation was interrupted is `blocked` (final), so a resume cannot reach it; a run that ended `failed` is final too. The test `test_a_compensation_that_already_ran_is_never_run_again` covers the rule at record level, and the interrupted case runs through reconciliation twice.
- *Scope.* Only the run's root executions share this: a nested workflow reads only its own records. A compensation of a step run under an earlier owner is a delegation like any other: it counts against the delegation limit and gets its own child execution.

## 5. Trusted Python supervisors

Their control flow is code and cannot be reconstructed from records. Policy:

- they may delegate through `request.agents`, to pinned keys only, sequentially or concurrently within the branch limit;
- the interface closes when the handler returns or the execution ends: later calls raise `DELEGATE_NOT_PERMITTED`, and a child still running then is cancelled and recorded as `cancelled`;
- they get the same delegation records, limits, budget reservations and reconciliation as workflows;
- **they are not resumable** (`RUN_NOT_RESUMABLE`), no checkpoint payload is stored for them, and they have no step retry or compensation;
- a Python supervisor used as a delegate is treated as one opaque leaf step (section 8).

A developer who needs resume uses a `workflow` supervisor.

## 6. Delegation events

Four distinct events, each durable:

| # | Event | Written | What its **absence** proves |
|---|---|---|---|
| 1 | **Child created**: delegation record and child execution record, one transaction | before anything runs | no child exists; nothing happened |
| 2 | **Handler started**: mark committed before the child runtime is invoked; if it cannot be stored the runtime is not invoked | before the delegate runs | the delegate never ran (it is invoked only after this commit) |
| 3 | **External delivery**: model attempt or tool call announced `in_flight` (existing records) | before each dispatch | **nothing.** Trusted Python code can do I/O that RUN never records |
| 4 | **Resolved**: the child's terminal write resolves the delegation in the same transaction | when the child ends | the outcome is not known from this record |

Delegation outcomes: `succeeded`, `failed`, `timed_out`, `cancelled`, `not_dispatched` (refused, or never started) and `outcome_unknown` (the child did not complete, and it was interrupted or one of its model attempts or tool calls is `outcome_unknown`). A child that completes with a valid output is `succeeded`, even if its handler caught an unknown tool outcome; that call stays visible in the child's history. In the API `dispatched` means "the handler-start mark exists".

A refusal is recorded on the parent with outcome `not_dispatched`, its code and no child. At most four refusals or children per allowed delegation are recorded for one supervisor; further calls raise `DELEGATION_LIMIT_EXCEEDED` unrecorded.

**Reconciliation** processes a stale tree in one transaction:

1. a delegation whose child already has a terminal status is resolved from that status;
2. a delegation that was created but never started becomes `not_dispatched`, and its child `failed` with `DELEGATION_NOT_STARTED`;
3. a started delegation with a `running` child becomes `outcome_unknown`, and the child `interrupted`.

The start mark and reconciliation are compare-and-swaps on the same state, so only one can win.

## 7. Retries

- **Model attempts:** unchanged M4 contract. The gateway retries definitive rejections (for example a rate limit) and never an ambiguous outcome.
- **Delegations:** off by default; a workflow step may set `max_attempts` up to 3, further capped by the operator setting `RUN_AGENTIC_ORCHESTRATION_MAX_STEP_ATTEMPTS` (1 to 3, default 3; 1 disables retries everywhere). A retry is allowed **only when the delegate's handler provably never started** and the failure is transient: the delegate could not be read, or the creation or start mark could not be stored. Nothing after the start mark is retried, including timeouts, model errors and tool errors.
- Deterministic refusals (not permitted, invalid input, disabled, archived, limits) are never retried.
- Each retry is a new delegation record with `retry_of`, and counts against the run's delegation limit.

**As built (Phase 5).** Positive evidence is all of: (1) the failure is a storage-unavailable error raised by RUN itself; (2) the child's start mark was never written in this process (`ChildStart.invoked` is false; it turns true only after the mark is committed, just before the handler is called); and (3) the first attempt is **durably confirmed** `not_dispatched`: its refusal was stored, or, if its child had been created, the stored record reads `not_dispatched`. If the attempt cannot be recorded, RUN **fails closed**: it raises the original error and starts no further attempt, so an untraceable retry never exists. A missing record alone is not evidence. Each retry has its own delegation record (`attempt` 2 or 3, `retry_of` = the sequence of the attempt it follows, even when that attempt has no child), is checked against the original deadline, the tree's delegation limit and the shared budget again, and waits 0.05 s. Python supervisors get no retries. Provider retries remain the gateway's (ADR-0016/0017); tool calls are never retried: a lost tool response is `TOOL_OUTCOME_UNKNOWN`, one receipt, no retry and no compensation.

A missing tool record, a tool or agent marked idempotent, or an idempotency key alone is **not** sufficient evidence to replay work that may have been delivered.

## 8. Checkpoint and resume

Only runs whose root is a `workflow` supervisor can resume.

**Run states:** `running`, `suspended` (resumable), `blocked`, `completed`, `failed`, `expired`. A run that ends by a definitive error is `failed`. A run that ends by crash, cancellation or timeout is `suspended` if **every leaf step that started also succeeded and its output is retained**, and `blocked` otherwise. A leaf is any delegate that is not a `workflow`; a nested `workflow` is transparent, so its own steps are evaluated and it is re-entered on resume.

**Atomic step completion:** the child's `completed` status, the delegation's `succeeded` outcome and the step's checkpoint are one transaction. If it fails, the workflow starts no further step.

**Resume** (`POST /api/v1/executions/{id}/resume`, any execution of the run):

1. refused while the owning execution is still `running` (`RESUME_NOT_READY`): a crashed run is resumable only after reconciliation, which needs the deadline plus the recovery grace period to have passed;
2. refused if the run is `blocked` (`RESUME_BLOCKED`), `completed` (`RUN_ALREADY_COMPLETED`), `failed`, `expired` or not a workflow (`RUN_NOT_RESUMABLE`), or if the pinned supervisor version is no longer executable or is disabled;
3. **claim:** one transaction changes `suspended` to `running`, increments the run's fencing number and inserts the new root execution record. Exactly one caller wins; others get `RESUME_IN_PROGRESS`;
4. every later write by the owner (child creation, start mark, checkpoint, reservation) is conditional on its fencing number, so an old owner that wakes up cannot start anything;
5. **completed steps are reused**, not executed: their stored outputs feed the remaining mappings and conditions, which therefore take the same branches. The new execution lists them as `reused`.

A fencing number cannot recall a request already on the wire. That is why a started step without success blocks.

In M6 `blocked` is final: RUN offers no way to declare that a write did or did not happen. An operator checks the target system and, if appropriate, submits a new execution.

## 9. Checkpoint contents, bounds and deletion

- **Stored:** the run's root input and the validated output of each successful step. Nothing else: no prompts, rendered text, tool arguments or results, model transcripts or provider messages. A step output may itself contain sensitive data.
- **Bounds:** each entry is within the existing payload limit (64 KiB); a run has at most 1 + 16 entries, so about 1.1 MiB.
- **Never** copied into execution history, logs, errors or traces, and not returned by any endpoint.
- **Kept or cleared, by run state.** Clearing sets the payload column to `NULL`, so the runtime role still needs no `DELETE`.

  | Run state | Checkpoints |
  |---|---|
  | `running` | kept |
  | `suspended` (interrupted, cancelled or timed out, and eligible for resume) | **kept** until the run expires |
  | `completed`, `failed`, `blocked` | cleared in the same transaction that sets the state |
  | `expired` | cleared by the next cleanup pass |

- **Expiry** is fixed when the run is created: creation plus `RUN_AGENTIC_ORCHESTRATION_CHECKPOINT_RETENTION_SECONDS` (default 86400, maximum 7 days). A resume does not extend it. A running execution is never cleared under its feet; resume checks the expiry itself, whether or not a cleanup has run. Cleanup runs in the startup pass and in `reconcile-executions`, after reconciliation; there is no scheduler, so expired bytes can remain until one of them runs.
- **Limitation:** clearing is logical. Database write-ahead log, dead tuples and backups may still hold the bytes.

## 10. Deadlines, limits and budget

**Deadlines.** Every root execution, original or resume, gets `min(server timeout, supervisor timeout)`. A child gets `min(its own timeout, parent remaining - reserve)` and none starts with less than the minimum slice. Parallel branches share the same remaining time; it is not divided. Back-off draws on it too. Retention bounds the wall-clock life of a run.

**As built (Phase 6): what belongs to an execution and what to the run.**

| Belongs to | What | Across a resume |
|---|---|---|
| **One execution** (the original or a resume) | the deadline: `min(server timeout, supervisor timeout)` measured from that execution's own start, and the slices of its children | **fresh** each time, computed from today's server timeout and the stored version's timeout (an operator who lowers `RUN_AGENTIC_EXECUTION_TIMEOUT_SECONDS` tightens the next resume). Suspended time, whether seconds or hours, is **not** counted against it |
| **The logical run** | the delegation count, the cost budget with its reservations, the tree limits (depth, delegations, parallel branches), the expiry | **kept**: the count and the reservations accumulate and are never reset; each limit is the stricter of the value stored with the run and today's operator cap, so a cap can only tighten; the expiry is fixed at creation and a resume does not extend it |

There is **no run-wide time allowance**: a run may spend many executions' worth of time as long as it is resumed within its retention. **Retention is separate from execution time.** Suspended time counts against the expiry (`creation + RUN_AGENTIC_ORCHESTRATION_CHECKPOINT_RETENTION_SECONDS`) and never against a deadline. **Three different clocks.** (1) *Resume eligibility* is the run's expiry: a resume is only **claimed** while `now < expires_at` and the run is `suspended`. (2) *Per-execution timeout* is the deadline above, set when an execution starts. (3) There is **no cumulative run-time allowance**. At the boundary: a resume claimed one second before the expiry **may keep working past it**: expiry never cuts off a claimed (`running`) run and cleanup never touches one. What bounds that execution is its own deadline. If it completes the run is `completed`; if it ends `timed_out` with every started step finished the run is `suspended` past its expiry, and **any later resume is refused** (`RUN_NOT_RESUMABLE`; the refused claim marks the run `expired` and clears its checkpoints, as does the next cleanup pass). A step that was still running at the deadline blocks the run instead (final). Evidence: `test_a_resume_claimed_just_before_expiry_may_finish_after_it`, `test_work_past_the_expiry_ends_at_its_own_deadline_and_cannot_be_resumed_again`, `test_retention_is_the_only_wall_clock_bound_on_a_run`.

Only created children count against the delegation allowance, as in a live run: a refusal has no child and uses none (Phase 6 review fixed the resume claim, which had counted refusals). Evidence: `tests/unit/test_resume_recovery.py` (controlled clock, two resumes).

**Limits** (operator caps; a supervisor may set lower values): depth 3, delegations per run 16, parallel branches 4, the same key once on the stack. Depth, count and budget accumulate across resumes; time does not.

**Tree budget** (only when the operator or the supervisor sets one; the stricter wins). The M4 per-execution pre-flight is unchanged. In addition, a durable **reservation** keyed by `(execution_id, attempt_number)` is created in the same transaction as the attempt announcement, with the run locked, holding the worst-case cost. If the sum would exceed the budget, or the route has no price, the attempt is not dispatched (`LLM_BUDGET_EXCEEDED`). Settlement replaces the worst case with the estimate only when usage is known; unknown usage and crashes keep the worst case. Reservations are never reset by a resume.

**As built (Phase 2, memory mode):**

- A child starts only if the parent has at least 0.1 s left after a 0.25 s reserve (fixed values, not settings); otherwise the delegation is refused with `AGENT_TIMEOUT`.
- The delegation count covers every child in the tree. The concurrency limit applies to each supervisor execution separately, not to the tree.
- The run budget (`RUN_AGENTIC_ORCHESTRATION_MAX_COST_PER_RUN_USD`) is enforced where cost arises, on each model attempt of the tree, not when a delegation is made. It is held in process memory. A refused attempt is `not_dispatched` in the child, and the delegation is `failed`.
- Limits come from the operator, lowered by a `workflow` supervisor's `limits` (Phase 3).
- A nested supervisor runs because it is an ordinary delegate (Phase 3 adds tests for depth, count and concurrency across the tree).
- **A client that disconnects does not cancel a run.** It continues to its deadline, as every execution did before M6. A run is cancelled when the server task running it is cancelled, and its running child with it.

## 11. Three kinds of duplicate protection

They solve different problems. None implies another.

| Mechanism | Stops | Scope | Does not stop | In M6 |
|---|---|---|---|---|
| **Request deduplication** (11.1) | the same request starting a second run | one agent and key, until expiry | a new or missing key, or an expired one | Phase 6 |
| **Completed-step reuse** (section 8) | a resume executing a step that succeeded | one run | a new submission; steps without a confirmed success (the run is blocked) | Phase 6 |
| **External side-effect deduplication** (11.3) | the target applying a delivery twice | a target that guarantees it | anything sent to other targets | **no** |

### 11.1 Request deduplication (Phase 6)

Optional `Idempotency-Key` header (8-128 characters of `[A-Za-z0-9._-]`) on execution of any registered agent.

- **Scope:** agent ID and key. There are no principals until M8, so every caller of one agent shares the key space, and a caller who repeats another's key and input learns that execution's ID and status.
- **Fingerprint:** a hash of the requested version (as sent) and the input. RUN stores the two hashes, never the key or input, in the same transaction as the root execution record.
- **Expiry:** `RUN_AGENTIC_IDEMPOTENCY_RETENTION_SECONDS` after creation (default 86400, maximum 7 days). An entry is never removed while its original execution is still `running`. After expiry the key is new, and reusing it starts a new run that can repeat side effects. In memory mode entries are lost on restart.

**As built (Phase 6), observed on PostgreSQL.** An expired key is free **before** any purge: its `execution_requests` row is still present (hashes only) and the next request with the key **takes it over** in the same transaction that creates the new execution (the row is updated, never duplicated, and then points at the new execution). That holds for the same request and for a different one: a different fingerprint after expiry is not a conflict. The old execution stays in history untouched. A key whose original is still `running` is never taken over, however old. Before expiry the same request is a duplicate (`200`, `Idempotency-Replayed: true`, the original execution and its current status, no stored response body) and a different request is `409 IDEMPOTENCY_KEY_REUSED`. A purge by the owner role only removes rows nobody asks for any more. Evidence: `test_injected_a_key_can_be_used_again_once_it_has_expired_even_before_the_purge`.

| Situation | Response | Runs anything? |
|---|---|---|
| New key | normal | yes |
| Same key and fingerprint, **whatever the original's status, including still running** (also two simultaneous first requests: exactly one starts) | 200 `{execution_id, status, run, duplicate: true}` with the **original** execution ID and its current status, header `Idempotency-Replayed: true`. No output: history holds none | no |
| Same key, different fingerprint | 409 `IDEMPOTENCY_KEY_REUSED`; the original ID is not disclosed | no |

A request refused before an execution record exists (unknown or disabled agent) does not consume the key. An interrupted original is continued with resume, not by sending the request again.

### 11.2 Blocked runs: inspecting the target

`blocked` is final. Before submitting anything new:

1. `GET /api/v1/executions/{id}` shows which step is `outcome_unknown` and the child execution ID; the child shows the tool key, version and outcome.
2. The pinned tool version (`GET /api/v1/tools/{id}/versions/{n}`) names the connection and, for REST, the method and path, or for MCP the remote tool.
3. In the **target system's own records**, look for that operation between the child's `started_at` and `completed_at`, matching business values from the request you sent. RUN stores no arguments, keeps no per-call timestamp in the API and sends the target no execution or correlation ID, so it cannot identify the record for you.

**A fresh submission can repeat the side effect.** It is a new run with new execution IDs: no checkpoint is reused, every step runs again, including writes that did succeed, and the target is given nothing that lets it recognise a repeat. A new idempotency key only protects the new request against itself. (Sending the old key returns the old execution and runs nothing.) Submit again only when repeating every write is acceptable or the target shows it did not happen; otherwise finish the work in the target system.

### 11.3 External side-effect deduplication (contract only; not in M6)

Replaying a delivery whose result is unknown is safe only if the **target** refuses the duplicate. Before RUN may ever do it, all of these must hold:

1. the operator declares on the named connection that the target deduplicates, with the header name and its retention;
2. RUN derives the key from the run, step and call number, and stores it with an argument fingerprint **before** the first dispatch;
3. a replay uses the identical key and arguments, within the target's retention;
4. the target guarantees: same key and body gives the original result and one effect; concurrent duplicates give one effect; same key with a different body is rejected, which RUN treats as a definitive rejection;
5. conformance tests against a test service prove all of item 4;
6. direct I/O by trusted Python code is never covered.

## 12. Worked example: a write, lost contact, two resume requests

Workflow: `lookup` (read), `record` (a specialist whose tool writes to a test service), `summarise`.

1. `POST .../execute` creates execution **E1**; the run ID is E1.
2. `lookup`: child **C1** created, started, completed. One transaction stores C1 `completed`, delegation 1 `succeeded` and the checkpoint.
3. `record`: child **C2** created and started. Its tool call is announced `in_flight`. The service applies the write. **The process is killed** before the answer is handled.
4. Restart. Until E1's deadline plus grace (default 30 s + 300 s) has passed, E1 still reads `running` and resume answers `RESUME_NOT_READY`. Resume does not reconcile by itself.
5. After that, the startup pass or `reconcile-executions` records: tool call `outcome_unknown`, `dispatched = true`; C2 `interrupted`; delegation 2 `outcome_unknown`; E1 `interrupted`; run `blocked`; checkpoint payloads cleared.
6. Callers A and B both send `POST /api/v1/executions/E1/resume`. **Both get 409 `RESUME_BLOCKED`.** No execution is created, nothing runs, and the service still has exactly one write.

```json
{"error": {"code": "RESUME_BLOCKED", "message": "The run cannot be resumed safely.",
  "correlation_id": "...",
  "details": [{"loc": ["steps", "record"], "msg": "The step started and has no confirmed success.",
               "type": "outcome_unknown"}]}}
```

The operator opens `GET /api/v1/executions/E1` (provisional fields):

```json
{"execution_id": "E1", "status": "interrupted", "run": {"run_id": "E1", "state": "blocked"},
 "delegations": [
   {"sequence": 1, "step": "lookup", "outcome": "succeeded", "dispatched": true, "child_execution_id": "C1"},
   {"sequence": 2, "step": "record", "outcome": "outcome_unknown", "dispatched": true, "child_execution_id": "C2"}]}
```

`GET /api/v1/executions/C2` shows the tool call, `outcome_unknown`. If only the connection dropped while the process stayed alive, the same result is reached at once: C2 fails with `TOOL_OUTCOME_UNKNOWN`, delegation 2 is `outcome_unknown` and the run is `blocked`.

**Contrast: the kill happens after step 2 and before `record` started.** Reconciliation leaves the run `suspended` (a created but unstarted C2 is closed as `not_dispatched`). A and B resume together: A wins the claim, creates **E2**, reuses `lookup`, runs `record` once and `summarise` once. B gets 409 `RESUME_IN_PROGRESS` with `X-Execution-ID: E2`. A later request gets `RUN_ALREADY_COMPLETED`.

**As built (Phase 3, memory mode):**

- **Places for working delegates.** The run has `max_parallel` places, shared by the whole tree. A delegate that is not a supervisor takes one before its child is created and returns it when the child's task ends; a delegate waits for a place for at most the time a child could still use (remaining time minus the 0.25 s reserve and the 0.1 s minimum slice) and is then refused with `AGENT_TIMEOUT`, creating no child. A supervisor waiting for its own children holds no place, so nested supervisors make progress even when the cap is one. A group never starts more branches than the cap, and a Python supervisor that calls more delegates at once than the cap is refused for the excess (`DELEGATION_LIMIT_EXCEEDED`, Phase 2).
- **Deadline.** Branches share the remaining time; it is not divided. A child's slice is `min(its own timeout, parent remaining - 0.25 s)`. A child with a shorter timeout of its own ends the group's wait for it earlier; a child without one ends 0.25 s before the supervisor's deadline. Both fail the supervisor with the child's code (`AGENT_TIMEOUT`, so the supervisor is `timed_out`).
- **Budget.** Every model attempt of the tree reserves its worst case against the one run budget with no `await` between the check and the reservation, so two siblings cannot both spend the same remainder; the loser is `not_dispatched` (`LLM_BUDGET_EXCEEDED`). The gateway owns the attempts and their retries.
- **Disconnect is not cancellation.** An HTTP client that disconnects does not cancel the run (shown with `curl --max-time`); a cancelled server task cancels the run, its started branches and its children.

## 13. API and settings (provisional)

- Execution responses gain `parent {execution_id, sequence, depth}`, `delegations[]` and `run {run_id, state, resumed_from}`; all additive and `null` for standalone runs. `GET /api/v1/executions` gains `parent_execution_id`.
- `POST /api/v1/executions/{id}/resume`; optional `Idempotency-Key` on execute (section 11.1).
- Errors keep the existing envelope `{"error": {code, message, correlation_id, details}}`. It has no execution ID field; find a failed run by listing executions for the agent and matching `correlation_id`.
- New codes: `ORCHESTRATION_UNAVAILABLE`, `AGENT_DISABLED`, `DELEGATE_NOT_PERMITTED` (403), `DELEGATE_NOT_EXECUTABLE`, `DELEGATE_DISABLED`, `DELEGATE_INPUT_INVALID` (422), `DELEGATION_LIMIT_EXCEEDED`, `IDEMPOTENCY_KEY_REUSED` (409), `RESUME_NOT_READY`, `RESUME_IN_PROGRESS`, `RESUME_BLOCKED`, `RUN_ALREADY_COMPLETED`, `RUN_NOT_RESUMABLE`.
- Settings that exist: `RUN_AGENTIC_DISABLED_AGENTS` and `RUN_AGENTIC_ORCHESTRATION_MAX_DEPTH` (1-10, default 3), `_MAX_DELEGATIONS` (1-64, 16), `_MAX_PARALLEL_BRANCHES` (1-16, 4), `_MAX_STEP_ATTEMPTS` (1-3, 3; Phase 5), `_MAX_COST_PER_RUN_USD` (unset). Delegation responses gain `mode` (`forward`/`compensation`), `attempt`, `retry_of` and `compensates` (Phase 5). Phase 6: `RUN_AGENTIC_ORCHESTRATION_CHECKPOINT_RETENTION_SECONDS` (60-604800, default 86400) and `RUN_AGENTIC_IDEMPOTENCY_RETENTION_SECONDS` (60-604800, default 86400). As built, the execute response also gains `run {run_id, state, ordinal, resumed_from, reused_steps}`; the duplicate response is `{execution_id, status, run, duplicate: true}` with `Idempotency-Replayed: true`; a resume error that concerns another execution (`RESUME_IN_PROGRESS`) names the owner in the `X-Execution-ID` header.
- Status codes: `AGENT_DISABLED`, `DELEGATE_NOT_EXECUTABLE` and `DELEGATE_DISABLED` are 409; `DELEGATE_NOT_PERMITTED` 403; `DELEGATE_INPUT_INVALID` and `DELEGATION_LIMIT_EXCEEDED` 422. `delegations` is returned by the execute response and by `GET /executions/{id}`, not by the list.

## 14. Persistence

Revision `0003` already allows the three roles, an additional `delegates` key in `agent_versions.config`, and child runs as ordinary execution rows with their own attempts and tool calls. It cannot list refused delegations, find a child's parent, or close them atomically on reconciliation.

- **`0004` (Phase 4, built):** `agent_delegations`: primary key parent execution and sequence; step, target key, version and version ID, unique nullable child execution ID, depth, state `created`/`started`/`resolved`, outcome, safe error code, three timestamps; no payload column; a partial index of unresolved links for reconciliation; a trigger that allows only forward transitions and never changes a resolved row; `SELECT, INSERT, UPDATE` for the runtime role only. **Deviation from the plan above, recorded here:** `run_id`, `mode` and `retry_of` are not in `0004` (nothing writes them before Phases 5 and 6), and `run_budget_reservations` is deferred as well: a reservation can only be read after a restart by a resume, which arrives in Phase 6, so a table in `0004` would be written and never read. The shared budget stays in process memory, as in Phases 2 and 3.
- **`0005` (Phase 5, built):** additive columns on `agent_delegations`: `attempt` (1 to 3), `retry_of`, `mode` (`forward`/`compensation`) and `compensates`, backfilled for existing rows (`attempt` 1, `mode` forward, links null; defaults then dropped, so every writer states them). Composite foreign keys `(parent_execution_id, retry_of)` and `(parent_execution_id, compensates)` to the same table, so a link can only name a record of the same parent; checks: attempt range, `retry_shape` (attempt 1 has no `retry_of`, later attempts have one), `retry_order` (it points to an earlier sequence), compensation shape and order, and a compensation is never a retry. The trigger function is replaced so the four new columns, like the rest of the identity of a record, are immutable. The guarded downgrade restores the `0004` function and drops the columns (disposable database only). **Where the earlier deferrals went:** `mode` and `retry_of` are in `0005` (they are consumed by Phase 5); `run_id`, `run_budget_reservations`, checkpoints and request idempotency are Phase 6 and use `0006`. The docstring of the committed `0004` file still says these arrive with `0005`: committed history is not rewritten, this section is authoritative. Existing `0004` rows stay readable (attempt 1, forward).
- **`0006` (Phase 6, built):** five new tables and no change to an existing table or row (history written under `0004` and `0005` stays readable; an older supervisor execution simply has no run). `workflow_runs` (one row per resumable run: state, owner execution, fencing number, fixed expiry, the limits it was created with, delegations made by earlier owners), `workflow_run_executions` (the root executions of a run: the original and each resume), `workflow_checkpoints` (the run input under the key `$input` and each successful step's output: the only table with payloads; clearing sets `payload` to `NULL`), `execution_requests` (scoped key hash, fingerprint hash, execution, expiry; never the key or the input) and `run_budget_reservations` (worst-case cost held by `(execution_id, attempt_number)`). Triggers keep identity columns and a closed run immutable, the fencing number from decreasing and a cleared checkpoint cleared. The runtime role has `SELECT, INSERT, UPDATE` on each, no `DELETE`. The downgrade drops the five tables and is guarded. **Deviations, recorded:** `run_id` lives in `workflow_runs` and `workflow_run_executions`, not as a column of `agent_delegations` (that table is unchanged); the fencing number and the ordinal of a root execution are the same number; expired `execution_requests` rows are replaced when the key is reused but never deleted (no `DELETE` privilege; see `docs/database/operations.md`).

**`0006` also adds one nullable column and a generated one to `agent_delegations`** (Phase 6 review): `compensates_execution_id` (the execution that holds the forward delegation a compensation undoes, when it is not the record's own parent) and `compensates_parent` (generated: `COALESCE(compensates_execution_id, parent_execution_id)`). The foreign key `fk_agent_delegations_compensates` is replaced by one on `(compensates_parent, compensates)`, so every existing link still validates and no existing row changes; `ck_agent_delegations_compensation_order` is relaxed for the cross-parent case and `ck_agent_delegations_compensation_parent` is new; the immutability trigger now guards the new column. The guarded downgrade removes the delegation records that name another parent (revision `0005` cannot represent them; their child executions stay).

`agent_executions` does not change. Upgrades are additive; downgrades are destructive and guarded as in `0001`-`0003`. Migrations remain explicit commands.

**Rolling back the application to v0.5.0 is not safe once a supervisor configuration is stored, even though Alembic is still at `0003`.** Phase 1 writes `config_schema_version` 3 for a configuration with delegates, and v0.5.0 accepts at most 2. In v0.5.0 the agent still appears in the agent list, but every operation that loads its versions (read, edit, publish, execute) fails with a persistence error. The revision number does not show this, so it cannot be used to judge compatibility. Published versions are immutable and RUN offers no in-place conversion: stay on the newer release, or restore a backup taken before the first supervisor was stored. Configurations without delegates are unaffected.

## 15. Phases

| Ph | Deliverable | Stopping point |
|---|---|---|
| 0 | This specification, ADRs 0020-0022, offline LangGraph spike, documentation corrections | review |
| 1 | Roles, `delegates` pins, `workflow` configuration validation, publication checks | supervisors can be published, not executed |
| 2 | `AgentDelegator`, sequential `workflow`, `HandlerRequest.agents`, disablement, limits, memory records and API | the user story in Swagger, memory mode |
| 3 | Conditions, parallel, nesting, handoff, router enum, fake `choose` | execution shapes complete in memory |
| 4 | Revision `0004`, PostgreSQL delegations, tree reconciliation, process-kill tests (done) | durable execution tree |
| 5 | Revision `0005`, pre-dispatch retries, `on_error` and compensation (done, committed locally) | failure handling |
| 6 | Revision `0006` (runs, checkpoints, reservations, request idempotency), checkpoint and resume, request deduplication (built, awaiting acceptance) | roadmap acceptance coverable |
| 7 | Demo script, walkthrough, acceptance review, version `0.6.0` | awaiting release approval |

Until Phase 2 every supervisor execution was refused; until Phase 4 it was refused in PostgreSQL mode (`ORCHESTRATION_UNAVAILABLE`). Since Phase 4 supervisors execute on both backends. Every phase: full suite and Ruff, coverage at least 90%, offline providers and loopback services only, M5 demonstration still passing, `run_agentic_db` untouched.

### 15.1 Phase 1 acceptance criteria

1. `supervisor` and `specialist` agents can be registered; `GET /api/v1/runtimes` lists `workflow`.
2. The role, runtime and `delegates` rules of section 3.1 are enforced with 422 errors naming locations only.
3. Drafts check shape only. Publication rejects an unknown, draft, archived or `standalone` pin, a duplicate key, the agent's own key anywhere in the pin graph, excess depth, an unpinned step target and a forward or unknown pointer; a valid supervisor publishes.
4. `config_schema_version` is 3 only with delegates; a v0.5.0-shaped configuration is stored byte-identically.
5. Executing a supervisor is refused with `ORCHESTRATION_UNAVAILABLE` and no execution record. Specialists and standalone agents execute as before.
6. The new `AgentRepository.find_version` passes the contract suite in memory and on `run_agentic_test`.
7. No migration; `/api/v1/agents/mock/execute` unchanged; the OpenAPI difference is additive; full suite and Ruff pass with coverage at least 90%; `uv.lock` unchanged.

**Met.** Evidence: `test_orchestration_domain.py`, `test_delegate_pins.py`, `test_supervisors_api.py`, `test_supervisor_execution_boundary.py`, `test_v050_config_compatibility.py`, the three `find_version` cases of the repository contract, `test_pg_supervisors.py` and `test_openapi_compatibility.py`.

OpenAPI changes against v0.5.0, all schemas, no operation: new `DelegatePinModel`; optional `delegates` on `AgentConfigRequest` and `AgentConfigResponse`; reworded descriptions of `AgentRole` and `RegisterAgentRequest.role`. Behaviour changes without a schema change: `GET /runtimes` lists `workflow` and three roles; registering `supervisor` or `specialist` is no longer `UNSUPPORTED_ROLE`.

### 15.2 Phase 2 acceptance criteria

1. A `workflow` supervisor and a trusted Python supervisor delegate to the exact pinned version, also after a newer version is published.
2. Parent and child have separate execution IDs and one correlation ID. The child record and parent link are one atomic step, and a child has exactly one start write.
3. A refusal (not pinned, archived, disabled, invalid or missing input, recursion, depth, count, concurrency, no time, no room) creates no child, invokes no handler and is recorded on the parent with its code.
4. The delegate is invoked only after its start mark is stored.
5. Disablement covers direct and delegated execution. A retained `request.agents` cannot start a child.
6. Every model attempt of a run is counted once against the shared budget.
7. No payload in execution history or logs. PostgreSQL mode still refuses supervisors; standalone behaviour, revisions and dependencies are unchanged.

**Met.** Evidence: `tests/api/test_delegation_api.py`, `tests/unit/test_delegation.py`, `test_supervisors_api.py` and `test_pg_supervisors.py` (refusal without a delegation store), and the walkthrough of section 16.2 run against the launcher.

**Verified at the Phase 2 checkpoint (parent `1e1394b`):** full suite with all extras, `--require-postgres` and branch coverage on `run_agentic_test`: 2452 passed, 5 skipped (two in-memory-only contract cases, three live-provider tests), 0 failed; coverage 96.77%; Ruff clean; `uv.lock` and migrations unchanged, revision `0003`. Through the real launcher: story, history reads, v2 pin, invalid input, disabled direct and delegated, timeout, archived target. Automated tests only: cancellation, shared budget, depth, count, recursion, concurrency, retained interface, and the unpinned Python-supervisor refusal.

**Remaining limit and timeout behaviour after Phase 2:** limits come from the operator only; concurrency is counted per supervisor execution, not per tree; a child's timeout ends the parent as `timed_out`; a client disconnect does not cancel a run. Phase 3 addresses the first two.

API changes against v0.5.0, additive: optional `delegations` on `AgentExecuteResponse`; optional `parent` and `delegations` on `ExecutionResponse`; new schemas `DelegationResponse`, `DelegationOutcome` and `ParentResponse`; optional query parameter `parent_execution_id` on `GET /api/v1/executions` (the only operation change); plus the Phase 1 changes of 15.1.

### 15.3 Phase 3 acceptance criteria

1. Conditional steps: a false condition creates no delegation and no child; `first_of` joins alternative branches; an invalid router value fails the router child, and nothing after it is dispatched.
2. Parallel groups run at most the cap at once, across the whole tree; outputs and delegation records follow declaration order, whatever finished first; branches read only what completed before the group.
3. After a branch fails no new branch starts; started branches settle within the deadline; the group fails with the first failure in declaration order.
4. A terminal handoff makes the delegate's output the supervisor's output, with its delegate pinned, last and schema-identical.
5. A `workflow` supervisor can lower the depth, count, concurrency and cost limits, never raise them.
6. Nested supervisors make progress at a cap of one; two siblings cannot both spend the same remaining budget; the gateway still owns every model attempt.
7. Task cancellation cancels every started branch; an HTTP disconnect does not.
8. PostgreSQL mode still refuses supervisors; no migration, no new dependency, `0003`; API contracts unchanged except the runtime descriptor of `workflow`.

Evidence: `tests/unit/test_workflow_shapes.py`, `tests/api/test_workflow_shapes_api.py`, `tests/unit/domain/test_orchestration_domain.py`, and the walkthrough of section 16.3 run against the launcher (see the Phase 3 report for the verified counts). The mutation checks used while writing the tests: removing the tree-wide places fails the whole-tree cap test; making supervisors take a place fails the cap-of-one test.

**Not done in Phase 3:** a durable tree (PostgreSQL, Phase 4); delegation retries and compensation (Phase 5); checkpoint, resume and request deduplication (Phase 6); lower limits for Python supervisors; limits of a nested supervisor applied inside a larger tree.

### 15.4 Phase 4 acceptance criteria

1. Revision `0004` upgrades a populated `0003` database without changing a row; the constraints, trigger, indexes and runtime grants of `agent_delegations` are as specified, `alembic check` reports no drift, and the guarded downgrade and re-upgrade work on the disposable database only.
2. Parent-to-child listing and child-to-parent lookup use only `agent_delegations.child_execution_id`. An inherited correlation ID never establishes parenthood.
3. The child's RUNNING record and the delegation link are one transaction; a pre-dispatch refusal is recorded on the parent and creates no child; the start mark is committed before the delegate runs; the child's terminal write resolves its link in the same transaction.
4. Simultaneous siblings on independent connections get unique sequences and exactly one child each; two claims on one sequence or one child produce one winner and no residue; no transaction is open while a child runs.
5. Reconciliation: a link whose child is terminal is resolved from the child's status; a link never started is `not_dispatched` and its child `failed` (`DELEGATION_NOT_STARTED`); a started link with a stale child is `outcome_unknown` and the child `interrupted`. Nothing is replayed, repeated reconciliation changes nothing, and a late write never overwrites a reconciled record.
6. The shared history and delegation contracts pass on memory and on PostgreSQL; supervisors execute on PostgreSQL through the normal execution path.

Evidence: `tests/contract/delegation_contract.py` (memory: `test_in_memory_delegations.py`; PostgreSQL: `test_pg_delegation_contract.py`), `test_migration_0004.py`, `test_pg_delegation_concurrency.py`, `test_pg_delegation_restart.py`, `test_pg_supervisors.py`, and the walkthrough [m6-phase4-restart-walkthrough.md](../testing/m6-phase4-restart-walkthrough.md). In `test_pg_delegation_restart.py` the kill of the host process is real in every test and the remote service's receipt count stays at one. **One window is injected and labelled so in the test:** a process crash cannot leave a finished child beside an open link (one transaction writes both), so that case is produced by a direct SQL write to the child's record and shown to reconcile from the child's outcome.

**Not done in Phase 4:** run IDs, delegation retries and compensation (Phase 5); checkpoints, resume, request deduplication and reservations (Phase 6); `run_agentic_db` is not migrated.

### 15.5 Phase 5 acceptance criteria

1. Revision `0005` upgrades a populated `0004` database; old rows read as attempt 1, forward; grants, constraints, trigger immutability and drift are checked; the guarded downgrade and re-upgrade work on the disposable database only. The committed `0004` migration is unchanged.
2. A retry happens only on positive evidence that the handler never started (section 7), once per attempt with its own linked record, within the original deadline, attempt limit, tree limits and budget. A failure that cannot be recorded stops the run with no further attempt. Validation, permission, archived and disabled refusals are never retried.
3. `on_error: compensate` runs declared compensations in the order and under the conditions of section 4.2, records each, keeps the original failure, and treats an unknown forward outcome conservatively.
4. Neither retry nor compensation replays an uncertain call; a lost tool response gives one receipt, no retry, no compensation; repeated reconciliation changes nothing.
5. Memory and PostgreSQL pass the same delegation contract; a fresh process reads the saved chain.

Evidence: `tests/unit/test_delegation_retries_and_compensation.py`, `tests/unit/domain/test_orchestration_domain.py`, `tests/api/test_delegation_retries_api.py`, the retry and compensation cases of `tests/contract/delegation_contract.py` (memory and PostgreSQL), `test_migration_0005.py`, and `test_pg_delegation_retries.py`. **Labelled injections:** the transient storage failure before the handler (`FlakyDelegations` in `tests/support/delegation.py`) is a deterministic injection in the test process, then read from a separate server process; it cannot be produced from outside the process. The lost response is real: an independent loopback receiver counts receipts. The kill during a compensation is a real process kill. Walkthrough: [m6-phase5-retry-compensation-walkthrough.md](../testing/m6-phase5-retry-compensation-walkthrough.md).

**Not done in Phase 5:** run IDs, checkpoints, resume, request deduplication and reservations (Phase 6, revision `0006`); retries and compensation for Python supervisors; `run_agentic_db` is not migrated.

### 15.6 Phase 6 acceptance criteria

1. Revision `0006` upgrades a populated `0005` database without changing a row; grants, constraints, triggers and drift are checked; the guarded downgrade and re-upgrade work on the disposable database only; migrations `0001`-`0005` are unchanged.
2. **Request idempotency (section 11.1).** The scope is the agent and the key (hash), the fingerprint is a hash of the requested version as sent and the input, the retention window is `RUN_AGENTIC_IDEMPOTENCY_RETENTION_SECONDS`, and the first accepted request is stored atomically with its root execution (and its run). Simultaneous identical requests return the same execution ID and its current status, exactly one starts, and another fingerprint under the same key is `IDEMPOTENCY_KEY_REUSED`. A duplicate returns metadata only (`duplicate: true`); no response body is stored. An expired key whose original is no longer running is replaced; one whose original is running never is. A key sent to a backend without a run store is refused (`ORCHESTRATION_UNAVAILABLE`) rather than ignored.
3. **Checkpoint.** Only the run input and the output of each successful depth-1 step are stored, in `workflow_checkpoints`, bounded as in section 9, cleared with the run's closing or expiry, never in history, logs, errors or traces. The durable boundary: the child's terminal state, its delegation outcome, the step checkpoint, its budget settlement and the run's state are **one transaction**, checked against the owner's fencing number. There is therefore no persistent state in which a child has succeeded and its output is not yet stored: a crash leaves either the whole step (child `completed`, delegation `succeeded`, checkpoint) or none of it (child `running`, then reconciled `interrupted` and the delegation `outcome_unknown`, which blocks the run). If a recorded success has no retained output at resume time, the run is closed `blocked` with `output_unavailable` naming the step; the delegation records stay as the evidence and the step is not run again.
4. **Resume (section 8).** One owner: the claim is one compare-and-swap that increments the fencing number; a stale owner's later writes (child creation, start mark, checkpoint, reservation) are refused and it cannot advance the workflow. The pinned version, the original deadline policy (`min(server, supervisor)` for the new execution), the tree limits (the stricter of the stored ones and today's operator caps), the delegations already made and the budget reservations carry over; `RUN_AGENTIC_DISABLED_AGENTS` and delegate restrictions are checked again. Completed steps are reused and listed as `run.reused_steps`. Python supervisors are outside resumable scope (`RUN_NOT_RESUMABLE`).
5. **Recovery semantics unchanged.** A started step without a confirmed success blocks the run (final) and is never replayed by resume; the same holds for a compensation. An idempotency key on the root request says nothing about a tool: no key reaches a target.
6. **Cleanup.** `expire_runs` (in the startup pass and in `reconcile-executions`, after reconciliation) turns a suspended run past its fixed expiry into `expired` and sets its payloads to `NULL`; a resume of an expired run is refused even if no cleanup has run. Expired request rows remain, hash only, until the key is reused or an operator purges them.
7. Memory and PostgreSQL pass the same run contract; ownership races run on independent connections and processes.
8. **Review closure (deadlines, compensation, key expiry, budget).** Section 10 states which deadline belongs to an execution and which allowance to the run; a controlled-clock test covers two resumes (fresh deadline, kept count and expiry, tightened cap, suspended time not counted, retention separate). A failure after a resume compensates a step an earlier owner completed, once, in reverse order, with the original failure returned (memory test, and on PostgreSQL across a real host death); a completed or interrupted compensation is never repeated, including through reconciliation twice. An expired key is reusable before the purge (section 11.1). The budget resume tests drive the real gateway with a priced fake model and a local price table: the resumed tree starts from the stored reservations, spends nothing twice, and is refused an attempt the remainder cannot cover.

Evidence: `tests/unit/test_resume_recovery.py` (review closure: controlled clock, compensation across a resume, budget through the real gateway), `tests/contract/run_contract.py` (memory: `test_in_memory_runs.py`; PostgreSQL: `test_pg_runs_contract.py`), `tests/api/test_runs_resume_api.py`, `test_migration_0006.py`, and `tests/integration/postgres/test_pg_runs_resume.py` (real host processes against `run_agentic_test`, an independent loopback receiver and a step log that counts real starts). **Labelled injections:** the lost step output (section 15.6 item 3) and the expiry of a run (retention is at least a minute) are direct writes by the owner role after a real host kill; the in-memory lost-output test edits the store. Everything else in the PostgreSQL file is a real process kill or real concurrency (two host processes, six simultaneous requests, four simultaneous resumes). A crash *between* a child's completion and its checkpoint cannot be produced because there is no such window (one transaction); the failure inside that transaction is exercised by the contract's fencing and rollback tests. Walkthrough: [m6-phase6-resume-idempotency-walkthrough.md](../testing/m6-phase6-resume-idempotency-walkthrough.md).

**Limitations (Phase 6).** A nested supervisor is a single opaque step to a resume (it is reused or rerun as a whole, never re-entered); a compensation after a resume undoes a reused step from the earlier owner's original forward record (section 4.2); the idempotency retention and the checkpoint retention are checked, not scheduled (cleanup runs at startup and with `reconcile-executions`); the budget is verified through the durable reservations (store and tree budget), not with a priced live provider; `run_agentic_db` is not migrated.

## 16. Walkthrough

Complete beginner guide and repeatable demonstration (Phase 7, supersedes the per-phase guides for a first read): [docs/testing/m6-manual-walkthrough.md](../testing/m6-manual-walkthrough.md), `scripts\demo\m6_demo.ps1` (section 17).

Phase 6 (idempotency and resume): [docs/testing/m6-phase6-resume-idempotency-walkthrough.md](../testing/m6-phase6-resume-idempotency-walkthrough.md).

Phase 5 (retries and compensation): [docs/testing/m6-phase5-retry-compensation-walkthrough.md](../testing/m6-phase5-retry-compensation-walkthrough.md) (section 16.5 below).

### 16.1 Phase 1: pin, refuse, publish

Steps A to D still work. Since Phase 2, step E executes the supervisor in memory mode (section 16.2); the 503 it shows is now the answer of PostgreSQL mode.

Memory mode: no database, and the data is gone when you stop the server.

```powershell
cd D:\RadiQ\AI-Framework\run-agentic-core
$env:RUN_AGENTIC_REPOSITORY_BACKEND = "memory"
py -3.12 -m uv run --frozen --all-extras python -m run_agentic serve --host 127.0.0.1 --port 8000
```

Open <http://127.0.0.1:8000/docs>. From each register response copy `agent.id` and `version.revision`.

**A. The specialist.** `POST /api/v1/agents`, keep its ID as SPEC:

```json
{"key": "datapoint-lookup", "runtime_type": "mock", "role": "specialist",
 "config": {"display_name": "DataPoint lookup (synthetic)",
  "input_schema": {"type": "object", "properties": {"metric": {"type": "string", "maxLength": 40}},
                   "required": ["metric"], "additionalProperties": false},
  "output_schema": {"type": "object", "properties": {"echo": {"type": "object"}}, "required": ["echo"]},
  "runtime_config": {}}}
```

`POST /api/v1/agents/{SPEC}/versions/1/publish` with `{"expected_revision": 1}` gives 200.

**B. A supervisor draft that pins a version which does not exist.** `POST /api/v1/agents`, keep its ID as SUP (201: drafts may hold unresolved pins):

```json
{"key": "qsuite-supervisor", "runtime_type": "workflow", "role": "supervisor",
 "config": {"display_name": "Qsuite supervisor (synthetic)",
  "input_schema": {"type": "object", "properties": {"metric": {"type": "string", "maxLength": 200}},
                   "required": ["metric"], "additionalProperties": false},
  "output_schema": {"type": "object", "properties": {"answer": {"type": "object"}}, "required": ["answer"]},
  "delegates": [{"key": "datapoint-lookup", "version": 2}],
  "runtime_config": {"steps": [{"id": "lookup", "delegate": "datapoint-lookup",
                                "input": {"metric": "/input/metric"}}],
                     "output": {"answer": "/steps/lookup/output/echo"}}}}
```

**C. Refused publication.** `POST /api/v1/agents/{SUP}/versions/1/publish` with `{"expected_revision": 1}` gives 422:

```json
{"error": {"code": "INVALID_AGENT_CONFIGURATION", "message": "The agent configuration is invalid.",
  "correlation_id": "<generated>",
  "details": [{"loc": ["delegates", 0, "version"], "msg": "The agent has no such version.", "type": "not_found"}]}}
```

**D. Fix the pin.** `PUT /api/v1/agents/{SUP}/versions/1` with `{"expected_revision": 1, "config": <the config of B with "version": 1>}` gives 200 and `revision` 2. Then publish with `{"expected_revision": 2}`: 200, `config_schema_version` 3.

**E. Execution refusal.** `POST /api/v1/agents/{SUP}/execute` with `{"input": {"metric": "defect_rate"}}` gives 503:

```json
{"error": {"code": "ORCHESTRATION_UNAVAILABLE", "message": "Supervisor execution is not available yet.",
  "correlation_id": "<generated>"}}
```

`GET /api/v1/executions?agent_id={SUP}` shows `total: 0`.

### 16.2 Phase 2: delegation (memory mode)

Start from an empty folder, so that no `.env` file is read, and stop any earlier server first:

```powershell
New-Item -ItemType Directory -Force "$env:TEMP\run-agentic-walkthrough" | Out-Null
cd "$env:TEMP\run-agentic-walkthrough"
$env:RUN_AGENTIC_REPOSITORY_BACKEND = "memory"
$env:RUN_AGENTIC_LLM_PROVIDERS = "fake"
$env:RUN_AGENTIC_LLM_ALLOWED_MODELS = "fake:*"
$env:RUN_AGENTIC_DISABLED_AGENTS = "retired-lookup"
py -3.12 -m uv run --project D:\RadiQ\AI-Framework\run-agentic-core --frozen --all-extras python -m run_agentic serve --host 127.0.0.1 --port 8000
```

Open <http://127.0.0.1:8000/docs>. "Register" means `POST /api/v1/agents`. "Publish" means `POST /api/v1/agents/{id}/versions/1/publish` with:

```json
{"expected_revision": 1}
```

#### A. The story

**A1.** Register the specialist, save `agent.id` as **SPEC**, publish it.

```json
{
  "key": "datapoint-lookup",
  "runtime_type": "mock",
  "role": "specialist",
  "config": {
    "display_name": "DataPoint lookup (synthetic)",
    "input_schema": {
      "type": "object",
      "properties": {"metric": {"type": "string", "maxLength": 40}},
      "required": ["metric"],
      "additionalProperties": false
    },
    "output_schema": {"type": "object", "properties": {"echo": {"type": "object"}}, "required": ["echo"]},
    "runtime_config": {}
  }
}
```

**A2.** Register the supervisor, save its `agent.id` as **SUP**, publish it.

```json
{
  "key": "qsuite-supervisor",
  "runtime_type": "workflow",
  "role": "supervisor",
  "config": {
    "display_name": "Qsuite supervisor (synthetic)",
    "input_schema": {
      "type": "object",
      "properties": {"metric": {"type": "string", "maxLength": 200}},
      "required": ["metric"],
      "additionalProperties": false
    },
    "output_schema": {"type": "object", "properties": {"answer": {"type": "object"}}, "required": ["answer"]},
    "delegates": [{"key": "datapoint-lookup", "version": 1}],
    "runtime_config": {
      "steps": [{"id": "lookup", "delegate": "datapoint-lookup", "input": {"metric": "/input/metric"}}],
      "output": {"answer": "/steps/lookup/output/echo"}
    }
  }
}
```

**A3.** `POST /api/v1/agents/{SUP}/execute`:

```json
{"input": {"metric": "defect_rate"}}
```

Expect 200, `output` = `{"answer": {"metric": "defect_rate"}}` and one entry in `delegations` with `version` 1, `outcome` `succeeded`, `dispatched` true. Save `execution_id` as **PARENT** and `delegations[0].child_execution_id` as **CHILD**.

**A4.** Read the history:

- `GET /api/v1/executions/{PARENT}`: `parent` null, the same `delegations`.
- `GET /api/v1/executions/{CHILD}`: `parent.execution_id` = PARENT, `depth` 1, the same `correlation_id`, `version` 1.
- `GET /api/v1/executions?parent_execution_id={PARENT}`: `total` 1, the child.

#### B. The pin holds after a different version 2

**B1.** `GET /api/v1/agents/{SPEC}` and note `revision` (2 if you followed A1). `POST /api/v1/agents/{SPEC}/versions`:

```json
{"expected_agent_revision": 2}
```

**B2.** `PUT /api/v1/agents/{SPEC}/versions/2`. Version 2 also requires a `region`:

```json
{
  "expected_revision": 1,
  "config": {
    "display_name": "DataPoint lookup v2 (synthetic)",
    "input_schema": {
      "type": "object",
      "properties": {"metric": {"type": "string", "maxLength": 40}, "region": {"type": "string"}},
      "required": ["metric", "region"],
      "additionalProperties": false
    },
    "output_schema": {"type": "object", "properties": {"echo": {"type": "object"}}, "required": ["echo"]},
    "runtime_config": {}
  }
}
```

**B3.** `POST /api/v1/agents/{SPEC}/versions/2/publish`:

```json
{"expected_revision": 2}
```

**B4.** `POST /api/v1/agents/{SPEC}/execute` with the A3 body: 422 `AGENT_INPUT_INVALID`, because direct execution now uses version 2. Repeat A3 on **SUP**: still 200, `delegations[0].version` 1.

#### C. Invalid mapped input

`POST /api/v1/agents/{SUP}/execute`. The supervisor accepts 60 characters; the specialist does not:

```json
{"input": {"metric": "xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"}}
```

Expect 422 `DELEGATE_INPUT_INVALID`, `details[0].loc` `["metric"]`. Then `GET /api/v1/executions?agent_id={SUP}&status=failed` and open that run: one delegation, `not_dispatched`, `dispatched` false, `child_execution_id` null. `GET /api/v1/executions?parent_execution_id={that id}` has `total` 0.

#### D. A disabled delegate

**D1.** Register, save its ID as **RET**, publish:

```json
{
  "key": "retired-lookup",
  "runtime_type": "mock",
  "role": "specialist",
  "config": {
    "display_name": "Retired lookup (synthetic)",
    "input_schema": {
      "type": "object",
      "properties": {"metric": {"type": "string", "maxLength": 40}},
      "required": ["metric"],
      "additionalProperties": false
    },
    "output_schema": {"type": "object", "properties": {"echo": {"type": "object"}}, "required": ["echo"]},
    "runtime_config": {}
  }
}
```

**D2.** Register, save its ID as **RSUP**, publish (publication is not blocked):

```json
{
  "key": "retired-supervisor",
  "runtime_type": "workflow",
  "role": "supervisor",
  "config": {
    "display_name": "Retired supervisor (synthetic)",
    "input_schema": {
      "type": "object",
      "properties": {"metric": {"type": "string", "maxLength": 200}},
      "required": ["metric"],
      "additionalProperties": false
    },
    "output_schema": {"type": "object", "properties": {"answer": {"type": "object"}}, "required": ["answer"]},
    "delegates": [{"key": "retired-lookup", "version": 1}],
    "runtime_config": {
      "steps": [{"id": "lookup", "delegate": "retired-lookup", "input": {"metric": "/input/metric"}}],
      "output": {"answer": "/steps/lookup/output/echo"}
    }
  }
}
```

**D3.** Execute **RSUP** with the A3 body: 409 `DELEGATE_DISABLED`. Execute **RET** with the same body: 409 `AGENT_DISABLED`; `GET /api/v1/executions?agent_id={RET}` has `total` 0.

#### E. A child that runs out of time

**E1.** Register and publish. The offline `hang` model never answers:

```json
{
  "key": "slow-lookup",
  "runtime_type": "llm",
  "role": "specialist",
  "config": {
    "display_name": "Slow lookup (synthetic)",
    "input_schema": {
      "type": "object",
      "properties": {"metric": {"type": "string", "maxLength": 40}},
      "required": ["metric"],
      "additionalProperties": false
    },
    "output_schema": {"type": "object", "properties": {"echo": {"type": "object"}}, "required": ["echo"]},
    "runtime_config": {
      "llm_config_version": 1,
      "model": {"provider": "fake", "name": "hang"},
      "instructions": "Never answers.",
      "generation": {"max_output_tokens": 100}
    },
    "execution": {"timeout_seconds": 3}
  }
}
```

**E2.** Register, save its ID as **SSUP**, publish:

```json
{
  "key": "slow-supervisor",
  "runtime_type": "workflow",
  "role": "supervisor",
  "config": {
    "display_name": "Slow supervisor (synthetic)",
    "input_schema": {
      "type": "object",
      "properties": {"metric": {"type": "string", "maxLength": 200}},
      "required": ["metric"],
      "additionalProperties": false
    },
    "output_schema": {"type": "object", "properties": {"answer": {"type": "object"}}, "required": ["answer"]},
    "delegates": [{"key": "slow-lookup", "version": 1}],
    "runtime_config": {
      "steps": [{"id": "lookup", "delegate": "slow-lookup", "input": {"metric": "/input/metric"}}],
      "output": {"answer": "/steps/lookup/output/echo"}
    }
  }
}
```

**E3.** Execute **SSUP** with the A3 body: after about 2.5 seconds, 504 `AGENT_TIMEOUT`. Its run is `timed_out` with a delegation `timed_out`, `dispatched` true; the child shows one attempt, `timed_out`.

#### F. An archived target

`GET /api/v1/agents/{SPEC}` and note `revision`. `POST /api/v1/agents/{SPEC}/archive` (use that number; 4 if you followed B):

```json
{"expected_agent_revision": 4}
```

Execute **SUP** with the A3 body: 409 `DELEGATE_NOT_EXECUTABLE`.

Stop the server with Ctrl+C, then:

```powershell
Remove-Item Env:RUN_AGENTIC_REPOSITORY_BACKEND, Env:RUN_AGENTIC_LLM_PROVIDERS, Env:RUN_AGENTIC_LLM_ALLOWED_MODELS, Env:RUN_AGENTIC_DISABLED_AGENTS
```

An unpinned delegate from a Python supervisor and a cancelled request cannot be shown with the plain launcher, which registers no handlers. They are covered by `tests/api/test_delegation_api.py`.

### 16.3 Phase 3: routing, parallel branches, handoff (memory mode)

The complete step-by-step guide, with every request body, is [docs/testing/m6-phase3-routing-walkthrough.md](../testing/m6-phase3-routing-walkthrough.md). Summary of what it shows against the plain launcher: an offline router specialist (a `mock` agent whose output schema is the enum `alpha`/`beta`) and a supervisor that maps each value to an explicitly pinned branch; the child histories of both choices (router + one branch each); an invalid value (`gamma`: router child `failed`, no branch child, 500 `AGENT_OUTPUT_INVALID`); a parallel fan-out; a handoff; a fail-fast group (lowered `max_parallel` of 1: one child, 504 `AGENT_TIMEOUT`, the second branch never created); and the two publication refusals (`handoff_schema`, `unknown_step`).

### 16.4 Phase 4: a supervisor survives a process crash (PostgreSQL test database)

The complete guide is [docs/testing/m6-phase4-restart-walkthrough.md](../testing/m6-phase4-restart-walkthrough.md). It starts `scripts/demo/m6_restart_host.py` (the normal server on `run_agentic_test`, offline `fake` model, recovery grace 0, no demo handlers), runs a `workflow` supervisor whose `llm` child uses the `hang` model, kills the process with `Stop-Process -Force`, restarts it and reads the parent, the child and the delegation before anything else is executed: parent and child `interrupted`, the delegation `outcome_unknown`, one child under the parent.

## 17. Phase 7: demonstration, acceptance review and release preparation

Phase 7 adds no feature and no migration. It adds the repeatable demonstration, the acceptance review below, the beginner guide [docs/testing/m6-manual-walkthrough.md](../testing/m6-manual-walkthrough.md), and the version `0.6.0` (prepared locally; not tagged, not merged, not pushed).

### 17.1 The demonstration

One Windows entry point: `scripts\demo\m6_demo.ps1` (it calls `scripts\demo\m6_demo.py`). It uses unique registry keys per run (a random tag), neutral names, the offline fake provider and loopback services only. It never touches `run_agentic_db`.

| Part | Server | Steps | What it shows |
| --- | --- | --- | --- |
| A | the **standard launcher** (`python -m run_agentic serve`, memory backend, fake provider) | 01-10 | publication with exact pins; sequential; conditional (route `alpha`, route `beta`, and an invalid route `gamma` that starts no specialist); parallel; nested; terminal handoff; the pin holds after another version is published; failed executions found by correlation ID |
| B | the **demo host** (`scripts/demo/m6_restart_host.py`, the same application on the guarded `run_agentic_test`) | 11-19 | specialist versions and parent/child execution IDs on PostgreSQL; a keyed duplicate returns the same root execution; the same key with another request is refused; an interrupted workflow suspends; the host process is killed; the saved records are read from a **new** process before anything new is submitted; the key is recognised by the new process; resume reuses the finished step (ran once); a completed run cannot be resumed again |
| C | pytest subprocesses, after the hosts are stopped (`--require-postgres`) | 20-24 | evidence that Swagger cannot reproduce reliably, labelled **REAL-PROCESS**, **CONTROLLED-CLOCK** or **INJECTED** |

Parts B and C share `run_agentic_test`: run them one at a time, and never together with the pytest suite. The conditional-route and handoff shapes need no database; recovery needs the demo host because the standard launcher has no PostgreSQL mode wired to the guarded test database.

### 17.2 Acceptance review

Every roadmap M6 criterion, with the test or demo step that verifies it. "Demo" is a step of 17.1; test paths are under `tests/`.

| Roadmap criterion | Verified by |
| --- | --- |
| Supervisor-based orchestration | demo 01-02, 11-12; `api/test_delegation_api.py` (incl. `test_the_pin_holds_after_a_different_v2_is_published`); `integration/postgres/test_pg_supervisors.py` |
| Sequential execution | demo 02; `unit/test_delegation.py`; `api/test_delegation_api.py` |
| Parallel execution | demo 07; `unit/test_workflow_shapes.py` (`test_the_parallel_cap_is_never_exceeded`, `test_a_supervisor_can_lower_the_cap_but_not_raise_it`) |
| Conditional execution | demo 03-06; `unit/test_workflow_shapes.py` (`test_the_router_chooses_exactly_one_branch`, `test_an_invalid_route_stops_after_the_router`) |
| Agent handoffs | demo 09; `unit/test_workflow_shapes.py` (`test_a_handoff_output_is_the_supervisors_output`) |
| Nested workflows | demo 08; `unit/test_workflow_shapes.py` (`test_a_nested_supervisor_makes_progress_at_a_cap_of_one`) |
| Shared execution context | one correlation ID, one deadline, one set of tree limits and one budget across the tree: `unit/test_delegation.py` (`test_the_delegation_count_is_tree_wide`, `test_the_depth_limit_applies_at_run_time`, `test_concurrent_delegations_are_bounded`, `test_the_budget_is_shared_by_the_children`); step outputs are shared through the run's pointers (`/input`, `/steps/<id>/output`). Not included: model-visible shared memory (M7) |
| State management | run states `running`, `suspended`, `blocked`, `completed`, `failed`, `expired`: `contract/run_contract.py` (memory and PostgreSQL), demo 15, 18-19 |
| Checkpointing and resume | demo 15-19; `api/test_runs_resume_api.py`; `integration/postgres/test_pg_runs_resume.py` (`test_a_run_resumes_in_another_process_and_the_finished_step_is_not_repeated`, `test_simultaneous_resumes_across_two_processes_let_one_owner_continue`, `test_injected_a_lost_step_output_blocks_the_run_and_the_step_is_not_run_again`) |
| Timeout policies | each execution has its own deadline: `unit/test_resume_recovery.py` (`test_each_execution_has_its_own_deadline_and_the_run_keeps_its_allowances`, `test_a_tighter_execution_timeout_applies_to_the_resume`), `unit/test_workflow_shapes.py` (`test_the_childs_slice_ends_before_the_root_deadline`), `api/test_delegation_api.py` (`test_the_parent_deadline_bounds_the_child`), demo 15 (504 `AGENT_TIMEOUT`) |
| Retry policies, and who owns them | model attempts: the gateway only (ADR-0016, ADR-0017); delegations: the orchestrator only, and only when the delegate's handler provably never started: `unit/test_delegation_retries_and_compensation.py` (`test_a_handler_that_ran_is_never_retried_even_for_a_storage_error`, `test_a_definitive_handler_failure_is_never_retried`, `test_a_retry_counts_against_the_delegation_limit`); tool calls are not retried: `integration/postgres/test_pg_delegation_retries.py` (`test_a_lost_response_is_one_receipt_and_zero_retries_and_compensation_is_recorded`), demo 20 |
| Limits and budgets | `unit/test_delegation.py` (tree-wide count, depth, concurrency, shared budget, `test_each_attempt_of_the_run_is_counted_once`); `unit/test_resume_recovery.py` (`test_a_resume_cannot_spend_what_an_earlier_owner_already_holds`); `api/test_runs_resume_api.py` (`test_a_resume_keeps_the_reservations_and_the_stricter_budget`); demo 23 |
| Failure recovery | reconciliation of interrupted trees (`integration/postgres/test_pg_delegation_restart.py`, real process kills), blocked runs (`api/test_runs_resume_api.py::test_a_blocked_run_cannot_be_resumed_and_names_the_step`), demo 15-19, 20 |
| Idempotency | request deduplication: demo 13-14, 17; `api/test_runs_resume_api.py` (`test_a_repeated_key_returns_the_original_execution_and_runs_nothing`, `test_the_same_key_with_another_request_conflicts_and_discloses_nothing`); `integration/postgres/test_pg_runs_resume.py::test_simultaneous_requests_with_one_key_to_two_hosts_run_the_workflow_once`, demo 21; completed-step reuse: demo 18, `test_two_simultaneous_resumes_run_the_remaining_step_once` |
| Compensation and reconciliation | `unit/test_delegation_retries_and_compensation.py`; across a resume: `unit/test_resume_recovery.py::test_a_failure_after_a_resume_undoes_the_steps_an_earlier_owner_completed` and `integration/postgres/test_pg_runs_resume.py::test_a_failure_after_a_resume_in_a_new_process_undoes_the_step_the_first_process_finished` (demo 22); `test_a_host_killed_during_a_compensation_is_never_compensated_again` |
| Checkpoints (contents, bounds, deletion) | `contract/run_contract.py`; `integration/postgres/test_pg_runs_resume.py::test_injected_an_expired_run_is_cleaned_up_and_cannot_be_resumed`; payloads never in history, logs, errors or traces (`api/test_runs_resume_api.py`) |
| Deterministic workflows separate from LLM decisions | the `workflow` runtime makes no model call; the only model-driven decision is a router specialist whose output is schema-checked before anything is dispatched: demo 03-05 |
| "Idempotency keys prevent duplicate side effects" | met as defined in section 11: request deduplication and completed-step reuse. External side-effect deduplication is not included; a fresh submission can repeat a side effect, and an uncertain external write blocks the resume (demo 20) |
| LangGraph evaluated, adopted only if justified | ADR-0020: evaluated, not adopted |

### 17.3 Verified scope

- **Declarative `workflow` supervisors can be resumed.** A Python supervisor can delegate but is not resumable (`test_a_python_supervisor_is_outside_resumable_scope`).
- **Retention gates only the resume claim.** A run is resumable until its fixed retention expires; there is no cumulative run-time allowance, and suspended time does not count. A resume claimed before expiry may finish after it (`test_a_resume_claimed_just_before_expiry_may_finish_after_it`).
- **Each execution has its own timeout.** The original run and each resume get a fresh deadline; the delegation count, tree limits and budget reservations carry over.
- A nested supervisor is one opaque step to a resume; a step that started and has no confirmed outcome blocks the run and is never replayed.

### 17.4 Evidence labels

REAL-PROCESS: separate server processes are started and killed (demo 16, 20-22). CONTROLLED-CLOCK: a test clock moves time (demo 23). INJECTED: a test makes a write fail or an expiry happen at a precise point, because Swagger cannot (demo 24). The labels appear in the demo output and in the test names.

### 17.5 Final evidence (version 0.6.0, local)

- Version: installed metadata, `run_agentic.__version__`, `/api/v1/health` and the OpenAPI document all report `0.6.0`, in the development environment and in a clean base install (`uv sync --frozen --no-dev`, serving on loopback).
- Demonstration `scripts\demo\m6_demo.ps1`: exit code 0, steps 01-24 passed (about 2.5 minutes); final database revision `0006` on `run_agentic_test`.
- Guide: the PowerShell blocks of part A of `docs/testing/m6-manual-walkthrough.md` were extracted and run against the standard launcher; every expected status (200, and 500 `AGENT_OUTPUT_INVALID` for the invalid route) and the correlation-ID lookup matched.
- Full regression, all extras: `pytest --require-postgres --cov --cov-branch -rs -q`, **pytest exit code 0, 2848 passed, 5 skipped, 0 failed, 24 min 48 s, coverage 96.76 % (branch coverage on, required 90 %)**. Skips: two in-memory-only isolation cases in the prompt and tool repository contracts, and three live-provider tests (OpenAI, Anthropic, Bedrock) that need `--run-live`. Final database revision after the suite: `0006`.
- Static checks: repo-wide `ruff check .` and `ruff format --check .` clean (337 files); `uv lock --check` resolves 79 packages; `uv pip check` reports compatible packages.
- One earlier full run failed once (1 failed, 2847 passed) on `test_a_run_resumes_in_another_process_and_the_finished_step_is_not_repeated`: the resume's own 1.5 s deadline also paid for the cold start of the second process and returned `TOOL_TIMEOUT`. It was a test-margin flake (the product behaviour, a fresh deadline per execution, is as designed); the test now suspends with a 4 s supervisor deadline, and it passed six consecutive isolated runs and the final full run above.

### 17.6 Remaining limitations and separate follow-ups

- **Live-provider acceptance** (M4) is not done and needs billing approval. M6 runs offline with the fake provider; the budget is verified through durable reservations, not with a priced live provider.
- **`run_agentic_db` is not migrated** (still at its earlier revision). Migrating it needs a backup as the owner role and an explicit command.
- Resume is for declarative workflows; a nested supervisor is a single step; Python supervisors are not resumable.
- Idempotency and checkpoint retention are checked on use and cleaned at startup and with `reconcile-executions`, not by a scheduler.
- Loopback services only; no authentication, roles or tenants (M8); no model-driven delegation.
