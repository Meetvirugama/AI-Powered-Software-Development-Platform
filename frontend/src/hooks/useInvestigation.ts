import { useEffect, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  cancelInvestigation,
  getHypothesisEvidence,
  getInvestigationResult,
  getInvestigationStatus,
  resumeInvestigation,
  startInvestigation,
  submitHypothesisFeedback,
} from '../services/investigations';
import { RealtimeClient, type SseConnectionStatus } from '../realtime';
import type { StartInvestigationRequest } from '../types/investigation';

const ACTIVE_STATUSES = new Set(['QUEUED', 'RUNNING', 'RETRY', 'CANCEL_REQUESTED']);
export const TERMINAL_INVESTIGATION_STATUSES = new Set([
  'COMPLETED',
  'COMPLETED_PARTIAL',
  'FAILED',
  'CANCELLED',
  'DEAD_LETTER',
]);

export function useStartInvestigation(repositoryId: string) {
  return useMutation({
    mutationFn: ({
      payload,
      idempotencyKey,
    }: {
      payload: StartInvestigationRequest;
      idempotencyKey?: string;
    }) => startInvestigation(repositoryId, payload, idempotencyKey),
  });
}

export function useInvestigationStatus(investigationId?: string) {
  return useQuery({
    queryKey: ['bug-investigation', investigationId, 'status'],
    queryFn: () => getInvestigationStatus(investigationId!),
    enabled: Boolean(investigationId),
    refetchInterval: (query) => {
      const status = query.state.data?.status;
      return !status || ACTIVE_STATUSES.has(status) ? 3000 : false;
    },
  });
}

export function useInvestigationResult(
  investigationId?: string,
  enabled = false,
  includeRefuted = false
) {
  return useQuery({
    queryKey: ['bug-investigation', investigationId, 'result', includeRefuted],
    queryFn: () => getInvestigationResult(investigationId!, includeRefuted),
    enabled: Boolean(investigationId) && enabled,
  });
}

export function useInvestigationActions(investigationId?: string) {
  const queryClient = useQueryClient();
  const invalidate = () =>
    queryClient.invalidateQueries({ queryKey: ['bug-investigation', investigationId] });

  const cancelMutation = useMutation({
    mutationFn: () => cancelInvestigation(investigationId!),
    onSuccess: invalidate,
  });

  const resumeMutation = useMutation({
    mutationFn: () => resumeInvestigation(investigationId!),
    onSuccess: invalidate,
  });

  return { cancelMutation, resumeMutation };
}

export function useInvestigationEvents(investigationId?: string, active = false) {
  const queryClient = useQueryClient();
  const [sseStatus, setSseStatus] = useState<SseConnectionStatus>('DISCONNECTED');

  useEffect(() => {
    if (!investigationId || !active) {
      return;
    }
    const client = new RealtimeClient();
    const unsubStatus = client.onStatusChange(setSseStatus);
    const refresh = () => {
      void queryClient.invalidateQueries({ queryKey: ['bug-investigation', investigationId] });
    };
    client.connect(
      {
        status: refresh,
        stage: refresh,
        done: refresh,
      },
      undefined,
      { endpointPath: `/bug-investigations/${encodeURIComponent(investigationId)}/events` }
    );
    return () => {
      unsubStatus();
      client.disconnect();
    };
  }, [investigationId, active, queryClient]);

  return investigationId && active ? sseStatus : 'DISCONNECTED';
}

export function useHypothesisEvidence(
  investigationId?: string,
  hypothesisId?: string,
  enabled = false
) {
  return useQuery({
    queryKey: ['bug-investigation', investigationId, 'evidence', hypothesisId],
    queryFn: () => getHypothesisEvidence(investigationId!, hypothesisId!),
    enabled: Boolean(investigationId && hypothesisId && enabled),
  });
}

export function useHypothesisFeedback(investigationId?: string, hypothesisId?: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({
      verdict,
      comment,
    }: {
      verdict: 'FALSE_POSITIVE' | 'CONFIRMED' | 'WONT_FIX';
      comment?: string;
    }) => submitHypothesisFeedback(investigationId!, hypothesisId!, verdict, comment),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ['bug-investigation', investigationId] });
    },
  });
}
