/**
 * The steps of one gateway request, as the trace timeline shows them.
 *
 * A step is one thing the gateway did for the request: a kind ("model.call"),
 * a status, an optional parent (a tool call sits under the tool loop), its
 * timing when it was recorded, and a few attributes. The timeline draws any
 * list of steps; it knows nothing about the gateway's order or its stages.
 *
 * Kinds the console knows get a line icon and a translated label from
 * `STEP_KINDS`. Any other kind still shows, with a generic icon and its own
 * label, so a new gateway step appears without a console change.
 *
 * Request rows stored today carry no step list, only summary fields. The
 * adapter `stepsFromRequestLog` turns them into steps, and claims only what
 * those fields prove: no PII step (the row does not say whether a scan ran),
 * a usage-limit step only on a 429, and timing only where it was recorded.
 */
import type SvgIcon from "@mui/material/SvgIcon";
import AccountTreeOutlined from "@mui/icons-material/AccountTreeOutlined";
import AltRouteOutlined from "@mui/icons-material/AltRouteOutlined";
import BuildOutlined from "@mui/icons-material/BuildOutlined";
import FactCheckOutlined from "@mui/icons-material/FactCheckOutlined";
import HistoryOutlined from "@mui/icons-material/HistoryOutlined";
import InputOutlined from "@mui/icons-material/InputOutlined";
import LibraryBooksOutlined from "@mui/icons-material/LibraryBooksOutlined";
import ListAltOutlined from "@mui/icons-material/ListAltOutlined";
import LoopOutlined from "@mui/icons-material/LoopOutlined";
import MemoryOutlined from "@mui/icons-material/MemoryOutlined";
import OutputOutlined from "@mui/icons-material/OutputOutlined";
import PrivacyTipOutlined from "@mui/icons-material/PrivacyTipOutlined";
import PsychologyOutlined from "@mui/icons-material/PsychologyOutlined";
import RadioButtonUncheckedOutlined from "@mui/icons-material/RadioButtonUncheckedOutlined";
import ShieldOutlined from "@mui/icons-material/ShieldOutlined";
import SpeedOutlined from "@mui/icons-material/SpeedOutlined";

import type { RequestLog, ToolCallLog, TraceStep } from "~/api/observability";

/** A line icon from @mui/icons-material. */
export type StepIcon = typeof SvgIcon;

export type { TraceAttrValue, TraceStep, TraceStepStatus } from "~/api/observability";

export interface StepKind {
  icon: StepIcon;
  /** An i18n key under observability.trace.kind. */
  labelKey: string;
}

/** Kinds the console knows. Anything else shows with `GENERIC_ICON` and `kindFallbackLabel`. */
export const STEP_KINDS: Record<string, StepKind> = {
  request: { icon: InputOutlined, labelKey: "observability.trace.kind.request" },
  "admission.limit": { icon: SpeedOutlined, labelKey: "observability.trace.kind.admission_limit" },
  "route.model": { icon: AltRouteOutlined, labelKey: "observability.trace.kind.route_model" },
  "guard.input": { icon: ShieldOutlined, labelKey: "observability.trace.kind.guard_input" },
  "session.context": { icon: HistoryOutlined, labelKey: "observability.trace.kind.session_context" },
  "knowledge.context": { icon: LibraryBooksOutlined, labelKey: "observability.trace.kind.knowledge_context" },
  skills: { icon: PsychologyOutlined, labelKey: "observability.trace.kind.skills" },
  "tools.catalog": { icon: ListAltOutlined, labelKey: "observability.trace.kind.tools_catalog" },
  "pii.scan": { icon: PrivacyTipOutlined, labelKey: "observability.trace.kind.pii_scan" },
  "route.provider": { icon: AccountTreeOutlined, labelKey: "observability.trace.kind.route_provider" },
  "model.call": { icon: MemoryOutlined, labelKey: "observability.trace.kind.model_call" },
  "tools.loop": { icon: LoopOutlined, labelKey: "observability.trace.kind.tools_loop" },
  "tool.call": { icon: BuildOutlined, labelKey: "observability.trace.kind.tool_call" },
  "guard.output": { icon: FactCheckOutlined, labelKey: "observability.trace.kind.guard_output" },
  response: { icon: OutputOutlined, labelKey: "observability.trace.kind.response" },
};

