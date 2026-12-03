import React, { useState, useMemo, useEffect, useCallback } from 'react';
import { Loader2 } from 'lucide-react';
import { listMCPServers, pingMCPServer } from '../services/mcp';
import { useAuthStore } from '../stores/useAuthStore';
import type {
  MCPServerRegistration,
  MCPToolSchemaItem,
  ToolRiskTier,
} from '../services/mcp';
import { Button } from '../components/ui/Button';
import { Badge } from '../components/ui/Badge';

export type { ToolRiskTier, MCPToolSchemaItem, MCPServerRegistration };

export const ToolsIntegrationsAdminPage: React.FC = () => {
  const [servers, setServers] = useState<MCPServerRegistration[]>([]);
  const [searchQuery, setSearchQuery] = useState('');
  const [expandedToolKey, setExpandedToolKey] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [pingingId, setPingingId] = useState<string | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [pingError, setPingError] = useState<string | null>(null);
  // The backend only lets ADMIN ping the dispatcher (POST /mcp/servers/{id}/ping).
  const isAdmin = useAuthStore((state) => state.user?.role === 'admin');

  const loadServers = useCallback((isMounted?: () => boolean) => {
    return listMCPServers()
      .then((data) => {
        if (isMounted && !isMounted()) return;
        setLoadError(null);
        setServers(Array.isArray(data) ? data : []);
      })
      .catch(() => {
        if (isMounted && !isMounted()) return;
        setLoadError('Unable to load the MCP tool catalog.');
      })
      .finally(() => {
        if (isMounted && !isMounted()) return;
        setLoading(false);
      });
  }, []);

  useEffect(() => {
    let mounted = true;
    void listMCPServers()
      .then((data) => {
        if (!mounted) return;
        setLoadError(null);
        setServers(Array.isArray(data) ? data : []);
      })
      .catch(() => {
        if (!mounted) return;
        setLoadError('Unable to load the MCP tool catalog.');
      })
      .finally(() => {
        if (!mounted) return;
        setLoading(false);
      });
    return () => {
      mounted = false;
    };
  }, []);

  const handleRetryLoad = () => {
    setLoadError(null);
    setLoading(true);
    void loadServers();
  };

  const filteredServers = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    if (!q) return servers;
    return servers.filter(
      (srv) =>
        srv.name.toLowerCase().includes(q) ||
        srv.endpointOrCommand.toLowerCase().includes(q) ||
        srv.tools.some(
          (t) =>
            t.name.toLowerCase().includes(q) ||
            t.description.toLowerCase().includes(q),
        ),
    );
  }, [servers, searchQuery]);

  const pingServer = async (id: string) => {
    if (pingingId === id) return;
    setPingError(null);
    setPingingId(id);
    try {
      const result = await pingMCPServer(id);
      setServers((prev) =>
        prev.map((server) => (server.id === id ? result : server)),
      );
    } catch {
      setPingError('Unable to ping the MCP dispatcher.');
    } finally {
      setPingingId((cur) => (cur === id ? null : cur));
    }
  };

  return (
    <div className="h-full overflow-y-auto pr-1 space-y-6 text-foreground">
      <header className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-4 border-b border-border pb-5">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2.5">
            <h1 className="text-xl font-medium tracking-tight text-foreground">
              Tools &amp; MCP Integrations
            </h1>
            {loading && (
              <span
                role="status"
                aria-live="polite"
                className="inline-flex items-center gap-1.5 text-xs text-muted-foreground"
              >
                <Loader2 className="h-3 w-3 animate-spin" />
                <span>Loading MCP tools…</span>
              </span>
            )}
          </div>
          <p className="text-[14px] text-muted-foreground mt-0.5">
            Inspect built-in MCP tool schemas and approval requirements.
          </p>
        </div>
        <input
          type="search"
          value={searchQuery}
          onChange={(e) => setSearchQuery(e.target.value)}
          placeholder="Filter servers or tools..."
          aria-label="Filter servers or tools"
          className="h-9 px-3 rounded-md bg-card border border-border text-base sm:text-[13px] text-foreground placeholder:text-muted-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring sm:w-64"
        />
      </header>

      {loadError && (
        <div
          role="alert"
          className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-destructive/30 border-l-2 border-l-destructive bg-destructive/8 px-4 py-2.5 text-xs text-destructive"
        >
          <span>{loadError}</span>
          <button
            type="button"
            onClick={handleRetryLoad}
            className="font-medium underline shrink-0 cursor-pointer"
          >
            Retry
          </button>
        </div>
      )}

      {pingError && (
        <div
          role="alert"
          className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-destructive/30 border-l-2 border-l-destructive bg-destructive/8 px-4 py-2.5 text-xs text-destructive"
        >
          <span>{pingError}</span>
          <button
            type="button"
            onClick={() => setPingError(null)}
            className="font-medium underline shrink-0 cursor-pointer"
          >
            Dismiss
          </button>
        </div>
      )}

      <div className="space-y-4 pb-6">
        {!loading && !loadError && filteredServers.length === 0 ? (
          <div className="rounded-lg border border-dashed border-border bg-card/40 p-8 text-center space-y-3">
            <p className="text-[14px] font-medium text-foreground">
              {searchQuery.trim()
                ? `No MCP servers or tools match "${searchQuery.trim()}".`
                : 'No matching tools.'}
            </p>
            {searchQuery.trim() && (
              <>
                <p className="text-xs text-muted-foreground">
                  Try adjusting or clearing your filter query.
                </p>
                <Button size="sm" variant="secondary" onClick={() => setSearchQuery('')}>
                  Clear filter
                </Button>
              </>
            )}
          </div>
        ) : (
          filteredServers.map((server) => (
            <section
              key={server.id}
              className="rounded-lg border border-border bg-card ci-card-surface p-5 space-y-4"
            >
              <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
                <div className="min-w-0">
                  <div className="flex items-center gap-2.5 flex-wrap">
                    <h2 className="text-[15px] font-medium text-foreground break-words">
                      {server.name}
                    </h2>
                    <span className="text-xs font-mono text-muted-foreground">
                      Built-in · MCP {server.protocolVersion}
                    </span>
                    <Badge
                      tone={
                        server.status === 'connected'
                          ? 'success'
                          : server.status === 'degraded'
                            ? 'warning'
                            : 'danger'
                      }
                    >
                      {server.status}
                      {server.lastLatencyMs != null ? ` (${server.lastLatencyMs}ms)` : ''}
                    </Badge>
                  </div>
                  <p
                    className="text-xs font-mono text-muted-foreground mt-1 truncate"
                    title={server.endpointOrCommand}
                  >
                    {server.endpointOrCommand}
                  </p>
                </div>
                <div className="flex flex-wrap gap-2 shrink-0">
                  <Button
                    type="button"
                    size="sm"
                    variant="secondary"
                    disabled={!isAdmin || pingingId === server.id}
                    title={isAdmin ? undefined : 'Only admins can ping the dispatcher'}
                    aria-describedby={isAdmin ? undefined : `ping-admin-only-${server.id}`}
                    onClick={() => void pingServer(server.id)}
                  >
                    {pingingId === server.id ? 'Pinging…' : 'Ping dispatcher'}
                  </Button>
                  {!isAdmin && (
                    <span id={`ping-admin-only-${server.id}`} className="self-center text-xs text-muted-foreground">
                      Admin only
                    </span>
                  )}
                </div>
              </div>

              {server.tools.length === 0 ? (
                <p className="text-xs text-muted-foreground border-t border-border/60 pt-3">
                  No tools exposed by this server yet.
                </p>
              ) : (
                <div className="overflow-x-auto">
                  <table className="w-full text-left text-sm border-collapse">
                    <thead>
                      <tr className="border-b border-border text-muted-foreground text-[11px] font-medium">
                        <th className="py-2 pr-4 font-medium whitespace-nowrap">Tool Name</th>
                        <th className="py-2 pr-4 font-medium whitespace-nowrap">Description</th>
                        <th className="py-2 pr-4 font-medium whitespace-nowrap">Risk Tier</th>
                        <th className="py-2 pr-4 font-medium whitespace-nowrap">Schema</th>
                        <th className="py-2 font-medium whitespace-nowrap">Approval Gate</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-border/70">
                      {server.tools.map((tool) => {
                        const rowKey = `${server.id}:${tool.name}`;
                        const isExpanded = expandedToolKey === rowKey;
                        return (
                          <React.Fragment key={tool.name}>
                            <tr className="hover:bg-accent/30 transition-colors">
                              <td className="py-2.5 pr-4 font-mono text-xs font-medium text-foreground whitespace-nowrap">
                                {tool.name}
                              </td>
                              <td className="py-2.5 pr-4 text-muted-foreground text-xs min-w-[200px]">
                                {tool.description}
                              </td>
                              <td className="py-2.5 pr-4 whitespace-nowrap">
                                <Badge
                                  tone={
                                    tool.riskTier === 'critical' || tool.riskTier === 'high'
                                      ? 'danger'
                                      : tool.riskTier === 'medium'
                                        ? 'warning'
                                        : 'neutral'
                                  }
                                  className="font-mono"
                                >
                                  {tool.riskTier}
                                </Badge>
                              </td>
                              <td className="py-2.5 pr-4 whitespace-nowrap">
                                <button
                                  type="button"
                                  aria-expanded={isExpanded}
                                  onClick={() => setExpandedToolKey(isExpanded ? null : rowKey)}
                                  className="text-xs font-medium text-foreground underline underline-offset-2 hover:text-muted-foreground cursor-pointer rounded"
                                >
                                  {isExpanded ? 'Hide Schema' : 'Inspect Schema'}
                                </button>
                              </td>
                              <td className="py-2.5 whitespace-nowrap text-xs">
                                <span
                                  className={
                                    tool.requiresApproval
                                      ? 'text-amber-700 dark:text-amber-400 font-medium'
                                      : 'text-muted-foreground'
                                  }
                                >
                                  {tool.requiresApproval
                                    ? 'Approval Required'
                                    : 'No additional approval'}
                                </span>
                              </td>
                            </tr>
                            {isExpanded && (
                              <tr>
                                <td colSpan={5} className="py-2.5">
                                  <pre className="p-3 rounded-md bg-muted/50 border border-border text-xs font-mono text-foreground overflow-x-auto">
                                    {tool.inputSchemaJson}
                                  </pre>
                                </td>
                              </tr>
                            )}
                          </React.Fragment>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              )}
            </section>
          ))
        )}
      </div>
    </div>
  );
};
