# Task Planner Architecture (`Prompt -> GitHub Draft PR`)

## 1. End-to-End Architecture

```text
Vercel SPA (RepositoryTaskStudio / TaskDetail / CreateTask)
  │ HTTPS (/api/v1/tasks/*) + SSE (/api/v1/events/stream)
  ▼
Azure App Service — FastAPI API (SERVICE_ROLE=api)
  ├── Task Intake & Intent Classification (IntentRouter, TaskPlanner, PlanCritic)
  ├── Human Approval & Tool Approval Gates (TaskApproval, ToolApprovalGate)
  ├── Durable Workflow Dispatch (submit_autonomous_workflow -> Upstash Redis)
  └── Trusted GitHub App Credential Broker (GitHubClient, GitBranchService)
  │
  ▼
Upstash Redis (TLS rediss://)
  ├── Durable Queue: task_workflow:queue -> task_workflow:processing (BLMOVE/BRPOPLPUSH)
  ├── Per-Job Lease (task_workflow:lease:<wf_id>) & Per-Task Lock (task_workflow:lock:<task_id>)
  ├── Exponential Backoff Retry ZSET (task_workflow:retry) & DLQ (task_workflow:dead_letter)
  ├── Cross-Process State & Cancellation (task_workflow:state:<task_id>, task_workflow:cancel:<task_id>)
  └── SSE Event Broker (SSE Redis Streams)
  │
  ▼
Azure VM Worker (`workflow_worker`, Standard B2as v2 — 2 vCPU / 8 GB RAM)
  ├── TaskExecutionOrchestrator + AgentExecutionLoop + EditSynthesizer (Groq)
  ├── BoundedRepairLoop (max 3 attempts) + IndependentVerifier (5 gates)
  ├── RunnerClient -> Loopback Runner (`127.0.0.1:8080`) -> gVisor (`runsc`) Containers
  └── Host-Side Git Commit/Push & GitHub Draft PR Creation (`draft=True`, zero auto-merge)
```

## 2. Persisted Lifecycle State Machine (`backend/app/models/task.py`)

`CREATED` → `PLANNING` → `PENDING_APPROVAL` → `APPROVED` → `WORKSPACE_SETUP` → `EXECUTING` → `TESTING` ⇄ `REPAIRING` → `VERIFYING` → `READY_FOR_PUBLICATION` → `PUBLISHING` → `DRAFT_PR_CREATED`

Exceptional/terminal states: `REJECTED`, `FAILED`, `CANCELLED`, `RECOVERY_REQUIRED`, `BLOCKED`.

## 3. Infrastructure & AI Stack

- **LLM Provider**: Groq (`openai/gpt-oss-120b` via `LLMGateway` and `GroqProvider`).
- **Embeddings**: Jina (`jina-embeddings-v2-base-code`, 768 dimensions) stored in Supabase PostgreSQL + `pgvector`.
- **Database**: Supabase PostgreSQL (`tasks`, `task_plans`, `task_approvals`, `workspaces`, `task_executions`, `tool_invocations`, `test_runs`, `repair_attempts`, `verification_results`, `task_checkpoints`, `task_events`, `task_pull_requests`, `github_issues`).
- **Sandbox**: Docker + gVisor (`runsc`) fail-closed in production, two-phase dependency pipeline (`offline_exec` vs `dependency_install`), 1.0 CPU / 1536m RAM / 128 PIDs.
