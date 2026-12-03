import type { ReactNode } from 'react';
import {
  CircleDot,
  Sparkles,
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
    classes: 'bg-muted/70 text-muted-foreground border-border',
  },
  [TaskStatus.PLANNING]: {
    label: 'Planning',
    icon: <Sparkles className="h-3 w-3 shrink-0" />,
    classes: 'bg-muted/70 text-foreground border-border',
  },
  [TaskStatus.PENDING_APPROVAL]: {
    label: 'Pending Approval',
    icon: <Clock className="h-3 w-3 shrink-0" />,
    classes: 'bg-amber-500/8 text-amber-700 dark:text-amber-400 border-amber-500/25',
  },
  [TaskStatus.APPROVED]: {
    label: 'Approved',
    icon: <CheckCircle2 className="h-3 w-3 shrink-0" />,
    classes: 'bg-emerald-500/8 text-emerald-700 dark:text-emerald-400 border-emerald-500/25',
  },
  [TaskStatus.REJECTED]: {
    label: 'Rejected',
    icon: <XCircle className="h-3 w-3 shrink-0" />,
    classes: 'bg-destructive/8 text-destructive border-destructive/25',
  },
  [TaskStatus.WORKSPACE_SETUP]: {
    label: 'Workspace Setup',
    icon: <FolderGit2 className="h-3 w-3 shrink-0" />,
    classes: 'bg-muted/70 text-foreground border-border',
  },
  [TaskStatus.EXECUTING]: {
    label: 'Executing',
    icon: <Play className="h-3 w-3 shrink-0" />,
    classes: 'bg-muted/70 text-foreground border-border',
  },
  [TaskStatus.TESTING]: {
    label: 'Testing',
    icon: <TestTube2 className="h-3 w-3 shrink-0" />,
    classes: 'bg-muted/70 text-foreground border-border',
  },
  [TaskStatus.REPAIRING]: {
    label: 'Repairing',
    icon: <Wrench className="h-3 w-3 shrink-0" />,
    classes: 'bg-amber-500/8 text-amber-700 dark:text-amber-400 border-amber-500/25',
  },
  [TaskStatus.VERIFYING]: {
    label: 'Verifying',
    icon: <ShieldCheck className="h-3 w-3 shrink-0" />,
    classes: 'bg-muted/70 text-foreground border-border',
  },
  [TaskStatus.READY_FOR_PUBLICATION]: {
    label: 'Ready for Publication',
    icon: <Send className="h-3 w-3 shrink-0" />,
    classes: 'bg-emerald-500/8 text-emerald-700 dark:text-emerald-400 border-emerald-500/25',
  },
  [TaskStatus.PUBLISHING]: {
    label: 'Publishing',
    icon: <UploadCloud className="h-3 w-3 shrink-0" />,
    classes: 'bg-muted/70 text-foreground border-border',
  },
  [TaskStatus.DRAFT_PR_CREATED]: {
    label: 'Draft PR Created',
    icon: <GitPullRequest className="h-3 w-3 shrink-0" />,
    classes: 'bg-emerald-500/8 text-emerald-700 dark:text-emerald-400 border-emerald-500/25',
  },
  [TaskStatus.FAILED]: {
    label: 'Failed',
    icon: <AlertTriangle className="h-3 w-3 shrink-0" />,
    classes: 'bg-destructive/8 text-destructive border-destructive/25',
  },
  [TaskStatus.CANCELLED]: {
    label: 'Cancelled',
    icon: <Slash className="h-3 w-3 shrink-0" />,
    classes: 'bg-muted/70 text-muted-foreground border-border',
  },
  [TaskStatus.RECOVERY_REQUIRED]: {
    label: 'Recovery Required',
    icon: <RefreshCcw className="h-3 w-3 shrink-0" />,
    classes: 'bg-amber-500/8 text-amber-700 dark:text-amber-400 border-amber-500/25',
  },
  [TaskStatus.BLOCKED]: {
    label: 'Blocked',
    icon: <Lock className="h-3 w-3 shrink-0" />,
    classes: 'bg-destructive/8 text-destructive border-destructive/25',
  },
};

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
        classes: 'bg-muted/70 text-muted-foreground border-border',
      };

  const badgeClass = isKnown
    ? `badge-${safeStatus.toLowerCase()}`
    : 'badge-neutral-fallback';

  const displayLabel = safeStatus.replace(/_/g, ' ');

  return (
    <span
      data-testid="status-badge"
      data-status={safeStatus}
      title={`Task Status: ${displayLabel}`}
      className={cn(
        'inline-flex items-center gap-1.5 font-medium border rounded-[4px] font-mono tabular-nums',
        size === 'sm' ? 'px-1.5 py-0.5 text-[11px]' : 'px-2 py-0.5 text-xs',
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
