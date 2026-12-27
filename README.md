# Tomato AI Platform

## Live demo

Gateway and admin dashboard: [https://tomato-gateway-52oy.onrender.com/](https://tomato-gateway-52oy.onrender.com/)

Admin username: `admin`. The password is configured privately as `TOMATO_ADMIN_PASSWORD` in Render and is intentionally not published in this public repository. The admin account can create API keys and change team settings.

Python reference implementation of Tomato's internal model gateway. It exposes an OpenAI style `POST /v1/chat/completions`, a team and prompt control API, an admin dashboard, an async trace pipeline, a prompt evaluator, and a refund agent. Local runs use deterministic mock inference unless provider keys are configured. The zero-cost provider adapters are Gemini and Groq.

## Run with the service stack

Requires Docker Compose. Put provider keys and a long random `TOMATO_ADMIN_PASSWORD` in `.env`, then:

```powershell
$env:GEMINI_API_KEY="your-google-ai-studio-key"
$env:GROQ_API_KEY="your-groq-cloud-key"
docker compose up -d --build
```

Open `http://localhost:8000` and sign in to the browser's Basic Auth prompt with username `admin` and the password from `.env`. The stack uses pgvector/Postgres for control state, durable trace records and vector cache, and Redis for per-key RPM counters plus a Redis Streams trace queue. A separate `trace-worker` service consumes the queue. `TOMATO_EVAL_HOOKS=1` enables the exact unauthenticated evaluation team/provider hooks for local evaluation; production should set it to `0`. For local development without Docker, install `requirements.txt`, set `TOMATO_ADMIN_PASSWORD` and `TOMATO_EVAL_HOOKS=1`, and run `uvicorn app.main:app --reload`; JSON file and process-local backends are used unless `DATABASE_URL` and `REDIS_URL` are set.

## Deploy on Render

`render.yaml` defines a Docker web service, a separate always-on trace worker, Render Postgres with pgvector, and Redis-compatible Render Key Value. Create a Render Blueprint from this repository and provide `GEMINI_API_KEY`, `GROQ_API_KEY`, and a strong `TOMATO_ADMIN_PASSWORD` when prompted. The template disables public eval hooks and keeps the trace consumer out of the web process. The worker consumes Redis Streams independently and retries pending messages after failures. Render background workers and production-grade Postgres/Key Value plans are paid services; the Blueprint uses paid plans and should be reviewed in Render's deployment summary before creation. Free Render Postgres expires after 30 days and free services aren't intended for production.

After deployment, open the gateway URL and authenticate with username `admin` and the password entered for `TOMATO_ADMIN_PASSWORD`. Check `/health`, `/docs`, and the dashboard. The managed database extension setup runs at gateway startup. Keep provider keys and the admin password in Render environment variables; do not commit `.env`.

Create a team and key:

```sh
curl -X POST http://localhost:8000/api/eval/team \
  -H 'content-type: application/json' \
  -d '{"name":"refunds","rpm":60,"budget_inr":100,"blocked_topics":["investment advice"]}'
```

Use the returned `api_key` as `Authorization: Bearer ...`. Send `model: "auto"` to use the team's routing policy (`cheapest`, `fastest`, or `best_quality`). With only Gemini and Groq keys configured, cheapest routes to the free Groq model first and falls back to Gemini; fastest uses Groq first and best quality prefers Gemini. `X-Tomato-Chaos: fail-provider=groq` injects a request-scoped provider failure. Provider names are returned by `/api/eval/providers`.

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

Gemini and Groq use their OpenAI-compatible chat endpoints. Defaults are `gemini-3.5-flash-lite` and Groq's `openai/gpt-oss-20b`; override with `GEMINI_MODEL` and `GROQ_MODEL`. Google marks Gemini 3.5 Flash-Lite input/output free on eligible Free Tier projects; exact quotas and eligibility are project-specific in AI Studio. Google says Free Tier content can be used to improve its products, so don't send sensitive production prompts under those terms. Groq's current free-plan table lists `openai/gpt-oss-20b` at 10 RPM and 100 RPD, with organization-level limits; check your account's live limits. [Google Gemini API pricing](https://ai.google.dev/gemini-api/docs/pricing), [Gemini OpenAI compatibility](https://ai.google.dev/gemini-api/docs/openai), [Groq rate limits](https://console.groq.com/docs/rate-limits).

The usage/cost table is zero for these free model configurations by default, but the gateway cannot determine whether your provider account is eligible for a free tier or has billing enabled. Set `GEMINI_INPUT_RATE_INR_PER_MILLION`, `GEMINI_OUTPUT_RATE_INR_PER_MILLION`, `GROQ_INPUT_RATE_INR_PER_MILLION`, and `GROQ_OUTPUT_RATE_INR_PER_MILLION` to configure internal estimated rates. These rates calculate estimated INR from provider-returned token counts; they are not fetched from provider billing APIs and do not represent an invoice. Cache hits are charged zero. Requests can provide `prompt_name` and `prompt_variables` to use the active registry version without redeploying.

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

The Compose smoke run passed all eleven checks against the stack using the local mock provider, including rendering the admin UI and saving a team policy. With Gemini/Groq keys configured in `.env`, run `python scripts/live_provider_check.py` to exercise each real adapter through `model: auto` without printing keys. A live run in this workspace has successfully received non-empty answers from both providers.

The load harness sends 50 concurrent SSE-shaped mock-provider requests through FastAPI's in-process ASGI transport. The latest local run reported p50 22.00 ms and p95 32.20 ms for 50 requests. That is a local gateway-path measurement with provider time excluded by using the mock, not a Docker, network, or production SLO measurement. Run `LOAD_ROUNDS=10` (PowerShell: `$env:LOAD_ROUNDS=10; python scripts/load_test.py`) to repeat batches.

The smoke tests do not establish full checklist completion. Specifically, upstream token-by-token streaming, a separate durable eval worker, shadow traffic, a production-grade embedding model, and live two-provider fallback tests remain open. Dashboard and eval comparisons are prototypes; the local mock measurement must not be presented as the production 50-stream SLO.