export const GENERIC_ICON: StepIcon = RadioButtonUncheckedOutlined;

/** "intent.detect" -> "Intent detect": the label of a kind the console does not know yet. */
export function kindFallbackLabel(kind: string): string {
  const words = kind.split(/[._\-\s]+/).filter(Boolean).join(" ");
  return words ? words.charAt(0).toUpperCase() + words.slice(1) : kind;
}

const RATE_LIMITED = 429;
const ROUTING_ERRORS = new Set(["model_not_found", "model_unreachable"]);

/**
 * The steps a stored request row proves. `toolCalls` is the row's tool-call
 * log; without it the tool loop shows its counts only.
 */
export function stepsFromRequestLog(request: RequestLog, toolCalls?: ToolCallLog[] | null): TraceStep[] {
  const failed = request.status_code >= 400;
  const steps: TraceStep[] = [
    {
      id: "request",
      kind: "request",
      status: failed ? "error" : "ok",
      started_ms: 0,
      duration_ms: request.latency_ms,
      attrs: { endpoint: request.endpoint, stream: request.stream },
    },
  ];
  const child = (step: Omit<TraceStep, "parent_id">) => steps.push({ ...step, parent_id: "request" });

  if (request.status_code === RATE_LIMITED) {
    child({ id: "admission.limit", kind: "admission.limit", status: "error", reason: request.error_code });
  }

  if (request.model_alias) {
    const routingFailed = request.error_code != null && ROUTING_ERRORS.has(request.error_code);
    child({
      id: "route.model",
      kind: "route.model",
      status: routingFailed ? "error" : "ok",
      reason: routingFailed ? request.error_code : null,
      attrs: { model: request.model_alias },
    });
  }

  if (request.provider_instance_id) {
    child({
      id: "route.provider",
      kind: "route.provider",
      status: "ok",
      attrs: { provider: shortId(request.provider_instance_id) },
    });
  }

  // Rows from releases that still placed knowledge in the prompt; newer ones search it as a tool.
  if (request.rag_context) {
    child({
      id: "knowledge.context",
      kind: "knowledge.context",
      status: "ok",
      attrs: { chunks: request.rag_context.chunk_count },
    });
  }

  const skills = request.skills_used ?? [];
  child(
    skills.length > 0
      ? { id: "skills", kind: "skills", status: "ok", attrs: { skills: skills.map((s) => s.name).join(", ") } }
      : { id: "skills", kind: "skills", status: "skipped", reason: "no_skill_used" },
  );

  // A model call happened once a provider was chosen. A 5xx or an error code after that is
  // the call's or a later step's; the row does not say which, so the call is marked as before.
  if (request.provider_instance_id) {
    const retries = request.retry_count ?? 0;
    child({
      id: "model.call",
      kind: "model.call",
      status: request.error_code || request.status_code >= 500 ? "error" : "ok",
      attrs: {
        ttft_ms: request.ttft_ms,
        retries: retries > 0 ? retries : null,
        tokens: request.total_tokens,
      },
    });
  }

  const calls = toolCalls ?? [];
  const callCount = Math.max(request.mcp_tool_call_count ?? 0, calls.length);
  if (callCount > 0) {
    child({
      id: "tools.loop",
      kind: "tools.loop",
      status: "ok",
      attrs: { calls: callCount, rounds: request.mcp_tool_loop_iterations ?? null },
    });
    const ordered = [...calls].sort((a, b) => a.iteration - b.iteration);
    for (const call of ordered) {
      steps.push({
        id: `tool.call:${call.id}`,
        kind: "tool.call",
        parent_id: "tools.loop",
        status: call.is_error ? "error" : "ok",
        label: call.tool_name,
        // The gateway records each call's duration and round, not when it started.
        duration_ms: call.latency_ms,
        reason: call.is_error ? (call.error_kind ?? "error") : null,
        attrs: { round: call.iteration + 1, server: call.mcp_server },
      });
    }
  } else {
    child({ id: "tools.loop", kind: "tools.loop", status: "skipped", reason: "no_tool_called" });
  }

  child({
    id: "response",
    kind: "response",
    status: failed ? "error" : "ok",
    reason: failed ? request.error_code : null,
    attrs: { status_code: request.status_code, finish_reason: request.finish_reason },
  });

  return steps;
}

