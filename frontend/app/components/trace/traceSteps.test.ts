/**
 * The steps a stored request row is turned into.
 *
 * The rule worth pinning: a step shows only when the row proves it ran. The
 * old graph drew thirteen fixed stages for every request, PII scan included,
 * whether PII was on or not.
 */
import { readFileSync } from "node:fs";
import { join, resolve } from "node:path";
import { describe, expect, it } from "vitest";

import type { RequestLog, ToolCallLog } from "~/api/observability";
import {
  buildTraceTree,
  countSkipped,
  kindFallbackLabel,
  STEP_KINDS,
  mergeStep,
  stepsFromRequestLog,
  traceTotalMs,
  withRunningTimes,
  type TraceStep,
} from "./traceSteps";

function row(over: Partial<RequestLog> = {}): RequestLog {
  return {
    id: "r1",
    request_id: "req-1",
    trace_id: null,
    tenant_id: "t",
    user_id: null,
    model_alias: "small-chat",
    provider_instance_id: "prov-1",
    endpoint: "/v1/chat/completions",
    status_code: 200,
    latency_ms: 1200,
    ttft_ms: 300,
    prompt_tokens: 10,
    completion_tokens: 20,
    total_tokens: 30,
    error_code: null,
    estimated_input_cost: null,
    estimated_output_cost: null,
    estimated_total_cost: null,
    currency: null,
    cost_estimate_status: null,
    cached_tokens: null,
    stream: true,
    session_id: null,
    finish_reason: "stop",
    retry_count: 0,
    skills_used: null,
    rag_context: null,
    mcp_tool_call_count: 0,
    mcp_tool_loop_iterations: 0,
    created_at: "2026-12-11T08:00:00Z",
    ...over,
  };
}

function tool(over: Partial<ToolCallLog> = {}): ToolCallLog {
  return {
    id: "c1",
    request_id: "req-1",
    iteration: 0,
    tool_name: "knowledge_search",
    mcp_server: null,
    latency_ms: 80,
    is_error: false,
    error_kind: null,
    created_at: "2026-12-11T08:00:01Z",
    ...over,
  };
}

const kinds = (steps: TraceStep[]) => steps.filter((s) => s.status !== "skipped").map((s) => s.kind);

describe("stepsFromRequestLog", () => {
  it("shows only the steps the row proves, and no PII step", () => {
    const steps = stepsFromRequestLog(row());
    expect(kinds(steps)).toEqual(["request", "route.model", "route.provider", "model.call", "response"]);
    expect(steps.some((s) => s.kind.startsWith("pii"))).toBe(false);
    expect(steps.some((s) => s.kind === "admission.limit")).toBe(false);
  });

  it("marks steps that did not run as skipped, with the reason", () => {
    const steps = stepsFromRequestLog(row());
    const skipped = steps.filter((s) => s.status === "skipped");
    expect(skipped.map((s) => [s.kind, s.reason])).toEqual([
      ["skills", "no_skill_used"],
      ["tools.loop", "no_tool_called"],
    ]);
  });

  it("shows a usage-limit step only on a 429, and no model call without a provider", () => {
    const steps = stepsFromRequestLog(
      row({ status_code: 429, error_code: "rate_limit_error", provider_instance_id: null }),
    );
    const limit = steps.find((s) => s.kind === "admission.limit");
    expect(limit).toMatchObject({ status: "error", reason: "rate_limit_error" });
    expect(steps.some((s) => s.kind === "model.call")).toBe(false);
    expect(steps.find((s) => s.kind === "response")).toMatchObject({ status: "error", reason: "rate_limit_error" });
  });

  it("puts a routing failure on the model lookup", () => {
    const steps = stepsFromRequestLog(
      row({ status_code: 404, error_code: "model_not_found", provider_instance_id: null }),
    );
    expect(steps.find((s) => s.kind === "route.model")).toMatchObject({ status: "error", reason: "model_not_found" });
  });

  it("nests tool calls under the tool loop, with their duration but no start", () => {
    const steps = stepsFromRequestLog(row({ mcp_tool_call_count: 2, mcp_tool_loop_iterations: 2 }), [
      tool({ id: "b", iteration: 1, tool_name: "get_time", latency_ms: 5 }),
      tool({ id: "a", iteration: 0, is_error: true, error_kind: "timeout" }),
    ]);
    const calls = steps.filter((s) => s.kind === "tool.call");
    expect(calls.map((c) => c.label)).toEqual(["knowledge_search", "get_time"]);
    expect(calls.every((c) => c.parent_id === "tools.loop")).toBe(true);
    expect(calls.every((c) => c.started_ms == null && c.duration_ms != null)).toBe(true);
    expect(calls[0]).toMatchObject({ status: "error", reason: "timeout", attrs: { round: 1 } });
    expect(steps.find((s) => s.kind === "tools.loop")?.attrs).toMatchObject({ calls: 2, rounds: 2 });
  });

  it("keeps the loop's counts when the tool-call log is not there", () => {
    const steps = stepsFromRequestLog(row({ mcp_tool_call_count: 3, mcp_tool_loop_iterations: 1 }));
    expect(steps.find((s) => s.kind === "tools.loop")).toMatchObject({ status: "ok", attrs: { calls: 3 } });
    expect(steps.some((s) => s.kind === "tool.call")).toBe(false);
  });

  it("shows knowledge placed in the prompt for rows that recorded it", () => {
    const steps = stepsFromRequestLog(row({ rag_context: { chunk_count: 4, top_k: 5 } }));
    expect(steps.find((s) => s.kind === "knowledge.context")).toMatchObject({ status: "ok", attrs: { chunks: 4 } });
  });
});

