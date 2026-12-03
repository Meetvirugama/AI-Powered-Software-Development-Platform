import { describe, it, expect, vi, afterEach } from 'vitest';
import { render, screen } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { AppLayout } from '../layouts/AppLayout';
import { ToolsIntegrationsAdminPage } from '../pages/ToolsIntegrationsAdminPage';
import { listMCPServers } from '../services/mcp';
import type { MCPServerRegistration } from '../services/mcp';
import { useAuthStore } from '../stores/useAuthStore';
import type { User } from '../types/api';

// SEC-02: the UI must mirror backend RBAC (MCP catalog needs DEVELOPER, ping needs ADMIN).

const authState = vi.hoisted(() => ({ role: 'developer' as string | undefined }));

vi.mock('../hooks/useAuth', () => ({
  useAuth: () => ({
    user: { id: 'user-1', login: 'tester', name: null, email: null, avatar_url: null, role: authState.role },
    isAuthenticated: true,
    isLoading: false,
    logout: vi.fn(),
  }),
}));

vi.mock('../hooks/useRealtimeRepositories', () => ({ useRealtimeRepositories: vi.fn() }));

vi.mock('../services/mcp', () => ({
  listMCPServers: vi.fn(),
  pingMCPServer: vi.fn(),
}));

const catalogServer: MCPServerRegistration = {
  id: 'mcp-platform-core',
  name: 'Platform Repository Intelligence MCP',
  transport: 'in_process',
  endpointOrCommand: 'Built-in dispatcher',
  enabled: true,
  status: 'connected',
  protocolVersion: '2024-11-05',
  lastLatencyMs: null,
  tools: [],
};

function signInAs(role: string | undefined): void {
  const user: User = { id: 'user-1', login: 'tester', name: null, email: null, avatar_url: null, role };
  useAuthStore.getState().setUser(user);
  authState.role = role;
}

function renderShell() {
  return render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={['/app/dashboard']}>
        <Routes>
          <Route path="/app" element={<AppLayout />}>
            <Route path="dashboard" element={<div>Dashboard Page</div>} />
          </Route>
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>
  );
}

afterEach(() => {
  useAuthStore.getState().clearUser();
  authState.role = 'developer';
});

describe('SEC-02 Tools & MCP navigation', () => {
  it('hides the Tools & MCP link from viewers', () => {
    signInAs('viewer');
    renderShell();
    expect(screen.getByRole('link', { name: /Dashboard/ })).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: /Tools & MCP/ })).not.toBeInTheDocument();
  });

  it.each(['developer', 'admin', undefined])('shows the Tools & MCP link for role %s', (role) => {
    signInAs(role);
    renderShell();
    expect(screen.getByRole('link', { name: /Tools & MCP/ })).toBeInTheDocument();
  });
});

describe('SEC-02 Ping dispatcher button', () => {
  it.each(['developer', 'viewer', undefined])('is disabled and labelled admin-only for role %s', async (role) => {
    signInAs(role);
    vi.mocked(listMCPServers).mockResolvedValue([catalogServer]);
    render(<ToolsIntegrationsAdminPage />);

    const pingButton = await screen.findByRole('button', { name: 'Ping dispatcher' });
    expect(pingButton).toBeDisabled();
    expect(pingButton).toHaveAccessibleDescription('Admin only');
  });

  it('is enabled for admins', async () => {
    signInAs('admin');
    vi.mocked(listMCPServers).mockResolvedValue([catalogServer]);
    render(<ToolsIntegrationsAdminPage />);

    const pingButton = await screen.findByRole('button', { name: 'Ping dispatcher' });
    expect(pingButton).toBeEnabled();
    expect(screen.queryByText('Admin only')).not.toBeInTheDocument();
  });
});