function shortId(id: string): string {
  return id.length > 12 ? `…${id.slice(-8)}` : id;
}

export interface TraceNode {
  step: TraceStep;
  depth: number;
  children: TraceNode[];
}

/**
 * The steps as a tree, in the order given. A step whose parent is missing
 * sits at the top. Skipped steps, and everything under them, are left out
 * unless `showSkipped`.
 */
export function buildTraceTree(steps: TraceStep[], showSkipped: boolean): TraceNode[] {
  const ids = new Set(steps.map((s) => s.id));
  const byParent = new Map<string | null, TraceStep[]>();
  for (const step of steps) {
    const parent = step.parent_id && ids.has(step.parent_id) && step.parent_id !== step.id ? step.parent_id : null;
    byParent.set(parent, [...(byParent.get(parent) ?? []), step]);
  }
  const seen = new Set<string>();
  const grow = (parent: string | null, depth: number): TraceNode[] => {
    const nodes: TraceNode[] = [];
    for (const step of byParent.get(parent) ?? []) {
      if (seen.has(step.id)) continue; // a cycle or a repeated id: draw it once
      seen.add(step.id);
      if (step.status === "skipped" && !showSkipped) continue;
      nodes.push({ step, depth, children: grow(step.id, depth + 1) });
    }
    return nodes;
  };
  const tree = grow(null, 0);
  // Steps whose parents point at each other are never reached from the top: show them there.
  for (const step of steps) {
    if (seen.has(step.id)) continue;
    seen.add(step.id);
    if (step.status === "skipped" && !showSkipped) continue;
    tree.push({ step, depth: 0, children: grow(step.id, 1) });
  }
  return tree;
}

/** How many steps the toggle would bring back. */
export function countSkipped(steps: TraceStep[]): number {
  return steps.filter((s) => s.status === "skipped").length;
}

/**
 * A running request's steps with the time they have run so far: a running step
 * with a start gets the duration up to `nowMs` (milliseconds after the request
 * arrived), so its bar grows while the live trace is open.
 */
export function withRunningTimes(steps: TraceStep[], nowMs: number): TraceStep[] {
  if (!Number.isFinite(nowMs)) return steps;
  return steps.map((s) =>
    s.status === "running" && s.duration_ms == null && s.started_ms != null && Number.isFinite(s.started_ms)
      ? { ...s, duration_ms: Math.max(0, Math.round(nowMs - s.started_ms)) }
      : s,
  );
}

/** The live trace's steps after one changed: replaced where its id is, else added at the end. */
export function mergeStep(steps: TraceStep[], step: TraceStep): TraceStep[] {
  const at = steps.findIndex((s) => s.id === step.id);
  if (at < 0) return [...steps, step];
  const next = steps.slice();
  next[at] = step;
  return next;
}

/** The time the bars are measured against: the longest recorded end, at least 1 ms. */
export function traceTotalMs(steps: TraceStep[]): number {
  let total = 0;
  for (const step of steps) {
    const end = (step.started_ms ?? 0) + (step.duration_ms ?? 0);
    if (Number.isFinite(end)) total = Math.max(total, end);
  }
  return Math.max(1, total);
}
