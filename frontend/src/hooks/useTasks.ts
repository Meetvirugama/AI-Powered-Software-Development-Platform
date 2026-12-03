/**
 * Centralized React Query Hooks for Tasks, Plan Reviews, Approvals & Timelines.
 *
 * Source of truth:
 * - Docs/week3.md §6 & §7
 * - PROJECT.md (§ React Query Keys & Hooks)
 */

import { useQuery, useMutation, useQueryClient, useIsMutating } from '@tanstack/react-query';
import {
  listTasks,
  getTask,
  createTask,
  getTaskPlan,
  generateTaskPlan,
  approveTaskPlan,
  rejectTaskPlan,
  executeTask,
  cancelTask,
  getTaskWorkspace,
  getTaskDiff,
  revertTaskWorkspaceFile,
  getTaskRepairBudget,
  getTaskEvents,
  getTaskTests,
  getTaskVerification,
  triggerVerification,
  getTaskPullRequest,
  publishDraftPR,
  checkStaleRevision,
  recoverTask,
  importGitHubIssue,
  listRepositoryIssues,
  fetchTaskApprovals,
  approveToolExecution,
  rejectToolExecution,
  respondMCPElicitation,
} from '../services/tasks';
import {
  isExecutionActive,
  TaskStatus,
  type TaskApproval,
  type TaskCreateRequest,
  type TaskDetailResponse,
  type TaskListFilterParams,
  type TaskListResponse,
  type TaskPlan,
  type PlanGenerateRequest,
  type PlanApprovalRequest,
  type PlanRejectionRequest,
  type TaskEventListResponse,
  type TaskTestResultsResponse,
  type VerificationResult,
  type IssueImportRequest,
  type IssueImportResponse,
  type GitHubIssueListResponse,
  type WorkspaceMetadata,
  type TaskDiffRanges,
  type WorkspaceRepairBudgetStatus,
  type TaskPullRequest,
  type PublishTaskRequest,
  type TaskPublicationResponse,
  type RevertWorkspaceFileResponse,
  type StaleRevisionCheckResult,
  type TaskRecoveryRequest,
  type TaskRecoveryResponse,
  type TriggerVerificationRequest,
} from '../types/task';
import type { ApiError } from '../types/api';
import { useSseConnectionStatus } from './useSseConnectionStatus';

// ============================================================================
// Query Key Factory
// ============================================================================

export const taskKeys = {
  all: ['tasks'] as const,
  lists: () => [...taskKeys.all, 'list'] as const,
  list: (filters?: TaskListFilterParams) => [...taskKeys.all, 'list', filters] as const,
  details: () => [...taskKeys.all, 'detail'] as const,
  detail: (taskId: string) => [...taskKeys.all, 'detail', taskId] as const,
  plans: () => [...taskKeys.all, 'plan'] as const,
  plan: (taskId: string, version?: number) =>
    [...taskKeys.all, 'detail', taskId, 'plan', version] as const,
  workspace: (taskId: string) => [...taskKeys.all, 'detail', taskId, 'workspace'] as const,
  diff: (taskId: string, repositoryId?: string) =>
    [...taskKeys.all, 'detail', taskId, 'diff', repositoryId] as const,
  repairBudget: (taskId: string) => [...taskKeys.all, 'detail', taskId, 'repairBudget'] as const,
  events: (taskId: string, params?: { limit?: number; since?: string }) =>
    [...taskKeys.all, 'detail', taskId, 'events', params] as const,
  tests: (taskId: string) => [...taskKeys.all, 'detail', taskId, 'tests'] as const,
  verification: (taskId: string) => [...taskKeys.all, 'detail', taskId, 'verification'] as const,
  pullRequest: (taskId: string) => [...taskKeys.all, 'detail', taskId, 'pullRequest'] as const,
  staleCheck: (taskId: string) => [...taskKeys.all, 'detail', taskId, 'staleCheck'] as const,
  repoIssues: (
    repoId: string,
    params?: { state?: 'open' | 'closed' | 'all'; page?: number; page_size?: number }
  ) => [...taskKeys.all, 'repoIssues', repoId, params] as const,
};

