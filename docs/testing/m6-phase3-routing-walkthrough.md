# M6 Phase 3 walkthrough: routing, parallel branches and handoff in Swagger

For Windows PowerShell. You start the real launcher in memory mode, paste prepared request bodies into Swagger and compare the answers. It takes about 25 minutes. Only the offline `fake` model and your own machine are used. PostgreSQL is not needed and `run_agentic_db` is never touched. History is lost when the server stops.

The same steps are section 16.3 of [specification 006](../specifications/006-orchestration.md). Phase 2's walkthrough is [m6-phase2-delegation-walkthrough.md](m6-phase2-delegation-walkthrough.md).

## Start

Stop any earlier server first (Ctrl+C in its window), then use an empty folder so that no `.env` file is read:

```powershell
New-Item -ItemType Directory -Force "$env:TEMP\run-agentic-walkthrough" | Out-Null
cd "$env:TEMP\run-agentic-walkthrough"
$env:RUN_AGENTIC_REPOSITORY_BACKEND = "memory"
$env:RUN_AGENTIC_LLM_PROVIDERS = "fake"
$env:RUN_AGENTIC_LLM_ALLOWED_MODELS = "fake:*"
py -3.12 -m uv run --project D:\RadiQ\AI-Framework\run-agentic-core --frozen --all-extras python -m run_agentic serve --host 127.0.0.1 --port 8000
```

Open <http://127.0.0.1:8000/docs>. "Register" means `POST /api/v1/agents`; save `agent.id`. "Publish" means `POST /api/v1/agents/{id}/versions/1/publish` with:

```json
{"expected_revision": 1}
```

"Children of X" means `GET /api/v1/executions?parent_execution_id={X}`, where X is the `execution_id` of the run. Register and publish in the order below, because a supervisor can only pin agents that are already published.

## 1. The three specialists

**1.1** Register and publish the router. It echoes its input, so the `route` you send is the route it "decides". Its output schema accepts only `alpha` and `beta`. Save the ID as **ROUTER**.

```json
{
  "key": "intent-router",
  "runtime_type": "mock",
  "role": "specialist",
  "config": {
    "display_name": "Intent router (synthetic)",
    "input_schema": {
      "type": "object",
      "properties": {
        "route": {
          "type": "string",
          "maxLength": 20
        }
      },
      "required": [
        "route"
      ],
      "additionalProperties": false
    },
    "output_schema": {
      "type": "object",
      "properties": {
        "echo": {
          "type": "object",
          "properties": {
            "route": {
              "enum": [
                "alpha",
                "beta"
              ]
            }
          },
          "required": [
            "route"
          ]
        }
      },
      "required": [
        "echo"
      ]
    },
    "runtime_config": {}
  }
}
```

**1.2** Register and publish **ALPHA** (needs `metric`).

```json
{
  "key": "alpha-lookup",
  "runtime_type": "mock",
  "role": "specialist",
  "config": {
    "display_name": "Alpha lookup (synthetic)",
    "input_schema": {
      "type": "object",
      "properties": {
        "metric": {
          "type": "string",
          "maxLength": 40
        }
      },
      "required": [
        "metric"
      ],
      "additionalProperties": false
    },
    "output_schema": {
      "type": "object",
      "properties": {
        "echo": {
          "type": "object"
        }
      },
      "required": [
        "echo"
      ]
    },
    "runtime_config": {}
  }
}
```

**1.3** Register and publish **BETA** (needs `metric` and `region`, so its answers look different).

```json
{
  "key": "beta-lookup",
  "runtime_type": "mock",
  "role": "specialist",
  "config": {
    "display_name": "Beta lookup (synthetic)",
    "input_schema": {
      "type": "object",
      "properties": {
        "metric": {
          "type": "string",
          "maxLength": 40
        },
        "region": {
          "type": "string",
          "maxLength": 40
        }
      },
      "required": [
        "metric",
        "region"
      ],
      "additionalProperties": false
    },
    "output_schema": {
      "type": "object",
      "properties": {
        "echo": {
          "type": "object"
        }
      },
      "required": [
        "echo"
      ]
    },
    "runtime_config": {}
  }
}
```

## 2. Conditional routing

**2.1** Register and publish the supervisor. Save the ID as **ROUTING**. Each branch is pinned by name and runs only when the router's answer equals its value.

