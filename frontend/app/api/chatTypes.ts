/**
 * Shared TypeScript types for chat entities.
 *
 * Both the admin client (`chat.ts`) and the user-facing client
 * (`chatClient.ts`) import from here to avoid duplication.
 */

export interface ChatProject {
  id: string;
  tenant_id: string;
  user_id: string;
  name: string;
  description: string | null;
  system_instructions?: string | null;
  model_alias: string | null;
  metadata_json?: Record<string, unknown> | null;
  created_at: string;
  updated_at: string;
}

export interface ChatSession {
  id: string;
  tenant_id: string;
  user_id: string;
  project_id: string | null;
  /** Its user's own; admin lists do not carry it. */
  title?: string | null;
  status: string;
  metadata_json?: Record<string, unknown> | null;
  created_at: string;
  updated_at: string;
  /** A reply is being written in the chat (the chats list says so). */
  writing?: boolean;
}

/** Where a reply is: its row is written as it starts, and kept however it ends. */
export type TurnStatus =
  | "running"
  | "complete"
  | "failed"
  | "stopped"
  | "interrupted"
  /** A prompt or an answer governance refused: no text, ``notice`` instead. */
  | "blocked_input"
  | "blocked_output";

/** Replies that can be tried again (the chat's last one). */
export const RETRYABLE_TURNS: ReadonlySet<TurnStatus> = new Set(["failed", "stopped", "interrupted"]);

export interface ChatMessage {
  id: string;
  session_id: string;
  role: "user" | "assistant" | "system";
  content: string;
  content_parts: unknown[] | null;
  tool_call_json: unknown | null;
  model_alias: string | null;
  provider_instance_id: string | null;
  /** The message's own size in tokens (a reply's completion tokens). */
  token_estimate: number | null;
  trace_id: string | null;
  created_at: string;
  /** What a reply's request used, as logged by the gateway (null if unknown). */
  usage?: TokenUsage | null;
  /** What a reasoning model thought first (this page only; not saved). */
  reasoning?: string | null;
  /** How long it thought, in ms. */
  reasoning_ms?: number | null;
  /** A reply's state; every other message is complete. A refused message
   * (``blocked_*``) has no stored text and is not sent to the model again. */
  status?: TurnStatus;
  /** Why a failed reply failed. */
  error?: string | null;
  /** What the user was told about a refused message. */
  notice?: string | null;
  /** A reply's provenance receipt: its id goes with a copy of the reply, so the content check finds it. */
  receipt_id?: string | null;
}

export interface ChatAttachment {
  id: string;
  tenant_id: string;
  user_id: string;
  session_id: string | null;
  project_id: string | null;
  filename: string;
  content_type: string;
  size_bytes: number;
  extraction_status: string;
  scope: string;
  page_count: number | null;
  truncated: boolean;
  created_at: string;
}

export interface ChatStats {
  total_projects: number;
  total_sessions: number;
  total_attachments: number;
  total_attachment_bytes: number;
}

export interface ModelAlias {
  alias: string;
  description: string | null;
  enabled: boolean;
  /**
   * What it is for, when the gateway knows: "chat", "embeddings", "scoring".
   * Null for a route that does not say -- treated as chat, which is what
   * every route was before the gateway could hold other kinds.
   */
  kind?: string | null;
  /**
   * Whether it takes pictures, when the gateway knows; null when it does not.
   * A picture attached to a chat goes only to a model that takes pictures.
   */
  vision?: boolean | null;
  /**
   * The thinking levels the model tells apart, when the gateway knows; null when it does not
   * (then every level is offered). An empty list: it takes no level at all.
   */
  reasoning_levels?: ReasoningLevel[] | null;
  /** The model's context length in tokens, when known. */
  context_length?: number | null;
}

/** A level passed to the model as `reasoning_effort` (`off` goes as `none`). */
export type ReasoningLevel = "off" | "low" | "medium" | "high";

/** Whether a model can hold a conversation: an embedding or rerank model cannot. */
export function isChatModel(model: ModelAlias): boolean {
  return !model.kind || model.kind === "chat";
}

/** The file types the gateway takes as pictures (not read as text, sent as pictures). */
const PICTURE_FILE = /\.(png|jpe?g|gif|webp)$/i;

/** Whether an attached file is a picture, as the gateway decides it: by its name. */
export function isPictureFile(name: string): boolean {
  return PICTURE_FILE.test(name);
}

/** vLLM's words (Ray Serve's too) when a picture goes to a model that takes none. */
const NOT_MULTIMODAL = /\bis not a multimodal model\b/i;

/**
 * Whether a failed reply's text says its model takes no pictures. The gateway passes the engine's refusal on
 * as it came ("upstream 400: ... is not a multimodal model ...", with the engine's class path and request id);
 * the chat shows a plain line in its place.
 */
export function isPictureRefusal(text: string | null | undefined): boolean {
  return typeof text === "string" && NOT_MULTIMODAL.test(text);
}

export interface Capacity {
  projects: {
    current: number;
    limit: number | null;
  };
}

export interface TokenUsage {
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
}

/** A single SSE delta parsed from a streaming response. */
export interface StreamDelta {
  content?: string;
  /** A reasoning model's thinking, before (or between) the answer's text. */
  reasoning?: string;
  finish_reason?: string | null;
  usage?: TokenUsage;
  trace_id?: string;
  /** The reply's row in the chat (its turn), from the stream's headers. */
  turn_id?: string;
  /** One of the gateway's events (AG-UI): a tool waiting for approval, one refused, ... */
  faden?: FadenEvent;
}

/** What `faden.context` says about a turn: how much was sent, what it was fitted to, what no longer goes. */
export interface ContextUse {
  /** The context as sent (an estimate). */
  tokens: number;
  /** What it was fitted to. */
  budget: number;
  /** The model's context length, when known. */
  window: number | null;
  /** How many earlier messages no longer go to the model. */
  dropped: number;
  /** A summary written by a model stands for them. */
  summary: boolean;
  /** It was written this turn. */
  summarised: boolean;
}

/** The summary a model wrote of a long chat's older messages (`GET /sessions/{id}/summary`). */
export interface ChatSummary {
  id: string;
  session_id: string;
  summary_text: string;
  last_message_id: string | null;
  token_estimate: number | null;
  created_at: string;
  model_alias: string | null;
  /** Set when the text is marked as AI-written in the content record. */
  record_id: string | null;
}

/** The code of a turn whose context was too long for the model (the chat tries it again with less). */
export const CONTEXT_LENGTH_EXCEEDED = "context_length_exceeded";

/** An AG-UI event the gateway sends beside the answer (``event: faden``). */
export interface FadenEvent {
  type: string;
  name?: string;
  value?: Record<string, unknown>;
  [key: string]: unknown;
}
