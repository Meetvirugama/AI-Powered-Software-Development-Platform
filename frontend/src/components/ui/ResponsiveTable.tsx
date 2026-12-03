import type { ReactNode } from 'react';
import { cn } from '../../lib/utils';

export interface ResponsiveColumn<T> {
  key: string;
  header: string;
  className?: string;
  renderCell: (row: T) => ReactNode;
}

interface ResponsiveTableProps<T> {
  items: readonly T[];
  getRowKey: (row: T) => string;
  columns: readonly ResponsiveColumn<T>[];
  renderMobileRow?: (row: T) => ReactNode;
  emptyState?: ReactNode;
  className?: string;
}

/**
 * Semantic tabular layout on desktop (`md+`) collapsing cleanly into hairline list rows on mobile.
 */
export function ResponsiveTable<T>({
  items,
  getRowKey,
  columns,
  renderMobileRow,
  emptyState,
  className,
}: ResponsiveTableProps<T>) {
  if (items.length === 0) {
    return emptyState ? <>{emptyState}</> : null;
  }

  return (
    <div className={cn('w-full', className)}>
      <div className="hidden md:block overflow-x-auto border border-border rounded-lg bg-card">
        <table className="w-full border-collapse text-left text-xs">
          <thead>
            <tr className="border-b border-border bg-muted/40 text-[11px] font-medium text-muted-foreground">
              {columns.map((col) => (
                <th key={col.key} scope="col" className={cn('px-3.5 py-2.5 font-medium', col.className)}>
                  {col.header}
                </th>
              ))}
            </tr>
          </thead>
          <tbody className="divide-y divide-border">
            {items.map((item) => (
              <tr key={getRowKey(item)} className="hover:bg-accent/40 transition-colors">
                {columns.map((col) => (
                  <td key={col.key} className={cn('px-3.5 py-2.5 align-top', col.className)}>
                    {col.renderCell(item)}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      <div className="md:hidden divide-y divide-border border border-border rounded-lg bg-card">
        {items.map((item) => (
          <div key={getRowKey(item)} className="p-3.5">
            {renderMobileRow ? (
              renderMobileRow(item)
            ) : (
              <dl className="space-y-2 text-xs">
                {columns.map((col) => (
                  <div key={col.key} className="flex items-start justify-between gap-3">
                    <dt className="text-[11px] text-muted-foreground shrink-0">{col.header}</dt>
                    <dd className="text-right min-w-0">{col.renderCell(item)}</dd>
                  </div>
                ))}
              </dl>
            )}
          </div>
        ))}
      </div>
    </div>
  );
}
