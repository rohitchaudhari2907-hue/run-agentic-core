# ADR-0009: Restricted JSON Schema validation

Status: Accepted (M2)

## Context
Agents declare JSON input/output schemas supplied by API users. Schemas and payloads are untrusted: they can reference external resources, carry catastrophic regular expressions or be crafted to consume CPU.

## Decision
- Use `jsonschema` (Draft 2020-12) with `referencing`, behind the application ports `SchemaValidator`/`CompiledSchema`. Only `infrastructure/json_schema_validator.py` may import them (narrow allowlist in the architecture test); domain and application stay standard-library-only.
- A **keyword allowlist walker** runs before the library sees a schema. It inspects keywords only at schema positions, so property names, `enum`/`const` values, `default` and `examples` are data. All references (internal and external), `pattern`/`patternProperties`, `format`, `uniqueItems`, conditionals and unknown keywords are rejected. The validator is built with an empty `Registry`; nothing can be retrieved.
- Limits: schema bytes/nodes/depth, combinator depth/branching; payload bytes/depth/nodes; finite numbers; and a work budget `schema nodes × payload nodes`. Compile-time limits are structural; they are **not** a time guarantee.
- Validation is synchronous CPU work. Workloads above a threshold run in a dedicated, bounded `ValidationExecutor` (`RUN_AGENTIC_MAX_CONCURRENT_VALIDATIONS`, default 4) so the event loop and the execution deadline remain responsive. A pool slot is taken **before** a job is submitted and released only when the worker thread has actually finished, so timed-out or cancelled requests cannot accumulate running threads beyond the limit and capacity is never released prematurely. Waiting for a slot is cancellable and covered by the deadline. Worker failures are always observed and logged by type only. Application shutdown rejects new work, cancels queued jobs and logs the number of still-running ones; running threads cannot be killed and finish on their own. Small validations (below the offload threshold) run inline and are bounded by the work budget. Process isolation with hard limits is tracked in the production-readiness gate.
- Errors are sanitised: fixed messages, allowlisted keyword names, and only property names declared by the schema; never submitted values or schema text.
- Compiled schemas are cached only for published versions, keyed `(version_id, kind)`, in a bounded LRU; draft schemas are never cached.

## Consequences
+ Safe by construction against SSRF/file reads via `$ref` and ReDoS.
− Users cannot reuse definitions (`$defs`) or constrain strings with patterns; this can be relaxed later with a safe regex engine and bounded reference resolution.
− Worst-case validation time is bounded by configuration, not enforced by interruption.