```json
{
  "key": "routing-supervisor",
  "runtime_type": "workflow",
  "role": "supervisor",
  "config": {
    "display_name": "Routing supervisor (synthetic)",
    "input_schema": {
      "type": "object",
      "properties": {
        "route": {
          "type": "string",
          "maxLength": 20
        },
        "metric": {
          "type": "string",
          "maxLength": 40
        },
        "region": {
          "type": "string",
          "maxLength": 40
        }
      },
      "required": [
        "route",
        "metric",
        "region"
      ],
      "additionalProperties": false
    },
    "output_schema": {
      "type": "object",
      "properties": {
        "answer": {
          "type": "object"
        }
      },
      "required": [
        "answer"
      ]
    },
    "runtime_config": {
      "steps": [
        {
          "id": "route",
          "delegate": "intent-router",
          "input": {
            "route": "/input/route"
          }
        },
        {
          "id": "alpha",
          "delegate": "alpha-lookup",
          "input": {
            "metric": "/input/metric"
          },
          "when": {
            "equals": [
              "/steps/route/output/echo/route",
              "alpha"
            ]
          }
        },
        {
          "id": "beta",
          "delegate": "beta-lookup",
          "input": {
            "metric": "/input/metric",
            "region": "/input/region"
          },
          "when": {
            "equals": [
              "/steps/route/output/echo/route",
              "beta"
            ]
          }
        }
      ],
      "output": {
        "answer": {
          "first_of": [
            "/steps/alpha/output/echo",
            "/steps/beta/output/echo"
          ]
        }
      }
    },
    "delegates": [
      {
        "key": "intent-router",
        "version": 1
      },
      {
        "key": "alpha-lookup",
        "version": 1
      },
      {
        "key": "beta-lookup",
        "version": 1
      }
    ]
  }
}
```

**2.2** Choice one. `POST /api/v1/agents/{ROUTING}/execute`:

```json
{
  "input": {
    "route": "alpha",
    "metric": "defect_rate",
    "region": "emea"
  }
}
```

Expect 200 and `output` = `{"answer": {"metric": "defect_rate"}}`. `delegations` has two entries: step `route` (`intent-router`) and step `alpha` (`alpha-lookup`), both `succeeded`. Save `execution_id` as **RUN1**. Children of RUN1: **two**, `intent-router` and `alpha-lookup`, both `completed`. There is no `beta-lookup` child.

**2.3** Choice two, with `route` set to `beta`:

```json
{
  "input": {
    "route": "beta",
    "metric": "defect_rate",
    "region": "emea"
  }
}
```

Expect 200 and `output` = `{"answer": {"metric": "defect_rate", "region": "emea"}}`. Delegations: `route` and `beta`. Children of this run: `intent-router` and `beta-lookup`, both `completed`; no `alpha-lookup` child.

**2.4** An invalid value, with `route` set to `gamma`:

```json
{
  "input": {
    "route": "gamma",
    "metric": "defect_rate",
    "region": "emea"
  }
}
```

Expect **500** `AGENT_OUTPUT_INVALID`. (An agent output that fails its schema is a server-side failure in RUN; the body carries only the code.) Find the run with `GET /api/v1/executions?agent_id={ROUTING}&status=failed` and open it. It has **one** delegation: `route`, `outcome` `failed`, `dispatched` true, `error_code` `AGENT_OUTPUT_INVALID`. Its children: **one**, `intent-router`, status `failed`. The router ran; no `alpha-lookup` or `beta-lookup` was created.

## 3. Parallel branches

**3.1** Register and publish. Save as **FANOUT**. The two branches run at the same time and write only their own step output.

```json
{
  "key": "fanout-supervisor",
  "runtime_type": "workflow",
  "role": "supervisor",
  "config": {
    "display_name": "Fan-out supervisor (synthetic)",
    "input_schema": {
      "type": "object",
      "properties": {
        "route": {
          "type": "string",
          "maxLength": 20
        },
        "metric": {
          "type": "string",
          "maxLength": 40
        },
        "region": {
          "type": "string",
          "maxLength": 40
        }
      },
      "required": [
        "route",
        "metric",
        "region"
      ],
      "additionalProperties": false
    },
    "output_schema": {
      "type": "object",
      "properties": {
        "left": {
          "type": "object"
        },
        "right": {
          "type": "object"
        }
      },
      "required": [
        "left",
        "right"
      ]
    },
    "runtime_config": {
      "steps": [
        {
          "parallel": [
            {
              "id": "left",
              "delegate": "alpha-lookup",
              "input": {
                "metric": "/input/metric"
              }
            },
            {
              "id": "right",
              "delegate": "beta-lookup",
              "input": {
                "metric": "/input/metric",
                "region": "/input/region"
              }
            }
          ]
        }
      ],
      "output": {
        "left": "/steps/left/output/echo",
        "right": "/steps/right/output/echo"
      }
    },
    "delegates": [
      {
        "key": "alpha-lookup",
        "version": 1
      },
      {
        "key": "beta-lookup",
        "version": 1
      }
    ]
  }
}
```

