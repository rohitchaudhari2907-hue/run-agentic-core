# M6 Phase 2 walkthrough: delegation in Swagger

For Windows PowerShell. You start the real launcher in memory mode, paste prepared request bodies into Swagger and compare the answers. It takes about 20 minutes. Only the offline `fake` model and your own machine are used. PostgreSQL is not needed and `run_agentic_db` is never touched.

The same steps are part of [specification 006, section 16.2](../specifications/006-orchestration.md). History is lost when the server stops. Cancellation and the shared budget are covered by automated tests only; see the specification.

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

### A. The story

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

### B. The pin holds after a different version 2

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

### C. Invalid mapped input

`POST /api/v1/agents/{SUP}/execute`. The supervisor accepts 60 characters; the specialist does not:

```json
{"input": {"metric": "xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"}}
```

Expect 422 `DELEGATE_INPUT_INVALID`, `details[0].loc` `["metric"]`. Then `GET /api/v1/executions?agent_id={SUP}&status=failed` and open that run: one delegation, `not_dispatched`, `dispatched` false, `child_execution_id` null. `GET /api/v1/executions?parent_execution_id={that id}` has `total` 0.

### D. A disabled delegate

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

### E. A child that runs out of time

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

### F. An archived target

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
