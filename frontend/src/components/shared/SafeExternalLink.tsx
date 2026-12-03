import type { AnchorHTMLAttributes, ReactNode } from 'react';
import { getSafeExternalUrl } from '../../lib/safeUrl';

interface SafeExternalLinkProps extends Omit<AnchorHTMLAttributes<HTMLAnchorElement>, 'href'> {
  href?: string | null;
  children?: ReactNode;
}

/**
 * An external link whose target comes from data (API responses, config).
 * Renders nothing unless the URL passes getSafeExternalUrl, and always opens in a new tab
 * without giving the new page access to this one.
 */
export function SafeExternalLink({ href, children, ...rest }: SafeExternalLinkProps) {
  const safeHref = getSafeExternalUrl(href);
  if (!safeHref) return null;
  return (
    <a {...rest} href={safeHref} target="_blank" rel="noopener noreferrer">
      {children}
    </a>
  );
}