// ============================================================================
// Query Hooks
// ============================================================================

/**
 * Hook to retrieve a filtered and paginated list of tasks.
 */
export function useTasks(
  filters?: TaskListFilterParams,
  options?: {
    enabled?: boolean;
    refetchInterval?: number | false | ((query: { state: { data?: TaskListResponse } }) => number | false);
  }
) {
  const { isConnected } = useSseConnectionStatus();
  return useQuery<TaskListResponse, ApiError>({
    queryKey: taskKeys.list(filters),
    queryFn: () => listTasks(filters),
    refetchInterval: (query) => {
      if (options?.refetchInterval !== undefined) {
        return typeof options.refetchInterval === 'function'
          ? options.refetchInterval(query)
          : options.refetchInterval;
      }
      const items = query.state.data?.items;
      if (items && items.some((t) => isExecutionActive(t.status))) {
        return isConnected ? 15000 : 3000;
      }
      return false;
    },
    enabled: options?.enabled,
  });
}

/**
 * Hook to retrieve a single task by ID.
 */
export function useTask(
  taskId: string | undefined,
  options?: {
    enabled?: boolean;
    refetchInterval?: number | false | ((query: { state: { data?: TaskDetailResponse } }) => number | false);
  }
) {
  const { isConnected } = useSseConnectionStatus();
  return useQuery<TaskDetailResponse, ApiError>({
    queryKey: taskKeys.detail(taskId || ''),
    queryFn: () => getTask(taskId!),
    enabled: Boolean(taskId) && (options?.enabled ?? true),
    refetchInterval: (query) => {
      if (options?.refetchInterval !== undefined) {
        return typeof options.refetchInterval === 'function'
          ? options.refetchInterval(query)
          : options.refetchInterval;
      }
      const status = query.state.data?.status;
      if (status && isExecutionActive(status)) {
        return isConnected ? 15000 : 3000;
      }
      return false;
    },
  });
}

/**
 * Hook to retrieve the active or specified plan for a task.
 */
export function useTaskPlan(
  taskId: string | undefined,
  version?: number,
  options?: { enabled?: boolean }
) {
  return useQuery<TaskPlan, ApiError>({
    queryKey: taskKeys.plan(taskId || '', version),
    queryFn: () => getTaskPlan(taskId!, version),
    enabled: Boolean(taskId) && (options?.enabled ?? true),
  });
}

/**
 * Hook to retrieve chronological lifecycle and audit events for a task.
 */
export function useTaskEvents(
  taskId: string | undefined,
  params?: { limit?: number; since?: string },
  options?: { enabled?: boolean }
) {
  return useQuery<TaskEventListResponse, ApiError>({
    queryKey: taskKeys.events(taskId || '', params),
    queryFn: () => getTaskEvents(taskId!, params),
    enabled: Boolean(taskId) && (options?.enabled ?? true),
  });
}

/**
 * Hook to retrieve test execution telemetry and repair attempt count.
 */
export function useTaskTests(taskId: string | undefined, options?: { enabled?: boolean }) {
  return useQuery<TaskTestResultsResponse, ApiError>({
    queryKey: taskKeys.tests(taskId || ''),
    queryFn: () => getTaskTests(taskId!),
    enabled: Boolean(taskId) && (options?.enabled ?? true),
  });
}

/**
 * Hook to retrieve independent verification result.
 */
export function useTaskVerification(taskId: string | undefined, options?: { enabled?: boolean }) {
  return useQuery<VerificationResult | null, ApiError>({
    queryKey: taskKeys.verification(taskId || ''),
    queryFn: () => getTaskVerification(taskId!),
    enabled: Boolean(taskId) && (options?.enabled ?? true),
  });
}

/**
 * Hook to retrieve GitHub Pull Request metadata associated with a published task.
 */