**3.2** Execute FANOUT with the `alpha` body of 2.2. Expect 200:

```json
{"left": {"metric": "defect_rate"}, "right": {"metric": "defect_rate", "region": "emea"}}
```

`delegations` lists `left` then `right` (declaration order, whichever finished first). Two children, both `completed`.

## 4. Handoff

**4.1** Register and publish. Save as **HANDOFF**. The last step hands the run over: its output is the supervisor's output, so its output schema must be the same as the supervisor's.

```json
{
  "key": "handoff-supervisor",
  "runtime_type": "workflow",
  "role": "supervisor",
  "config": {
    "display_name": "Handoff supervisor (synthetic)",
    "input_schema": {
      "type": "object",
      "properties": {
        "route": {
          "type": "string",
          "maxLength": 20
        },
        "metric": {
          "type": "string",
          "maxLength": 40
        },
        "region": {
          "type": "string",
          "maxLength": 40
        }
      },
      "required": [
        "route",
        "metric",
        "region"
      ],
      "additionalProperties": false
    },
    "output_schema": {
      "type": "object",
      "properties": {
        "echo": {
          "type": "object"
        }
      },
      "required": [
        "echo"
      ]
    },
    "runtime_config": {
      "steps": [
        {
          "id": "check",
          "delegate": "alpha-lookup",
          "input": {
            "metric": "/input/metric"
          }
        },
        {
          "id": "final",
          "handoff": "beta-lookup",
          "input": {
            "metric": "/input/metric",
            "region": "/input/region"
          }
        }
      ]
    },
    "delegates": [
      {
        "key": "alpha-lookup",
        "version": 1
      },
      {
        "key": "beta-lookup",
        "version": 1
      }
    ]
  }
}
```

