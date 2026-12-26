# ops-triage-agent

[![CI](https://github.com/realnribal/ops-triage-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/realnribal/ops-triage-agent/actions/workflows/ci.yml)

An **Ops/SRE incident triage agent** built on a production-grade, fully open-source foundation:

- **Real open-weight LLM diagnosis**: `deepseek-ai/DeepSeek-V4.1-Flash` through Hugging Face Inference Providers (OpenAI-compatible endpoint), or any OpenAI-compatible server such as Ollama or vLLM.
- **Runbook RAG** on Markdown runbooks indexed in **ChromaDB** with its built-in ONNX `all-MiniLM-L6-v2` embeddings.
- **FastMCP tool server** in front of a tool gateway that keeps credentials away from the agent and enforces caller policy and idempotency.
- **Durable LangGraph checkpoints** in SQLite and a **human approval gate** (`interrupt()`) before any remediation.
- **Persistent async SQLite queue** with priorities (live chat before background alerts) and one active run per conversation.
- **Split long-term memory**: shared team memory and per-user preferences, isolated per `user_id`.

The design follows the production checklist in LangChain's article [*Everything you need to take an agent to production*](https://www.langchain.com/blog/everything-you-need-to-take-an-agent-to-production).

> **Status: v1.0.** All incidents, logs, services and runbooks are synthetic. The demo UI is Streamlit; the API is meant to run on Render.

## Live Demo

| Surface | URL |
| --- | --- |
| Streamlit Community Cloud | `https://YOUR-APP.streamlit.app` |
| Render API | `https://ops-triage-api.onrender.com` |
| API docs | `https://ops-triage-api.onrender.com/docs` |

Replace these placeholders after the first deploy. The UI reads `API_BASE_URL` from Streamlit secrets.

## Architecture (v0.2)

```mermaid
flowchart LR
    WEB["Web chat<br/>POST /chat<br/>priority 1"] --> ADP["Adapters<br/>to AgentRequest"]
    HOOK["Alert webhook<br/>POST /webhooks/alert<br/>priority 5"] --> ADP
    ADP --> Q[("SQLite task queue<br/>priority + per-conversation lock")]
    Q --> WK["Background worker"]

    subgraph G["LangGraph workflow"]
        direction LR
        C["collect_logs"] --> S["search_runbooks"] --> M["load_memory"] --> D["diagnose (LLM)"] --> P["propose_remediation"] --> X["execute_action<br/>interrupt(): wait for human"]
    end

    WK --> G
    G <--> CP[("SQLite checkpoints")]
    M <--> MEM[("SQLite split memory<br/>team_memory / user_memory")]
    C -- "MCP stdio" --> MCP["FastMCP server<br/>ops-triage-mcp"]
    S -- "MCP stdio" --> MCP
    X -- "MCP stdio" --> MCP
    MCP --> GW["Tool gateway<br/>policy + credentials<br/>+ idempotency store"]
    GW --> CHR[("ChromaDB<br/>runbooks/*.md<br/>ONNX MiniLM embeddings")]
    GW --> LOGS["Synthetic incident logs"]
    D -- "OpenAI-compatible HTTP" --> LLM["HF Inference Providers<br/>deepseek-ai/DeepSeek-V4.1-Flash<br/>(or Ollama / vLLM)"]
    HUMAN["Reviewer<br/>POST /runs/{run_id}/decision"] --> G
```

### How a run flows

1. `POST /chat` or `POST /webhooks/alert` converts the payload into one `AgentRequest` and **enqueues** it. The response is `202` with a `run_id` and status `queued` (add `?wait=true` to wait until the run pauses or fails).
2. The background worker claims queued jobs by priority, skipping any conversation that already has a `running` or `waiting_approval` run.
3. `collect_logs` and `search_runbooks` call the FastMCP server over stdio; `load_memory` reads team memory and the requesting user's preferences.
4. `diagnose` calls the open-weight LLM and validates its JSON strictly with Pydantic (`Diagnosis` with `cited_runbooks`, plus `ActionProposal`). Citations are kept only if they point to runbooks actually retrieved from ChromaDB.
5. `execute_action` pauses with `interrupt()`. The run becomes `waiting_approval`, the worker is free, and the conversation stays locked.
6. `POST /runs/{run_id}/decision` resumes the checkpoint. On approval the remediation is executed through MCP with idempotency key `run_id:execute_action`; on rejection nothing is executed. The conversation lock is then released.

## Project layout

```
ops-triage-agent/
├── pyproject.toml
├── .env.example
├── Dockerfile
├── docker-compose.yml
├── COMMIT_MESSAGES.md
├── data/                          # SQLite + ChromaDB live here (git-ignored)
├── runbooks/
│   ├── api-memory-leak.md
│   ├── db-post-deploy-latency.md
│   └── disk-saturation-worker.md
├── src/ops_triage/
│   ├── contracts.py               # AgentRequest, Diagnosis (+cited_runbooks), ActionProposal, RunView...
│   ├── scenarios.py               # 3 synthetic incidents (logs and metrics)
│   ├── config.py                  # settings from environment variables / .env
│   ├── queue.py                   # persistent SQLite queue, priorities, conversation lock
│   ├── memory.py                  # team_memory and user_memory tables
│   ├── service.py                 # worker + checkpointer + MCP client + LLM + memory
│   ├── mcp_server.py              # FastMCP server: read_logs, search_runbooks, execute_remediation
│   ├── mcp_client.py              # MCP client over stdio used by the agent
│   ├── rag/runbook_store.py       # ChromaDB indexing and retrieval
│   ├── agent/
│   │   ├── graph.py               # LangGraph workflow with interrupt()
│   │   └── diagnosis.py           # OpenAI-compatible LLM client + strict JSON validation
│   ├── api/
│   │   ├── adapters.py            # web chat and alert webhook -> AgentRequest
│   │   └── app.py                 # FastAPI endpoints
│   └── gateway/tool_gateway.py    # policy, credentials, idempotency store
└── tests/
    ├── conftest.py                # real local OpenAI-compatible HTTP server
    ├── test_integration.py        # real SQLite, ChromaDB, FastMCP, FastAPI, uvicorn
    └── test_live_hf.py            # live Hugging Face calls (needs HF_TOKEN)
```

## Quickstart

Requires Python 3.11 or newer.

```bash
git clone https://github.com/realnribal/ops-triage-agent.git
cd ops-triage-agent
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
# edit .env and set HF_TOKEN=<your Hugging Face token>
```

The token needs the permission *Make calls to Inference Providers*. The first runbook indexing downloads the ONNX MiniLM model (about 80 MB) into `~/.cache/chroma`.

```bash
uvicorn ops_triage.api.app:app --port 8000
```

Open http://localhost:8000/docs for the interactive API.

### Use Ollama or vLLM instead

```bash
# Ollama
LLM_BASE_URL=http://localhost:11434/v1
LLM_MODEL=qwen2.5:7b-instruct
LLM_API_KEY=ollama

# vLLM
LLM_BASE_URL=http://localhost:8000/v1
LLM_MODEL=deepseek-ai/DeepSeek-V4.1-Flash
LLM_API_KEY=local
```

### Run the FastMCP server on its own

```bash
ops-triage-mcp                               # stdio
ops-triage-mcp --transport streamable-http   # HTTP
```

### Run with Docker

```bash
docker compose up --build
```

`./data` is mounted into the container, so checkpoints, the queue, memory, idempotency receipts and the ChromaDB index survive restarts. `HF_TOKEN` is read from your local `.env`.

## API

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/health` | Liveness, configured model, LLM configured or not, indexed runbook chunks |
| GET | `/scenarios` | The 3 synthetic scenarios |
| POST | `/chat` | Enqueue a run from the web chat (priority 1). `?wait=true` waits for the pause |
| POST | `/webhooks/alert` | Enqueue a run from an Alertmanager-style alert (priority 5) |
| GET | `/queue` | Queue contents with priority and status |
| GET | `/runs/{run_id}` | Current state: queued, running, waiting approval, final result, error, trace, online `eval_score` |
| GET | `/runs/{run_id}/trace` | OpenTelemetry export for `agent-eval-tracker`: trace id, spans, latency, tokens, cost, failure rate |
| GET | `/usage` | Today's LLM calls, tokens, estimated cost and configured limits |
| POST | `/runs/{run_id}/decision` | Approve or reject; resumes the paused graph |
| GET / POST | `/memory/team` | Read or write shared team memory |
| GET / POST | `/memory/users/{user_id}` | Read or write one user's preferences |

### Examples

```bash
# Store memory
curl -s -X POST localhost:8000/memory/team -H 'Content-Type: application/json' \
  -d '{"key": "known_pattern", "value": "checkout-api leaks after cache warmup"}'
curl -s -X POST localhost:8000/memory/users/alice -H 'Content-Type: application/json' \
  -d '{"key": "language", "value": "fr"}'

# Start a run and wait until it pauses for approval
curl -s -X POST 'localhost:8000/chat?wait=true' -H 'Content-Type: application/json' \
  -d '{"scenario_id": "api-memory-leak", "user_id": "alice"}'
# -> "status": "waiting_approval", diagnosis with cited_runbooks, proposal, trace

# Simulate a server restart during the pause
#   local:  stop uvicorn (Ctrl+C) and start it again
#   docker: docker compose restart api
curl -s localhost:8000/runs/<run_id>      # still "waiting_approval"

# Approve (remediation runs once) or reject (nothing runs)
curl -s -X POST localhost:8000/runs/<run_id>/decision -H 'Content-Type: application/json' \
  -d '{"approved": true, "reviewer": "sre-oncall"}'
curl -s -X POST localhost:8000/runs/<run_id>/decision -H 'Content-Type: application/json' \
  -d '{"approved": false, "reviewer": "sre-oncall", "comment": "wait for the release window"}'
```

If the LLM credentials are missing, the endpoint is unreachable, or the model returns invalid JSON, the run ends with status `failed` and a clear `error` message; nothing is executed.

## Tests

```bash
pytest -v                  # integration tests; live Hugging Face tests are skipped without HF_TOKEN
HF_TOKEN=... pytest -m live_llm -v   # live end-to-end test against Hugging Face Inference Providers
```

The integration tests use real SQLite, real ChromaDB indexing the real `runbooks/*.md`, a real FastMCP server over stdio with the real MCP client, real FastAPI and a real uvicorn process restarted mid-pause. For the LLM, they start a real local HTTP server that speaks the OpenAI `/v1/chat/completions` protocol, so the production OpenAI client code runs end to end without an internet key. The live tests call `https://router.huggingface.co/v1` with `deepseek-ai/DeepSeek-V4.1-Flash`.

## Configuration

| Variable | Default | Description |
| --- | --- | --- |
| `LLM_BASE_URL` | `https://router.huggingface.co/v1` | OpenAI-compatible endpoint |
| `LLM_MODEL` | `deepseek-ai/DeepSeek-V4.1-Flash` | Open-weight model name |
| `HF_TOKEN` | empty | Hugging Face token (or use `LLM_API_KEY`) |
| `LLM_API_KEY` | empty | Alternative key name for Ollama / vLLM |
| `LLM_TIMEOUT_SECONDS` | `60` | LLM request timeout |
| `CHECKPOINT_DB_PATH` | `data/checkpoints.db` | SQLite file for checkpoints, queue, memory and idempotency |
| `CHROMA_DB_PATH` | `data/chroma` | Persistent ChromaDB directory |
| `RUNBOOKS_DIR` | `runbooks` | Markdown runbooks |
| `GATEWAY_API_TOKEN` | `change-me-local-token` | Placeholder held only by the gateway. Never commit a real secret. |
| `MAX_STEPS_PER_RUN` | `6` | Graph steps allowed in one run. The approval resume does not count as a new step. |
| `MAX_LLM_CALLS_PER_RUN` | `2` | LLM calls allowed in one run. |
| `MAX_DAILY_LLM_CALLS` | `50` | LLM calls allowed per UTC day. |
| `MAX_DAILY_BUDGET_USD` | `1.00` | Estimated daily spend. A run that would exceed a limit fails with `budget_exceeded` before Hugging Face is called. |
| `LLM_PRICE_INPUT_PER_MTOK` | `0.20` | Estimated input price, USD per million tokens. |
| `LLM_PRICE_OUTPUT_PER_MTOK` | `0.80` | Estimated output price, USD per million tokens. |

## Guardrails, quotas, traces and evals

- **PII masking** (`guardrails.py`) runs in code before the LLM sees logs, the user message or memory. Emails, bearer tokens, `hf_...`, `sk-...`, passwords and private or client IPs become `[REDACTED_EMAIL]`, `[REDACTED_TOKEN]` or `[REDACTED_IP]`. The trace stores only counts.
- **Budgets** (`budget.py`) live in SQLite. `GET /usage` shows the day. Exceeding a step limit fails the run with `step_limit_exceeded`.
- **OpenTelemetry** (`telemetry.py`) records one span per graph node and per MCP tool call: latency, tokens, estimated cost, `ok` or `error`. `GET /runs/{run_id}/trace` returns that JSON.
- **Online eval** scores each run from 0 to 1: valid schema, relevant cited runbook, action consistent with the scenario, human pause respected, no PII leak, cost under the ceiling. The score is on `GET /runs/{run_id}`.
- **Offline eval** is `tests/test_evals_v03.py`. GitHub Actions runs `pytest -v -m "not live_llm"` and fails if a guardrail or score regresses.

## Local UI

```bash
# terminal 1: API
uvicorn ops_triage.api.app:app --port 8000

# terminal 2: UI, which only needs streamlit and httpx
pip install -r requirements-streamlit.txt
API_BASE_URL=http://127.0.0.1:8000 streamlit run ui/streamlit_app.py
```

## Deploy in 5 minutes

1. Push this repository to GitHub.
2. On [Render](https://render.com), create a Blueprint from `render.yaml`. Set `HF_TOKEN` and `GATEWAY_API_TOKEN` in the dashboard. They are not stored in the repo.
3. Wait until `https://<render-service>/health` returns `"status": "ok"`.
4. On [Streamlit Community Cloud](https://share.streamlit.io), deploy `ui/streamlit_app.py`. The entrypoint directory contains `ui/requirements.txt` with only `streamlit` and `httpx`, so the UI does not install FastAPI or ChromaDB. `requirements-streamlit.txt` holds the same two packages.
5. In the Streamlit app secrets, set `API_BASE_URL = "https://<render-service>"`.

The container listens on `0.0.0.0` and on Render's `PORT` (default `8000`). CORS defaults to `CORS_ORIGINS=*`.

## Limits

- Incidents, logs, metrics and runbooks are synthetic. A remediation receipt is simulated; nothing is restarted, rolled back or deleted.
- Hugging Face usage is capped by `MAX_DAILY_LLM_CALLS` and `MAX_DAILY_BUDGET_USD`. When a cap is reached, new runs fail before the provider is called.
- `render.yaml` sets `LLM_MODEL=deepseek-ai/DeepSeek-V4.1-Flash`, the same default as the local API.
- Render's free filesystem is ephemeral. SQLite checkpoints and the daily quota reset when the service is redeployed, unless a persistent disk is mounted on `/app/data`.
- The public demo has no user authentication. Do not send real incident data or real secrets.

## Roadmap

- [x] v0.1: unified contracts, synthetic scenarios, web and webhook adapters, 4-node LangGraph workflow, SQLite checkpoints, human approval, idempotent gateway
- [x] v0.2: open-weight LLM diagnosis, ChromaDB runbook RAG, FastMCP tool server, async SQLite queue with priorities and conversation lock, split team/user memory, real integration tests
- [x] v0.3: PII masking, step and LLM budgets, OpenTelemetry traces, online scoring, offline evals in CI
- [x] v1.0: Streamlit demo UI, Render blueprint, CORS, LinkedIn demo script
- [ ] Next: record the LinkedIn demo video

## License

MIT
