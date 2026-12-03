import { lazy, Suspense } from 'react';
import { BrowserRouter, Routes, Route, Navigate } from 'react-router-dom';
import { ErrorBoundary } from './components/shared/ErrorBoundary';
import { ProtectedRoute } from './layouts/ProtectedRoute';
import { PageShellSkeleton } from './components/shared/Skeletons';
import { Login } from './pages/Login';

const Toaster = lazy(() => import('./components/ui/Toaster').then((m) => ({ default: m.Toaster })));

const AppLayout = lazy(() => import('./layouts/AppLayout').then((m) => ({ default: m.AppLayout })));
const AuthCallback = lazy(() => import('./pages/AuthCallback').then((m) => ({ default: m.AuthCallback })));
const Dashboard = lazy(() => import('./pages/Dashboard').then((m) => ({ default: m.Dashboard })));
const Repositories = lazy(() => import('./pages/Repositories').then((m) => ({ default: m.Repositories })));
const RepositoryStudioLayout = lazy(() =>
  import('./layouts/RepositoryStudioLayout').then((m) => ({ default: m.RepositoryStudioLayout }))
);
const RepositoryDetail = lazy(() => import('./pages/RepositoryDetail').then((m) => ({ default: m.RepositoryDetail })));
const RepositoryChat = lazy(() => import('./pages/RepositoryChat').then((m) => ({ default: m.RepositoryChat })));
const RepositoryExplainStudio = lazy(() =>
  import('./pages/RepositoryExplainStudio').then((m) => ({ default: m.RepositoryExplainStudio }))
);
const RepositoryBugStudio = lazy(() =>
  import('./pages/RepositoryBugStudio').then((m) => ({ default: m.RepositoryBugStudio }))
);
const RepositoryInvestigation = lazy(() =>
  import('./pages/RepositoryInvestigation').then((m) => ({ default: m.RepositoryInvestigation }))
);
const RepositoryTestStudio = lazy(() =>
  import('./pages/RepositoryTestStudio').then((m) => ({ default: m.RepositoryTestStudio }))
);
const RepositoryReviewStudio = lazy(() =>
  import('./pages/RepositoryReviewStudio').then((m) => ({ default: m.RepositoryReviewStudio }))
);
const RepositoryTaskStudio = lazy(() =>
  import('./pages/RepositoryTaskStudio').then((m) => ({ default: m.RepositoryTaskStudio }))
);
const NotFound = lazy(() => import('./pages/NotFound').then((m) => ({ default: m.NotFound })));
const Tasks = lazy(() => import('./pages/Tasks').then((m) => ({ default: m.Tasks })));
const CreateTask = lazy(() => import('./pages/CreateTask').then((m) => ({ default: m.CreateTask })));
const TaskDetail = lazy(() => import('./pages/TaskDetail').then((m) => ({ default: m.TaskDetail })));
const ToolsIntegrationsAdminPage = lazy(() =>
  import('./pages/ToolsIntegrationsAdminPage').then((m) => ({ default: m.ToolsIntegrationsAdminPage }))
);

/** Full-screen fallback for routes outside the app shell (login, auth callback, 404). */
function RouteFallback() {
  return <PageShellSkeleton />;
}

export function App() {
  return (
    <ErrorBoundary>
      <BrowserRouter>
        <Suspense fallback={<RouteFallback />}>
          <Routes>
            <Route path="/login" element={<Login />} />
            <Route path="/auth/callback" element={<AuthCallback />} />

            {/* Protected Application Routes */}
            <Route path="/app" element={<ProtectedRoute />}>
              <Route element={<AppLayout />}>
                <Route index element={<Navigate to="/app/dashboard" replace />} />
                <Route path="dashboard" element={<Dashboard />} />
                <Route path="repositories" element={<Repositories />} />
                <Route path="tasks" element={<Tasks />} />
                <Route path="tasks/new" element={<CreateTask />} />
                <Route path="tasks/:taskId" element={<TaskDetail />} />
                <Route path="tools" element={<ToolsIntegrationsAdminPage />} />

                {/* Dedicated Repository Workspace Studios */}
                <Route path="repositories/:id" element={<RepositoryStudioLayout />}>
                  <Route index element={<RepositoryDetail />} />
                  <Route path="chat" element={<RepositoryChat />} />
                  <Route path="explain" element={<RepositoryExplainStudio />} />
                  <Route path="bugs" element={<RepositoryBugStudio />} />
                  <Route path="investigations/:investigationId" element={<RepositoryInvestigation />} />
                  <Route path="tests" element={<RepositoryTestStudio />} />
                  <Route path="review" element={<RepositoryReviewStudio />} />
                  <Route path="tasks" element={<RepositoryTaskStudio />} />
                </Route>

                {/* Unknown /app/* paths: 404 inside the app shell, keeping navigation available */}
                <Route path="*" element={<NotFound embedded />} />
              </Route>
            </Route>

            {/* Root redirect */}
            <Route path="/" element={<Navigate to="/app/dashboard" replace />} />

            {/* Catch-all 404 */}
            <Route path="*" element={<NotFound />} />
          </Routes>
        </Suspense>
        <Suspense fallback={null}>
          <Toaster />
        </Suspense>
      </BrowserRouter>
    </ErrorBoundary>
  );
}

export default App;