**4.2** Execute HANDOFF with the `alpha` body of 2.2. Expect 200 and `output` = `{"echo": {"metric": "defect_rate", "region": "emea"}}` (BETA's answer). Delegations: `check` (ALPHA) and `final` (BETA), both `succeeded`.

## 5. A failure stops new branches

**5.1** Register and publish the slow specialist (the fake model `hang` never answers, and its own limit is 3 seconds). Save its ID as **SLOW**.

```json
{
  "key": "slow-lookup",
  "runtime_type": "llm",
  "role": "specialist",
  "config": {
    "display_name": "Slow lookup (synthetic)",
    "input_schema": {
      "type": "object",
      "properties": {
        "metric": {
          "type": "string",
          "maxLength": 40
        }
      },
      "required": [
        "metric"
      ],
      "additionalProperties": false
    },
    "output_schema": {
      "type": "object",
      "properties": {
        "echo": {
          "type": "object"
        }
      },
      "required": [
        "echo"
      ]
    },
    "runtime_config": {
      "llm_config_version": 1,
      "model": {
        "provider": "fake",
        "name": "hang"
      },
      "instructions": "Never answers.",
      "generation": {
        "max_output_tokens": 100
      }
    },
    "execution": {
      "timeout_seconds": 3
    }
  }
}
```

**5.2** Register and publish. Save as **FAILFAST**. Its `limits.max_parallel` of 1 lowers the operator's limit, so the branches start one at a time, in order.

```json
{
  "key": "failfast-supervisor",
  "runtime_type": "workflow",
  "role": "supervisor",
  "config": {
    "display_name": "Fail-fast supervisor (synthetic)",
    "input_schema": {
      "type": "object",
      "properties": {
        "route": {
          "type": "string",
          "maxLength": 20
        },
        "metric": {
          "type": "string",
          "maxLength": 40
        },
        "region": {
          "type": "string",
          "maxLength": 40
        }
      },
      "required": [
        "route",
        "metric",
        "region"
      ],
      "additionalProperties": false
    },
    "output_schema": {
      "type": "object",
      "properties": {
        "left": {
          "type": "object"
        },
        "right": {
          "type": "object"
        }
      },
      "required": [
        "left",
        "right"
      ]
    },
    "runtime_config": {
      "steps": [
        {
          "parallel": [
            {
              "id": "left",
              "delegate": "slow-lookup",
              "input": {
                "metric": "/input/metric"
              }
            },
            {
              "id": "right",
              "delegate": "alpha-lookup",
              "input": {
                "metric": "/input/metric"
              }
            }
          ]
        }
      ],
      "output": {
        "left": "/steps/left/output/echo",
        "right": "/steps/right/output/echo"
      },
      "limits": {
        "max_parallel": 1
      }
    },
    "delegates": [
      {
        "key": "slow-lookup",
        "version": 1
      },
      {
        "key": "alpha-lookup",
        "version": 1
      }
    ]
  }
}
```

**5.3** Execute FAILFAST with the `alpha` body of 2.2. After about 2.5 seconds: **504** `AGENT_TIMEOUT`. Open the failed run (list the agent's executions): status `timed_out`; **one** delegation, `left` (`slow-lookup`), `timed_out`, dispatched. Children: **one**, `slow-lookup`, `timed_out`. The `right` branch (`alpha-lookup`) was never started, so there is no child for it.

## 6. Checks at publication

**6.1** A handoff to a delegate whose output schema differs from the supervisor's is refused. Register this and publish it:

```json
{
  "key": "closing-supervisor",
  "runtime_type": "workflow",
  "role": "supervisor",
  "config": {
    "display_name": "Closing supervisor (synthetic)",
    "input_schema": {
      "type": "object",
      "properties": {
        "route": {
          "type": "string",
          "maxLength": 20
        },
        "metric": {
          "type": "string",
          "maxLength": 40
        },
        "region": {
          "type": "string",
          "maxLength": 40
        }
      },
      "required": [
        "route",
        "metric",
        "region"
      ],
      "additionalProperties": false
    },
    "output_schema": {
      "type": "object"
    },
    "runtime_config": {
      "steps": [
        {
          "id": "final",
          "handoff": "beta-lookup",
          "input": {
            "metric": "/input/metric",
            "region": "/input/region"
          }
        }
      ]
    },
    "delegates": [
      {
        "key": "beta-lookup",
        "version": 1
      }
    ]
  }
}
```

Expect 422 `INVALID_AGENT_CONFIGURATION` with one issue at `runtime_config.steps.0.handoff`, type `handoff_schema`.

**6.2** A branch cannot read a sibling. Register this and publish it:

```json
{
  "key": "peeking-supervisor",
  "runtime_type": "workflow",
  "role": "supervisor",
  "config": {
    "display_name": "Peeking supervisor (synthetic)",
    "input_schema": {
      "type": "object",
      "properties": {
        "route": {
          "type": "string",
          "maxLength": 20
        },
        "metric": {
          "type": "string",
          "maxLength": 40
        },
        "region": {
          "type": "string",
          "maxLength": 40
        }
      },
      "required": [
        "route",
        "metric",
        "region"
      ],
      "additionalProperties": false
    },
    "output_schema": {
      "type": "object",
      "properties": {
        "left": {
          "type": "object"
        },
        "right": {
          "type": "object"
        }
      },
      "required": [
        "left",
        "right"
      ]
    },
    "runtime_config": {
      "steps": [
        {
          "parallel": [
            {
              "id": "left",
              "delegate": "alpha-lookup",
              "input": {
                "metric": "/input/metric"
              }
            },
            {
              "id": "right",
              "delegate": "alpha-lookup",
              "input": {
                "metric": "/steps/left/output/echo/metric"
              }
            }
          ]
        }
      ],
      "output": {
        "left": "/steps/left/output/echo",
        "right": "/steps/right/output/echo"
      }
    },
    "delegates": [
      {
        "key": "alpha-lookup",
        "version": 1
      }
    ]
  }
}
```

Expect 422 with one issue at `runtime_config.steps.0.parallel.1.input.metric`, type `unknown_step`.

## What is not shown here

The plain launcher registers no Python handlers and no controllable gates, so the following are covered by automated tests only (`tests/unit/test_workflow_shapes.py`): the cap on concurrent work across a whole nested tree, nested supervisors at a cap of one, outputs that do not depend on the finishing order, cancellation of every started branch, and two siblings that cannot both spend the same remaining budget.

A client that disconnects does **not** stop a run: it continues until it finishes or its deadline passes (try `curl --max-time 1` on step 5.3, then read the run: it is still `running`, then `timed_out`). A run is cancelled only when the server task that runs it is cancelled.

## Finish

Press Ctrl+C in the server window, then:

```powershell
Remove-Item Env:RUN_AGENTIC_REPOSITORY_BACKEND, Env:RUN_AGENTIC_LLM_PROVIDERS, Env:RUN_AGENTIC_LLM_ALLOWED_MODELS
```
