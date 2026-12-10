# ADR-0007: Agent identity, versioning and lifecycle

Status: Accepted (M2)

## Context
Agents must be registered, edited safely, published immutably and executed by a stable identifier, while keeping identity, versioned configuration, runtime type and orchestration role separate. Persistence (M3), the Angular Agent Builder and later deployment management (M10) must not require contract changes.

## Decision
- **Identity** is a server-generated UUID plus a unique, immutable, URL-safe `key`. **Versions** are numbered per agent (1…n, monotonic, never reused) and also carry a `version_id` UUID. Version numbers are unrelated to the framework release version.
- `runtime_type` and `role` are **immutable properties of the agent identity**; configuration (including `runtime_config`) is versioned. This keeps filtering/indexing simple and lets each provider validate `runtime_config` unambiguously. *Migration:* to change runtime type or role, register a new agent; a future milestone may add an explicit, audited "migrate" operation (new agent version lineage) without changing existing contracts. Role values `supervisor`/`specialist` exist but are rejected until M6.
- Version lifecycle: `DRAFT → PUBLISHED → ARCHIVED`, plus `DRAFT → ARCHIVED` (discard). Published and archived configurations are immutable; a change needs a new draft. At most one draft per agent. Agent status is derived; agent archival is irreversible and archives every version.
- **Default executable version** = highest published version of a non-archived agent, computed (no stored pointer). Archiving it falls back to the next-highest published version. This is version-selection fallback, not deployment rollback. Explicit versions must be published. Environment-specific activation and rollback history are M10.
- Configurations are validated strictly on register, draft update and publish; unknown or unimplemented settings are rejected.

## Consequences
+ No mutable "current version" pointer to keep consistent; rollback by archiving.
+ Stable contracts for Studio and PostgreSQL.
− Publishing a newer version immediately becomes the default (no staged activation until M10).
− Changing runtime type requires a new agent.
