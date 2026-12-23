# Tomato AI Platform architecture

## Services and boundaries

```mermaid
flowchart LR
  App[Team application] -->|OpenAI API + team bearer key| G[FastAPI gateway]
  G --> R[Provider router]
  R --> O[OpenAI]
  R --> A[Anthropic]
  R --> Q[Groq]
  G -->|RPM counter, response cache| Redis[(Redis)]
  G -->|control state, vector cache| PG[(Postgres + pgvector)]
  G -->|XADD trace| Stream[Redis Streams]
  Stream --> W[Async trace consumer]
  W --> PG
  Admin[Dashboard and control API] --> G
  Eval[Async eval task] --> R
  Agent[Refund agent] -->|tool loop| G
  Agent --> Orders[(Mock orders DB)]
```

`gateway` is the only synchronous model-facing service. Provider calls are made in the request handler; trace persistence is downstream of the Redis Streams enqueue. The dashboard and control API run in the gateway and require HTTP Basic authentication. Evaluation jobs remain asyncio tasks in the gateway. The trace consumer is a separate `trace-worker` process so a request-serving platform does not need to keep a queue consumer alive in its web process.

## Request hot path

1. Authenticate the team key and load its policy and limits.
2. Atomically increment the Redis per-minute key counter, or use the process-local fallback in local mode.
3. Scrub message text for Indian mobile numbers, email, Aadhaar-like number groups and PAN patterns; reject blocked topic substrings.
4. Build a team/model scoped cache query. Cache is bypassed for tools and streaming. A request-scoped chaos header removes only the named provider from this request's route.
5. Order configured providers by policy and try each twice with short increasing delays. The circuit breaker opens after three failed requests for that provider/team and expires after 15 seconds; a later request acts as its probe and success closes it.
6. Validate optional JSON-schema output, with one repair call if the first response fails validation.
7. Enforce token and spend budgets, update team usage and enqueue a trace.

Streaming returns OpenAI SSE chunks and tool-call deltas. In this version the provider result is collected before SSE emission, so first-token latency is not streamed from the upstream provider. That is an implementation gap for production streaming and should be fixed before a latency-sensitive rollout.

## Cache safety

Vectors are deterministic local word/character feature vectors, stored and searched with pgvector in Compose. The cache is isolated by team and model; its signature also includes messages, temperature, top-p, max output tokens and response format. TTL and cosine threshold are per team. Tool and stream requests bypass cache. For answers that vary by user, teams should disable caching or use a high threshold. This approximate vectorizer is a prototype, not a quality-calibrated embedding model; threshold alone cannot prove that two prompts have interchangeable answers. In production, use a semantic embedding model plus a response-safety policy and evaluate false-positive cache matches before enabling it broadly.

## Trace fields and queue behavior

Each successful model request records team, policy route, selected provider, model, provider token counts, configured INR cost, total gateway latency, cache result, fallback flag, and timestamp. With Redis configured, the gateway appends the trace payload to `tomato:traces`; the separate worker writes a normalized Postgres trace row and a control-plane snapshot, then acknowledges the stream message. Failed writes remain pending and are reclaimed with `XAUTOCLAIM`; trace IDs are idempotent in the control snapshot. The API does not wait for database persistence. Queue append itself is on the hot path. Local mode without Redis uses an in-process asyncio queue.

Render deploys the gateway as a Docker web service, the trace consumer as a Docker background worker, Postgres with pgvector, and Redis-compatible Key Value in one region. The gateway sets `TOMATO_TRACE_WORKER=0`; the standalone worker runs `python -m app.trace_worker`. This removes the long-running consumer from Vercel-style request functions. The admin UI and all `/api/*` control routes require Basic Auth; `TOMATO_EVAL_HOOKS=1` intentionally opens only the named team/provider evaluation hooks for test deployments.

## Walkthrough questions

- **Where does the hot path end?** At the successful enqueue of the request trace and construction of the model response. Postgres trace persistence is async; queue append and usage/control writes are still synchronous dependencies.
- **How does the breaker open and recover?** After three request-level failures, a provider is skipped for 15 seconds. After expiry the next request tries it; success clears the breaker, failure increments it again. This is per-process state, not shared between gateway replicas.
- **How do we avoid wrong cache answers?** Separate team/model namespaces, complete generation signature, strict configurable threshold/TTL, and no cache for tool or stream calls. These controls reduce risk but this prototype's feature vector cannot guarantee semantic equivalence. Use a real embedding model and false-hit evals before production.
- **What breaks first at 10x?** The JSON snapshot control store causes write contention and lost-update risk across concurrent gateway workers; process-local breaker and telemetry diverge across replicas; Redis/DB synchronous calls add tail latency; one process owns the eval worker. Replace snapshot writes with relational transactions, use distributed breaker state, and scale dedicated gateway/worker replicas with queue backpressure before 10x.

## Verification boundaries

`python -m unittest discover -s tests -v` exercises mock-provider chat, tool calls, SSE framing, chaos injection, caching, blocked topics and outbound PII scrubbing. It does not validate live provider schemas, Postgres migrations, Redis failover, deployment security or production streaming. The benchmark script reports mock-provider measurements on the local machine and is not a deployment SLO.
