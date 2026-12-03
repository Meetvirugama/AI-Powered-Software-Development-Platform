import React from 'react';
import ReactDOM from 'react-dom/client';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import App from './App.tsx';
import '@fontsource-variable/inter';
import '@fontsource-variable/jetbrains-mono';
import './index.css';

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 60_000,
      gcTime: 5 * 60_000,
      refetchOnWindowFocus: false,
      retry: 1,
    },
  },
});

function renderApp() {
  ReactDOM.createRoot(document.getElementById('root')!).render(
    <React.StrictMode>
      <QueryClientProvider client={queryClient}>
        <App />
      </QueryClientProvider>
    </React.StrictMode>,
  );
}

if (import.meta.env.DEV && import.meta.env.VITE_ENABLE_MSW === 'true') {
  import('./lib/mswBootstrap.ts')
    .then(({ enableMocking }) => enableMocking())
    .catch((err) => {
      console.error('Error during MSW bootstrap:', err);
    })
    .finally(() => {
      renderApp();
    });
} else {
  renderApp();
}
