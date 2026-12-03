/**
 * API-level TypeScript types.
 *
 * Fields are derived directly from backend Pydantic schemas:
 *   - backend/app/schemas/auth.py       (AuthenticatedUser)
 *   - backend/app/schemas/health.py     (HealthResponse)
 *   - backend/app/schemas/repository.py (RepositoryResponse, PaginatedResponse)
 *
 * Day 4 additions:
 *   - AvailableRepository                   (GitHub App–accessible repository)
 *   - PaginatedAvailableRepositoryResponse
 *   - ConnectRepositoryResponse             (Connect mutation result)
 *   - SyncProgressStep                      (UI-facing sync stage adapter)
 */

// ---------------------------------------------------------------------------
// Standard error envelope
// ---------------------------------------------------------------------------

/**
 * Normalised error returned by every failed API call.
 * Matches the backend's standard error handler contract:
 *   { "error": { "code": "...", "message": "...", "retryable": false } }
 */
export interface ApiError {
  /** Machine-readable error code, e.g. "UNAUTHORIZED", "NOT_FOUND", "UNSUPPORTED_TARGET", "REQUEST_TIMEOUT", "REQUEST_CANCELLED". */
  code: string;
  /** Human-readable error message. */
  message: string;
  /** Whether retrying the same request might succeed. */
  retryable: boolean;
  /** HTTP status code (e.g. 400, 401, 404, 408, 422, 429, 500, 503). */
  status?: number;
  /** Request ID if returned by backend or headers (e.g. X-Request-ID). */
  requestId?: string;
  /** Structured validation or error details from backend. */
  details?: Record<string, unknown> | unknown[];
}

// ---------------------------------------------------------------------------
// Health (finalized — schema/health.py)
// ---------------------------------------------------------------------------

export interface HealthResponse {
  status: string;
  version: string;
}

// ---------------------------------------------------------------------------
// Auth — matches backend/app/schemas/auth.py :: AuthenticatedUser
// ---------------------------------------------------------------------------

/**
 * Authenticated user returned by GET /api/v1/auth/me.
 * Mirrors backend AuthenticatedUser exactly.
 */
export interface User {
  id: string;
  login: string;
  name: string | null;
  email: string | null;
  avatar_url: string | null;
  role?: string;
}

// ---------------------------------------------------------------------------
// Repositories — matches backend/app/schemas/repository.py :: RepositoryResponse
// ---------------------------------------------------------------------------

/**
 * Sync status values from the backend SyncStatus enum.
 * Maps directly to repository.sync_status.value in the backend response.
 */
export type SyncStatus = 'NOT_SYNCED' | 'SYNCING' | 'SYNCED' | 'FAILED';

/**
 * Canonical repository index readiness from backend compute_index_readiness().
 * Distinct from sync_status so a SYNCED repo with 0 chunks is surfaced as EMPTY.
 */
export type IndexStatus = 'READY' | 'EMPTY' | 'PARTIAL' | 'NOT_INDEXED' | 'FAILED';

/**
 * A connected GitHub repository.
 * Mirrors backend RepositoryResponse exactly.
 */
export interface Repository {
  id: string;
  github_repo_id: string;
  owner: string;
  name: string;
  full_name: string;
  default_branch: string;
  language: string | null;
  sync_status: SyncStatus;
  /** Canonical index readiness derived from sync_status, file_count, and chunk_count. */
  index_status?: IndexStatus;
  /** Human-readable explanation of the current index readiness state. */
  index_readiness_reason?: string | null;
  /** ISO-8601 datetime string or null. */
  last_synced_at: string | null;

  description?: string | null;
  framework?: string | null;
  file_count?: number;
  symbol_count?: number;
  chunk_count?: number;
  /** Failure reason of the most recent sync job, present only when that job FAILED. */
  last_sync_error?: string | null;
  last_indexed_commit_sha?: string | null;
}

// ---------------------------------------------------------------------------
// Sync jobs, metrics and live GitHub data — backend/app/schemas/repository.py
// ---------------------------------------------------------------------------

export type SyncJobStage =
  | 'QUEUED'
  | 'CLONING'
  | 'SCANNING'
  | 'INDEXING'
  | 'FINALIZING'
  | 'COMPLETED'
  | 'FAILED';

