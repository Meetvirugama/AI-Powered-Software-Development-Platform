# AI-Powered Software Development Platform

A repository-aware developer intelligence and agentic software engineering platform. It connects to GitHub repositories, indexes their code (AST parsing, symbol graphs, hybrid vector + lexical retrieval), answers grounded questions about the code, runs AI-assisted analysis (explain, bug detection, test generation, code review) and executes human-approved development tasks in an isolated workspace that ends in a **GitHub draft pull request** — never an automatic merge.

> Documentation in this repository describes the implementation as verified against the source code at commit `5d0b3ff` (2026-11-16). Where a capability is partial or planned, it is marked as such. See [Feature status](documentation/01-overview/FEATURES.md) and [Known limitations](documentation/08-reference/KNOWN_LIMITATIONS.md).

---

## What it does

| Area | Capability | Status |
|---|---|---|
| Repository intelligence | GitHub App connect, clone, walk, tree-sitter parsing (Python, JS/TS, Go, Rust, Java, C, C++), symbols, dependency edges, symbol ranking | Implemented |
| Retrieval | pgvector HNSW vector search + PostgreSQL full-text (code-aware tokenizer) fused with RRF, optional 1-hop graph expansion, cross-encoder reranking, two-level cache | Implemented |
| Repository chat | Grounded answers with file/line citations; "normal" RAG mode and bounded read-only "agentic" mode | Implemented (non-streaming; history supplied by the client) |
| Developer intelligence | Explain code, detect bugs (AST rules + static scanners + LLM), generate framework-aware tests, AI code review with optional GitHub publication | Implemented (static scanners depend on tools present on the host) |
| Agentic tasks | Issue/requirement intake → LLM plan → human approval gate → isolated workspace → edits → tests → bounded repair (≤3) → independent verification → authorised push → draft PR | Implemented; background workflow is thread-based (see limitations) |
| Safety | Plan-hash bound approval, tool policy + risk tiers, tool/MCP approval gate, path guard, sandbox backends, taint/provenance tracking, secret redaction | Implemented |
| Operations | Durable webhook queue, Redis sync queue with leases, health/readiness, OpenTelemetry + optional Langfuse | Implemented (telemetry disabled by default) |

## Architecture at a glance

```mermaid
flowchart LR
  UI["React 19 SPA<br/>(Vite, TanStack Query, Zustand)"] -->|REST + SSE, httpOnly cookie| API["FastAPI /api/v1"]
  API --> PG[("PostgreSQL + pgvector")]
  API --> RD[("Redis")]
  API --> LLM["LLM Gateway<br/>Groq (openai/gpt-oss-120b)"]
  API --> EMB["Embeddings<br/>Jina AI (jina-embeddings-v2-base-code)"]
  API --> GH["GitHub App / OAuth"]
  API --> SBX["Sandbox backend<br/>local (dev) | container | runner service"]
  SW["sync_worker"] --> PG & RD & GH & EMB
  WW["webhook_worker"] --> PG
  GH -->|webhooks| API
```

Full details: [System architecture](documentation/02-architecture/SYSTEM_ARCHITECTURE.md).

## Technology stack

- **Backend:** Python 3.11, FastAPI, Pydantic v2, SQLAlchemy 2, Alembic, Redis, tree-sitter (`tree-sitter-language-pack`), PyJWT, OpenTelemetry.
- **AI:** Groq (`openai/gpt-oss-120b`) for all LLM inference, tool calling, structured outputs, and streaming; Jina AI (`jina-embeddings-v2-base-code`, 768-dim, profile `jina-code-v1`) for code and query embeddings; cross-encoder reranker (PyTorch or ONNX).
- **Frontend:** React 19, TypeScript, Vite, Tailwind CSS 4, TanStack Query 5, Zustand 5, Axios.
- **Data:** PostgreSQL with `pgvector` (local compose uses `pgvector/pgvector:pg15`; CI uses `pg16`), Redis 7.
- **Deployment:** Azure Web App (CI zip-deploy of the API), Vercel for the SPA, multi-stage Docker image and role-based worker processes (`SERVICE_ROLE`).

## Quick start (local)

```bash
cp .env.example .env          # fill in GitHub App, JWT_SECRET, GROQ_API_KEY, JINA_API_KEY, DB/Redis URLs
docker compose up -d postgres redis   # optional: local Postgres (host port 5433) + Redis
make migrate                  # alembic upgrade head
make run                      # backend :8000 + frontend :5173
```

See [Development setup](documentation/06-development/DEVELOPMENT_SETUP.md) for local configuration and troubleshooting, [Operational runbooks](documentation/07-deployment/RUNBOOKS.md) for Jina index reset/reindexing procedures (`backend/scripts/reset_and_reindex_jina.py`, `backend/scripts/reset_gemini_embeddings.sql`), and [AZURE_MANUAL_ACTIONS.md](AZURE_MANUAL_ACTIONS.md) for Azure production rollout steps.

- API docs: `http://localhost:8000/docs`
- Readiness: `http://localhost:8000/api/v1/health/ready`

See [Development setup](documentation/06-development/DEVELOPMENT_SETUP.md).

## Testing

```bash
make test-backend      # pytest backend/tests (coverage disabled in this target)
make test-frontend     # vitest run
```

CI runs ruff, bandit, pytest with coverage, oxlint, `tsc -b`, Vitest, a production build, PostgreSQL + pgvector migration checks, Gitleaks and pip-audit. See [Testing guide](documentation/05-testing/TESTING_GUIDE.md).

### Mobile performance audit

From `frontend`, build with `npm run build` and run `npm run preview -- --host 127.0.0.1 --strictPort`.
In a second terminal in `frontend`, run `npm run --silent perf:mobile` (uses `npx` + Chrome).
The command audits `/login` using mobile emulation and 400 ms RTT / 400 Kbps simulated
throttling and prints a Lighthouse JSON report.

In production, set `VITE_RUM_ENDPOINT` at build time to a same-origin path backed
by a collector that accepts JSON beacons. Payloads contain the metric name, value,
delta and rating. Development logs those fields to the browser console.

## Documentation

Start at [documentation/README.md](documentation/README.md).

## Team

Meet (repository intelligence, retrieval, task lifecycle) · Dev (AI engines, schemas, verification) · Dharmraj (frontend) · Yug (API and orchestration) · Om (database and persistence) · Parth (GitHub integration) · Prit (AST, workspace isolation) · Devu (static analysis, chunking, tool policy) · Sukun (security) · Keval (QA).