export function useTaskPullRequest(
  taskId: string | undefined,
  options?: { enabled?: boolean; repositoryId?: string }
) {
  return useQuery<TaskPullRequest | null, ApiError>({
    queryKey: taskKeys.pullRequest(taskId || ''),
    queryFn: () => getTaskPullRequest(taskId!, options?.repositoryId),
    enabled: Boolean(taskId) && (options?.enabled ?? true),
  });
}

/**
 * Hook to detect whether repository base revision has drifted.
 */
export function useCheckStaleRevision(taskId: string | undefined, options?: { enabled?: boolean }) {
  return useQuery<StaleRevisionCheckResult, ApiError>({
    queryKey: taskKeys.staleCheck(taskId || ''),
    queryFn: () => checkStaleRevision(taskId!),
    enabled: Boolean(taskId) && (options?.enabled ?? true),
  });
}

/**
 * Hook to retrieve isolated workspace metadata for a task.
 * Gracefully handles 404/WORKSPACE_NOT_FOUND by returning null without throwing or retrying,
 * allowing UI to display the "Workspace Not Created" state instead of an error alert.
 */
export function useTaskWorkspace(
  taskId: string | undefined,
  options?: { enabled?: boolean; refetchInterval?: number | false; retry?: boolean | number }
) {
  return useQuery<WorkspaceMetadata | null, ApiError>({
    queryKey: taskKeys.workspace(taskId || ''),
    queryFn: async () => {
      try {
        return await getTaskWorkspace(taskId!);
      } catch (err: unknown) {
        const apiErr = err as ApiError;
        if (apiErr?.code === 'WORKSPACE_NOT_FOUND' || apiErr?.status === 404) {
          return null;
        }
        throw err;
      }
    },
    enabled: Boolean(taskId) && (options?.enabled ?? true),
    refetchInterval: options?.refetchInterval,
    ...(options?.retry !== undefined ? { retry: options.retry } : {}),
  });
}

/**
 * Hook to retrieve code changes and git diff telemetry for a task.
 */
export function useTaskDiff(
  taskId: string | undefined,
  repositoryId?: string,
  options?: { enabled?: boolean }
) {
  return useQuery<TaskDiffRanges, ApiError>({
    queryKey: taskKeys.diff(taskId || '', repositoryId),
    queryFn: () => getTaskDiff(taskId!, repositoryId),
    enabled: Boolean(taskId) && (options?.enabled ?? true),
  });
}

/**
 * Hook to retrieve server-authoritative repair budget status.
 */
export function useTaskRepairBudget(
  taskId: string | undefined,
  options?: { enabled?: boolean }
) {
  return useQuery<WorkspaceRepairBudgetStatus, ApiError>({
    queryKey: taskKeys.repairBudget(taskId || ''),
    queryFn: () => getTaskRepairBudget(taskId!),
    enabled: Boolean(taskId) && (options?.enabled ?? true),
  });
}

/**
 * Hook to list candidate GitHub issues available for import from a repository.
 */
export function useRepositoryIssues(
  repositoryId: string | undefined,
  params?: { state?: 'open' | 'closed' | 'all'; page?: number; page_size?: number },
  options?: { enabled?: boolean }
) {
  return useQuery<GitHubIssueListResponse, ApiError>({
    queryKey: taskKeys.repoIssues(repositoryId || '', params),
    queryFn: () => listRepositoryIssues(repositoryId!, params),
    enabled: Boolean(repositoryId) && (options?.enabled ?? true),
  });
}

// ============================================================================
// Mutation Hooks with Cache Invalidation
// ============================================================================

/**
 * Mutation hook to register a new task intake.
 * Invalidates task list queries upon success.
 */
export function useCreateTask() {
  const queryClient = useQueryClient();

  return useMutation<TaskDetailResponse, ApiError, TaskCreateRequest>({
    mutationFn: (payload: TaskCreateRequest) => createTask(payload),
    onSuccess: (newTask) => {
      queryClient.invalidateQueries({ queryKey: taskKeys.lists() });
      queryClient.setQueryData(taskKeys.detail(newTask.task_id), newTask);
    },
  });
}

/**
 * Mutation hook to import a GitHub issue into a task.
 * Invalidates task lists and repository issue candidate queries.
 */
