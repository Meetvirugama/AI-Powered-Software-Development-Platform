import type { ReactNode } from 'react';
import {
  CircleDot,
  TextSearch,
  Clock,
  CheckCircle2,
  XCircle,
  FolderGit2,
  Play,
  TestTube2,
  Wrench,
  ShieldCheck,
  Send,
  UploadCloud,
  GitPullRequest,
  AlertTriangle,
  Slash,
  RefreshCcw,
  Lock,
  HelpCircle,
} from 'lucide-react';
import { cn } from '../../lib/utils';
import { TaskStatus } from '../../types/task';

export interface TaskStatusBadgeProps {
  status: TaskStatus | string | null | undefined;
  className?: string;
  showIcon?: boolean;
  size?: 'sm' | 'md';
}

interface StatusConfig {
  label: string;
  icon: ReactNode;
  classes: string;
}

const STATUS_CONFIGS: Record<TaskStatus, StatusConfig> = {
  [TaskStatus.CREATED]: {
    label: 'Created',
    icon: <CircleDot className="h-3 w-3 shrink-0" />,
    classes: 'bg-muted text-muted-foreground border-border',
  },
  [TaskStatus.PLANNING]: {
    label: 'Planning',
    icon: <TextSearch className="h-3 w-3 shrink-0" />,
    classes: 'bg-muted text-foreground border-border',
  },
  [TaskStatus.PENDING_APPROVAL]: {
    label: 'Pending approval',
    icon: <Clock className="h-3 w-3 shrink-0" />,
    classes: 'bg-amber-500/10 text-amber-700 dark:text-amber-400 border-amber-500/25',
  },
  [TaskStatus.APPROVED]: {
    label: 'Approved',
    icon: <CheckCircle2 className="h-3 w-3 shrink-0" />,
    classes: 'bg-emerald-500/10 text-emerald-700 dark:text-emerald-400 border-emerald-500/25',
  },
  [TaskStatus.REJECTED]: {
    label: 'Rejected',
    icon: <XCircle className="h-3 w-3 shrink-0" />,
    classes: 'bg-destructive/10 text-destructive border-destructive/25',
  },
  [TaskStatus.WORKSPACE_SETUP]: {
    label: 'Workspace setup',
    icon: <FolderGit2 className="h-3 w-3 shrink-0" />,
    classes: 'bg-muted text-foreground border-border',
  },
  [TaskStatus.EXECUTING]: {
    label: 'Executing',
    icon: <Play className="h-3 w-3 shrink-0" />,
    classes: 'bg-muted text-foreground border-border',
  },
  [TaskStatus.TESTING]: {
    label: 'Testing',
    icon: <TestTube2 className="h-3 w-3 shrink-0" />,
    classes: 'bg-muted text-foreground border-border',
  },
  [TaskStatus.REPAIRING]: {
    label: 'Repairing',
    icon: <Wrench className="h-3 w-3 shrink-0" />,
    classes: 'bg-amber-500/10 text-amber-700 dark:text-amber-400 border-amber-500/25',
  },
  [TaskStatus.VERIFYING]: {
    label: 'Verifying',
    icon: <ShieldCheck className="h-3 w-3 shrink-0" />,
    classes: 'bg-muted text-foreground border-border',
  },
  [TaskStatus.READY_FOR_PUBLICATION]: {
    label: 'Ready to publish',
    icon: <Send className="h-3 w-3 shrink-0" />,
    classes: 'bg-emerald-500/10 text-emerald-700 dark:text-emerald-400 border-emerald-500/25',
  },
  [TaskStatus.PUBLISHING]: {
    label: 'Publishing',
    icon: <UploadCloud className="h-3 w-3 shrink-0" />,
    classes: 'bg-muted text-foreground border-border',
  },
  [TaskStatus.DRAFT_PR_CREATED]: {
    label: 'Draft PR Created',
    icon: <GitPullRequest className="h-3 w-3 shrink-0" />,
    classes: 'bg-emerald-500/10 text-emerald-700 dark:text-emerald-400 border-emerald-500/25',
  },
  [TaskStatus.FAILED]: {
    label: 'Failed',
    icon: <AlertTriangle className="h-3 w-3 shrink-0" />,
    classes: 'bg-destructive/10 text-destructive border-destructive/25',
  },
  [TaskStatus.CANCELLED]: {
    label: 'Cancelled',
    icon: <Slash className="h-3 w-3 shrink-0" />,
    classes: 'bg-muted text-muted-foreground border-border',
  },
  [TaskStatus.RECOVERY_REQUIRED]: {
    label: 'Needs recovery',
    icon: <RefreshCcw className="h-3 w-3 shrink-0" />,
    classes: 'bg-amber-500/10 text-amber-700 dark:text-amber-400 border-amber-500/25',
  },
  [TaskStatus.BLOCKED]: {
    label: 'Blocked',
    icon: <Lock className="h-3 w-3 shrink-0" />,
    classes: 'bg-destructive/10 text-destructive border-destructive/25',
  },
};

/** Human-readable label for a task status (falls back to the raw value with spaces). */
// eslint-disable-next-line react/only-export-components
export function taskStatusLabel(status: string): string {
  return Object.prototype.hasOwnProperty.call(STATUS_CONFIGS, status)
    ? STATUS_CONFIGS[status as TaskStatus].label
    : status.replace(/_/g, ' ');
}

export function TaskStatusBadge({
  status,
  className,
  showIcon = true,
  size = 'sm',
}: TaskStatusBadgeProps) {
  const safeStatus = (status ?? 'UNKNOWN').toString();
  const isKnown = Object.prototype.hasOwnProperty.call(STATUS_CONFIGS, safeStatus);

  const config: StatusConfig = isKnown
    ? STATUS_CONFIGS[safeStatus as TaskStatus]
    : {
        label: safeStatus.replace(/_/g, ' '),
        icon: <HelpCircle className="h-3 w-3 shrink-0" />,
        classes: 'bg-muted text-muted-foreground border-border',
      };

  const badgeClass = isKnown
    ? `badge-${safeStatus.toLowerCase()}`
    : 'badge-neutral-fallback';

  const displayLabel = config.label;

  return (
    <span
      data-testid="status-badge"
      data-status={safeStatus}
      title={`Task status: ${displayLabel}`}
      className={cn(
        'inline-flex items-center gap-1.5 font-medium rounded-[4px] tabular-nums whitespace-nowrap',
        size === 'sm' ? 'px-1.5 py-[3px] text-xs' : 'px-2 py-1 text-xs',
        config.classes,
        badgeClass,
        className
      )}
    >
      {showIcon && config.icon}
      <span>{displayLabel}</span>
    </span>
  );
}
