import React from 'react';
import ReactDOM from 'react-dom/client';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import App from './App.tsx';
import '@fontsource/ibm-plex-sans/400.css';
import '@fontsource/ibm-plex-sans/500.css';
import '@fontsource/ibm-plex-sans/600.css';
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

  const collectVitals = () => {
    void import('./lib/webVitals').then(({ startWebVitals }) => startWebVitals()).catch(() => {
      // A telemetry chunk failing to load must not interfere with rendering.
    });
  };
  if ('requestIdleCallback' in window) {
    window.requestIdleCallback(collectVitals, { timeout: 2000 });
  } else {
    setTimeout(collectVitals, 0);
  }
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