export function useImportIssue(repositoryId: string) {
  const queryClient = useQueryClient();

  return useMutation<IssueImportResponse, ApiError, IssueImportRequest>({
    mutationFn: (payload: IssueImportRequest) => importGitHubIssue(repositoryId, payload),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: taskKeys.lists() });
      queryClient.invalidateQueries({ queryKey: [...taskKeys.all, 'repoIssues', repositoryId] });
    },
  });
}

/**
 * Mutation hook to synthesize or revise a structured plan.
 * Invalidates task detail, plan queries, and timeline events.
 */
export function useGeneratePlan(taskId: string) {
  const queryClient = useQueryClient();

  return useMutation<TaskPlan, ApiError, PlanGenerateRequest | undefined>({
    mutationFn: (payload?: PlanGenerateRequest) => generateTaskPlan(taskId, payload),
    onSuccess: (newPlan) => {
      queryClient.invalidateQueries({ queryKey: taskKeys.detail(taskId) });
      queryClient.invalidateQueries({ queryKey: taskKeys.plan(taskId) });
      queryClient.invalidateQueries({ queryKey: taskKeys.events(taskId) });
      queryClient.invalidateQueries({ queryKey: taskKeys.lists() });
      queryClient.setQueryData(taskKeys.plan(taskId, newPlan.plan_version), newPlan);
    },
  });
}

/**
 * Mutation hook to approve a structured plan.
 * Verifies exact plan_version and invalidates task detail, plan, events, and task list.
 */
export function useApprovePlan(taskId: string) {
  return useTaskStatusMutation(taskId, TaskStatus.APPROVED, (payload: PlanApprovalRequest) =>
    approveTaskPlan(taskId, payload)
  );
}

const taskStatusMutationKey = (taskId: string) => ['task-status', taskId] as const;

export function useIsUpdatingTaskStatus(taskId: string) {
  return useIsMutating({ mutationKey: taskStatusMutationKey(taskId) }) > 0;
}

function useTaskStatusMutation<Payload>(
  taskId: string,
  status: TaskStatus,
  mutationFn: (payload: Payload) => Promise<TaskDetailResponse>,
) {
  const queryClient = useQueryClient();
  const detailKey = taskKeys.detail(taskId);
  const lists = { queryKey: taskKeys.lists() };

  function updateStatus(task: TaskDetailResponse, next: TaskStatus) {
    return { ...task, status: next };
  }

  return useMutation({
    mutationKey: taskStatusMutationKey(taskId),
    mutationFn,
    onMutate: async () => {
      await Promise.all([
        queryClient.cancelQueries({ queryKey: detailKey, exact: true }),
        queryClient.cancelQueries(lists),
      ]);
      const detail = queryClient.getQueryData<TaskDetailResponse>(detailKey);
      const statusByList = queryClient.getQueriesData<TaskListResponse>(lists).map(([key, result]) =>
        [key, result?.items.find((task) => task.task_id === taskId)?.status] as const
      );
      queryClient.setQueryData<TaskDetailResponse>(detailKey, (task) => task && updateStatus(task, status));
      queryClient.setQueriesData<TaskListResponse>(lists, (result) => result && ({
        ...result,
        items: result.items.map((task) => task.task_id === taskId ? updateStatus(task, status) : task),
      }));
      return { detail, statusByList };
    },
    onError: (_error: ApiError, _payload, snapshot) => {
      if (!snapshot) return;
      const previous = snapshot.detail;
      if (previous) {
        queryClient.setQueryData<TaskDetailResponse>(detailKey, (task) =>
          task?.status === status ? updateStatus(task, previous.status) : task
        );
      }
      for (const [key, previousStatus] of snapshot.statusByList) {
        if (!previousStatus) continue;
        queryClient.setQueryData<TaskListResponse>(key, (result) => result && ({
          ...result,
          items: result.items.map((task) => task.task_id === taskId && task.status === status
            ? updateStatus(task, previousStatus) : task),
        }));
      }
    },
    onSuccess: (task) => {
      queryClient.setQueryData(detailKey, task);
    },
    onSettled: () => {
      return Promise.all([
        queryClient.invalidateQueries({ queryKey: detailKey }),
        queryClient.invalidateQueries(lists),
      ]);
    },
  });
}

