import { describe, it, expect, vi } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import {
  computeVirtualWindow,
  tokenizeCodeLine,
  parseUnifiedDiffWithTokens,
} from '../utils/virtualizationAndSyntax';
import {
  RepositoryTaskPlanTab,
  RepositoryTaskPrTab,
} from '../components/taskStudio/TaskPhasePanels';
import { ToolsIntegrationsAdminPage } from '../pages/ToolsIntegrationsAdminPage';
import { listMCPServers, pingMCPServer } from '../services/mcp';
import type { MCPServerRegistration } from '../services/mcp';
import { useAuthStore } from '../stores/useAuthStore';

vi.mock('../services/mcp', () => ({
  listMCPServers: vi.fn(),
  pingMCPServer: vi.fn(),
}));

describe('Issue 2 Frontend Shell: Virtualization, Syntax Highlighting, TaskPhasePanels & Tools Admin UI', () => {
  it('computes bounded virtual windows and tokenizes long/normal code lines safely', () => {
    const win = computeVirtualWindow({
      totalCount: 1000,
      itemHeightPx: 20,
      viewportHeightPx: 200,
      scrollTopPx: 400,
      overscan: 5,
    });
    expect(win.startIndex).toBe(15);
    expect(win.endIndex).toBe(35);
    expect(win.topPaddingPx).toBe(300);
    expect(win.totalHeightPx).toBe(20000);

    const tokens = tokenizeCodeLine('export async function fetchEvents(count = 10) // comment');
    expect(tokens.some((t) => t.kind === 'keyword' && t.text === 'async')).toBe(true);
    expect(tokens.some((t) => t.kind === 'number' && t.text === '10')).toBe(true);
    expect(tokens.some((t) => t.kind === 'comment')).toBe(true);

    const diffLines = parseUnifiedDiffWithTokens(
      '--- a/app.py\n+++ b/app.py\n@@ -1,2 +1,2 @@\n-def old():\n+def new():\n     return True'
    );
    expect(diffLines.length).toBe(4);
    expect(diffLines[1].type).toBe('del');
    expect(diffLines[2].type).toBe('add');
  });

  it('renders live RepositoryTaskPlanTab and RepositoryTaskPrTab and handles approvals and publication', () => {
    const onApprovePlan = vi.fn();
    const onPublishPR = vi.fn();

    render(
      <div>
        <RepositoryTaskPlanTab
          taskDetail={{
            status: 'PENDING_APPROVAL',
            requirements: [{ id: 'req-1', description: 'Add Redis Streams cursor replay' }],
            constraints: [{ forbidden_files: ['.env'] }],
          }}
          latestPlan={{
            plan_version: 1,
            summary: 'Stream events with Redis Streams replay',
            steps: [
              {
                step_id: 's1',
                title: 'Add Redis Streams cursor replay',
                description: 'Implement XREADGROUP cursor resume',
                step_type: 'edit',
                expected_files: ['backend/app/api/v1/events.py'],
              },
            ],
          }}
          showRevisionInput={false}
          setShowRevisionInput={vi.fn()}
          showRejectionInput={false}
          setShowRejectionInput={vi.fn()}
          revisionNotes=""
          setRevisionNotes={vi.fn()}
          rejectionReason=""
          setRejectionReason={vi.fn()}
          approvalComment=""
          approvalBlocked={false}
          setApprovalComment={vi.fn()}
          actionBusy={null}
          handleGenerateOrRevisePlan={vi.fn()}
          handleRejectPlan={vi.fn()}
          handleApprovePlan={onApprovePlan}
        />
        <RepositoryTaskPrTab
          draftPR={null}
          verificationResult={{ status: 'PASS', verified_revision: 'f8f5ade1234567890abcdef' }}
          publicationAuthorized
          setPublicationAuthorized={vi.fn()}
          actionBusy={null}
          handleCreateDraftPR={onPublishPR}
        />
      </div>
    );

    fireEvent.click(screen.getByRole('button', { name: /Approve Plan/i }));
    expect(onApprovePlan).toHaveBeenCalledOnce();

    fireEvent.click(screen.getByRole('button', { name: /Publish Draft Pull Request/i }));
    expect(onPublishPR).toHaveBeenCalledOnce();
  });

  it('shows actual MCP tools and displays latency only after a server response', async () => {
    const server: MCPServerRegistration = {
      id: 'mcp-platform-core',
      name: 'Platform Repository Intelligence MCP',
      transport: 'in_process',
      endpointOrCommand: 'Built-in dispatcher',
      enabled: true,
      status: 'connected',
      protocolVersion: '2024-11-05',
      lastLatencyMs: null,
      tools: [{
        name: 'repo_read_file',
        description: 'Read a repository file',
        riskTier: 'low',
        requiresApproval: false,
        inputSchemaJson: '{"additionalProperties":false}',
      }],
    };
    vi.mocked(listMCPServers).mockResolvedValue([server]);
    vi.mocked(pingMCPServer).mockResolvedValue({ ...server, lastLatencyMs: 7 });
    // Pinging the dispatcher is admin-only (SEC-02).
    useAuthStore.getState().setUser({
      id: 'admin-1', login: 'admin', name: null, email: null, avatar_url: null, role: 'admin',
    });

    render(<ToolsIntegrationsAdminPage />);
    expect(await screen.findByText(server.name)).toBeInTheDocument();
    expect(screen.queryByText(/7ms/)).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Inspect Schema' }));
    expect(screen.getByText(/additionalProperties/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Ping dispatcher' }));
    expect(await screen.findByText(/7ms/)).toBeInTheDocument();
    expect(pingMCPServer).toHaveBeenCalledWith(server.id);
    expect(screen.queryByRole('button', { name: /Register|Disable Server/ })).not.toBeInTheDocument();
  });

  it('reports MCP API errors without fabricating catalog entries', async () => {
    vi.mocked(listMCPServers).mockRejectedValue(new Error('unavailable'));
    render(<ToolsIntegrationsAdminPage />);
    expect(await screen.findByRole('alert')).toHaveTextContent('Unable to load the MCP tool catalog.');
    expect(screen.queryByText('Platform Repository Intelligence MCP')).not.toBeInTheDocument();
  });
});
