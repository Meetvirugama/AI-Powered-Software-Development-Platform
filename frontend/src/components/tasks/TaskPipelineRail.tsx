import { CheckCircle2, Circle, AlertTriangle, Loader2 } from 'lucide-react';
import { motion } from 'motion/react';
import { useRubberBandScroll } from '../../hooks/useRubberBandScroll';
import { TaskStatus, type TaskDetailResponse } from '../../types/task';
import { cn } from '../../lib/utils';

export type PipelineStageState = 'done' | 'active' | 'error' | 'pending';

export interface PipelineStageItem {
  id: string;
  label: string;
  href: string;
  state: PipelineStageState;
  detail?: string;
}

export interface TaskPipelineRailProps {
  task: TaskDetailResponse;
  hasPlan: boolean;
  hasWorkspace: boolean;
  hasTests: boolean;
  testsPassed: boolean;
  verificationPassed: boolean;
  hasDraftPR: boolean;
}

const ACTIVE_EXECUTION_STATUSES = new Set<string>([
  TaskStatus.WORKSPACE_SETUP,
  TaskStatus.EXECUTING,
  TaskStatus.TESTING,
  TaskStatus.VERIFYING,
  TaskStatus.PUBLISHING,
]);

const ERROR_STATUSES = new Set<string>([
  TaskStatus.FAILED,
  TaskStatus.BLOCKED,
  TaskStatus.REJECTED,
  TaskStatus.RECOVERY_REQUIRED,
  TaskStatus.CANCELLED,
]);

function buildPipelineStages(props: TaskPipelineRailProps): PipelineStageItem[] {
  const {
    task,
    hasPlan,
    hasWorkspace,
    hasTests,
    testsPassed,
    verificationPassed,
    hasDraftPR,
  } = props;
  const st = task.status;
  const isError = ERROR_STATUSES.has(st);

  const planDone =
    hasPlan &&
    st !== TaskStatus.CREATED &&
    st !== TaskStatus.PLANNING &&
    st !== TaskStatus.PENDING_APPROVAL;

  const workspaceDone =
    hasWorkspace &&
    st !== TaskStatus.WORKSPACE_SETUP &&
    st !== TaskStatus.CREATED &&
    st !== TaskStatus.PLANNING;

  return [
    {
      id: 'overview',
      label: 'Intake & Scope',
      href: '#section-overview',
      state: 'done',
      detail: `${task.requirements?.length ?? 0} req`,
    },
    {
      id: 'plan',
      label: 'Plan & Approval',
      href: '#section-plan',
      state: st === TaskStatus.REJECTED
        ? 'error'
        : st === TaskStatus.PLANNING || st === TaskStatus.PENDING_APPROVAL
        ? 'active'
        : planDone
        ? 'done'
        : 'pending',
      detail: hasPlan ? `v${task.plan_version}` : 'Draft',
    },
    {
      id: 'workspace',
      label: 'Workspace',
      href: '#section-workspace',
      state:
        st === TaskStatus.WORKSPACE_SETUP || st === TaskStatus.EXECUTING
          ? 'active'
          : isError && !workspaceDone
          ? 'error'
          : workspaceDone
          ? 'done'
          : 'pending',
    },
    {
      id: 'changes',
      label: 'Code Diff',
      href: '#section-changes',
      state: st === TaskStatus.EXECUTING ? 'active' : workspaceDone ? 'done' : 'pending',
    },
    {
      id: 'tests',
      label: 'Tests & Repair',
      href: '#section-tests',
      state:
        st === TaskStatus.TESTING
          ? 'active'
          : hasTests && !testsPassed && st === TaskStatus.FAILED
          ? 'error'
          : testsPassed
          ? 'done'
          : 'pending',
      detail: `${task.repair_attempts_used}/${task.repair_attempts_max}`,
    },
    {
      id: 'verification',
      label: 'Verification Gate',
      href: '#section-verification',
      state:
        st === TaskStatus.VERIFYING
          ? 'active'
          : verificationPassed
          ? 'done'
          : isError && hasTests && !verificationPassed
          ? 'error'
          : 'pending',
    },
    {
      id: 'publication',
      label: 'Draft PR',
      href: '#section-publication',
      state:
        st === TaskStatus.PUBLISHING || st === TaskStatus.READY_FOR_PUBLICATION
          ? 'active'
          : hasDraftPR || st === TaskStatus.DRAFT_PR_CREATED
          ? 'done'
          : 'pending',
    },
    {
      id: 'timeline',
      label: 'Audit Timeline',
      href: '#section-timeline',
      state: ACTIVE_EXECUTION_STATUSES.has(st) ? 'active' : 'done',
    },
  ];
}