export interface SyncJob {
  job_id: string;
  repository_id: string;
  status: 'QUEUED' | 'RUNNING' | 'COMPLETED' | 'FAILED';
  stage: SyncJobStage | string | null;
  error_message: string | null;
  commit_sha: string | null;
  stats: Record<string, unknown> | null;
  created_at: string | null;
  started_at: string | null;
  finished_at: string | null;
  duration_seconds: number | null;
}

export interface RepositoryLanguageMetric {
  language: string;
  files: number;
  lines: number;
  bytes: number;
}

export interface RepositoryMetrics {
  repository_id: string;
  file_count: number;
  total_lines: number;
  total_bytes: number;
  symbol_count: number;
  chunk_count: number;
  edge_count: number;
  languages: RepositoryLanguageMetric[];
  symbols_by_kind: Record<string, number>;
  top_symbols: CodeSymbol[];
  last_synced_at: string | null;
  last_indexed_commit_sha: string | null;
}

export interface RepositoryBranch {
  name: string;
  sha: string;
  protected: boolean;
  is_default: boolean;
}

export interface SwitchBranchResponse {
  repository: Repository;
  branch: string;
  switched: boolean;
  job_id: string | null;
}

export interface RepositoryCommit {
  sha: string;
  message: string;
  author_name: string | null;
  author_login: string | null;
  authored_at: string | null;
  html_url: string | null;
}

export interface RepositoryPullRequest {
  number: number | null;
  title: string;
  state: string;
  draft: boolean;
  merged: boolean;
  author_login: string | null;
  head_branch: string | null;
  base_branch: string | null;
  created_at: string | null;
  updated_at: string | null;
  html_url: string | null;
}

// ---------------------------------------------------------------------------
// Files — matches backend/app/schemas/repository.py :: RepositoryFileResponse
// ---------------------------------------------------------------------------

/**
 * An indexed file within a repository.
 * Mirrors backend RepositoryFileResponse exactly.
 */
export interface RepositoryFile {
  id: string;
  path: string;
  language: string | null;
  size_bytes: number;
  line_count: number;
  content_hash: string;
  /** ISO-8601 datetime string or null. */
  last_indexed_at: string | null;
}

/**
 * Paginated wrapper for repository files.
 * Matches backend PaginatedResponse[RepositoryFileResponse].
 */
export interface PaginatedRepositoryFileResponse {
  items: RepositoryFile[];
  total: number;
  page: number;
  page_size: number;
}

export interface CodeSymbol {
  id: string;
  file_id: string;
  name: string;
  kind: string;
  start_line: number;
  end_line: number;
  signature: string | null;
  parent_id: string | null;
  importance_score?: number | null;
}

export interface RepositoryFileContent {
  id: string;
  path: string;
  language: string | null;
  size_bytes: number;
  line_count: number;
  content: string;
  symbols: CodeSymbol[];
}

// ---------------------------------------------------------------------------
// Dependencies — Live endpoint GET /api/v1/repositories/:id/dependencies
// ---------------------------------------------------------------------------

/**
 * A top-level dependency for a repository parsed from manifests by the backend.
 */
export interface RepositoryDependency {
  name: string;
  version: string;
  ecosystem: string; // e.g. "npm", "pip", "cargo", "gomod"
}

/**
 * Paginated wrapper for repository lists.
 *
 * The current backend returns list[RepositoryResponse] without pagination
 * metadata. This wrapper isolates the pagination contract so that when the
 * backend adds pagination, only src/services/repositories.ts needs updating.
 */
export interface PaginatedRepositoryResponse {
  items: Repository[];
  total: number;
  page: number;
  page_size: number;
}

// ---------------------------------------------------------------------------
// Repository Discovery — Day 4
//
// These types represent GitHub repositories accessible to the installed
// GitHub App but NOT necessarily connected to the platform yet.
//
// Conceptually SEPARATE from `Repository` (connected repository):
//   - `Repository`          → stored in DB, has sync_status, id is our UUID
//   - `AvailableRepository` → sourced from GitHub API, id is GitHub's integer
//
// Assumed backend endpoint (not yet implemented — backed by MSW):
//   GET /api/v1/github/repositories?page=1&page_size=20&search=<term>
//
// IMPORTANT: The exact backend response contract may still change.
// The service layer (services/repositoryDiscovery.ts) is the ONLY place
// that knows the exact HTTP endpoint and field names. Hook and UI must
// always consume AvailableRepository, never raw API response shapes.
// ---------------------------------------------------------------------------

