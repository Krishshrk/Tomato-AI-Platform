# Tomato AI Platform

Python reference implementation of Tomato's internal model gateway. It exposes an OpenAI style `POST /v1/chat/completions`, a team and prompt control API, a small admin dashboard, an async trace pipeline, a prompt evaluator, and a refund agent. The default local backend is deterministic mock inference. To use real models, configure at least two provider credentials.

## Run with the service stack

Requires Docker Compose. Set provider keys in the environment, then:

```sh
export OPENAI_API_KEY=...
export ANTHROPIC_API_KEY=...
docker compose up --build
```

Open `http://localhost:8000`. The stack uses pgvector/Postgres for control state, durable trace records and vector cache, and Redis for per-key RPM counters plus a Redis Streams trace queue. `TOMATO_EVAL_HOOKS=1` enables the exact evaluation team/provider hooks. For local development without Docker, install `requirements.txt`, set `TOMATO_EVAL_HOOKS=1`, and run `uvicorn app.main:app --reload`; JSON file and process-local backends are used unless `DATABASE_URL` and `REDIS_URL` are set.

Create a team and key:

```sh
curl -X POST http://localhost:8000/api/eval/team \
  -H 'content-type: application/json' \
  -d '{"name":"refunds","rpm":60,"budget_inr":100,"blocked_topics":["investment advice"]}'
```

Use the returned `api_key` as `Authorization: Bearer ...`. Send `model: "auto"` to use the team's routing policy (`cheapest`, `fastest`, or `best_quality`). `X-Tomato-Chaos: fail-provider=openai` injects a request-scoped provider failure and routes to an alternate or the local mock. Provider names are returned by `/api/eval/providers`.

```sh
curl http://localhost:8000/v1/chat/completions \
  -H 'Authorization: Bearer YOUR_KEY' -H 'content-type: application/json' \
  -d '{"model":"auto","messages":[{"role":"user","content":"Hello"}],"stream":true}'
```

The reference agent can run with `TOMATO_API_KEY=... python -m app.refund_agent`. Its tool loop uses the gateway for both model calls and looks up orders from a mock database in the agent process.

## Prompt versions and evaluations

Create versions with `POST /api/prompts/refund/versions` and JSON such as `{"template":"Resolve this refund request: {input}","variables":["input"]}`. Add cases at `POST /api/evals/datasets` as `{"name":"default","cases":[{"input":"...","expected":"..."}]}`. Start the v1/v2 by two model comparison with `POST /api/evals/run` and poll `GET /api/evals`. The report includes exact expected-substring accuracy, mean latency, and provider-reported token cost. Promote without deploying using `POST /api/prompts/refund/promote/2`.

## Request and data path

```text
Team app -> FastAPI gateway -> provider adapter(s)
                 |                     |
                 +-> Redis RPM/cache    +-> fallback + circuit breaker
                 +-> Redis Streams -> trace worker -> Postgres traces
                 +-> Postgres control state / pgvector semantic cache
```

The request path emits a trace to Redis Streams and does not wait for trace persistence. Cache keys are scoped by team and model; candidates must exceed each team's cosine threshold and TTL. Requests with tool calls or streaming are never served from cache. PII patterns are scrubbed from message text before provider calls. The gateway doesn't store request text in trace rows. Schema output accepts OpenAI `response_format.json_schema` and retries once with a repair instruction.

## Limits and known boundaries

OpenAI and Groq use the OpenAI chat protocol; Anthropic has a native messages adapter. Provider pricing is a configurable starter table in `app/main.py`; replace it with your negotiated INR rates before relying on spend controls. Provider accounting uses returned token usage, while cache hits are charged zero. The local mock allows end-to-end walkthroughs without credentials; it is not a substitute for configuring two live providers. Requests can provide `prompt_name` and `prompt_variables` to use the active registry version without redeploying.

The service uses a JSON snapshot in Postgres for the control plane and indexed Postgres rows for traces/cache. At larger scale, split control entities into relational tables, partition traces, and move inference to multiple gateway replicas. The in-memory circuit breaker is per process and does not coordinate across replicas. Provider streaming currently emits an OpenAI SSE response after the upstream completion has been collected; it preserves stream API shape and tool deltas but is not token-by-token upstream streaming. The local load result below is an in-process mock measurement, not an end-to-end deployment benchmark.

## Verification and load test

Run the unit and API smoke checks with:

```powershell
python -m unittest discover -s tests -v
python scripts/load_test.py
```

With Docker Compose running, verify the containerized gateway, SSE response shape, chaos path, tool call, async traces, and in-container refund agent with:

```powershell
python scripts/compose_smoke.py
```

That smoke run passed all eight checks against the current Compose stack using the local mock provider. No provider credentials are available in this environment, so it does not validate real OpenAI/Anthropic traffic.

The load harness sends 50 concurrent SSE-shaped mock-provider requests through FastAPI's in-process ASGI transport. The latest local run reported p50 22.00 ms and p95 32.20 ms for 50 requests. That is a local gateway-path measurement with provider time excluded by using the mock, not a Docker, network, or production SLO measurement. Run `LOAD_ROUNDS=10` (PowerShell: `$env:LOAD_ROUNDS=10; python scripts/load_test.py`) to repeat batches.

The smoke tests do not establish full checklist completion. Specifically, upstream token-by-token streaming, a user-facing team/key/policy admin UI, a separate durable eval worker, shadow traffic, a production-grade embedding model, and live two-provider fallback tests remain open. Dashboard and eval comparisons are prototypes; the local mock measurement must not be presented as the production 50-stream SLO.
