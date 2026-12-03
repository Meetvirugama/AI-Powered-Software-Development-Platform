import { PlusCircle, ExternalLink } from 'lucide-react';
import { getGitHubAppInstallationUrl } from '../../lib/githubConfig';
import { SafeExternalLink } from './SafeExternalLink';
import { cn } from '../../lib/utils';

interface GitHubInstallButtonProps {
  variant?: 'primary' | 'secondary';
  label?: string;
  size?: 'sm' | 'md';
  className?: string;
}

export function GitHubInstallButton({
  variant = 'primary',
  label = 'Install / Manage GitHub App',
  size = 'sm',
  className = '',
}: GitHubInstallButtonProps) {
  const installUrl = getGitHubAppInstallationUrl();

  return (
    <SafeExternalLink
      href={installUrl}
      target="_blank"
      rel="noopener noreferrer"
      aria-label={label}
      className={cn(
        'inline-flex items-center justify-center gap-1.5 rounded-md font-medium whitespace-nowrap transition-[background-color,opacity,transform] duration-150',
        'hover:-translate-y-px active:translate-y-px active:scale-[0.985]',
        'focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring',
        size === 'sm' ? 'h-8 px-3 text-xs' : 'min-h-[40px] px-4 text-[13px]',
        variant === 'primary'
          ? 'bg-cta text-cta-foreground border border-cta hover:opacity-90'
          : 'bg-background text-foreground border border-border hover:bg-accent',
        className
      )}
    >
      <PlusCircle className={size === 'sm' ? 'h-3.5 w-3.5' : 'h-4 w-4'} />
      <span>{label}</span>
      <ExternalLink className="h-3 w-3 opacity-65" aria-hidden="true" />
    </SafeExternalLink>
  );
}

export default GitHubInstallButton;
