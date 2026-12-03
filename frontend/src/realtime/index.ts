/**
 * RealtimeClient — SSE connection manager with exponential backoff & Last-Event-ID resume (F-09 & Issue 1).
 *
 * Wraps the browser's EventSource API. Dispatches events to handlers, tracks the latest
 * Redis Stream cursor (`Last-Event-ID` / `lastEventId`), and automatically reconnects
 * with jittered exponential backoff and cursor resume when connectivity drops.
 */
import { NAMED_SSE_EVENTS, type SseEnvelope, type SseHandlers } from "./events";
import { API_BASE_URL, apiClient, getStoredToken } from "../services/api";

const SSE_ENDPOINT = `${API_BASE_URL.replace(/\/+$/, "")}/events`;

export type SseConnectionStatus =
  | "DISCONNECTED"
  | "CONNECTING"
  | "CONNECTED"
  | "RECONNECTING"
  | "ERROR";

export class RealtimeClient {
  private eventSource: EventSource | null = null;
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null;
  private retryCount = 0;
  private readonly maxRetries = 8;
  private readonly baseDelayMs = 1000;
  private readonly maxDelayMs = 20000;
  private handlers: SseHandlers = {};
  private subscribers = new Set<SseHandlers>();
  private hasConnectOwner = false;
  private onErrorCallback?: (event: Event) => void;
  private status: SseConnectionStatus = "DISCONNECTED";
  private statusListeners = new Set<(status: SseConnectionStatus) => void>();
  private lastEventId: string | null = null;
  private channel: string | null = null;
  private endpointPath: string | null = null;

  /**
   * Open the SSE connection and register event handlers.
   *
   * @param handlers Map of event type -> handler function.
   * @param onError Optional callback invoked when the connection errors out.
   * @param options Optional initial lastEventId cursor, channel name, or custom endpoint path.
   */
  connect(
    handlers: SseHandlers = {},
    onError?: (event: Event) => void,
    options?: { lastEventId?: string | null; channel?: string | null; endpointPath?: string | null }
  ) {
    this.handlers = handlers;
    this.hasConnectOwner = true;
    this.onErrorCallback = onError;
    if (options?.lastEventId !== undefined) {
      this.lastEventId = options.lastEventId;
    }
    if (options?.channel !== undefined) {
      this.channel = options.channel;
    }
    if (options?.endpointPath !== undefined) {
      this.endpointPath = options.endpointPath;
    }

    if (this.eventSource) return;

    this.setStatus("CONNECTING");
    this.initEventSource();
  }

  /**
   * Multiplexed subscriber registration: multiple independent hooks/components
   * can subscribe to SSE event types without clobbering each other's handlers.
   */
  subscribe(handlers: SseHandlers): () => void {
    this.subscribers.add(handlers);
    if (!this.eventSource && this.status !== "CONNECTING" && this.status !== "CONNECTED") {
      this.setStatus("CONNECTING");
      this.initEventSource();
    }
    return () => {
      this.subscribers.delete(handlers);
      if (this.subscribers.size === 0 && !this.hasConnectOwner) {
        this.disconnect();
      }
    };
  }

  private buildEndpointUrl(ticket?: string | null): string {
    const base = this.endpointPath
      ? this.endpointPath.startsWith("http") || this.endpointPath.startsWith("/api/")
        ? this.endpointPath
        : `${API_BASE_URL.replace(/\/+$/, "")}${this.endpointPath.startsWith("/") ? "" : "/"}${this.endpointPath}`
      : SSE_ENDPOINT;
    const params: string[] = [];
    if (this.lastEventId) {
      params.push(`last_event_id=${encodeURIComponent(this.lastEventId)}`);
    }
    if (this.channel) {
      params.push(`channel=${encodeURIComponent(this.channel)}`);
    }
    if (ticket) {
      params.push(`ticket=${encodeURIComponent(ticket)}`);
    }
    if (params.length === 0) {
      return base;
    }
    const sep = base.includes("?") ? "&" : "?";
    return `${base}${sep}${params.join("&")}`;
  }

