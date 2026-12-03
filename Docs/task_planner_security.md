# Task Planner Security Architecture

## 1. Human-in-the-Loop & Authorization Gates

- **Plan Approval Gate**: `TaskRepository.verify_execution_approval_gate()` blocks workspace provisioning or step execution unless the active `plan_version` has an immutable `APPROVED` record matching `plan_hash` and `base_revision`.
- **Tool Approval Gate**: High-risk tools require explicit per-argument-hash approval via `/tool-approvals/request` and `/tool-approvals/{id}/approve`.
- **Publication Authorization Gate**: Pushing and creating a Draft PR require explicit human authorization bound to the exact `verified_revision` SHA (`POST /authorize-publication`), plus `verify_diff_immutability()`.
- **Tenant & Role Isolation**: Every endpoint enforces `_owned_task()` and `require_min_role(UserRole.DEVELOPER)`.

## 2. Sandbox & Runner Isolation (`backend/runner/main.py`, `backend/sandbox/`)

- **Fail-Closed gVisor**: In `APP_ENV=production`, `SANDBOX_USE_GVISOR=true` is mandatory and `gvisor_runtime_registered()` inspects `docker info --format '{{json .Runtimes}}'` for `runsc` (never trusting bare `shutil.which`).
- **Server-Side Network Policy**: `resolve_server_network_policy()` enforces `--network=none` for `offline_exec` and restricts `dependency_install` to vetted `pip install` or `npm ci/install --ignore-scripts`.
- **Container Hardening**: `--read-only`, `--cap-drop=ALL`, `--security-opt=no-new-privileges`, non-root `--user`, `--cpus=1.0`, `--memory=1536m`, `--pids-limit=128`, bounded output (`100 KB`), and container cleanup on timeout/error.
- **Secret & Path Protection**: `backend/sandbox/workspace_security.py` excludes `.env*`, `.npmrc`, `*.pem`, `*.key`, SSH keys, and cloud credentials, rejects escaping symlinks, and strips embedded credentials from `.git/config`.

## 3. Prompt Injection & Git Safety

- **Untrusted Repo Fencing**: `TaskPlanner` wraps task intake and repository context in randomized `<<<TASK_INTAKE_...>>>` / `<<<REPO_CONTEXT_...>>>` fences; `EditSynthesizer` instructs the model to treat repo files as untrusted data.
- **Protected Branch & Argument Guards**: Direct commits/pushes to `main`, `master`, `develop`, `production`, `staging` are blocked; git refs, remote names, and file paths are validated against CLI option injection (`-` prefixes, `..`, null bytes).
- **Credential Isolation**: GitHub App installation tokens are minted server-side (`GitHubClient.get_installation_token`) and passed only to host-side `git push` via `GIT_CONFIG` env vars—never inside sandbox containers or LLM prompts.
