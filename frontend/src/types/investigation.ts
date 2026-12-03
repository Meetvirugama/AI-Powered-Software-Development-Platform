export type InvestigationMode = 'offline' | 'hybrid' | 'deep';
export type InvestigationScopeKind = 'repository' | 'paths' | 'diff' | 'symbol';

export interface InvestigationScope {
  kind: InvestigationScopeKind;
  paths?: string[];
  path?: string | null;
  symbol?: string | null;
  start_line?: number | null;
  end_line?: number | null;
  base_revision?: string | null;
  head_revision?: string | null;
}

export interface InvestigationOptions {
  max_hypotheses?: number;
  reproduce?: boolean;
  propose_fixes?: boolean;
  token_budget?: number;
  min_severity?: 'CRITICAL' | 'HIGH' | 'MEDIUM' | 'LOW' | 'INFO';
}

export interface StartInvestigationRequest {
  mode: InvestigationMode;
  scope: InvestigationScope;
  options?: InvestigationOptions;
}

export interface StartInvestigationResponse {
  investigation_id: string;
  analysis_run_id: string;
  status: string;
  mode: string;
  head_revision: string;
  effective_policy: Record<string, unknown>;
  events_url: string;
}

export interface InvestigationStageStatusItem {
  stage: string;
  iteration: number;
  status: string;
  reason?: string | null;
  duration_ms?: number | null;
  output?: Record<string, unknown> | null;
}

export interface InvestigationStatusResponse {
  investigation_id: string;
  analysis_run_id: string;
  repository_id: string;
  mode: string;
  status: string;
  current_stage?: string | null;
  iteration: number;
  completeness?: number | null;
  head_revision: string;
  base_revision?: string | null;
  budget: Record<string, unknown>;
  stages: InvestigationStageStatusItem[];
  counts: Record<string, number>;
  error_message?: string | null;
  created_at?: string | null;
  started_at?: string | null;
  finished_at?: string | null;
}

export interface InvestigationHypothesisSummary {
  hypothesis_id: string;
  finding_id?: string | null;
  fingerprint: string;
  state: string;
  finding_class: string;
  category: string;
  rule_family: string;
  severity: string;
  confidence: number;
  priority_score?: number | null;
  claim: string;
  location: Record<string, unknown>;
}

export interface InvestigationResultResponse {
  investigation_id: string;
  status: string;
  completeness?: number | null;
  hypotheses: InvestigationHypothesisSummary[];
  findings: Record<string, unknown>[];
  refuted_count: number;
  scanner_notes: string[];
}

export interface CancelInvestigationResponse {
  investigation_id: string;
  status: string;
}

export interface ResumeInvestigationResponse {
  investigation_id: string;
  status: string;
  stages_to_rerun: string[];
}

export interface InvestigationEvidenceItem {
  evidence_id: string;
  kind: string;
  polarity: 'SUPPORTS' | 'CONTRADICTS' | 'NEUTRAL' | string;
  decisive: boolean;
  deterministic: boolean;
  static_approximation: boolean;
  weight: number;
  file_path?: string | null;
  start_line?: number | null;
  end_line?: number | null;
  snippet?: string | null;
  producer: string;
  payload: Record<string, unknown>;
  created_at?: string | null;
}

export interface InvestigationTransitionItem {
  transition_id: string;
  from_state: string;
  to_state: string;
  rule_id: string;
  actor: string;
  evidence_ids: string[];
  created_at?: string | null;
}

export interface HypothesisEvidenceResponse {
  investigation_id: string;
  hypothesis_id: string;
  state: string;
  confidence: number;
  priority_score?: number | null;
  oracle?: Record<string, unknown> | null;
  evidence: InvestigationEvidenceItem[];
  transitions: InvestigationTransitionItem[];
}

export interface HypothesisFeedbackResponse {
  hypothesis_id: string;
  state: string;
  rule_id?: string | null;
}
