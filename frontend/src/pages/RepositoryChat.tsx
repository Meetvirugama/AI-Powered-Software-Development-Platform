import { useParams, Link, useSearchParams } from 'react-router-dom';
import { memo, useRef, useEffect, useState, useCallback, type KeyboardEvent } from 'react';
import { useRepository } from '../hooks/useRepositories';
import { useRepositoryChat } from '../hooks/useRepositoryChat';
import { LoadingSpinner } from '../components/shared/LoadingSpinner';
import { ChatTranscriptSkeleton } from '../components/shared/Skeletons';
import { cn } from '../lib/utils';
import { WindowedRow } from '../components/shared/WindowedRow';
import {
  ArrowLeft,
  Send,
  Bot,
  User,
  FileCode,
  MessageSquare,
  RefreshCw,
  Trash2,
  Copy,
  Check,
  ExternalLink,
  Layers,
  X,
  Sparkles,
  Wrench,
  ChevronDown,
  ChevronRight,
  History,
  Plus,
  Pencil,
} from 'lucide-react';
import type {
  ChatMessage,
  ChatSource,
  ChatConfidence,
  AgentMetadata,
  ChatMode,
  ChatConversationSummary,
  ChatStreamStage,
} from '../types/api';

// ---------------------------------------------------------------------------
// Page
// ---------------------------------------------------------------------------

/**
 * Render chat for the route's repository, with cited sources linked to explorer
 * files and line ranges. A nonempty `file` query parameter prefills and focuses
 * the composer on arrival or change; removing it leaves the draft unchanged.
 */