describe("buildTraceTree", () => {
  const steps: TraceStep[] = [
    { id: "root", kind: "request", status: "ok" },
    { id: "gone", kind: "skills", status: "skipped", parent_id: "root" },
    { id: "under-gone", kind: "x", status: "ok", parent_id: "gone" },
    { id: "orphan", kind: "y", status: "ok", parent_id: "missing" },
    { id: "loop-a", kind: "z", status: "ok", parent_id: "loop-b" },
    { id: "loop-b", kind: "z", status: "ok", parent_id: "loop-a" },
  ];

  it("hides skipped steps and what ran inside them, unless asked", () => {
    const hidden = buildTraceTree(steps, false);
    expect(hidden[0].children).toEqual([]);
    const shown = buildTraceTree(steps, true);
    expect(shown[0].children[0].step.id).toBe("gone");
    expect(shown[0].children[0].children[0]).toMatchObject({ depth: 2, step: { id: "under-gone" } });
  });

  it("puts a step with a missing parent at the top, and draws a parent cycle once", () => {
    const ids = buildTraceTree(steps, false).map((n) => n.step.id);
    expect(ids).toContain("orphan");
    const all = JSON.stringify(buildTraceTree(steps, true));
    expect(all.match(/"id":"loop-a"/g)).toHaveLength(1);
    expect(all.match(/"id":"loop-b"/g)).toHaveLength(1);
  });

  it("counts skipped steps and measures against the longest recorded end", () => {
    expect(countSkipped(steps)).toBe(1);
    expect(traceTotalMs([{ id: "a", kind: "k", status: "ok", started_ms: 100, duration_ms: 50 }])).toBe(150);
    expect(traceTotalMs([{ id: "a", kind: "k", status: "ok" }])).toBe(1);
  });
});

describe("kindFallbackLabel", () => {
  it("names a kind the console does not know from the kind itself", () => {
    expect(kindFallbackLabel("intent.detect")).toBe("Intent detect");
    expect(kindFallbackLabel("pii_scan-out")).toBe("Pii scan out");
  });
});

describe("STEP_KINDS", () => {
  // The kinds the gateway records (gateway/faden_gateway/services/gateway/trace_steps.py, ATTRS).
  const RECORDED = [
    "request", "admission.limit", "route.model", "guard.input", "session.context", "skills", "tools.catalog",
    "pii.scan", "route.provider", "model.call", "tools.loop", "tool.call", "guard.output", "response",
  ];
  const I18N = resolve("../backend/i18n");

  it("knows every kind the gateway records, with its name in all five languages", () => {
    expect(RECORDED.filter((kind) => !STEP_KINDS[kind])).toEqual([]);
    for (const lang of ["en", "de", "fr", "es", "zh"]) {
      const words = JSON.parse(readFileSync(join(I18N, lang, "common.json"), "utf-8"));
      const missing = RECORDED.map((kind) => STEP_KINDS[kind].labelKey).filter(
        (key) => typeof key.split(".").reduce((node, part) => node?.[part], words) !== "string",
      );
      expect({ lang, missing }).toEqual({ lang, missing: [] });
    }
  });
});

describe("live steps", () => {
  const running: TraceStep[] = [
    { id: "request", kind: "request", status: "running", started_ms: 0 },
    { id: "model", kind: "model.call", status: "running", parent_id: "request", started_ms: 40 },
    { id: "skills", kind: "skills", status: "skipped", parent_id: "request" },
    { id: "pii", kind: "pii.scan", status: "running", parent_id: "request" },
  ];

  it("gives a running step with a start the time it has run so far", () => {
    const now = withRunningTimes(running, 250.4);

    expect(now.map((s) => s.duration_ms)).toEqual([250, 210, undefined, undefined]);
    expect(traceTotalMs(now)).toBe(250);
    expect(running[0].duration_ms).toBeUndefined();
  });

  it("leaves a finished step's own duration alone", () => {
    const done: TraceStep = { id: "model", kind: "model.call", status: "ok", started_ms: 40, duration_ms: 90 };

    expect(withRunningTimes([done], 900)).toEqual([done]);
  });

  it("replaces a changed step where it is and adds a new one at the end", () => {
    const ended: TraceStep = { ...running[1], status: "ok", duration_ms: 120 };
    const added: TraceStep = { id: "guard", kind: "guard.output", status: "running", parent_id: "request" };

    expect(mergeStep(running, ended).map((s) => s.id)).toEqual(["request", "model", "skills", "pii"]);
    expect(mergeStep(running, ended)[1]).toBe(ended);
    expect(mergeStep(running, added).map((s) => s.id)).toEqual(["request", "model", "skills", "pii", "guard"]);
  });
});