/**
 * A GitHub repository accessible via the installed GitHub App.
 *
 * Contains only fields needed by the Day 4 Repository Selector:
 * - Enough to identify and display the repository
 * - Whether it is already connected to the platform
 *
 * Derived from GitHubRepository in
 * backend/app/integrations/github/base.py with `is_connected` added
 * by the backend endpoint.
 */
export interface AvailableRepository {
  /** GitHub's numeric repository ID (string for JSON safety). */
  github_repo_id: string;
  /** Repository owner login (user or org). */
  owner: string;
  /** Short repository name, e.g. "platform-backend". */
  name: string;
  /** Full name in owner/repo format, e.g. "dev-user/platform-backend". */
  full_name: string;
  /** Default branch name (e.g. "main"). */
  default_branch: string;
  /** Detected primary language, or null if unknown. */
  language: string | null;
  /** Whether the GitHub repository is private. */
  is_private?: boolean;
  /**
   * True when this GitHub repository is already connected to the platform
   * (i.e. it exists in our `repositories` table).
   * Used by the selector to show "Connected" vs. "Connect" states.
   */
  is_connected: boolean;
}

/**
 * Paginated response for repository discovery.
 *
 * The backend is assumed to return server-side pagination metadata.
 * If the backend contract changes, only services/repositoryDiscovery.ts
 * needs to update the adapter — the hook and UI always consume this shape.
 */
export interface PaginatedAvailableRepositoryResponse {
  items: AvailableRepository[];
  total: number;
  page: number;
  page_size: number;
  total_pages: number;
}

// ---------------------------------------------------------------------------
// Connect Repository — Day 4 (Prompt 2)
//
// Assumed backend endpoint (not yet implemented — backed by MSW):
//   POST /api/v1/github/repositories/:githubRepoId/connect
//
// Expected request body: none required (github_repo_id is in the URL path)
//
// Expected response contract (to be confirmed with Yug/Parth):
//   {
//     "repository_id": "<our internal UUID>",
//     "job_id":        "<sync job UUID>"
//   }
//
// The backend must:
//   1. Create a repository record in our DB using GitHubService metadata
//   2. Immediately queue a sync job (equivalent to POST /repositories/:id/sync)
//   3. Return our internal repository_id + the sync job_id
//
// NOTE: The existing POST /api/v1/repositories/:id/sync endpoint takes our
// internal UUID, not a GitHub repo ID. A dedicated Connect endpoint that
// combines insert + sync is cleaner than calling two endpoints from the UI.
//
// IMPORTANT: Only services/repositoryDiscovery.ts knows the exact endpoint.
// ---------------------------------------------------------------------------

/**
 * Response from a successful Connect mutation.
 *
 * repository_id  — our internal UUID, used to query sync status via
 *                  GET /api/v1/repositories/:id
 * job_id         — the queued sync job ID (for future job-status polling if needed)
 *
 * NOTE: job_id mirrors the SyncJobResponse schema from
 * backend/app/schemas/repository.py :: SyncJobResponse { job_id, status }
 */
export interface ConnectRepositoryResponse {
  /** Our internal UUID for the newly created repository record. */
  repository_id: string;
  /** The background sync job ID, returned after the job is queued. */
  job_id: string;
}

// ---------------------------------------------------------------------------
// Remote Source Browsing Issues (F16 - Issue #196)
// ---------------------------------------------------------------------------

export interface RemoteIssueInfo {
  number: number;
  title: string;
  state: string;
  body?: string | null;
  author?: string | null;
  labels: string[];
  html_url?: string | null;
  created_at?: string | null;
  updated_at?: string | null;
  closed_at?: string | null;
  comments_count: number;
  is_pull_request: boolean;
}

// ---------------------------------------------------------------------------
// Sync Progress — Day 4 (Prompt 2)
//
// week1.md requires the UI to show: Cloning → Scanning → Indexing → Ready
//
// The current backend SyncStatus enum has only four values:
//   NOT_SYNCED | SYNCING | SYNCED | FAILED
//
// The intermediate Cloning/Scanning/Indexing stages are NOT yet confirmed
// in the backend contract. The backend may expose them in the future as:
//   - a separate `sync_stage` field on the repository record
//   - additional SyncStatus enum values
//   - a job-status endpoint
//
// This adapter is the ONLY place in the frontend that maps backend state
// to UI stages. When the backend contract is confirmed, only this adapter
// needs updating — no hook or UI changes are required.
// ---------------------------------------------------------------------------