  private dispatchMessage(event: MessageEvent, fallbackEventType?: string) {
    if (typeof event.lastEventId === "string" && event.lastEventId.trim()) {
      this.lastEventId = event.lastEventId.trim();
    }

    let envelope: SseEnvelope;
    try {
      envelope = JSON.parse(event.data as string) as SseEnvelope;
    } catch {
      return;
    }

    if (typeof envelope.id === "string" && envelope.id.trim()) {
      this.lastEventId = envelope.id.trim();
    }

    const eventType = (envelope.type || fallbackEventType || "") as keyof SseHandlers;
    const payload =
      envelope && typeof envelope === "object" && "data" in envelope && envelope.data !== undefined
        ? envelope.data
        : envelope;
    const handler = this.handlers[eventType];
    if (handler) {
      try {
        (handler as (payload: unknown) => void)(payload);
      } catch {
        // Safe handler execution
      }
    }
    for (const sub of Array.from(this.subscribers)) {
      const subHandler = sub[eventType];
      if (subHandler) {
        try {
          (subHandler as (payload: unknown) => void)(payload);
        } catch {
          // Safe multiplexed listener execution
        }
      }
    }
  }

  private initEventSource() {
    if (typeof EventSource === "undefined") {
      this.setStatus("ERROR");
      return;
    }

    const token = getStoredToken();
    if (token) {
      void (async () => {
        let ticket: string | null = null;
        try {
          const resp = await apiClient.post<{ ticket?: string }>("/events/ticket");
          if (typeof resp.data?.ticket === "string" && resp.data.ticket) {
            ticket = resp.data.ticket;
          }
        } catch {
          // Fall back to cookie auth if ticket request fails
        }
        if (this.status === "DISCONNECTED" || this.eventSource) {
          return;
        }
        this.openEventSource(ticket);
      })();
      return;
    }

    this.openEventSource(null);
  }

  private openEventSource(ticket: string | null) {
    try {
      const endpointUrl = this.buildEndpointUrl(ticket);
      this.eventSource = new EventSource(endpointUrl, { withCredentials: true });

      this.eventSource.onopen = () => {
        this.retryCount = 0;
        this.setStatus("CONNECTED");
      };

      this.eventSource.onmessage = (event: MessageEvent) => {
        this.dispatchMessage(event);
      };

      if (typeof this.eventSource.addEventListener === "function") {
        for (const evtName of NAMED_SSE_EVENTS) {
          this.eventSource.addEventListener(evtName, (evt: Event) => {
            this.dispatchMessage(evt as MessageEvent, evtName);
          });
        }
      }

      this.eventSource.onerror = (event: Event) => {
        this.onErrorCallback?.(event);
        this.cleanupEventSource();

        if (this.status === "DISCONNECTED") return;

        if (this.retryCount < this.maxRetries) {
          this.setStatus("RECONNECTING");
          const delay = Math.min(
            this.baseDelayMs * Math.pow(1.5, this.retryCount),
            this.maxDelayMs
          );
          const jitter = delay * 0.2 * (Math.random() - 0.5);
          const actualDelay = Math.max(500, Math.round(delay + jitter));
          this.retryCount += 1;

          this.reconnectTimer = setTimeout(() => {
            if (this.status !== "DISCONNECTED") {
              this.initEventSource();
            }
          }, actualDelay);
        } else {
          this.setStatus("ERROR");
        }
      };
    } catch {
      this.setStatus("ERROR");
    }
  }

  private cleanupEventSource() {
    if (this.eventSource) {
      this.eventSource.close();
      this.eventSource = null;
    }
  }

  disconnect() {
    this.hasConnectOwner = false;
    this.handlers = {};
    if (this.reconnectTimer) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    this.cleanupEventSource();
    this.setStatus("DISCONNECTED");
  }

  getLastEventId(): string | null {
    return this.lastEventId;
  }

  setLastEventId(id: string | null) {
    this.lastEventId = id ? id.trim() : null;
  }

  get isConnected(): boolean {
    return this.status === "CONNECTED";
  }

  get connectionStatus(): SseConnectionStatus {
    return this.status;
  }

  onStatusChange(listener: (status: SseConnectionStatus) => void): () => void {
    this.statusListeners.add(listener);
    listener(this.status);
    return () => {
      this.statusListeners.delete(listener);
    };
  }

  private setStatus(newStatus: SseConnectionStatus) {
    if (this.status !== newStatus) {
      this.status = newStatus;
      this.statusListeners.forEach((listener) => {
        try {
          listener(newStatus);
        } catch {
          // Safe listener execution
        }
      });
    }
  }
}

export const realtimeClient = new RealtimeClient();
