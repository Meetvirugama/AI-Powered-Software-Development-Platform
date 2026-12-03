import { useEffect, useRef, useState } from 'react';
import { Check, Copy, FileCode2 } from 'lucide-react';
import { cn } from '../../lib/utils';

export interface CodeFrameLine {
  num: string;
  kind: 'ctx' | 'add' | 'del' | 'focus';
  code: string;
}

interface CodeFrameProps {
  file: string;
  lineRange?: string;
  symbol?: string;
  lines: readonly CodeFrameLine[];
  footerNote?: string;
  className?: string;
}

/**
 * Minimalist hairline code/diff frame with tabular line gutters and clipboard copy feedback.
 */
export function CodeFrame({
  file,
  lineRange,
  symbol,
  lines,
  footerNote,
  className,
}: CodeFrameProps) {
  const [copied, setCopied] = useState(false);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => {
    return () => {
      if (timerRef.current) clearTimeout(timerRef.current);
    };
  }, []);

  async function handleCopy() {
    const raw = lines.map((l) => l.code).join('\n');
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(raw);
      }
      setCopied(true);
      if (timerRef.current) clearTimeout(timerRef.current);
      timerRef.current = setTimeout(() => setCopied(false), 1400);
    } catch {
      setCopied(false);
    }
  }

  return (
    <div className={cn('overflow-hidden rounded-lg border border-border bg-card', className)}>
      <div className="flex items-center justify-between gap-2 border-b border-border bg-muted/40 px-3.5 py-2">
        <div className="flex min-w-0 items-center gap-2 text-xs">
          <FileCode2 className="h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
          <span className="font-mono truncate font-medium text-foreground">{file}</span>
          {lineRange && (
            <span className="font-mono tabular-nums shrink-0 text-[11px] text-muted-foreground">
              {lineRange}
            </span>
          )}
        </div>

        <button
          type="button"
          onClick={handleCopy}
          aria-label={`Copy ${symbol ?? file}`}
          className="inline-flex items-center gap-1 rounded border border-border bg-background px-2 py-0.5 text-[11px] font-mono text-muted-foreground hover:text-foreground transition-colors cursor-pointer"
        >
          {copied ? <Check className="h-3 w-3 text-emerald-500" /> : <Copy className="h-3 w-3" />}
          <span>{copied ? 'Copied' : symbol ?? 'Copy'}</span>
        </button>
      </div>

      <div className="overflow-x-auto py-2 font-mono text-[12px] leading-6 tabular-nums">
        {lines.map((line) => {
          const isAdd = line.kind === 'add';
          const isDel = line.kind === 'del';
          const isFocus = line.kind === 'focus';
          return (
            <div
              key={`${line.num}-${line.kind}`}
              className={cn(
                'flex items-start gap-3 px-3.5 border-l-2',
                isAdd
                  ? 'border-emerald-500/70 bg-emerald-500/8'
                  : isDel
                    ? 'border-destructive/70 bg-destructive/8'
                    : isFocus
                      ? 'border-ring bg-accent/55'
                      : 'border-transparent'
              )}
            >
              <span className="w-8 shrink-0 select-none text-right text-[11px] text-muted-foreground/75">
                {line.num}
              </span>
              <pre
                className={cn(
                  'whitespace-pre',
                  isAdd
                    ? 'text-emerald-700 dark:text-emerald-300'
                    : isDel
                      ? 'text-destructive'
                      : 'text-foreground'
                )}
              >
                {line.code}
              </pre>
            </div>
          );
        })}
      </div>

      {footerNote && (
        <div className="border-t border-border bg-muted/25 px-3.5 py-2 font-mono text-[11px] text-muted-foreground">
          {footerNote}
        </div>
      )}
    </div>
  );
}
