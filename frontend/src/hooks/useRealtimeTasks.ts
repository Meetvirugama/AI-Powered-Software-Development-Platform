import { useCallback, useEffect, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { realtimeClient, type SseConnectionStatus } from '../realtime/index';
import {
  TASK_STATUS_UPDATED,
  TASK_STEP_UPDATED,
  TOOL_APPROVAL_REQUESTED,
  TOOL_APPROVAL_RESOLVED,
  type TaskStatusUpdatedPayload,
  type TaskStepUpdatedPayload,
  type ToolApprovalPayload,
} from '../realtime/events';
import { taskKeys } from './useTasks';

export interface LiveToolApprovalItem {
  approval_id: string;
  task_id: string;
  tool_name: string;
  risk_tier?: string | null;
  arguments_preview?: Record<string, unknown>;
  reason?: string | null;
  timestamp?: string;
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
        queryClient.invalidateQueries({ queryKey: ['task-approvals', payload.task_id] });
        queryClient.invalidateQueries({ queryKey: taskKeys.events(payload.task_id) });
      },
    });

    return () => {
      unsubEvents();
      unsubStatus();
    };
  }, [taskId, invalidateTaskQueries, queryClient]);

  const dismissApproval = useCallback((approvalId: string) => {
    setLiveApprovals((prev) => prev.filter((a) => a.approval_id !== approvalId));
  }, []);

  return {
    connectionStatus,
    isRealtimeConnected: connectionStatus === 'CONNECTED',
    pendingApprovals: liveApprovals,
    dismissApproval,
  };
}
