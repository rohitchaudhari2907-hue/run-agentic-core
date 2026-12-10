# ADR-0011: Structured JSON contracts and request-body limit

Status: Accepted (M2)

## Decision
- **Additive M1 change.** `AgentInput` gains `data` and `AgentResult` gains `data` (deeply frozen JSON objects). Invariant: exactly one of `message`/`data` (input) and `output`/`data` (result) is set; both or neither raises. Positional M1 construction (`AgentInput("hi")`, `AgentResult(output="x")`) and the M1 endpoint and `MockAgentRuntime` are unchanged. All 83 M1 tests pass unmodified.
- **Request body limit.** `BodySizeLimitMiddleware` counts bytes on the ASGI request stream (default 1 MiB), independent of `Content-Length`, including chunked bodies, without buffering beyond the limit. It raises `HTTPException(413)` while the application reads the body, so the standard envelope and correlation ID are preserved. A reverse-proxy limit is still required in production.
- Frozen JSON helpers (`freeze_json`, `thaw_json`) in the domain keep stored configurations and execution payloads immutable and shareable across concurrent executions.

## Consequences
+ Existing M1 clients are unaffected.
− `AgentResult.output` is now optional (`None` for structured results); runtimes must return exactly one representation.