function StageIcon({ state }: { state: PipelineStageState }) {
  if (state === 'done') {
    return <CheckCircle2 className="h-3.5 w-3.5 text-emerald-700 dark:text-emerald-400 shrink-0" aria-hidden="true" />;
  }
  if (state === 'active') {
    return <Loader2 className="h-3.5 w-3.5 text-signal dark:text-signal-secondary animate-spin shrink-0" aria-hidden="true" />;
  }
  if (state === 'error') {
    return <AlertTriangle className="h-3.5 w-3.5 text-rose-700 dark:text-rose-400 shrink-0" aria-hidden="true" />;
  }
  return <Circle className="h-3.5 w-3.5 text-muted-foreground/50 shrink-0" aria-hidden="true" />;
}

export function TaskPipelineRail(props: TaskPipelineRailProps) {
  const stages = buildPipelineStages(props);
  const { containerRef: stripRef, x: stripX } = useRubberBandScroll<HTMLDivElement>();

  return (
    <nav
      aria-label="Task detail sections"
      className="ci-card-surface p-2 sm:p-3 lg:sticky lg:top-16"
    >
      <div className="hidden lg:flex items-center justify-between px-2 pb-2.5 mb-2 border-b border-border/80">
        <span className="text-[11px] font-mono uppercase tracking-[0.06em] font-semibold text-muted-foreground">
          Execution Pipeline
        </span>
        <span className="text-[11px] font-mono text-muted-foreground tabular-nums">
          v{props.task.plan_version}
        </span>
      </div>

      {/* Desktop vertical checklist */}
      <ol className="hidden lg:flex flex-col gap-0.5">
        {stages.map((stage, idx) => (
          <li key={stage.id}>
            <a
              href={stage.href}
              className={cn(
                'flex items-center justify-between gap-2 px-2.5 py-2 rounded-md text-xs font-medium transition-colors',
                'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
                stage.state === 'active'
                  ? 'bg-accent text-foreground border border-border'
                  : 'text-muted-foreground hover:text-foreground hover:bg-muted/50 border border-transparent'
              )}
            >
              <span className="flex items-center gap-2 min-w-0">
                <StageIcon state={stage.state} />
                <span className="font-mono text-[10px] text-muted-foreground/75 tabular-nums w-4">
                  0{idx + 1}
                </span>
                <span className="truncate">{stage.label}</span>
              </span>
              {stage.detail && (
                <span className="text-[10px] font-mono text-muted-foreground tabular-nums shrink-0">
                  {stage.detail}
                </span>
              )}
            </a>
          </li>
        ))}
      </ol>

      {/* Mobile & tablet compact horizontal jump strip */}
      <motion.div
        ref={stripRef}
        style={{ x: stripX }}
        className="flex lg:hidden items-center gap-1.5 overflow-x-auto no-scrollbar"
      >
        {stages.map((stage) => (
          <a
            key={stage.id}
            href={stage.href}
            className={cn(
              'inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-md text-xs font-medium whitespace-nowrap shrink-0 transition-colors min-h-[36px]',
              'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
              stage.state === 'active'
                ? 'bg-accent text-foreground border border-border'
                : 'text-muted-foreground hover:text-foreground hover:bg-muted/60 border border-transparent'
            )}
          >
            <StageIcon state={stage.state} />
            <span>{stage.label}</span>
          </a>
        ))}
      </motion.div>
    </nav>
  );
}
