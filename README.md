# ops-triage-agent

An **Ops/SRE incident triage agent** that runs on a production-grade foundation: durable checkpoints, a human approval gate before any remediation, idempotent actions and a tool gateway that keeps credentials away from the agent.

The design follows the production checklist in LangChain's article [*Everything you need to take an agent to production*](https://www.langchain.com/blog/everything-you-need-to-take-an-agent-to-production): what separates a prototype from a production agent is the infrastructure around the model, not the prompt.

> **Status: v0.1 (steps 1 and 2).** Unified input contracts, three synthetic scenarios, web and webhook adapters, a 4-node LangGraph workflow with SQLite checkpoints, a human-in-the-loop pause, an idempotent tool gateway and tests. Background jobs, multi-user memory, guardrail middleware, evals and the public UI come in later versions (see [Roadmap](#roadmap)).

The demo runs fully offline: with `LLM_MODE=mock` (the default) the diagnosis is deterministic and **no API key is needed**. All incidents, logs and services are synthetic.

## What it does

1. An incident arrives from the **web chat** (`POST /chat`) or from an **Alertmanager-style webhook** (`POST /webhooks/alert`).
2. The matching adapter converts the payload into one unified `AgentRequest`, so the agent core never knows which surface it came from.
3. The LangGraph workflow collects logs through the tool gateway, diagnoses the incident and proposes a remediation (`restart_service`, `rollback_deployment` or `purge_temp_logs`).
4. The graph **pauses** before executing anything (`interrupt()`) and persists its state to SQLite. The run status is `waiting_approval`.
5. A human approves or rejects through `POST /runs/{run_id}/decision`. The graph resumes from its checkpoint, even if the server restarted while it was paused, and executes the remediation **at most once**.

## Architecture

```mermaid
flowchart LR
    WEB["Web chat<br/>POST /chat"] --> A1["Web adapter"]
    HOOK["Alert webhook<br/>POST /webhooks/alert"] --> A2["Webhook adapter"]
    A1 --> REQ["AgentRequest<br/>(run_id, conversation_id,<br/>user_id, source, message, scenario_id)"]
    A2 --> REQ
    REQ --> API["FastAPI"]
    API --> G

    subgraph G["LangGraph workflow"]
        direction LR
        C["collect_logs"] --> D["diagnose"] --> P["propose_remediation"] --> X["execute_action<br/>interrupt(): wait for human"]
    end

    C -- "read_logs" --> GW["Tool gateway<br/>policy + credentials<br/>+ idempotency store"]
    X -- "execute_remediation<br/>key = run_id:execute_action" --> GW
    G <--> CP[("SQLite<br/>checkpoints + idempotency")]
    GW <--> CP
    HUMAN["Reviewer<br/>POST /runs/{run_id}/decision"] --> API
```

### Production checklist coverage (v0.1)

| Production concern | In this version |
| --- | --- |
| Durable execution | LangGraph `SqliteSaver` writes a checkpoint after every node to `data/checkpoints.db` |
| Human-in-the-loop | `interrupt()` inside `execute_action`; resume with `Command(resume=decision)` |
| Idempotency | Gateway stores receipts by `run_id:step`; a replay returns the cached receipt and does not run the action again |
| Credential isolation | Only the gateway holds `GATEWAY_API_TOKEN`; it checks the caller policy before each tool call |
| Surface-agnostic core | Web and webhook adapters both produce `AgentRequest` |
| Tracing | Each node appends a `RunTraceEvent` (step, event, latency) returned with the run |
| Background jobs, memory, guardrails, evals, deployment | Planned (steps 3 to 6) |

## Project layout

```
ops-triage-agent/
├── pyproject.toml
├── .env.example
├── Dockerfile
├── docker-compose.yml
├── COMMIT_MESSAGES.md
├── data/                       # SQLite file lives here (git-ignored)
├── src/ops_triage/
│   ├── contracts.py            # AgentRequest, ApprovalDecision, RunStatus, ActionProposal, RunTraceEvent...
│   ├── scenarios.py            # 3 synthetic incidents
│   ├── config.py               # settings from environment variables
│   ├── service.py              # owns checkpointer + gateway + graph, rebuilds run views
│   ├── api/
│   │   ├── adapters.py         # web chat and alert webhook -> AgentRequest
│   │   └── app.py              # FastAPI endpoints
│   ├── agent/
│   │   ├── graph.py            # 4-node LangGraph workflow with interrupt()
│   │   └── diagnosis.py        # deterministic mock analyzer + hook for a real LLM
│   └── gateway/
│       └── tool_gateway.py     # policy, credentials, idempotency store
└── tests/
    └── test_workflow.py
```

## Quickstart

Requires Python 3.11 or newer and [uv](https://docs.astral.sh/uv/).

```bash
git clone <your-repo-url> ops-triage-agent
cd ops-triage-agent
uv sync --extra dev
cp .env.example .env

uv run uvicorn ops_triage.api.app:app --reload --port 8000 --env-file .env
```

Open http://localhost:8000/docs for the interactive API.

### Use a real model (Hugging Face)

Create a token at https://huggingface.co/settings/tokens with the "Make calls to Inference Providers" permission, then set in `.env`:

```bash
LLM_MODE=huggingface
HF_TOKEN=hf_...
```

Restart the server. The model writes the diagnosis; the proposed remediation still comes from the scenario. `diagnosis.analyzer` shows what produced the diagnosis: `huggingface:<model>`, or `mock-fallback` if the call failed (the reason is in the trace as `llm_error`).

### Run the tests

```bash
uv run --extra dev pytest -v
```

### Run with Docker

```bash
docker compose up --build
```

`./data` is mounted into the container, so paused runs survive `docker compose restart` or a container rebuild.

## API

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/health` | Liveness |
| GET | `/scenarios` | The 3 synthetic scenarios |
| POST | `/chat` | Start a run from the web chat |
| POST | `/webhooks/alert` | Start a run from an Alertmanager-style alert |
| GET | `/runs/{run_id}` | Current state from the checkpoint (pending approval or final result, plus trace) |
| POST | `/runs/{run_id}/decision` | Approve or reject; resumes the paused graph |

### 1. Start a run from the web chat

```bash
curl -s -X POST http://localhost:8000/chat \
  -H "Content-Type: application/json" \
  -d '{"scenario_id": "api-memory-leak", "message": "checkout-api keeps restarting"}'
```

The response contains `run_id`, `"status": "waiting_approval"`, the proposed remediation and the trace. Nothing has been executed yet.

### 2. Start a run from an alert webhook

```bash
curl -s -X POST http://localhost:8000/webhooks/alert \
  -H "Content-Type: application/json" \
  -d '{
    "version": "4",
    "status": "firing",
    "alerts": [{
      "status": "firing",
      "labels": {"alertname": "DatabaseP99LatencyHigh", "service": "orders-db"},
      "annotations": {"summary": "orders-db p99 latency above 2s after deploy"},
      "fingerprint": "abc123"
    }]
  }'
```

The scenario is resolved from `labels.scenario_id`, otherwise from `labels.alertname` or `labels.service`.

### 3. Simulate a server restart during the pause

```bash
# Note the run_id returned above, then restart the server:
#   local:  stop uvicorn (Ctrl+C) and start it again
#   docker: docker compose restart api

curl -s http://localhost:8000/runs/<run_id>
# -> still "waiting_approval", with the same proposal and trace
```

### 4. Approve or reject

```bash
# Approve: the remediation runs once
curl -s -X POST http://localhost:8000/runs/<run_id>/decision \
  -H "Content-Type: application/json" \
  -d '{"approved": true, "reviewer": "sre-oncall", "comment": "go ahead"}'
# -> "status": "completed", "execution": {"receipt_id": "...", "replayed": false, ...}

# Reject: nothing is executed
curl -s -X POST http://localhost:8000/runs/<run_id>/decision \
  -H "Content-Type: application/json" \
  -d '{"approved": false, "reviewer": "sre-oncall", "comment": "wait for the next release window"}'
# -> "status": "rejected"
```

Sending a second decision for the same run returns `409 Conflict`.

## Configuration

| Variable | Default | Description |
| --- | --- | --- |
| `LLM_MODE` | `mock` | `mock` uses the deterministic offline analyzer. `huggingface` calls a real model. Other values fall back to `mock`. |
| `HF_TOKEN` | empty | Hugging Face token, required when `LLM_MODE=huggingface`. |
| `HF_MODEL` | `deepseek-ai/DeepSeek-V4.1-Flash` | Chat model on Inference Providers; must support structured output. |
| `OPENAI_API_KEY` | empty | Optional, unused in v0.1. |
| `CHECKPOINT_DB_PATH` | `data/checkpoints.db` | SQLite file for checkpoints and the idempotency store. |
| `GATEWAY_API_TOKEN` | `demo-token` | Placeholder token held only by the gateway. Never commit a real secret. |

## Deployment (planned for step 6)

- **API**: deploy the Docker image on [Render](https://render.com) as a web service, with a persistent disk mounted on `/app/data` so checkpoints survive redeploys. Set `LLM_MODE=mock` for the public demo.
- **UI**: a small review interface (scenario picker, proposal, Approve/Reject, "simulate restart") hosted on [Streamlit Community Cloud](https://streamlit.io/cloud) or as a static front end on [GitHub Pages](https://pages.github.com) calling the Render API.

## Roadmap

- [x] Step 1: unified contracts, synthetic scenarios, web and webhook adapters, FastAPI endpoints
- [x] Step 2: 4-node LangGraph workflow, SQLite checkpoints, human approval pause, idempotent tool gateway
- [ ] Step 3: background execution queue, per-conversation concurrency, separated long-term memory
- [ ] Step 4: sensitive-data masking and per-run step/budget limits in middleware
- [ ] Step 5: traces with token/cost per step, offline eval suite in CI, online scoring
- [ ] Step 6: public deployment and demo UI, LinkedIn demo video

## License

MIT
# ops-triage-agent
