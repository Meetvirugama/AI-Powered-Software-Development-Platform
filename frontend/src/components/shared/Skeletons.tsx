import { cn } from '../../lib/utils';

function SkeletonBlock({ className }: { className?: string }) {
  return <div className={cn('motion-safe:animate-pulse rounded-md bg-muted/60', className)} aria-hidden="true" />;
}

export function TaskListSkeleton({ count }: { count: number }) {
  return (
    <div role="status" aria-label="Loading tasks..." className="grid grid-cols-1 gap-4 md:grid-cols-2 lg:grid-cols-3">
      {Array.from({ length: count }, (_, index) => (
        <div key={index} className="rounded-xl border border-border bg-card p-4">
          <div className="flex justify-between gap-2 mb-3">
            <SkeletonBlock className="h-6 w-1/2" />
            <SkeletonBlock className="h-6 w-20" />
          </div>
          <SkeletonBlock className="h-6 w-3/4" />
          <SkeletonBlock className="mt-1.5 h-10 w-full" />
          <div className="mt-4 border-t border-border/60 pt-3">
            <SkeletonBlock className="h-4 w-1/2" />
          </div>
        </div>
      ))}
    </div>
  );
}

export function TaskDetailSkeleton() {
  return (
    <div role="status" aria-label="Loading task details..." className="mx-auto w-full max-w-6xl space-y-8 pb-12">
      <div className="space-y-3 rounded-xl border border-border bg-card p-6">
        <SkeletonBlock className="h-4 w-24" />
        <SkeletonBlock className="h-6 w-44" />
        <SkeletonBlock className="h-8 w-2/3" />
        <SkeletonBlock className="h-4 w-1/3" />
      </div>
      <SkeletonBlock className="h-10 w-full" />
      <div className="grid gap-6 lg:grid-cols-3">
        <SkeletonBlock className="h-64 lg:col-span-2" />
        <SkeletonBlock className="h-64" />
      </div>
    </div>
  );
}

export function ChatTranscriptSkeleton() {
  return (
    <div role="status" aria-label="Loading conversation…" className="space-y-6 py-4">
      <SkeletonBlock className="ml-auto h-12 w-2/3 max-w-xl" />
      <SkeletonBlock className="h-32 w-5/6 max-w-3xl" />
      <SkeletonBlock className="ml-auto h-12 w-1/2 max-w-lg" />
    </div>
  );
}

/** Route-level Suspense shell matching the slim 48px header + sidebar layout. */
export function PageShellSkeleton() {
  return (
    <div
      role="status"
      aria-label="Loading workspace…"
      className="flex min-h-dvh w-full bg-background"
    >
      <div className="hidden md:flex w-56 shrink-0 flex-col gap-3 border-r border-border bg-card p-3.5">
        <SkeletonBlock className="h-6 w-32" />
        <SkeletonBlock className="h-7 w-full mt-2" />
        <SkeletonBlock className="h-7 w-full" />
        <SkeletonBlock className="h-7 w-3/4" />
      </div>
      <div className="flex-1 flex flex-col min-w-0">
        <div className="h-12 shrink-0 border-b border-border px-4 flex items-center justify-between">
          <SkeletonBlock className="h-4 w-32" />
          <div className="flex items-center gap-2">
            <SkeletonBlock className="h-7 w-24" />
            <SkeletonBlock className="h-7 w-7" />
          </div>
        </div>
        <div className="flex-1 p-6 space-y-6">
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3">
            {Array.from({ length: 6 }).map((_, idx) => (
              <div key={idx} className="rounded-lg border border-border bg-card p-4 space-y-3">
                <SkeletonBlock className="h-5 w-2/3" />
                <SkeletonBlock className="h-3.5 w-1/3" />
                <SkeletonBlock className="h-4 w-24" />
                <SkeletonBlock className="h-8 w-full mt-2" />
              </div>
            ))}
          </div>
        </div>
      </div>
      <span className="sr-only">Loading workspace…</span>
    </div>
  );
}

/** Skeleton card grid matching the Dashboard & Repositories card layout. */
export function RepositoryGridSkeleton({
  count = 6,
  label = 'Loading repositories…',
}: {
  count?: number;
  label?: string;
}) {
  return (
    <div role="status" aria-label={label} className="space-y-4">
      <div className="grid grid-cols-1 gap-3.5 sm:grid-cols-2 lg:grid-cols-3">
        {Array.from({ length: count }).map((_, idx) => (
          <div key={idx} className="rounded-xl border border-border bg-card p-4 space-y-3">
            <div className="flex items-start justify-between gap-2">
              <div className="space-y-2 flex-1">
                <SkeletonBlock className="h-4 w-3/5" />
                <SkeletonBlock className="h-3 w-1/3" />
              </div>
              <SkeletonBlock className="h-5 w-14" />
            </div>
            <div className="flex items-center gap-2">
              <SkeletonBlock className="h-5 w-20 rounded-full" />
              <SkeletonBlock className="h-3 w-16" />
            </div>
            <div className="flex items-center justify-between pt-2 border-t border-border/60">
              <SkeletonBlock className="h-3 w-28" />
              <SkeletonBlock className="h-7 w-20" />
            </div>
          </div>
        ))}
      </div>
      <span className="sr-only">{label}</span>
    </div>
  );
}

/** Skeleton matching the Dashboard recent tasks card rows. */
export function DashboardTasksSkeleton() {
  return (
    <div role="status" aria-label="Loading tasks…" className="divide-y divide-border">
      {Array.from({ length: 3 }).map((_, idx) => (
        <div key={idx} className="flex items-center justify-between px-4 py-3">
          <div className="space-y-1.5 flex-1">
            <SkeletonBlock className="h-4 w-1/2" />
            <SkeletonBlock className="h-3 w-1/4" />
          </div>
          <SkeletonBlock className="h-5 w-20 rounded-full" />
        </div>
      ))}
      <span className="sr-only">Loading tasks…</span>
    </div>
  );
}

/** Full-height skeleton matching the IDE Activity Rail repository workspace. */
export function StudioLayoutSkeleton() {
  return (
    <div
      role="status"
      aria-label="Loading repository…"
      className="flex flex-1 flex-col md:flex-row h-full min-h-0 overflow-hidden"
    >
      <div className="hidden md:flex w-12 shrink-0 flex-col items-center gap-2 border-r border-border bg-card/50 py-3">
        {Array.from({ length: 7 }).map((_, idx) => (
          <SkeletonBlock key={idx} className="h-8 w-8 rounded-md" />
        ))}
      </div>
      <div className="flex-1 min-h-0 grid grid-cols-1 lg:grid-cols-12 divide-y lg:divide-y-0 lg:divide-x divide-border">
        <div className="lg:col-span-4 p-4 space-y-3">
          <SkeletonBlock className="h-5 w-32" />
          <SkeletonBlock className="h-4 w-full" />
          <SkeletonBlock className="h-4 w-5/6" />
          <SkeletonBlock className="h-64 w-full" />
        </div>
        <div className="lg:col-span-8 p-4 space-y-3">
          <SkeletonBlock className="h-5 w-48" />
          <SkeletonBlock className="h-4 w-3/4" />
          <SkeletonBlock className="h-4 w-2/3" />
          <SkeletonBlock className="h-80 w-full" />
        </div>
      </div>
      <span className="sr-only">Loading repository…</span>
    </div>
  );
}