/**
 * The four sync stages shown to the user in the Day 4 UI.
 * Maps to the Cloning → Scanning → Indexing → Ready sequence from week1.md.
 */
export type SyncStage =
  | 'SYNCING'
  | 'CLONING'
  | 'SCANNING'
  | 'INDEXING'
  | 'READY'
  | 'EMPTY'
  | 'PARTIAL'
  | 'FAILED'
  | 'NOT_STARTED';

/**
 * UI-facing representation of a repository's current sync progress.
 *
 * Produced by `syncProgressFromStatus()` in hooks/useRepositories.ts.
 * The UI reads this — never SyncStatus directly — for progress display.
 */
export interface SyncProgress {
  /**
   * The current stage.
   *
   * ASSUMPTION (unconfirmed): Until the backend exposes intermediate
   * stage information, the entire SYNCING state maps to CLONING.
   * This will be updated when Yug/Parth confirm the backend contract.
   */
  stage: SyncStage;
  /** Human-readable label for display in the step indicator. */
  label: string;
  /** True while a sync job is actively running (stage is not terminal). */
  isActive: boolean;
  /** True when sync completed successfully. */
  isComplete: boolean;
  /** True when sync failed. */
  isFailed: boolean;
}

// ---------------------------------------------------------------------------
// Chat — Day 7 (aligned with real backend contract)
//
// Backend endpoint (confirmed):
//   POST /api/v1/repositories/{repository_id}/chat
//
// Request — RepositoryChatRequest (backend/app/schemas/repository.py):
//   { question: string, history: ChatHistoryMessage[] }
//
// Response — RepositoryAnswer (backend/ai/schemas/output.py):
//   { answer: string, sources: SourceReference[], confidence: "high"|"medium"|"low" }
//
// Source — SourceReference (backend/ai/schemas/output.py):
//   { file: string, start_line: number, end_line: number, symbol?: string | null }
//
// IMPORTANT: Only src/services/chat.ts knows the exact endpoint and wire format.
// Hooks and UI always consume ChatMessage — never raw HTTP shapes.
// ---------------------------------------------------------------------------

/**
 * Role of a chat participant.
 * Matches the backend Literal["user", "assistant"] constraint.
 */
export type ChatRole = 'user' | 'assistant';

/**
 * A single turn in the conversation history sent to the backend.
 *
 * Mirrors backend ChatHistoryMessage (backend/app/schemas/repository.py).
 * Must NOT include timestamps, ids, sources, or any other UI-only fields.
 */
export interface ChatHistoryMessage {
  role: ChatRole;
  content: string;
}

/**
 * Execution mode for the repository chat endpoint.
 * - 'normal': Standard 1-turn retrieval-augmented generation.
 * - 'agentic': Multi-round bounded autonomous agent investigation using read-only repository tools.
 */
export type ChatMode = 'normal' | 'agentic';

/**
 * Summarised repository tool activity returned by an agentic chat run.
 */
export interface AgentToolActivity {
  tool?: string;
  name?: string;
  input?: Record<string, unknown>;
  error?: string;
  is_error?: boolean;
  duration_ms?: number;
  [key: string]: unknown;
}

/**
 * Metadata attached to an agentic chat response.
 */
export interface AgentMetadata {
  mode: 'agentic';
  provider?: string;
  model?: string;
  rounds?: number;
  model_calls?: number;
  tool_calls?: number;
  tools_called?: number;
  stop_reason?: string;
  total_input_tokens?: number;
  total_output_tokens?: number;
  execution_time_ms?: number;
  duration_ms?: number;
  evidence_count?: number;
  tool_summary?: AgentToolActivity[];
  budget?: Record<string, unknown>;
  [key: string]: unknown;
}

/**
 * Request payload for the repository chat endpoint.
 *
 * Mirrors backend RepositoryChatRequest (backend/app/schemas/repository.py).
 *   - question: 1–4000 chars, no whitespace-only
 *   - history:  max 50 messages, each content 1–20000 chars
 *   - mode:     "normal" | "agentic" (default: "normal")
 */