/**
 * Mutation hook to reject a structured plan.
 * Verifies exact plan_version and invalidates task detail, plan, events, and task list.
 */
export function useRejectPlan(taskId: string) {
  return useTaskStatusMutation(taskId, TaskStatus.REJECTED, (payload: PlanRejectionRequest) =>
    rejectTaskPlan(taskId, payload)
  );
}

/**
 * Mutation hook to dispatch workspace execution.
 * Available only when task.status === TaskStatus.APPROVED.
 * Invalidates task detail, events, workspace, and list queries upon success.
 */
export function useExecuteTask(taskId: string) {
  const queryClient = useQueryClient();

  return useMutation<TaskDetailResponse, ApiError, { dry_run?: boolean } | undefined>({
    mutationFn: (payload?: { dry_run?: boolean }) => executeTask(taskId, payload),
    onSuccess: (updatedTask) => {
      queryClient.invalidateQueries({ queryKey: taskKeys.detail(taskId) });
      queryClient.invalidateQueries({ queryKey: taskKeys.events(taskId) });
      queryClient.invalidateQueries({ queryKey: taskKeys.lists() });
      queryClient.invalidateQueries({ queryKey: taskKeys.workspace(taskId) });
      queryClient.invalidateQueries({ queryKey: taskKeys.diff(taskId) });
      queryClient.invalidateQueries({ queryKey: taskKeys.tests(taskId) });
      queryClient.invalidateQueries({ queryKey: taskKeys.repairBudget(taskId) });
      queryClient.setQueryData(taskKeys.detail(taskId), updatedTask);
    },
  });
}

/**
 * Mutation hook to cancel an active or pending task.
 * Invalidates task detail, events, workspace, and list queries upon success.
 */
export function useCancelTask(taskId: string) {
  return useTaskStatusMutation<void>(taskId, TaskStatus.CANCELLED, () => cancelTask(taskId));
}

/**
 * Mutation hook to trigger independent verification and quality review.
 * Invalidates verification, task detail, events, and list queries.
 */
export function useTriggerVerification(taskId: string) {
  const queryClient = useQueryClient();

  return useMutation<VerificationResult, ApiError, TriggerVerificationRequest | undefined>({
    mutationFn: (payload?: TriggerVerificationRequest) => triggerVerification(taskId, payload),
    onSuccess: (newVerification) => {
      queryClient.invalidateQueries({ queryKey: taskKeys.verification(taskId) });
      queryClient.invalidateQueries({ queryKey: taskKeys.repairBudget(taskId) });
      queryClient.invalidateQueries({ queryKey: taskKeys.pullRequest(taskId) });
      queryClient.invalidateQueries({ queryKey: taskKeys.staleCheck(taskId) });
      queryClient.invalidateQueries({ queryKey: taskKeys.detail(taskId) });
      queryClient.invalidateQueries({ queryKey: taskKeys.events(taskId) });
      queryClient.invalidateQueries({ queryKey: taskKeys.lists() });
      queryClient.setQueryData(taskKeys.verification(taskId), newVerification);
    },
  });
}

/**
 * Mutation hook to atomically revert a single workspace file and invalidate verification caches.
 */
export function useRevertTaskFile(taskId: string) {
  const queryClient = useQueryClient();

  return useMutation<RevertWorkspaceFileResponse, ApiError, string>({
    mutationFn: (filePath: string) => revertTaskWorkspaceFile(taskId, filePath),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: taskKeys.diff(taskId) });
      queryClient.invalidateQueries({ queryKey: taskKeys.detail(taskId) });
      queryClient.invalidateQueries({ queryKey: taskKeys.verification(taskId) });
      queryClient.invalidateQueries({ queryKey: taskKeys.events(taskId) });
      queryClient.invalidateQueries({ queryKey: taskKeys.tests(taskId) });
      queryClient.invalidateQueries({ queryKey: taskKeys.pullRequest(taskId) });
      queryClient.invalidateQueries({ queryKey: taskKeys.staleCheck(taskId) });
      queryClient.invalidateQueries({ queryKey: taskKeys.lists() });
    },
  });
}

