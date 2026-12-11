# ADR-0008: AgentRepository port, atomicity and concurrency

Status: Accepted (M2). Implemented for PostgreSQL in M3: see ADR-0012 and ADR-0013.

## Context
M2 stores agents in memory; M3 moves them to PostgreSQL without changing use cases. Lifecycle changes race with each other (publish vs. update, archive vs. create).

## Decision
- `AgentRepository` exposes **intent-level atomic operations** (not generic CRUD): `add_agent`, `create_draft` (atomic version-number allocation + one-draft rule), `update_draft`, `publish_version`, `archive_version`, `archive_agent`, and consistent reads (`get_snapshot`, `list_agents`, `resolve_executable`).
- **Optimistic concurrency** with integer revisions. Version mutations carry `expected_revision`; draft creation and agent archival carry `expected_agent_revision`. The agent revision changes when versions are created/published/archived or the agent is archived, not on draft content edits. Revisions are returned in every relevant response.
- Check order: not found → agent archived → lifecycle state → revision conflict. Archived agents accept no mutation.
- Lifecycle rules live in the domain (`AgentVersion.transition`, `with_config`, `select_executable_version`) and are shared by all adapters.
- Domain objects are frozen with deeply frozen JSON, so adapters can return stored objects safely.
- The in-memory adapter serialises mutators with one `asyncio.Lock`; a shared **contract test suite** (including races, verified to fail without the lock) defines behaviour for every adapter. Data is lost on restart and is per-process.
- PostgreSQL mapping (M3): unique key; unique `(agent_id, number)`; partial unique draft index; `UPDATE … WHERE revision = …`; allocation counter updated in the same transaction; JSONB configs; UTC `timestamptz`.

## Consequences
+ Use cases are persistence-agnostic; race behaviour is specified once.
− Clients must send revisions; stale writes get 409 and must reload.
− Offset pagination only (cursor pagination can be added compatibly).
