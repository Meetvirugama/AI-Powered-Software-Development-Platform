import { apiClient } from './api';
import type {
  CancelInvestigationResponse,
  HypothesisEvidenceResponse,
  HypothesisFeedbackResponse,
  InvestigationResultResponse,
  InvestigationStatusResponse,
  ResumeInvestigationResponse,
  StartInvestigationRequest,
  StartInvestigationResponse,
} from '../types/investigation';

export async function startInvestigation(
  repositoryId: string,
  payload: StartInvestigationRequest,
  idempotencyKey?: string
): Promise<StartInvestigationResponse> {
  const headers = idempotencyKey ? { 'Idempotency-Key': idempotencyKey } : undefined;
  const resp = await apiClient.post<StartInvestigationResponse>(
    `/repositories/${encodeURIComponent(repositoryId)}/bug-investigations`,
    payload,
    { headers }
  );
  return resp.data;
}

export async function getInvestigationStatus(
  investigationId: string
): Promise<InvestigationStatusResponse> {
  const resp = await apiClient.get<InvestigationStatusResponse>(
    `/bug-investigations/${encodeURIComponent(investigationId)}`
  );
  return resp.data;
}

export async function getInvestigationResult(
  investigationId: string,
  includeRefuted = false
): Promise<InvestigationResultResponse> {
  const resp = await apiClient.get<InvestigationResultResponse>(
    `/bug-investigations/${encodeURIComponent(investigationId)}/result`,
    { params: { include_refuted: includeRefuted } }
  );
  return resp.data;
}

export async function cancelInvestigation(
  investigationId: string
): Promise<CancelInvestigationResponse> {
  const resp = await apiClient.post<CancelInvestigationResponse>(
    `/bug-investigations/${encodeURIComponent(investigationId)}/cancel`
  );
  return resp.data;
}

export async function resumeInvestigation(
  investigationId: string
): Promise<ResumeInvestigationResponse> {
  const resp = await apiClient.post<ResumeInvestigationResponse>(
    `/bug-investigations/${encodeURIComponent(investigationId)}/resume`
  );
  return resp.data;
}

export async function getHypothesisEvidence(
  investigationId: string,
  hypothesisId: string
): Promise<HypothesisEvidenceResponse> {
  const resp = await apiClient.get<HypothesisEvidenceResponse>(
    `/bug-investigations/${encodeURIComponent(investigationId)}/hypotheses/${encodeURIComponent(hypothesisId)}/evidence`
  );
  return resp.data;
}

export async function submitHypothesisFeedback(
  investigationId: string,
  hypothesisId: string,
  verdict: 'FALSE_POSITIVE' | 'CONFIRMED' | 'WONT_FIX',
  comment?: string
): Promise<HypothesisFeedbackResponse> {
  const resp = await apiClient.post<HypothesisFeedbackResponse>(
    `/bug-investigations/${encodeURIComponent(investigationId)}/hypotheses/${encodeURIComponent(hypothesisId)}/feedback`,
    { verdict, comment }
  );
  return resp.data;
}
