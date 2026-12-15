# Manual testing guides

| Milestone | Guide | Automatic version |
|---|---|---|
| M3 PostgreSQL persistence | [database operations](../database/operations.md) | `scripts\demo\m3_demo.ps1` |
| M4 LLM gateway (offline fake provider) | [specification 004](../specifications/004-llm-gateway.md) | `python scripts\demo\m4_demo.py` |
| M5 prompts and tools | [M5 walkthrough](m5-manual-walkthrough.md) | `scripts\demo\m5_demo.ps1` |
| **M6 complete: start here** (demo, all shapes, recovery, Swagger guide) | [M6 walkthrough](m6-manual-walkthrough.md) | `scripts\demo\m6_demo.ps1` (close any demo host first; parts B and C use `run_agentic_test`) |
| M6 Phase 2 delegation (memory mode) | [M6 Phase 2 walkthrough](m6-phase2-delegation-walkthrough.md) | none; run in Swagger |
| M6 Phase 3 routing, parallel, handoff (memory mode) | [M6 Phase 3 walkthrough](m6-phase3-routing-walkthrough.md) | none; run in Swagger |
| M6 Phase 4 crash recovery of a supervisor (PostgreSQL test database) | [M6 Phase 4 walkthrough](m6-phase4-restart-walkthrough.md) | `python scripts\demo\m6_restart_host.py` |
| M6 Phase 5 retries and compensation (PostgreSQL test database) | [M6 Phase 5 walkthrough](m6-phase5-retry-compensation-walkthrough.md) | `python scripts\demo\m6_restart_host.py` (retry and lost-response scenarios: `pytest`, test host) |
| M6 Phase 6 request idempotency and resume (PostgreSQL test database) | [M6 Phase 6 walkthrough](m6-phase6-resume-idempotency-walkthrough.md) | `python scripts\demo\m6_restart_host.py` (simultaneous requests and resumes, crash cases: `pytest`, test host) |

Demonstrations use the disposable database `run_agentic_test` or memory, never `run_agentic_db`. The automated suite empties `run_agentic_test`.