export function RepositoryChat() {
  const { id } = useParams<{ id: string }>();
  const [searchParams] = useSearchParams();

  // Repository metadata — reuses the existing query, no new API call.
  const { data: repo, isLoading: repoLoading } = useRepository(id);

  // Chat state — streamed answers, with conversations saved on the server.
  const {
    messages,
    isPending,
    error,
    mode,
    setMode,
    sendMessage,
    clearConversation,
    conversations,
    activeConversationId,
    isLoadingHistory,
    selectConversation,
    deleteConversation,
    renameConversation,
    isUpdatingConversations,
  } = useRepositoryChat(id);

  const fileParam = searchParams.get('file');
  const promptParam = searchParams.get('prompt');

  const fileQuestion = fileParam ? `Can you explain the structure and logic of \`${fileParam}\`?` : '';
  const initialDraft = promptParam && fileParam ? `${fileParam}\n\n${promptParam}` : promptParam || fileQuestion;
  const [draft, setDraft] = useState(initialDraft);
  const [previousDraft, setPreviousDraft] = useState(initialDraft);
  if (initialDraft !== previousDraft) {
    setPreviousDraft(initialDraft);
    if (initialDraft) setDraft(initialDraft);
  }

  const [activeSource, setActiveSource] = useState<ChatSource | null>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const bottomRef = useRef<HTMLDivElement>(null);
  const scrollContainerRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (promptParam || fileParam) {
      textareaRef.current?.focus();
    }
  }, [promptParam, fileParam]);



  // Auto-scroll: always scroll to bottom when a new message is ADDED to the list
  const prevMessageCountRef = useRef(0);
  useEffect(() => {
    const container = scrollContainerRef.current;
    if (!container) return;

    const messageCount = messages.length;
    const isNewMessage = messageCount > prevMessageCountRef.current;
    prevMessageCountRef.current = messageCount;

    if (isNewMessage) {
      bottomRef.current?.scrollIntoView?.({ behavior: 'smooth' });
      return;
    }

    const { scrollTop, scrollHeight, clientHeight } = container;
    const distanceFromBottom = scrollHeight - scrollTop - clientHeight;
    if (distanceFromBottom <= 150) {
      bottomRef.current?.scrollIntoView?.({ behavior: 'smooth' });
    }
  }, [messages]);

  // Auto-resize the textarea as the user types.
  useEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = 'auto';
    el.style.height = `${Math.min(el.scrollHeight, 180)}px`;
  }, [draft]);

  useEffect(() => {
    if (!activeSource) return;
    const handleKeyDown = (e: globalThis.KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        setActiveSource(null);
      }
    };
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [activeSource]);

  const handleSend = useCallback(() => {
    const trimmed = draft.trim();
    if (!trimmed || isPending) return;
    sendMessage(trimmed);
    setDraft('');
    if (textareaRef.current) textareaRef.current.style.height = 'auto';
  }, [draft, isPending, sendMessage]);

  const handleKeyDown = useCallback(
    (e: KeyboardEvent<HTMLTextAreaElement>) => {
      if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
        e.preventDefault();
        handleSend();
      }
    },
    [handleSend],
  );

  const repoName = repo?.full_name ?? repo?.name ?? id ?? 'Repository';

  // Gather all sources across conversation for reference
  const allSources = messages
    .filter((m) => m.role === 'assistant')
    .flatMap((m) => m.sources ?? []);

  return (
    <div className="flex flex-col h-full w-full bg-background overflow-hidden relative">
      {/* ---------------------------------------------------------------- */}
      {/* Header                                                            */}
      {/* ---------------------------------------------------------------- */}
      <header className="flex-shrink-0 bg-card border-b border-border px-4 py-3 flex items-center gap-3 min-w-0">
        <Link
          to={`/app/repositories/${id}`}
          className="inline-flex items-center gap-1.5 text-xs text-muted-foreground hover:text-foreground transition-colors shrink-0 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring rounded px-2 py-1 hover:bg-accent"
          aria-label="Back to Repository Explorer"
        >
          <ArrowLeft className="h-3.5 w-3.5" />
          <span className="hidden sm:inline">Explorer</span>
        </Link>

        <div className="h-4 w-px bg-border shrink-0" aria-hidden="true" />

        <div className="flex items-center gap-2 min-w-0">
          <div className="flex h-6 w-6 items-center justify-center rounded-md bg-primary/10 text-primary shrink-0">
            <Bot className="h-3.5 w-3.5" aria-hidden="true" />
          </div>
          <div className="min-w-0">
            {repoLoading ? (
              <div className="h-4 w-36 bg-muted animate-pulse rounded" />
            ) : (
              <h1 className="text-sm font-semibold text-foreground truncate">
                {repoName}
              </h1>
            )}
            <p className="text-[10px] text-muted-foreground font-mono">Grounded Code Conversation</p>
          </div>
        </div>

        <div className="ml-auto flex items-center gap-2 shrink-0">
          {/* Mode Selector */}
          <div
            className="flex items-center gap-0.5 bg-muted/60 p-0.5 rounded-md border border-border text-xs"
            role="group"
            aria-label="Chat Mode"
          >
            <button
              type="button"
              onClick={() => setMode('normal')}
              className={cn(
                'px-2.5 py-1 rounded-sm font-medium transition-all text-xs cursor-pointer',
                mode === 'normal'
                  ? 'bg-background text-foreground font-semibold'
                  : 'text-muted-foreground hover:text-foreground',
              )}
              aria-pressed={mode === 'normal'}
            >
              Normal Chat
            </button>
            <button
              type="button"
              onClick={() => setMode('agentic')}
              className={cn(
                'flex items-center gap-1.5 px-2.5 py-1 rounded-sm font-medium transition-all text-xs cursor-pointer',
                mode === 'agentic'
                  ? 'bg-cta text-cta-foreground font-semibold'
                  : 'text-muted-foreground hover:text-foreground',
              )}
              aria-pressed={mode === 'agentic'}
              title="Autonomous repository investigation with code search, symbol lookup, and caller graphs"
            >
              <Sparkles className="h-3 w-3" aria-hidden="true" />
              <span>Agentic Chat</span>
            </button>
          </div>

          {allSources.length > 0 && (
            <button
              onClick={() => setActiveSource(allSources[0])}
              className="inline-flex items-center gap-1.5 text-xs text-muted-foreground hover:text-foreground transition-colors px-2 py-1 rounded border border-border hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              title="Inspect cited sources"
            >
              <Layers className="h-3.5 w-3.5 text-primary" />
              <span className="hidden sm:inline">Evidence ({allSources.length})</span>
            </button>
          )}

          {(conversations.length > 0 || isUpdatingConversations) && (
            <ConversationMenu
              conversations={conversations}
              activeId={activeConversationId}
              onSelect={selectConversation}
              onDelete={deleteConversation}
              onRename={renameConversation}
              updating={isUpdatingConversations}
            />
          )}

          {messages.length > 0 && (
            <button
              onClick={clearConversation}
              className="inline-flex items-center gap-1.5 text-xs text-muted-foreground hover:text-foreground transition-colors px-2 py-1 rounded hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              aria-label="Start a new conversation"
              title="Start a new conversation (this one stays in History)"
            >
              <Plus className="h-3.5 w-3.5" />
              <span className="hidden sm:inline">New chat</span>
            </button>
          )}
        </div>
      </header>

      {/* ---------------------------------------------------------------- */}
      {/* Accessibility: polite announcement for completed assistant messages */}
      {/* This is separate from the message list so it only announces once   */}
      {/* per completed message, not on every streaming chunk.               */}
      {/* ---------------------------------------------------------------- */}
      <div aria-live="polite" aria-atomic="true" className="sr-only">
        {(() => {
          const last = [...messages].reverse().find(
            (m) => m.role === 'assistant' && !m.isStreaming && m.content,
          );
          return last ? 'Assistant responded.' : '';
        })()}
      </div>

      {/* Messages area */}
      <div
        ref={scrollContainerRef}
        className="flex-1 overflow-y-auto px-4 py-6"
        role="log"
        aria-live="off"
        aria-label="Chat conversation"
      >
        <div className="max-w-3xl mx-auto w-full space-y-6 h-full">
        {isLoadingHistory && messages.length === 0 ? (
          <ChatTranscriptSkeleton />
        ) : messages.length === 0 && !isPending ? (
          <EmptyState
            repoName={repoName}
            repoLoading={repoLoading}
            onSelectPrompt={(prompt) => {
              setDraft(prompt);
              textareaRef.current?.focus();
            }}
          />
        ) : (
          <>
            {messages.map((msg, index) => (
              <WindowedRow
                key={msg.id}
                enabled={messages.length > 50}
                estimatedHeight={msg.role === 'assistant' ? 160 : 64}
                keepMounted={index >= messages.length - 8 || msg.isStreaming}
              >
                {() => <MessageBubble message={msg} onSelectSource={setActiveSource} />}
              </WindowedRow>
            ))}

            {/* Inline error beneath the last message */}
            {error && !isPending && (
              <AssistantError
                message={error}
                onRetry={() => {
                  const lastUser = [...messages]
                    .reverse()
                    .find((m) => m.role === 'user');
                  if (lastUser) sendMessage(lastUser.content);
                }}
              />
            )}

            {isPending && !messages.some((m) => m.role === 'assistant' && m.isStreaming) && (
              <TypingIndicator mode={mode} />
            )}
          </>
        )}

        {/* Sentinel element for auto-scroll */}
        <div ref={bottomRef} aria-hidden="true" />
        </div>
      </div>

      {/* Evidence Side Drawer / Inspector */}
      {activeSource && (
        <div
          role="dialog"
          aria-modal="true"
          aria-label="Cited Evidence"
          className="absolute right-0 top-14 bottom-0 w-full sm:w-96 bg-card border-l border-border z-30 flex flex-col"
        >
          <div className="flex items-center justify-between px-4 py-3 border-b border-border">
            <div className="flex items-center gap-2">
              <Layers className="h-4 w-4 text-primary" />
              <h3 className="text-xs font-semibold uppercase tracking-wider text-foreground">Cited Evidence</h3>
            </div>
            <button
              onClick={() => setActiveSource(null)}
              className="p-1 rounded text-muted-foreground hover:text-foreground hover:bg-accent transition-colors"
              aria-label="Close evidence panel"
            >
              <X className="h-4 w-4" />
            </button>
          </div>

          <div className="p-4 flex-1 overflow-y-auto space-y-4">
            <div className="space-y-1">
              <span className="text-[10px] text-muted-foreground uppercase font-mono">File Path</span>
              <p className="font-mono text-xs text-foreground bg-muted p-2 rounded border border-border break-all">
                {activeSource.file}
              </p>
            </div>

            <div className="grid grid-cols-2 gap-2 text-xs">
              <div className="space-y-1">
                <span className="text-[10px] text-muted-foreground uppercase font-mono">Lines</span>
                <p className="font-mono text-foreground font-semibold">
                  {activeSource.start_line} – {activeSource.end_line}
                </p>
              </div>
              {activeSource.symbol && (
                <div className="space-y-1">
                  <span className="text-[10px] text-muted-foreground uppercase font-mono">Symbol</span>
                  <p className="font-mono text-primary truncate" title={activeSource.symbol}>
                    {activeSource.symbol}
                  </p>
                </div>
              )}
            </div>

            <div className="pt-3 border-t border-border">
              <Link
                to={`/app/repositories/${id}?file=${encodeURIComponent(activeSource.file)}&start=${activeSource.start_line}&end=${activeSource.end_line}${activeSource.symbol ? `&symbol=${encodeURIComponent(activeSource.symbol)}` : ''}`}
                className="w-full inline-flex items-center justify-center gap-2 px-3 py-2 text-xs font-medium rounded-lg bg-primary text-primary-foreground hover:bg-primary/90 transition-colors"
              >
                <ExternalLink className="h-3.5 w-3.5" />
                View in Repository Explorer
              </Link>
            </div>
          </div>
        </div>
      )}

      {/* Composer */}
      <div className="flex-shrink-0 bg-card/80 backdrop-blur-sm border-t border-border px-4 py-3">
        <div className="max-w-3xl mx-auto flex items-end gap-2.5">
          <div className="flex-1 relative">
            <label htmlFor="chat-input" className="sr-only">
              Ask a question about {repoName}
            </label>
            <textarea
              id="chat-input"
              ref={textareaRef}
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
              onKeyDown={handleKeyDown}
              placeholder={`Ask a question about ${repo?.name ?? 'this repository'}…`}
              rows={1}
              disabled={isPending}
              className={cn(
                'w-full resize-none rounded-lg border border-border bg-background px-3 py-2.5 text-sm text-foreground placeholder:text-muted-foreground',
                'focus:outline-none focus-visible:ring-2 focus-visible:ring-ring',
                'disabled:opacity-50 disabled:cursor-not-allowed',
                'leading-relaxed overflow-hidden',
              )}
              aria-label={`Ask a question about ${repoName}`}
              aria-describedby="chat-hint"
            />
            <p id="chat-hint" className="sr-only">
              Press Enter to send, Shift+Enter for a new line.
            </p>
          </div>

          <button
            onClick={handleSend}
            disabled={!draft.trim() || isPending}
            className={cn(
              'inline-flex items-center justify-center gap-2 rounded-lg px-4 py-2.5 text-sm font-medium transition-colors shrink-0',
              'bg-primary text-primary-foreground',
              'hover:bg-primary/90',
              'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
              'disabled:pointer-events-none disabled:opacity-50',
            )}
            aria-label="Send message"
          >
            {isPending ? (
              <LoadingSpinner size="sm" label="Sending…" />
            ) : (
              <Send className="h-4 w-4" aria-hidden="true" />
            )}
            <span className="hidden sm:inline">Send</span>
          </button>
        </div>

        <p className="text-center text-xs text-muted-foreground mt-2 select-none">
          Enter to send · Shift+Enter for new line
        </p>
      </div>
    </div>
  );
}

