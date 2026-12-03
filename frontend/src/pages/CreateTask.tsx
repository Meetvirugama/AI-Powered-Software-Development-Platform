import { useState } from 'react';
import { Link } from 'react-router-dom';
import { ChevronLeft, PenTool, GitPullRequest } from 'lucide-react';
import { CreateTaskForm } from '../components/tasks/CreateTaskForm';
import { ImportIssueForm } from '../components/tasks/ImportIssueForm';
import { cn } from '../lib/utils';

export function CreateTask() {
  const [activeTab, setActiveTab] = useState<'manual' | 'github'>('manual');

  return (
    <div className="flex flex-col h-full min-h-0 min-w-0 overflow-y-auto space-y-6 max-w-5xl mx-auto w-full pb-8">
      <div>
        <Link
          to="/app/tasks"
          className="inline-flex items-center gap-1 text-xs font-medium text-muted-foreground hover:text-foreground transition-colors mb-2 rounded"
        >
          <ChevronLeft className="h-3.5 w-3.5" />
          <span>Back to Tasks</span>
        </Link>
        <h1 className="text-xl font-medium tracking-tight text-foreground">New Task Intake</h1>
        <p className="text-[14px] text-muted-foreground mt-1">
          Define structured requirements, assumptions, and constraints or import an existing GitHub Issue.
        </p>
      </div>

      <div
        role="group"
        aria-label="Task creation mode"
        className="flex items-center gap-4 border-b border-border pb-px overflow-x-auto scrollbar-none"
      >
        <button
          type="button"
          aria-pressed={activeTab === 'manual'}
          onClick={() => setActiveTab('manual')}
          className={cn(
            'inline-flex items-center gap-2 py-2.5 text-[13px] font-medium border-b-2 -mb-px transition-colors shrink-0 cursor-pointer',
            activeTab === 'manual'
              ? 'border-signal text-foreground'
              : 'border-transparent text-muted-foreground hover:text-foreground'
          )}
        >
          <PenTool className="h-3.5 w-3.5" />
          <span>Manual Task Creation</span>
        </button>

        <button
          type="button"
          aria-pressed={activeTab === 'github'}
          onClick={() => setActiveTab('github')}
          className={cn(
            'inline-flex items-center gap-2 py-2.5 text-[13px] font-medium border-b-2 -mb-px transition-colors shrink-0 cursor-pointer',
            activeTab === 'github'
              ? 'border-signal text-foreground'
              : 'border-transparent text-muted-foreground hover:text-foreground'
          )}
        >
          <GitPullRequest className="h-3.5 w-3.5" />
          <span>Import from GitHub Issue</span>
        </button>
      </div>

      <div className="pt-1">
        {activeTab === 'manual' ? <CreateTaskForm /> : <ImportIssueForm />}
      </div>
    </div>
  );
}