export interface RepositoryChatRequest {
  question: string;
  history: ChatHistoryMessage[];
  mode?: ChatMode;
  /**
   * Server-side conversation to continue. When set, the backend loads history itself
   * (the `history` field is ignored) and saves this exchange.
   */
  conversation_id?: string;
}

// ---------------------------------------------------------------------------
// Server-side chat history — backend/app/api/v1/chat.py
// ---------------------------------------------------------------------------

export interface ChatConversationSummary {
  id: string;
  repository_id: string;
  title: string;
  message_count: number;
  created_at: string | null;
  updated_at: string | null;
}

export interface StoredChatMessage {
  id: string;
  role: ChatRole;
  content: string;
  sources: ChatSource[];
  confidence: ChatConfidence | null;
  status: string | null;
  mode: ChatMode | null;
  agent_metadata: AgentMetadata | null;
  created_at: string | null;
}

export interface ChatConversationDetail extends ChatConversationSummary {
  messages: StoredChatMessage[];
}

/** Progress stages reported by POST /chat/stream before the final answer. */
export type ChatStreamStage = 'retrieving' | 'generating' | 'grounding' | 'investigating';

/**
 * A source citation returned by the backend RAG pipeline.
 *
 * Mirrors backend SourceReference (backend/ai/schemas/output.py).
 *   - file:       repository-relative path, e.g. "src/auth/service.ts"
 *   - start_line: first line (1-indexed)
 *   - end_line:   last line (inclusive)
 *   - symbol:     optional symbol name (class/function)
 *
 * NOTE: "snippet" was a Day 6 frontend assumption — it does not exist in the
 * backend schema. Removed in Day 7 to match the real contract.
 */
export interface ChatSource {
  /** Repository-relative file path. */
  file: string;
  /** First line of the cited range (1-indexed). */
  start_line: number;
  /** Last line of the cited range (inclusive). */
  end_line: number;
  /** Optional symbol name at this location, if known. */
  symbol?: string | null;
}

/**
 * Confidence level of the repository answer.
 * Mirrors backend Literal["high", "medium", "low"].
 */
export type ChatConfidence = 'high' | 'medium' | 'low';

/**
 * Response from the repository chat endpoint.
 *
 * Mirrors backend RepositoryAnswer (backend/ai/schemas/output.py).
 */
export interface RepositoryChatResponse {
  /** Natural-language answer referencing only repository context. */
  answer: string;
  /** File + line citations supporting the answer. Empty if no sources found. */
  sources: ChatSource[];
  /** Grounding confidence: "high" | "medium" | "low". */
  confidence: ChatConfidence;
  /** Outcome status from the RAG pipeline. */
  status?:
    | 'completed'
    | 'no_match'
    | 'index_not_ready'
    | 'retrieval_degraded'
    | 'provider_unavailable'
    | 'invalid_output';
  /** Agentic execution metadata if request was executed in agentic mode. */
  agent_metadata?: AgentMetadata | null;
}

/**
 * A single message in the UI conversation.
 *
 * This is a UI-only type — it is NEVER sent to the backend as-is.
 * The hook converts ChatMessage[] → ChatHistoryMessage[] when building requests.
 *
 * UI-only fields: id, timestamp, isStreaming, confidence, mode, agentMetadata.
 */
export interface ChatMessage {
  /** Client-generated unique identifier (React key). */
  id: string;
  role: ChatRole;
  content: string;
  /** ISO-8601 timestamp set on the client at creation. */
  timestamp: string;
  /**
   * Source citations attached to assistant messages after the response completes.
   * Empty while streaming/pending.
   */
  sources?: ChatSource[];
  /**
   * Confidence level of the assistant answer.
   * Only populated for assistant messages when the response has completed.
   */
  confidence?: ChatConfidence;
  /**
   * True while the assistant is in a streaming/pending state.
   * Set to false once the complete response is received. While true, `content`
   * holds the answer text streamed so far (POST /chat/stream).
   */
  isStreaming?: boolean;
  /**
   * Execution mode used for this message exchange.
   */
  mode?: ChatMode;
  /**
   * Compact metadata summary if produced by agentic mode.
   */
  agentMetadata?: AgentMetadata | null;
  /** While streaming: what the backend is doing right now. */
  streamStage?: ChatStreamStage | null;
}