// ---------------------------------------------------------------------------
// EmptyState
// ---------------------------------------------------------------------------

const CHAT_STARTER_PROMPTS = [
  'Summarize the overall architecture of this repository',
  'Where are the main entry points and API routes defined?',
  'How does authentication and session management work here?',
];

function EmptyState({
  repoName,
  repoLoading,
  onSelectPrompt,
}: {
  repoName: string;
  repoLoading: boolean;
  onSelectPrompt?: (prompt: string) => void;
}) {
  return (
    <div className="flex flex-col items-center justify-center h-full min-h-[40vh] text-center gap-5 select-none px-4">
      <div className="flex h-11 w-11 items-center justify-center rounded-xl bg-muted border border-border text-foreground">
        <MessageSquare className="h-5 w-5" aria-hidden="true" />
      </div>
      <div className="space-y-1.5">
        <h2 className="text-base font-semibold text-foreground">
          {repoLoading ? (
            <span className="inline-block h-5 w-48 bg-muted animate-pulse rounded" />
          ) : (
            `Ask about ${repoName}`
          )}
        </h2>
        <p className="text-xs text-muted-foreground max-w-sm">
          Ask questions about code, architecture, authentication, dependencies,
          or symbols. Answers are grounded in the indexed source files.
        </p>
      </div>
      {onSelectPrompt && (
        <div className="flex flex-wrap items-center justify-center gap-2 max-w-lg">
          {CHAT_STARTER_PROMPTS.map((prompt) => (
            <button
              key={prompt}
              type="button"
              onClick={() => onSelectPrompt(prompt)}
              className="px-3 py-1.5 rounded-lg border border-border bg-card hover:bg-accent text-xs text-muted-foreground hover:text-foreground transition-colors cursor-pointer text-left"
            >
              {prompt}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------
// MessageBubble — renders a single user or assistant message
// ---------------------------------------------------------------------------

const MessageBubble = memo(function MessageBubble({
  message,
  onSelectSource,
}: {
  message: ChatMessage;
  onSelectSource?: (src: ChatSource) => void;
}) {
  const isUser = message.role === 'user';

  return (
    <div
      className={cn(
        'flex items-start gap-3',
        isUser ? 'flex-row-reverse' : 'flex-row',
      )}
    >
      {/* Avatar */}
      <div
        className={cn(
          'flex h-7 w-7 shrink-0 items-center justify-center rounded-full border',
          isUser
            ? 'bg-primary text-primary-foreground border-primary'
            : 'bg-muted text-muted-foreground border-border',
        )}
        aria-hidden="true"
      >
        {isUser ? (
          <User className="h-3.5 w-3.5" />
        ) : (
          <Bot className="h-3.5 w-3.5" />
        )}
      </div>

      {/* Bubble */}
      <div
        className={cn(
          'flex flex-col gap-2 min-w-0 max-w-[85%] sm:max-w-[75%]',
          isUser ? 'items-end' : 'items-start',
        )}
      >
        <div
          className={cn(
            'rounded-lg px-4 py-2.5 text-sm leading-relaxed',
            isUser
              ? 'bg-cta text-cta-foreground rounded-tr-xs'
              : 'ci-card-surface text-foreground rounded-tl-xs',
          )}
        >
          {message.content ? (
            <MessageContent content={message.content} />
          ) : (
            <span className="text-muted-foreground/60 text-xs italic">
              {stageLabel(message.streamStage, message.mode)}
            </span>
          )}
          {message.isStreaming && (
            <span
              className="inline-block ml-0.5 w-0.5 h-4 align-text-bottom bg-current opacity-70 animate-[blink_1s_step-end_infinite]"
              aria-hidden="true"
            />
          )}
        </div>

        {/* Timestamp */}
        {!message.isStreaming && (
          <time
            dateTime={message.timestamp}
            className="text-[11px] text-muted-foreground px-1 font-mono"
          >
            {new Date(message.timestamp).toLocaleTimeString([], {
              hour: '2-digit',
              minute: '2-digit',
            })}
          </time>
        )}

        {/* Agentic Execution Metadata */}
        {!isUser && !message.isStreaming && message.agentMetadata && (
          <AgentMetadataBadge metadata={message.agentMetadata} />
        )}

        {/* Confidence badge */}
        {!isUser && !message.isStreaming && message.confidence && (
          <ConfidenceBadge confidence={message.confidence} />
        )}

        {/* Sources */}
        {!isUser && !message.isStreaming && message.sources && message.sources.length > 0 && (
          <SourceList sources={message.sources} onSelectSource={onSelectSource} />
        )}
      </div>
    </div>
  );
});

const STAGE_LABELS: Record<ChatStreamStage, string> = {
  retrieving: 'Searching the repository…',
  generating: 'Writing the answer…',
  grounding: 'Checking citations…',
  investigating: 'Investigating repository code…',
};

function stageLabel(stage: ChatStreamStage | null | undefined, mode?: ChatMode): string {
  if (stage && STAGE_LABELS[stage]) return STAGE_LABELS[stage];
  return mode === 'agentic' ? 'Investigating repository code…' : 'Thinking…';
}

// ---------------------------------------------------------------------------
// ConversationMenu — saved conversations (server-side history)
// ---------------------------------------------------------------------------

function ConversationMenu({
  conversations,
  activeId,
  onSelect,
  onDelete,
  onRename,
  updating,
}: {
  conversations: ChatConversationSummary[];
  activeId: string | null;
  onSelect: (id: string) => void;
  onDelete: (id: string) => void;
  onRename: (id: string, title: string) => void;
  updating: boolean;
}) {
  const [open, setOpen] = useState(false);
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null);
  const [renaming, setRenaming] = useState<{ id: string; title: string } | null>(null);
  const menuRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    const onPointer = (e: MouseEvent) => {
      if (menuRef.current && !menuRef.current.contains(e.target as Node)) {
        setOpen(false);
        setConfirmDeleteId(null);
        setRenaming(null);
      }
    };
    const onKey = (e: globalThis.KeyboardEvent) => {
      if (e.key === 'Escape') {
        setOpen(false);
        setConfirmDeleteId(null);
        setRenaming(null);
      }
    };
    document.addEventListener('mousedown', onPointer);
    window.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('mousedown', onPointer);
      window.removeEventListener('keydown', onKey);
    };
  }, [open]);

  return (
    <div className="relative" ref={menuRef}>
      <button
        type="button"
        onClick={() => {
          setOpen((v) => !v);
          setConfirmDeleteId(null);
          setRenaming(null);
        }}
        aria-haspopup="menu"
        aria-expanded={open}
        className="inline-flex items-center gap-1.5 text-xs text-muted-foreground hover:text-foreground transition-colors px-2 py-1 rounded border border-border hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring cursor-pointer"
        title="Saved conversations"
      >
        <History className="h-3.5 w-3.5" />
        <span className="hidden sm:inline">History ({conversations.length})</span>
      </button>
      {open && (
        <div
          role="menu"
          className="absolute right-0 top-full mt-1 w-72 max-h-80 overflow-y-auto rounded-lg border border-border bg-popover text-popover-foreground shadow-xl z-40 p-1"
        >
          {conversations.map((conv) => {
            if (renaming?.id === conv.id) {
              return (
                <form key={conv.id} className="flex gap-1 p-2 text-xs" onSubmit={(event) => {
                  event.preventDefault();
                  const title = renaming.title.trim();
                  if (!title) return;
                  onRename(conv.id, title);
                  setRenaming(null);
                }}>
                  <input
                    aria-label="Conversation title"
                    className="min-w-0 flex-1 rounded border border-border bg-background px-2"
                    value={renaming.title}
                    maxLength={255}
                    onChange={(event) => setRenaming({ id: conv.id, title: event.target.value })}
                  />
                  <button type="submit" disabled={!renaming.title.trim() || updating}>Save</button>
                  <button type="button" onClick={() => setRenaming(null)}>Cancel</button>
                </form>
              );
            }
            const isConfirming = confirmDeleteId === conv.id;
            return (
              <div
                key={conv.id}
                className={cn(
                  'group flex items-center gap-2 rounded-md px-2 py-1.5 text-xs',
                  conv.id === activeId ? 'bg-accent text-foreground' : 'hover:bg-accent/60 text-foreground',
                )}
              >
                <button
                  type="button"
                  role="menuitem"
                  onClick={() => {
                    onSelect(conv.id);
                    setOpen(false);
                    setConfirmDeleteId(null);
                  }}
                  className="flex-1 min-w-0 text-left cursor-pointer"
                >
                  <div className="truncate font-medium">{conv.title}</div>
                  <div className="text-[10px] text-muted-foreground">
                    {conv.message_count} messages
                    {conv.updated_at ? ` · ${new Date(conv.updated_at).toLocaleDateString()}` : ''}
                  </div>
                </button>
                {isConfirming ? (
                  <div className="flex items-center gap-1 shrink-0">
                    <button
                      type="button"
                      onClick={() => {
                        onDelete(conv.id);
                        setConfirmDeleteId(null);
                      }}
                      className="px-1.5 py-0.5 rounded bg-destructive text-destructive-foreground text-[10px] font-medium hover:bg-destructive/90 cursor-pointer"
                      aria-label={`Confirm delete ${conv.title}`}
                    >
                      Delete
                    </button>
                    <button
                      type="button"
                      onClick={() => setConfirmDeleteId(null)}
                      className="px-1.5 py-0.5 rounded border border-border text-[10px] text-muted-foreground hover:text-foreground cursor-pointer"
                      aria-label="Cancel delete"
                    >
                      Cancel
                    </button>
                  </div>
                ) : (
                  <div className="flex shrink-0">
                    <button
                      type="button"
                      disabled={updating}
                      onClick={() => setRenaming({ id: conv.id, title: conv.title })}
                      className="p-1 rounded text-muted-foreground opacity-0 group-hover:opacity-100 focus:opacity-100 hover:text-foreground cursor-pointer"
                      aria-label={`Rename conversation ${conv.title}`}
                    >
                      <Pencil className="h-3 w-3" />
                    </button>
                    <button
                    type="button"
                    disabled={updating}
                    onClick={() => setConfirmDeleteId(conv.id)}
                    className="p-1 rounded text-muted-foreground opacity-0 group-hover:opacity-100 focus:opacity-100 hover:text-destructive cursor-pointer"
                    aria-label={`Delete conversation ${conv.title}`}
                  >
                    <Trash2 className="h-3 w-3" />
                    </button>
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------
// MessageContent — renders markdown paragraphs and CodeBlock with Copy
// ---------------------------------------------------------------------------

function MessageContent({ content }: { content: string }) {
  const segments = content.split(/(```[\s\S]*?```)/g);

  return (
    <div className="space-y-2 whitespace-pre-wrap break-words">
      {segments.map((seg, i) => {
        if (seg.startsWith('```') && seg.endsWith('```')) {
          const inner = seg.slice(3, -3);
          const newline = inner.indexOf('\n');
          const code = newline !== -1 ? inner.slice(newline + 1) : inner;
          return <CodeBlock key={i} code={code} />;
        }
        const parts = seg.split(/(`[^`]+`)/g);
        return (
          <span key={i}>
            {parts.map((part, j) =>
              part.startsWith('`') && part.endsWith('`') ? (
                <code
                  key={j}
                  className="rounded bg-muted/80 border border-border px-1.5 py-0.5 font-mono text-xs text-primary"
                >
                  {part.slice(1, -1)}
                </code>
              ) : (
                <span key={j}>{part}</span>
              ),
            )}
          </span>
        );
      })}
    </div>
  );
}

/** Render code with a copy action and temporary success or failure feedback. */
function CodeBlock({ code }: { code: string }) {
  const [copied, setCopied] = useState(false);
  const [copyFailed, setCopyFailed] = useState(false);
  const timeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => {
    return () => {
      if (timeoutRef.current) clearTimeout(timeoutRef.current);
    };
  }, []);

  /** Copy the code, catching clipboard failures and showing feedback in the button. */
  const handleCopy = async () => {
    if (timeoutRef.current) clearTimeout(timeoutRef.current);
    try {
      await navigator.clipboard.writeText(code);
      setCopied(true);
      setCopyFailed(false);
      timeoutRef.current = setTimeout(() => setCopied(false), 2000);
    } catch {
      setCopyFailed(true);
      timeoutRef.current = setTimeout(() => setCopyFailed(false), 2500);
    }
  };

  return (
    <div className="relative group rounded-lg border border-border bg-background/95 overflow-hidden my-2.5">
      <div className="flex items-center justify-between px-3 py-1.5 bg-muted/40 border-b border-border text-[11px] font-mono text-muted-foreground">
        <span>source code</span>
        <button
          onClick={handleCopy}
          className="inline-flex items-center gap-1 hover:text-foreground transition-colors px-1.5 py-0.5 rounded hover:bg-background/80"
          title="Copy code"
        >
          {copied ? (
            <>
              <Check className="h-3 w-3 text-emerald-600 dark:text-emerald-400" />
              <span className="text-emerald-600 dark:text-emerald-400">Copied</span>
            </>
          ) : copyFailed ? (
            <>
              <X className="h-3 w-3 text-destructive" />
              <span className="text-destructive">Failed to copy</span>
            </>
          ) : (
            <>
              <Copy className="h-3 w-3" />
              <span>Copy</span>
            </>
          )}
        </button>
      </div>
      <pre className="overflow-x-auto p-3 text-xs font-mono text-foreground leading-relaxed">
        <code>{code}</code>
      </pre>
    </div>
  );
}


// ---------------------------------------------------------------------------
// ConfidenceBadge — shows backend-provided confidence
// ---------------------------------------------------------------------------

const confidenceConfig: Record<ChatConfidence, { label: string; className: string }> = {
  high:   { label: 'High confidence',   className: 'bg-emerald-500/10 text-emerald-700 dark:text-emerald-400 border-emerald-500/25' },
  medium: { label: 'Medium confidence', className: 'bg-amber-500/10  text-amber-700 dark:text-amber-400  border-amber-500/25'  },
  low:    { label: 'Low confidence',    className: 'bg-muted         text-muted-foreground border-border'   },
};

function ConfidenceBadge({ confidence }: { confidence: ChatConfidence }) {
  const { label, className } = confidenceConfig[confidence];
  return (
    <span
      className={`inline-flex items-center rounded-full border px-2 py-0.5 text-[10px] font-mono font-medium ${className}`}
      title={`Answer confidence: ${confidence}`}
      aria-label={label}
    >
      {label}
    </span>
  );
}

// ---------------------------------------------------------------------------
// SourceList — renders cited repository sources with click-to-inspect
// ---------------------------------------------------------------------------

function SourceList({
  sources,
  onSelectSource,
}: {
  sources: ChatSource[];
  onSelectSource?: (src: ChatSource) => void;
}) {
  return (
    <div className="w-full space-y-1.5">
      <p className="text-[11px] font-medium text-muted-foreground px-1 uppercase font-mono tracking-wider">
        Cited Sources
      </p>
      <ul className="space-y-1.5" aria-label="Referenced sources">
        {sources.map((src, i) => (
          <li key={i}>
            <button
              onClick={() => onSelectSource?.(src)}
              className="w-full text-left rounded-lg border border-border bg-card/80 hover:bg-accent/60 transition-colors px-3 py-2 text-xs space-y-1 group focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              <div className="flex items-center justify-between gap-2 min-w-0">
                <div className="flex items-center gap-1.5 min-w-0">
                  <FileCode
                    className="h-3.5 w-3.5 text-primary shrink-0"
                    aria-hidden="true"
                  />
                  <span className="font-mono text-foreground font-medium group-hover:text-primary transition-colors truncate">
                    {src.file}
                  </span>
                </div>
                <ExternalLink className="h-3 w-3 text-muted-foreground opacity-0 group-hover:opacity-100 transition-opacity shrink-0" />
              </div>
              <div className="flex items-center gap-2 text-[11px] text-muted-foreground font-mono pl-5">
                <span>Lines {src.start_line}{src.end_line !== src.start_line ? `–${src.end_line}` : ''}</span>
                {src.symbol && (
                  <>
                    <span>·</span>
                    <span className="text-primary truncate">{src.symbol}</span>
                  </>
                )}
              </div>
            </button>
          </li>
        ))}
      </ul>
    </div>
  );
}

// ---------------------------------------------------------------------------
// AgentMetadataBadge — shows compact agentic metrics and tool usage
// ---------------------------------------------------------------------------

function AgentMetadataBadge({ metadata }: { metadata: AgentMetadata }) {
  const [expanded, setExpanded] = useState(false);
  const toolCount = metadata.tool_calls ?? metadata.tools_called ?? 0;
  const durationMs = metadata.execution_time_ms ?? metadata.duration_ms;
  const durationSec = durationMs ? (durationMs / 1000).toFixed(1) : null;
  const tools = metadata.tool_summary ?? [];

  return (
    <div className="w-full text-xs space-y-1.5 pt-0.5">
      <div className="flex flex-wrap items-center gap-1.5 font-mono text-[11px]">
        <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full bg-primary/10 text-primary border border-primary/20 font-medium">
          <Sparkles className="h-3 w-3" />
          Agentic mode
        </span>
        <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full bg-muted text-muted-foreground border border-border">
          <Wrench className="h-3 w-3" />
          {toolCount} {toolCount === 1 ? 'tool call' : 'tool calls'}
        </span>
        {durationSec && (
          <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full bg-muted text-muted-foreground border border-border">
            {durationSec}s
          </span>
        )}
        {tools.length > 0 && (
          <button
            type="button"
            onClick={() => setExpanded(!expanded)}
            className="inline-flex items-center gap-1 text-[11px] text-muted-foreground hover:text-foreground transition-colors ml-1 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring rounded px-1"
            aria-expanded={expanded}
          >
            {expanded ? <ChevronDown className="h-3 w-3" /> : <ChevronRight className="h-3 w-3" />}
            <span>{expanded ? 'Hide tools' : 'View tools'}</span>
          </button>
        )}
      </div>

      {expanded && tools.length > 0 && (
        <ul className="rounded-lg border border-border bg-muted/40 p-2 space-y-1 font-mono text-[11px] max-h-40 overflow-y-auto">
          {tools.map((t, i) => {
            const inputObj = (t.input || {}) as Record<string, unknown>;
            const detail =
              inputObj.path || inputObj.file_path
                ? String(inputObj.path || inputObj.file_path)
                : inputObj.query
                ? `query: "${String(inputObj.query)}"`
                : inputObj.name || inputObj.symbol
                ? `symbol: ${String(inputObj.name || inputObj.symbol)}`
                : JSON.stringify(inputObj);
            const toolName = t.tool || t.name || 'tool';
            return (
              <li key={i} className="flex items-center justify-between text-muted-foreground gap-2">
                <span className="text-foreground font-semibold shrink-0">{String(toolName)}</span>
                <span className="truncate text-[10px] text-muted-foreground/80 font-mono text-right" title={detail}>
                  {detail}
                </span>
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------
// TypingIndicator — animated dots while the assistant is responding
// ---------------------------------------------------------------------------

function TypingIndicator({ mode }: { mode?: ChatMode }) {
  const isAgentic = mode === 'agentic';

  return (
    <div
      className="flex items-start gap-3"
      role="status"
      aria-label={isAgentic ? 'Agent is investigating repository' : 'Assistant is typing'}
    >
      <div
        className={cn(
          'flex h-8 w-8 shrink-0 items-center justify-center rounded-md border',
          isAgentic
            ? 'bg-signal-secondary/70 dark:bg-muted text-orange-800 dark:text-signal-secondary border-signal/30'
            : 'bg-muted text-muted-foreground border-border',
        )}
        aria-hidden="true"
      >
        {isAgentic ? <Sparkles className="h-4 w-4 animate-pulse" /> : <Bot className="h-4 w-4" />}
      </div>
      <div className="ci-card-surface rounded-tl-xs px-4 py-3 flex flex-col gap-1.5">
        <div className="flex items-center gap-2">
          <div className="flex items-center gap-1">
            <span
              className={cn(
                'h-1.5 w-1.5 rounded-full animate-bounce',
                isAgentic ? 'bg-primary' : 'bg-muted-foreground/50',
              )}
              style={{ animationDelay: '0ms' }}
            />
            <span
              className={cn(
                'h-1.5 w-1.5 rounded-full animate-bounce',
                isAgentic ? 'bg-primary' : 'bg-muted-foreground/50',
              )}
              style={{ animationDelay: '160ms' }}
            />
            <span
              className={cn(
                'h-1.5 w-1.5 rounded-full animate-bounce',
                isAgentic ? 'bg-primary' : 'bg-muted-foreground/50',
              )}
              style={{ animationDelay: '320ms' }}
            />
          </div>
          <span className="text-xs font-medium text-foreground">
            {isAgentic ? 'Investigating repository code…' : 'Thinking…'}
          </span>
        </div>
        {isAgentic && (
          <p className="text-[11px] text-muted-foreground">
            Executing bounded read-only investigation (code search, symbol inspection, caller graphs).
          </p>
        )}
      </div>
    </div>
  );
}

// ---------------------------------------------------------------------------
// AssistantError — shown when a chat request fails
// ---------------------------------------------------------------------------

function AssistantError({
  message,
  onRetry,
}: {
  message: string;
  onRetry: () => void;
}) {
  return (
    <div className="flex items-start gap-3">
      <div
        className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full border border-destructive/40 bg-destructive/10 text-destructive"
        aria-hidden="true"
      >
        <Bot className="h-4 w-4" />
      </div>
      <div className="flex flex-col gap-2 min-w-0 max-w-[85%] sm:max-w-[75%]">
        <div
          role="alert"
          className="rounded-2xl rounded-tl-sm border border-destructive/30 bg-destructive/10 px-4 py-2.5 text-sm text-destructive"
        >
          {message}
        </div>
        <button
          onClick={onRetry}
          className="inline-flex items-center gap-1.5 text-xs text-muted-foreground hover:text-foreground transition-colors px-1 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring rounded"
          aria-label="Retry last message"
        >
          <RefreshCw className="h-3 w-3" aria-hidden="true" />
          Retry
        </button>
      </div>
    </div>
  );
}
