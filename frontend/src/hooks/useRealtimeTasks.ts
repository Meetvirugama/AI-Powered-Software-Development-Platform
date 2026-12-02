import { useCallback, useEffect, useMemo, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { realtimeClient, type SseConnectionStatus } from '../realtime/index';
import {
  MCP_ELICITATION_REQUESTED,
  MCP_ELICITATION_RESOLVED,
  TASK_STATUS_UPDATED,
  TASK_STEP_UPDATED,
  TOOL_APPROVAL_REQUESTED,
  TOOL_APPROVAL_RESOLVED,
  type McpNotificationPayload,
  type TaskStatusUpdatedPayload,
  type TaskStepUpdatedPayload,
  type ToolApprovalPayload,
} from '../realtime/events';
import { taskKeys, useTaskApprovals } from './useTasks';

export interface LiveToolApprovalItem {
  approval_id: string;
  task_id: string;
  tool_name: string;
  approval_type?: 'tool' | 'mcp_elicitation' | string;
  risk_tier?: string | null;
  arguments_preview?: Record<string, unknown>;
  reason?: string | null;
  timestamp?: string;
  session_id?: string | null;
  elicitation_type?: 'form' | 'url' | string | null;
  elicitation_payload?: Record<string, unknown> | null;
}

function parseMcpElicitationPayload(payload: McpNotificationPayload | Record<string, unknown>): LiveToolApprovalItem | null {
  const root = payload as Record<string, unknown>;
  const params = (root?.params && typeof root.params === 'object' ? root.params : root) as Record<string, unknown>;
  const approvalId = String(params?.elicitation_id || params?.approval_id || params?.id || '');
  const tId = String(params?.task_id || '');
  if (!approvalId || !tId) return null;
  return {
    approval_id: approvalId,
    task_id: tId,
    tool_name: String(params?.tool_name || params?.server_name || 'mcp_elicitation'),
    approval_type: 'mcp_elicitation',
    risk_tier: 'medium',
    reason: typeof params?.message === 'string' ? params.message : undefined,
    session_id: typeof params?.session_id === 'string' ? params.session_id : undefined,
    elicitation_type: typeof params?.elicitation_type === 'string' ? params.elicitation_type : 'form',
    elicitation_payload:
      params?.elicitation_payload && typeof params.elicitation_payload === 'object'
        ? (params.elicitation_payload as Record<string, unknown>)
        : params,
  };
}

/**
 * Subscribe to real-time SSE task lifecycle, workflow step, and tool-approval events.
 * Invalidates targeted TanStack Query caches and signals when polling can back off.
 */
export function useRealtimeTasks(taskId?: string) {
  const queryClient = useQueryClient();
  const [connectionStatus, setConnectionStatus] = useState<SseConnectionStatus>(
    realtimeClient.connectionStatus
  );
  const [liveApprovals, setLiveApprovals] = useState<LiveToolApprovalItem[]>([]);
  const [dismissedIds, setDismissedIds] = useState<Set<string>>(() => new Set());
  const { data: fetchedPendingApprovals } = useTaskApprovals(taskId || '', undefined, 'pending');

  const invalidateTaskQueries = useCallback(
    (targetTaskId: string) => {
      if (!targetTaskId) return;
      queryClient.invalidateQueries({ queryKey: taskKeys.detail(targetTaskId) });
      queryClient.invalidateQueries({ queryKey: taskKeys.events(targetTaskId) });
      queryClient.invalidateQueries({ queryKey: [...taskKeys.detail(targetTaskId), 'workflow'] });
      queryClient.invalidateQueries({ queryKey: taskKeys.workspace(targetTaskId) });
      queryClient.invalidateQueries({ queryKey: taskKeys.verification(targetTaskId) });
      queryClient.invalidateQueries({ queryKey: taskKeys.lists() });
    },
    [queryClient]
  );

  useEffect(() => {
    const unsubStatus = realtimeClient.onStatusChange((status) => {
      setConnectionStatus(status);
    });

    const unsubEvents = realtimeClient.subscribe({
      [TASK_STATUS_UPDATED]: (payload: TaskStatusUpdatedPayload) => {
        if (!payload?.task_id) return;
        if (taskId && payload.task_id !== taskId) return;
        invalidateTaskQueries(payload.task_id);
      },
      [TASK_STEP_UPDATED]: (payload: TaskStepUpdatedPayload) => {
        if (!payload?.task_id) return;
        if (taskId && payload.task_id !== taskId) return;
        invalidateTaskQueries(payload.task_id);
      },
      [TOOL_APPROVAL_REQUESTED]: (payload: ToolApprovalPayload) => {
        if (!payload?.task_id || !payload?.approval_id) return;
        if (taskId && payload.task_id !== taskId) return;
        setLiveApprovals((prev) => {
          if (prev.some((a) => a.approval_id === payload.approval_id)) return prev;
          return [
            ...prev,
            {
              approval_id: payload.approval_id,
              task_id: payload.task_id,
              tool_name: payload.tool_name,
              approval_type: 'tool',
              risk_tier: payload.risk_tier,
              arguments_preview: payload.arguments_preview,
              reason: payload.reason,
              timestamp: payload.timestamp,
            },
          ];
        });
        queryClient.invalidateQueries({ queryKey: ['task-approvals', payload.task_id] });
        queryClient.invalidateQueries({ queryKey: taskKeys.events(payload.task_id) });
      },
      [TOOL_APPROVAL_RESOLVED]: (payload: ToolApprovalPayload) => {
        if (!payload?.task_id || !payload?.approval_id) return;
        if (taskId && payload.task_id !== taskId) return;
        setLiveApprovals((prev) => prev.filter((a) => a.approval_id !== payload.approval_id));
        setDismissedIds((prev) => new Set(prev).add(payload.approval_id));
        queryClient.invalidateQueries({ queryKey: ['task-approvals', payload.task_id] });
        queryClient.invalidateQueries({ queryKey: taskKeys.events(payload.task_id) });
      },
      [MCP_ELICITATION_REQUESTED]: (payload: McpNotificationPayload) => {
        const parsed = parseMcpElicitationPayload(payload);
        if (!parsed) return;
        if (taskId && parsed.task_id !== taskId) return;
        setLiveApprovals((prev) => {
          if (prev.some((a) => a.approval_id === parsed.approval_id)) return prev;
          return [...prev, parsed];
        });
        queryClient.invalidateQueries({ queryKey: ['task-approvals', parsed.task_id] });
        queryClient.invalidateQueries({ queryKey: taskKeys.events(parsed.task_id) });
      },
      [MCP_ELICITATION_RESOLVED]: (payload: McpNotificationPayload) => {
        const parsed = parseMcpElicitationPayload(payload);
        if (!parsed) return;
        if (taskId && parsed.task_id !== taskId) return;
        setLiveApprovals((prev) => prev.filter((a) => a.approval_id !== parsed.approval_id));
        setDismissedIds((prev) => new Set(prev).add(parsed.approval_id));
        queryClient.invalidateQueries({ queryKey: ['task-approvals', parsed.task_id] });
        queryClient.invalidateQueries({ queryKey: taskKeys.events(parsed.task_id) });
      },
    });

    return () => {
      unsubEvents();
      unsubStatus();
    };
  }, [taskId, invalidateTaskQueries, queryClient]);

  const dismissApproval = useCallback((approvalId: string) => {
    setLiveApprovals((prev) => prev.filter((a) => a.approval_id !== approvalId));
    setDismissedIds((prev) => new Set(prev).add(approvalId));
  }, []);

  const mergedPendingApprovals = useMemo(() => {
    const byId = new Map<string, LiveToolApprovalItem>();
    for (const item of fetchedPendingApprovals ?? []) {
      const aType = item.approval_type || 'plan';
      const status = (item.status || item.decision || '').toLowerCase();
      if ((aType === 'tool' || aType === 'mcp_elicitation') && status === 'pending') {
        const aId = item.approval_id || item.id || '';
        if (aId && !dismissedIds.has(aId)) {
          byId.set(aId, {
            approval_id: aId,
            task_id: item.task_id,
            tool_name: item.tool_name || (aType === 'mcp_elicitation' ? 'mcp_elicitation' : 'tool'),
            approval_type: aType,
            risk_tier: item.risk_level,
            arguments_preview: item.sanitized_arguments,
            reason: item.reason || item.notes,
            timestamp: item.created_at,
            session_id: item.session_id,
            elicitation_type: item.elicitation_type,
            elicitation_payload: item.elicitation_payload,
          });
        }
      }
    }
    for (const item of liveApprovals) {
      if (!dismissedIds.has(item.approval_id)) {
        byId.set(item.approval_id, item);
      }
    }
    return Array.from(byId.values());
  }, [fetchedPendingApprovals, liveApprovals, dismissedIds]);

  return {
    connectionStatus,
    isRealtimeConnected: connectionStatus === 'CONNECTED',
    pendingApprovals: mergedPendingApprovals,
    dismissApproval,
  };
}
