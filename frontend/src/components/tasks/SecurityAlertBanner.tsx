import { ShieldAlert, Lock } from 'lucide-react';
import type { TaskEvent } from '../../types/task';
import { Badge } from '../ui/Badge';
import { cn } from '../../lib/utils';

export interface SecurityAlertBannerProps {
  events?: TaskEvent[];
  className?: string;
}

const SECURITY_EVENT_TYPES = new Set([
  'SECURITY_POLICY_VIOLATION',
  'POLICY_VIOLATION',
  'COMMAND_BLOCKED',
  'SECRET_LEAK_DETECTED',
  'RESTRICTED_ACCESS',
  'RESOURCE_LIMIT_EXCEEDED',
  'EXECUTION_BLOCKED',
  'UNAUTHORIZED_OPERATION',
  'INVARIANT_VALIDATION_FAILED',
  'POST_VERIFICATION_MUTATION_DETECTED',
  'DISK_QUOTA_EXCEEDED',
]);

const SECRET_KEY_NAMES = [
  'refresh[_-]?(?:token|key)',
  'access[_-]?(?:token|key)',
  'auth(?:orization)?[_-]?(?:token|key|secret)',
  'client[_-]?(?:secret|key|token)',
  'secret[_-]?(?:key|token)',
  'private[_-]?(?:key|token|secret)',
  'api[_-]?(?:key|token|secret)',
  'password',
  'passwd',
  'pwd',
  'secret',
  'token',
].join('|');

const SECRET_KV_REGEX = new RegExp(
  `((?:["'](?:${SECRET_KEY_NAMES})["']|\\b(?:${SECRET_KEY_NAMES})\\b)\\s*[:=]\\s*)(?:(["'])((?:(?!\\2)[^\\\\]|\\\\.)*)\\2|([^\\s,;}\\]]+))`,
  'gi'
);

/**
 * Client-side credential sanitization applied as defense in depth.
 * Server-side redaction remains authoritative.
 */
// oxlint-disable-next-line react/only-export-components
export function sanitizeSecurityMessage(raw: unknown): string {
  if (raw === null || raw === undefined) {
    return 'Security policy enforcement blocked the requested operation.';
  }
  let msg = typeof raw === 'string' ? raw : typeof raw === 'object' ? JSON.stringify(raw) : String(raw);
  if (!msg.trim()) {
    return 'Security policy enforcement blocked the requested operation.';
  }

  // 1. Redact Authorization headers: Bearer, Basic (does not corrupt ordinary prose like 'token exfiltration')
  msg = msg.replace(/\b(bearer|basic)\s+[^\s,;]+/gi, (match) => {
    const scheme = match.split(/\s+/)[0];
    return `${scheme} [REDACTED_TOKEN]`;
  });

  // 2. Redact known token prefixes: GitHub tokens, OpenAI keys, AWS keys, Slack tokens
  msg = msg.replace(/\b(gh[pousr]_[a-zA-Z0-9]{30,255})\b/g, '[REDACTED_CREDENTIAL]');
  msg = msg.replace(/\b(sk-[a-zA-Z0-9]{20,})\b/g, '[REDACTED_CREDENTIAL]');
  msg = msg.replace(/\b(AKIA[0-9A-Z]{16})\b/g, '[REDACTED_CREDENTIAL]');
  msg = msg.replace(/\b(xox[baprs]-[0-9a-zA-Z-]{10,})\b/g, '[REDACTED_CREDENTIAL]');

  // 3. Redact compound & simple key-value and JSON-serialized secrets:
  // refresh_token, client_secret, secret_key, access_token, private_key, password, token, etc.
  msg = msg.replace(
    SECRET_KV_REGEX,
    (_match, prefix, quote) => {
      if (quote) {
        return `${prefix}${quote}[REDACTED]${quote}`;
      }
      return `${prefix}[REDACTED]`;
    }
  );

  // 4. Redact connection URIs containing credentials
  msg = msg.replace(/([a-zA-Z][a-zA-Z0-9+.-]*:\/\/[^:]+:)[^@]+(@[^\s]+)/g, '$1[REDACTED]$2');

  return msg;
}

export function SecurityAlertBanner({ events = [], className }: SecurityAlertBannerProps) {
  if (!Array.isArray(events) || events.length === 0) {
    return null;
  }

  const securityEvents = events.filter(
    (e) => e && typeof e === 'object' && e.event_type && SECURITY_EVENT_TYPES.has(e.event_type)
  );

  if (securityEvents.length === 0) {
    return null;
  }

  const latest = securityEvents[securityEvents.length - 1];

  // Prefer backend-provided sanitized messages if available
  const backendSanitized =
    (latest as any).sanitized_message ||
    (latest.details as any)?.sanitized_message ||
    (latest.details as any)?.sanitized_description;

  const rawDescription = backendSanitized || latest.description || latest.summary || '';
  const sanitized = sanitizeSecurityMessage(rawDescription);
  const eventTypeLabel = latest.event_type ? latest.event_type.replace(/_/g, ' ') : 'SECURITY ALERT';

  return (
    <div
      role="alert"
      data-testid="security-alert-banner"
      className={cn(
        'rounded-lg border border-rose-500/30 border-l-[3px] border-l-rose-600 bg-rose-500/[0.06] p-4 text-xs space-y-2.5',
        className
      )}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2 font-semibold text-rose-800 dark:text-rose-300">
          <ShieldAlert className="h-4 w-4 shrink-0 text-rose-700 dark:text-rose-400" aria-hidden="true" />
          <span>Security Policy Enforcement Blocked Operation</span>
        </div>
        <Badge tone="danger">{eventTypeLabel}</Badge>
      </div>

      <p className="text-rose-900 dark:text-rose-200 leading-relaxed font-mono text-[11px] bg-background/70 px-3 py-2 rounded-md border border-rose-500/20 whitespace-pre-wrap break-all">
        {sanitized}
      </p>

      <div className="flex items-center gap-3 text-[11px] text-rose-800/80 dark:text-rose-300/80 flex-wrap">
        <span className="inline-flex items-center gap-1 font-medium">
          <Lock className="h-3 w-3" aria-hidden="true" /> Sandbox Isolation Active
        </span>
        <span aria-hidden="true">·</span>
        <span>
          Prohibited actions are blocked and audited per system security baseline. Client-side sanitization applied as defense in depth.
        </span>
      </div>
    </div>
  );
}
