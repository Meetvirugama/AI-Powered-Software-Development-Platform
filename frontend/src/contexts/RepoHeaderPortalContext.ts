import { createContext, useContext } from 'react';

/** Provides AppLayout's consolidated top-bar slot so repository chrome portals cleanly into one bar. */
export const RepoHeaderPortalContext = createContext<HTMLDivElement | null>(null);

export function useRepoHeaderPortal(): HTMLDivElement | null {
  return useContext(RepoHeaderPortalContext);
}