/**
 * Mutation hook for human publication authorization and Draft PR creation.
 * Enforces explicit human gate per ADR-010.
 * Invalidates pullRequest, task detail, events, and list queries.
 */
export function usePublishDraftPR(taskId: string) {
  const queryClient = useQueryClient();

  return useMutation<TaskPublicationResponse, ApiError, PublishTaskRequest>({
    mutationFn: (payload: PublishTaskRequest) => publishDraftPR(taskId, payload),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: taskKeys.pullRequest(taskId) });
      queryClient.invalidateQueries({ queryKey: taskKeys.detail(taskId) });
      queryClient.invalidateQueries({ queryKey: taskKeys.events(taskId) });
      queryClient.invalidateQueries({ queryKey: taskKeys.lists() });
      queryClient.invalidateQueries({ queryKey: taskKeys.workspace(taskId) });
    },
  });
}

/**
 * Mutation hook to recover an interrupted, blocked, or failed task.
 * Invalidates task detail, events, workspace, and list queries.
 */
export function useRecoverTask(taskId: string) {
  const queryClient = useQueryClient();

  return useMutation<TaskRecoveryResponse, ApiError, TaskRecoveryRequest | undefined>({
    mutationFn: (payload?: TaskRecoveryRequest) => recoverTask(taskId, payload),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: taskKeys.detail(taskId) });
      queryClient.invalidateQueries({ queryKey: taskKeys.events(taskId) });
      queryClient.invalidateQueries({ queryKey: taskKeys.lists() });
      queryClient.invalidateQueries({ queryKey: taskKeys.workspace(taskId) });
      queryClient.invalidateQueries({ queryKey: taskKeys.verification(taskId) });
    },
  });
}

/**
 * Query hook to fetch all approvals (plans, tools, MCP elicitations) for a task.
 */
export function useTaskApprovals(taskId: string, approvalType?: string, status?: string) {
  return useQuery<TaskApproval[], ApiError>({
    queryKey: ['task-approvals', taskId, approvalType, status],
    queryFn: () => fetchTaskApprovals(taskId, approvalType, status),
    enabled: Boolean(taskId),
    staleTime: 5000,
  });
}

/**
 * Mutation hook to approve a high-risk tool execution.
 */
export function useApproveTool(taskId: string) {
  const queryClient = useQueryClient();

  return useMutation<TaskApproval, ApiError, { approvalId: string; feedback?: string }>({
    mutationFn: ({ approvalId, feedback }) => approveToolExecution(taskId, approvalId, feedback),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['task-approvals', taskId] });
      queryClient.invalidateQueries({ queryKey: taskKeys.events(taskId) });
    },
  });
}

/**
 * Mutation hook to reject a high-risk tool execution.
 */
export function useRejectTool(taskId: string) {
  const queryClient = useQueryClient();

  return useMutation<TaskApproval, ApiError, { approvalId: string; reason?: string }>({
    mutationFn: ({ approvalId, reason }) => rejectToolExecution(taskId, approvalId, reason),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['task-approvals', taskId] });
      queryClient.invalidateQueries({ queryKey: taskKeys.events(taskId) });
    },
  });
}

/**
 * Mutation hook to respond to an MCP form/URL elicitation.
 */
export function useRespondMCPElicitation(taskId: string) {
  const queryClient = useQueryClient();

  return useMutation<
    TaskApproval,
    ApiError,
    { elicitationId: string; sessionId: string; action: string; data?: Record<string, unknown> }
  >({
    mutationFn: ({ elicitationId, sessionId, action, data }) =>
      respondMCPElicitation(taskId, elicitationId, { session_id: sessionId, action, data }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['task-approvals', taskId] });
      queryClient.invalidateQueries({ queryKey: taskKeys.events(taskId) });
    },
  });
}
