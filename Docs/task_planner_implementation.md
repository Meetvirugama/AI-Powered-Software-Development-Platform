# Task Planner Implementation Guide

## 1. Backend Modules

| Layer | Module / File | Responsibility |
|---|---|---|
| API Router | `backend/app/api/v1/tasks.py` | Task CRUD, `/prompt-to-plan`, `/plan`, `/approve`, `/reject`, `/execute`, `/pause`, `/resume`, `/cancel`, `/workspace`, `/diff`, `/tools/{tool}`, `/tests`, `/repair`, `/verify`, `/branch`, `/commit`, `/push`, `/authorize-publication`, `/create-pr`, `/recover`, `/run-workflow`, `/workflow-status`, `/events`. |
| Models & Persistence | `backend/app/models/task.py`, `backend/app/repositories/task/` | SQLAlchemy models, immutable approvals, versioned plans, checkpoints, and state transition validation. |
| Planning & Localization | `backend/ai/services/task_planner.py`, `hierarchical_localizer.py`, `plan_critic.py`, `backend/ai/context/task_context.py` | 3-stage Agentless localization (file → symbol → line range), prompt-injection fencing, `PlannerSchema` validation/repair, adversarial `PlanCritic`. |
| Agentic Execution | `backend/ai/services/agent_execution_loop.py`, `edit_synthesizer.py`, `bounded_repair_loop.py` | Topological step execution, `LoopDetector`, search/replace edit synthesis with AST & Ruff lint checks, bounded 3-attempt self-repair. |
| Orchestrator | `backend/app/services/task_execution_orchestrator.py` | Approval gate, workspace provisioning, `ToolRouter` invocation, 5-gate `run_independent_verification`, diff immutability, Draft PR publication, and crash recovery. |
| Durable Workflow | `backend/ai/workflows/autonomous_task_workflow.py`, `backend/app/workers/workflow_worker.py` | Cross-process Redis state sync, mid-workflow cancellation (`request_workflow_cancellation` / `is_workflow_cancelled`), atomic `BLMOVE` queue, leases, heartbeats, retries, and DLQ. |
| Git & GitHub | `backend/app/services/git_branch.py`, `backend/app/integrations/github/client.py` | `agent/task-<id>` branch isolation, protected branch guards, host-side `git push`, idempotent Draft PR creation (`draft=True`). |

## 2. Frontend Modules

| Component / Hook | File | Responsibility |
|---|---|---|
| Studio Workbench | `frontend/src/pages/RepositoryTaskStudio.tsx` | 6-stage pipeline (`Plan -> Sandbox -> Tests -> Diff -> Verify -> Pull Request`), prompt intake modal, issue import, live workflow status, and Draft PR creation. |
| Task Detail & List | `frontend/src/pages/TaskDetail.tsx`, `Tasks.tsx`, `CreateTask.tsx` | Standalone task views, pipeline rail, recovery panel, and tool approval modal. |
| Phase Panels | `frontend/src/components/taskStudio/TaskPhasePanels.tsx` | Per-phase UI for plan review, sandbox controls, test/repair runner, diff viewer with file revert, verification gates, and PR publication. |
| Realtime & State | `frontend/src/hooks/useTasks.ts`, `useRealtimeTasks.ts`, `frontend/src/services/tasks.ts` | React Query hooks, SSE stream subscription with polling fallback, and typed API client. |
