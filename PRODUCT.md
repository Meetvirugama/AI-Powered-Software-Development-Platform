<!-- impeccable:product-schema 1 -->
# MoonLit

## Platform
web — desktop-primary AI engineering workspace (`1280px–1600px` multi-pane code, diff, and task telemetry studios) with responsive mobile support (`375px+`, touch targets `>= 44px`, safe-area-aware fixed controls).

## Users
1. **Software Engineers & Tech Leads**: Inspect unfamiliar codebases, query symbol callers/callees and architecture with grounded `file:line` citations, triage AST/taint/Semgrep/OSV/Gitleaks bug findings, generate stabilized unit tests, review PRs, and steer scoped autonomous coding tasks.
2. **Engineering & Workspace Administrators**: Install GitHub Apps, manage repository indexing and sync health, configure workspace/MCP tool integrations, and enforce human-in-the-loop execution policies.

## Product Purpose
MoonLit turns raw GitHub repositories into a queryable symbol graph and semantic retrieval engine paired with a governed execution workspace—enabling engineers to understand code, find bugs, generate verified tests, review diffs, and execute multi-step coding tasks inside isolated git worktree sandboxes with human approval at every high-impact boundary.

## Positioning
Unlike opaque AI coding assistants that hallucinate symbol names, stream ungrounded prose, or mutate branches silently, MoonLit enforces **inspectable engineering evidence and explicit control planes**: Tree-sitter AST chunking (`cAST`), hybrid `pgvector` HNSW + FTS + RRF + 1-hop dependency graph retrieval, bounded repair passes (`<= 3`), per-tool execution approvals, and draft-PR-only publication.

## Operating Context
- **Primary environment**: Multi-hour desktop engineering sessions beside IDEs and terminals on macOS, Linux, and Windows; Obsidian `#0A0A0A` Dark mode is supported alongside Crisp White `#FFFFFF` Light mode, highlighted with MoonLit Ember (`#EA580C` / `#FB923C` / `#FFEDD5`).
- **Secondary environment**: Mobile review and approval triage (`375px–768px`) for checking SSE task progress, reviewing implementation plans, approving/denying sandboxed tool calls, and inspecting draft PR outcomes on the go.

## Capabilities and Constraints
- **Verified Implemented Capabilities**:
  - GitHub OAuth sign-in (`GET /api/v1/auth/github/login` + callback) and GitHub App repository onboarding/sync.
  - Syntax-aware repository indexing: Tree-sitter parsing across 7 languages (Python, JavaScript, TypeScript, Go, Java, Rust, C/C++), `cAST` chunking, Jina `768-d` embeddings, PostgreSQL `pgvector` HNSW + full-text search + Reciprocal Rank Fusion (RRF) + 1-hop dependency graph + cross-encoder reranking.
  - Grounded Repository Chat: bounded agentic tool loop (`get_file`, `search_code`, `get_symbol_callers`, `get_symbol_callees`, `list_directory`) and persistent project memory (`repo_memory`) returning clickable `file:line` citations.
  - Static Bug & Security Auditing: AST structural + taint analysis merged with Semgrep, OSV dependency advisories, and Gitleaks secret scanning, with remediation patch previews.
  - Automated Test Generation: `pytest`, `jest`, `vitest`, and `junit` generation verified through 3-run stability execution.
  - AI Code Review: Pull-request diff analysis with inline review comments.
  - Governed Coding Tasks Lifecycle: Task intake -> plan generation & explicit human approval -> isolated git worktree sandbox -> 19 workspace & MCP tools with configurable approval gates -> bounded repair (`<= 3`) -> verification checks -> draft PR publication.
- **Honest Constraints & Partial Subsystems**:
  - Repository chat streaming currently renders chunked progression over synchronous backend Q&A responses (`POST /chat/{repo_id}`); the UI must never disguise fallback chunking as token-by-token live LLM streaming.
  - In-memory MCP registry coexists with persistent tool integration records; admin surfaces must reflect real connection and audit state cleanly.

## Brand Commitments
- **Evidence over assertion**: Every claim, finding, and execution step links to real repository paths, line numbers, AST/symbol metadata, or unified diffs.
- **Zero black-box mutations**: Plan approval, sandboxed tool approval, task cancellation, and draft PR publication remain explicit, keyboard-accessible, and reversible or bounded.
- **Signal over decoration**: No generic SaaS purple/violet gradients, no fake charts, no decorative animations blocking repeated keyboard workflows.

## Evidence on Hand
- Repository source and verified capability matrix ([README.md](file:///Users/yugmalaviya/Desktop/SE_Project/README.md), [FEATURES.md](file:///Users/yugmalaviya/Desktop/SE_Project/documentation/01-overview/FEATURES.md)).
- Full-stack verification baseline on branch `UI/UX`: React 19 + TypeScript + Vite 8 + Tailwind v4 frontend (`oxlint` 0 errors, `tsc -b` 0 errors, 50/50 Vitest suites / 629 tests passing) backed by FastAPI + PostgreSQL (`pgvector`) + Redis.

## Product Principles
1. **Show the code, keep the chrome quiet**: Compress persistent headers and navigation so code explorers, diffs, and logs claim maximum vertical viewport.
2. **Separate surface modes**: Persuade sharply on `/login`, optimize density and keyboard speed across studio workspaces (`Operate`), and constrain reading measure (`65ch`) across plans, explanations, and reviews (`Read`).
3. **Predictable real-time state**: Surface SSE connection health vs polling fallback truthfully, keep layout geometry locked (`CLS = 0`) across loading/streaming transitions, and never swallow API failures behind false success states.
4. **Speed first on repeated actions**: Keyboard shortcuts (`⌘K`, studio switches, file navigation) settle instantly (`<= 80ms`); reserve deliberate springs for entrances, drawers, dialogs, and toast notifications.

## Accessibility & Inclusion
- WCAG 2.1 AA contrast (`>= 4.5:1` prose, `>= 3:1` UI borders/controls) across Obsidian-Slate Dark and Warm Alabaster Light themes.
- Full keyboard operability, single global `⌘K` command menu, visible `2px` Precision Cyan focus rings, and `aria-live="polite"` / `"assertive"` announcements for task and tool approval updates.
- Complete `@media (prefers-reduced-motion: reduce)` degradation and touch-safe mobile controls (`>= 44px` hit areas, `100dvh`/`100svh`, safe-area padding).
